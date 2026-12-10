"""`python -m agent`: run agent-runner (consumes `breaches` under `cg:agent`).

No database DSN on purpose (NFR-9): agent-runner reads the api's read-only tool endpoints
and writes notes only through ``POST /internal/notes``.

Environment: ``ANTHROPIC_API_KEY`` (or an ``ant auth login`` profile) for ``--llm anthropic``;
``AGENT_MODEL`` / ``AGENT_EFFORT`` defaults; ``AGENT_API_URL``; ``AGENT_INTERNAL_TOKEN``
(must match the api's, if the api sets one). ``--llm offline`` needs no key (replays).
"""

from __future__ import annotations

import argparse
import logging
import os
import time
from collections.abc import Sequence

import httpx
import redis

from agent.llm import DEFAULT_EFFORT, DEFAULT_MODEL, AnthropicLLMClient, LLMClient
from agent.runner import AgentConfig, AgentRunner, OfflineBreachLLM
from events.streams import StreamClient

logger = logging.getLogger("agent")

DEFAULT_API_URL = os.getenv("AGENT_API_URL", "http://localhost:8000")
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DemoBorsa agent-runner (AI risk notes)")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="api base URL")
    parser.add_argument("--redis-url", default=DEFAULT_REDIS_URL, help="Redis URL")
    parser.add_argument("--run-id", default="live", help="Stream run_id scope")
    parser.add_argument("--consumer", default="agent-runner-1", help="Consumer in cg:agent")
    parser.add_argument("--severities", default="RED", help="RED or RED,YELLOW")
    parser.add_argument("--llm", choices=("anthropic", "offline"), default="anthropic")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--effort", default=DEFAULT_EFFORT,
                        choices=("low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--no-fallbacks", action="store_true",
                        help="disable server-side refusal fallbacks")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--on-failure", choices=("save_failed", "skip"), default="save_failed")
    parser.add_argument("--block-ms", type=int, default=1000)
    parser.add_argument("--once", action="store_true", help="Process available and exit")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    llm: LLMClient
    if args.llm == "offline":
        llm = OfflineBreachLLM()
    else:
        llm = AnthropicLLMClient(args.model, effort=args.effort,
                                 fallbacks=None if args.no_fallbacks else "default")
    config = AgentConfig(
        severities=frozenset(s.strip().upper() for s in args.severities.split(",") if s.strip()),
        max_attempts=args.max_attempts,
        on_failure=args.on_failure,
    )
    redis_client = redis.Redis.from_url(args.redis_url)
    http = httpx.Client(base_url=args.api_url, timeout=30.0)
    runner = AgentRunner(
        stream_client=StreamClient(redis_client=redis_client, run_id=args.run_id),
        llm=llm, api_http=http, config=config, consumer_name=args.consumer,
        internal_token=os.getenv("AGENT_INTERNAL_TOKEN") or None,
    )
    runner.initialize()
    try:
        runner.recover_pending()
        while True:
            res = runner.process_once(block_ms=0 if args.once else args.block_ms)
            for o in res.outcomes:
                logger.info("breach %s (%s): %s note=%s attempts=%s", o.breach_id, o.limit_id,
                            o.status, o.note_id, o.attempts)
            if args.once:
                break
            if res.deferred:
                time.sleep(5)
                runner.recover_pending()
    finally:
        http.close()
        redis_client.close()


if __name__ == "__main__":  # pragma: no cover
    main()
