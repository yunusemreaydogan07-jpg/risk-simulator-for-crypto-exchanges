"""Idempotent database migrations and Week 2 account bootstrapping."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import yaml

from ledger.repository import LedgerRepository
from ledger.seed_loader import load_seed

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA_PATH = REPO_ROOT / "ledger" / "schema.sql"
DEFAULT_WEEK2_MIGRATION_PATH = REPO_ROOT / "migrations" / "0002_week2_streaming.sql"


def ensure_test_database(admin_dsn: str, db_name: str) -> str:
    """Ensure an isolated test database exists and return a psycopg DSN pointing to it."""
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,))
            if cur.fetchone() is None:
                cur.execute(f'CREATE DATABASE "{db_name}"')

    base = admin_dsn.rsplit("/", 1)[0]
    return f"{base}/{db_name}"


def apply_week2_migrations(dsn: str) -> None:
    """Idempotently apply Week 1 ledger schema and Week 2 streaming DDL extensions."""
    schema_sql = DEFAULT_SCHEMA_PATH.read_text(encoding="utf-8")
    week2_sql = DEFAULT_WEEK2_MIGRATION_PATH.read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(schema_sql)
        conn.execute(week2_sql)


def bootstrap_week2_accounts(
    dsn: str,
    seed_path: Path | str = REPO_ROOT / "seed.yaml",
    locations_path: Path | str = REPO_ROOT / "config" / "locations.yaml",
) -> None:
    """Apply migrations, load seed.yaml idempotently, and upsert in_transit/counterparty_ref."""
    apply_week2_migrations(dsn)
    repo = LedgerRepository(dsn=dsn)
    load_seed(repo, seed_path)

    loc_path = Path(locations_path)
    loc_data: dict[str, Any] = yaml.safe_load(loc_path.read_text(encoding="utf-8"))

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            # Ensure counterparty_ref is populated on seed counterparty accounts if desired,
            # or kept clean via COALESCE(counterparty_ref, code). We explicitly set
            # counterparty_ref = code for seed counterparties and NULL for self-custody/pool/equity,
            # while in_transit accounts inherit their risk owner's counterparty_ref.
            cur.execute(
                """
                UPDATE accounts
                SET counterparty_ref = CASE WHEN is_counterparty THEN code ELSE NULL END
                WHERE category <> 'in_transit'
                """
            )

            for acct in loc_data.get("in_transit_accounts", []):
                cur.execute(
                    """
                    INSERT INTO accounts (
                        code,
                        name,
                        account_type,
                        category,
                        access_tier,
                        is_counterparty,
                        counterparty_ref,
                        description
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (code) DO UPDATE SET
                        name = EXCLUDED.name,
                        account_type = EXCLUDED.account_type,
                        category = EXCLUDED.category,
                        access_tier = EXCLUDED.access_tier,
                        is_counterparty = EXCLUDED.is_counterparty,
                        counterparty_ref = EXCLUDED.counterparty_ref,
                        description = EXCLUDED.description
                    """,
                    (
                        acct["code"],
                        acct["name"],
                        acct["account_type"],
                        acct["category"],
                        acct["access_tier"],
                        bool(acct.get("is_counterparty", False)),
                        acct.get("counterparty_ref"),
                        str(acct.get("description", "")),
                    ),
                )
