"""`python -m limits`: run the streaming limit-engine (consumes `metrics` + `approvals`)."""

from __future__ import annotations

import argparse
import logging
import os
import time
from collections.abc import Sequence

import redis

from events.streams import StreamClient
from limits.config import DEFAULT_LIMITS_CONFIG_PATH
from limits.engine import LimitEngine

logger = logging.getLogger("limits")

DEFAULT_DSN = os.getenv("DATABASE_URL", "postgresql://risk:riskpass@localhost:5432/demoborsa_risk")
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DemoBorsa limit-engine (limits + actions)")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="PostgreSQL DSN")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default="live", help="Stream run_id scope")
    parser.add_argument("--consumer", default="limit-engine-1", help="Consumer name in cg:limits")
    parser.add_argument("--config", default=str(DEFAULT_LIMITS_CONFIG_PATH), help="limits.yaml")
    parser.add_argument("--block-ms", type=int, default=200, help="XREADGROUP block (ms)")
    parser.add_argument("--once", action="store_true", help="Process available messages and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    redis_client = redis.Redis.from_url(args.redis_url)
    stream_client = StreamClient(redis_client=redis_client, run_id=args.run_id)
    engine = LimitEngine(
        stream_client=stream_client,
        dsn=args.dsn,
        config_path=args.config,
        consumer_name=args.consumer,
    )
    engine.initialize()
    try:
        engine.recover_pending()
        while True:
            res = engine.process_once(block_ms=0 if args.once else args.block_ms)
            for b in res.breaches:
                logger.info(
                    "breach %s %s -> %s value=%s as_of=%s actions=%s",
                    b.limit_id, b.previous_state, b.new_state, b.value, b.as_of.isoformat(),
                    [(a.action_type, a.status) for a in b.actions],
                )
            for a in res.approvals:
                if a.record is not None:
                    logger.info("action %s -> %s", a.action_request_id, a.record.status)
            if args.once:
                break
            if not res.metrics and not res.approvals:
                time.sleep(0.05)
    finally:
        redis_client.close()


if __name__ == "__main__":  # pragma: no cover
    main()
