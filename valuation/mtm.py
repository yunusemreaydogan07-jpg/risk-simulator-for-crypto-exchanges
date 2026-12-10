"""Mark-to-Market valuation engine with dual-clock gating and incremental ledger sync."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import yaml

from events.envelope import EventEnvelope, parse_aware_utc, parse_decimal_str
from ledger.repository import LedgerRepository
from valuation.models import (
    AccountBalanceState,
    AccountMeta,
    AccountType,
    AssetValuation,
    PricePoint,
    ValuationSnapshot,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PRICING_CONFIG_PATH = REPO_ROOT / "config" / "pricing.yaml"


class LedgerSyncError(RuntimeError):
    """Raised when incremental ledger state cannot synchronize cleanly."""


class MarkToMarketEngine:
    """In-memory MTM engine implementing Asset->USDT->TRY pricing and dual-clock gating."""

    def __init__(
        self,
        *,
        pricing_config_path: Path | str = DEFAULT_PRICING_CONFIG_PATH,
        pricing_config: Mapping[str, Any] | None = None,
        staleness_thresholds: Mapping[str, int] | None = None,
    ) -> None:
        if pricing_config is not None:
            cfg = dict(pricing_config)
        else:
            path = Path(pricing_config_path)
            cfg = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}

        raw_thresholds: dict[str, Any] = dict(cfg.get("staleness_seconds", {}))
        if staleness_thresholds is not None:
            raw_thresholds.update(staleness_thresholds)
        self.staleness_thresholds: dict[str, int] = {
            str(k): int(v) for k, v in raw_thresholds.items()
        }
        self.staleness_thresholds.setdefault("default", 60)

        self._accounts: dict[str, AccountMeta] = {}
        self._balances: dict[tuple[str, str], Decimal] = {}
        self.ledger_watermark: datetime | None = None
        self.last_batch_seq: int = 0
        self.max_entry_id: int = 0

        self.price_barrier: datetime | None = None
        self._price_history: dict[tuple[str, str], list[PricePoint]] = defaultdict(list)
        self._pending_epochs: set[datetime] = set()
        self._evaluated_epochs: set[datetime] = set()
        self.last_evaluated_epoch: datetime | None = None

    def _load_accounts(self, cur: psycopg.Cursor[Any]) -> None:
        cur.execute(
            """
            SELECT
                code,
                name,
                account_type,
                category,
                access_tier,
                is_counterparty,
                counterparty_ref
            FROM accounts
            ORDER BY code
            """
        )
        accounts: dict[str, AccountMeta] = {}
        for row in cur.fetchall():
            acct_type: AccountType = str(row[2])  # type: ignore[assignment]
            meta = AccountMeta(
                code=str(row[0]),
                name=str(row[1]),
                account_type=acct_type,
                category=str(row[3]),
                access_tier=str(row[4]),
                is_counterparty=bool(row[5]),
                counterparty_ref=str(row[6]) if row[6] is not None else None,
            )
            accounts[meta.code] = meta
        self._accounts = accounts

    def load_from_ledger(
        self,
        dsn: str,
        as_of: datetime | None = None,
        *,
        stream_scope: str | None = None,
    ) -> None:
        """Read chart-of-accounts, watermark, and postings from PostgreSQL (read-only)."""
        target_as_of = parse_aware_utc(as_of, "as_of") if as_of is not None else None

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                self._load_accounts(cur)

                if target_as_of is not None:
                    cur.execute(
                        """
                        SELECT a.code, p.asset, SUM(p.amount) AS signed_balance
                        FROM postings p
                        JOIN accounts a ON a.id = p.account_id
                        JOIN journal_entries je ON je.id = p.journal_entry_id
                        WHERE je.event_time <= %s
                        GROUP BY a.code, p.asset
                        HAVING SUM(p.amount) <> 0
                        """,
                        (target_as_of,),
                    )
                    rows = cur.fetchall()
                    cur.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM journal_entries WHERE event_time <= %s",
                        (target_as_of,),
                    )
                    max_id_row = cur.fetchone()
                    self.max_entry_id = int(max_id_row[0]) if max_id_row else 0
                    self.ledger_watermark = target_as_of
                else:
                    if stream_scope is not None:
                        cur.execute(
                            """
                            SELECT batch_seq, watermark, max_entry_id
                            FROM ledger_watermarks
                            WHERE stream_scope = %s
                            """,
                            (stream_scope,),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT batch_seq, watermark, max_entry_id
                            FROM ledger_watermarks
                            ORDER BY updated_at DESC, batch_seq DESC
                            LIMIT 1
                            """
                        )
                    wm_row = cur.fetchone()

                    if wm_row is not None:
                        batch_seq = int(wm_row[0])
                        watermark = parse_aware_utc(wm_row[1], "watermark")
                        max_eid = int(wm_row[2])
                        if max_eid > 0:
                            cur.execute(
                                """
                                SELECT a.code, p.asset, SUM(p.amount) AS signed_balance
                                FROM postings p
                                JOIN accounts a ON a.id = p.account_id
                                WHERE p.journal_entry_id <= %s
                                GROUP BY a.code, p.asset
                                HAVING SUM(p.amount) <> 0
                                """,
                                (max_eid,),
                            )
                        else:
                            cur.execute(
                                """
                                SELECT a.code, p.asset, SUM(p.amount) AS signed_balance
                                FROM postings p
                                JOIN accounts a ON a.id = p.account_id
                                JOIN journal_entries je ON je.id = p.journal_entry_id
                                WHERE je.event_time <= %s
                                GROUP BY a.code, p.asset
                                HAVING SUM(p.amount) <> 0
                                """,
                                (watermark,),
                            )
                        rows = cur.fetchall()
                        self.last_batch_seq = batch_seq
                        self.ledger_watermark = watermark
                        self.max_entry_id = max_eid
                    else:
                        cur.execute(
                            """
                            SELECT a.code, p.asset, SUM(p.amount) AS signed_balance
                            FROM postings p
                            JOIN accounts a ON a.id = p.account_id
                            GROUP BY a.code, p.asset
                            HAVING SUM(p.amount) <> 0
                            """
                        )
                        rows = cur.fetchall()
                        cur.execute("SELECT COALESCE(MAX(id), 0) FROM journal_entries")
                        max_id_row = cur.fetchone()
                        self.max_entry_id = int(max_id_row[0]) if max_id_row else 0
                        self.last_batch_seq = 0
                        self.ledger_watermark = None

        balances: dict[tuple[str, str], Decimal] = {}
        for account_code, asset, signed_bal in rows:
            bal = Decimal(signed_bal)
            if bal != Decimal("0"):
                balances[(str(account_code), str(asset).strip().upper())] = bal
        self._balances = balances

    def _rebuild_all_from_pg(
        self,
        dsn: str,
        as_of: datetime | None = None,
    ) -> None:
        """Rebuild full in-memory balances to match LedgerRepository.get_balances(as_of)."""
        target_as_of = parse_aware_utc(as_of, "as_of") if as_of is not None else None
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                self._load_accounts(cur)
                if target_as_of is not None:
                    cur.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM journal_entries WHERE event_time <= %s",
                        (target_as_of,),
                    )
                else:
                    cur.execute("SELECT COALESCE(MAX(id), 0) FROM journal_entries")
                max_row = cur.fetchone()
                self.max_entry_id = int(max_row[0]) if max_row else 0

        repo = LedgerRepository(dsn=dsn)
        pg_balances = repo.get_balances(as_of=target_as_of)
        self._balances = {
            (b.account_code, b.asset): b.signed_balance
            for b in pg_balances
            if b.signed_balance != Decimal("0")
        }
        if target_as_of is not None:
            self.ledger_watermark = target_as_of

    def load_prices_from_db(
        self,
        dsn: str,
        as_of: datetime | None = None,
    ) -> int:
        """Recover buffered price ticks from PostgreSQL `price_ticks` (read-only)."""
        target_as_of = parse_aware_utc(as_of, "as_of") if as_of is not None else None
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                if target_as_of is not None:
                    cur.execute(
                        """
                        SELECT id, source, asset, quote_asset, event_time, price, is_derived, metadata
                        FROM price_ticks
                        WHERE event_time <= %s
                        ORDER BY event_time ASC, id ASC
                        """,
                        (target_as_of,),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id, source, asset, quote_asset, event_time, price, is_derived, metadata
                        FROM price_ticks
                        ORDER BY event_time ASC, id ASC
                        """
                    )
                rows = cur.fetchall()

        loaded = 0
        for row_id, source, asset, quote_asset, event_time, price, is_derived, meta in rows:
            meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
            rejected = list(meta_dict.get("rejected_sources", []))
            self.record_price_point(
                PricePoint(
                    asset=str(asset),
                    quote_asset=str(quote_asset),
                    price=Decimal(price),
                    event_time=parse_aware_utc(event_time, "event_time"),
                    seq=int(row_id),
                    source=str(source),
                    is_derived=bool(is_derived),
                    rejected_sources=rejected,
                    metadata=meta_dict,
                )
            )
            loaded += 1
        return loaded

    def apply_ledger_committed(
        self,
        payload: Mapping[str, Any],
        *,
        dsn: str | None = None,
    ) -> bool:
        """Apply a `ledger_committed` batch payload idempotently with gap recovery."""
        if "batch_seq" not in payload:
            raise ValueError("ledger_committed payload missing 'batch_seq'")
        raw_seq = payload["batch_seq"]
        if isinstance(raw_seq, bool):
            raise ValueError("batch_seq cannot be a boolean")
        batch_seq = int(raw_seq)

        if batch_seq <= self.last_batch_seq:
            return False

        watermark = parse_aware_utc(payload["watermark"], "watermark")
        raw_prev = payload.get("prev_watermark")
        prev_watermark = (
            parse_aware_utc(raw_prev, "prev_watermark")
            if raw_prev is not None and str(raw_prev).strip() != ""
            else None
        )
        raw_max_eid = payload.get("max_entry_id")
        incoming_max_eid = int(raw_max_eid) if raw_max_eid is not None else None

        has_wm_mismatch = (
            self.ledger_watermark is not None
            and prev_watermark is not None
            and prev_watermark != self.ledger_watermark
        )
        has_seq_gap = (
            (self.last_batch_seq > 0 and batch_seq > self.last_batch_seq + 1)
            or (self.last_batch_seq == 0 and batch_seq > 1)
        )

        if has_wm_mismatch or has_seq_gap:
            if dsn is None:
                raise LedgerSyncError(
                    f"Ledger sync gap detected (local seq={self.last_batch_seq}, "
                    f"wm={self.ledger_watermark}; incoming seq={batch_seq}, "
                    f"prev_wm={prev_watermark}) and no DSN provided"
                )
            # Check if PostgreSQL ledger_watermarks already reflects >= batch_seq
            pg_wm_batch_seq: int | None = None
            with psycopg.connect(dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT batch_seq
                        FROM ledger_watermarks
                        ORDER BY updated_at DESC, batch_seq DESC
                        LIMIT 1
                        """
                    )
                    row = cur.fetchone()
                    if row is not None:
                        pg_wm_batch_seq = int(row[0])

            if pg_wm_batch_seq is not None and pg_wm_batch_seq >= batch_seq:
                self.load_from_ledger(dsn)
                return True

            if prev_watermark is not None and prev_watermark < watermark:
                self.load_from_ledger(dsn, as_of=prev_watermark)
            else:
                self.load_from_ledger(dsn)
                if incoming_max_eid is not None and self.max_entry_id >= incoming_max_eid:
                    self.last_batch_seq = batch_seq
                    self.ledger_watermark = watermark
                    return True

        deltas = payload.get("deltas", [])
        for delta in deltas:
            raw_acct = delta.get("account") or delta.get("account_code")
            if not isinstance(raw_acct, str) or not raw_acct.strip():
                raise ValueError(f"Invalid account in delta: {delta!r}")
            account_code = raw_acct.strip()
            asset = str(delta["asset"]).strip().upper()
            amount = parse_decimal_str(delta["amount"], "delta.amount", allow_zero=True)

            if account_code not in self._accounts:
                if dsn is not None:
                    with psycopg.connect(dsn) as conn:
                        with conn.cursor() as cur:
                            self._load_accounts(cur)
                if account_code not in self._accounts:
                    raise ValueError(f"Unknown account code in delta: {account_code!r}")

            if amount == Decimal("0"):
                continue

            key = (account_code, asset)
            updated = self._balances.get(key, Decimal("0")) + amount
            if updated == Decimal("0"):
                self._balances.pop(key, None)
            else:
                self._balances[key] = updated

        self.ledger_watermark = watermark
        self.last_batch_seq = batch_seq
        if incoming_max_eid is not None:
            self.max_entry_id = max(self.max_entry_id, incoming_max_eid)
        return True

    def reconcile_with_ledger(
        self,
        dsn: str,
        as_of: datetime | None = None,
    ) -> bool:
        """Compare in-memory balances against PG `get_balances(as_of)`; rebuild on mismatch."""
        target_as_of = parse_aware_utc(as_of, "as_of") if as_of is not None else None
        repo = LedgerRepository(dsn=dsn)
        pg_balances = repo.get_balances(as_of=target_as_of)

        expected = {
            (b.account_code, b.asset): b.signed_balance
            for b in pg_balances
            if b.signed_balance != Decimal("0")
        }
        actual = {
            k: v
            for k, v in self._balances.items()
            if v != Decimal("0")
        }

        if expected == actual:
            return True

        self._rebuild_all_from_pg(dsn, as_of=target_as_of)
        return False

    def account_meta(self) -> dict[str, AccountMeta]:
        """Chart-of-accounts metadata (`code -> AccountMeta`) loaded from PG, as a copy."""
        return dict(self._accounts)

    def get_account_balances(self) -> list[AccountBalanceState]:
        """Return non-zero in-memory account balances with account metadata."""
        states: list[AccountBalanceState] = []
        for (account_code, asset), signed_bal in sorted(self._balances.items()):
            if signed_bal == Decimal("0"):
                continue
            meta = self._accounts[account_code]
            normal_bal = signed_bal if meta.account_type == "asset" else -signed_bal
            states.append(
                AccountBalanceState(
                    account_code=meta.code,
                    account_name=meta.name,
                    account_type=meta.account_type,
                    category=meta.category,
                    access_tier=meta.access_tier,
                    is_counterparty=meta.is_counterparty,
                    counterparty_ref=meta.counterparty_ref,
                    asset=asset,
                    signed_balance=signed_bal,
                    normal_balance=normal_bal,
                )
            )
        return states

    def record_price_point(self, point: PricePoint) -> PricePoint:
        """Buffer a PricePoint keyed by `(asset, quote_asset)`."""
        key = (point.asset, point.quote_asset)
        history = self._price_history[key]
        for idx, existing in enumerate(history):
            if (
                existing.event_time == point.event_time
                and existing.seq == point.seq
                and existing.source == point.source
            ):
                history[idx] = point
                return point
        history.append(point)
        return point

    def ingest_price_event(self, envelope: EventEnvelope) -> PricePoint | None:
        """Process an envelope from the `prices` stream (tick, epoch_end, or heartbeat)."""
        if envelope.event_type == "price_tick":
            payload = envelope.payload
            asset = str(payload["asset"]).strip().upper()
            quote_asset = str(payload["quote_asset"]).strip().upper()
            price = parse_decimal_str(payload["price"], "price", allow_zero=False)
            is_derived = bool(payload.get("is_derived", False))
            rejected_sources = [str(s) for s in payload.get("rejected_sources", [])]
            metadata = {
                k: v
                for k, v in payload.items()
                if k not in {"asset", "quote_asset", "price", "is_derived", "rejected_sources"}
            }
            point = PricePoint(
                asset=asset,
                quote_asset=quote_asset,
                price=price,
                event_time=envelope.event_time,
                seq=envelope.seq,
                source=envelope.source,
                is_derived=is_derived,
                rejected_sources=rejected_sources,
                metadata=metadata,
            )
            return self.record_price_point(point)

        if envelope.event_type in ("epoch_end", "heartbeat"):
            raw_barrier = envelope.payload.get("barrier_time", envelope.event_time)
            barrier = parse_aware_utc(raw_barrier, "barrier_time")
            self.price_barrier = (
                barrier
                if self.price_barrier is None
                else max(self.price_barrier, barrier)
            )
            if barrier not in self._evaluated_epochs:
                self._pending_epochs.add(barrier)
            return None

        return None

    def select_tick(
        self,
        asset: str,
        quote_asset: str,
        as_of: datetime,
    ) -> PricePoint | None:
        """Select latest tick for `(asset, quote_asset)` with `event_time <= as_of`, tie-breaking by `seq`."""
        target = parse_aware_utc(as_of, "as_of")
        ticks = self._price_history.get(
            (asset.strip().upper(), quote_asset.strip().upper()),
            [],
        )
        eligible = [pt for pt in ticks if pt.event_time <= target]
        if not eligible:
            return None
        return max(eligible, key=lambda pt: (pt.event_time, pt.seq))

    def latest_price_points(self) -> dict[str, PricePoint]:
        """Return latest buffered PricePoint per `ASSET/QUOTE` pair."""
        latest: dict[str, PricePoint] = {}
        for ticks in self._price_history.values():
            if not ticks:
                continue
            pt = max(ticks, key=lambda p: (p.event_time, p.seq))
            latest[pt.pair] = pt
        return latest

    def _threshold_seconds(self, key: str) -> int:
        if key == "USDT/TRY":
            return self.staleness_thresholds.get(
                "USDT/TRY",
                self.staleness_thresholds.get("USDT", self.staleness_thresholds["default"]),
            )
        norm = key.strip().upper()
        return self.staleness_thresholds.get(
            f"{norm}/USDT",
            self.staleness_thresholds.get(norm, self.staleness_thresholds["default"]),
        )

    def _is_stale(self, point: PricePoint, as_of: datetime, key: str) -> bool:
        threshold = timedelta(seconds=self._threshold_seconds(key))
        return (as_of - point.event_time) > threshold

    def _resolve_usdt_try(self, as_of: datetime) -> tuple[PricePoint | None, bool]:
        primary = self.select_tick("USDT", "TRY", as_of)
        if primary is not None and not self._is_stale(primary, as_of, "USDT/TRY"):
            return primary, False

        usd_try = self.select_tick("USD", "TRY", as_of)
        usdt_usd = self.select_tick("USDT", "USD", as_of)
        if usd_try is not None and usdt_usd is not None:
            derived_time = min(usd_try.event_time, usdt_usd.event_time)
            if primary is None or derived_time > primary.event_time:
                derived_point = PricePoint(
                    asset="USDT",
                    quote_asset="TRY",
                    price=usd_try.price * usdt_usd.price,
                    event_time=derived_time,
                    seq=max(usd_try.seq, usdt_usd.seq),
                    source="derived",
                    is_derived=True,
                    metadata={
                        "usd_try": str(usd_try.price),
                        "usdt_usd": str(usdt_usd.price),
                    },
                )
                return derived_point, self._is_stale(derived_point, as_of, "USDT/TRY")

        if primary is not None:
            return primary, True
        return None, True

    def can_compute_epoch(self, epoch: datetime) -> bool:
        """Return True iff both `price_barrier >= epoch` and `ledger_watermark >= epoch`."""
        target = parse_aware_utc(epoch, "epoch")
        return (
            self.price_barrier is not None
            and self.price_barrier >= target
            and self.ledger_watermark is not None
            and self.ledger_watermark >= target
        )

    def ready_epochs(self) -> list[datetime]:
        """Pending epochs currently satisfying dual-clock gating, ascending."""
        return sorted(ep for ep in self._pending_epochs if self.can_compute_epoch(ep))

    def mark_epoch_evaluated(self, epoch: datetime) -> None:
        """Record that `epoch` has been fully processed (removes it from pending)."""
        target = parse_aware_utc(epoch, "epoch")
        self._pending_epochs.discard(target)
        self._evaluated_epochs.add(target)
        if self.last_evaluated_epoch is None or target > self.last_evaluated_epoch:
            self.last_evaluated_epoch = target

    def compute_if_ready(self, epoch: datetime) -> ValuationSnapshot | None:
        """Compute ValuationSnapshot for `epoch` only when dual-clock gating is satisfied."""
        target = parse_aware_utc(epoch, "epoch")
        if not self.can_compute_epoch(target):
            return None
        snapshot = self.compute_valuation(target)
        self.mark_epoch_evaluated(target)
        return snapshot

    def evaluate_ready_epochs(self) -> list[ValuationSnapshot]:
        """Evaluate all pending epochs meeting `price_barrier >= E` and `ledger_watermark >= E`."""
        snapshots: list[ValuationSnapshot] = []
        for ep in self.ready_epochs():
            snap = self.compute_if_ready(ep)
            if snap is not None:
                snapshots.append(snap)
        return snapshots

    def compute_valuation(
        self,
        as_of: datetime,
        *,
        require_all_prices: bool = False,
    ) -> ValuationSnapshot:
        """Compute point-in-time TRY Mark-to-Market balance sheet snapshot at `as_of`."""
        target_as_of = parse_aware_utc(as_of, "as_of")

        active_assets = sorted(
            {
                asset
                for (_acct, asset), bal in self._balances.items()
                if bal != Decimal("0")
            }
        )
        has_non_try = any(asset != "TRY" for asset in active_assets)

        usdt_try_point, usdt_try_stale = self._resolve_usdt_try(target_as_of)
        prices_used: dict[str, PricePoint] = {}
        if usdt_try_point is not None:
            prices_used["USDT/TRY"] = usdt_try_point

        stale_inputs: set[str] = set()
        partial = False

        if has_non_try:
            if usdt_try_point is None:
                if require_all_prices:
                    raise ValueError(f"Missing USDT/TRY price at {target_as_of.isoformat()}")
                stale_inputs.add("USDT/TRY")
                partial = True
            elif usdt_try_stale:
                stale_inputs.add("USDT/TRY")

        asset_price_try: dict[str, Decimal] = {}
        asset_stale_inputs: dict[str, set[str]] = {}

        for asset in active_assets:
            if asset == "TRY":
                asset_price_try["TRY"] = Decimal("1")
                asset_stale_inputs["TRY"] = set()
                continue

            if asset == "USDT":
                if usdt_try_point is None:
                    asset_price_try["USDT"] = Decimal("0")
                    asset_stale_inputs["USDT"] = {"USDT/TRY"}
                    partial = True
                else:
                    asset_price_try["USDT"] = usdt_try_point.price
                    asset_stale_inputs["USDT"] = {"USDT/TRY"} if usdt_try_stale else set()
                continue

            # All other assets (including USDC — never hardcoded to 1 USDT!)
            tick = self.select_tick(asset, "USDT", target_as_of)
            per_asset_stale: set[str] = set()
            if tick is None:
                if require_all_prices:
                    raise ValueError(
                        f"Missing {asset}/USDT price at {target_as_of.isoformat()}"
                    )
                per_asset_stale.add(asset)
                partial = True
                if usdt_try_point is None or usdt_try_stale:
                    per_asset_stale.add("USDT/TRY")
                asset_price_try[asset] = Decimal("0")
            else:
                prices_used[f"{asset}/USDT"] = tick
                if self._is_stale(tick, target_as_of, asset):
                    per_asset_stale.add(asset)
                if usdt_try_point is None:
                    per_asset_stale.add("USDT/TRY")
                    partial = True
                    asset_price_try[asset] = Decimal("0")
                else:
                    if usdt_try_stale:
                        per_asset_stale.add("USDT/TRY")
                    asset_price_try[asset] = tick.price * usdt_try_point.price

            asset_stale_inputs[asset] = per_asset_stale
            stale_inputs.update(per_asset_stale)

        total_assets_try = Decimal("0")
        customer_liabilities_try = Decimal("0")
        house_equity_try = Decimal("0")
        by_location: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        by_counterparty: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))

        assets_qty: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        assets_try: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        liab_qty: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        liab_try: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        eq_qty: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        eq_try: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))

        for (account_code, asset), signed_bal in sorted(self._balances.items()):
            if signed_bal == Decimal("0"):
                continue
            meta = self._accounts[account_code]
            p_try = asset_price_try[asset]
            normal_bal = signed_bal if meta.account_type == "asset" else -signed_bal
            val_try = normal_bal * p_try

            if meta.account_type == "asset":
                total_assets_try += val_try
                by_location[account_code] += val_try
                if meta.is_counterparty or meta.counterparty_ref is not None:
                    cp_key = meta.counterparty_ref or meta.code
                    by_counterparty[cp_key] += val_try
                assets_qty[asset] += normal_bal
                assets_try[asset] += val_try
            elif meta.account_type == "liability":
                customer_liabilities_try += val_try
                liab_qty[asset] += normal_bal
                liab_try[asset] += val_try
            elif meta.account_type == "equity":
                house_equity_try += val_try
                eq_qty[asset] += normal_bal
                eq_try[asset] += val_try

        by_asset: dict[str, AssetValuation] = {}
        for asset in active_assets:
            s_inputs = asset_stale_inputs[asset]
            by_asset[asset] = AssetValuation(
                asset=asset,
                price_try=asset_price_try[asset],
                assets_qty=assets_qty[asset],
                assets_try=assets_try[asset],
                liabilities_qty=liab_qty[asset],
                liabilities_try=liab_try[asset],
                house_equity_qty=eq_qty[asset],
                house_equity_try=eq_try[asset],
                net_open_position_qty=assets_qty[asset] - liab_qty[asset],
                net_open_position_try=assets_try[asset] - liab_try[asset],
                stale=bool(s_inputs),
                stale_inputs=s_inputs,
            )

        return ValuationSnapshot(
            as_of=target_as_of,
            ledger_watermark=self.ledger_watermark,
            max_entry_id=self.max_entry_id,
            total_assets_try=total_assets_try,
            customer_liabilities_try=customer_liabilities_try,
            house_equity_try=house_equity_try,
            by_location=dict(by_location),
            by_asset=by_asset,
            by_counterparty=dict(by_counterparty),
            stale_inputs=stale_inputs,
            prices_used=prices_used,
            partial=partial,
        )
