"""End-to-end, in-process, deterministic crisis replay (FR-9.1, NFR-3).

    simulator (TrafficGenerator + price series) ─► Redis streams (run_id scoped)
      ─► LedgerWriter ─► ledger_committed ─► RiskEngine (default providers + `stress`)
      ─► metrics ─► LimitEngine ─► limit_breaches / breaches

Everything runs in ONE thread with no wall-clock pacing: per chunk of epochs the simulator
publishes events and `epoch_end` barriers, then each consumer drains its streams through
its own `process_*` loop (the same code paths the daemons use). Each scenario gets a fresh
schema state in an isolated database and its own `run_id`; the seed balance sheet is
re-dated to one minute before the scenario start (the writer rejects events at or before
the genesis watermark as late).

The harness records per-epoch metric values (`SeriesPoint`) and every limit transition
(`AlarmEvent`); measurement is in `backtest.measures`, reporting in `backtest.report`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import psycopg
import redis
import yaml

from backtest.archive_data import (
    GapFilledPriceSeries,
    archive_pre_scenario_history,
    scenario_price_series,
)
from backtest.config import REPO_ROOT, BacktestConfig, ScenarioBacktestSpec
from backtest.history import pre_scenario_history
from backtest.limits_adapter import LimitEngineAdapter
from backtest.measures import AlarmEvent, SeriesPoint
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import STREAM_PRICES, STREAM_TRADES, STREAM_TRANSFERS, StreamClient
from ledger.writer import LedgerWriter, WriterConfig
from risk.engine import RiskEngine, build_market_config, default_providers
from risk.providers_stress import StressProvider
from risk.stress import load_stress_config
from risk.stress_models import StressConfig
from simulator.generator import TrafficGenerator
from simulator.models import PriceFrame, ScenarioConfig, load_scenario
from simulator.runner import RUN_SCOPED_KEYS, SimulatorRunner

logger = logging.getLogger(__name__)

SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"

_TABLES = (
    "action_requests", "limit_breaches", "metric_snapshots", "price_snapshots", "price_ticks",
    "ledger_watermarks", "internal_transfers", "postings", "journal_entries", "accounts",
)


# --------------------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------------------


@dataclass
class ReplayResult:
    scenario: str
    run_id: str
    seed: int
    start_time: datetime
    end_time: datetime  # last evaluated epoch
    epochs: int
    full_scenario_epochs: int
    price_source: str
    history_source: str
    runtime_seconds: float
    series: list[SeriesPoint] = field(default_factory=list)
    alarms: list[AlarmEvent] = field(default_factory=list)
    stress_worst: list[tuple[datetime, str | None]] = field(default_factory=list)
    thresholds: dict[str, dict[str, Any]] = field(default_factory=dict)
    final_status: dict[str, Any] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    signal_reference_usdt: dict[str, str] = field(default_factory=dict)
    rebase_factors: dict[str, str] = field(default_factory=dict)

    @property
    def simulated_hours(self) -> Decimal:
        span = (self.end_time - self.start_time).total_seconds() + 60
        return (Decimal(int(span)) / Decimal(3600)).quantize(Decimal("0.01"))

    @property
    def first_as_of(self) -> datetime:
        return self.series[0].as_of if self.series else self.start_time

    def fingerprint(self) -> dict[str, Any]:
        """Deterministic content (no runtime) for NFR-3 comparisons."""
        d = self.to_dict()
        d.pop("runtime_seconds", None)
        d.pop("run_id", None)
        return d

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "run_id": self.run_id,
            "seed": self.seed,
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat(),
            "epochs": self.epochs,
            "full_scenario_epochs": self.full_scenario_epochs,
            "price_source": self.price_source,
            "history_source": self.history_source,
            "runtime_seconds": round(self.runtime_seconds, 2),
            "series": [p.to_dict() for p in self.series],
            "alarms": [a.to_dict() for a in self.alarms],
            "stress_worst": [[t.isoformat(), s] for t, s in self.stress_worst],
            "thresholds": self.thresholds,
            "final_status": self.final_status,
            "counts": self.counts,
            "notes": self.notes,
            "signal_reference_usdt": self.signal_reference_usdt,
            "rebase_factors": self.rebase_factors,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> ReplayResult:
        return cls(
            scenario=d["scenario"],
            run_id=d["run_id"],
            seed=int(d["seed"]),
            start_time=datetime.fromisoformat(d["start_time"]),
            end_time=datetime.fromisoformat(d["end_time"]),
            epochs=int(d["epochs"]),
            full_scenario_epochs=int(d["full_scenario_epochs"]),
            price_source=d["price_source"],
            history_source=d["history_source"],
            runtime_seconds=float(d["runtime_seconds"]),
            series=[SeriesPoint.from_dict(p) for p in d.get("series", [])],
            alarms=[AlarmEvent.from_dict(a) for a in d.get("alarms", [])],
            stress_worst=[(datetime.fromisoformat(t), s) for t, s in d.get("stress_worst", [])],
            thresholds=dict(d.get("thresholds", {})),
            final_status=dict(d.get("final_status", {})),
            counts=dict(d.get("counts", {})),
            notes=list(d.get("notes", [])),
            signal_reference_usdt=dict(d.get("signal_reference_usdt", {})),
            rebase_factors=dict(d.get("rebase_factors", {})),
        )

    def save(self, path: Path | str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8",
        )

    @classmethod
    def load(cls, path: Path | str) -> ReplayResult:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


class RebasedPriceSeries:
    """Price series scaled so the first frame equals the seed reference prices.

    seed.yaml prices the balance sheet at hypothetical levels (USDT/TRY = 35,
    BTC = 100,000 USDT) while the 2022–2023 crisis series start at e.g. USDT/TRY 18.6.
    Replaying raw levels would shrink every crypto balance against the fixed TRY bank
    balances and make the seed's designed ratios (FTX = 2.48× equity) meaningless.
    Every pair is multiplied by a constant ``reference / first_price``: relative moves
    (returns, depegs, crashes) are preserved exactly, only the level is re-based.
    Pairs without a seed reference (LUNA, UST) keep their USDT level.
    """

    def __init__(self, inner: Any, first_frame: PriceFrame, seed_path: Path = SEED_PATH) -> None:
        refs = yaml.safe_load(seed_path.read_text(encoding="utf-8"))["reference_prices_try"]
        usdt_ref = Decimal(str(refs["USDT"]))
        self.inner = inner
        self.factors: dict[tuple[str, str], Decimal] = {}
        for (asset, quote), px in sorted(first_frame.prices.items()):
            if px <= 0:
                continue
            if (asset, quote) == ("USDT", "TRY"):
                self.factors[(asset, quote)] = usdt_ref / px
            elif quote == "USDT" and asset in refs:
                self.factors[(asset, quote)] = (Decimal(str(refs[asset])) / usdt_ref) / px
        self.source = f"{getattr(inner, 'source', 'unknown')}+rebased"

    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        frame = self.inner.get_frame(epoch_time)
        prices = {
            pair: (px * self.factors[pair]).quantize(Decimal("0.00000001"))
            if pair in self.factors
            else px
            for pair, px in frame.prices.items()
        }
        return PriceFrame(frame.epoch_time, prices, frame.derived_pairs, source=self.source)

    def factors_dict(self) -> dict[str, str]:
        return {
            f"{a}/{q}": str(f.quantize(Decimal("0.00000001")))
            for (a, q), f in sorted(self.factors.items())
        }


class _SteppingRunner(SimulatorRunner):
    """`SimulatorRunner` driven one epoch at a time (same publish/barrier code paths)."""

    def step(self, epoch_time: datetime) -> tuple[PriceFrame, int]:
        frame = self.price_series.get_frame(epoch_time)
        bundle = self.generator.generate_epoch(epoch_time, frame)
        self._publish_all(STREAM_PRICES, bundle.price_events)
        self._publish_all(STREAM_TRANSFERS, bundle.transfer_events)
        self._publish_all(STREAM_TRADES, bundle.trade_events)
        self._publish_barriers(epoch_time)
        return frame, len(bundle.transfer_events) + len(bundle.trade_events)


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _path(obj: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(obj, Mapping):
            return None
        obj = obj.get(part)
    return obj


def extract_point(payload: Mapping[str, Any]) -> tuple[SeriesPoint, str | None]:
    """Per-epoch values used by the measurements (from one `metrics` message payload)."""
    m = payload.get("metrics") or {}
    as_of = datetime.fromisoformat(payload["as_of"])
    equity = _dec(_path(m, "valuation.house_equity_try"))
    es = _dec(_path(m, "market_risk.var.historical.es_try"))
    values: dict[str, Decimal | None] = {
        "house_equity_try": equity,
        "total_assets_try": _dec(_path(m, "valuation.total_assets_try")),
        "lcr": _dec(_path(m, "lcr.lcr")),
        "cp_max_exposure_to_equity": _dec(_path(m, "counterparty.max_exposure_to_equity")),
        "cp_max_share": _dec(_path(m, "counterparty.max_share_of_total_assets")),
        "hhi": _dec(_path(m, "counterparty.hhi")),
        "stress_loss_to_equity": _dec(_path(m, "stress.worst_loss_to_equity")),
        "stress_full_loss_to_equity": _dec(_path(m, "stress.worst_full_loss_to_equity")),
        "es_to_equity": (es / equity).quantize(Decimal("0.00000001"))
        if es is not None and equity is not None and equity > 0
        else None,
        "stale": Decimal(1) if payload.get("stale") else Decimal(0),
    }
    worst = _path(m, "stress.worst_scenario") if "stress" in m else None
    return SeriesPoint(as_of=as_of, values=values), worst


def derived_seed(scenario: ScenarioConfig, work_dir: Path) -> Path:
    """seed.yaml re-dated to one minute before the scenario start."""
    data = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
    data["seed_event_time"] = (scenario.start_time - timedelta(minutes=1)).isoformat()
    data["idempotency_key"] = f"genesis-demoborsa-seed-v1-{scenario.name}"
    work_dir.mkdir(parents=True, exist_ok=True)
    path = work_dir / f"seed-{scenario.name}.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def reset_database(dsn: str, seed_path: Path) -> None:
    from limits.store import apply_week5_migrations

    apply_week5_migrations(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE TABLE " + ", ".join(_TABLES) + " RESTART IDENTITY CASCADE")
    bootstrap_week2_accounts(dsn, seed_path=seed_path, locations_path=LOCATIONS_PATH)


def stress_config_for(
    base: StressConfig, spec: ScenarioBacktestSpec, first_frame: PriceFrame
) -> tuple[StressConfig, dict[str, str]]:
    """Optionally re-base counterparty-signal reference prices to the scenario start."""
    refs: dict[str, str] = {}
    if spec.stress_signal_reference != "scenario_start":
        for sig in base.signals:
            if sig.native_token and sig.reference_price_usdt is not None:
                refs[sig.native_token] = str(sig.reference_price_usdt)
        return base, refs
    signals = []
    for sig in base.signals:
        px = first_frame.prices.get((sig.native_token, "USDT")) if sig.native_token else None
        if px is not None and px > 0:
            sig = dataclasses.replace(sig, reference_price_usdt=px)
        if sig.native_token and sig.reference_price_usdt is not None:
            refs[sig.native_token] = str(sig.reference_price_usdt)
        signals.append(sig)
    return dataclasses.replace(base, signals=tuple(signals)), refs


# --------------------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------------------


class ReplayHarness:
    """Runs scenarios end-to-end against an isolated DB / Redis db, one run_id each."""

    def __init__(
        self,
        config: BacktestConfig,
        *,
        dsn: str | None = None,
        work_dir: Path | None = None,
        events_per_day: int | None = None,
    ) -> None:
        self.config = config
        self.dsn = dsn or ensure_test_database(config.admin_dsn, config.database)
        self.work_dir = work_dir or (REPO_ROOT / "backtest" / ".work")
        self.events_per_day = events_per_day

    def run(
        self,
        scenario: ScenarioConfig | str,
        *,
        max_epochs: int | None = None,
        seed: int | None = None,
        chunk_epochs: int = 15,
        run_id: str | None = None,
        progress_every: int = 0,
    ) -> ReplayResult:
        sc = self.resolve_scenario(scenario)
        spec = self.config.scenario(sc.name)
        seed = self.config.seed if seed is None else seed
        run_id = run_id or f"bt-{sc.name}-s{seed}"
        started = time.monotonic()
        notes: list[str] = []

        seed_path = derived_seed(sc, self.work_dir)
        reset_database(self.dsn, seed_path)
        rclient = redis.Redis.from_url(self.config.redis_url)
        stream = StreamClient(rclient, run_id=run_id)
        rclient.delete(*[stream.stream_key(k) for k in RUN_SCOPED_KEYS])

        price_series, price_source, data_notes = scenario_price_series(
            sc, self.config.cache_dir, allow_download=self.config.allow_download, seed=seed
        )
        notes.extend(data_notes)
        epochs = list(sc.iter_epochs(max_epochs=max_epochs))
        if not epochs:
            raise ValueError("scenario has no epochs")
        rebase_factors: dict[str, str] = {}
        inner_series = price_series
        rebased: Any = None
        if self.config.rebase_prices_to_seed:
            rebased = RebasedPriceSeries(price_series, price_series.get_frame(epochs[0]))
            rebase_factors = rebased.factors_dict()
            price_series = rebased
            price_source += "+rebased_to_seed"

        generator = TrafficGenerator(
            sc, seed=seed, run_id=run_id, seed_path=seed_path,
            events_per_day_override=self.events_per_day,
        )
        runner = _SteppingRunner(
            sc, price_series, generator, stream, mode="replay", speed=None,
            backpressure_enabled=False,
        )
        first_frame = price_series.get_frame(epochs[0])

        stress_cfg, refs = stress_config_for(load_stress_config(), spec, first_frame)
        market_cfg = build_market_config(profile=self.config.market_risk_profile)
        # Our StressProvider carries the per-scenario signal reference; if default_providers
        # already registers one (Week 5 wiring), it is replaced.
        providers = [p for p in default_providers(dsn=self.dsn) if p.name != "stress"]
        providers.append(StressProvider(dsn=self.dsn, config=stress_cfg))

        writer_redis = redis.Redis.from_url(self.config.redis_url)
        writer = LedgerWriter(
            self.dsn, writer_redis, run_id=run_id, consumer_name=f"{run_id}-writer",
            config=WriterConfig(batch_size=5000, flush_interval_ms=0, block_ms=0),
        )
        risk = RiskEngine(
            stream_client=stream, dsn=self.dsn, market_config=market_cfg,
            pricing_config_path=PRICING_PATH, consumer_name=f"{run_id}-risk",
            providers=providers,
        )
        risk.initialize()
        history_source, hist_notes = self._preload_history(
            risk, sc, first_frame, market_cfg, seed,
            archive=price_source.startswith("binance_archive"),
            factors=rebased.factors if self.config.rebase_prices_to_seed else {},
        )
        notes.extend(hist_notes)
        limits = LimitEngineAdapter(
            stream_client=stream, dsn=self.dsn, consumer_name=f"{run_id}-limits"
        )

        series: list[SeriesPoint] = []
        alarms: list[AlarmEvent] = []
        stress_worst: list[tuple[datetime, str | None]] = []
        counts = {"ledger_events": 0, "metrics_messages": 0, "hourly_runs": 0}

        def drain_downstream() -> None:
            writer.process_available(autoclaim=False)
            for _ in range(1000):
                results = risk.process_once(count=5000)
                if not results:
                    break
                for res in results:
                    counts["metrics_messages"] += 1
                    if res.hourly:
                        counts["hourly_runs"] += 1
                    point, worst = extract_point(res.payload)
                    series.append(point)
                    if "stress" in (res.payload.get("metrics") or {}):
                        stress_worst.append((point.as_of, worst))
            alarms.extend(limits.drain())

        try:
            for i, t in enumerate(epochs):
                _frame, n = runner.step(t)
                counts["ledger_events"] += n
                if (i + 1) % chunk_epochs == 0 or i == len(epochs) - 1:
                    drain_downstream()
                if progress_every and (i + 1) % progress_every == 0:
                    logger.info(
                        "%s: %d/%d epochs (%.1fs)", sc.name, i + 1, len(epochs),
                        time.monotonic() - started,
                    )
            for _ in range(5):
                if risk.last_epoch is not None and risk.last_epoch >= epochs[-1]:
                    break
                drain_downstream()
            if risk.last_epoch is None or risk.last_epoch < epochs[-1]:
                notes.append(f"risk-engine stopped at {risk.last_epoch} < {epochs[-1]}")
            thresholds = limits.thresholds()
            final_status = {
                k: {"colour": v.get("colour"), "status": v.get("status")}
                for k, v in limits.status().items()
            }
            if writer.has_late_events:
                notes.append("ledger-writer reported late events (DLQ)")
            if isinstance(inner_series, GapFilledPriceSeries):
                notes.extend(inner_series.describe_fills())
        finally:
            risk.close()
            writer.close()
            writer_redis.close()
            rclient.close()

        series.sort(key=lambda p: p.as_of)
        return ReplayResult(
            scenario=sc.name,
            run_id=run_id,
            seed=seed,
            start_time=epochs[0],
            end_time=epochs[-1],
            epochs=len(epochs),
            full_scenario_epochs=sc.total_epochs(),
            price_source=price_source,
            history_source=history_source,
            runtime_seconds=time.monotonic() - started,
            series=series,
            alarms=sorted(alarms, key=lambda a: (a.as_of, a.limit_id)),
            stress_worst=stress_worst,
            thresholds=thresholds,
            final_status=final_status,
            counts=counts,
            notes=notes,
            signal_reference_usdt=refs,
            rebase_factors=rebase_factors,
        )

    def resolve_scenario(self, scenario: ScenarioConfig | str) -> ScenarioConfig:
        """Scenario YAML by name, or a backtest-config derived window (`base_scenario`)."""
        if isinstance(scenario, ScenarioConfig):
            return scenario
        spec = self.config.scenario(scenario)
        if spec.base_scenario is None:
            return load_scenario(scenario)
        base = load_scenario(spec.base_scenario)
        shocks = base.shocks
        if spec.remove_frozen_accounts:
            shocks = tuple(dataclasses.replace(sh, frozen_accounts=()) for sh in shocks)
        return dataclasses.replace(
            base,
            name=scenario,
            description=spec.description or base.description,
            start_time=spec.window_start or base.start_time,
            end_time=spec.window_end or base.end_time,
            shocks=shocks,
        )

    def _preload_history(
        self,
        risk: RiskEngine,
        sc: ScenarioConfig,
        frame: PriceFrame,
        market_cfg: Any,
        seed: int,
        *,
        archive: bool = False,
        factors: Mapping[tuple[str, str], Decimal] | None = None,
    ) -> tuple[str, list[str]]:
        notes: list[str] = []
        usdt_try = frame.prices.get(("USDT", "TRY"))
        if usdt_try is None or self.config.history_days <= 0:
            return "none", notes
        days = self.config.history_days
        if archive and market_cfg.sample_period_minutes == 60:
            by_asset = {
                ("USDT" if pair == ("USDT", "TRY") else pair[0]): f
                for pair, f in (factors or {}).items()
            }
            try:
                hist, notes = archive_pre_scenario_history(
                    sc, self.config.cache_dir, days=days, sample_minutes=60,
                    factors=by_asset, allow_download=self.config.allow_download,
                )
                for asset, pts in sorted(hist.items()):
                    risk.price_history.extend(asset, pts)
                return f"binance_archive_1h({days}d, rebased)", notes
            except Exception as exc:  # noqa: BLE001 - offline -> synthetic history
                notes.append(f"hourly archive history unavailable ({exc}); synthetic used")
                logger.warning("hourly history for %s unavailable: %s", sc.name, exc)
        start_usdt = {a: px for (a, q), px in frame.prices.items() if q == "USDT"}
        hist = pre_scenario_history(
            sc.start_time - timedelta(minutes=market_cfg.sample_period_minutes),
            start_usdt,
            usdt_try,
            days=days,
            sample_minutes=market_cfg.sample_period_minutes,
            seed=seed,
        )
        for asset, pts in sorted(hist.items()):
            risk.price_history.extend(asset, pts)
        return f"synthetic_pre_scenario({days}d,{market_cfg.sample_period_minutes}m)", notes


def run_scenarios(
    harness: ReplayHarness,
    names: Iterable[str],
    *,
    max_epochs: Mapping[str, int | None] | None = None,
    out_dir: Path | None = None,
) -> dict[str, ReplayResult]:
    results: dict[str, ReplayResult] = {}
    for name in names:
        res = harness.run(name, max_epochs=(max_epochs or {}).get(name), progress_every=720)
        if out_dir is not None:
            res.save(out_dir / f"{name}.json")
        results[name] = res
    return results


__all__: Sequence[str] = (
    "ReplayHarness",
    "ReplayResult",
    "derived_seed",
    "extract_point",
    "reset_database",
    "run_scenarios",
    "stress_config_for",
)
