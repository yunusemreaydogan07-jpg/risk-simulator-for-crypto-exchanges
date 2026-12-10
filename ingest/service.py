"""Live market data ingest service writing price_ticks to Postgres and Redis Streams."""

from __future__ import annotations

import argparse
import logging
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import psycopg
import redis
import yaml
from psycopg.types.json import Jsonb

from events.envelope import EventEnvelope, parse_aware_utc
from events.streams import STREAM_PRICES, StreamClient
from ingest.aggregator import (
    DEFAULT_OUTLIER_DEVIATION_PCT,
    DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT,
    AggregatedPrice,
    OrderBookSummary,
    aggregate_quotes,
    summarize_orderbook,
)
from ingest.clients import (
    BinanceClient,
    OkxClient,
    PriceQuote,
    PriceSourceClient,
    PriceSourceError,
)

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PRICING_CONFIG_PATH = REPO_ROOT / "config" / "pricing.yaml"
DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://risk:riskpass@localhost:5432/demoborsa_risk",
)
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")


@dataclass
class PollResult:
    """Summary of one IngestService polling cycle."""

    event_time: datetime
    aggregated_prices: list[AggregatedPrice] = field(default_factory=list)
    orderbook_summaries: list[OrderBookSummary] = field(default_factory=list)
    db_inserted: int = 0
    published_message_ids: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


class IngestService:
    """Polls spot prices & orderbooks, filters outliers, and persists PG -> Redis.

    Invariant (`SYSTEM_DESIGN.md §2.2`): `ingest` NEVER computes TRY valuations;
    crypto/USDT pairs and `USDT/TRY` are persisted and published independently.
    """

    def __init__(
        self,
        *,
        dsn: str | None = DEFAULT_DSN,
        stream_client: StreamClient | None = None,
        clients: Sequence[PriceSourceClient] | Mapping[str, PriceSourceClient] | None = None,
        pricing_config_path: Path | str = DEFAULT_PRICING_CONFIG_PATH,
        pricing_config: Mapping[str, Any] | None = None,
        source_name: str = "ingest",
        enable_orderbook: bool = False,
    ) -> None:
        self.dsn = dsn
        self.stream_client = stream_client
        self.source_name = source_name.strip() or "ingest"
        self.enable_orderbook = enable_orderbook

        if clients is None:
            self.clients: list[PriceSourceClient] = [BinanceClient(), OkxClient()]
        elif isinstance(clients, Mapping):
            self.clients = list(clients.values())
        else:
            self.clients = list(clients)

        if pricing_config is not None:
            self.config = dict(pricing_config)
        else:
            cfg_path = Path(pricing_config_path)
            self.config = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}

        self.outlier_deviation_pct = Decimal(
            str(self.config.get("outlier_deviation_pct", DEFAULT_OUTLIER_DEVIATION_PCT))
        )
        self.two_source_max_spread_pct = Decimal(
            str(self.config.get("two_source_max_spread_pct", DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT))
        )
        self.depth_levels = int(self.config.get("depth_levels", 20))

        self._pairs: list[dict[str, Any]] = []
        for pair_cfg in self.config.get("usdt_pairs", []):
            self._pairs.append(dict(pair_cfg))
        fx_cfg = self.config.get("fx_pair")
        if isinstance(fx_cfg, Mapping):
            self._pairs.append(dict(fx_cfg))

        self._last_trusted_prices: dict[tuple[str, str], Decimal] = {}
        self._seq = 0

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _should_query_client(
        self,
        client: PriceSourceClient,
        pair_cfg: Mapping[str, Any],
    ) -> bool:
        if isinstance(client, OkxClient) and "okx_inst_id" in pair_cfg:
            return pair_cfg.get("okx_inst_id") is not None
        if isinstance(client, BinanceClient) and "binance_symbol" in pair_cfg:
            return pair_cfg.get("binance_symbol") is not None
        return True

    def _fetch_pair_quotes(
        self,
        pair_cfg: Mapping[str, Any],
        poll_time: datetime,
        *,
        pin_event_time: bool,
        errors: dict[str, str],
    ) -> list[PriceQuote]:
        asset = str(pair_cfg["asset"]).strip().upper()
        quote_asset = str(pair_cfg["quote"]).strip().upper()
        pair_label = f"{asset}/{quote_asset}"
        quotes: list[PriceQuote] = []

        for client in self.clients:
            if not self._should_query_client(client, pair_cfg):
                continue
            client_label = getattr(client, "source_name", type(client).__name__)
            try:
                quote = client.fetch_spot_price(asset, quote_asset)
            except (PriceSourceError, httpx.HTTPError, ValueError) as exc:
                errors[f"{pair_label}:{client_label}"] = str(exc)
                logger.warning("Price fetch failed for %s from %s: %s", pair_label, client_label, exc)
                continue

            if quote is None:
                continue

            if pin_event_time:
                quote = PriceQuote(
                    source=quote.source,
                    asset=quote.asset,
                    quote_asset=quote.quote_asset,
                    price=quote.price,
                    event_time=poll_time,
                    is_derived=quote.is_derived,
                )
            quotes.append(quote)

        return quotes

    def _persist_price_ticks(self, aggregated: Sequence[AggregatedPrice]) -> int:
        if not self.dsn or not aggregated:
            return 0

        inserted = 0
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                for agg in aggregated:
                    meta = {
                        "rejected_sources": agg.rejected_sources,
                        "single_source": agg.single_source,
                        "spread_warning": agg.spread_warning,
                        "raw_quotes": {k: str(v) for k, v in agg.raw_quotes.items()},
                    }
                    cur.execute(
                        """
                        INSERT INTO price_ticks (
                            source,
                            asset,
                            quote_asset,
                            event_time,
                            price,
                            sources,
                            is_derived,
                            metadata
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (source, asset, quote_asset, event_time) DO NOTHING
                        RETURNING id
                        """,
                        (
                            self.source_name,
                            agg.asset,
                            agg.quote_asset,
                            agg.event_time,
                            agg.price,
                            Jsonb(agg.accepted_sources),
                            agg.is_derived,
                            Jsonb(meta),
                        ),
                    )
                    if cur.fetchone() is not None:
                        inserted += 1
        return inserted

    def _publish_price_ticks(self, aggregated: Sequence[AggregatedPrice]) -> list[str]:
        if self.stream_client is None or not aggregated:
            return []

        msg_ids: list[str] = []
        for agg in aggregated:
            seq = self._next_seq()
            envelope = EventEnvelope(
                event_id=f"px-{self.source_name}-{agg.asset}-{agg.quote_asset}-{agg.event_time.isoformat()}",
                event_type="price_tick",
                event_time=agg.event_time,
                source=self.source_name,
                schema_version=1,
                seq=seq,
                run_id=self.stream_client.run_id,
                emitted_at=datetime.now(timezone.utc),
                payload={
                    "asset": agg.asset,
                    "quote_asset": agg.quote_asset,
                    "price": str(agg.price),
                    "sources": agg.accepted_sources,
                    "rejected_sources": agg.rejected_sources,
                    "is_derived": agg.is_derived,
                    "single_source": agg.single_source,
                    "spread_warning": agg.spread_warning,
                },
            )
            msg_ids.append(self.stream_client.publish(STREAM_PRICES, envelope))
        return msg_ids

    def _collect_and_publish_orderbooks(
        self,
        poll_time: datetime,
        *,
        pin_event_time: bool,
        errors: dict[str, str],
    ) -> tuple[list[OrderBookSummary], list[str]]:
        if not self.enable_orderbook:
            return [], []

        summaries: list[OrderBookSummary] = []
        msg_ids: list[str] = []
        for pair_cfg in self.config.get("usdt_pairs", []):
            asset = str(pair_cfg["asset"]).strip().upper()
            quote_asset = str(pair_cfg["quote"]).strip().upper()
            pair_label = f"{asset}/{quote_asset}"
            for client in self.clients:
                if not self._should_query_client(client, pair_cfg):
                    continue
                client_label = getattr(client, "source_name", type(client).__name__)
                try:
                    depth = client.fetch_orderbook(
                        asset, quote_asset, limit=self.depth_levels
                    )
                    if depth is None:
                        continue
                    summary = summarize_orderbook(depth)
                    if pin_event_time:
                        summary = OrderBookSummary(
                            source=summary.source,
                            asset=summary.asset,
                            quote_asset=summary.quote_asset,
                            event_time=poll_time,
                            best_bid=summary.best_bid,
                            best_ask=summary.best_ask,
                            mid=summary.mid,
                            spread_bps=summary.spread_bps,
                            bid_depth_usdt=summary.bid_depth_usdt,
                            ask_depth_usdt=summary.ask_depth_usdt,
                        )
                    summaries.append(summary)
                    if self.stream_client is not None:
                        seq = self._next_seq()
                        envelope = EventEnvelope(
                            event_id=(
                                f"ob-{summary.source}-{summary.asset}-{summary.quote_asset}-"
                                f"{summary.event_time.isoformat()}"
                            ),
                            event_type="orderbook_depth",
                            event_time=summary.event_time,
                            source=self.source_name,
                            schema_version=1,
                            seq=seq,
                            run_id=self.stream_client.run_id,
                            emitted_at=datetime.now(timezone.utc),
                            payload={
                                "exchange": summary.source,
                                "asset": summary.asset,
                                "quote_asset": summary.quote_asset,
                                "best_bid": str(summary.best_bid),
                                "best_ask": str(summary.best_ask),
                                "mid": str(summary.mid),
                                "spread_bps": str(summary.spread_bps),
                                "bid_depth_usdt": str(summary.bid_depth_usdt),
                                "ask_depth_usdt": str(summary.ask_depth_usdt),
                            },
                        )
                        msg_ids.append(self.stream_client.publish(STREAM_PRICES, envelope))
                    break
                except (PriceSourceError, httpx.HTTPError, ValueError) as exc:
                    errors[f"ob:{pair_label}:{client_label}"] = str(exc)
                    logger.warning(
                        "Orderbook fetch failed for %s from %s: %s",
                        pair_label,
                        client_label,
                        exc,
                    )
        return summaries, msg_ids

    def poll_once(self, event_time: datetime | None = None) -> PollResult:
        """Fetch quotes, aggregate with outlier filtering, write PG first, then XADD Redis."""
        pin_event_time = event_time is not None
        poll_time = (
            parse_aware_utc(event_time, "event_time")
            if event_time is not None
            else datetime.now(timezone.utc)
        )

        aggregated: list[AggregatedPrice] = []
        errors: dict[str, str] = {}

        for pair_cfg in self._pairs:
            asset = str(pair_cfg["asset"]).strip().upper()
            quote_asset = str(pair_cfg["quote"]).strip().upper()
            pair_key = (asset, quote_asset)
            quotes = self._fetch_pair_quotes(
                pair_cfg,
                poll_time,
                pin_event_time=pin_event_time,
                errors=errors,
            )
            if not quotes:
                if not pair_cfg.get("optional_live", False):
                    errors.setdefault(f"{asset}/{quote_asset}", "No quotes available from any source")
                continue

            agg = aggregate_quotes(
                quotes,
                outlier_deviation_pct=self.outlier_deviation_pct,
                two_source_max_spread_pct=self.two_source_max_spread_pct,
                last_trusted_price=self._last_trusted_prices.get(pair_key),
            )
            self._last_trusted_prices[pair_key] = agg.price
            aggregated.append(agg)

        # Double-write rule (SYSTEM_DESIGN.md §2.1): PostgreSQL FIRST, Redis XADD SECOND.
        db_inserted = self._persist_price_ticks(aggregated)
        published_ids = self._publish_price_ticks(aggregated)
        ob_summaries, ob_msg_ids = self._collect_and_publish_orderbooks(
            poll_time,
            pin_event_time=pin_event_time,
            errors=errors,
        )
        published_ids.extend(ob_msg_ids)

        return PollResult(
            event_time=poll_time,
            aggregated_prices=aggregated,
            orderbook_summaries=ob_summaries,
            db_inserted=db_inserted,
            published_message_ids=published_ids,
            errors=errors,
        )

    def publish_heartbeat(self, event_time: datetime | None = None) -> str:
        """Emit a liveness/barrier heartbeat envelope onto the prices stream."""
        if self.stream_client is None:
            raise RuntimeError("stream_client is required to publish heartbeat")
        ts = (
            parse_aware_utc(event_time, "event_time")
            if event_time is not None
            else datetime.now(timezone.utc)
        )
        seq = self._next_seq()
        envelope = EventEnvelope(
            event_id=f"hb-{self.source_name}-{ts.isoformat()}-{seq}",
            event_type="heartbeat",
            event_time=ts,
            source=self.source_name,
            schema_version=1,
            seq=seq,
            run_id=self.stream_client.run_id,
            emitted_at=datetime.now(timezone.utc),
            payload={"barrier_time": ts.isoformat()},
        )
        return self.stream_client.publish(STREAM_PRICES, envelope)

    def publish_epoch_end(self, event_time: datetime) -> str:
        """Emit an epoch_end barrier envelope onto the prices stream."""
        if self.stream_client is None:
            raise RuntimeError("stream_client is required to publish epoch_end")
        ts = parse_aware_utc(event_time, "event_time")
        seq = self._next_seq()
        envelope = EventEnvelope(
            event_id=f"epoch-{self.source_name}-{ts.isoformat()}-{seq}",
            event_type="epoch_end",
            event_time=ts,
            source=self.source_name,
            schema_version=1,
            seq=seq,
            run_id=self.stream_client.run_id,
            emitted_at=datetime.now(timezone.utc),
            payload={"barrier_time": ts.isoformat()},
        )
        return self.stream_client.publish(STREAM_PRICES, envelope)


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for running the market data ingest service."""
    parser = argparse.ArgumentParser(description="DemoBorsa market data ingest service")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="PostgreSQL DSN")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default="live", help="Stream run_id scope")
    parser.add_argument("--config", default=str(DEFAULT_PRICING_CONFIG_PATH), help="Path to pricing.yaml")
    parser.add_argument("--interval", type=float, default=None, help="Poll interval seconds")
    parser.add_argument("--once", action="store_true", help="Run a single poll + heartbeat and exit")
    parser.add_argument("--orderbook", action="store_true", help="Also fetch and publish orderbook depth")
    parser.add_argument("--max-polls", type=int, default=0, help="Stop after N polls (0 = unlimited)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    redis_client = redis.Redis.from_url(args.redis_url)
    stream_client = StreamClient(redis_client=redis_client, run_id=args.run_id)
    service = IngestService(
        dsn=args.dsn,
        stream_client=stream_client,
        pricing_config_path=args.config,
        enable_orderbook=args.orderbook,
    )

    poll_interval = (
        args.interval
        if args.interval is not None
        else float(service.config.get("poll_interval_seconds", 1.0))
    )

    polls = 0
    try:
        while True:
            result = service.poll_once()
            service.publish_heartbeat(result.event_time)
            polls += 1
            logger.info(
                "Ingest poll #%d: ticks=%d db_inserted=%d errors=%d",
                polls,
                len(result.aggregated_prices),
                result.db_inserted,
                len(result.errors),
            )
            if args.once or (args.max_polls > 0 and polls >= args.max_polls):
                break
            time.sleep(max(poll_interval, 0.05))
    finally:
        for client in service.clients:
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                close_fn()
        redis_client.close()


if __name__ == "__main__":
    main()
