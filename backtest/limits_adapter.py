"""Thin adapter between the replay harness and the Week 5 `limit-engine`.

The harness only needs: "consume whatever `metrics` messages are on the stream and give me
the colour transitions as `AlarmEvent`s", plus the configured thresholds for the report.
Everything else (PG-first persistence of `limit_breaches` / `action_requests`, XADD to
`breaches`, hysteresis, stale semantics) stays inside `limits.engine.LimitEngine`.
Approvals are not scripted: approval-requiring actions stay `PENDING_APPROVAL`
(the agent is off; nothing is executed — ADR-0004).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from backtest.measures import AlarmEvent
from events.streams import StreamClient


class LimitEngineAdapter:
    """Drives `LimitEngine.process_once` and converts breach records to `AlarmEvent`s."""

    def __init__(
        self,
        *,
        stream_client: StreamClient,
        dsn: str,
        consumer_name: str,
        config_path: Path | str | None = None,
    ) -> None:
        from limits.engine import LimitEngine  # imported lazily: Week 5 package

        kwargs: dict[str, Any] = {}
        if config_path is not None:
            kwargs["config_path"] = config_path
        self.engine = LimitEngine(
            stream_client=stream_client, dsn=dsn, consumer_name=consumer_name, **kwargs
        )
        self.engine.initialize()

    def drain(self, *, count: int = 5000, max_rounds: int = 100) -> list[AlarmEvent]:
        events: list[AlarmEvent] = []
        for _ in range(max_rounds):
            result = self.engine.process_once(count=count, block_ms=0)
            if not result.metrics and not result.approvals:
                break
            for rec in result.breaches:
                events.append(
                    AlarmEvent(
                        as_of=rec.as_of,
                        limit_id=rec.limit_id,
                        previous_state=rec.previous_state,
                        new_state=rec.new_state,
                        value=rec.value,
                        threshold=rec.threshold,
                    )
                )
        return events

    def thresholds(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for lid, spec in sorted(self.engine.limits.items()):
            out[lid] = {
                "description": spec.description,
                "direction": spec.direction,
                "yellow": _s(spec.yellow),
                "red": _s(spec.red),
                "metric": spec.metric.to_dict(),
            }
        return out

    def status(self) -> Mapping[str, Mapping[str, Any]]:
        return self.engine.current_status()


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)
