"""Streaming valuation service reading Redis Streams (`prices`, `ledger_committed`)."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import redis

from events.envelope import EventEnvelope
from events.streams import (
    CG_RISK,
    PX_LAST_KEY,
    STREAM_LEDGER_COMMITTED,
    STREAM_PRICES,
    StreamClient,
)
from valuation.models import PricePoint, ValuationSnapshot
from valuation.mtm import DEFAULT_PRICING_CONFIG_PATH, MarkToMarketEngine

logger = logging.getLogger(__name__)

DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://risk:riskpass@localhost:5432/demoborsa_risk",
)
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

EpochCallback = Callable[[ValuationSnapshot], None]


class ValuationService:
    """Consumes `prices` and `ledger_committed` under `cg:risk` and maintains MTM + `px:last`.

    Batch-size independence (NFR-3): every epoch `E` is valued with exactly the ledger
    state of the first `ledger_committed` batch whose watermark reaches `E`, no matter how
    many messages one XREADGROUP returns. `ledger_committed` entries are queued and a
    batch is applied only after (a) the price barrier has reached the current ledger
    watermark, so every epoch `<= watermark` is known, and (b) all epochs that are ready
    under the current state have been fully processed, including `epoch_callback`
    (the risk-engine's metric providers). Prices need no such ordering: valuation of `E`
    only uses ticks with `event_time <= E`.

    Entries are XACKed only after the whole call succeeded (epoch callbacks included);
    a failing callback leaves the epoch pending and its entries unacknowledged, so it is
    retried on the next call (processing is idempotent).
    """

    def __init__(
        self,
        *,
        stream_client: StreamClient,
        dsn: str | None = DEFAULT_DSN,
        engine: MarkToMarketEngine | None = None,
        pricing_config_path: Path | str = DEFAULT_PRICING_CONFIG_PATH,
        consumer_name: str = "valuation-1",
        epoch_callback: EpochCallback | None = None,
    ) -> None:
        self.stream_client = stream_client
        self.dsn = dsn
        self.consumer_name = consumer_name.strip() or "valuation-1"
        self.engine = engine or MarkToMarketEngine(
            pricing_config_path=pricing_config_path
        )
        self.snapshots: list[ValuationSnapshot] = []
        self.latest_snapshot: ValuationSnapshot | None = None
        self._px_last_order: dict[str, tuple[datetime, int]] = {}
        self._initialized = False
        self.epoch_callback = epoch_callback
        self._deferred_ledger: deque[tuple[str, EventEnvelope]] = deque()
        self._unacked: dict[str, list[str]] = {}

    def initialize(self, *, load_prices_from_pg: bool = False) -> None:
        """Ensure `cg:risk` consumer groups exist and load initial ledger state from PG."""
        self.stream_client.ensure_group(STREAM_PRICES, CG_RISK, start_id="0")
        self.stream_client.ensure_group(STREAM_LEDGER_COMMITTED, CG_RISK, start_id="0")
        if self.dsn is not None:
            self.engine.load_from_ledger(self.dsn)
            if load_prices_from_pg:
                self.engine.load_prices_from_db(self.dsn)
                for pt in self.engine.latest_price_points().values():
                    self._write_px_last(pt)
        self._initialized = True

    def _px_last_redis_key(self) -> str:
        return self.stream_client.stream_key(PX_LAST_KEY)

    def _write_px_last(self, point: PricePoint) -> None:
        """Write latest price for `point.pair` to Redis hash `px:last` (scoped by run_id)."""
        pair = point.pair
        order_key = (point.event_time, point.seq)
        prev_order = self._px_last_order.get(pair)
        if prev_order is not None and order_key < prev_order:
            return

        payload = point.to_dict()
        # Attach TRY price if resolvable without ever using float
        if point.quote_asset == "TRY":
            payload["price_try"] = str(point.price)
        elif point.quote_asset == "USDT":
            latest_points = self.engine.latest_price_points()
            usdt_try_pt = latest_points.get("USDT/TRY")
            if usdt_try_pt is not None:
                payload["price_try"] = str(point.price * usdt_try_pt.price)
            else:
                payload["price_try"] = None
        else:
            payload["price_try"] = None

        redis_key = self._px_last_redis_key()
        self.stream_client.redis.hset(
            redis_key,
            pair,
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
        )
        self._px_last_order[pair] = order_key

        # If USDT/TRY updated, refresh price_try for all existing USDT-quoted pairs in px:last
        if pair == "USDT/TRY":
            self._refresh_usdt_pair_try_prices(point.price)

    def _refresh_usdt_pair_try_prices(self, usdt_try_price: Decimal) -> None:
        redis_key = self._px_last_redis_key()
        for pair, pt in self.engine.latest_price_points().items():
            if pt.quote_asset != "USDT" or pair == "USDT/TRY":
                continue
            payload = pt.to_dict()
            payload["price_try"] = str(pt.price * usdt_try_price)
            self.stream_client.redis.hset(
                redis_key,
                pair,
                json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
            )

    def _handle_price_entry(self, envelope: EventEnvelope) -> None:
        point = self.engine.ingest_price_event(envelope)
        if point is not None:
            self._write_px_last(point)

    def _route_to_dlq(
        self, stream_name: str, msg_id: str, envelope: EventEnvelope, exc: Exception
    ) -> None:
        logger.error(
            "Invalid message on stream %s id=%s: %s; routing to DLQ",
            stream_name,
            msg_id,
            exc,
        )
        self.stream_client.publish_dlq(
            "validation",
            envelope,
            str(exc),
            source_stream=stream_name,
            source_message_id=msg_id,
        )

    def _mark_for_ack(self, stream_name: str, msg_id: str) -> None:
        self._unacked.setdefault(stream_name, []).append(msg_id)

    def _flush_acks(self) -> None:
        for stream_name, msg_ids in self._unacked.items():
            if msg_ids:
                self.stream_client.ack(stream_name, CG_RISK, *dict.fromkeys(msg_ids))
        self._unacked = {}

    def _emit_ready_epochs(self, out: list[ValuationSnapshot]) -> None:
        """Value and fully process every epoch ready under the *current* ledger state."""
        for epoch in self.engine.ready_epochs():
            snapshot = self.engine.compute_valuation(epoch)
            if self.epoch_callback is not None:
                self.epoch_callback(snapshot)
            self.engine.mark_epoch_evaluated(epoch)
            self.snapshots.append(snapshot)
            self.latest_snapshot = snapshot
            out.append(snapshot)

    def _ledger_batch_applicable(self) -> bool:
        """A queued batch may advance the ledger once all epochs <= current watermark are known."""
        wm = self.engine.ledger_watermark
        if wm is None:
            return True
        barrier = self.engine.price_barrier
        return barrier is not None and barrier >= wm

    def _drain_ledger(self, out: list[ValuationSnapshot]) -> None:
        while self._deferred_ledger and self._ledger_batch_applicable():
            self._emit_ready_epochs(out)
            msg_id, envelope = self._deferred_ledger[0]
            try:
                self.engine.apply_ledger_committed(envelope.payload, dsn=self.dsn)
            except (ValueError, KeyError) as exc:
                self._route_to_dlq(STREAM_LEDGER_COMMITTED, msg_id, envelope, exc)
            self._deferred_ledger.popleft()
            self._mark_for_ack(STREAM_LEDGER_COMMITTED, msg_id)

    def _process_entries(
        self,
        entries: Sequence[tuple[str, str, EventEnvelope]],
    ) -> list[ValuationSnapshot]:
        queued = {mid for mid, _env in self._deferred_ledger}
        for stream_name, msg_id, envelope in entries:
            if stream_name == STREAM_LEDGER_COMMITTED:
                if msg_id not in queued:
                    self._deferred_ledger.append((msg_id, envelope))
                    queued.add(msg_id)
                continue
            try:
                if stream_name == STREAM_PRICES:
                    self._handle_price_entry(envelope)
                else:
                    logger.debug("Ignoring unknown stream %s message %s", stream_name, msg_id)
            except (ValueError, KeyError) as exc:
                self._route_to_dlq(stream_name, msg_id, envelope, exc)
            self._mark_for_ack(stream_name, msg_id)

        new_snapshots: list[ValuationSnapshot] = []
        self._drain_ledger(new_snapshots)
        self._emit_ready_epochs(new_snapshots)
        self._flush_acks()
        return new_snapshots

    def recover_pending(self, count: int = 500) -> list[ValuationSnapshot]:
        """Re-read and process unacknowledged pending messages for this consumer."""
        if not self._initialized:
            self.initialize()
        entries = self.stream_client.read_group(
            streams={STREAM_PRICES: "0", STREAM_LEDGER_COMMITTED: "0"},
            group=CG_RISK,
            consumer=self.consumer_name,
            count=count,
            block_ms=0,
        )
        return self._process_entries(entries)

    def process_once(
        self,
        *,
        count: int = 500,
        block_ms: int = 0,
    ) -> list[ValuationSnapshot]:
        """Read new stream events under `cg:risk`, update MTM & `px:last`, and XACK."""
        if not self._initialized:
            self.initialize()

        entries = self.stream_client.read_group(
            streams={STREAM_PRICES: ">", STREAM_LEDGER_COMMITTED: ">"},
            group=CG_RISK,
            consumer=self.consumer_name,
            count=count,
            block_ms=block_ms,
        )
        # Even without new entries, queued ledger batches or a previously failed epoch
        # callback may now be processable.
        return self._process_entries(entries)

    def get_px_last(self) -> dict[str, dict[str, Any]]:
        """Read back all entries currently cached in Redis `px:last` hash."""
        raw = self.stream_client.redis.hgetall(self._px_last_redis_key())
        result: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            key_str = k.decode("utf-8") if isinstance(k, bytes) else str(k)
            val_str = v.decode("utf-8") if isinstance(v, bytes) else str(v)
            result[key_str] = json.loads(val_str)
        return result


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint for running the streaming valuation service."""
    parser = argparse.ArgumentParser(description="DemoBorsa Mark-to-Market valuation service")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="PostgreSQL DSN")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default="live", help="Stream run_id scope")
    parser.add_argument("--consumer", default="valuation-1", help="Consumer name in cg:risk")
    parser.add_argument("--config", default=str(DEFAULT_PRICING_CONFIG_PATH), help="Path to pricing.yaml")
    parser.add_argument("--block-ms", type=int, default=200, help="XREADGROUP block duration (ms)")
    parser.add_argument("--once", action="store_true", help="Process available messages once and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    redis_client = redis.Redis.from_url(args.redis_url)
    stream_client = StreamClient(redis_client=redis_client, run_id=args.run_id)
    service = ValuationService(
        stream_client=stream_client,
        dsn=args.dsn,
        pricing_config_path=args.config,
        consumer_name=args.consumer,
    )
    service.initialize(load_prices_from_pg=True)

    try:
        recovered = service.recover_pending()
        if recovered:
            logger.info("Recovered %d valuation snapshot(s) from pending", len(recovered))
        while True:
            snaps = service.process_once(block_ms=0 if args.once else args.block_ms)
            for snap in snaps:
                logger.info(
                    "Valuation as_of=%s assets=%s liab=%s equity=%s stale=%s",
                    snap.as_of.isoformat(),
                    snap.total_assets_try,
                    snap.customer_liabilities_try,
                    snap.house_equity_try,
                    sorted(snap.stale_inputs),
                )
            if args.once:
                break
            if not snaps:
                time.sleep(0.05)
    finally:
        redis_client.close()


if __name__ == "__main__":
    main()
