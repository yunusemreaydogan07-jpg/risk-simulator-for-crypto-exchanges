"""Comprehensive live-PostgreSQL integration tests for the DemoBorsa ledger."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from ledger.exceptions import (
    IdempotencyConflictError,
    InvalidPostingError,
    UnbalancedEntryError,
)
from ledger.models import (
    AccountBalance,
    AccountSpec,
    JournalEntrySpec,
    PostingSpec,
)
from ledger.repository import LedgerRepository
from ledger.seed_loader import load_seed

SEED_PATH = Path(__file__).resolve().parent.parent / "seed.yaml"
ALL_SEED_ASSETS = ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT", "TRY")


def _balance_map(
    repo: LedgerRepository,
    as_of: datetime | None = None,
    asset: str | None = None,
) -> dict[tuple[str, str], AccountBalance]:
    """Index account balances by (account_code, asset)."""
    return {
        (bal.account_code, bal.asset): bal
        for bal in repo.get_balances(as_of=as_of, asset=asset)
    }


def _table_counts(dsn: str) -> tuple[int, int, int]:
    """Return row counts for (accounts, journal_entries, postings)."""
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM accounts")
            accounts_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM journal_entries")
            entries_count = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM postings")
            postings_count = int(cur.fetchone()[0])
    return accounts_count, entries_count, postings_count


def test_seed_loads_and_conserves_zero_sum_across_all_assets(
    repo: LedgerRepository,
) -> None:
    result, _summary = load_seed(repo, SEED_PATH)

    assert result.created is True
    assert result.entry_id == 1
    assert result.idempotency_key == "genesis-demoborsa-seed-v1"
    assert result.event_time == datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)

    for asset in ALL_SEED_ASSETS:
        assert repo.get_asset_conservation_sum(asset) == Decimal("0")

    assert _table_counts(repo.dsn) == (10, 1, 31)
    assert len(repo.get_balances()) == 31


def test_seed_exact_balance_sheet_and_try_valuation(
    repo: LedgerRepository,
) -> None:
    result, summary = load_seed(repo, SEED_PATH)
    assert result.created is True

    assert summary["total_assets_try"] == Decimal("2120750000.00")
    assert summary["customer_liabilities_try"] == Decimal("2043000000.00")
    assert summary["house_equity_try"] == Decimal("77750000.00")
    assert summary["net_open_positions_try"] == Decimal("77750000.00")
    assert (
        summary["total_assets_try"] - summary["customer_liabilities_try"]
        == summary["house_equity_try"]
    )

    assert summary["net_position_BTC_try"] == Decimal("35000000.00")
    assert summary["net_position_ETH_try"] == Decimal("5250000.00")
    assert summary["net_position_USDT_try"] == Decimal("7000000.00")
    assert summary["net_position_USDC_try"] == Decimal("3500000.00")
    assert summary["net_position_SOL_try"] == Decimal("0.00")
    assert summary["net_position_FTT_try"] == Decimal("7000000.00")
    assert summary["net_position_TRY_try"] == Decimal("20000000.00")

    net_positions = repo.get_net_open_positions()
    assert net_positions == {
        "BTC": Decimal("10"),
        "ETH": Decimal("50"),
        "FTT": Decimal("10000"),
        "SOL": Decimal("0"),
        "TRY": Decimal("20000000"),
        "USDC": Decimal("100000"),
        "USDT": Decimal("200000"),
    }


def test_seed_loader_is_idempotent(repo: LedgerRepository) -> None:
    first_result, first_summary = load_seed(repo, SEED_PATH)
    balances_after_first = repo.get_balances()

    second_result, second_summary = load_seed(repo, SEED_PATH)
    balances_after_second = repo.get_balances()

    assert first_result.created is True
    assert second_result.created is False
    assert second_result.entry_id == first_result.entry_id
    assert second_result.idempotency_key == first_result.idempotency_key
    assert second_result.event_time == first_result.event_time
    assert second_summary == first_summary
    assert balances_after_second == balances_after_first
    assert _table_counts(repo.dsn) == (10, 1, 31)


def test_customer_btc_withdrawal_preserves_house_equity(
    seeded_repo: LedgerRepository,
) -> None:
    before = _balance_map(seeded_repo, asset="BTC")
    assert before[("assets:hot_wallet", "BTC")].normal_balance == Decimal("25")
    assert before[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("300")
    assert before[("equity:house_inventory", "BTC")].normal_balance == Decimal("10")

    result = seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="withdraw-btc-customer-001",
            entry_type="customer_withdrawal",
            event_time=datetime(2022, 11, 6, 12, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("-0.5")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("0.5")),
            ],
            description="Customer withdraws 0.5 BTC from hot wallet",
        )
    )
    assert result.created is True

    after = _balance_map(seeded_repo, asset="BTC")
    assert after[("assets:hot_wallet", "BTC")].signed_balance == Decimal("24.5")
    assert after[("assets:hot_wallet", "BTC")].normal_balance == Decimal("24.5")
    assert after[("liabilities:customer_pool", "BTC")].signed_balance == Decimal("-299.5")
    assert after[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("299.5")
    assert after[("equity:house_inventory", "BTC")].normal_balance == Decimal("10")

    assert seeded_repo.get_net_open_positions()["BTC"] == Decimal("10")
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")


def test_cold_to_hot_rebalance_increases_hot_liquidity_without_changing_debt(
    seeded_repo: LedgerRepository,
) -> None:
    result = seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="rebalance-btc-cold-to-hot-001",
            entry_type="wallet_rebalance",
            event_time=datetime(2022, 11, 6, 15, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:cold_wallet", "BTC", Decimal("-50")),
                PostingSpec("assets:hot_wallet", "BTC", Decimal("50")),
            ],
            description="Move 50 BTC from cold wallet to hot wallet",
        )
    )
    assert result.created is True

    after = _balance_map(seeded_repo, asset="BTC")
    assert after[("assets:cold_wallet", "BTC")].normal_balance == Decimal("190")
    assert after[("assets:hot_wallet", "BTC")].normal_balance == Decimal("75")
    assert after[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("300")
    assert seeded_repo.get_net_open_positions()["BTC"] == Decimal("10")
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")


def test_single_asset_unbalanced_entry_rejected(
    seeded_repo: LedgerRepository,
) -> None:
    counts_before = _table_counts(seeded_repo.dsn)
    balances_before = seeded_repo.get_balances()

    spec = JournalEntrySpec(
        idempotency_key="unbalanced-btc-001",
        entry_type="customer_withdrawal",
        event_time=datetime(2022, 11, 6, 16, 0, tzinfo=timezone.utc),
        postings=[
            PostingSpec("assets:hot_wallet", "BTC", Decimal("-1")),
            PostingSpec("liabilities:customer_pool", "BTC", Decimal("0.9")),
        ],
    )

    with pytest.raises(UnbalancedEntryError, match="BTC=-0.1"):
        seeded_repo.record_entry(spec)

    assert _table_counts(seeded_repo.dsn) == counts_before
    assert seeded_repo.get_balances() == balances_before
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")


def test_multi_asset_partial_unbalance_rolls_back_atomically(
    seeded_repo: LedgerRepository,
) -> None:
    counts_before = _table_counts(seeded_repo.dsn)
    balances_before = seeded_repo.get_balances()

    spec = JournalEntrySpec(
        idempotency_key="partial-unbalanced-multi-asset-001",
        entry_type="customer_trade",
        event_time=datetime(2022, 11, 6, 17, 0, tzinfo=timezone.utc),
        postings=[
            PostingSpec("assets:hot_wallet", "BTC", Decimal("1")),
            PostingSpec("liabilities:customer_pool", "BTC", Decimal("-1")),
            PostingSpec("assets:hot_wallet", "USDT", Decimal("-35000")),
            PostingSpec("liabilities:customer_pool", "USDT", Decimal("34999")),
        ],
    )

    with pytest.raises(UnbalancedEntryError, match="USDT=-1"):
        seeded_repo.record_entry(spec)

    assert _table_counts(seeded_repo.dsn) == counts_before
    assert seeded_repo.get_balances() == balances_before
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")
    assert seeded_repo.get_asset_conservation_sum("USDT") == Decimal("0")

    with psycopg.connect(seeded_repo.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM journal_entries WHERE idempotency_key = %s",
                ("partial-unbalanced-multi-asset-001",),
            )
            assert cur.fetchone() is None


def test_raw_sql_unbalanced_insert_blocked_by_deferred_trigger(
    seeded_repo: LedgerRepository,
) -> None:
    counts_before = _table_counts(seeded_repo.dsn)
    balances_before = seeded_repo.get_balances()

    with psycopg.connect(seeded_repo.dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT code, id FROM accounts")
            account_ids = {code: int(acc_id) for code, acc_id in cur.fetchall()}

            # Case 1: Single posting row bypassed Python validation -> rejected at COMMIT
            cur.execute(
                """
                INSERT INTO journal_entries (idempotency_key, entry_type, event_time)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (
                    "raw-sql-single-posting",
                    "raw_bypass",
                    datetime(2022, 11, 6, 18, 0, tzinfo=timezone.utc),
                ),
            )
            single_entry_id = int(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO postings (journal_entry_id, account_id, asset, amount)
                VALUES (%s, %s, %s, %s)
                """,
                (single_entry_id, account_ids["assets:hot_wallet"], "BTC", Decimal("5")),
            )

        with pytest.raises(psycopg.errors.RaiseException) as exc_single:
            conn.commit()
        assert "at least 2 postings" in str(exc_single.value)
        conn.rollback()

        # Case 2: Two unbalanced postings -> rejected at COMMIT by trg_verify_journal_entry_balance
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO journal_entries (idempotency_key, entry_type, event_time)
                VALUES (%s, %s, %s)
                RETURNING id
                """,
                (
                    "raw-sql-unbalanced-pair",
                    "raw_bypass",
                    datetime(2022, 11, 6, 18, 5, tzinfo=timezone.utc),
                ),
            )
            pair_entry_id = int(cur.fetchone()[0])
            cur.execute(
                """
                INSERT INTO postings (journal_entry_id, account_id, asset, amount)
                VALUES (%s, %s, %s, %s), (%s, %s, %s, %s)
                """,
                (
                    pair_entry_id,
                    account_ids["assets:hot_wallet"],
                    "BTC",
                    Decimal("5"),
                    pair_entry_id,
                    account_ids["liabilities:customer_pool"],
                    "BTC",
                    Decimal("-4"),
                ),
            )

        with pytest.raises(psycopg.errors.RaiseException) as exc_pair:
            conn.commit()
        assert "unbalanced" in str(exc_pair.value)
        conn.rollback()

    assert _table_counts(seeded_repo.dsn) == counts_before
    assert seeded_repo.get_balances() == balances_before
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")


def test_idempotency_exact_retry_returns_existing_entry(
    seeded_repo: LedgerRepository,
) -> None:
    spec = JournalEntrySpec(
        idempotency_key="deposit-eth-idempotent-001",
        entry_type="customer_deposit",
        event_time=datetime(2022, 11, 6, 19, 0, tzinfo=timezone.utc),
        postings=[
            PostingSpec("assets:hot_wallet", "ETH", Decimal("2")),
            PostingSpec("liabilities:customer_pool", "ETH", Decimal("-2")),
        ],
        description="Customer deposits 2 ETH",
    )

    first = seeded_repo.record_entry(spec)
    second = seeded_repo.record_entry(spec)

    # Different posting order and trailing decimal zeros represent the exact same entry
    canonical_retry_spec = JournalEntrySpec(
        idempotency_key="deposit-eth-idempotent-001",
        entry_type="customer_deposit",
        event_time=datetime(2022, 11, 6, 19, 0, tzinfo=timezone.utc),
        postings=[
            PostingSpec("liabilities:customer_pool", "eth", Decimal("-2.000")),
            PostingSpec("assets:hot_wallet", "ETH", Decimal("2.000000")),
        ],
    )
    third = seeded_repo.record_entry(canonical_retry_spec)

    assert first.created is True
    assert second.created is False
    assert third.created is False
    assert second.entry_id == first.entry_id
    assert third.entry_id == first.entry_id
    assert second.idempotency_key == first.idempotency_key
    assert second.event_time == first.event_time

    eth_balances = _balance_map(seeded_repo, asset="ETH")
    assert eth_balances[("assets:hot_wallet", "ETH")].normal_balance == Decimal("202")
    assert eth_balances[("liabilities:customer_pool", "ETH")].normal_balance == Decimal("1502")
    assert _table_counts(seeded_repo.dsn) == (10, 2, 33)


def test_idempotency_key_conflict_raises_error(
    seeded_repo: LedgerRepository,
) -> None:
    base_time = datetime(2022, 11, 6, 20, 0, tzinfo=timezone.utc)
    original = JournalEntrySpec(
        idempotency_key="deposit-usdt-conflict-001",
        entry_type="customer_deposit",
        event_time=base_time,
        postings=[
            PostingSpec("assets:hot_wallet", "USDT", Decimal("1000")),
            PostingSpec("liabilities:customer_pool", "USDT", Decimal("-1000")),
        ],
    )
    first = seeded_repo.record_entry(original)
    assert first.created is True

    counts_after_first = _table_counts(seeded_repo.dsn)
    balances_after_first = seeded_repo.get_balances()

    different_amounts = JournalEntrySpec(
        idempotency_key="deposit-usdt-conflict-001",
        entry_type="customer_deposit",
        event_time=base_time,
        postings=[
            PostingSpec("assets:hot_wallet", "USDT", Decimal("2000")),
            PostingSpec("liabilities:customer_pool", "USDT", Decimal("-2000")),
        ],
    )
    with pytest.raises(IdempotencyConflictError):
        seeded_repo.record_entry(different_amounts)

    different_accounts = JournalEntrySpec(
        idempotency_key="deposit-usdt-conflict-001",
        entry_type="customer_deposit",
        event_time=base_time,
        postings=[
            PostingSpec("assets:offshore_ftx", "USDT", Decimal("1000")),
            PostingSpec("liabilities:customer_pool", "USDT", Decimal("-1000")),
        ],
    )
    with pytest.raises(IdempotencyConflictError):
        seeded_repo.record_entry(different_accounts)

    different_entry_type = JournalEntrySpec(
        idempotency_key="deposit-usdt-conflict-001",
        entry_type="internal_transfer",
        event_time=base_time,
        postings=[
            PostingSpec("assets:hot_wallet", "USDT", Decimal("1000")),
            PostingSpec("liabilities:customer_pool", "USDT", Decimal("-1000")),
        ],
    )
    with pytest.raises(IdempotencyConflictError):
        seeded_repo.record_entry(different_entry_type)

    assert _table_counts(seeded_repo.dsn) == counts_after_first
    assert seeded_repo.get_balances() == balances_after_first


def test_18_decimal_precision_and_float_rejection(
    repo: LedgerRepository,
) -> None:
    repo.upsert_account(
        AccountSpec(
            code="assets:hot_wallet",
            name="Hot Wallet",
            account_type="asset",
            category="self_custody",
            access_tier="instant",
        )
    )
    repo.upsert_account(
        AccountSpec(
            code="liabilities:customer_pool",
            name="Customer Pool",
            account_type="liability",
            category="customer_deposits",
            access_tier="on_demand",
        )
    )

    one_wei = Decimal("0.000000000000000001")
    large_plus_one_wei = Decimal("100000000.000000000000000001")

    res_wei = repo.record_entry(
        JournalEntrySpec(
            idempotency_key="precision-1-wei",
            entry_type="customer_deposit",
            event_time=datetime(2022, 11, 6, 21, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:hot_wallet", "ETH", one_wei),
                PostingSpec("liabilities:customer_pool", "ETH", -one_wei),
            ],
        )
    )
    assert res_wei.created is True

    wei_balances = _balance_map(repo, asset="ETH")
    assert wei_balances[("assets:hot_wallet", "ETH")].signed_balance == one_wei
    assert wei_balances[("liabilities:customer_pool", "ETH")].signed_balance == -one_wei

    res_large = repo.record_entry(
        JournalEntrySpec(
            idempotency_key="precision-large-plus-wei",
            entry_type="customer_deposit",
            event_time=datetime(2022, 11, 6, 21, 5, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:hot_wallet", "ETH", large_plus_one_wei),
                PostingSpec("liabilities:customer_pool", "ETH", -large_plus_one_wei),
            ],
        )
    )
    assert res_large.created is True

    expected_total = Decimal("100000000.000000000000000002")
    combined_balances = _balance_map(repo, asset="ETH")
    assert combined_balances[("assets:hot_wallet", "ETH")].normal_balance == expected_total
    assert (
        combined_balances[("liabilities:customer_pool", "ETH")].normal_balance
        == expected_total
    )
    assert repo.get_asset_conservation_sum("ETH") == Decimal("0")

    # Float, zero, boolean, and non-finite amounts must raise InvalidPostingError
    with pytest.raises(InvalidPostingError, match="Float"):
        PostingSpec("assets:hot_wallet", "BTC", 0.5)  # type: ignore[arg-type]

    for zero_val in (Decimal("0"), 0, "0", "0.000000000000000000"):
        with pytest.raises(InvalidPostingError, match="zero"):
            PostingSpec("assets:hot_wallet", "BTC", zero_val)  # type: ignore[arg-type]

    with pytest.raises(InvalidPostingError, match="boolean"):
        PostingSpec("assets:hot_wallet", "BTC", True)  # type: ignore[arg-type]

    with pytest.raises(InvalidPostingError, match="finite"):
        PostingSpec("assets:hot_wallet", "BTC", Decimal("NaN"))

    # Fewer than 2 postings must raise InvalidPostingError
    with pytest.raises(InvalidPostingError, match="at least 2 postings"):
        repo.record_entry(
            JournalEntrySpec(
                idempotency_key="too-few-postings-0",
                entry_type="customer_deposit",
                event_time=datetime(2022, 11, 6, 21, 10, tzinfo=timezone.utc),
                postings=[],
            )
        )

    with pytest.raises(InvalidPostingError, match="at least 2 postings"):
        repo.record_entry(
            JournalEntrySpec(
                idempotency_key="too-few-postings-1",
                entry_type="customer_deposit",
                event_time=datetime(2022, 11, 6, 21, 15, tzinfo=timezone.utc),
                postings=[PostingSpec("assets:hot_wallet", "BTC", Decimal("1"))],
            )
        )


def test_timezone_aware_event_time_and_historical_replay_as_of(
    seeded_repo: LedgerRepository,
) -> None:
    naive_dt = datetime(2022, 11, 7, 12, 0, 0)

    with pytest.raises(InvalidPostingError, match="timezone-aware"):
        JournalEntrySpec(
            idempotency_key="naive-event-time",
            entry_type="customer_deposit",
            event_time=naive_dt,
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("1")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("-1")),
            ],
        )

    with pytest.raises(InvalidPostingError, match="timezone-aware"):
        seeded_repo.get_balances(as_of=naive_dt)

    with pytest.raises(InvalidPostingError, match="timezone-aware"):
        seeded_repo.get_asset_conservation_sum("BTC", as_of=naive_dt)

    with pytest.raises(InvalidPostingError, match="timezone-aware"):
        seeded_repo.get_net_open_positions(as_of=naive_dt)

    # Day 1 post-genesis (2022-11-07): house buys 5 BTC with 17,500,000 TRY
    seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="ftx-replay-nov07-house-buy",
            entry_type="house_trade",
            event_time=datetime(2022, 11, 7, 12, 0, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("5")),
                PostingSpec("equity:house_inventory", "BTC", Decimal("-5")),
                PostingSpec("assets:tr_bank_a", "TRY", Decimal("-17500000")),
                PostingSpec("equity:house_inventory", "TRY", Decimal("17500000")),
            ],
        )
    )

    # Day 2 post-genesis (2022-11-08): panic withdrawal of 20 BTC + house sells 2 BTC for 6M TRY
    seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="ftx-replay-nov08-crisis-flow",
            entry_type="crisis_withdrawal_and_hedge",
            event_time=datetime(2022, 11, 8, 12, 0, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("-20")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("20")),
                PostingSpec("assets:hot_wallet", "BTC", Decimal("-2")),
                PostingSpec("equity:house_inventory", "BTC", Decimal("2")),
                PostingSpec("assets:tr_bank_a", "TRY", Decimal("6000000")),
                PostingSpec("equity:house_inventory", "TRY", Decimal("-6000000")),
            ],
        )
    )

    # Before genesis (2022-11-05)
    pre_genesis = datetime(2022, 11, 5, 23, 59, 59, tzinfo=timezone.utc)
    assert seeded_repo.get_balances(as_of=pre_genesis) == []
    assert seeded_repo.get_net_open_positions(as_of=pre_genesis) == {}

    # Snapshot at 2022-11-06 (genesis state)
    nov06 = datetime(2022, 11, 6, 23, 59, 59, tzinfo=timezone.utc)
    bal_nov06 = _balance_map(seeded_repo, as_of=nov06)
    net_nov06 = seeded_repo.get_net_open_positions(as_of=nov06)
    assert bal_nov06[("assets:hot_wallet", "BTC")].normal_balance == Decimal("25")
    assert bal_nov06[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("300")
    assert bal_nov06[("assets:tr_bank_a", "TRY")].normal_balance == Decimal("190000000")
    assert net_nov06["BTC"] == Decimal("10")
    assert net_nov06["TRY"] == Decimal("20000000")

    # Snapshot at exact event_time on 2022-11-07 (inclusive boundary) and end of day
    nov07 = datetime(2022, 11, 7, 23, 59, 59, tzinfo=timezone.utc)
    for nov07_ts in (
        datetime(2022, 11, 7, 12, 0, 0, tzinfo=timezone.utc),
        nov07,
    ):
        bal_nov07 = _balance_map(seeded_repo, as_of=nov07_ts)
        net_nov07 = seeded_repo.get_net_open_positions(as_of=nov07_ts)
        assert bal_nov07[("assets:hot_wallet", "BTC")].normal_balance == Decimal("30")
        assert bal_nov07[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("300")
        assert bal_nov07[("assets:tr_bank_a", "TRY")].normal_balance == Decimal("172500000")
        assert net_nov07["BTC"] == Decimal("15")
        assert net_nov07["TRY"] == Decimal("2500000")

    # Snapshot at 2022-11-08
    nov08 = datetime(2022, 11, 8, 23, 59, 59, tzinfo=timezone.utc)
    bal_nov08 = _balance_map(seeded_repo, as_of=nov08)
    net_nov08 = seeded_repo.get_net_open_positions(as_of=nov08)
    assert bal_nov08[("assets:hot_wallet", "BTC")].normal_balance == Decimal("8")
    assert bal_nov08[("liabilities:customer_pool", "BTC")].normal_balance == Decimal("280")
    assert bal_nov08[("assets:tr_bank_a", "TRY")].normal_balance == Decimal("178500000")
    assert net_nov08["BTC"] == Decimal("13")
    assert net_nov08["TRY"] == Decimal("8500000")

    for snapshot in (nov06, nov07, nov08):
        for asset in ALL_SEED_ASSETS:
            assert seeded_repo.get_asset_conservation_sum(asset, as_of=snapshot) == Decimal("0")


def test_raw_sql_delete_update_and_zero_check_blocked_in_db(
    seeded_repo: LedgerRepository,
) -> None:
    seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="valid-for-raw-sql-mutation-check",
            entry_type="wallet_rebalance",
            event_time=datetime(2022, 11, 7, 10, 0, tzinfo=timezone.utc),
            postings=[
                PostingSpec("assets:cold_wallet", "BTC", Decimal("-5")),
                PostingSpec("assets:hot_wallet", "BTC", Decimal("5")),
            ],
        )
    )
    balances_before = seeded_repo.get_balances()

    with psycopg.connect(seeded_repo.dsn) as conn:
        # 1. Deleting one leg of a 2-leg entry leaves <2 postings & unbalanced sum
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM postings
                WHERE id = (
                    SELECT p.id
                    FROM postings p
                    JOIN journal_entries je ON je.id = p.journal_entry_id
                    WHERE je.idempotency_key = %s
                    ORDER BY p.id
                    LIMIT 1
                )
                """,
                ("valid-for-raw-sql-mutation-check",),
            )
        with pytest.raises(psycopg.errors.RaiseException):
            conn.commit()
        conn.rollback()

        # 2. Updating one leg amount breaks per-asset zero sum
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE postings
                SET amount = amount + 1
                WHERE id = (
                    SELECT p.id
                    FROM postings p
                    JOIN journal_entries je ON je.id = p.journal_entry_id
                    WHERE je.idempotency_key = %s
                    ORDER BY p.id
                    LIMIT 1
                )
                """,
                ("valid-for-raw-sql-mutation-check",),
            )
        with pytest.raises(psycopg.errors.RaiseException):
            conn.commit()
        conn.rollback()

        # 3. Direct zero-amount posting violates CHECK (amount <> 0)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM journal_entries WHERE idempotency_key = %s",
                ("valid-for-raw-sql-mutation-check",),
            )
            entry_id = int(cur.fetchone()[0])
            cur.execute("SELECT id FROM accounts WHERE code = 'assets:hot_wallet'")
            acc_id = int(cur.fetchone()[0])
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    """
                    INSERT INTO postings (journal_entry_id, account_id, asset, amount)
                    VALUES (%s, %s, 'BTC', 0)
                    """,
                    (entry_id, acc_id),
                )
        conn.rollback()

    assert seeded_repo.get_balances() == balances_before
    assert seeded_repo.get_asset_conservation_sum("BTC") == Decimal("0")


def test_unknown_account_zero_balance_exclusion_and_non_utc_offset(
    seeded_repo: LedgerRepository,
) -> None:
    counts_before = _table_counts(seeded_repo.dsn)

    with pytest.raises(InvalidPostingError, match="Unknown account code"):
        seeded_repo.record_entry(
            JournalEntrySpec(
                idempotency_key="unknown-account-001",
                entry_type="wallet_rebalance",
                event_time=datetime(2022, 11, 7, 8, 0, tzinfo=timezone.utc),
                postings=[
                    PostingSpec("assets:nonexistent_wallet", "BTC", Decimal("-1")),
                    PostingSpec("assets:hot_wallet", "BTC", Decimal("1")),
                ],
            )
        )
    assert _table_counts(seeded_repo.dsn) == counts_before

    # Drain assets:mm_1 BTC balance (15 -> 0) using Istanbul UTC+3 timestamp (= 12:00:00Z)
    istanbul_tz = timezone(timedelta(hours=3))
    seeded_repo.record_entry(
        JournalEntrySpec(
            idempotency_key="mm1-recall-all-btc-istanbul-tz",
            entry_type="wallet_rebalance",
            event_time=datetime(2022, 11, 7, 15, 0, 0, tzinfo=istanbul_tz),
            postings=[
                PostingSpec("assets:mm_1", "btc", Decimal("-15")),
                PostingSpec("assets:hot_wallet", "btc", Decimal("15")),
            ],
        )
    )

    # Just before 12:00:00Z, mm_1 still has 15 BTC
    before_recall = _balance_map(
        seeded_repo,
        as_of=datetime(2022, 11, 7, 11, 59, 59, tzinfo=timezone.utc),
        asset="btc",
    )
    assert ("assets:mm_1", "BTC") in before_recall
    assert before_recall[("assets:mm_1", "BTC")].normal_balance == Decimal("15")

    # At exact 12:00:00Z (= 15:00:00+03:00), mm_1 net balance is 0 so omitted by HAVING <> 0
    after_recall = _balance_map(
        seeded_repo,
        as_of=datetime(2022, 11, 7, 12, 0, 0, tzinfo=timezone.utc),
        asset="btc",
    )
    assert ("assets:mm_1", "BTC") not in after_recall
    assert after_recall[("assets:hot_wallet", "BTC")].normal_balance == Decimal("40")
    assert seeded_repo.get_asset_conservation_sum("btc") == Decimal("0")
