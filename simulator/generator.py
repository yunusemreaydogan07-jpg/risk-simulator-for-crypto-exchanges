"""Deterministic per-epoch traffic generator (FR-4.1, FR-4.2, FR-4.4, NFR-10).

`TrafficGenerator` turns a `ScenarioConfig` + `PriceFrame` into `price_tick`,
transfer-lifecycle and `house_trade` envelopes. Every random choice comes from a private
`random.Random(seed)` and only integer draws are used, so the same `(scenario, seed)`
yields a byte-identical event sequence. Amounts are `Decimal`, quantized once here and
serialized as plain strings; every ledger event is shaped to pass `ledger.mapper.EventMapper`.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

import yaml

from events.envelope import EventEnvelope, parse_aware_utc
from ledger.mapper import (
    DEFAULT_LOCATIONS_PATH,
    DEFAULT_SEED_PATH,
    LocationsConfig,
    compute_expected_by,
)
from simulator.models import EpochBundle, PriceFrame, ScenarioConfig

HOT = "assets:hot_wallet"
COLD = "assets:cold_wallet"
CUSTODY = "assets:custody_1"
OFFSHORE = "assets:offshore_ftx"
MM_VENUES: tuple[str, ...] = ("assets:mm_1", "assets:mm_2")

_ONE = Decimal("1")
_ZERO = Decimal("0")
# Ensures tiny `events_per_day_override` values still yield a realistic trickle per epoch.
MIN_BASE_EVENTS_PER_EPOCH = Decimal("1")
DEPOSIT_SHARE, WITHDRAWAL_SHARE, TRADE_SHARE = Decimal("0.30"), Decimal("0.30"), Decimal("0.35")
REFILL_BELOW, SWEEP_ABOVE = Decimal("0.5"), Decimal("2")
# Routine refills never drain a source below this share of its seed balance.
SOURCE_RESERVE_SHARE = Decimal("0.5")
BANK_SWEEP_EVERY_EPOCHS = 240
BANK_SWEEP_TRY = Decimal("5000000")
RECOVERY_RETRY_EPOCHS = 360
_PRICE_QUANTUM = Decimal("0.00000001")

_QUANTUM: dict[str, Decimal] = {
    "BTC": Decimal("0.00000001"), "ETH": Decimal("0.00000001"), "SOL": Decimal("0.0001"),
    "FTT": Decimal("0.0001"), "LUNA": Decimal("0.0001"), "UST": Decimal("0.01"),
    "USDT": Decimal("0.01"), "USDC": Decimal("0.01"), "TRY": Decimal("0.01"),
}
_ASSET_WEIGHTS: dict[str, int] = {
    "USDT": 30, "TRY": 25, "BTC": 15, "ETH": 10, "USDC": 8, "SOL": 7, "FTT": 3, "LUNA": 4, "UST": 4,
}
_NOTIONAL_TIERS_TRY: tuple[tuple[int, int], ...] = (
    (5_000, 30), (20_000, 30), (75_000, 20), (250_000, 12), (1_000_000, 6), (3_000_000, 2),
)
# Pull sources for refilling the hot wallet, in preference order.
_REFILL_SOURCES: dict[str, tuple[str, ...]] = {
    "BTC": (COLD, CUSTODY), "ETH": (COLD,), "SOL": (COLD,), "USDC": (CUSTODY,),
    "USDT": (OFFSHORE,), "FTT": (OFFSHORE,),
}
_SWEEP_DEST: dict[str, str] = {"BTC": COLD, "ETH": COLD, "SOL": COLD, "USDC": CUSTODY}


def _q(amount: Decimal, asset: str) -> Decimal:
    return amount.quantize(_QUANTUM.get(asset, Decimal("0.00000001")), rounding=ROUND_DOWN)


def _s(amount: Decimal) -> str:
    return format(amount, "f")


@dataclass
class OpenTransfer:
    """An initiated transfer awaiting settlement (lives in the in_transit account)."""

    correlation_id: str
    source_account: str
    dest_account: str
    asset: str
    amount: Decimal
    initiated_at: datetime
    expected_by: datetime
    complete_at: datetime


class TrafficGenerator:
    """Seed-deterministic `EpochEventGenerator` for normal-day and crisis scenarios."""

    def __init__(
        self,
        scenario: ScenarioConfig,
        *,
        seed: int = 42,
        run_id: str = "live",
        seed_path: Path | str = DEFAULT_SEED_PATH,
        locations_path: Path | str = DEFAULT_LOCATIONS_PATH,
        events_per_day_override: int | None = None,
        source_name: str = "sim",
    ) -> None:
        self.scenario = scenario
        self.seed = seed
        self.run_id = run_id
        self.source_name = source_name
        self.rng = random.Random(seed)
        self.frozen_transfers_initiated: int = 0
        self.open_transfers: dict[str, OpenTransfer] = {}

        seed_doc: dict[str, Any] = yaml.safe_load(Path(seed_path).read_text(encoding="utf-8"))
        locs_doc: dict[str, Any] = yaml.safe_load(Path(locations_path).read_text(encoding="utf-8"))
        self.locations = LocationsConfig.from_dict(locs_doc)
        self.bank_accounts: tuple[str, ...] = tuple(sorted(self.locations.bank_accounts))
        self.max_tranche_try: dict[str, Decimal] = {
            str(k): Decimal(str(v)) for k, v in (locs_doc.get("max_tranche_try") or {}).items()
        }
        self.balances: dict[tuple[str, str], Decimal] = {}
        for posting in seed_doc.get("initial_postings", []):
            key = (str(posting["account_code"]), str(posting["asset"]).upper())
            self.balances[key] = self.balances.get(key, _ZERO) + Decimal(str(posting["amount"]))
        self.seed_balances = dict(self.balances)
        self.hot_targets: dict[str, Decimal] = {
            asset: amt for (acct, asset), amt in sorted(self.balances.items()) if acct == HOT and amt > 0
        }
        ref = seed_doc.get("reference_prices_try") or {}
        self._last_usdt_try = Decimal(str(ref.get("USDT", "35")))
        self._last_usdt: dict[str, Decimal] = {}

        per_day = events_per_day_override if events_per_day_override is not None else scenario.base_events_per_day
        per_epoch = Decimal(per_day) * Decimal(scenario.epoch_seconds) / Decimal(86400)
        self.base_per_epoch = max(per_epoch, MIN_BASE_EVENTS_PER_EPOCH)
        self._prefix = f"{source_name}-{scenario.name}-s{seed}-{run_id}"
        self._seq = 0
        self._xfer_n = 0
        self._last_recovery_epoch: dict[tuple[str, str], int] = {}

    # -- helpers -----------------------------------------------------------------------

    def _bal(self, account: str, asset: str) -> Decimal:
        return self.balances.get((account, asset), _ZERO)

    def _add(self, account: str, asset: str, delta: Decimal) -> None:
        self.balances[(account, asset)] = self._bal(account, asset) + delta

    def _count(self, expected: Decimal) -> int:
        """Integer count with expectation `expected` (floor + integer Bernoulli remainder)."""
        whole = int(expected)
        frac_bp = int((expected - whole) * 10000)
        return whole + (1 if self.rng.randrange(10000) < frac_bp else 0)

    def _pick(self, weights: dict[str, int]) -> str:
        keys = list(weights)
        return self.rng.choices(keys, weights=[weights[k] for k in keys])[0]

    def _price_usdt(self, asset: str) -> Decimal | None:
        return _ONE if asset == "USDT" else self._last_usdt.get(asset)

    def _price_try(self, asset: str) -> Decimal | None:
        if asset == "TRY":
            return _ONE
        px = self._price_usdt(asset)
        return None if px is None else px * self._last_usdt_try

    def _sample_amount(self, asset: str) -> Decimal | None:
        px_try = self._price_try(asset)
        if px_try is None:
            return None
        tiers = dict(_NOTIONAL_TIERS_TRY)
        notional = Decimal(self.rng.choices(list(tiers), weights=list(tiers.values()))[0])
        notional = notional * Decimal(self.rng.randint(50, 150)) / Decimal(100)
        amount = _q(notional / px_try, asset)
        return amount if amount > 0 else None

    def _tranche_cap(self, source: str, dest: str, asset: str) -> Decimal | None:
        limit = self.max_tranche_try.get(f"{source}->{dest}", self.max_tranche_try.get("default"))
        px_try = self._price_try(asset)
        if limit is None or px_try is None:
            return None
        return _q(limit / px_try, asset)

    def _envelope(
        self, event_type: str, epoch_time: datetime, payload: dict[str, Any], correlation_id: str | None = None
    ) -> EventEnvelope:
        self._seq += 1
        return EventEnvelope(
            event_id=f"{self._prefix}-{self._seq:09d}",
            event_type=event_type,
            event_time=epoch_time,
            source=self.source_name,
            schema_version=1,
            seq=self._seq,
            correlation_id=correlation_id,
            run_id=self.run_id,
            emitted_at=epoch_time,
            payload=payload,
        )

    # -- public API --------------------------------------------------------------------

    def generate_epoch(self, epoch_time: datetime, price_frame: PriceFrame) -> EpochBundle:
        now = parse_aware_utc(epoch_time, "epoch_time")
        for (asset, quote), px in price_frame.prices.items():
            if quote == "USDT":
                self._last_usdt[asset] = px
        if ("USDT", "TRY") in price_frame.prices:
            self._last_usdt_try = price_frame.prices[("USDT", "TRY")]

        bundle = EpochBundle(epoch_time=now)
        bundle.price_events = self._price_events(now, price_frame)
        frozen = self.scenario.frozen_accounts_at(now)
        halted = self.scenario.is_bank_halted(now)
        w_mult, d_mult = self.scenario.effective_multipliers(now)

        transfers = bundle.transfer_events
        transfers.extend(self._settlements(now, frozen, halted))
        for _ in range(self._count(self.base_per_epoch * DEPOSIT_SHARE * d_mult)):
            env = self._deposit(now, frozen, halted)
            if env is not None:
                transfers.append(env)
        for _ in range(self._count(self.base_per_epoch * WITHDRAWAL_SHARE * w_mult)):
            env = self._withdrawal(now, frozen, halted)
            if env is not None:
                transfers.append(env)
        transfers.extend(self._rebalances(now, frozen))
        transfers.extend(self._recoveries(now, frozen))

        trade_mult = max(_ONE, (w_mult + d_mult) / 2)
        for _ in range(self._count(self.base_per_epoch * TRADE_SHARE * trade_mult)):
            env = self._house_trade(now, frozen)
            if env is not None:
                bundle.trade_events.append(env)
        return bundle

    # -- prices ------------------------------------------------------------------------

    def _price_events(self, now: datetime, frame: PriceFrame) -> list[EventEnvelope]:
        events = []
        for asset, quote in sorted(frame.prices):
            events.append(self._envelope("price_tick", now, {
                "asset": asset,
                "quote_asset": quote,
                "price": _s(frame.prices[(asset, quote)]),
                "sources": [frame.source],
                "rejected_sources": [],
                "is_derived": (asset, quote) in frame.derived_pairs,
                "single_source": True,
                "spread_warning": False,
            }))
        return events

    # -- customer flows ----------------------------------------------------------------

    def _flow_assets(self) -> dict[str, int]:
        return {
            a: w for a, w in _ASSET_WEIGHTS.items()
            if a in self.scenario.assets and self._price_try(a) is not None
        }

    def _bank_for(self, frozen: frozenset[str], halted: bool, *, richest: bool) -> str | None:
        if halted:
            return None
        banks = [b for b in self.bank_accounts if b not in frozen]
        if not banks:
            return None
        if richest:
            return max(banks, key=lambda b: (self._bal(b, "TRY"), b))
        return banks[self.rng.randrange(len(banks))]

    def _deposit(self, now: datetime, frozen: frozenset[str], halted: bool) -> EventEnvelope | None:
        asset = self._pick(self._flow_assets())
        account = self._bank_for(frozen, halted, richest=False) if asset == "TRY" else HOT
        amount = self._sample_amount(asset)
        if account is None or account in frozen or amount is None:
            return None
        self._add(account, asset, amount)
        return self._envelope("deposit", now, {"account": account, "asset": asset, "amount": _s(amount)})

    def _withdrawal(self, now: datetime, frozen: frozenset[str], halted: bool) -> EventEnvelope | None:
        asset = self._pick(self._flow_assets())
        account = self._bank_for(frozen, halted, richest=True) if asset == "TRY" else HOT
        amount = self._sample_amount(asset)
        if account is None or account in frozen or amount is None:
            return None
        available = self._bal(account, asset)
        if amount > available:  # hot wallet running dry: pay out a partial slice
            amount = _q(available * Decimal(self.rng.randint(10, 30)) / Decimal(100), asset)
        if amount <= 0:
            return None
        self._add(account, asset, -amount)
        return self._envelope("withdrawal", now, {"account": account, "asset": asset, "amount": _s(amount)})

    # -- transfer lifecycle ------------------------------------------------------------

    def _initiate(self, now: datetime, source: str, dest: str, asset: str, amount: Decimal, purpose: str) -> EventEnvelope:
        self._xfer_n += 1
        corr = f"{self._prefix}-tx{self._xfer_n:07d}"
        expected_by = compute_expected_by(source, dest, now, self.locations)
        sla_min = self.locations.route_sla_minutes(source, dest)
        early = timedelta(minutes=sla_min * self.rng.randint(5, 60) // 100)
        complete_at = max(expected_by - early, now + timedelta(seconds=self.scenario.epoch_seconds))
        self.open_transfers[corr] = OpenTransfer(corr, source, dest, asset, amount, now, expected_by, complete_at)
        self._add(source, asset, -amount)
        return self._envelope("transfer_initiated", now, {
            "transfer_id": corr,
            "source_account": source,
            "dest_account": dest,
            "asset": asset,
            "amount": _s(amount),
            "expected_by": expected_by.isoformat(),
            "purpose": purpose,
        }, correlation_id=corr)

    def _is_blocked(self, xfer: OpenTransfer, frozen: frozenset[str], halted: bool) -> bool:
        legs = (xfer.source_account, xfer.dest_account)
        if any(leg in frozen for leg in legs):
            return True
        return halted and any(leg in self.locations.bank_accounts for leg in legs)

    def _settlements(self, now: datetime, frozen: frozenset[str], halted: bool) -> list[EventEnvelope]:
        """Settle due transfers; frozen/halted routes stay INITIATED so OVERDUE fires (FR-1.4)."""
        events = []
        for corr, xfer in list(self.open_transfers.items()):
            if xfer.complete_at > now or self._is_blocked(xfer, frozen, halted):
                continue
            del self.open_transfers[corr]
            self._add(xfer.dest_account, xfer.asset, xfer.amount)
            events.append(self._envelope("transfer_settled", now, {
                "transfer_id": corr,
                "source_account": xfer.source_account,
                "dest_account": xfer.dest_account,
                "asset": xfer.asset,
                "amount": _s(xfer.amount),
            }, correlation_id=corr))
        return events

    def _has_open(self, source: str, dest: str, asset: str) -> bool:
        return any(
            x.source_account == source and x.dest_account == dest and x.asset == asset
            for x in self.open_transfers.values()
        )

    def _rebalances(self, now: datetime, frozen: frozenset[str]) -> list[EventEnvelope]:
        """Routine tranche-limited refills/sweeps of the hot wallet plus a periodic bank sweep."""
        events = []
        for asset, target in self.hot_targets.items():
            hot = self._bal(HOT, asset)
            if hot < target * REFILL_BELOW:
                for src in _REFILL_SOURCES.get(asset, ()):
                    reserve = self.seed_balances.get((src, asset), _ZERO) * SOURCE_RESERVE_SHARE
                    spare = self._bal(src, asset) - reserve
                    if src in frozen or self._has_open(src, HOT, asset) or spare <= 0:
                        continue
                    cap = self._tranche_cap(src, HOT, asset)
                    amount = _q(min(target - hot, spare, cap or _ZERO), asset)
                    if amount > 0:
                        events.append(self._initiate(now, src, HOT, asset, amount, "rebalance_refill"))
                        break
            elif hot > target * SWEEP_ABOVE and asset in _SWEEP_DEST:
                dest = _SWEEP_DEST[asset]
                if dest not in frozen and not self._has_open(HOT, dest, asset):
                    cap = self._tranche_cap(HOT, dest, asset)
                    amount = _q(min(hot - target, cap or _ZERO), asset)
                    if amount > 0:
                        events.append(self._initiate(now, HOT, dest, asset, amount, "rebalance_sweep"))

        epoch_idx = self.scenario.offset_minutes(now) * 60 // self.scenario.epoch_seconds
        if len(self.bank_accounts) >= 2 and epoch_idx % BANK_SWEEP_EVERY_EPOCHS == 0:
            # Attempted even during a bank halt: the transfer then stalls in in_transit.
            banks = sorted(self.bank_accounts, key=lambda b: (-self._bal(b, "TRY"), b))
            src, dst = banks[0], banks[-1]
            cap = self._tranche_cap(src, dst, "TRY") or _ZERO
            amount = _q(min(BANK_SWEEP_TRY, cap, self._bal(src, "TRY")), "TRY")
            if src not in frozen and dst not in frozen and amount > 0:
                events.append(self._initiate(now, src, dst, "TRY", amount, "bank_sweep"))
        return events

    def _recoveries(self, now: datetime, frozen: frozenset[str]) -> list[EventEnvelope]:
        """Crisis: ops try to pull funds out of a frozen venue (these never settle while frozen)."""
        events = []
        epoch_idx = self.scenario.offset_minutes(now) * 60 // self.scenario.epoch_seconds
        for account in sorted(frozen):
            assets = sorted(a for (acct, a), bal in self.balances.items() if acct == account and bal > 0)
            for asset in assets:
                last = self._last_recovery_epoch.get((account, asset))
                if last is not None and epoch_idx - last < RECOVERY_RETRY_EPOCHS:
                    continue
                cap = self._tranche_cap(account, HOT, asset)
                amount = _q(min(self._bal(account, asset), cap or _ZERO), asset)
                if amount <= 0:
                    continue
                self._last_recovery_epoch[(account, asset)] = epoch_idx
                self.frozen_transfers_initiated += 1
                events.append(self._initiate(now, account, HOT, asset, amount, "frozen_recovery"))
        return events

    # -- trades ------------------------------------------------------------------------

    def _house_trade(self, now: datetime, frozen: frozenset[str]) -> EventEnvelope | None:
        bases = {a: w for a, w in self._flow_assets().items() if a not in ("USDT", "TRY")}
        if not bases:
            return None
        base = self._pick(bases)
        venue = self._pick({"internal": 70, MM_VENUES[0]: 15, MM_VENUES[1]: 15})
        quote = "TRY" if venue == "internal" and self.rng.randrange(100) < 40 else "USDT"
        side = "buy" if self.rng.randrange(2) == 0 else "sell"
        base_amount = self._sample_amount(base)
        mid = self._price_try(base) if quote == "TRY" else self._price_usdt(base)
        if base_amount is None or mid is None:
            return None
        spread_mult = _ONE
        for shock in self.scenario.active_shocks(now):
            spread_mult *= shock.liquidity_spread_multiplier
        half_spread = Decimal(self.rng.randint(5, 15)) * spread_mult / Decimal(10000)
        price = mid * (_ONE - half_spread if side == "buy" else _ONE + half_spread)
        quote_amount = _q(base_amount * price, quote)
        if quote_amount <= 0:
            return None

        if venue != "internal":
            # The venue account is house inventory parked at the MM: a house buy pays quote
            # out of it and receives base into it (mapper §2.4); fall back to internal if short.
            pay_asset, pay_amt = (quote, quote_amount) if side == "buy" else (base, base_amount)
            if venue in frozen or self._bal(venue, pay_asset) < pay_amt:
                venue = "internal"
            else:
                recv_asset, recv_amt = (base, base_amount) if side == "buy" else (quote, quote_amount)
                self._add(venue, pay_asset, -pay_amt)
                self._add(venue, recv_asset, recv_amt)
        return self._envelope("house_trade", now, {
            "venue": venue,
            "base_asset": base,
            "quote_asset": quote,
            "side": side,
            "base_amount": _s(base_amount),
            "quote_amount": _s(quote_amount),
            "price": _s(price.quantize(_PRICE_QUANTUM, rounding=ROUND_DOWN)),
        })
