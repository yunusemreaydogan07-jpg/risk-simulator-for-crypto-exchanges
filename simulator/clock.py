"""Wall-clock pacing for simulated epochs (e.g. 1 simulated day = 1 wall minute)."""

from __future__ import annotations

import time
from collections.abc import Callable

DEFAULT_SPEED = 1440.0


class SimulationClock:
    """Pace epoch emission against an absolute monotonic schedule (drift-free).

    ``speed`` is the simulated-seconds-per-wall-second ratio: ``1440.0`` means one
    simulated day per wall minute, ``1.0`` is real time, and ``0``/``None`` disables
    throttling entirely (max speed).
    """

    def __init__(
        self,
        epoch_seconds: int = 60,
        speed: float | None = DEFAULT_SPEED,
        *,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if isinstance(epoch_seconds, bool) or int(epoch_seconds) <= 0:
            raise ValueError(f"epoch_seconds must be > 0, got {epoch_seconds!r}")
        if speed is not None and speed < 0:
            raise ValueError(f"speed must be >= 0 (0/None = max speed), got {speed!r}")
        self.epoch_seconds = int(epoch_seconds)
        self.speed: float | None = None if not speed else float(speed)
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._start_ts: float | None = None

    @property
    def unthrottled(self) -> bool:
        return self.speed is None

    @property
    def epoch_wall_seconds(self) -> float:
        """Wall-clock seconds budgeted per simulated epoch (0.0 when unthrottled)."""
        if self.speed is None:
            return 0.0
        return self.epoch_seconds / self.speed

    @property
    def started(self) -> bool:
        return self._start_ts is not None

    def start(self) -> None:
        """Anchor the pacing schedule at the current monotonic time."""
        self._start_ts = self._monotonic()

    def elapsed(self) -> float:
        if self._start_ts is None:
            return 0.0
        return max(0.0, self._monotonic() - self._start_ts)

    def deadline_for(self, epoch_index: int) -> float:
        """Absolute monotonic time at which epoch ``epoch_index`` should be complete."""
        if self._start_ts is None:
            self.start()
        assert self._start_ts is not None
        return self._start_ts + (epoch_index + 1) * self.epoch_wall_seconds

    def pace_epoch(self, epoch_index: int) -> float:
        """Sleep until the end of epoch ``epoch_index``'s wall slot; return seconds slept.

        Deadlines are computed from the start anchor rather than the previous call, so
        jitter in individual sleeps never accumulates. If the runner is behind schedule
        no sleep happens (returns ``0.0``) and it catches up naturally.
        """
        if epoch_index < 0:
            raise ValueError("epoch_index must be >= 0")
        if self.speed is None:
            if self._start_ts is None:
                self.start()
            return 0.0
        remaining = self.deadline_for(epoch_index) - self._monotonic()
        if remaining <= 0:
            return 0.0
        self._sleep(remaining)
        return remaining
