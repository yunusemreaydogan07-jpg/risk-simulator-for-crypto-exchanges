#!/usr/bin/env python
"""Seed and replay a crisis scenario (default: FTX) into the configured PostgreSQL + Redis.

One command fills the API/dashboard with authentic crisis state, using the REAL production
pipeline in-process (same code paths as the daemons, see ``backtest.replay``):

    TrafficGenerator + price series -> Redis streams -> LedgerWriter -> RiskEngine
      (default providers + StressProvider) -> LimitEngine -> AgentRunner (in-process api)

* ``--mode preload``: replay ``--epochs`` epochs as fast as possible, print a summary, exit.
* ``--mode live``: step epochs at ``--speed`` (simulated seconds per wall second) from the
  scenario start, so the dashboard's SSE stream moves.
* ``--mode preload-then-live``: preload, then keep stepping the following epochs live.

Examples::

    python scripts/run_demo.py --reset                      # FTX preload, ~tens of seconds
    python scripts/run_demo.py --reset --mode preload-then-live --speed 60
    python -m api --run-id demo-ftx                          # then serve the same run

Destructive: the replay truncates the ledger/risk/limits/notes tables of ``--dsn`` (the
whole database, as the backtest harness does) and deletes this run's Redis keys, so it
refuses to touch a database that already holds ledger data unless ``--reset`` is given.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
import psycopg  # noqa: E402
import redis  # noqa: E402

from agent.board_report import (  # noqa: E402
    HttpApiReader,
    generate_board_report,
    offline_llm,
)
from agent.runner import AgentConfig, AgentRunner, OfflineBreachLLM  # noqa: E402
from agent.tools import NoteSink  # noqa: E402
from api.app import create_app  # noqa: E402
from api.notes import apply_week7_migrations  # noqa: E402
from backtest.archive_data import scenario_price_series  # noqa: E402
from backtest.config import load_backtest_config  # noqa: E402
from backtest.replay import (  # noqa: E402
    PRICING_PATH,
    RebasedPriceSeries,
    _SteppingRunner,
    derived_seed,
    reset_database,
    stress_config_for,
)
from backtest.history import pre_scenario_history  # noqa: E402
from events.streams import PX_LAST_KEY, StreamClient, scoped_key  # noqa: E402
from ledger.writer import LedgerWriter, WriterConfig  # noqa: E402
from limits.engine import LimitEngine  # noqa: E402
from risk.engine import RiskEngine, build_market_config, default_providers  # noqa: E402
from risk.providers_stress import StressProvider  # noqa: E402
from risk.stress import load_stress_config  # noqa: E402
from simulator.generator import TrafficGenerator  # noqa: E402
from simulator.models import PriceFrame, ScenarioConfig, load_scenario  # noqa: E402
from simulator.runner import RUN_SCOPED_KEYS  # noqa: E402

logger = logging.getLogger("run_demo")

SCENARIOS = ("ftx", "luna", "usdc", "normal")
# FTX: day 3 (offset 2880 min) freezes assets:offshore_ftx; +65 min crosses it, runs the
# hourly stress at 02:00 and leaves in-flight offshore transfers OVERDUE.
DEFAULT_WINDOW_MINUTES = {"ftx": 2945}
FALLBACK_WINDOW_MINUTES = 2945
NOTE_TABLES = ("agent_notes",)


# --------------------------------------------------------------------------------------
# Args
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python scripts/run_demo.py", description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--scenario", default="ftx", choices=SCENARIOS)
    p.add_argument("--run-id", default=os.getenv("RUN_ID", "demo-ftx"))
    p.add_argument("--dsn", default=os.getenv(
        "DATABASE_URL", "postgresql://risk:riskpass@localhost:5432/demoborsa_risk"))
    p.add_argument("--redis-url", default=os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    p.add_argument("--api-url", default="http://127.0.0.1:8000",
                   help="api used by the agent only with --agent-transport http")
    p.add_argument("--agent-transport", choices=("inprocess", "http"), default="inprocess",
                   help="inprocess: agent talks to an in-process ASGI api (no server needed)")
    p.add_argument("--mode", choices=("preload", "live", "preload-then-live"),
                   default="preload")
    p.add_argument("--epochs", type=int, default=None,
                   help="epochs to preload (default: the first 2945 simulated minutes of ftx, "
                        "i.e. 2 days + 65 min, so the 11-08 freeze, an hourly stress run and "
                        "OVERDUE transfers are all covered)")
    p.add_argument("--epoch-seconds", type=int, default=None,
                   help="override the scenario epoch length (default 60). Coarser epochs "
                        "cut preload time roughly proportionally (e.g. 300 ~ 5x faster) at "
                        "the price of a coarser metric series")
    p.add_argument("--events-per-day", type=int, default=1200)
    p.add_argument("--speed", type=float, default=60.0,
                   help="live phase: simulated seconds per wall second (60 = 1 epoch/s)")
    p.add_argument("--llm", choices=("offline", "anthropic"), default="offline")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--reset", action="store_true",
                   help="truncate ledger/risk/limits/notes tables and delete this run's "
                        "Redis keys before seeding (required if the DB already has data)")
    p.add_argument("--no-board-report", action="store_true")
    p.add_argument("--allow-download", action="store_true",
                   help="download Binance archive klines (default: cache or synthetic)")
    p.add_argument("--log-level", default="WARNING")
    return p


# --------------------------------------------------------------------------------------
# Safety / reset
# --------------------------------------------------------------------------------------


def _db_has_data(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            for table in ("journal_entries", "ledger_watermarks", "metric_snapshots"):
                try:
                    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()  # noqa: S608
                except psycopg.errors.UndefinedTable:
                    conn.rollback()
                    continue
                if row and row[0]:
                    return True
    except psycopg.OperationalError as exc:
        raise SystemExit(f"cannot connect to PostgreSQL ({dsn.rsplit('@', 1)[-1]}): {exc}")
    return False


def reset_state(dsn: str, seed_path: Path, rclient: redis.Redis, stream: StreamClient) -> None:
    apply_week7_migrations(dsn)
    reset_database(dsn, seed_path)  # truncates ledger/risk/limits tables, re-seeds accounts
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE TABLE " + ", ".join(NOTE_TABLES) + " RESTART IDENTITY CASCADE")
    keys = [stream.stream_key(k) for k in RUN_SCOPED_KEYS]
    keys.append(scoped_key(PX_LAST_KEY, stream.run_id))
    deleted = int(rclient.delete(*keys))
    print(f"reset: truncated ledger/risk/limits/agent_notes tables; "
          f"deleted {deleted} Redis keys for run '{stream.run_id}'", file=sys.stderr)


# --------------------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------------------


@dataclass
class Summary:
    scenario: str
    run_id: str
    epochs: int
    first_epoch: str
    last_epoch: str
    price_source: str
    ledger_events: int
    breaches: int
    red_breaches: int
    pending_actions: int
    overdue_transfers: int
    open_transfers: int
    notes_saved: int
    verified_breach_notes: int
    board_report: bool
    runtime_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class DemoPipeline:
    """Generator -> writer -> risk-engine -> limit-engine -> agent, stepped in one thread."""

    def __init__(self, args: argparse.Namespace, sc: ScenarioConfig, seed_path: Path) -> None:
        self.args = args
        self.sc = sc
        self.run_id = args.run_id
        self.dsn = args.dsn
        cfg = load_backtest_config()
        self.rclient = redis.Redis.from_url(args.redis_url)
        self.stream = StreamClient(self.rclient, run_id=self.run_id)

        series, self.price_source, notes = scenario_price_series(
            sc, cfg.cache_dir, allow_download=args.allow_download, seed=args.seed)
        for n in notes:
            logger.info("price source: %s", n)
        self.epochs = list(sc.iter_epochs())
        if not self.epochs:
            raise SystemExit("scenario has no epochs")
        rebased = RebasedPriceSeries(series, series.get_frame(self.epochs[0]))
        self.price_series = rebased
        self.price_source += "+rebased_to_seed"
        first_frame = rebased.get_frame(self.epochs[0])

        generator = TrafficGenerator(
            sc, seed=args.seed, run_id=self.run_id, seed_path=seed_path,
            events_per_day_override=args.events_per_day,
        )
        self.runner = _SteppingRunner(
            sc, rebased, generator, self.stream, mode="replay", speed=None,
            backpressure_enabled=False,
        )
        stress_cfg, _refs = stress_config_for(
            load_stress_config(), cfg.scenario(sc.name), first_frame)
        market_cfg = build_market_config(profile=cfg.market_risk_profile)
        providers = [p for p in default_providers(dsn=self.dsn) if p.name != "stress"]
        providers.append(StressProvider(dsn=self.dsn, config=stress_cfg))

        self.writer_redis = redis.Redis.from_url(args.redis_url)
        self.writer = LedgerWriter(
            self.dsn, self.writer_redis, run_id=self.run_id,
            consumer_name=f"{self.run_id}-writer",
            config=WriterConfig(batch_size=5000, flush_interval_ms=0, block_ms=0),
        )
        self.risk = RiskEngine(
            stream_client=self.stream, dsn=self.dsn, market_config=market_cfg,
            pricing_config_path=PRICING_PATH, consumer_name=f"{self.run_id}-risk",
            providers=providers,
        )
        self.risk.initialize()
        usdt_try = first_frame.prices.get(("USDT", "TRY"))
        if usdt_try is not None and cfg.history_days > 0:
            hist = pre_scenario_history(
                sc.start_time - timedelta(minutes=market_cfg.sample_period_minutes),
                {a: px for (a, q), px in first_frame.prices.items() if q == "USDT"},
                usdt_try, days=cfg.history_days,
                sample_minutes=market_cfg.sample_period_minutes, seed=args.seed,
            )
            for asset, pts in sorted(hist.items()):
                self.risk.price_history.extend(asset, pts)
        self.limits = LimitEngine(
            stream_client=self.stream, dsn=self.dsn, consumer_name=f"{self.run_id}-limits")
        self.limits.initialize()

        # Agent: in-process api (TestClient is an httpx.Client) or a running api server.
        self._app_ctx: Any = None
        if args.agent_transport == "inprocess":
            from fastapi.testclient import TestClient

            app = create_app(dsn=self.dsn, redis_url=args.redis_url, run_id=self.run_id)
            self._app_ctx = TestClient(app, base_url="http://api")
            self.http: httpx.Client = self._app_ctx.__enter__()
        else:
            self.http = httpx.Client(base_url=args.api_url, timeout=60.0)
        self.token = os.getenv("AGENT_INTERNAL_TOKEN") or None
        if args.llm == "anthropic":
            from agent.llm import AnthropicLLMClient, DEFAULT_EFFORT, DEFAULT_MODEL

            self.llm: Any = AnthropicLLMClient(DEFAULT_MODEL, effort=DEFAULT_EFFORT)
        else:
            self.llm = OfflineBreachLLM()
        self.agent = AgentRunner(
            stream_client=self.stream, llm=self.llm, api_http=self.http,
            config=AgentConfig(severities=frozenset({"RED"}), on_failure="save_failed"),
            consumer_name=f"{self.run_id}-agent", internal_token=self.token,
        )
        self.agent.initialize()
        self.ledger_events = 0
        self.last_frame: PriceFrame | None = None

    # -- stepping -------------------------------------------------------------------

    def step(self, index: int) -> None:
        frame, n = self.runner.step(self.epochs[index])
        self.last_frame = frame
        self.ledger_events += n

    def drain(self) -> None:
        self.writer.process_available(autoclaim=False)
        for _ in range(1000):
            if not self.risk.process_once(count=5000):
                break
        for _ in range(100):
            res = self.limits.process_once(count=5000, block_ms=0)
            if not res.metrics and not res.approvals:
                break
        self._drain_agent()
        self._write_px_last()

    def _drain_agent(self) -> None:
        for _ in range(100):
            res = self.agent.process_once(count=50, block_ms=0)
            for o in res.outcomes:
                logger.info("agent note: breach %s %s -> %s", o.breach_id, o.limit_id, o.status)
            if not res.outcomes and not res.deferred:
                break
            if res.deferred:
                break

    def _write_px_last(self) -> None:
        """Latest prices for the api's live views (px:last), if the risk path did not."""
        if self.last_frame is None:
            return
        key = scoped_key(PX_LAST_KEY, self.run_id)
        usdt_try = self.last_frame.prices.get(("USDT", "TRY"))
        t = self.last_frame.epoch_time.isoformat()
        pipe = self.rclient.pipeline()
        for (asset, quote), px in sorted(self.last_frame.prices.items()):
            price_try: Decimal | None = None
            if quote == "TRY":
                price_try = px
            elif quote == "USDT" and usdt_try is not None:
                price_try = px * usdt_try
            pipe.hset(key, f"{asset}/{quote}", json.dumps({
                "asset": asset, "quote_asset": quote, "price": str(px), "event_time": t,
                "seq": 0, "source": "demo", "is_derived": False, "rejected_sources": [],
                "metadata": {}, "price_try": None if price_try is None else str(price_try),
            }, separators=(",", ":")))
        pipe.execute()

    # -- artefacts ------------------------------------------------------------------

    def board_report(self) -> bool:
        week_ending = self.risk.last_epoch or self.epochs[-1]
        reader = HttpApiReader(self.http)
        llm: Any
        if self.args.llm == "anthropic":
            from agent.llm import default_client

            llm = default_client(None)
        else:
            llm = offline_llm()
        try:
            report = generate_board_report(reader, llm, week_ending)
            NoteSink(self.http, token=self.token).save(report.note())
            return True
        except Exception as exc:  # noqa: BLE001 - the demo must not die on the extra report
            print(f"board report skipped: {exc}", file=sys.stderr)
            return False

    def summary(self, count: int, started: float, board: bool) -> Summary:
        with psycopg.connect(self.dsn) as conn:
            def one(q: str, *params: Any) -> int:
                row = conn.execute(q, params).fetchone()
                return int(row[0]) if row and row[0] is not None else 0

            last_as_of = self.risk.last_epoch or self.epochs[min(count, len(self.epochs)) - 1]
            breaches = one("SELECT COUNT(*) FROM limit_breaches WHERE run_id = %s", self.run_id)
            red = one("SELECT COUNT(*) FROM limit_breaches WHERE run_id = %s "
                      "AND new_state = 'RED'", self.run_id)
            pending = one("SELECT COUNT(*) FROM action_requests WHERE run_id = %s "
                          "AND status = 'PENDING_APPROVAL'", self.run_id)
            open_tr = one(
                "SELECT COUNT(*) FROM internal_transfers WHERE status = 'INITIATED' "
                "AND initiated_at <= %s", last_as_of)
            overdue = one(
                "SELECT COUNT(*) FROM internal_transfers WHERE status = 'INITIATED' "
                "AND initiated_at <= %s AND expected_by < %s", last_as_of, last_as_of)
            notes = one("SELECT COUNT(*) FROM agent_notes WHERE run_id = %s", self.run_id)
            verified = one("SELECT COUNT(*) FROM agent_notes WHERE run_id = %s "
                           "AND kind = 'breach_note' AND verification_passed", self.run_id)
        return Summary(
            scenario=self.sc.name, run_id=self.run_id, epochs=count,
            first_epoch=self.epochs[0].isoformat(), last_epoch=last_as_of.isoformat(),
            price_source=self.price_source, ledger_events=self.ledger_events,
            breaches=breaches, red_breaches=red, pending_actions=pending,
            overdue_transfers=overdue, open_transfers=open_tr, notes_saved=notes,
            verified_breach_notes=verified, board_report=board,
            runtime_seconds=round(time.monotonic() - started, 1),
        )

    def close(self) -> None:
        for fn in (self.risk.close, self.writer.close, self.writer_redis.close,
                   self.rclient.close):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        try:
            if self._app_ctx is not None:
                self._app_ctx.__exit__(None, None, None)
            else:
                self.http.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.WARNING),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sc = load_scenario(args.scenario)
    if args.epoch_seconds is not None:
        if args.epoch_seconds < 60 or args.epoch_seconds % 60:
            raise SystemExit("--epoch-seconds must be a positive multiple of 60")
        sc = dataclasses.replace(sc, epoch_seconds=args.epoch_seconds)
    total = sc.total_epochs()
    preload_epochs = args.epochs
    if preload_epochs is None:
        minutes = DEFAULT_WINDOW_MINUTES.get(args.scenario, FALLBACK_WINDOW_MINUTES)
        preload_epochs = -(-minutes * 60 // sc.epoch_seconds)
    preload_epochs = max(0, min(preload_epochs, total))
    if args.mode == "live":
        preload_epochs = 0

    if not args.reset and _db_has_data(args.dsn):
        print(f"refusing: database already holds ledger/metric data. Re-run with --reset to "
              f"truncate it (dsn: {args.dsn.rsplit('@', 1)[-1]}).", file=sys.stderr)
        return 2

    started = time.monotonic()
    work_dir = REPO_ROOT / "backtest" / ".work"
    seed_path = derived_seed(sc, work_dir)
    rcheck = redis.Redis.from_url(args.redis_url)
    try:
        reset_state(args.dsn, seed_path, rcheck, StreamClient(rcheck, run_id=args.run_id))
    finally:
        rcheck.close()

    pipe = DemoPipeline(args, sc, seed_path)
    board = False
    done = 0
    try:
        chunk = 15
        for i in range(preload_epochs):
            pipe.step(i)
            done = i + 1
            if done % chunk == 0 or done == preload_epochs:
                pipe.drain()
            if done % 720 == 0:
                print(f"  preload {done}/{preload_epochs} epochs "
                      f"({time.monotonic() - started:.0f}s)", file=sys.stderr)
        if preload_epochs:
            for _ in range(5):
                if pipe.risk.last_epoch is not None and \
                        pipe.risk.last_epoch >= pipe.epochs[preload_epochs - 1]:
                    break
                pipe.drain()
            if not args.no_board_report:
                board = pipe.board_report()
            print(json.dumps(pipe.summary(done, started, board).to_dict(),
                             ensure_ascii=False, indent=2))

        if args.mode in ("live", "preload-then-live"):
            period = sc.epoch_seconds / args.speed if args.speed > 0 else 0.0
            print(f"live: stepping from epoch {done} at {args.speed:g}x "
                  f"({period:.2f}s/epoch); Ctrl-C to stop", file=sys.stderr)
            try:
                while done < len(pipe.epochs):
                    t0 = time.monotonic()
                    pipe.step(done)
                    done += 1
                    pipe.drain()
                    sleep = period - (time.monotonic() - t0)
                    if sleep > 0:
                        time.sleep(sleep)
            except KeyboardInterrupt:
                print("live: stopped", file=sys.stderr)
            print(json.dumps(pipe.summary(done, started, board).to_dict(),
                             ensure_ascii=False, indent=2))
    finally:
        pipe.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
