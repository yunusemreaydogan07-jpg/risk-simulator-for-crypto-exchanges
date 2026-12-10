"""``agent_notes`` storage (Hafta 7; SYSTEM_DESIGN §2.2, §2.9; NFR-8, NFR-9; ADR-0007).

The api is the single writer of ``agent_notes``. ``NoteWriter`` is its second (and last)
write-enabled handle besides ``DecisionWriter``: it opens its own connection per call and
executes exactly one fixed ``INSERT ... ON CONFLICT DO NOTHING`` into ``agent_notes``. It is
reachable only through ``POST /internal/notes`` which agent-runner's own code calls after
number verification; the endpoint is never offered to the LLM as a tool.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import Jsonb

from limits.store import apply_week5_migrations

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEEK7_MIGRATION_PATH = REPO_ROOT / "migrations" / "0005_week7_agent_notes.sql"

NOTE_KINDS = ("breach_note", "board_report", "scenario_suggestion")

NOTE_COLUMNS = (
    "id", "run_id", "kind", "subject_key", "breach_id", "limit_id", "as_of",
    "ledger_watermark", "max_entry_id", "price_snapshot_id", "model", "note_markdown",
    "structured", "tool_calls", "verification", "verification_passed", "attempts",
    "created_at",
)
NOTE_SELECT = "SELECT " + ", ".join(NOTE_COLUMNS) + " FROM agent_notes"


def apply_week7_migrations(dsn: str) -> None:
    """Idempotently apply Week 1/2/4/5 schema plus the Week 7 ``agent_notes`` table."""
    apply_week5_migrations(dsn)
    sql_text = DEFAULT_WEEK7_MIGRATION_PATH.read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(sql_text)


def subject_key_for(kind: str, *, breach_id: int | None, as_of: datetime,
                    subject_key: str | None) -> str:
    """Idempotency key: one breach note per breach; otherwise caller key or as_of."""
    if kind == "breach_note":
        return f"breach:{breach_id}"
    if subject_key is not None and subject_key.strip():
        return subject_key.strip()
    return as_of.isoformat()


@dataclass(frozen=True)
class NoteRecord:
    id: int
    run_id: str
    kind: str
    subject_key: str
    breach_id: int | None
    limit_id: str | None
    as_of: datetime
    ledger_watermark: datetime | None
    max_entry_id: int
    price_snapshot_id: int | None
    model: str
    note_markdown: str
    structured: Any
    tool_calls: Any
    verification: Any
    verification_passed: bool
    attempts: int
    created_at: datetime | None

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> NoteRecord:
        d = dict(zip(NOTE_COLUMNS, row, strict=True))
        d["max_entry_id"] = int(d["max_entry_id"] or 0)
        return cls(**d)

    def to_dict(self, *, include_tool_calls: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "note_id": self.id,
            "run_id": self.run_id,
            "kind": self.kind,
            "subject_key": self.subject_key,
            "breach_id": self.breach_id,
            "limit_id": self.limit_id,
            "as_of": self.as_of,
            "ledger_watermark": self.ledger_watermark,
            "max_entry_id": self.max_entry_id,
            "price_snapshot_id": self.price_snapshot_id,
            "model": self.model,
            "note_markdown": self.note_markdown,
            "structured": self.structured,
            "verification": self.verification,
            "verification_passed": self.verification_passed,
            "attempts": self.attempts,
            "created_at": self.created_at,
        }
        if include_tool_calls:
            out["tool_calls"] = self.tool_calls
        else:
            out["tool_call_count"] = len(self.tool_calls or [])
        return out


class NoteWriter:
    """Insert-only writer for ``agent_notes`` (own connection, one fixed statement)."""

    _INSERT = (
        "INSERT INTO agent_notes (run_id, kind, subject_key, breach_id, limit_id, as_of, "
        "ledger_watermark, max_entry_id, price_snapshot_id, model, note_markdown, structured, "
        "tool_calls, verification, verification_passed, attempts) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (run_id, kind, subject_key) DO NOTHING RETURNING "
        + ", ".join(NOTE_COLUMNS)
    )

    def __init__(self, dsn: str, run_id: str) -> None:
        params = conninfo_to_dict(dsn)
        params.setdefault("connect_timeout", "3")
        params["options"] = (
            str(params.get("options") or "") + " -c statement_timeout=5000"
        ).strip()
        self._dsn = make_conninfo(**params)
        self.run_id = run_id

    def insert(
        self,
        *,
        kind: str,
        subject_key: str,
        breach_id: int | None,
        limit_id: str | None,
        as_of: datetime,
        ledger_watermark: datetime | None,
        max_entry_id: int,
        price_snapshot_id: int | None,
        model: str,
        note_markdown: str,
        structured: Any,
        tool_calls: Any,
        verification: dict[str, Any],
        attempts: int,
    ) -> NoteRecord | None:
        """Insert the note; None if a note with the same idempotency key already exists."""
        passed = bool(verification.get("passed", False))
        verification = {**verification, "passed": passed}
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                self._INSERT,
                (self.run_id, kind, subject_key, breach_id, limit_id, as_of, ledger_watermark,
                 max_entry_id, price_snapshot_id, model, note_markdown, Jsonb(structured),
                 Jsonb(tool_calls), Jsonb(verification), passed, attempts),
            ).fetchone()
        return NoteRecord.from_row(row) if row else None
