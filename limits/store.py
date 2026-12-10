"""PostgreSQL persistence for the limit-engine: ``limit_breaches`` and ``action_requests``.

Ownership (SYSTEM_DESIGN §2.2): limit-engine writes breach rows, action proposals and
action ``status``; the api writes only the decision fields of ``action_requests``
(``decision``, ``decided_by``, ``decided_at``, ``reason``, ``decision_as_of``).
Every write happens *before* the corresponding ``breaches`` XADD (dual-write rule §2.1).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from risk.store import apply_week4_migrations, canonical

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEEK5_MIGRATION_PATH = REPO_ROOT / "migrations" / "0004_week5_limits.sql"

ACTION_STATUSES = ("NOTIFIED", "PENDING_APPROVAL", "MITIGATED", "REJECTED", "EXPIRED")
LIMIT_STATUSES = ("GREEN", "YELLOW", "RED", "RED_PENDING_APPROVAL", "MITIGATED", "REJECTED")


def apply_week5_migrations(dsn: str) -> None:
    """Idempotently apply Week 1/2/4 schema plus the Week 5 limit/action tables."""
    apply_week4_migrations(dsn)
    sql_text = DEFAULT_WEEK5_MIGRATION_PATH.read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(sql_text)


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

_ACTION_COLUMNS = (
    "id", "run_id", "breach_id", "limit_id", "action_key", "action_type",
    "requires_approval", "severity", "target", "message", "owner", "status", "as_of",
    "price_snapshot_id", "ledger_watermark", "max_entry_id", "status_as_of",
    "resolution_note", "decision", "decided_by", "decided_at", "reason", "decision_as_of",
    "created_at",
)
ACTION_SELECT = "SELECT " + ", ".join(_ACTION_COLUMNS) + " FROM action_requests"

_BREACH_COLUMNS = (
    "id", "run_id", "as_of", "limit_id", "metric_kind", "metric_path", "value", "threshold",
    "previous_state", "new_state", "stale", "stale_inputs", "price_snapshot_id",
    "ledger_watermark", "max_entry_id", "metrics_event_id", "details", "created_at",
)
BREACH_SELECT = "SELECT " + ", ".join(_BREACH_COLUMNS) + " FROM limit_breaches"


def _iso(v: datetime | None) -> str | None:
    return None if v is None else v.isoformat()


@dataclass(frozen=True)
class ActionRecord:
    id: int
    run_id: str
    breach_id: int
    limit_id: str
    action_key: str
    action_type: str
    requires_approval: bool
    severity: str
    target: str | None
    message: str
    owner: str
    status: str
    as_of: datetime
    price_snapshot_id: int | None
    ledger_watermark: datetime | None
    max_entry_id: int
    status_as_of: datetime
    resolution_note: str | None = None
    decision: str | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    reason: str | None = None
    decision_as_of: datetime | None = None
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> ActionRecord:
        d = dict(zip(_ACTION_COLUMNS, row, strict=True))
        d["max_entry_id"] = int(d["max_entry_id"] or 0)
        return cls(**d)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_request_id": self.id,
            "breach_id": self.breach_id,
            "limit_id": self.limit_id,
            "action_key": self.action_key,
            "action_type": self.action_type,
            "requires_approval": self.requires_approval,
            "severity": self.severity,
            "target": self.target,
            "message": self.message,
            "owner": self.owner,
            "status": self.status,
            "as_of": _iso(self.as_of),
            "price_snapshot_id": self.price_snapshot_id,
            "ledger_watermark": _iso(self.ledger_watermark),
            "max_entry_id": self.max_entry_id,
            "status_as_of": _iso(self.status_as_of),
            "resolution_note": self.resolution_note,
            "decision": self.decision,
            "decided_by": self.decided_by,
            "decided_at": _iso(self.decided_at),
            "reason": self.reason,
            "decision_as_of": _iso(self.decision_as_of),
        }


@dataclass(frozen=True)
class BreachRecord:
    id: int
    run_id: str
    as_of: datetime
    limit_id: str
    metric_kind: str
    metric_path: str
    value: Decimal | None
    threshold: Decimal | None
    previous_state: str
    new_state: str
    stale: bool
    stale_inputs: tuple[str, ...]
    price_snapshot_id: int | None
    ledger_watermark: datetime | None
    max_entry_id: int
    metrics_event_id: str
    details: dict[str, Any]
    created_at: datetime | None = None
    actions: tuple[ActionRecord, ...] = field(default_factory=tuple)
    inserted: bool = True

    @classmethod
    def from_row(
        cls, row: Sequence[Any], actions: Iterable[ActionRecord] = (), inserted: bool = True
    ) -> BreachRecord:
        d = dict(zip(_BREACH_COLUMNS, row, strict=True))
        d["stale_inputs"] = tuple(sorted(d["stale_inputs"] or []))
        d["details"] = dict(d["details"] or {})
        d["max_entry_id"] = int(d["max_entry_id"] or 0)
        d["value"] = None if d["value"] is None else Decimal(d["value"])
        d["threshold"] = None if d["threshold"] is None else Decimal(d["threshold"])
        return cls(**d, actions=tuple(actions), inserted=inserted)

    @property
    def worsened(self) -> bool:
        order = {"GREEN": 0, "YELLOW": 1, "RED": 2}
        return order[self.new_state] > order[self.previous_state]

    def to_dict(self) -> dict[str, Any]:
        return {
            "breach_id": self.id,
            "run_id": self.run_id,
            "as_of": _iso(self.as_of),
            "limit_id": self.limit_id,
            "metric": {"kind": self.metric_kind, "path": self.metric_path},
            "value": None if self.value is None else str(self.value),
            "threshold": None if self.threshold is None else str(self.threshold),
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "transition": "worsened" if self.worsened else "improved",
            "stale": self.stale,
            "stale_inputs": list(self.stale_inputs),
            "price_snapshot_id": self.price_snapshot_id,
            "ledger_watermark": _iso(self.ledger_watermark),
            "max_entry_id": self.max_entry_id,
            "metrics_event_id": self.metrics_event_id,
            "details": self.details,
            "actions": [a.to_dict() for a in self.actions],
        }


@dataclass(frozen=True)
class NewAction:
    action_key: str
    action_type: str
    requires_approval: bool
    severity: str
    target: str | None
    message: str
    owner: str


@dataclass(frozen=True)
class NewBreach:
    limit_id: str
    metric_kind: str
    metric_path: str
    value: Decimal | None
    threshold: Decimal | None
    previous_state: str
    new_state: str
    stale_inputs: frozenset[str]
    details: Mapping[str, Any]
    actions: tuple[NewAction, ...] = ()
    expire_pending: bool = False  # left RED: close undecided approval requests


@dataclass(frozen=True)
class EpochPersistResult:
    breaches: tuple[BreachRecord, ...]
    expired: tuple[ActionRecord, ...]


def derive_limit_status(colour: str, episode_actions: Iterable[ActionRecord]) -> str:
    """Externally visible limit status (ADR-0004 state machine).

    GREEN / YELLOW are the colour. A RED limit is ``RED_PENDING_APPROVAL`` while any
    approval-requiring action of the current red episode waits for a decision, then
    ``MITIGATED`` (some action approved) or ``REJECTED`` (all decided actions rejected);
    a RED limit without approval-requiring actions is plain ``RED``.
    """
    if colour != "RED":
        return colour
    approval = [a for a in episode_actions if a.requires_approval]
    if any(a.status == "PENDING_APPROVAL" for a in approval):
        return "RED_PENDING_APPROVAL"
    if any(a.status == "MITIGATED" for a in approval):
        return "MITIGATED"
    if any(a.status == "REJECTED" for a in approval):
        return "REJECTED"
    return "RED"


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class LimitStore:
    """All limit-engine reads/writes (single writer of breaches and action proposals)."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def ensure_schema(self) -> None:
        apply_week5_migrations(self.dsn)

    # -- recovery (NFR-7) --------------------------------------------------------

    def latest_breaches(self, run_id: str) -> dict[str, BreachRecord]:
        """Most recent transition per limit (its `new_state` is the current colour)."""
        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT DISTINCT ON (limit_id) " + ", ".join(_BREACH_COLUMNS)
                + " FROM limit_breaches WHERE run_id = %s ORDER BY limit_id, as_of DESC",
                (run_id,),
            ).fetchall()
        return {r[3]: BreachRecord.from_row(r) for r in rows}

    def breaches_at(self, run_id: str, as_of: datetime) -> list[BreachRecord]:
        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute(
                BREACH_SELECT + " WHERE run_id = %s AND as_of = %s ORDER BY limit_id",
                (run_id, as_of),
            ).fetchall()
            out = []
            for r in rows:
                acts = conn.execute(
                    ACTION_SELECT + " WHERE breach_id = %s ORDER BY id", (r[0],)
                ).fetchall()
                out.append(
                    BreachRecord.from_row(r, [ActionRecord.from_row(a) for a in acts], False)
                )
        return out

    def decided_pending(self, run_id: str) -> list[int]:
        """Approval requests already decided in PG whose status was not advanced yet."""
        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute(
                "SELECT id FROM action_requests WHERE run_id = %s "
                "AND status = 'PENDING_APPROVAL' AND decision IS NOT NULL ORDER BY id",
                (run_id,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def action(self, action_id: int) -> ActionRecord | None:
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute(ACTION_SELECT + " WHERE id = %s", (action_id,)).fetchone()
        return ActionRecord.from_row(row) if row else None

    def episode_actions(self, run_id: str, limit_id: str, breach_id: int) -> list[ActionRecord]:
        with psycopg.connect(self.dsn) as conn:
            rows = conn.execute(
                ACTION_SELECT + " WHERE run_id = %s AND limit_id = %s AND breach_id = %s"
                " ORDER BY id",
                (run_id, limit_id, breach_id),
            ).fetchall()
        return [ActionRecord.from_row(r) for r in rows]

    # -- writes ---------------------------------------------------------------------

    def persist_epoch(
        self,
        *,
        run_id: str,
        as_of: datetime,
        metrics_event_id: str,
        price_snapshot_id: int | None,
        ledger_watermark: datetime | None,
        max_entry_id: int,
        breaches: Sequence[NewBreach],
    ) -> EpochPersistResult:
        """Write all transitions of one `metrics` message in ONE transaction.

        Idempotent: an already-persisted `(run_id, limit_id, as_of)` returns the stored
        row (and its actions) with ``inserted=False`` so it can be re-published.
        """
        out: list[BreachRecord] = []
        expired: list[ActionRecord] = []
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                for nb in sorted(breaches, key=lambda b: b.limit_id):
                    cur.execute(
                        """
                        INSERT INTO limit_breaches (
                            run_id, as_of, limit_id, metric_kind, metric_path, value,
                            threshold, previous_state, new_state, stale, stale_inputs,
                            price_snapshot_id, ledger_watermark, max_entry_id,
                            metrics_event_id, details
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (run_id, limit_id, as_of) DO NOTHING
                        RETURNING """ + ", ".join(_BREACH_COLUMNS),
                        (
                            run_id, as_of, nb.limit_id, nb.metric_kind, nb.metric_path,
                            nb.value, nb.threshold, nb.previous_state, nb.new_state,
                            bool(nb.stale_inputs), Jsonb(sorted(nb.stale_inputs)),
                            price_snapshot_id, ledger_watermark, int(max_entry_id),
                            metrics_event_id, Jsonb(canonical(dict(nb.details))),
                        ),
                    )
                    row = cur.fetchone()
                    inserted = row is not None
                    if row is None:
                        cur.execute(
                            BREACH_SELECT + " WHERE run_id = %s AND limit_id = %s AND as_of = %s",
                            (run_id, nb.limit_id, as_of),
                        )
                        row = cur.fetchone()
                        assert row is not None
                    breach_id = int(row[0])
                    if inserted:
                        for na in nb.actions:
                            cur.execute(
                                """
                                INSERT INTO action_requests (
                                    run_id, breach_id, limit_id, action_key, action_type,
                                    requires_approval, severity, target, message, owner,
                                    status, as_of, price_snapshot_id, ledger_watermark,
                                    max_entry_id, status_as_of
                                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                ON CONFLICT (breach_id, action_key) DO NOTHING
                                """,
                                (
                                    run_id, breach_id, nb.limit_id, na.action_key,
                                    na.action_type, na.requires_approval, na.severity,
                                    na.target, na.message, na.owner,
                                    "PENDING_APPROVAL" if na.requires_approval else "NOTIFIED",
                                    as_of, price_snapshot_id, ledger_watermark,
                                    int(max_entry_id), as_of,
                                ),
                            )
                        if nb.expire_pending:
                            cur.execute(
                                """
                                UPDATE action_requests
                                SET status = 'EXPIRED', status_as_of = %s, resolution_note = %s
                                WHERE run_id = %s AND limit_id = %s
                                  AND status = 'PENDING_APPROVAL' AND decision IS NULL
                                  AND breach_id <> %s
                                RETURNING """ + ", ".join(_ACTION_COLUMNS),
                                (
                                    as_of,
                                    f"limit {nb.previous_state} -> {nb.new_state} before any"
                                    " decision; closed undecided (nothing executed)",
                                    run_id, nb.limit_id, breach_id,
                                ),
                            )
                            expired.extend(ActionRecord.from_row(r) for r in cur.fetchall())
                    cur.execute(ACTION_SELECT + " WHERE breach_id = %s ORDER BY id", (breach_id,))
                    acts = [ActionRecord.from_row(r) for r in cur.fetchall()]
                    out.append(BreachRecord.from_row(row, acts, inserted))
        return EpochPersistResult(breaches=tuple(out), expired=tuple(expired))

    def apply_decision(self, run_id: str, action_id: int) -> tuple[ActionRecord | None, bool]:
        """Advance a decided approval request: PENDING_APPROVAL -> MITIGATED | REJECTED.

        The decision itself is read from PG (the api wrote it); nothing is executed.
        Returns ``(record, changed)``; ``record`` is None for an unknown id/run.
        """
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute(
                """
                UPDATE action_requests
                SET status = CASE decision WHEN 'approve' THEN 'MITIGATED' ELSE 'REJECTED' END,
                    status_as_of = COALESCE(decision_as_of, as_of),
                    resolution_note = CASE decision
                        WHEN 'approve' THEN 'approved by human; decision recorded only, '
                                            || 'no automatic execution'
                        ELSE 'rejected by human' END
                WHERE id = %s AND run_id = %s AND status = 'PENDING_APPROVAL'
                  AND decision IS NOT NULL
                RETURNING """ + ", ".join(_ACTION_COLUMNS),
                (action_id, run_id),
            ).fetchone()
            if row is not None:
                return ActionRecord.from_row(row), True
            row = conn.execute(
                ACTION_SELECT + " WHERE id = %s AND run_id = %s", (action_id, run_id)
            ).fetchone()
        return (ActionRecord.from_row(row) if row else None), False
