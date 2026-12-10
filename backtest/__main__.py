"""CLI: ``python -m backtest`` → runs replays + VaR backtest, writes `backtest/results.md`.

Examples::

    python -m backtest                              # ftx, luna, usdc, normal, normal_week
    python -m backtest --scenarios ftx --max-epochs 2880
    python -m backtest --from-json backtest/.work/runs   # re-render the report only
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from backtest.config import BACKTEST_DIR, DEFAULT_BACKTEST_CONFIG_PATH, load_backtest_config

DEFAULT_RUNS_DIR = BACKTEST_DIR / ".work" / "runs"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m backtest", description=__doc__)
    p.add_argument("--config", default=str(DEFAULT_BACKTEST_CONFIG_PATH))
    p.add_argument("--scenarios", default="ftx,luna,usdc,normal,normal_week")
    p.add_argument("--max-epochs", type=int, default=None,
                   help="Cap every replay at N epochs (default: full scenario)")
    p.add_argument("--events-per-day", type=int, default=None)
    p.add_argument("--runs-dir", default=str(DEFAULT_RUNS_DIR))
    p.add_argument("--from-json", action="store_true",
                   help="Do not replay; load saved runs from --runs-dir")
    p.add_argument("--database", default=None,
                   help="Override the isolated backtest DB (e.g. to run scenarios in "
                        "parallel processes, one DB each; then --from-json to report)")
    p.add_argument("--no-report", action="store_true",
                   help="Only replay and save run JSON (for parallel runs)")
    p.add_argument("--skip-var", action="store_true")
    p.add_argument("--no-charts", action="store_true")
    p.add_argument("--out", default=str(BACKTEST_DIR / "results.md"))
    p.add_argument("--charts-dir", default=str(BACKTEST_DIR / "charts"))
    p.add_argument("--log-level", default="INFO")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("ledger.writer", "httpx", "simulator.archive"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    from backtest.replay import ReplayHarness, ReplayResult
    from backtest.report import build_report
    from backtest.var_backtest import var_backtest

    cfg = load_backtest_config(args.config)
    if args.database:
        cfg = dataclasses.replace(cfg, database=args.database)
    names = [n.strip() for n in args.scenarios.split(",") if n.strip()]
    runs_dir = Path(args.runs_dir)
    results: dict[str, ReplayResult] = {}
    if args.from_json:
        for n in names:
            path = runs_dir / f"{n}.json"
            if path.exists():
                results[n] = ReplayResult.load(path)
    else:
        harness = ReplayHarness(cfg, events_per_day=args.events_per_day)
        for n in names:
            res = harness.run(n, max_epochs=args.max_epochs, progress_every=720)
            res.save(runs_dir / f"{n}.json")
            logging.info("%s: %d epochs in %.1fs, %d transitions", n, res.epochs,
                         res.runtime_seconds, len(res.alarms))
            results[n] = res
    if args.no_report:
        return 0

    var_result = None
    if not args.skip_var:
        vb = cfg.var_backtest
        var_result = var_backtest(
            vb.start, vb.end, cache_dir=cfg.cache_dir, allow_download=cfg.allow_download,
            seed=cfg.seed, lookback_days=vb.lookback_days, confidence=vb.confidence,
        )
    build_report(results, var_result, cfg, out_path=Path(args.out),
                 charts_dir=Path(args.charts_dir), make_charts=not args.no_charts)
    print(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
