"""Watermark-based backpressure: never run more than K epochs ahead of the ledger.

Implements SYSTEM_DESIGN.md §2.5 item 7. The simulator may only emit epoch ``E`` when
``E <= ledger_watermark + K * epoch_seconds``. The watermark is learned from the
``ledger_committed`` stream (consumer group ``cg:sim``); every consumed message is
XACKed after its watermark has been folded into ``ledger_watermark``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from events.envelope import EventEnvelope, parse_aware_utc
from events.streams import CG_SIM, STREAM_LEDGER_COMMITTED, StreamClient

logger = logging.getLogger(__name__)

DEFAULT_MAX_LAG_EPOCHS = 5
DEFAULT_TIMEOUT_S = 30.0


class BackpressureTimeoutError(TimeoutError):
    """Raised when the ledger watermark fails to advance within the allowed timeout."""


class BackpressureController:
    """Track the committed ledger watermark and gate epoch emission on it."""

    def __init__(
        self,
        stream_client: StreamClient,
        *,
        group: str = CG_SIM,
        consumer: str = "sim-1",
        start_id: str = "0",
        claim_min_idle_ms: int = 30_000,
        read_count: int = 500,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.streams = stream_client
        self.group = group
        self.consumer = consumer
        self.start_id = start_id
        self.claim_min_idle_ms = claim_min_idle_ms
        self.read_count = read_count
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self.ledger_watermark: datetime | None = None
        self.messages_acked = 0
        self._initialized = False

    # -- setup / recovery ----------------------------------------------------------

    def initialize(self) -> None:
        """Create ``cg:sim`` idempotently and recover pending ``ledger_committed`` entries."""
        if self._initialized:
            return
        self.streams.ensure_group(STREAM_LEDGER_COMMITTED, self.group, start_id=self.start_id)
        self._initialized = True
        # Entries stranded by a crashed simulator consumer.
        claimed = self.streams.autoclaim_raw(
            STREAM_LEDGER_COMMITTED,
            self.group,
            self.consumer,
            min_idle_ms=self.claim_min_idle_ms,
        )
        self._consume([(mid, fields) for mid, fields, _ in claimed])
        # Our own consumer's pending list (delivered before a restart, never acked).
        self._drain(cursor="0", block_ms=0)

    # -- watermark tracking --------------------------------------------------------

    @staticmethod
    def _parse_watermark(fields: dict[str, str]) -> datetime | None:
        try:
            env = EventEnvelope.from_redis_fields(fields)
        except (KeyError, ValueError) as exc:
            logger.warning("unparseable ledger_committed entry: %s", exc)
            return None
        raw = env.payload.get("watermark")
        try:
            return parse_aware_utc(raw, "watermark") if raw else env.event_time
        except ValueError:
            return env.event_time

    def _observe(self, watermark: datetime | None) -> None:
        if watermark is None:
            return
        if self.ledger_watermark is None or watermark > self.ledger_watermark:
            self.ledger_watermark = watermark

    def _consume(self, entries: list[tuple[str, dict[str, str]]]) -> int:
        if not entries:
            return 0
        for _, fields in entries:
            self._observe(self._parse_watermark(fields))
        ids = [mid for mid, _ in entries]
        self.messages_acked += self.streams.ack(STREAM_LEDGER_COMMITTED, self.group, *ids)
        return len(entries)

    def _drain(self, *, cursor: str, block_ms: int) -> int:
        total = 0
        first = True
        while True:
            raw = self.streams.read_group_raw(
                {STREAM_LEDGER_COMMITTED: cursor},
                self.group,
                self.consumer,
                count=self.read_count,
                block_ms=block_ms if first else 0,
            )
            first = False
            got = self._consume([(mid, fields) for _, mid, fields in raw])
            total += got
            if got < self.read_count:
                return total

    def poll_watermark(self, block_ms: int = 0) -> datetime | None:
        """Drain available ``ledger_committed`` messages, ack them, return the watermark."""
        self.initialize()
        self._drain(cursor=">", block_ms=block_ms)
        return self.ledger_watermark

    # -- gating --------------------------------------------------------------------

    def current_lag_epochs(
        self,
        epoch_time: datetime,
        *,
        epochs_emitted: int,
        epoch_seconds: int = 60,
    ) -> int:
        """Epochs between ``epoch_time`` and the committed watermark (in-flight if unknown)."""
        if self.ledger_watermark is None:
            return epochs_emitted
        delta = (epoch_time - self.ledger_watermark).total_seconds()
        return max(0, int(delta // epoch_seconds))

    def is_allowed(
        self,
        epoch_time: datetime,
        *,
        epochs_emitted: int,
        epoch_seconds: int = 60,
        max_lag_epochs: int = DEFAULT_MAX_LAG_EPOCHS,
    ) -> bool:
        if self.ledger_watermark is None:
            return epochs_emitted < max_lag_epochs
        horizon = self.ledger_watermark + timedelta(seconds=max_lag_epochs * epoch_seconds)
        return epoch_time <= horizon

    def wait_until_allowed(
        self,
        epoch_time: datetime,
        *,
        epochs_emitted: int,
        epoch_seconds: int = 60,
        max_lag_epochs: int = DEFAULT_MAX_LAG_EPOCHS,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        poll_interval_s: float = 0.01,
    ) -> int:
        """Block until ``epoch_time`` is within K epochs of the watermark; return lag.

        Raises:
            BackpressureTimeoutError: the watermark did not advance far enough within
                ``timeout_s`` seconds.
        """
        if max_lag_epochs < 1:
            raise ValueError("max_lag_epochs must be >= 1")
        epoch_time = parse_aware_utc(epoch_time, "epoch_time")
        kwargs = {
            "epochs_emitted": epochs_emitted,
            "epoch_seconds": epoch_seconds,
        }
        self.poll_watermark(block_ms=0)
        deadline = self._monotonic() + timeout_s
        while not self.is_allowed(epoch_time, max_lag_epochs=max_lag_epochs, **kwargs):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise BackpressureTimeoutError(
                    f"ledger watermark {self.ledger_watermark and self.ledger_watermark.isoformat()}"
                    f" did not reach {epoch_time.isoformat()} - {max_lag_epochs} epochs"
                    f" within {timeout_s:.1f}s"
                )
            wait_s = min(poll_interval_s, remaining)
            block_ms = int(wait_s * 1000)
            if block_ms >= 1:
                self.poll_watermark(block_ms=block_ms)
            else:
                self._sleep(max(wait_s, 0.0))
                self.poll_watermark(block_ms=0)
        return self.current_lag_epochs(epoch_time, **kwargs)
