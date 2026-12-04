"""Pytest fixtures providing an isolated PostgreSQL test database for ledger invariants."""

from __future__ import annotations

from pathlib import Path

import psycopg
import pytest

from ledger.repository import LedgerRepository
from ledger.seed_loader import load_seed

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
TEST_DB_NAME = "demoborsa_risk_test"
TEST_DSN = f"postgresql://risk:riskpass@localhost:5432/{TEST_DB_NAME}"
SEED_PATH = Path(__file__).resolve().parent.parent / "seed.yaml"


@pytest.fixture(scope="session")
def test_db_dsn() -> str:
    """Ensure the isolated demoborsa_risk_test database exists without touching demoborsa_risk."""
    with psycopg.connect(ADMIN_DSN, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (TEST_DB_NAME,),
            )
            if cur.fetchone() is None:
                cur.execute(f"CREATE DATABASE {TEST_DB_NAME}")
    return TEST_DSN


@pytest.fixture()
def repo(test_db_dsn: str) -> LedgerRepository:
    """Return a clean LedgerRepository targeting demoborsa_risk_test with initialized schema."""
    repository = LedgerRepository(dsn=test_db_dsn)
    repository.init_schema()
    with psycopg.connect(test_db_dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE TABLE postings, journal_entries, accounts RESTART IDENTITY CASCADE"
            )
    return repository


@pytest.fixture()
def seeded_repo(repo: LedgerRepository) -> LedgerRepository:
    """Return a LedgerRepository pre-populated from seed.yaml."""
    load_seed(repo, SEED_PATH)
    return repo
