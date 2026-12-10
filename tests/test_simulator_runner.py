"""Week 3 simulator runtime: clock pacing, backpressure, replay/live runner, CLI."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import redis

from events.envelope import EventEnvelope
from events.streams import (
    CG_SIM,
    PX_LAST_KEY,
    STREAM_LEDGER_COMMITTED,
    STREAM_PRICES,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
)
from simulator.backpressure import BackpressureController, BackpressureTimeoutError
from simulator.clock import SimulationClock
from simulator.models import EpochBundle, PriceFrame, ScenarioConfig
from simulator.runner import RUN_SCOPED_KEYS, SimulatorRunner

REDIS_URL = "redis://localhost:6379/4"
REPO_ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)


# -- stubs ---------------------------------------------------------------------------


class StubPrices:
    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        return PriceFrame(epoch_time=epoch_time, prices={("BTC", "USDT"): Decimal("20000")})


class StubGenerator:
    """2 price ticks, 3 transfers, 1 trade per epoch; deliberately uses run_id='live'."""

    def __init__(self) -> None:
        self.frozen_transfers_initiated = 0

    @staticmethod
    def _env(kind: str, epoch_time: datetime, i: int) -> EventEnvelope:
        return EventEnvelope(
            event_id=f"{kind}-{epoch_time.isoformat()}-{i}",
            event_type=kind,
            event_time=epoch_time + timedelta(seconds=i + 1),
            source="sim",
            payload={"i": i},
        )

    def generate_epoch(self, epoch_time: datetime, price_frame: PriceFrame) -> EpochBundle:
        self.frozen_transfers_initiated += 1
        return EpochBundle(
            epoch_time=epoch_time,
            price_events=[self._env("price_tick", epoch_time, i) for i in range(2)],
            transfer_events=[self._env("deposit", epoch_time, i) for i in range(3)],
            trade_events=[self._env("house_trade", epoch_time, 0)],
        )


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# -- fixtures ------------------------------------------------------------------------


@pytest.fixture()
def rds() -> Iterator[redis.Redis[Any]]:
    client: redis.Redis[Any] = redis.Redis.from_url(REDIS_URL)
    try:
        client.ping()
    except redis.ConnectionError:
        pytest.skip("Redis not available on localhost:6379")
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture()
def scenario() -> ScenarioConfig:
    return ScenarioConfig(
        name="unit",
        description="",
        mode="crisis",
        start_time=T0,
        end_time=T0 + timedelta(minutes=10),
    )


def _publish_committed(client: StreamClient, watermark: datetime, seq: int = 1) -> None:
    client.publish(
        STREAM_LEDGER_COMMITTED,
        EventEnvelope(
            event_id=f"lc-{seq}",
            event_type="ledger_committed",
            event_time=watermark,
            source="ledger-writer",
            seq=seq,
            run_id=client.run_id,
            payload={"batch_seq": seq, "watermark": watermark.isoformat()},
        ),
    )


def _read(rds: redis.Redis[Any], key: str) -> list[EventEnvelope]:
    return [EventEnvelope.from_redis_fields(f) for _, f in rds.xrange(key)]


def _runner(scenario: ScenarioConfig, client: StreamClient | None, **kw: Any) -> SimulatorRunner:
    kw.setdefault("speed", 0)
    kw.setdefault("backpressure_enabled", False)
    return SimulatorRunner(scenario, StubPrices(), StubGenerator(), client, **kw)


# -- clock ---------------------------------------------------------------------------


def test_clock_wall_seconds_per_speed() -> None:
    assert SimulationClock(60, 1440.0).epoch_wall_seconds == pytest.approx(0.0416667, abs=1e-6)
    assert SimulationClock(60, 1.0).epoch_wall_seconds == 60.0
    for speed in (0, 0.0, None):
        clock = SimulationClock(60, speed)
        assert clock.epoch_wall_seconds == 0.0 and clock.unthrottled
    with pytest.raises(ValueError):
        SimulationClock(60, -1.0)
    with pytest.raises(ValueError):
        SimulationClock(0, 1.0)


def test_clock_paces_against_absolute_schedule_without_drift() -> None:
    ft = FakeTime()
    clock = SimulationClock(60, 1440.0, monotonic_fn=ft.monotonic, sleep_fn=ft.sleep)
    clock.start()
    start = ft.now
    for idx in range(100):
        ft.now += 0.01  # work time inside each epoch
        slept = clock.pace_epoch(idx)
        assert slept == pytest.approx(60 / 1440 - 0.01, abs=1e-9)
    assert ft.now - start == pytest.approx(100 * 60 / 1440, abs=1e-9)

    # Falling behind schedule never sleeps and the next slot catches up.
    ft.now += 1.0
    assert clock.pace_epoch(100) == 0.0
    assert clock.pace_epoch(200) > 0


def test_clock_max_speed_never_sleeps() -> None:
    ft = FakeTime()
    clock = SimulationClock(60, 0, monotonic_fn=ft.monotonic, sleep_fn=ft.sleep)
    clock.start()
    assert all(clock.pace_epoch(i) == 0.0 for i in range(10))
    assert ft.sleeps == []


# -- backpressure ----------------------------------------------------------------------


def test_backpressure_allows_k_epochs_before_first_watermark(rds: redis.Redis[Any]) -> None:
    bp = BackpressureController(StreamClient(rds, run_id="bp"))
    for emitted in range(5):
        epoch = T0 + timedelta(minutes=emitted)
        assert bp.wait_until_allowed(epoch, epochs_emitted=emitted, timeout_s=0.5) == emitted
    with pytest.raises(BackpressureTimeoutError):
        bp.wait_until_allowed(T0 + timedelta(minutes=5), epochs_emitted=5, timeout_s=0.05)


def test_backpressure_blocks_beyond_horizon_then_unblocks_and_acks(
    rds: redis.Redis[Any],
) -> None:
    client = StreamClient(rds, run_id="bp")
    bp = BackpressureController(client)
    _publish_committed(client, T0, seq=1)
    assert bp.poll_watermark() == T0

    # E = T0+5m is exactly on the horizon (allowed); T0+6m is beyond it.
    assert bp.wait_until_allowed(T0 + timedelta(minutes=5), epochs_emitted=5, timeout_s=0.1) == 5
    with pytest.raises(BackpressureTimeoutError):
        bp.wait_until_allowed(T0 + timedelta(minutes=6), epochs_emitted=6, timeout_s=0.05)

    _publish_committed(client, T0 + timedelta(minutes=3), seq=2)
    lag = bp.wait_until_allowed(T0 + timedelta(minutes=6), epochs_emitted=6, timeout_s=1.0)
    assert lag == 3
    assert bp.ledger_watermark == T0 + timedelta(minutes=3)
    assert bp.current_lag_epochs(T0 + timedelta(minutes=8), epochs_emitted=8) == 5

    key = client.stream_key(STREAM_LEDGER_COMMITTED)
    assert rds.xpending(key, CG_SIM)["pending"] == 0
    assert bp.messages_acked == 2


def test_backpressure_recovers_pending_after_restart(rds: redis.Redis[Any]) -> None:
    client = StreamClient(rds, run_id="bp")
    client.ensure_group(STREAM_LEDGER_COMMITTED, CG_SIM)
    _publish_committed(client, T0 + timedelta(minutes=2))
    # Simulate a crash: delivered to sim-1 but never acked.
    client.read_group_raw({STREAM_LEDGER_COMMITTED: ">"}, CG_SIM, "sim-1", block_ms=0)

    bp = BackpressureController(client)
    bp.initialize()
    assert bp.ledger_watermark == T0 + timedelta(minutes=2)
    assert rds.xpending(client.stream_key(STREAM_LEDGER_COMMITTED), CG_SIM)["pending"] == 0


# -- runner ----------------------------------------------------------------------------


def test_replay_publishes_all_streams_with_epoch_end_barriers(
    rds: redis.Redis[Any], scenario: ScenarioConfig
) -> None:
    client = StreamClient(rds, run_id="unit-s42")
    stats = _runner(scenario, client).run(max_epochs=3)

    assert (stats.epochs_emitted, stats.price_events, stats.transfer_events) == (3, 6, 9)
    assert (stats.trade_events, stats.barriers_emitted) == (3, 9)
    assert stats.frozen_transfers_initiated == 3
    assert stats.run_id == "unit-s42"

    seqs: list[int] = []
    for stream, n_data in ((STREAM_PRICES, 2), (STREAM_TRANSFERS, 3), (STREAM_TRADES, 1)):
        assert not rds.exists(stream), "replay must not touch un-scoped live keys"
        events = _read(rds, f"unit-s42:{stream}")
        assert len(events) == 3 * (n_data + 1)
        assert {e.run_id for e in events} == {"unit-s42"}
        barriers = [e for e in events if e.event_type == "epoch_end"]
        assert [b.event_time for b in barriers] == [T0 + timedelta(minutes=i) for i in range(3)]
        for b in barriers:
            assert b.payload == {"epoch": b.event_time.isoformat(),
                                 "barrier_time": b.event_time.isoformat()}
        # Barrier closes its epoch: it follows that epoch's data events.
        assert events[n_data].event_type == "epoch_end"
        seqs.extend(b.seq for b in barriers)
    assert len(set(seqs)) == len(seqs)


def test_live_mode_publishes_heartbeats_and_never_prices(
    rds: redis.Redis[Any], scenario: ScenarioConfig
) -> None:
    client = StreamClient(rds, run_id="live")
    stats = _runner(scenario, client, mode="live").run(max_epochs=2)

    assert stats.barriers_emitted == 4 and stats.price_events == 0
    assert not rds.exists(STREAM_PRICES)
    for stream, n_data in ((STREAM_TRANSFERS, 3), (STREAM_TRADES, 1)):
        events = _read(rds, stream)
        kinds = [e.event_type for e in events]
        assert kinds.count("heartbeat") == 2 and "epoch_end" not in kinds
        assert len(events) == 2 * (n_data + 1)


def test_runner_backpressure_stalls_without_ledger_then_times_out(
    rds: redis.Redis[Any], scenario: ScenarioConfig
) -> None:
    client = StreamClient(rds, run_id="unit-bp")
    runner = _runner(
        scenario, client, backpressure_enabled=True, max_lag_epochs=2,
        backpressure_timeout_s=0.05,
    )
    with pytest.raises(BackpressureTimeoutError):
        runner.run(max_epochs=5)
    barriers = [e for e in _read(rds, "unit-bp:trades") if e.event_type == "epoch_end"]
    assert len(barriers) == 2


def test_runner_backpressure_progresses_with_watermark(
    rds: redis.Redis[Any], scenario: ScenarioConfig
) -> None:
    client = StreamClient(rds, run_id="unit-bp")
    _publish_committed(client, T0 + timedelta(minutes=8))
    stats = _runner(scenario, client, backpressure_enabled=True, max_lag_epochs=2).run()
    assert stats.epochs_emitted == 10
    assert stats.max_watermark_lag_epochs == 1


def test_reset_run_streams_guards_live_and_scopes_deletion(
    rds: redis.Redis[Any], scenario: ScenarioConfig
) -> None:
    live = StreamClient(rds, run_id="live")
    replay = StreamClient(rds, run_id="unit-s42")
    for client in (live, replay):
        _runner(scenario, client).run(max_epochs=1)
        _publish_committed(client, T0)
        rds.hset(client.stream_key(PX_LAST_KEY), "BTC", "1")

    with pytest.raises(ValueError, match="live"):
        _runner(scenario, live).reset_run_streams()

    deleted = _runner(scenario, replay).reset_run_streams()
    assert deleted == 5  # prices, transfers, trades, ledger_committed, px:last
    assert not any(rds.exists(f"unit-s42:{k}") for k in RUN_SCOPED_KEYS)
    assert all(rds.exists(k) for k in (STREAM_PRICES, STREAM_TRADES, PX_LAST_KEY))

    assert _runner(scenario, live).reset_run_streams(allow_live=True) == 5
    assert rds.dbsize() == 0

    with pytest.raises(ValueError):
        _runner(scenario, None).reset_run_streams()


def test_dry_run_without_redis(scenario: ScenarioConfig) -> None:
    runner = _runner(scenario, None, backpressure_enabled=True)
    stats = runner.run(seed=7, dry_run=True)
    assert stats.to_dict() | {"elapsed_seconds": 0} == {
        "run_id": "dry-run", "scenario": "unit", "mode": "replay", "seed": 7,
        "epochs_emitted": 10, "price_events": 20, "transfer_events": 30,
        "trade_events": 10, "barriers_emitted": 0, "frozen_transfers_initiated": 10,
        "max_watermark_lag_epochs": 0, "elapsed_seconds": 0,
    }
    with pytest.raises(ValueError):
        _runner(scenario, None).run()


def test_request_stop_halts_after_current_epoch(scenario: ScenarioConfig) -> None:
    runner = _runner(scenario, None)
    gen = runner.generator
    original = gen.generate_epoch

    def stopping(epoch_time: datetime, frame: PriceFrame) -> EpochBundle:
        if epoch_time == T0 + timedelta(minutes=2):
            runner.request_stop()
        return original(epoch_time, frame)

    gen.generate_epoch = stopping  # type: ignore[method-assign]
    assert runner.run(dry_run=True).epochs_emitted == 3


def test_cli_help_has_no_warnings() -> None:
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-m", "simulator", "--help"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    for flag in ("--scenario", "--speed", "--mode", "--run-id", "--reset-streams",
                 "--dry-run", "--no-backpressure", "--max-lag", "--events-per-day"):
        assert flag in proc.stdout
