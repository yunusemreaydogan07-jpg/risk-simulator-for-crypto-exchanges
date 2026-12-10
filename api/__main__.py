"""`python -m api`: run the DemoBorsa risk API (read-only + action decisions) with uvicorn."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

import uvicorn

from api.app import DEFAULT_DSN, DEFAULT_REDIS_URL, create_app
from limits.config import DEFAULT_LIMITS_CONFIG_PATH


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DemoBorsa read-only risk API (FastAPI)")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="PostgreSQL DSN (opened read-only)")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default=os.getenv("RUN_ID", "live"), help="run_id scope")
    parser.add_argument("--host", default=os.getenv("API_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("API_PORT", "8000")))
    parser.add_argument(
        "--limits-config", default=str(DEFAULT_LIMITS_CONFIG_PATH), help="config/limits.yaml"
    )
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    app = create_app(
        dsn=args.dsn,
        redis_url=args.redis_url,
        run_id=args.run_id,
        limits_config_path=args.limits_config,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
