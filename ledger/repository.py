"""PostgreSQL double-entry ledger repository with ACID and idempotency guarantees."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from ledger.exceptions import (
    IdempotencyConflictError,
    InvalidPostingError,
    UnbalancedEntryError,
)
from ledger.models import (
    AccountBalance,
    AccountSpec,
    JournalEntrySpec,
    RecordResult,
)

DEFAULT_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql://risk:riskpass@localhost:5432/demoborsa_risk",
)


def _validate_aware_datetime(value: datetime, field_name: str) -> None:
    """Ensure a datetime object is timezone-aware."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise InvalidPostingError(f"{field_name} must be a timezone-aware datetime")


def _canonicalize_postings(
    postings: Sequence[tuple[str, str, Decimal]],
) -> list[tuple[str, str, Decimal]]:
    """Return a deterministic canonical representation of posting tuples for comparison."""
    return sorted(
        (
            account_code.strip(),
            asset.strip().upper(),
            amount.normalize(),
        )
        for account_code, asset, amount in postings
    )


class LedgerRepository:
    """Repository managing chart-of-accounts, journal entries, postings, and queries."""

    def __init__(self, dsn: str | None = None) -> None:
        """Initialize the repository with an explicit DSN or environment fallback."""
        self.dsn = dsn if dsn is not None else os.getenv("DATABASE_URL", DEFAULT_DSN)

    def init_schema(self) -> None:
        """Apply the DDL schema and deferred balance constraint trigger idempotently."""
        schema_sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.dsn) as conn:
            conn.execute(schema_sql)

    def upsert_account(self, spec: AccountSpec) -> int:
        """Insert or update an account record by code and return its database ID."""
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO accounts (
                        code,
                        name,
                        account_type,
                        category,
                        access_tier,
                        is_counterparty,
                        description
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (code) DO UPDATE SET
                        name = EXCLUDED.name,
                        account_type = EXCLUDED.account_type,
                        category = EXCLUDED.category,
                        access_tier = EXCLUDED.access_tier,
                        is_counterparty = EXCLUDED.is_counterparty,
                        description = EXCLUDED.description
                    RETURNING id
                    """,
                    (
                        spec.code,
                        spec.name,
                        spec.account_type,
                        spec.category,
                        spec.access_tier,
                        spec.is_counterparty,
                        spec.description,
                    ),
                )
                row = cur.fetchone()
                assert row is not None
                return int(row[0])

    def _verify_existing_entry(
        self,
        cur: psycopg.Cursor[Any],
        existing_row: tuple[Any, ...],
        spec: JournalEntrySpec,
    ) -> RecordResult:
        """Verify an existing journal entry matches the incoming spec for idempotency."""
        existing_id, existing_entry_type, existing_event_time = existing_row
        if existing_entry_type != spec.entry_type:
            raise IdempotencyConflictError(
                f"Idempotency key '{spec.idempotency_key}' already exists with "
                f"entry_type={existing_entry_type!r}, got {spec.entry_type!r}"
            )

        cur.execute(
            """
            SELECT a.code, p.asset, p.amount
            FROM postings p
            JOIN accounts a ON a.id = p.account_id
            WHERE p.journal_entry_id = %s
            """,
            (existing_id,),
        )
        existing_postings = _canonicalize_postings(cur.fetchall())
        incoming_postings = _canonicalize_postings(
            [(p.account_code, p.asset, p.amount) for p in spec.postings]
        )
        if existing_postings != incoming_postings:
            raise IdempotencyConflictError(
                f"Idempotency key '{spec.idempotency_key}' already exists with different postings"
            )

        return RecordResult(
            entry_id=int(existing_id),
            created=False,
            idempotency_key=spec.idempotency_key,
            event_time=existing_event_time,
        )

    def record_entry(self, spec: JournalEntrySpec) -> RecordResult:
        """Record a balanced multi-leg journal entry idempotently within an ACID transaction."""
        if len(spec.postings) < 2:
            raise InvalidPostingError(
                f"Journal entry '{spec.idempotency_key}' must have at least 2 postings"
            )

        asset_sums: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for posting in spec.postings:
            asset_sums[posting.asset] += posting.amount

        unbalanced = {
            asset: total for asset, total in asset_sums.items() if total != Decimal("0")
        }
        if unbalanced:
            details = ", ".join(
                f"{asset}={total}" for asset, total in sorted(unbalanced.items())
            )
            raise UnbalancedEntryError(
                f"Journal entry '{spec.idempotency_key}' is unbalanced: {details}"
            )

        try:
            with psycopg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, entry_type, event_time
                        FROM journal_entries
                        WHERE idempotency_key = %s
                        FOR UPDATE
                        """,
                        (spec.idempotency_key,),
                    )
                    existing_row = cur.fetchone()
                    if existing_row is not None:
                        return self._verify_existing_entry(cur, existing_row, spec)

                    account_codes = sorted({p.account_code for p in spec.postings})
                    cur.execute(
                        "SELECT code, id FROM accounts WHERE code = ANY(%s)",
                        (account_codes,),
                    )
                    account_ids = {row[0]: int(row[1]) for row in cur.fetchall()}
                    missing_codes = [c for c in account_codes if c not in account_ids]
                    if missing_codes:
                        raise InvalidPostingError(
                            f"Unknown account code(s): {', '.join(missing_codes)}"
                        )

                    cur.execute(
                        """
                        INSERT INTO journal_entries (
                            idempotency_key,
                            entry_type,
                            event_time,
                            description,
                            metadata
                        )
                        VALUES (%s, %s, %s, %s, %s)
                        RETURNING id, event_time
                        """,
                        (
                            spec.idempotency_key,
                            spec.entry_type,
                            spec.event_time,
                            spec.description,
                            Jsonb(spec.metadata),
                        ),
                    )
                    inserted_row = cur.fetchone()
                    assert inserted_row is not None
                    entry_id, inserted_event_time = inserted_row

                    cur.executemany(
                        """
                        INSERT INTO postings (journal_entry_id, account_id, asset, amount)
                        VALUES (%s, %s, %s, %s)
                        """,
                        [
                            (
                                entry_id,
                                account_ids[posting.account_code],
                                posting.asset,
                                posting.amount,
                            )
                            for posting in spec.postings
                        ],
                    )

                    return RecordResult(
                        entry_id=int(entry_id),
                        created=True,
                        idempotency_key=spec.idempotency_key,
                        event_time=inserted_event_time,
                    )
        except psycopg.errors.UniqueViolation as exc:
            with psycopg.connect(self.dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, entry_type, event_time
                        FROM journal_entries
                        WHERE idempotency_key = %s
                        """,
                        (spec.idempotency_key,),
                    )
                    existing_row = cur.fetchone()
                    if existing_row is None:
                        raise IdempotencyConflictError(
                            f"Idempotency conflict on '{spec.idempotency_key}'"
                        ) from exc
                    return self._verify_existing_entry(cur, existing_row, spec)

    def get_balances(
        self,
        as_of: datetime | None = None,
        asset: str | None = None,
    ) -> list[AccountBalance]:
        """Return non-zero aggregated account balances, optionally filtered by time and asset."""
        conditions: list[str] = []
        params: list[Any] = []

        if as_of is not None:
            _validate_aware_datetime(as_of, "as_of")
            conditions.append("je.event_time <= %s")
            params.append(as_of)

        if asset is not None:
            if not isinstance(asset, str) or not asset.strip():
                raise InvalidPostingError("asset filter must be a non-empty string")
            conditions.append("p.asset = %s")
            params.append(asset.strip().upper())

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        query = f"""
            SELECT
                a.code,
                a.name,
                a.account_type,
                a.category,
                a.access_tier,
                a.is_counterparty,
                p.asset,
                SUM(p.amount) AS signed_balance
            FROM postings p
            JOIN accounts a ON a.id = p.account_id
            JOIN journal_entries je ON je.id = p.journal_entry_id
            {where_clause}
            GROUP BY
                a.id,
                a.code,
                a.name,
                a.account_type,
                a.category,
                a.access_tier,
                a.is_counterparty,
                p.asset
            HAVING SUM(p.amount) <> 0
            ORDER BY a.code, p.asset
        """

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()

        balances: list[AccountBalance] = []
        for row in rows:
            account_type = str(row[2])
            signed_balance = Decimal(row[7])
            normal_balance = (
                signed_balance if account_type == "asset" else -signed_balance
            )
            balances.append(
                AccountBalance(
                    account_code=str(row[0]),
                    account_name=str(row[1]),
                    account_type=account_type,
                    category=str(row[3]),
                    access_tier=str(row[4]),
                    is_counterparty=bool(row[5]),
                    asset=str(row[6]),
                    signed_balance=signed_balance,
                    normal_balance=normal_balance,
                )
            )
        return balances

    def get_asset_conservation_sum(
        self,
        asset: str,
        as_of: datetime | None = None,
    ) -> Decimal:
        """Return total signed postings for an asset (always 0 under double-entry conservation)."""
        if not isinstance(asset, str) or not asset.strip():
            raise InvalidPostingError("asset must be a non-empty string")
        norm_asset = asset.strip().upper()

        conditions = ["p.asset = %s"]
        params: list[Any] = [norm_asset]

        if as_of is not None:
            _validate_aware_datetime(as_of, "as_of")
            conditions.append("je.event_time <= %s")
            params.append(as_of)

        query = f"""
            SELECT COALESCE(SUM(p.amount), 0)
            FROM postings p
            JOIN journal_entries je ON je.id = p.journal_entry_id
            WHERE {' AND '.join(conditions)}
        """

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
                assert row is not None
                return Decimal(row[0])

    def get_net_open_positions(
        self,
        as_of: datetime | None = None,
    ) -> dict[str, Decimal]:
        """Compute exchange net open positions (assets + signed liabilities) per asset."""
        conditions = ["a.account_type IN ('asset', 'liability')"]
        params: list[Any] = []

        if as_of is not None:
            _validate_aware_datetime(as_of, "as_of")
            conditions.append("je.event_time <= %s")
            params.append(as_of)

        query = f"""
            SELECT p.asset, SUM(p.amount)
            FROM postings p
            JOIN accounts a ON a.id = p.account_id
            JOIN journal_entries je ON je.id = p.journal_entry_id
            WHERE {' AND '.join(conditions)}
            GROUP BY p.asset
            ORDER BY p.asset
        """

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                rows = cur.fetchall()

        return {str(row[0]): Decimal(row[1]) for row in rows}
