"""Integration tests for the Week 2 ledger-writer (mapper + grouped commit + streams).

Isolation: PostgreSQL `demoborsa_risk_test_writer` and Redis `redis://localhost:6379/1`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import psycopg
import pytest
import redis

from events.envelope import EventEnvelope
from events.migrations import (
    apply_week2_migrations,
    bootstrap_week2_accounts,
    ensure_test_database,
)
from events.streams import (
    CG_LEDGER,
    STREAM_DLQ,
    STREAM_LEDGER_COMMITTED,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
)
from ledger.mapper import (
    EventMapper,
    LocationsConfig,
    MappedEntry,
    ValidationError,
    compute_expected_by,
    load_static_account_chart,
)
from ledger.models import JournalEntrySpec, PostingSpec
from ledger.repository import LedgerRepository
from ledger.writer import LedgerWriter, WriterConfig, main

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
WRITER_DB_NAME = "demoborsa_risk_test_writer"
REDIS_URL = "redis://localhost:6379/1"

UTC = timezone.utc
GENESIS = datetime(2022, 11, 6, 0, 0, tzinfo=UTC)
T0 = datetime(2022, 11, 7, 10, 0, tzinfo=UTC)  # Monday 13:00 Europe/Istanbul
E1 = datetime(2022, 11, 7, 10, 1, tzinfo=UTC)
E2 = datetime(2022, 11, 7, 10, 2, tzinfo=UTC)
D = Decimal


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="session")
def writer_dsn() -> str:
    dsn = ensure_test_database(ADMIN_DSN, WRITER_DB_NAME)
    assert dsn.endswith(f"/{WRITER_DB_NAME}")
    apply_week2_migrations(dsn)
    return dsn


@pytest.fixture()
def dsn(writer_dsn: str) -> str:
    """Fresh ledger: truncated tables, seed genesis, in_transit accounts."""
    with psycopg.connect(writer_dsn) as conn:
        conn.execute(
            "TRUNCATE TABLE internal_transfers, ledger_watermarks, postings, "
            "journal_entries, accounts RESTART IDENTITY CASCADE"
        )
    bootstrap_week2_accounts(writer_dsn)
    return writer_dsn


@pytest.fixture()
def rconn() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(REDIS_URL)
    client.flushdb()
    yield client
    client.flushdb()
    client.close()


@pytest.fixture()
def make_writer(dsn: str, rconn: redis.Redis) -> Iterator[Callable[..., LedgerWriter]]:
    writers: list[LedgerWriter] = []

    def _make(**kwargs: Any) -> LedgerWriter:
        kwargs.setdefault("consumer_name", "writer-1")
        writer = LedgerWriter(dsn, rconn, **kwargs)
        writers.append(writer)
        return writer

    yield _make
    for w in writers:
        w.close()


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def env(
    event_type: str,
    event_id: str,
    t: datetime,
    payload: dict[str, Any] | None = None,
    *,
    corr: str | None = None,
    run_id: str = "live",
    source: str = "sim",
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        event_type=event_type,
        event_time=t,
        source=source,
        correlation_id=corr,
        run_id=run_id,
        emitted_at=t,
        payload=payload or {},
    )


def deposit(eid: str, t: datetime, amount: str = "1", account: str = "assets:hot_wallet",
            asset: str = "BTC") -> EventEnvelope:
    return env("deposit", eid, t, {"account": account, "asset": asset, "amount": amount})


def transfer(kind: str, eid: str, corr: str, t: datetime, src: str, dst: str, asset: str,
             amount: str, **extra: str) -> EventEnvelope:
    payload = {"source_account": src, "dest_account": dst, "asset": asset, "amount": amount}
    payload.update(extra)
    return env(kind, eid, t, payload, corr=corr)


def house_trade(eid: str, t: datetime, venue: str, side: str, base: str, quote: str,
                base_amount: str, quote_amount: str) -> EventEnvelope:
    return env("house_trade", eid, t, {
        "venue": venue, "side": side, "base_asset": base, "quote_asset": quote,
        "base_amount": base_amount, "quote_amount": quote_amount,
    })


def epoch_end(eid: str, t: datetime, run_id: str = "live") -> EventEnvelope:
    return env("epoch_end", eid, t, {"epoch": t.isoformat()}, run_id=run_id)


def publish(rconn: redis.Redis, stream: str, *envelopes: EventEnvelope,
            run_id: str = "live") -> list[str]:
    client = StreamClient(rconn, run_id=run_id)
    return [client.publish(stream, e) for e in envelopes]


def publish_both_barriers(rconn: redis.Redis, t: datetime, tag: str) -> None:
    publish(rconn, STREAM_TRANSFERS, epoch_end(f"epoch-tr-{tag}", t))
    publish(rconn, STREAM_TRADES, epoch_end(f"epoch-td-{tag}", t))


def dlq_entries(rconn: redis.Redis, run_id: str = "live") -> list[dict[str, str]]:
    key = StreamClient(rconn, run_id=run_id).stream_key(STREAM_DLQ)
    return [
        {k.decode(): v.decode() for k, v in fields.items()}
        for _, fields in rconn.xrange(key)
    ]


def dlq_by_class(rconn: redis.Redis, cls: str, run_id: str = "live") -> list[dict[str, Any]]:
    out = []
    for e in dlq_entries(rconn, run_id):
        if e["dlq_class"] == cls:
            e["original"] = json.loads(e["original_json"])
            out.append(e)
    return out


def committed_payloads(rconn: redis.Redis, run_id: str = "live") -> list[dict[str, Any]]:
    key = StreamClient(rconn, run_id=run_id).stream_key(STREAM_LEDGER_COMMITTED)
    return [
        EventEnvelope.from_redis_fields(fields).payload for _, fields in rconn.xrange(key)
    ]


def pending_count(rconn: redis.Redis, stream: str, run_id: str = "live") -> int:
    key = StreamClient(rconn, run_id=run_id).stream_key(stream)
    return int(rconn.xpending(key, CG_LEDGER)["pending"])


def query(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn) as conn:
        return conn.execute(sql, params).fetchall()


def balance(dsn: str, code: str, asset: str) -> Decimal:
    rows = query(
        dsn,
        """
        SELECT COALESCE(SUM(p.amount), 0) FROM postings p
        JOIN accounts a ON a.id = p.account_id WHERE a.code = %s AND p.asset = %s
        """,
        (code, asset),
    )
    return Decimal(rows[0][0])


def entry_count(dsn: str) -> int:
    return int(query(dsn, "SELECT COUNT(*) FROM journal_entries")[0][0])


def entry_postings(dsn: str, key: str) -> list[tuple[str, str, Decimal]]:
    rows = query(
        dsn,
        """
        SELECT a.code, p.asset, p.amount FROM postings p
        JOIN accounts a ON a.id = p.account_id
        JOIN journal_entries je ON je.id = p.journal_entry_id
        WHERE je.idempotency_key = %s
        """,
        (key,),
    )
    return sorted((str(c), str(a), Decimal(m).normalize()) for c, a, m in rows)


def assert_ledger_invariants(dsn: str) -> None:
    """Σ amount = 0 per asset, per entry; open transfers == in_transit balances."""
    for asset, total in query(dsn, "SELECT asset, SUM(amount) FROM postings GROUP BY asset"):
        assert Decimal(total) == 0, f"global conservation broken for {asset}: {total}"
    bad = query(
        dsn,
        "SELECT journal_entry_id, asset FROM postings GROUP BY journal_entry_id, asset "
        "HAVING SUM(amount) <> 0",
    )
    assert bad == []

    # Invariant per (in_transit account, asset) and per (counterparty_ref, asset).
    for group_col_acct, group_col_xfer in (
        ("a.code", "t.in_transit_account_code"),
        ("COALESCE(a.counterparty_ref, 'self')", "COALESCE(t.counterparty_ref, 'self')"),
    ):
        balances = {
            (str(k), str(asset)): Decimal(v)
            for k, asset, v in query(
                dsn,
                f"""
                SELECT {group_col_acct}, p.asset, SUM(p.amount) FROM postings p
                JOIN accounts a ON a.id = p.account_id
                WHERE a.category = 'in_transit'
                GROUP BY 1, 2 HAVING SUM(p.amount) <> 0
                """,
            )
        }
        open_transfers = {
            (str(k), str(asset)): Decimal(v)
            for k, asset, v in query(
                dsn,
                f"""
                SELECT {group_col_xfer}, t.asset, SUM(t.amount) FROM internal_transfers t
                WHERE t.status = 'INITIATED' GROUP BY 1, 2
                """,
            )
        }
        assert balances == open_transfers


# --------------------------------------------------------------------------------------
# 1. All event types
# --------------------------------------------------------------------------------------


def test_all_event_types_commit_balanced_with_transfer_state_machine(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    before = {
        (c, a): balance(dsn, c, a)
        for c, a in [
            ("assets:hot_wallet", "BTC"), ("liabilities:customer_pool", "BTC"),
            ("assets:tr_bank_a", "TRY"), ("liabilities:customer_pool", "TRY"),
            ("equity:house_inventory", "BTC"), ("equity:house_inventory", "TRY"),
            ("assets:mm_1", "BTC"), ("assets:mm_1", "USDT"), ("equity:house_inventory", "USDT"),
            ("assets:offshore_ftx", "USDT"), ("assets:hot_wallet", "USDT"),
            ("assets:cold_wallet", "ETH"), ("assets:hot_wallet", "ETH"),
            ("assets:custody_1", "USDC"),
        ]
    }
    s = T0
    publish(
        rconn, STREAM_TRANSFERS,
        deposit("dep-1", s, "2.5"),
        env("withdrawal", "wd-1", s + timedelta(seconds=1),
            {"account": "assets:tr_bank_a", "asset": "TRY", "amount": "1000000"}),
        # t-1: offshore_ftx -> hot_wallet, settled without fee
        transfer("transfer_initiated", "t-1.initiated", "t-1", s + timedelta(seconds=2),
                 "assets:offshore_ftx", "assets:hot_wallet", "USDT", "3000000"),
        transfer("transfer_settled", "t-1.settled", "t-1", s + timedelta(seconds=3),
                 "assets:offshore_ftx", "assets:hot_wallet", "USDT", "3000000"),
        # t-2: hot_wallet -> mm_1, settled with network fee
        transfer("transfer_initiated", "t-2.initiated", "t-2", s + timedelta(seconds=4),
                 "assets:hot_wallet", "assets:mm_1", "USDT", "100000"),
        transfer("transfer_settled", "t-2.settled", "t-2", s + timedelta(seconds=5),
                 "assets:hot_wallet", "assets:mm_1", "USDT", "100000", fee="25.5"),
        # t-3: cold -> hot, failed and reversed
        transfer("transfer_initiated", "t-3.initiated", "t-3", s + timedelta(seconds=6),
                 "assets:cold_wallet", "assets:hot_wallet", "ETH", "100"),
        transfer("transfer_failed_reversal", "t-3.failed", "t-3", s + timedelta(seconds=7),
                 "assets:cold_wallet", "assets:hot_wallet", "ETH", "100"),
        # t-4: custody_1 -> hot_wallet, stays open (correlation via payload.transfer_id)
        env("transfer_initiated", "t-4.initiated", s + timedelta(seconds=8), {
            "transfer_id": "t-4", "source_account": "assets:custody_1",
            "dest_account": "assets:hot_wallet", "asset": "USDC", "amount": "500000",
        }),
    )
    publish(
        rconn, STREAM_TRADES,
        house_trade("ht-int-buy", s, "internal", "buy", "BTC", "TRY", "1", "3500000"),
        house_trade("ht-int-sell", s + timedelta(seconds=1), "internal", "sell", "BTC", "TRY",
                    "0.25", "900000"),
        house_trade("ht-ext-sell", s + timedelta(seconds=2), "mm_1", "sell", "BTC", "USDT",
                    "1", "100000"),
        house_trade("ht-ext-buy", s + timedelta(seconds=3), "assets:mm_1", "buy", "BTC",
                    "USDT", "0.5", "49000"),
    )

    reports = writer.process_available()
    assert sum(r.committed for r in reports) == 13
    assert sum(r.dlq for r in reports) == 0
    assert dlq_entries(rconn) == []

    # §2.4 exact legs
    assert entry_postings(dsn, "sim:ht-int-buy") == sorted([
        ("liabilities:customer_pool", "BTC", D("1")),
        ("equity:house_inventory", "BTC", D("-1")),
        ("liabilities:customer_pool", "TRY", D("-3500000").normalize()),
        ("equity:house_inventory", "TRY", D("3500000").normalize()),
    ])
    assert entry_postings(dsn, "sim:ht-ext-sell") == sorted([
        ("assets:mm_1", "BTC", D("-1")),
        ("equity:house_inventory", "BTC", D("1")),
        ("assets:mm_1", "USDT", D("100000").normalize()),
        ("equity:house_inventory", "USDT", D("-100000").normalize()),
    ])
    assert entry_postings(dsn, "sim:t-2.settled") == sorted([
        ("assets:in_transit:mm_1", "USDT", D("-100000").normalize()),
        ("assets:mm_1", "USDT", D("99974.5")),
        ("equity:house_inventory", "USDT", D("25.5")),
    ])

    def delta(code: str, asset: str) -> Decimal:
        return balance(dsn, code, asset) - before[(code, asset)]

    assert delta("assets:hot_wallet", "BTC") == D("2.5")
    assert delta("liabilities:customer_pool", "BTC") == D("-2.5") + D("1") - D("0.25")
    assert delta("equity:house_inventory", "BTC") == D("-1") + D("0.25") + D("1") - D("0.5")
    assert delta("assets:mm_1", "BTC") == D("-1") + D("0.5")
    assert delta("assets:mm_1", "USDT") == D("100000") - D("49000") + D("99974.5")
    assert delta("equity:house_inventory", "USDT") == D("-100000") + D("49000") + D("25.5")
    assert delta("assets:tr_bank_a", "TRY") == D("-1000000")
    assert delta("liabilities:customer_pool", "TRY") == (
        D("1000000") - D("3500000") + D("900000")
    )
    assert delta("assets:offshore_ftx", "USDT") == D("-3000000")
    assert delta("assets:hot_wallet", "USDT") == D("3000000") - D("100000")
    assert delta("assets:cold_wallet", "ETH") == 0
    assert delta("assets:hot_wallet", "ETH") == 0
    assert delta("assets:custody_1", "USDC") == D("-500000")
    assert balance(dsn, "assets:in_transit:offshore_ftx", "USDT") == 0
    assert balance(dsn, "assets:in_transit:mm_1", "USDT") == 0
    assert balance(dsn, "assets:in_transit:self", "ETH") == 0
    assert balance(dsn, "assets:in_transit:custody_1", "USDC") == D("500000")

    transfers = {
        r[0]: r[1:]
        for r in query(
            dsn,
            "SELECT correlation_id, status, fee_amount, in_transit_account_code, "
            "counterparty_ref, final_entry_id IS NOT NULL, expected_by FROM internal_transfers",
        )
    }
    assert transfers["t-1"][:5] == ("SETTLED", D("0"), "assets:in_transit:offshore_ftx",
                                    "assets:offshore_ftx", True)
    assert transfers["t-2"][:5] == ("SETTLED", D("25.5"), "assets:in_transit:mm_1",
                                    "assets:mm_1", True)
    assert transfers["t-3"][:5] == ("FAILED_REVERSED", D("0"), "assets:in_transit:self",
                                    None, True)
    assert transfers["t-4"][:5] == ("INITIATED", D("0"), "assets:in_transit:custody_1",
                                    "assets:custody_1", False)
    # custody_1 route SLA = 1440 minutes
    assert transfers["t-4"][5] == s + timedelta(seconds=8) + timedelta(minutes=1440)

    assert_ledger_invariants(dsn)

    payloads = committed_payloads(rconn)
    assert len(payloads) == len(reports)
    assert sum(p["committed"] for p in payloads) == 13
    total_deltas: dict[tuple[str, str], Decimal] = {}
    for p in payloads:
        for d in p["deltas"]:
            key = (d["account"], d["asset"])
            total_deltas[key] = total_deltas.get(key, D(0)) + D(d["amount"])
    assert total_deltas[("assets:custody_1", "USDC")] == D("-500000")
    assert total_deltas[("assets:in_transit:custody_1", "USDC")] == D("500000")
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
    assert pending_count(rconn, STREAM_TRADES) == 0


def test_house_trade_sign_rules_are_mirror_images() -> None:
    mapper = EventMapper(load_static_account_chart())

    def legs(e: EventEnvelope) -> dict[tuple[str, str], Decimal]:
        return {(p.account_code, p.asset): p.amount for p in mapper.map(e).spec.postings}

    buy = legs(house_trade("a", T0, "internal", "buy", "BTC", "TRY", "1", "3500000"))
    sell = legs(house_trade("b", T0, "internal", "sell", "BTC", "TRY", "1", "3500000"))
    assert buy == {k: -v for k, v in sell.items()}
    ext_sell = legs(house_trade("c", T0, "mm_1", "sell", "BTC", "USDT", "1", "100000"))
    ext_buy = legs(house_trade("d", T0, "mm_1", "buy", "BTC", "USDT", "1", "100000"))
    assert ext_buy == {k: -v for k, v in ext_sell.items()}
    assert ext_sell[("assets:mm_1", "BTC")] == D("-1")
    assert ext_sell[("equity:house_inventory", "USDT")] == D("-100000")


# --------------------------------------------------------------------------------------
# 2. in_transit attribution
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("src", "dst", "asset", "expected_account", "expected_ref"),
    [
        ("assets:offshore_ftx", "assets:hot_wallet", "USDT",
         "assets:in_transit:offshore_ftx", "assets:offshore_ftx"),          # cp -> self
        ("assets:hot_wallet", "assets:mm_1", "BTC",
         "assets:in_transit:mm_1", "assets:mm_1"),                          # self -> cp
        ("assets:tr_bank_a", "assets:tr_bank_b", "TRY",
         "assets:in_transit:tr_bank_a", "assets:tr_bank_a"),                # cp -> cp
        ("assets:cold_wallet", "assets:hot_wallet", "BTC",
         "assets:in_transit:self", None),                                   # self -> self
    ],
    ids=["counterparty_to_self", "self_to_counterparty", "counterparty_to_counterparty",
         "self_to_self"],
)
def test_in_transit_attribution_routes(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter],
    src: str, dst: str, asset: str, expected_account: str, expected_ref: str | None,
) -> None:
    writer = make_writer()
    src_before = balance(dsn, src, asset)
    publish(rconn, STREAM_TRANSFERS,
            transfer("transfer_initiated", "x.initiated", "x", T0, src, dst, asset, "7"))
    [report] = writer.process_available()
    assert report.committed == 1

    assert balance(dsn, expected_account, asset) == D("7")
    assert balance(dsn, src, asset) == src_before - D("7")
    [(acct, ref, status)] = query(
        dsn, "SELECT in_transit_account_code, counterparty_ref, status FROM internal_transfers"
    )
    assert (acct, ref, status) == (expected_account, expected_ref, "INITIATED")
    in_transit_ref = query(dsn, "SELECT counterparty_ref FROM accounts WHERE code = %s",
                           (expected_account,))[0][0]
    assert in_transit_ref == expected_ref
    assert_ledger_invariants(dsn)


def test_expected_by_calendar_and_sla() -> None:
    cfg = LocationsConfig.from_yaml()
    bank, hot, cold, ftx = (
        "assets:tr_bank_a", "assets:hot_wallet", "assets:cold_wallet", "assets:offshore_ftx",
    )
    # Monday 13:00 Istanbul (10:00Z): inside hours -> +SLA (max(30, 15) = 30 min)
    assert compute_expected_by(bank, hot, T0, cfg) == T0 + timedelta(minutes=30)
    # Monday 18:00 Istanbul (15:00Z): after close -> Tuesday 09:30 Istanbul = 06:30Z
    assert compute_expected_by(bank, hot, datetime(2022, 11, 7, 15, 0, tzinfo=UTC), cfg) == \
        datetime(2022, 11, 8, 6, 30, tzinfo=UTC)
    # Exactly at close (17:00 Istanbul) is outside [open, close)
    assert compute_expected_by(bank, hot, datetime(2022, 11, 7, 14, 0, tzinfo=UTC), cfg) == \
        datetime(2022, 11, 8, 6, 30, tzinfo=UTC)
    # Monday 08:00 Istanbul (05:00Z): before open -> same day 09:30 Istanbul
    assert compute_expected_by(bank, hot, datetime(2022, 11, 7, 5, 0, tzinfo=UTC), cfg) == \
        datetime(2022, 11, 7, 6, 30, tzinfo=UTC)
    # Friday 18:00 Istanbul -> Monday 09:30 Istanbul
    assert compute_expected_by(hot, bank, datetime(2022, 11, 11, 15, 0, tzinfo=UTC), cfg) == \
        datetime(2022, 11, 14, 6, 30, tzinfo=UTC)
    # Saturday noon -> Monday 09:30
    assert compute_expected_by(bank, hot, datetime(2022, 11, 12, 9, 0, tzinfo=UTC), cfg) == \
        datetime(2022, 11, 14, 6, 30, tzinfo=UTC)
    # Holiday on Monday -> Tuesday
    holiday_cfg = LocationsConfig.from_dict({
        "default_sla_minutes": 60,
        "route_slas_minutes": {bank: 30},
        "bank_accounts": [bank],
        "tr_business_hours": {"holidays": ["2022-11-14"]},
    })
    assert compute_expected_by(bank, hot, datetime(2022, 11, 12, 9, 0, tzinfo=UTC),
                               holiday_cfg) == datetime(2022, 11, 15, 6, 30, tzinfo=UTC)
    # Non-bank routes: slowest leg, regardless of the clock
    assert compute_expected_by(cold, hot, T0, cfg) == T0 + timedelta(minutes=360)
    assert compute_expected_by(ftx, hot, T0, cfg) == T0 + timedelta(minutes=30)
    # Explicit payload.expected_by wins
    mapper = EventMapper(load_static_account_chart(), cfg)
    mapped = mapper.map(transfer("transfer_initiated", "e", "e", T0, ftx, hot, "USDT", "1",
                                 expected_by="2022-11-07T15:00:00+03:00"))
    assert mapped.transfer_op is not None
    assert mapped.transfer_op.expected_by == datetime(2022, 11, 7, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("event", "match"),
    [
        (deposit("f", T0, amount=0.5), "float"),  # type: ignore[arg-type]
        (deposit("b", T0, amount=True), "boolean"),  # type: ignore[arg-type]
        (deposit("n", T0, amount="NaN"), "finite"),
        (deposit("z", T0, amount="0"), "zero"),
        (deposit("neg", T0, amount="-1"), "positive"),
        (deposit("u", T0, account="assets:nowhere"), "Unknown account"),
        (deposit("p", T0, account="liabilities:customer_pool"), "non-in_transit asset"),
        (env("deposit", "m", T0, {"asset": "BTC", "amount": "1"}), "payload.account"),
        (env("mystery", "q", T0, {}), "Unsupported"),
        (transfer("transfer_initiated", "nc", None, T0, "assets:hot_wallet",  # type: ignore
                  "assets:mm_1", "BTC", "1"), "correlation_id"),
        (transfer("transfer_settled", "fee", "c", T0, "assets:hot_wallet", "assets:mm_1",
                  "BTC", "1", fee="1"), "fee"),
        (transfer("transfer_initiated", "same", "c", T0, "assets:hot_wallet",
                  "assets:hot_wallet", "BTC", "1"), "differ"),
        (house_trade("v", T0, "assets:hot_wallet", "buy", "BTC", "TRY", "1", "1"),
         "counterparty"),
        (house_trade("s", T0, "internal", "hold", "BTC", "TRY", "1", "1"), "side"),
    ],
)
def test_mapper_validation_errors(event: EventEnvelope, match: str) -> None:
    mapper = EventMapper(load_static_account_chart())
    with pytest.raises(ValidationError, match=match):
        mapper.map(event)


# --------------------------------------------------------------------------------------
# 3. Duplicates and conflicts
# --------------------------------------------------------------------------------------


def test_duplicate_delivery_is_acked_and_watermark_still_advances(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS, deposit("dup-1", T0, "3"))
    [first] = writer.process_available()
    assert first.committed == 1
    entries_after_first = entry_count(dsn)
    hot_after_first = balance(dsn, "assets:hot_wallet", "BTC")

    # Redelivery of the same event (new stream message) followed by barriers.
    publish(rconn, STREAM_TRANSFERS, deposit("dup-1", T0, "3"), epoch_end("ee-tr-1", E1))
    publish(rconn, STREAM_TRADES, epoch_end("ee-td-1", E1))
    reports = writer.process_available()

    assert sum(r.committed for r in reports) == 0
    assert sum(r.duplicates for r in reports) == 1
    assert entry_count(dsn) == entries_after_first
    assert balance(dsn, "assets:hot_wallet", "BTC") == hot_after_first
    assert reports[-1].watermark == E1
    assert writer.committed_watermark == E1
    payloads = committed_payloads(rconn)
    assert [p["batch_seq"] for p in payloads] == [1, 2, 3]
    assert payloads[1]["duplicates"] == 1 and payloads[1]["deltas"] == []
    assert payloads[-1]["watermark"] == "2022-11-07T10:01:00Z"
    assert pending_count(rconn, STREAM_TRANSFERS) == 0


def test_conflict_same_key_different_payload_goes_to_dlq(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS, deposit("c-1", T0, "3"))
    writer.process_available()

    # Cross-batch conflict (DB payload_hash differs) + intra-batch dup and conflict.
    publish(
        rconn, STREAM_TRANSFERS,
        deposit("c-1", T0, "4"),                 # conflicts with committed entry
        deposit("c-2", T0, "1"),
        deposit("c-2", T0, "1"),                 # intra-batch duplicate
        deposit("c-2", T0, "9"),                 # intra-batch conflict
        deposit("c-3", T0, "2"),
    )
    [report] = writer.process_available()
    assert report.committed == 2
    assert report.duplicates == 1
    assert report.dlq_by_class == {"conflict": 2}
    conflicts = dlq_by_class(rconn, "conflict")
    assert sorted(c["original"]["payload"]["amount"] for c in conflicts) == ["4", "9"]
    assert entry_postings(dsn, "sim:c-1") == sorted([
        ("assets:hot_wallet", "BTC", D("3")), ("liabilities:customer_pool", "BTC", D("-3")),
    ])
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
    assert_ledger_invariants(dsn)


def test_legacy_entry_without_payload_hash_uses_posting_fallback(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    repo = LedgerRepository(dsn=dsn)
    for key, amount in (("sim:legacy-same", "1"), ("sim:legacy-diff", "1")):
        repo.record_entry(JournalEntrySpec(
            idempotency_key=key, entry_type="deposit", event_time=T0,
            postings=[PostingSpec("assets:hot_wallet", "BTC", D(amount)),
                      PostingSpec("liabilities:customer_pool", "BTC", D(f"-{amount}"))],
        ))
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS, deposit("legacy-same", T0, "1.000"),
            deposit("legacy-diff", T0, "2"))
    [report] = writer.process_available()
    assert (report.committed, report.duplicates, report.dlq_by_class) == (0, 1, {"conflict": 1})


# --------------------------------------------------------------------------------------
# 4. Pre-validation errors
# --------------------------------------------------------------------------------------


class CorruptingMapper(EventMapper):
    """Test mapper that produces an unbalanced entry for event ids starting with 'corrupt'."""

    def map(self, envelope: EventEnvelope) -> MappedEntry:
        mapped = super().map(envelope)
        if envelope.event_id.startswith("corrupt"):
            first = mapped.spec.postings[0]
            mapped.spec.postings[0] = PostingSpec(
                first.account_code, first.asset, first.amount + D("0.000000000000000001")
            )
        return mapped


def test_prevalidation_errors_go_to_dlq_and_rest_commits(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer(mapper_factory=CorruptingMapper)
    client = StreamClient(rconn)
    publish(rconn, STREAM_TRANSFERS, deposit("ok-1", T0, "1"))
    # float amount: JSON number in payload
    float_fields = deposit("bad-float", T0).to_redis_fields()
    float_fields["payload"] = json.dumps(
        {"account": "assets:hot_wallet", "asset": "BTC", "amount": 0.1}
    )
    client.publish_raw(STREAM_TRANSFERS, float_fields)
    publish(
        rconn, STREAM_TRANSFERS,
        deposit("bad-account", T0, account="assets:moon_bank"),
        deposit("corrupt-unbalanced", T0, "1"),
        env("deposit", "bad-run", T0, {"account": "assets:hot_wallet", "asset": "BTC",
                                       "amount": "1"}, run_id="other-run"),
        deposit("ok-2", T0, "2"),
    )
    client.publish_raw(STREAM_TRANSFERS, {"event_type": "deposit", "payload": "{}"})
    publish(rconn, STREAM_TRADES,
            house_trade("bad-venue", T0, "assets:nowhere", "buy", "BTC", "TRY", "1", "1"),
            house_trade("ok-3", T0, "internal", "buy", "BTC", "TRY", "1", "3500000"))

    reports = writer.process_available()
    assert sum(r.committed for r in reports) == 3
    validation = dlq_by_class(rconn, "validation")
    errors = {e["original"].get("event_id", "<raw>"): e["error"] for e in validation}
    assert set(errors) == {"bad-float", "bad-account", "corrupt-unbalanced", "bad-run",
                           "<raw>", "bad-venue"}
    assert "float" in errors["bad-float"]
    assert "Unknown account" in errors["bad-account"]
    assert "unbalanced" in errors["corrupt-unbalanced"]
    assert "run_id" in errors["bad-run"]
    assert all(e["delivery_count"] == "1" for e in validation)
    assert entry_count(dsn) == 1 + 3  # genesis + valid events
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
    assert pending_count(rconn, STREAM_TRADES) == 0
    assert_ledger_invariants(dsn)


# --------------------------------------------------------------------------------------
# 5. Bisect on COMMIT failure
# --------------------------------------------------------------------------------------


@pytest.fixture()
def poison_commit_trigger(dsn: str) -> Iterator[None]:
    """Real deferred constraint trigger that fails at COMMIT for keys containing 'poison'."""
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            CREATE OR REPLACE FUNCTION test_writer_poison_guard() RETURNS trigger AS $$
            BEGIN
                IF NEW.idempotency_key LIKE '%poison%' THEN
                    RAISE EXCEPTION 'poison entry % rejected at commit', NEW.idempotency_key;
                END IF;
                RETURN NULL;
            END;
            $$ LANGUAGE plpgsql
            """
        )
        conn.execute("DROP TRIGGER IF EXISTS test_writer_poison_guard ON journal_entries")
        conn.execute(
            """
            CREATE CONSTRAINT TRIGGER test_writer_poison_guard
            AFTER INSERT ON journal_entries
            DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION test_writer_poison_guard()
            """
        )
    try:
        yield
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute("DROP TRIGGER IF EXISTS test_writer_poison_guard ON journal_entries")
            conn.execute("DROP FUNCTION IF EXISTS test_writer_poison_guard()")


def test_bisect_isolates_single_commit_time_poison(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter],
    poison_commit_trigger: None,
) -> None:
    hook_calls: list[int] = []
    writer = make_writer(pre_commit_hook=lambda items: hook_calls.append(len(items)))
    events = [deposit(f"bis-{i}", T0 + timedelta(seconds=i), "1") for i in range(10)]
    events[6] = deposit("bis-poison-6", T0 + timedelta(seconds=6), "1")
    publish(rconn, STREAM_TRANSFERS, *events)
    hot_before = balance(dsn, "assets:hot_wallet", "BTC")

    [report] = writer.process_available()

    # Full batch reached the pre-commit point => failure was raised by COMMIT itself.
    assert hook_calls[0] == 10
    assert report.bisected is True
    assert report.committed == 9
    assert report.dlq_by_class == {"poison": 1}
    [poison] = dlq_by_class(rconn, "poison")
    assert poison["original"]["event_id"] == "bis-poison-6"
    assert "rejected at commit" in poison["error"]
    keys = {r[0] for r in query(dsn, "SELECT idempotency_key FROM journal_entries")}
    assert {f"sim:bis-{i}" for i in range(10) if i != 6} <= keys
    assert "sim:bis-poison-6" not in keys
    assert balance(dsn, "assets:hot_wallet", "BTC") == hot_before + D("9")
    # Watermark row and batch_seq still written exactly once for the batch.
    assert query(dsn, "SELECT batch_seq FROM ledger_watermarks")[0][0] == 1
    [payload] = committed_payloads(rconn)
    assert payload["committed"] == 9 and payload["dlq"] == 1
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
    assert_ledger_invariants(dsn)


def test_bisect_isolates_transfer_state_failures(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS,
            transfer("transfer_initiated", "k.initiated", "k", T0, "assets:hot_wallet",
                     "assets:mm_1", "BTC", "1"))
    writer.process_available()

    events = [deposit(f"tsf-{i}", T0 + timedelta(seconds=i), "1") for i in range(6)]
    # Same correlation_id re-initiated with a different event_id -> PK violation.
    events.insert(2, transfer("transfer_initiated", "k.initiated-again", "k",
                              T0 + timedelta(seconds=2), "assets:hot_wallet", "assets:mm_1",
                              "BTC", "1"))
    # Settlement for a transfer that was never initiated -> TransferStateError.
    events.insert(5, transfer("transfer_settled", "ghost.settled", "ghost",
                              T0 + timedelta(seconds=5), "assets:hot_wallet", "assets:mm_1",
                              "BTC", "1"))
    publish(rconn, STREAM_TRANSFERS, *events)
    [report] = writer.process_available()
    assert report.bisected and report.committed == 6
    poisoned = {p["original"]["event_id"] for p in dlq_by_class(rconn, "poison")}
    assert poisoned == {"k.initiated-again", "ghost.settled"}
    assert_ledger_invariants(dsn)


def test_pre_commit_hook_failure_bisects(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    def hook(items: Any) -> None:
        if any(i.idempotency_key == "sim:hook-3" for i in items):
            raise RuntimeError("simulated commit failure")

    writer = make_writer(pre_commit_hook=hook)
    publish(rconn, STREAM_TRADES, *[
        house_trade(f"hook-{i}", T0, "internal", "buy", "BTC", "TRY", "1", "3500000")
        for i in range(8)
    ])
    [report] = writer.process_available()
    assert report.committed == 7
    assert [p["original"]["event_id"] for p in dlq_by_class(rconn, "poison")] == ["hook-3"]


# --------------------------------------------------------------------------------------
# 6. Watermark barriers
# --------------------------------------------------------------------------------------


def test_watermark_is_min_of_stream_barriers_in_any_order(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    assert writer.committed_watermark == GENESIS
    assert writer.watermark_closed is False

    # transfers closes E1 first: watermark cannot move until trades closes as well.
    publish(rconn, STREAM_TRANSFERS, deposit("w-1", T0, "1"), epoch_end("tr-e1", E1))
    [r1] = writer.process_available()
    assert (r1.transfers_barrier, r1.trades_barrier, r1.watermark) == (E1, None, GENESIS)
    assert r1.deltas == [
        {"account": "assets:hot_wallet", "asset": "BTC", "amount": "1"},
        {"account": "liabilities:customer_pool", "asset": "BTC", "amount": "-1"},
    ]

    publish(rconn, STREAM_TRADES,
            house_trade("w-2", T0, "mm_1", "sell", "BTC", "USDT", "1", "100000"),
            epoch_end("td-e1", E1))
    [r2] = writer.process_available()
    assert (r2.prev_watermark, r2.watermark) == (GENESIS, E1)
    assert r2.deltas == [
        {"account": "assets:mm_1", "asset": "BTC", "amount": "-1"},
        {"account": "assets:mm_1", "asset": "USDT", "amount": "100000"},
        {"account": "equity:house_inventory", "asset": "BTC", "amount": "1"},
        {"account": "equity:house_inventory", "asset": "USDT", "amount": "-100000"},
    ]

    # Reverse order for E2: trades first, then transfers.
    publish(rconn, STREAM_TRADES, epoch_end("td-e2", E2))
    [r3] = writer.process_available()
    assert (r3.transfers_barrier, r3.trades_barrier, r3.watermark) == (E1, E2, E1)
    assert r3.committed == 0 and r3.deltas == []

    publish(rconn, STREAM_TRANSFERS,
            deposit("w-3", E1 + timedelta(seconds=30), "0.5", asset="ETH"),
            epoch_end("tr-e2", E2))
    [r4] = writer.process_available()
    assert (r4.prev_watermark, r4.watermark) == (E1, E2)
    assert r4.deltas == [
        {"account": "assets:hot_wallet", "asset": "ETH", "amount": "0.5"},
        {"account": "liabilities:customer_pool", "asset": "ETH", "amount": "-0.5"},
    ]

    payloads = committed_payloads(rconn)
    assert [p["batch_seq"] for p in payloads] == [1, 2, 3, 4]
    assert [p["watermark"] for p in payloads] == [
        "2022-11-06T00:00:00Z", "2022-11-07T10:01:00Z", "2022-11-07T10:01:00Z",
        "2022-11-07T10:02:00Z",
    ]
    for prev, cur in zip(payloads, payloads[1:]):
        assert cur["prev_watermark"] == prev["watermark"]
    assert set(payloads[-1]["stream_ids"]) == {STREAM_TRANSFERS, STREAM_TRADES}
    assert payloads[-1]["max_entry_id"] == r4.max_entry_id > 0

    [row] = query(dsn, "SELECT stream_scope, batch_seq, watermark, transfers_barrier, "
                       "trades_barrier, max_entry_id FROM ledger_watermarks")
    assert row == ("live", 4, E2, E2, E2, r4.max_entry_id)

    # Restart: state reloads from Postgres.
    writer.close()
    restarted = make_writer(consumer_name="writer-2")
    assert restarted.batch_seq == 4
    assert restarted.committed_watermark == E2
    assert restarted.watermark_closed is True


def test_simultaneous_barriers_take_min(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS, epoch_end("tr-e2", E2))
    publish(rconn, STREAM_TRADES, epoch_end("td-e1", E1))
    reports = writer.process_available()
    assert reports[-1].watermark == E1
    # A stale (older) barrier never moves the watermark backwards.
    publish(rconn, STREAM_TRADES, epoch_end("td-e0", T0))
    [r] = writer.process_available()
    assert r.watermark == E1 and r.trades_barrier == E1


def test_heartbeat_barrier_flushes_and_run_id_scoping(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    run_id = "replay-ftx-42"
    writer = make_writer(run_id=run_id)
    dep = env("deposit", "r-1", T0, {"account": "assets:hot_wallet", "asset": "BTC",
                                     "amount": "1"}, run_id=run_id)
    publish(rconn, STREAM_TRANSFERS, dep, env("heartbeat", "hb-1", E1, run_id=run_id),
            run_id=run_id)
    publish(rconn, STREAM_TRADES, env("heartbeat", "hb-2", E1, run_id=run_id), run_id=run_id)
    # Live-scoped message must not be seen by the replay writer.
    publish(rconn, STREAM_TRANSFERS, deposit("live-1", T0))

    reports = writer.process_available()
    assert reports[0].committed == 1  # flushed by the transfers heartbeat
    assert reports[-1].watermark == E1
    assert query(dsn, "SELECT stream_scope, watermark FROM ledger_watermarks") == [(run_id, E1)]
    assert len(committed_payloads(rconn, run_id=run_id)) == len(reports)
    assert committed_payloads(rconn) == []
    assert rconn.xlen(f"{run_id}:{STREAM_TRANSFERS}") == 2


def test_strict_commit_dlq_committed_ack_ordering(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    calls: list[str] = []
    writer = make_writer(pre_commit_hook=lambda items: calls.append("commit"))
    streams = writer.streams
    orig_dlq, orig_pub, orig_ack = streams.publish_dlq, streams.publish, streams.ack

    def spy_dlq(*a: Any, **k: Any) -> str:
        calls.append("dlq")
        return orig_dlq(*a, **k)

    def spy_pub(stream: str, e: EventEnvelope) -> str:
        calls.append(f"xadd:{stream}")
        return orig_pub(stream, e)

    def spy_ack(*a: Any) -> int:
        assert pending_count(rconn, a[0]) > 0
        calls.append("ack")
        return orig_ack(*a)

    streams.publish_dlq, streams.publish, streams.ack = spy_dlq, spy_pub, spy_ack  # type: ignore
    publish(rconn, STREAM_TRANSFERS, deposit("o-1", T0), deposit("o-bad", T0, amount="0"))
    writer.process_available()
    assert calls == ["commit", "dlq", f"xadd:{STREAM_LEDGER_COMMITTED}", "ack"]


# --------------------------------------------------------------------------------------
# 7. Late events, XAUTOCLAIM, max_deliveries, XTRIM MINID
# --------------------------------------------------------------------------------------


def test_late_event_after_closed_watermark_goes_to_dlq(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    # Before E1 closes on both streams, an E1-time event on trades is still valid.
    publish(rconn, STREAM_TRANSFERS, epoch_end("tr-e1", E1))
    publish(rconn, STREAM_TRADES,
            house_trade("in-time", E1, "internal", "sell", "BTC", "TRY", "1", "3500000"),
            epoch_end("td-e1", E1))
    reports = writer.process_available()
    assert sum(r.committed for r in reports) == 1
    assert writer.committed_watermark == E1 and not writer.has_late_events

    publish(rconn, STREAM_TRANSFERS,
            deposit("late-equal", E1),
            deposit("late-before", E1 - timedelta(seconds=30)),
            deposit("on-time", E1 + timedelta(seconds=1)))
    [report] = writer.process_available()
    assert report.committed == 1
    assert report.dlq_by_class == {"late": 2}
    assert writer.has_late_events is True
    late = {e["original"]["event_id"] for e in dlq_by_class(rconn, "late")}
    assert late == {"late-equal", "late-before"}
    assert pending_count(rconn, STREAM_TRANSFERS) == 0


def test_autoclaim_recovers_dead_consumer_messages(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer(config=WriterConfig(autoclaim_idle_ms=0))
    publish(rconn, STREAM_TRANSFERS, deposit("ac-1", T0, "1"))
    dead = StreamClient(rconn)
    assert len(dead.read_group_raw({STREAM_TRANSFERS: ">"}, CG_LEDGER, "dead", block_ms=0)) == 1
    assert pending_count(rconn, STREAM_TRANSFERS) == 1

    [report] = writer.process_available()
    assert report.committed == 1
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
    assert entry_postings(dsn, "sim:ac-1") != []


def test_max_deliveries_exceeded_goes_to_poison(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer(config=WriterConfig(autoclaim_idle_ms=0, max_deliveries=5))
    publish(rconn, STREAM_TRANSFERS, deposit("pz-1", T0, "1"))
    dead = StreamClient(rconn)
    dead.read_group_raw({STREAM_TRANSFERS: ">"}, CG_LEDGER, "dead", block_ms=0)  # delivery 1
    for _ in range(4):  # deliveries 2..5
        dead.autoclaim_raw(STREAM_TRANSFERS, CG_LEDGER, "dead", min_idle_ms=0)
    entries_before = entry_count(dsn)

    [report] = writer.process_available()  # writer claim = delivery 6 > 5
    assert report.committed == 0
    assert report.dlq_by_class == {"poison": 1}
    [poison] = dlq_by_class(rconn, "poison")
    assert poison["delivery_count"] == "6"
    assert poison["original"]["event_id"] == "pz-1"
    assert entry_count(dsn) == entries_before
    assert pending_count(rconn, STREAM_TRANSFERS) == 0


def test_restarted_consumer_recovers_own_pending(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    publish(rconn, STREAM_TRANSFERS, deposit("own-1", T0), deposit("own-2", T0))
    StreamClient(rconn).ensure_group(STREAM_TRANSFERS, CG_LEDGER)  # created by crashed writer
    StreamClient(rconn).read_group_raw({STREAM_TRANSFERS: ">"}, CG_LEDGER, "writer-1",
                                       block_ms=0)
    writer = make_writer(consumer_name="writer-1")  # same name as the crashed instance
    reports = writer.process_available(autoclaim=False)
    assert sum(r.committed for r in reports) == 2
    assert pending_count(rconn, STREAM_TRANSFERS) == 0


def test_xtrim_minid_only_trims_acknowledged_entries(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    publish(rconn, STREAM_TRANSFERS, *[deposit(f"tr-{i}", T0) for i in range(5)])
    writer.process_available()
    key = StreamClient(rconn).stream_key(STREAM_TRANSFERS)
    assert rconn.xlen(key) == 5

    writer.trim_streams()
    assert rconn.xlen(key) == 1  # MINID keeps the last-delivered entry itself

    publish(rconn, STREAM_TRANSFERS, *[deposit(f"tr-new-{i}", T0) for i in range(3)])
    StreamClient(rconn).read_group_raw({STREAM_TRANSFERS: ">"}, CG_LEDGER, "slow",
                                       block_ms=0)
    writer.trim_streams()
    # Unacked (pending) entries survive; only the older acked entry is removed.
    assert rconn.xlen(key) == 3
    assert pending_count(rconn, STREAM_TRANSFERS) == 3


# --------------------------------------------------------------------------------------
# 8. Performance smoke test
# --------------------------------------------------------------------------------------


def test_500_event_batch_commits_under_one_second(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer()
    key_tr = StreamClient(rconn).stream_key(STREAM_TRANSFERS)
    key_td = StreamClient(rconn).stream_key(STREAM_TRADES)
    pipe = rconn.pipeline(transaction=False)
    for i in range(400):
        pipe.xadd(key_tr, deposit(f"perf-{i}", T0 + timedelta(milliseconds=i), "0.01")
                  .to_redis_fields())
    for i in range(100):
        pipe.xadd(key_td, house_trade(f"perf-ht-{i}", T0, "internal", "buy", "BTC", "TRY",
                                      "0.01", "35000").to_redis_fields())
    pipe.execute()
    entries_before = entry_count(dsn)

    started = time.perf_counter()
    reports = writer.process_available()
    elapsed = time.perf_counter() - started

    assert len(reports) == 1
    assert reports[0].committed == 500
    assert entry_count(dsn) == entries_before + 500
    print(f"500-event batch processed in {elapsed:.3f}s")
    assert elapsed < 1.0, f"500-event batch took {elapsed:.3f}s"
    assert_ledger_invariants(dsn)


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def test_cli_once_drains_streams(
    dsn: str, rconn: redis.Redis, capsys: pytest.CaptureFixture[str]
) -> None:
    publish(rconn, STREAM_TRANSFERS, deposit("cli-1", T0, "1"))
    assert main(["--dsn", dsn, "--redis-url", REDIS_URL, "--consumer", "cli", "--once",
                 "--log-level", "WARNING"]) == 0
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    assert out[-1]["committed"] == 1
    assert entry_postings(dsn, "sim:cli-1") != []


def test_run_once_flushes_on_interval(
    dsn: str, rconn: redis.Redis, make_writer: Callable[..., LedgerWriter]
) -> None:
    writer = make_writer(config=WriterConfig(flush_interval_ms=20, block_ms=10))
    publish(rconn, STREAM_TRANSFERS, deposit("daemon-1", T0, "1"))
    reports = []
    deadline = time.monotonic() + 5
    while not reports and time.monotonic() < deadline:
        reports = writer.run_once()
    assert reports and reports[0].committed == 1
    assert pending_count(rconn, STREAM_TRANSFERS) == 0
