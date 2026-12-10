"""Week 3 scenario simulator: models, pacing clock, backpressure, and replay/live runner.

``simulator.__main__`` is never imported here so ``python -m simulator`` runs without a
``runpy`` RuntimeWarning. The traffic generator and archive resolver are exposed lazily.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from simulator.backpressure import BackpressureController, BackpressureTimeoutError
from simulator.clock import SimulationClock
from simulator.models import (
    EpochBundle,
    EpochEventGenerator,
    PriceFrame,
    PriceSeriesProvider,
    ReplayStats,
    ScenarioConfig,
    ScenarioShock,
    load_scenario,
)
from simulator.runner import SimulatorRunner

if TYPE_CHECKING:
    from simulator.archive import resolve_price_series
    from simulator.generator import TrafficGenerator

__all__ = [
    "BackpressureController",
    "BackpressureTimeoutError",
    "EpochBundle",
    "EpochEventGenerator",
    "PriceFrame",
    "PriceSeriesProvider",
    "ReplayStats",
    "ScenarioConfig",
    "ScenarioShock",
    "SimulationClock",
    "SimulatorRunner",
    "TrafficGenerator",
    "load_scenario",
    "resolve_price_series",
]


def __getattr__(name: str) -> Any:
    if name == "TrafficGenerator":
        from simulator import generator as _generator

        return _generator.TrafficGenerator
    if name == "resolve_price_series":
        from simulator import archive as _archive

        return _archive.resolve_price_series
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
