"""Event → journal entry mapping for the Week 2 ledger-writer (SYSTEM_DESIGN.md §2.4).

Translates `EventEnvelope`s from the `transfers` and `trades` streams into balanced
`JournalEntrySpec`s, a deterministic `payload_hash`, and (for transfer lifecycle events)
an `internal_transfers` state-machine operation.

Sign convention (ADR-0003): on `asset` accounts `+` is an increase; on `liability` /
`equity` accounts `-` is an increase. Every produced entry sums to zero per asset.
`float` is rejected everywhere; all amounts are `Decimal`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from events.envelope import (
    EventEnvelope,
    compute_payload_hash,
    parse_aware_utc,
    parse_decimal_str,
)
from ledger.exceptions import InvalidPostingError
from ledger.models import JournalEntrySpec, PostingSpec

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
DEFAULT_SEED_PATH = REPO_ROOT / "seed.yaml"

CUSTOMER_POOL = "liabilities:customer_pool"
HOUSE_INVENTORY = "equity:house_inventory"
IN_TRANSIT_PREFIX = "assets:in_transit:"
IN_TRANSIT_SELF = "assets:in_transit:self"
IN_TRANSIT_CATEGORY = "in_transit"
INTERNAL_VENUE = "internal"

EVENT_DEPOSIT = "deposit"
EVENT_WITHDRAWAL = "withdrawal"
EVENT_TRANSFER_INITIATED = "transfer_initiated"
EVENT_TRANSFER_SETTLED = "transfer_settled"
EVENT_TRANSFER_FAILED_REVERSAL = "transfer_failed_reversal"
EVENT_HOUSE_TRADE = "house_trade"

LEDGER_EVENT_TYPES: frozenset[str] = frozenset(
    {
        EVENT_DEPOSIT,
        EVENT_WITHDRAWAL,
        EVENT_TRANSFER_INITIATED,
        EVENT_TRANSFER_SETTLED,
        EVENT_TRANSFER_FAILED_REVERSAL,
        EVENT_HOUSE_TRADE,
    }
)

_ZERO = Decimal("0")

TransferOpKind = Literal["initiate", "settle", "fail_reverse"]


class ValidationError(InvalidPostingError):
    """Raised when an event cannot be mapped to a valid, balanced journal entry."""


# --------------------------------------------------------------------------------------
# Chart of accounts metadata
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AccountMeta:
    """In-memory chart-of-accounts row used for pre-validation and attribution."""

    id: int
    code: str
    account_type: str
    category: str
    is_counterparty: bool
    counterparty_ref: str | None = None

    @property
    def is_in_transit(self) -> bool:
        return self.category == IN_TRANSIT_CATEGORY or self.code.startswith(IN_TRANSIT_PREFIX)

    @property
    def is_physical_location(self) -> bool:
        """True for real asset locations (wallets, banks, venues), excluding in_transit."""
        return self.account_type == "asset" and not self.is_in_transit


def load_static_account_chart(
    seed_path: Path | str = DEFAULT_SEED_PATH,
    locations_path: Path | str = DEFAULT_LOCATIONS_PATH,
) -> dict[str, AccountMeta]:
    """Build a DB-less chart (ids = 0) from seed.yaml + locations.yaml (for pure mapping)."""
    seed = yaml.safe_load(Path(seed_path).read_text(encoding="utf-8"))
    locs = yaml.safe_load(Path(locations_path).read_text(encoding="utf-8"))
    chart: dict[str, AccountMeta] = {}
    for acct in seed.get("accounts", []):
        is_cp = bool(acct.get("is_counterparty", False))
        chart[acct["code"]] = AccountMeta(
            id=0,
            code=acct["code"],
            account_type=acct["account_type"],
            category=acct["category"],
            is_counterparty=is_cp,
            counterparty_ref=acct["code"] if is_cp else None,
        )
    for acct in locs.get("in_transit_accounts", []):
        chart[acct["code"]] = AccountMeta(
            id=0,
            code=acct["code"],
            account_type=acct["account_type"],
            category=acct["category"],
            is_counterparty=bool(acct.get("is_counterparty", False)),
            counterparty_ref=acct.get("counterparty_ref"),
        )
    return chart


# --------------------------------------------------------------------------------------
# Locations / SLA configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BusinessHours:
    """Turkish banking business-hours calendar (`tr_business_hours` in locations.yaml)."""

    timezone: str = "Europe/Istanbul"
    open_hour: int = 9
    open_minute: int = 0
    close_hour: int = 17
    close_minute: int = 0
    next_business_day_settle_hour: int = 9
    next_business_day_settle_minute: int = 30
    holidays: frozenset[date] = frozenset()

    def is_business_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays

    def next_business_day(self, day: date) -> date:
        candidate = day + timedelta(days=1)
        while not self.is_business_day(candidate):
            candidate += timedelta(days=1)
        return candidate


@dataclass(frozen=True)
class LocationsConfig:
    """Route SLAs and the bank calendar used to derive `expected_by` deterministically."""

    default_sla_minutes: int = 60
    route_slas_minutes: Mapping[str, int] = field(default_factory=dict)
    bank_accounts: frozenset[str] = frozenset()
    business_hours: BusinessHours = field(default_factory=BusinessHours)

    @classmethod
    def from_yaml(cls, path: Path | str = DEFAULT_LOCATIONS_PATH) -> LocationsConfig:
        data: dict[str, Any] = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LocationsConfig:
        bh_raw: Mapping[str, Any] = data.get("tr_business_hours") or {}
        holidays: set[date] = set()
        for raw in bh_raw.get("holidays") or []:
            holidays.add(raw if isinstance(raw, date) else date.fromisoformat(str(raw)))
        bh = BusinessHours(
            timezone=str(bh_raw.get("timezone", "Europe/Istanbul")),
            open_hour=int(bh_raw.get("open_hour", 9)),
            open_minute=int(bh_raw.get("open_minute", 0)),
            close_hour=int(bh_raw.get("close_hour", 17)),
            close_minute=int(bh_raw.get("close_minute", 0)),
            next_business_day_settle_hour=int(bh_raw.get("next_business_day_settle_hour", 9)),
            next_business_day_settle_minute=int(
                bh_raw.get("next_business_day_settle_minute", 30)
            ),
            holidays=frozenset(holidays),
        )
        return cls(
            default_sla_minutes=int(data.get("default_sla_minutes", 60)),
            route_slas_minutes={
                str(k): int(v) for k, v in (data.get("route_slas_minutes") or {}).items()
            },
            bank_accounts=frozenset(str(a) for a in data.get("bank_accounts") or []),
            business_hours=bh,
        )

    def route_sla_minutes(self, source_account: str, dest_account: str) -> int:
        """SLA of a route = slowest configured leg (source or dest); default if neither."""
        legs = [
            self.route_slas_minutes[acct]
            for acct in (source_account, dest_account)
            if acct in self.route_slas_minutes
        ]
        return max(legs) if legs else self.default_sla_minutes


def compute_expected_by(
    source_account: str,
    dest_account: str,
    initiated_at: datetime,
    config: LocationsConfig,
) -> datetime:
    """Deterministically derive `expected_by` (UTC) from event_time, route SLA, and calendar.

    Non-bank routes: `initiated_at + SLA`. Routes touching a bank account: inside TR
    business hours (weekday, non-holiday, `[open, close)` local time) add the SLA;
    before opening on a business day settle the same day at the settle time; otherwise
    (after close, weekend, holiday) settle on the next business day at the settle time.
    """
    initiated_utc = parse_aware_utc(initiated_at, "initiated_at")
    sla = timedelta(minutes=config.route_sla_minutes(source_account, dest_account))
    if source_account not in config.bank_accounts and dest_account not in config.bank_accounts:
        return initiated_utc + sla

    bh = config.business_hours
    tz = ZoneInfo(bh.timezone)
    local = initiated_utc.astimezone(tz)
    today = local.date()
    open_at = datetime.combine(today, time(bh.open_hour, bh.open_minute), tzinfo=tz)
    close_at = datetime.combine(today, time(bh.close_hour, bh.close_minute), tzinfo=tz)

    if bh.is_business_day(today):
        if open_at <= local < close_at:
            return initiated_utc + sla
        target_day = today if local < open_at else bh.next_business_day(today)
    else:
        target_day = bh.next_business_day(today)

    settle_local = datetime.combine(
        target_day,
        time(bh.next_business_day_settle_hour, bh.next_business_day_settle_minute),
        tzinfo=tz,
    )
    return settle_local.astimezone(timezone.utc)


# --------------------------------------------------------------------------------------
# Mapping results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TransferOp:
    """`internal_transfers` state-machine operation applied in the same DB transaction."""

    op: TransferOpKind
    correlation_id: str
    source_account: str
    dest_account: str
    in_transit_account: str
    counterparty_ref: str | None
    asset: str
    amount: Decimal
    event_time: datetime
    fee: Decimal = _ZERO
    expected_by: datetime | None = None


@dataclass
class MappedEntry:
    """A validated, balanced journal entry plus its payload hash and transfer operation."""

    envelope: EventEnvelope
    spec: JournalEntrySpec
    payload_hash: bytes
    transfer_op: TransferOp | None = None

    @property
    def idempotency_key(self) -> str:
        return self.spec.idempotency_key

    def posting_tuples(self) -> list[tuple[str, str, Decimal]]:
        return [(p.account_code, p.asset, p.amount) for p in self.spec.postings]


def entry_payload_hash(spec: JournalEntrySpec) -> bytes:
    """Deterministic SHA-256 of entry_type + canonical postings (metadata excluded)."""
    return compute_payload_hash(
        spec.entry_type,
        [(p.account_code, p.asset, p.amount) for p in spec.postings],
    )


def validate_entry_spec(spec: JournalEntrySpec, accounts: Mapping[str, AccountMeta]) -> None:
    """Application-side mirror of the deferred DB trigger plus chart-of-accounts check.

    Rules: >= 2 postings; every amount a finite non-zero `Decimal`; per-asset Σ = 0;
    every account code present in the in-memory chart of accounts.
    """
    if len(spec.postings) < 2:
        raise ValidationError(
            f"Journal entry '{spec.idempotency_key}' must have at least 2 postings"
        )
    sums: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    unknown: list[str] = []
    for posting in spec.postings:
        amount = posting.amount
        if not isinstance(amount, Decimal) or isinstance(amount, bool):
            raise ValidationError(
                f"Posting amount must be Decimal, got {type(amount).__name__}"
            )
        if not amount.is_finite() or amount == _ZERO:
            raise ValidationError(f"Posting amount must be finite and non-zero: {amount!r}")
        if posting.account_code not in accounts:
            unknown.append(posting.account_code)
        sums[posting.asset] += amount
    if unknown:
        raise ValidationError(f"Unknown account code(s): {', '.join(sorted(set(unknown)))}")
    unbalanced = {asset: total for asset, total in sums.items() if total != _ZERO}
    if unbalanced:
        details = ", ".join(f"{a}={t}" for a, t in sorted(unbalanced.items()))
        raise ValidationError(f"Journal entry '{spec.idempotency_key}' is unbalanced: {details}")


# --------------------------------------------------------------------------------------
# Mapper
# --------------------------------------------------------------------------------------


def _require_str(payload: Mapping[str, Any], name: str) -> str:
    if name not in payload:
        raise ValidationError(f"payload.{name} is required")
    value = payload[name]
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"payload.{name} must be a non-empty string")
    return value.strip()


def _require_amount(
    payload: Mapping[str, Any], name: str, *, allow_zero: bool = False
) -> Decimal:
    if name not in payload:
        raise ValidationError(f"payload.{name} is required")
    try:
        value = parse_decimal_str(payload[name], f"payload.{name}", allow_zero=allow_zero)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if value < _ZERO or (value == _ZERO and not allow_zero):
        raise ValidationError(f"payload.{name} must be positive, got {value}")
    return value


def _require_asset(payload: Mapping[str, Any], name: str = "asset") -> str:
    return _require_str(payload, name).upper()


class EventMapper:
    """Maps ledger-relevant `EventEnvelope`s to `MappedEntry` objects."""

    def __init__(
        self,
        accounts: Mapping[str, AccountMeta],
        locations: LocationsConfig | None = None,
    ) -> None:
        self.accounts = accounts
        self.locations = locations if locations is not None else LocationsConfig.from_yaml()
        self._in_transit_by_ref: dict[str, str] = {
            meta.counterparty_ref: code
            for code, meta in accounts.items()
            if meta.is_in_transit and meta.counterparty_ref
        }

    # -- account helpers -------------------------------------------------------------

    def _account(self, code: str, role: str) -> AccountMeta:
        meta = self.accounts.get(code)
        if meta is None:
            raise ValidationError(f"Unknown account code for {role}: {code!r}")
        return meta

    def _location(self, code: str, role: str) -> AccountMeta:
        meta = self._account(code, role)
        if not meta.is_physical_location:
            raise ValidationError(
                f"{role} must be a non-in_transit asset account, got {code!r}"
            )
        return meta

    def _in_transit_for(self, counterparty_code: str) -> str:
        code = self._in_transit_by_ref.get(counterparty_code)
        if code is None:
            code = IN_TRANSIT_PREFIX + counterparty_code.removeprefix("assets:")
        self._account(code, "in_transit account")
        return code

    def attribute_in_transit(
        self, source_account: str, dest_account: str
    ) -> tuple[str, str | None]:
        """Return (in_transit account code, counterparty_ref) per §2.4 attribution rule."""
        src = self._location(source_account, "source_account")
        dst = self._location(dest_account, "dest_account")
        if src.code == dst.code:
            raise ValidationError("source_account and dest_account must differ")
        if src.is_counterparty:
            # counterparty -> self and counterparty -> counterparty: risk stays at source.
            return self._in_transit_for(src.code), src.code
        if dst.is_counterparty:
            # self -> counterparty: risk moves to the destination.
            return self._in_transit_for(dst.code), dst.code
        self._account(IN_TRANSIT_SELF, "in_transit account")
        return IN_TRANSIT_SELF, None

    def _normalize_venue(self, raw: str) -> str | None:
        """Return None for the internal venue, else a validated counterparty account code."""
        if raw == INTERNAL_VENUE:
            return None
        code = raw if raw.startswith("assets:") else f"assets:{raw}"
        meta = self._location(code, "venue")
        if not meta.is_counterparty:
            raise ValidationError(f"External venue must be a counterparty account, got {code!r}")
        return code

    # -- public API ------------------------------------------------------------------

    def map(self, envelope: EventEnvelope) -> MappedEntry:
        """Map an envelope to a balanced entry; raise `ValidationError` on any problem."""
        handler = {
            EVENT_DEPOSIT: self._map_deposit,
            EVENT_WITHDRAWAL: self._map_withdrawal,
            EVENT_TRANSFER_INITIATED: self._map_transfer_initiated,
            EVENT_TRANSFER_SETTLED: self._map_transfer_settled,
            EVENT_TRANSFER_FAILED_REVERSAL: self._map_transfer_failed_reversal,
            EVENT_HOUSE_TRADE: self._map_house_trade,
        }.get(envelope.event_type)
        if handler is None:
            raise ValidationError(f"Unsupported ledger event_type: {envelope.event_type!r}")
        if not isinstance(envelope.payload, dict):
            raise ValidationError("payload must be an object")

        try:
            postings, transfer_op = handler(envelope)
            spec = JournalEntrySpec(
                idempotency_key=envelope.idempotency_key,
                entry_type=envelope.event_type,
                event_time=envelope.event_time,
                postings=postings,
                description=f"{envelope.event_type} {envelope.event_id}",
                metadata=self._metadata(envelope, transfer_op),
            )
        except ValidationError:
            raise
        except (InvalidPostingError, ValueError, TypeError) as exc:
            raise ValidationError(str(exc)) from exc

        validate_entry_spec(spec, self.accounts)
        return MappedEntry(
            envelope=envelope,
            spec=spec,
            payload_hash=entry_payload_hash(spec),
            transfer_op=transfer_op,
        )

    # -- metadata ----------------------------------------------------------------------

    @staticmethod
    def _metadata(envelope: EventEnvelope, op: TransferOp | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "event_id": envelope.event_id,
            "source": envelope.source,
            "event_type": envelope.event_type,
            "schema_version": envelope.schema_version,
            "seq": envelope.seq,
            "run_id": envelope.run_id,
        }
        if envelope.correlation_id:
            meta["correlation_id"] = envelope.correlation_id
        if op is not None:
            meta["correlation_id"] = op.correlation_id
            meta["in_transit_account"] = op.in_transit_account
            meta["counterparty_ref"] = op.counterparty_ref
            if op.expected_by is not None:
                meta["expected_by"] = op.expected_by.isoformat()
            if op.fee != _ZERO:
                meta["fee"] = str(op.fee)
        return meta

    # -- handlers ----------------------------------------------------------------------

    def _map_deposit(self, env: EventEnvelope) -> tuple[list[PostingSpec], None]:
        account = _require_str(env.payload, "account")
        self._location(account, "account")
        asset = _require_asset(env.payload)
        amount = _require_amount(env.payload, "amount")
        return [
            PostingSpec(account, asset, amount),
            PostingSpec(CUSTOMER_POOL, asset, -amount),
        ], None

    def _map_withdrawal(self, env: EventEnvelope) -> tuple[list[PostingSpec], None]:
        account = _require_str(env.payload, "account")
        self._location(account, "account")
        asset = _require_asset(env.payload)
        amount = _require_amount(env.payload, "amount")
        return [
            PostingSpec(account, asset, -amount),
            PostingSpec(CUSTOMER_POOL, asset, amount),
        ], None

    @staticmethod
    def _correlation_id(env: EventEnvelope) -> str:
        if env.correlation_id:
            return env.correlation_id
        for name in ("transfer_id", "correlation_id"):
            raw = env.payload.get(name)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        raise ValidationError(
            f"{env.event_type} requires correlation_id (envelope or payload.transfer_id)"
        )

    def _transfer_common(
        self, env: EventEnvelope
    ) -> tuple[str, str, str, str, str | None, str, Decimal]:
        corr = self._correlation_id(env)
        source = _require_str(env.payload, "source_account")
        dest = _require_str(env.payload, "dest_account")
        asset = _require_asset(env.payload)
        amount = _require_amount(env.payload, "amount")
        in_transit, ref = self.attribute_in_transit(source, dest)
        return corr, source, dest, in_transit, ref, asset, amount

    def _map_transfer_initiated(
        self, env: EventEnvelope
    ) -> tuple[list[PostingSpec], TransferOp]:
        corr, source, dest, in_transit, ref, asset, amount = self._transfer_common(env)
        raw_expected = env.payload.get("expected_by")
        if raw_expected is not None and raw_expected != "":
            try:
                expected_by = parse_aware_utc(raw_expected, "payload.expected_by")
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        else:
            expected_by = compute_expected_by(source, dest, env.event_time, self.locations)
        if expected_by < env.event_time:
            raise ValidationError("payload.expected_by must not precede event_time")
        op = TransferOp(
            op="initiate",
            correlation_id=corr,
            source_account=source,
            dest_account=dest,
            in_transit_account=in_transit,
            counterparty_ref=ref,
            asset=asset,
            amount=amount,
            event_time=env.event_time,
            expected_by=expected_by,
        )
        return [
            PostingSpec(source, asset, -amount),
            PostingSpec(in_transit, asset, amount),
        ], op

    def _map_transfer_settled(
        self, env: EventEnvelope
    ) -> tuple[list[PostingSpec], TransferOp]:
        corr, source, dest, in_transit, ref, asset, amount = self._transfer_common(env)
        fee = (
            _require_amount(env.payload, "fee", allow_zero=True)
            if env.payload.get("fee") is not None
            else _ZERO
        )
        if fee >= amount:
            raise ValidationError(f"payload.fee ({fee}) must be < amount ({amount})")
        postings = [PostingSpec(in_transit, asset, -amount)]
        if fee > _ZERO:
            postings.append(PostingSpec(dest, asset, amount - fee))
            postings.append(PostingSpec(HOUSE_INVENTORY, asset, fee))
        else:
            postings.append(PostingSpec(dest, asset, amount))
        op = TransferOp(
            op="settle",
            correlation_id=corr,
            source_account=source,
            dest_account=dest,
            in_transit_account=in_transit,
            counterparty_ref=ref,
            asset=asset,
            amount=amount,
            event_time=env.event_time,
            fee=fee,
        )
        return postings, op

    def _map_transfer_failed_reversal(
        self, env: EventEnvelope
    ) -> tuple[list[PostingSpec], TransferOp]:
        corr, source, dest, in_transit, ref, asset, amount = self._transfer_common(env)
        op = TransferOp(
            op="fail_reverse",
            correlation_id=corr,
            source_account=source,
            dest_account=dest,
            in_transit_account=in_transit,
            counterparty_ref=ref,
            asset=asset,
            amount=amount,
            event_time=env.event_time,
        )
        return [
            PostingSpec(in_transit, asset, -amount),
            PostingSpec(source, asset, amount),
        ], op

    def _map_house_trade(self, env: EventEnvelope) -> tuple[list[PostingSpec], None]:
        """House trade; `side` is from the house's perspective (§2.4 table).

        Internal venue, house buys base (customer sells): base `customer_pool +b`,
        `house_inventory -b`; quote `customer_pool -q`, `house_inventory +q`.
        External venue V, house sells base: base `V -b`, `house_inventory +b`;
        quote `V +q`, `house_inventory -q`. The opposite side mirrors the signs.
        """
        payload = env.payload
        venue = self._normalize_venue(_require_str(payload, "venue"))
        base = _require_asset(payload, "base_asset")
        quote = _require_asset(payload, "quote_asset")
        if base == quote:
            raise ValidationError("base_asset and quote_asset must differ")
        base_amount = _require_amount(payload, "base_amount")
        quote_amount = _require_amount(payload, "quote_amount")
        side = _require_str(payload, "side").lower()
        if side not in ("buy", "sell"):
            raise ValidationError(f"payload.side must be 'buy' or 'sell', got {side!r}")

        # House buying base => house equity in base grows (equity: '-' = increase).
        house_base = -base_amount if side == "buy" else base_amount
        house_quote = quote_amount if side == "buy" else -quote_amount
        counter = venue if venue is not None else CUSTOMER_POOL
        return [
            PostingSpec(counter, base, -house_base),
            PostingSpec(HOUSE_INVENTORY, base, house_base),
            PostingSpec(counter, quote, -house_quote),
            PostingSpec(HOUSE_INVENTORY, quote, house_quote),
        ], None


def map_event(
    envelope: EventEnvelope,
    accounts: Mapping[str, AccountMeta],
    locations: LocationsConfig | None = None,
) -> MappedEntry:
    """Convenience wrapper around `EventMapper(accounts, locations).map(envelope)`."""
    return EventMapper(accounts, locations).map(envelope)
