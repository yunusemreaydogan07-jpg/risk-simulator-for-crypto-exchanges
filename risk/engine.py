"""Streaming `risk-engine`: valuation snapshots -> `metrics` stream + `metric_snapshots`.

SYSTEM_DESIGN §2.2 (risk-engine row), §2.5 items 4–6, §2.6 frequency table, §2.9.

* Consumes `prices` and `ledger_committed` under `cg:risk` through the existing
  `valuation.service.ValuationService` (dual-clock gating, `px:last`, XACK, DLQ).
* For every ready epoch `E` it runs the registered **per-epoch** metric providers and,
  when `E` is the first epoch of a new UTC hour (watermark-driven, never wall clock),
  the **hourly** providers too.
* Dual-write rule (§2.1): the price snapshot and all metric rows are committed to
  PostgreSQL in one transaction **before** a single `metrics` message is XADDed for `E`.
  Re-processing an epoch is idempotent in PG (first write wins) and re-publishes the
  persisted content, so a crash between COMMIT and XADD loses nothing; consumers
  deduplicate by `event_id` (`metrics:<run_id>:<as_of>`) or `as_of`.

Liquidity metrics (FR-5.2: `lcr`, `slippage`) are registered by `default_providers()`
from `risk.providers_liquidity`, counterparty/concentration (FR-5.3: `counterparty`) from
`risk.counterparty`, stress scenarios (FR-5.4: `stress`, hourly) from
`risk.providers_stress`; further families plug in via `register_provider`.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import psycopg
import redis

from events.envelope import EventEnvelope, parse_aware_utc
from events.streams import STREAM_METRICS, StreamClient
from risk.market import (
    BASE_CURRENCY,
    bucket_end,
    compose_try_prices,
    compute_market_risk,
    load_market_risk_config,
    net_open_positions,
)
from risk.market_models import DEFAULT_MARKET_RISK_CONFIG_PATH, MarketRiskConfig
from risk.store import MetricRow, MetricStore, PersistResult, canonical, price_vector
from valuation.models import PricePoint, ValuationSnapshot
from valuation.mtm import DEFAULT_PRICING_CONFIG_PATH, MarkToMarketEngine
from valuation.service import DEFAULT_DSN, DEFAULT_REDIS_URL, ValuationService

logger = logging.getLogger(__name__)

METRICS_EVENT_TYPE = "metrics"
METRICS_SCHEMA_VERSION = 1
RISK_ENGINE_SOURCE = "risk-engine"

Schedule = Literal["epoch", "hourly"]


# ---------------------------------------------------------------------------
# Price history buffer (for hourly VaR/ES)
# ---------------------------------------------------------------------------


class PriceHistoryBuffer:
    """Bounded in-memory TRY price history, one close per sample bucket per asset.

    Only the last observation of each `sample_period_minutes` bucket is kept (that is all
    `resample_closes` uses), so memory is `assets × lookback / sample_period` regardless
    of tick rate. Buckets older than `lookback_days + 2` days before the latest recorded
    time are dropped.
    """

    def __init__(self, sample_period_minutes: int, lookback_days: int) -> None:
        self.sample_period_minutes = int(sample_period_minutes)
        self.retention = timedelta(days=int(lookback_days) + 2)
        self._data: dict[str, dict[datetime, tuple[datetime, Decimal]]] = {}

    def record(self, asset: str, t: datetime, price: Decimal) -> None:
        name = asset.strip().upper()
        if name == BASE_CURRENCY or price <= 0:
            return
        ts = parse_aware_utc(t, "t")
        end = bucket_end(ts, self.sample_period_minutes)
        buckets = self._data.setdefault(name, {})
        prev = buckets.get(end)
        if prev is None or ts >= prev[0]:
            buckets[end] = (ts, price)

    def extend(self, asset: str, series: Iterable[tuple[datetime, Decimal]]) -> None:
        for t, p in series:
            self.record(asset, t, p)

    def record_snapshot(self, snapshot: ValuationSnapshot) -> None:
        """Record each non-TRY asset's TRY price at `as_of`; stale/missing prices skipped."""
        for asset in sorted(snapshot.by_asset):
            av = snapshot.by_asset[asset]
            if asset == BASE_CURRENCY or av.stale or av.price_try <= 0:
                continue
            self.record(asset, snapshot.as_of, av.price_try)

    def load_usdt_points(self, points: Iterable[PricePoint]) -> None:
        """Seed from raw `ASSET/USDT` + `USDT/TRY` ticks (e.g. PG `price_ticks`)."""
        by_pair: dict[tuple[str, str], list[tuple[datetime, Decimal]]] = {}
        for pt in points:
            by_pair.setdefault((pt.asset, pt.quote_asset), []).append((pt.event_time, pt.price))
        usdt_try = sorted(by_pair.get(("USDT", "TRY"), []), key=lambda x: x[0])
        if not usdt_try:
            return
        horizon = max(t for t, _ in usdt_try) + timedelta(minutes=self.sample_period_minutes)
        self.extend("USDT", usdt_try)
        for (asset, quote), series in sorted(by_pair.items()):
            if quote != "USDT" or asset == BASE_CURRENCY:
                continue
            self.extend(
                asset,
                compose_try_prices(series, usdt_try, self.sample_period_minutes, horizon),
            )

    def trim(self, as_of: datetime) -> None:
        cutoff = parse_aware_utc(as_of, "as_of") - self.retention
        for buckets in self._data.values():
            for end in [e for e in buckets if e < cutoff]:
                del buckets[end]

    def series(self, asset: str) -> list[tuple[datetime, Decimal]]:
        buckets = self._data.get(asset.strip().upper(), {})
        return [buckets[e] for e in sorted(buckets)]

    def as_mapping(self) -> dict[str, list[tuple[datetime, Decimal]]]:
        return {a: self.series(a) for a in sorted(self._data)}

    def __len__(self) -> int:
        return sum(len(b) for b in self._data.values())


# ---------------------------------------------------------------------------
# Metric provider plug-in interface
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricContext:
    """Inputs available to a metric provider for one epoch."""

    as_of: datetime
    run_id: str
    snapshot: ValuationSnapshot
    mtm: MarkToMarketEngine
    price_history: PriceHistoryBuffer
    market_config: MarketRiskConfig
    is_hourly: bool


@dataclass(frozen=True)
class MetricOutput:
    """JSON-compatible payload of one metric family (Decimals already as strings)."""

    payload: dict[str, Any]
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False


@runtime_checkable
class MetricProvider(Protocol):
    """A pluggable metric family.

    `name` becomes the key under `metrics` in the stream message and the `kind` column
    of `metric_snapshots`; `schedule` is `"epoch"` (every ready epoch, < 2 s budget) or
    `"hourly"` (first epoch of each UTC hour). Returning `None` skips the family for that
    epoch. Providers must be pure functions of the context (NFR-3).
    """

    name: str
    schedule: Schedule

    def compute(self, ctx: MetricContext) -> MetricOutput | None: ...


class ValuationProvider:
    """TRY MTM balance sheet (FR-3.1/3.2); price vector lives in `price_snapshots`."""

    name = "valuation"
    schedule: Schedule = "epoch"

    def compute(self, ctx: MetricContext) -> MetricOutput:
        d = ctx.snapshot.to_dict()
        for key in ("prices_used", "as_of", "ledger_watermark", "max_entry_id"):
            d.pop(key, None)
        return MetricOutput(
            payload=d,
            stale_inputs=frozenset(ctx.snapshot.stale_inputs),
            partial=ctx.snapshot.partial,
        )


class NetOpenPositionProvider:
    """House net open position per asset (FR-5.1)."""

    name = "net_open_position"
    schedule: Schedule = "epoch"

    def compute(self, ctx: MetricContext) -> MetricOutput:
        rep = net_open_positions(ctx.snapshot)
        d = rep.to_dict()
        for key in ("as_of", "ledger_watermark", "max_entry_id"):
            d.pop(key, None)
        return MetricOutput(payload=d, stale_inputs=rep.stale_inputs, partial=rep.partial)


class MarketRiskProvider:
    """Historical/parametric/EWMA VaR, ES and EWMA volatility (FR-5.1), hourly batch."""

    name = "market_risk"
    schedule: Schedule = "hourly"

    def compute(self, ctx: MetricContext) -> MetricOutput:
        report = compute_market_risk(
            ctx.snapshot, ctx.price_history.as_mapping(), ctx.market_config
        )
        d = report.to_dict()
        d.pop("as_of", None)
        d.pop("net_open_positions", None)  # already published per epoch
        return MetricOutput(payload=d, stale_inputs=report.stale_inputs, partial=report.partial)


def default_providers(
    *,
    dsn: str | None = None,
    liquidity_multiplier: Decimal | int | str | None = None,
    order_book_source: Any = None,
    frozen_counterparties: Iterable[str] = (),
    stress_notional_try: Decimal | int | str | None = Decimal("10000000"),
) -> list[MetricProvider]:
    """Built-in providers: valuation, net open position, market risk (hourly), the
    FR-5.2 liquidity providers `lcr` and `slippage` and the FR-5.3 `counterparty`
    exposure/concentration provider (every epoch) and the FR-5.4 `stress` provider
    (hourly, ADR-0006) (SYSTEM_DESIGN §2.6).

    `dsn=None` keeps everything PG-free: LCR then sees no open transfers and reports
    `open_transfers_source: "none"`.
    """
    # Imported lazily: provider modules import MetricContext/MetricOutput from here.
    from risk.counterparty import CounterpartyProvider
    from risk.providers_liquidity import LcrProvider, SlippageProvider
    from risk.providers_stress import StressProvider

    return [
        ValuationProvider(),
        NetOpenPositionProvider(),
        MarketRiskProvider(),
        LcrProvider(dsn=dsn, frozen_counterparties=frozen_counterparties),
        SlippageProvider(
            liquidity_multiplier=(
                liquidity_multiplier if liquidity_multiplier is not None else Decimal("1")
            ),
            order_book_source=order_book_source,
            stress_notional_try=stress_notional_try,
        ),
        CounterpartyProvider(),
        StressProvider(dsn=dsn, frozen_counterparties=frozen_counterparties),
    ]


# ---------------------------------------------------------------------------
# Risk engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EpochResult:
    as_of: datetime
    hourly: bool
    payload: dict[str, Any]
    message_id: str
    inserted_kinds: tuple[str, ...]
    conflicts: tuple[str, ...] = ()


def is_hour_boundary_crossing(epoch: datetime, previous_epoch: datetime | None) -> bool:
    """True iff `epoch` is the first evaluated epoch of its UTC hour.

    In replay (1-minute epochs) this is exactly "minute == 0". In live mode heartbeat
    barriers rarely land on :00:00, so crossing the hour since the previous evaluated
    epoch also counts. Without a previous epoch only an exact boundary triggers.
    """
    hour = epoch.replace(minute=0, second=0, microsecond=0)
    if epoch == hour:
        return True
    return previous_epoch is not None and previous_epoch < hour


class RiskEngine:
    """Turns ready valuation epochs into persisted metric snapshots and `metrics` messages."""

    def __init__(
        self,
        *,
        stream_client: StreamClient,
        dsn: str | None = DEFAULT_DSN,
        valuation: ValuationService | None = None,
        store: MetricStore | None = None,
        market_config: MarketRiskConfig | None = None,
        pricing_config_path: Path | str = DEFAULT_PRICING_CONFIG_PATH,
        consumer_name: str = "risk-engine-1",
        providers: Sequence[MetricProvider] | None = None,
        liquidity_multiplier: Decimal | int | str | None = None,
        order_book_source: Any = None,
        frozen_counterparties: Iterable[str] = (),
    ) -> None:
        self.stream_client = stream_client
        self.dsn = dsn
        self.run_id = stream_client.run_id
        self.valuation = valuation or ValuationService(
            stream_client=stream_client,
            dsn=dsn,
            pricing_config_path=pricing_config_path,
            consumer_name=consumer_name,
        )
        # Providers run inside the valuation loop, at the moment epoch E is ready and
        # before any later ledger batch is applied (batch-size independent, NFR-3).
        self.valuation.epoch_callback = self._on_epoch
        self._epoch_results: list[EpochResult] = []
        if store is None and dsn is None:
            raise ValueError("RiskEngine needs a DSN or a MetricStore (PG is written first)")
        self.store = store or MetricStore(dsn)  # type: ignore[arg-type]
        self.market_config = market_config or load_market_risk_config()
        self.price_history = PriceHistoryBuffer(
            self.market_config.sample_period_minutes, self.market_config.lookback_days
        )
        self._providers: dict[str, MetricProvider] = {}
        if providers is None:
            providers = default_providers(
                dsn=dsn,
                liquidity_multiplier=liquidity_multiplier,
                order_book_source=order_book_source,
                frozen_counterparties=frozen_counterparties,
            )
        for p in providers:
            self.register_provider(p)
        self.last_epoch: datetime | None = None
        self.last_hourly_as_of: datetime | None = None
        self._initialized = False

    # -- providers ---------------------------------------------------------

    def register_provider(self, provider: MetricProvider, *, replace: bool = False) -> None:
        if provider.schedule not in ("epoch", "hourly"):
            raise ValueError(f"invalid schedule {provider.schedule!r} for {provider.name}")
        if provider.name in self._providers and not replace:
            raise ValueError(f"metric provider {provider.name!r} already registered")
        self._providers[provider.name] = provider

    @property
    def providers(self) -> dict[str, MetricProvider]:
        return dict(self._providers)

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        """Release provider resources (e.g. the LCR read-only PG connection)."""
        for provider in self._providers.values():
            closer = getattr(provider, "close", None)
            if callable(closer):
                closer()

    @property
    def mtm(self) -> MarkToMarketEngine:
        return self.valuation.engine

    def initialize(
        self,
        *,
        load_prices_from_pg: bool = False,
        history_from_pg: bool = False,
        ensure_schema: bool = True,
    ) -> None:
        if ensure_schema:
            self.store.ensure_schema()
        self.valuation.initialize(load_prices_from_pg=load_prices_from_pg)
        if history_from_pg and self.dsn is not None:
            self.load_history_from_pg(self.dsn)
        self._initialized = True

    def load_history_from_pg(self, dsn: str, as_of: datetime | None = None) -> int:
        """Seed the VaR price buffer from PG `price_ticks` (read-only)."""
        params: tuple[Any, ...] = ()
        where = ""
        if as_of is not None:
            where = "WHERE event_time <= %s"
            params = (parse_aware_utc(as_of, "as_of"),)
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT asset, quote_asset, price, event_time, id, source
                    FROM price_ticks {where}
                    ORDER BY event_time ASC, id ASC
                    """,
                    params,
                )
                rows = cur.fetchall()
        points = [
            PricePoint(str(a), str(q), Decimal(p), t, seq=int(i), source=str(s))
            for a, q, p, t, i, s in rows
        ]
        self.price_history.load_usdt_points(points)
        return len(points)

    # -- core ---------------------------------------------------------------

    def _metrics_event_id(self, as_of: datetime) -> str:
        return f"metrics:{self.run_id}:{as_of.isoformat()}"

    def process_snapshot(self, snapshot: ValuationSnapshot) -> EpochResult:
        """Compute, persist (PG first) and publish (XADD) metrics for one epoch."""
        as_of = snapshot.as_of
        hourly = is_hour_boundary_crossing(as_of, self.last_epoch)

        self.price_history.record_snapshot(snapshot)
        self.price_history.trim(as_of)

        ctx = MetricContext(
            as_of=as_of,
            run_id=self.run_id,
            snapshot=snapshot,
            mtm=self.mtm,
            price_history=self.price_history,
            market_config=self.market_config,
            is_hourly=hourly,
        )
        rows: dict[str, MetricRow] = {}
        for name in sorted(self._providers):
            provider = self._providers[name]
            if provider.schedule == "hourly" and not hourly:
                continue
            out = provider.compute(ctx)
            if out is None:
                continue
            rows[name] = MetricRow(
                kind=name,
                payload=canonical(out.payload),
                stale_inputs=frozenset(out.stale_inputs),
                partial=out.partial,
            )

        prices = price_vector(snapshot.prices_used)
        persisted = self.store.persist_epoch(
            run_id=self.run_id,
            as_of=as_of,
            ledger_watermark=snapshot.ledger_watermark,
            max_entry_id=snapshot.max_entry_id,
            prices=prices,
            rows=rows,
        )
        if hourly:
            self.last_hourly_as_of = as_of
        payload = self._build_payload(snapshot, persisted, hourly)

        envelope = EventEnvelope(
            event_id=self._metrics_event_id(as_of),
            event_type=METRICS_EVENT_TYPE,
            event_time=as_of,
            source=RISK_ENGINE_SOURCE,
            schema_version=METRICS_SCHEMA_VERSION,
            seq=int(as_of.timestamp() * 1000),
            run_id=self.run_id,
            payload=payload,
        )
        msg_id = self.stream_client.publish(STREAM_METRICS, envelope)
        if self.last_epoch is None or as_of > self.last_epoch:
            self.last_epoch = as_of
        return EpochResult(
            as_of=as_of,
            hourly=hourly,
            payload=payload,
            message_id=msg_id,
            inserted_kinds=persisted.inserted,
            conflicts=persisted.conflicts,
        )

    def _build_payload(
        self,
        snapshot: ValuationSnapshot,
        persisted: PersistResult,
        hourly: bool,
    ) -> dict[str, Any]:
        stale: set[str] = set(snapshot.stale_inputs)
        partial = snapshot.partial
        for row in persisted.rows.values():
            stale |= row.stale_inputs
            partial = partial or row.partial
        return canonical(
            {
                "as_of": snapshot.as_of.isoformat(),
                "run_id": self.run_id,
                "ledger_watermark": (
                    snapshot.ledger_watermark.isoformat()
                    if snapshot.ledger_watermark is not None
                    else None
                ),
                "max_entry_id": snapshot.max_entry_id,
                "price_snapshot_id": persisted.price_snapshot_id,
                "price_snapshot_hash": persisted.price_snapshot_hash,
                "stale": bool(stale),
                "stale_inputs": sorted(stale),
                "partial": partial,
                "hourly": hourly,
                "last_hourly_as_of": (
                    self.last_hourly_as_of.isoformat()
                    if self.last_hourly_as_of is not None
                    else None
                ),
                "kinds": sorted(persisted.rows),
                "metrics": {k: persisted.rows[k].payload for k in sorted(persisted.rows)},
            }
        )

    def process_snapshots(self, snapshots: Iterable[ValuationSnapshot]) -> list[EpochResult]:
        ordered = sorted(snapshots, key=lambda s: s.as_of)
        return [self.process_snapshot(s) for s in ordered]

    def _on_epoch(self, snapshot: ValuationSnapshot) -> None:
        """`ValuationService.epoch_callback`: runs while the MTM state is exactly at `E`."""
        self._epoch_results.append(self.process_snapshot(snapshot))

    def _drain_results(self) -> list[EpochResult]:
        results, self._epoch_results = self._epoch_results, []
        return results

    def process_once(self, *, count: int = 500, block_ms: int = 0) -> list[EpochResult]:
        """Read `prices`/`ledger_committed`; every ready epoch is persisted and published
        (via the epoch callback) before the next ledger batch is applied."""
        if not self._initialized:
            self.initialize()
        self._epoch_results = []
        try:
            self.valuation.process_once(count=count, block_ms=block_ms)
        finally:
            results = self._drain_results()
        return results

    def recover_pending(self, count: int = 500) -> list[EpochResult]:
        if not self._initialized:
            self.initialize()
        self._epoch_results = []
        try:
            self.valuation.recover_pending(count=count)
        finally:
            results = self._drain_results()
        return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_market_config(
    path: Path | str = DEFAULT_MARKET_RISK_CONFIG_PATH,
    *,
    profile: str | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> MarketRiskConfig:
    """Config file + optional profile (e.g. `replay`) + explicit CLI overrides."""
    cfg = load_market_risk_config(path, profile=profile)
    clean = {k: v for k, v in (overrides or {}).items() if v is not None}
    return dataclasses.replace(cfg, **clean) if clean else cfg


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DemoBorsa streaming risk-engine")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="PostgreSQL DSN")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default="live", help="Stream run_id scope")
    parser.add_argument("--consumer", default="risk-engine-1", help="Consumer name in cg:risk")
    parser.add_argument(
        "--config", default=str(DEFAULT_PRICING_CONFIG_PATH), help="Path to pricing.yaml"
    )
    parser.add_argument(
        "--market-risk-config",
        default=str(DEFAULT_MARKET_RISK_CONFIG_PATH),
        help="Path to market_risk.yaml",
    )
    parser.add_argument(
        "--market-risk-profile",
        default=None,
        help="Named overlay from market_risk.yaml `profiles` (e.g. replay)",
    )
    parser.add_argument("--sample-period-minutes", type=int, default=None)
    parser.add_argument("--lookback-days", type=int, default=None)
    parser.add_argument("--min-observations", type=int, default=None)
    parser.add_argument(
        "--history-from-pg",
        action="store_true",
        help="Seed the VaR price history buffer from PG price_ticks at startup",
    )
    parser.add_argument(
        "--liquidity-multiplier",
        default=None,
        help="Synthetic order-book depth multiplier (<1 in crisis), decimal string",
    )
    parser.add_argument(
        "--frozen-counterparty",
        action="append",
        default=[],
        help="Counterparty treated as frozen in LCR (repeatable, e.g. offshore_ftx)",
    )
    parser.add_argument("--block-ms", type=int, default=200, help="XREADGROUP block (ms)")
    parser.add_argument("--once", action="store_true", help="Process available messages once and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    market_config = build_market_config(
        args.market_risk_config,
        profile=args.market_risk_profile,
        overrides={
            "sample_period_minutes": args.sample_period_minutes,
            "lookback_days": args.lookback_days,
            "min_observations": args.min_observations,
        },
    )

    redis_client = redis.Redis.from_url(args.redis_url)
    stream_client = StreamClient(redis_client=redis_client, run_id=args.run_id)
    engine = RiskEngine(
        stream_client=stream_client,
        dsn=args.dsn,
        market_config=market_config,
        pricing_config_path=args.config,
        consumer_name=args.consumer,
        liquidity_multiplier=args.liquidity_multiplier,
        frozen_counterparties=args.frozen_counterparty,
    )
    engine.initialize(load_prices_from_pg=True, history_from_pg=args.history_from_pg)
    try:
        for res in engine.recover_pending():
            logger.info("Recovered metrics as_of=%s", res.as_of.isoformat())
        while True:
            results = engine.process_once(block_ms=0 if args.once else args.block_ms)
            for res in results:
                logger.info(
                    "metrics as_of=%s hourly=%s kinds=%s stale=%s",
                    res.as_of.isoformat(),
                    res.hourly,
                    res.payload["kinds"],
                    res.payload["stale_inputs"],
                )
            if args.once:
                break
            if not results:
                time.sleep(0.05)
    finally:
        engine.close()
        redis_client.close()


if __name__ == "__main__":  # pragma: no cover
    main()
