"""CLI: ``python -m simulator --scenario ftx --seed 42 --speed 1440``."""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import sys
from collections.abc import Callable, Sequence
from typing import Any


def _call_supported(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``fn`` passing only the keyword arguments its signature accepts."""
    params = inspect.signature(fn).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    return fn(*args, **{k: v for k, v in kwargs.items() if k in params})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m simulator",
        description="Replay a normal-day or crisis scenario onto Redis Streams.",
    )
    parser.add_argument("--scenario", default="ftx", help="Scenario name or YAML path")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    parser.add_argument(
        "--speed", type=float, default=1440.0,
        help="Simulated seconds per wall second (1440 = 1 day/min, 0 = max speed)",
    )
    parser.add_argument("--mode", choices=("replay", "live"), default="replay")
    parser.add_argument(
        "--run-id", default=None,
        help="Stream namespace (default: '<scenario>-s<seed>' in replay, 'live' in live)",
    )
    parser.add_argument(
        "--redis-url", default=os.getenv("REDIS_URL", "redis://localhost:6379/0"),
    )
    parser.add_argument("--max-epochs", type=int, default=None)
    parser.add_argument("--cache-dir", default="data/cache")
    parser.add_argument(
        "--download-archive", action="store_true",
        help="Download missing archive klines into --cache-dir",
    )
    parser.add_argument("--no-backpressure", action="store_true")
    parser.add_argument(
        "--reset-streams", action="store_true",
        help="Delete this run's stream keys before starting (never 'live')",
    )
    parser.add_argument("--dry-run", action="store_true", help="Generate without Redis")
    parser.add_argument("--events-per-day", type=int, default=None)
    parser.add_argument("--max-lag", type=int, default=5, help="Backpressure K (epochs)")
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    from simulator.archive import resolve_price_series
    from simulator.generator import TrafficGenerator
    from simulator.models import load_scenario
    from simulator.runner import SimulatorRunner

    scenario = load_scenario(args.scenario)
    if args.run_id:
        run_id = args.run_id
    else:
        run_id = "live" if args.mode == "live" else f"{scenario.name}-s{args.seed}"

    stream_client = None
    if not args.dry_run:
        import redis

        from events.streams import StreamClient

        stream_client = StreamClient(redis.Redis.from_url(args.redis_url), run_id=run_id)

    price_series = _call_supported(
        resolve_price_series,
        scenario,
        cache_dir=args.cache_dir,
        allow_download=args.download_archive,
        download=args.download_archive,
        download_archive=args.download_archive,
        seed=args.seed,
    )
    generator = _call_supported(
        TrafficGenerator,
        scenario,
        seed=args.seed,
        run_id=run_id,
        events_per_day=args.events_per_day,
        events_per_day_override=args.events_per_day,
    )

    runner = SimulatorRunner(
        scenario,
        price_series,
        generator,
        stream_client,
        mode=args.mode,
        speed=args.speed,
        max_lag_epochs=args.max_lag,
        backpressure_enabled=not args.no_backpressure,
    )
    if args.reset_streams and stream_client is not None:
        runner.reset_run_streams()

    with runner.handle_signals():
        stats = runner.run(args.max_epochs, seed=args.seed, dry_run=args.dry_run)
    print(json.dumps(stats.to_dict()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
