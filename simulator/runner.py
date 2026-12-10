"""Replay/live epoch loop: prices → generator → Redis Streams, paced and backpressured.

Per epoch (SYSTEM_DESIGN.md §2.2, §2.5):

1. wait for the ledger watermark (``ledger_committed``) to be within K epochs;
2. fetch the epoch's ``PriceFrame`` and generate its ``EpochBundle``;
3. publish data events, then in-band barriers on every stream the simulator owns
   (``epoch_end`` on prices/transfers/trades in replay; ``heartbeat`` on
   transfers/trades in live mode, where ``prices`` belongs to ``ingest``);
4. pace against the wall clock.
"""

from __future__ import annotations

import dataclasses
import logging
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from types import FrameType
from typing import Literal

from events.envelope import EventEnvelope
from events.streams import (
    PX_LAST_KEY,
    STREAM_APPROVALS,
    STREAM_BREACHES,
    STREAM_DLQ,
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    STREAM_PRICES,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
)
from simulator.backpressure import BackpressureController
from simulator.clock import SimulationClock
from simulator.models import (
    EpochEventGenerator,
    PriceSeriesProvider,
    ReplayStats,
    ScenarioConfig,
)

logger = logging.getLogger(__name__)

RunMode = Literal["replay", "live"]

RUN_SCOPED_KEYS: tuple[str, ...] = (
    STREAM_PRICES,
    STREAM_TRANSFERS,
    STREAM_TRADES,
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    STREAM_BREACHES,
    STREAM_APPROVALS,
    STREAM_DLQ,
    PX_LAST_KEY,
)

REPLAY_BARRIER_STREAMS: tuple[str, ...] = (STREAM_PRICES, STREAM_TRANSFERS, STREAM_TRADES)
LIVE_BARRIER_STREAMS: tuple[str, ...] = (STREAM_TRANSFERS, STREAM_TRADES)


class SimulatorRunner:
    """Drive a scenario epoch by epoch onto Redis Streams (or count only in dry-run)."""

    def __init__(
        self,
        scenario: ScenarioConfig,
        price_series: PriceSeriesProvider,
        generator: EpochEventGenerator,
        stream_client: StreamClient | None = None,
        *,
        mode: RunMode = "replay",
        speed: float | None = 1440.0,
        max_lag_epochs: int = 5,
        backpressure_enabled: bool = True,
        backpressure_timeout_s: float = 30.0,
        clock: SimulationClock | None = None,
        backpressure: BackpressureController | None = None,
        source_name: str = "sim",
    ) -> None:
        if mode not in ("replay", "live"):
            raise ValueError(f"mode must be 'replay' or 'live', got {mode!r}")
        if max_lag_epochs < 1:
            raise ValueError("max_lag_epochs must be >= 1")
        self.scenario = scenario
        self.price_series = price_series
        self.generator = generator
        self.stream_client = stream_client
        self.mode: RunMode = mode
        self.max_lag_epochs = max_lag_epochs
        self.backpressure_enabled = backpressure_enabled
        self.backpressure_timeout_s = backpressure_timeout_s
        self.source_name = source_name
        self.clock = clock or SimulationClock(scenario.epoch_seconds, speed)
        if backpressure is None and stream_client is not None and backpressure_enabled:
            backpressure = BackpressureController(stream_client)
        self._backpressure = backpressure
        self._seq = 0
        self._stop = threading.Event()

    @property
    def run_id(self) -> str:
        if self.stream_client is not None:
            return self.stream_client.run_id
        return str(getattr(self.generator, "run_id", None) or "dry-run")

    # -- stream housekeeping -------------------------------------------------------

    def reset_run_streams(self, *, allow_live: bool = False) -> int:
        """Delete this run's stream/hash keys; refuses ``live`` unless ``allow_live``."""
        if self.stream_client is None:
            raise ValueError("reset_run_streams requires a stream_client")
        if self.stream_client.run_id == "live" and not allow_live:
            raise ValueError("refusing to delete live streams; pass allow_live=True to force")
        keys = [self.stream_client.stream_key(name) for name in RUN_SCOPED_KEYS]
        deleted = int(self.stream_client.redis.delete(*keys))
        logger.info("reset run %s: deleted %d keys", self.stream_client.run_id, deleted)
        return deleted

    # -- stop handling -------------------------------------------------------------

    def request_stop(self) -> None:
        """Ask the loop to stop after the current epoch (barriers stay consistent)."""
        self._stop.set()

    @property
    def stop_requested(self) -> bool:
        return self._stop.is_set()

    @contextmanager
    def handle_signals(self) -> Iterator[None]:
        """Map SIGINT/SIGTERM to ``request_stop`` for the duration of the block."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return

        def _handler(signum: int, _frame: FrameType | None) -> None:
            logger.info("signal %d received; stopping after current epoch", signum)
            self.request_stop()

        previous = {sig: signal.signal(sig, _handler) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for sig, prev in previous.items():
                signal.signal(sig, prev)

    # -- publishing ----------------------------------------------------------------

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _normalize(self, envelope: EventEnvelope, run_id: str) -> EventEnvelope:
        if envelope.run_id == run_id:
            return envelope
        return dataclasses.replace(envelope, run_id=run_id)

    def _publish_all(self, stream: str, events: list[EventEnvelope]) -> None:
        assert self.stream_client is not None
        run_id = self.stream_client.run_id
        for env in events:
            self.stream_client.publish(stream, self._normalize(env, run_id))

    def _barrier(self, stream: str, event_type: str, epoch_time: datetime) -> EventEnvelope:
        assert self.stream_client is not None
        iso = epoch_time.isoformat()
        return EventEnvelope(
            event_id=f"{event_type}-{self.source_name}-{stream}-{iso}",
            event_type=event_type,
            event_time=epoch_time,
            source=self.source_name,
            seq=self._next_seq(),
            run_id=self.stream_client.run_id,
            emitted_at=datetime.now(timezone.utc),
            payload={"epoch": iso, "barrier_time": iso},
        )

    def _publish_barriers(self, epoch_time: datetime) -> int:
        assert self.stream_client is not None
        if self.mode == "replay":
            streams, event_type = REPLAY_BARRIER_STREAMS, "epoch_end"
        else:
            streams, event_type = LIVE_BARRIER_STREAMS, "heartbeat"
        for stream in streams:
            self.stream_client.publish(stream, self._barrier(stream, event_type, epoch_time))
        return len(streams)

    # -- main loop -----------------------------------------------------------------

    def run(
        self,
        max_epochs: int | None = None,
        *,
        seed: int = 42,
        dry_run: bool = False,
    ) -> ReplayStats:
        """Emit scenario epochs; returns counts, barrier totals, and max watermark lag."""
        if not dry_run and self.stream_client is None:
            raise ValueError("stream_client is required unless dry_run=True")

        stats = ReplayStats(
            run_id=self.run_id,
            scenario=self.scenario.name,
            mode=self.mode,
            seed=seed,
        )
        gate = None if dry_run or not self.backpressure_enabled else self._backpressure
        if gate is not None:
            gate.initialize()

        started = time.monotonic()
        self.clock.start()
        for idx, epoch_time in enumerate(self.scenario.iter_epochs(max_epochs=max_epochs)):
            if self._stop.is_set():
                logger.info("stop requested; halting before epoch %s", epoch_time.isoformat())
                break

            if gate is not None:
                lag = gate.wait_until_allowed(
                    epoch_time,
                    epochs_emitted=stats.epochs_emitted,
                    epoch_seconds=self.scenario.epoch_seconds,
                    max_lag_epochs=self.max_lag_epochs,
                    timeout_s=self.backpressure_timeout_s,
                )
                stats.max_watermark_lag_epochs = max(stats.max_watermark_lag_epochs, lag)

            frame = self.price_series.get_frame(epoch_time)
            bundle = self.generator.generate_epoch(epoch_time, frame)

            if not dry_run:
                if self.mode == "replay":
                    self._publish_all(STREAM_PRICES, bundle.price_events)
                self._publish_all(STREAM_TRANSFERS, bundle.transfer_events)
                self._publish_all(STREAM_TRADES, bundle.trade_events)
                stats.barriers_emitted += self._publish_barriers(epoch_time)

            stats.epochs_emitted += 1
            if self.mode == "replay":
                stats.price_events += len(bundle.price_events)
            stats.transfer_events += len(bundle.transfer_events)
            stats.trade_events += len(bundle.trade_events)
            stats.frozen_transfers_initiated = int(
                getattr(self.generator, "frozen_transfers_initiated", 0)
            )

            self.clock.pace_epoch(idx)

        stats.elapsed_seconds = time.monotonic() - started
        return stats
