"""Streaming `limit-engine` (FR-6.2–6.4; SYSTEM_DESIGN §2.2, §2.3 Akış C, §2.6; ADR-0004).

* Consumes ``metrics`` (one message per epoch from the risk-engine) and ``approvals``
  (written by the api after a human decision) under ``cg:limits``.
* ``metrics`` are evaluated in strict ``as_of`` order; a message whose ``as_of`` is not
  newer than the last evaluated one is a duplicate (the risk-engine re-sends the same
  ``event_id = metrics:<run_id>:<as_of>`` after a crash) or late, and is skipped.
* Every limit of ``config/limits.yaml`` is evaluated (``limits.config``); on a colour change
  a ``limit_breaches`` row and, on worsening, the configured ``action_requests`` are written
  in ONE PG transaction, then each transition is XADDed to ``breaches`` (PG first, §2.1).
* Alerts are automatic (``NOTIFIED``); every action that would move money or limit
  customers is created ``PENDING_APPROVAL``. An ``approvals`` message advances it to
  ``MITIGATED`` / ``REJECTED`` using the decision stored in PG. Nothing is ever executed.
* NFR-7: on start the current colour per limit is rebuilt from the latest
  ``limit_breaches`` row, the last transition batch is re-published (covers a crash
  between COMMIT and XADD) and decided-but-unadvanced approvals are reconciled.
"""

from __future__ import annotations

import logging
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from events.envelope import EventEnvelope, parse_aware_utc
from events.streams import (
    CG_LIMITS,
    STREAM_APPROVALS,
    STREAM_BREACHES,
    STREAM_METRICS,
    StreamClient,
)
from limits.config import (
    DEFAULT_LIMITS_CONFIG_PATH,
    SEVERITY,
    LimitsConfig,
    LimitSpec,
    Observation,
    classify,
    crossed_threshold,
    load_limits_config,
    observe,
    resolve_path,
)
from limits.store import (
    ActionRecord,
    BreachRecord,
    LimitStore,
    NewAction,
    NewBreach,
    derive_limit_status,
)

logger = logging.getLogger(__name__)

LIMIT_ENGINE_SOURCE = "limit-engine"
BREACH_EVENT_TYPE = "limit_breach"
ACTION_STATUS_EVENT_TYPE = "action_status_changed"
BREACHES_SCHEMA_VERSION = 1
METRICS_EVENT_TYPE = "metrics"
APPROVAL_EVENT_TYPE = "action_decision"
_DISPLAY_Q = Decimal("0.0001")


def _display(v: Decimal | None) -> str:
    if v is None:
        return "∞"
    try:
        return str(v.quantize(_DISPLAY_Q))
    except InvalidOperation:  # pragma: no cover - huge exponents
        return str(v)


class _SafeDict(dict):  # type: ignore[type-arg]
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_template(template: str, fields: Mapping[str, Any]) -> str:
    return string.Formatter().vformat(template, (), _SafeDict(fields))


@dataclass
class LimitState:
    colour: str = "GREEN"
    since: datetime | None = None
    breach_id: int | None = None
    last_value: Decimal | None = None
    last_as_of: datetime | None = None
    last_stale: bool = False


@dataclass(frozen=True)
class MetricsOutcome:
    as_of: datetime | None
    event_id: str
    skipped: str | None = None  # "duplicate" | "late" | "invalid"
    breaches: tuple[BreachRecord, ...] = ()
    expired: tuple[ActionRecord, ...] = ()
    held_by_stale: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApprovalOutcome:
    action_request_id: int | None
    record: ActionRecord | None
    changed: bool


@dataclass
class ProcessResult:
    metrics: list[MetricsOutcome] = field(default_factory=list)
    approvals: list[ApprovalOutcome] = field(default_factory=list)

    @property
    def breaches(self) -> list[BreachRecord]:
        return [b for m in self.metrics for b in m.breaches]


class LimitEngine:
    """Evaluates limits per `metrics` epoch and drives the action state machine."""

    def __init__(
        self,
        *,
        stream_client: StreamClient,
        dsn: str | None = None,
        store: LimitStore | None = None,
        config: LimitsConfig | None = None,
        config_path: Path | str = DEFAULT_LIMITS_CONFIG_PATH,
        consumer_name: str = "limit-engine-1",
    ) -> None:
        if store is None and dsn is None:
            raise ValueError("LimitEngine needs a DSN or a LimitStore (PG is written first)")
        self.stream_client = stream_client
        self.run_id = stream_client.run_id
        self.store = store or LimitStore(dsn)  # type: ignore[arg-type]
        self.config = config or load_limits_config(config_path)
        self.limits: dict[str, LimitSpec] = self.config.by_id()
        self.consumer_name = consumer_name
        self.states: dict[str, LimitState] = {lid: LimitState() for lid in self.limits}
        self.last_as_of: datetime | None = None
        self._initialized = False

    # -- lifecycle -----------------------------------------------------------------

    def initialize(self, *, ensure_schema: bool = True) -> None:
        if ensure_schema:
            self.store.ensure_schema()
        self.stream_client.ensure_group(STREAM_METRICS, CG_LIMITS, start_id="0")
        self.stream_client.ensure_group(STREAM_APPROVALS, CG_LIMITS, start_id="0")
        self.recover()
        self._initialized = True

    def recover(self) -> list[BreachRecord]:
        """Rebuild colours from PG, re-publish the last transition batch, reconcile approvals."""
        self.states = {lid: LimitState() for lid in self.limits}
        self.last_as_of = None
        latest = self.store.latest_breaches(self.run_id)
        for lid, rec in latest.items():
            st = self.states.setdefault(lid, LimitState())
            st.colour, st.since, st.breach_id = rec.new_state, rec.as_of, rec.id
            st.last_value, st.last_as_of, st.last_stale = rec.value, rec.as_of, rec.stale
            if self.last_as_of is None or rec.as_of > self.last_as_of:
                self.last_as_of = rec.as_of
        republished: list[BreachRecord] = []
        if self.last_as_of is not None:
            republished = self.store.breaches_at(self.run_id, self.last_as_of)
            for rec in republished:
                self._publish_breach(rec)
        for action_id in self.store.decided_pending(self.run_id):
            record, changed = self.store.apply_decision(self.run_id, action_id)
            if record is not None and changed:
                self._publish_action_status(record, "PENDING_APPROVAL")
        return republished

    # -- evaluation ------------------------------------------------------------------

    def _target(self, action_target: str | None, target_from: str | None,
                message: Mapping[str, Any]) -> str | None:
        if action_target:
            return action_target
        if not target_from:
            return None
        kind, _, path = target_from.partition(".")
        metrics = message.get("metrics")
        if not isinstance(metrics, Mapping):
            return None
        val = resolve_path(metrics.get(kind), path)
        return None if val is None else str(val)

    def _actions_for(
        self, spec: LimitSpec, previous: str, new: str, fields: Mapping[str, Any],
        message: Mapping[str, Any],
    ) -> tuple[NewAction, ...]:
        """Actions of every level crossed while worsening; a higher level's action wins
        over a lower level's action with the same key (GREEN -> RED: one alert)."""
        if SEVERITY[new] <= SEVERITY[previous]:
            return ()
        chosen: dict[str, NewAction] = {}
        for level in ("RED", "YELLOW"):
            if not (SEVERITY[previous] < SEVERITY[level] <= SEVERITY[new]):
                continue
            for a in spec.actions_for(level):
                if a.key in chosen:
                    continue
                target = self._target(a.target, a.target_from, message)
                text = render_template(a.template, {**fields, "target": target or "?"})
                chosen[a.key] = NewAction(
                    action_key=a.key,
                    action_type=a.type,
                    requires_approval=a.requires_approval,
                    severity=level,
                    target=target,
                    message=text,
                    owner=spec.owner,
                )
        return tuple(chosen[k] for k in sorted(chosen))

    def evaluate(self, message: Mapping[str, Any]) -> tuple[list[NewBreach], list[str], list[str],
                                                             dict[str, Observation]]:
        """Pure evaluation of one metrics payload against the in-memory colours."""
        as_of = message.get("as_of")
        transitions: list[NewBreach] = []
        held: list[str] = []
        missing: list[str] = []
        observations: dict[str, Observation] = {}
        for lid in sorted(self.limits):
            spec = self.limits[lid]
            state = self.states.setdefault(lid, LimitState())
            obs = observe(spec, message)
            if obs is None or not obs.present:
                missing.append(lid)
                continue
            observations[lid] = obs
            cls = classify(spec, obs, state.colour)
            if cls.held_by_stale:
                held.append(lid)
            if cls.colour == state.colour:
                continue
            threshold = crossed_threshold(spec, state.colour, cls.colour)
            fields = {
                "limit_id": lid,
                "description": spec.description,
                "value": _display(obs.value),
                "threshold": "-" if threshold is None else str(threshold),
                "previous_state": state.colour,
                "new_state": cls.colour,
                "owner": spec.owner,
                "as_of": as_of,
            }
            details: dict[str, Any] = {
                "owner": spec.owner,
                "direction": spec.direction,
                "thresholds": {
                    "yellow": None if spec.yellow is None else str(spec.yellow),
                    "red": None if spec.red is None else str(spec.red),
                },
                "hysteresis": str(spec.hysteresis),
                "raw_colour": cls.raw,
                "metric": spec.metric.to_dict(),
            }
            if obs.infinite:
                details["value_note"] = "non_positive_denominator"
            if obs.flag is not None:
                details["flag"] = obs.flag
            transitions.append(
                NewBreach(
                    limit_id=lid,
                    metric_kind=spec.metric.kind,
                    metric_path=spec.metric.path,
                    value=obs.value,
                    threshold=threshold,
                    previous_state=state.colour,
                    new_state=cls.colour,
                    stale_inputs=obs.stale_inputs,
                    details=details,
                    actions=self._actions_for(spec, state.colour, cls.colour, fields, message),
                    expire_pending=(state.colour == "RED" and cls.colour != "RED"),
                )
            )
        return transitions, held, missing, observations

    def process_metrics(self, envelope: EventEnvelope) -> MetricsOutcome:
        """Evaluate one `metrics` message (PG first, then XADD `breaches`)."""
        payload = envelope.payload
        try:
            as_of = parse_aware_utc(payload.get("as_of") or envelope.event_time, "as_of")
        except (ValueError, TypeError):
            return MetricsOutcome(as_of=None, event_id=envelope.event_id, skipped="invalid")
        if self.last_as_of is not None and as_of <= self.last_as_of:
            kind = "duplicate" if as_of == self.last_as_of else "late"
            if kind == "late":
                logger.warning("skipping late metrics as_of=%s (< %s)", as_of, self.last_as_of)
            return MetricsOutcome(as_of=as_of, event_id=envelope.event_id, skipped=kind)

        transitions, held, missing, observations = self.evaluate(payload)
        expired: tuple[ActionRecord, ...] = ()
        records: tuple[BreachRecord, ...] = ()
        if transitions:
            wm = payload.get("ledger_watermark")
            result = self.store.persist_epoch(
                run_id=self.run_id,
                as_of=as_of,
                metrics_event_id=envelope.event_id,
                price_snapshot_id=payload.get("price_snapshot_id"),
                ledger_watermark=parse_aware_utc(wm, "ledger_watermark") if wm else None,
                max_entry_id=int(payload.get("max_entry_id") or 0),
                breaches=transitions,
            )
            records, expired = result.breaches, result.expired
        # in-memory state only after PG commit
        for lid, obs in observations.items():
            st = self.states[lid]
            st.last_value, st.last_as_of, st.last_stale = obs.value, as_of, obs.stale
        for rec in records:
            st = self.states[rec.limit_id]
            st.colour, st.since, st.breach_id = rec.new_state, rec.as_of, rec.id
        self.last_as_of = as_of
        for rec in records:
            self._publish_breach(rec)
        for act in expired:
            self._publish_action_status(act, "PENDING_APPROVAL")
        return MetricsOutcome(
            as_of=as_of,
            event_id=envelope.event_id,
            breaches=records,
            expired=expired,
            held_by_stale=tuple(held),
            missing=tuple(missing),
        )

    def process_approval(self, envelope: EventEnvelope) -> ApprovalOutcome:
        """Advance an action after a human decision; PG (api-written) is the truth."""
        raw = envelope.payload.get("action_request_id")
        try:
            action_id = int(raw)
        except (TypeError, ValueError):
            logger.warning("approval without valid action_request_id: %r", raw)
            return ApprovalOutcome(action_request_id=None, record=None, changed=False)
        record, changed = self.store.apply_decision(self.run_id, action_id)
        if record is None:
            logger.warning("approval for unknown action_request_id=%s", action_id)
        elif record.status in ("MITIGATED", "REJECTED"):
            # re-publish also on redelivery (crash between UPDATE and XADD); idempotent id
            self._publish_action_status(record, "PENDING_APPROVAL")
        elif record.decision is None:
            logger.warning("approval message for undecided action %s ignored", action_id)
        return ApprovalOutcome(action_request_id=action_id, record=record, changed=changed)

    # -- publishing -------------------------------------------------------------------

    def _publish_breach(self, rec: BreachRecord) -> str:
        envelope = EventEnvelope(
            event_id=f"breach:{self.run_id}:{rec.limit_id}:{rec.as_of.isoformat()}",
            event_type=BREACH_EVENT_TYPE,
            event_time=rec.as_of,
            source=LIMIT_ENGINE_SOURCE,
            schema_version=BREACHES_SCHEMA_VERSION,
            seq=int(rec.id),
            correlation_id=rec.metrics_event_id,
            run_id=self.run_id,
            payload=rec.to_dict(),
        )
        return self.stream_client.publish(STREAM_BREACHES, envelope)

    def _publish_action_status(self, rec: ActionRecord, previous_status: str) -> str:
        payload = rec.to_dict()
        payload["previous_status"] = previous_status
        payload["new_status"] = rec.status
        envelope = EventEnvelope(
            event_id=f"action:{self.run_id}:{rec.id}:{rec.status}",
            event_type=ACTION_STATUS_EVENT_TYPE,
            event_time=rec.status_as_of,
            source=LIMIT_ENGINE_SOURCE,
            schema_version=BREACHES_SCHEMA_VERSION,
            seq=int(rec.id),
            correlation_id=f"breach-id:{rec.breach_id}",
            run_id=self.run_id,
            payload=payload,
        )
        return self.stream_client.publish(STREAM_BREACHES, envelope)

    # -- stream loop ------------------------------------------------------------------

    def _handle(self, entries: Sequence[tuple[str, str, EventEnvelope]]) -> ProcessResult:
        result = ProcessResult()
        metrics = [(mid, env) for s, mid, env in entries if s == STREAM_METRICS]
        approvals = [(mid, env) for s, mid, env in entries if s == STREAM_APPROVALS]

        def order(item: tuple[str, EventEnvelope]) -> tuple[datetime, str]:
            env = item[1]
            try:
                t = parse_aware_utc(env.payload.get("as_of") or env.event_time, "as_of")
            except (ValueError, TypeError):
                t = env.event_time
            return t, item[0]

        for mid, env in sorted(metrics, key=order):
            if env.event_type != METRICS_EVENT_TYPE:
                self.stream_client.ack(STREAM_METRICS, CG_LIMITS, mid)
                continue
            outcome = self.process_metrics(env)
            if outcome.skipped == "invalid":
                self.stream_client.publish_dlq(
                    "validation", env, "metrics without valid as_of",
                    source_stream=STREAM_METRICS, source_message_id=mid,
                )
            result.metrics.append(outcome)
            self.stream_client.ack(STREAM_METRICS, CG_LIMITS, mid)
        for mid, env in approvals:
            result.approvals.append(self.process_approval(env))
            self.stream_client.ack(STREAM_APPROVALS, CG_LIMITS, mid)
        return result

    def _read(self, cursor: str, count: int, block_ms: int) -> list[tuple[str, str, EventEnvelope]]:
        raw = self.stream_client.read_group_raw(
            streams={STREAM_METRICS: cursor, STREAM_APPROVALS: cursor},
            group=CG_LIMITS,
            consumer=self.consumer_name,
            count=count,
            block_ms=block_ms,
        )
        out: list[tuple[str, str, EventEnvelope]] = []
        for stream, mid, fields in raw:
            try:
                out.append((stream, mid, EventEnvelope.from_redis_fields(fields)))
            except (KeyError, ValueError, TypeError) as exc:
                self.stream_client.publish_dlq(
                    "validation", fields, f"unparseable envelope: {exc}",
                    source_stream=stream, source_message_id=mid,
                )
                self.stream_client.ack(stream, CG_LIMITS, mid)
        return out

    def process_once(self, *, count: int = 500, block_ms: int = 0) -> ProcessResult:
        if not self._initialized:
            self.initialize()
        return self._handle(self._read(">", count, block_ms))

    def recover_pending(self, count: int = 500) -> ProcessResult:
        """Re-process this consumer's unacknowledged messages (after a crash)."""
        if not self._initialized:
            self.initialize()
        return self._handle(self._read("0", count, 0))

    # -- views -----------------------------------------------------------------------

    def current_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for lid in sorted(self.limits):
            st = self.states.get(lid, LimitState())
            actions = (
                self.store.episode_actions(self.run_id, lid, st.breach_id)
                if st.breach_id is not None
                else []
            )
            out[lid] = {
                "colour": st.colour,
                "status": derive_limit_status(st.colour, actions),
                "since": st.since.isoformat() if st.since else None,
                "last_value": None if st.last_value is None else str(st.last_value),
                "last_as_of": st.last_as_of.isoformat() if st.last_as_of else None,
                "last_stale": st.last_stale,
            }
        return out
