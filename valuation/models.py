"""Typed Decimal-only domain models for DemoBorsa Mark-to-Market valuation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from events.envelope import parse_aware_utc, parse_decimal_str

AccountType = Literal["asset", "liability", "equity"]
_VALID_ACCOUNT_TYPES: frozenset[str] = frozenset({"asset", "liability", "equity"})


def _require_non_empty(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _parse_positive_decimal(value: Any, field_name: str) -> Decimal:
    parsed = parse_decimal_str(value, field_name, allow_zero=False)
    if parsed <= Decimal("0"):
        raise ValueError(f"{field_name} must be > 0, got {parsed}")
    return parsed


@dataclass(frozen=True)
class AccountMeta:
    """Chart-of-accounts metadata loaded from PostgreSQL `accounts`."""

    code: str
    name: str
    account_type: AccountType
    category: str
    access_tier: str
    is_counterparty: bool
    counterparty_ref: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _require_non_empty(self.code, "code"))
        object.__setattr__(self, "name", _require_non_empty(self.name, "name"))
        if self.account_type not in _VALID_ACCOUNT_TYPES:
            raise ValueError(
                f"account_type must be one of {sorted(_VALID_ACCOUNT_TYPES)}, "
                f"got {self.account_type!r}"
            )
        object.__setattr__(self, "category", _require_non_empty(self.category, "category"))
        object.__setattr__(
            self, "access_tier", _require_non_empty(self.access_tier, "access_tier")
        )
        if not isinstance(self.is_counterparty, bool):
            raise ValueError("is_counterparty must be a boolean")
        if self.counterparty_ref is not None:
            stripped = self.counterparty_ref.strip()
            object.__setattr__(self, "counterparty_ref", stripped if stripped else None)


@dataclass(frozen=True)
class PricePoint:
    """Immutable market price observation tracked by the valuation engine."""

    asset: str
    quote_asset: str
    price: Decimal
    event_time: datetime
    seq: int = 0
    source: str = "ingest"
    is_derived: bool = False
    rejected_sources: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "asset", _require_non_empty(self.asset, "asset").upper()
        )
        object.__setattr__(
            self,
            "quote_asset",
            _require_non_empty(self.quote_asset, "quote_asset").upper(),
        )
        object.__setattr__(self, "price", _parse_positive_decimal(self.price, "price"))
        object.__setattr__(
            self, "event_time", parse_aware_utc(self.event_time, "event_time")
        )
        if isinstance(self.seq, bool):
            raise ValueError("seq cannot be a boolean")
        object.__setattr__(self, "seq", int(self.seq))
        object.__setattr__(self, "source", _require_non_empty(self.source, "source"))
        if not isinstance(self.is_derived, bool):
            raise ValueError("is_derived must be a boolean")
        object.__setattr__(self, "rejected_sources", list(self.rejected_sources))
        object.__setattr__(self, "metadata", dict(self.metadata))

    @property
    def pair(self) -> str:
        """Canonical pair identifier such as `BTC/USDT` or `USDT/TRY`."""
        return f"{self.asset}/{self.quote_asset}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dictionary with string Decimal prices."""
        return {
            "asset": self.asset,
            "quote_asset": self.quote_asset,
            "price": str(self.price),
            "event_time": self.event_time.isoformat(),
            "seq": self.seq,
            "source": self.source,
            "is_derived": self.is_derived,
            "rejected_sources": list(self.rejected_sources),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class AccountBalanceState:
    """In-memory account-asset balance state synchronized with the double-entry ledger."""

    account_code: str
    account_name: str
    account_type: AccountType
    category: str
    access_tier: str
    is_counterparty: bool
    counterparty_ref: str | None
    asset: str
    signed_balance: Decimal
    normal_balance: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "account_code", _require_non_empty(self.account_code, "account_code")
        )
        object.__setattr__(
            self, "account_name", _require_non_empty(self.account_name, "account_name")
        )
        if self.account_type not in _VALID_ACCOUNT_TYPES:
            raise ValueError(
                f"account_type must be one of {sorted(_VALID_ACCOUNT_TYPES)}, "
                f"got {self.account_type!r}"
            )
        object.__setattr__(self, "category", _require_non_empty(self.category, "category"))
        object.__setattr__(
            self, "access_tier", _require_non_empty(self.access_tier, "access_tier")
        )
        if not isinstance(self.is_counterparty, bool):
            raise ValueError("is_counterparty must be a boolean")
        if self.counterparty_ref is not None:
            stripped = self.counterparty_ref.strip()
            object.__setattr__(self, "counterparty_ref", stripped if stripped else None)
        object.__setattr__(
            self, "asset", _require_non_empty(self.asset, "asset").upper()
        )
        object.__setattr__(
            self,
            "signed_balance",
            parse_decimal_str(self.signed_balance, "signed_balance", allow_zero=True),
        )
        object.__setattr__(
            self,
            "normal_balance",
            parse_decimal_str(self.normal_balance, "normal_balance", allow_zero=True),
        )


@dataclass(frozen=True)
class AssetValuation:
    """Per-asset native unit and TRY mark-to-market breakdown."""

    asset: str
    price_try: Decimal
    assets_qty: Decimal
    assets_try: Decimal
    liabilities_qty: Decimal
    liabilities_try: Decimal
    house_equity_qty: Decimal
    house_equity_try: Decimal
    net_open_position_qty: Decimal
    net_open_position_try: Decimal
    stale: bool = False
    stale_inputs: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "asset", _require_non_empty(self.asset, "asset").upper()
        )
        for fld in (
            "price_try",
            "assets_qty",
            "assets_try",
            "liabilities_qty",
            "liabilities_try",
            "house_equity_qty",
            "house_equity_try",
            "net_open_position_qty",
            "net_open_position_try",
        ):
            object.__setattr__(
                self,
                fld,
                parse_decimal_str(getattr(self, fld), fld, allow_zero=True),
            )
        if not isinstance(self.stale, bool):
            raise ValueError("stale must be a boolean")
        object.__setattr__(self, "stale_inputs", set(self.stale_inputs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "price_try": str(self.price_try),
            "assets_qty": str(self.assets_qty),
            "assets_try": str(self.assets_try),
            "liabilities_qty": str(self.liabilities_qty),
            "liabilities_try": str(self.liabilities_try),
            "house_equity_qty": str(self.house_equity_qty),
            "house_equity_try": str(self.house_equity_try),
            "net_open_position_qty": str(self.net_open_position_qty),
            "net_open_position_try": str(self.net_open_position_try),
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
        }


@dataclass(frozen=True)
class ValuationSnapshot:
    """Point-in-time TRY mark-to-market balance sheet snapshot."""

    as_of: datetime
    ledger_watermark: datetime | None
    max_entry_id: int
    total_assets_try: Decimal
    customer_liabilities_try: Decimal
    house_equity_try: Decimal
    by_location: dict[str, Decimal]
    by_asset: dict[str, AssetValuation]
    by_counterparty: dict[str, Decimal]
    stale_inputs: set[str] = field(default_factory=set)
    prices_used: dict[str, PricePoint] = field(default_factory=dict)
    partial: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", parse_aware_utc(self.as_of, "as_of"))
        if self.ledger_watermark is not None:
            object.__setattr__(
                self,
                "ledger_watermark",
                parse_aware_utc(self.ledger_watermark, "ledger_watermark"),
            )
        if isinstance(self.max_entry_id, bool):
            raise ValueError("max_entry_id cannot be a boolean")
        object.__setattr__(self, "max_entry_id", int(self.max_entry_id))

        for fld in (
            "total_assets_try",
            "customer_liabilities_try",
            "house_equity_try",
        ):
            object.__setattr__(
                self,
                fld,
                parse_decimal_str(getattr(self, fld), fld, allow_zero=True),
            )

        object.__setattr__(
            self,
            "by_location",
            {
                k: parse_decimal_str(v, f"by_location[{k}]", allow_zero=True)
                for k, v in self.by_location.items()
            },
        )
        object.__setattr__(
            self,
            "by_counterparty",
            {
                k: parse_decimal_str(v, f"by_counterparty[{k}]", allow_zero=True)
                for k, v in self.by_counterparty.items()
            },
        )
        object.__setattr__(self, "by_asset", dict(self.by_asset))
        object.__setattr__(self, "stale_inputs", set(self.stale_inputs))
        object.__setattr__(self, "prices_used", dict(self.prices_used))
        if not isinstance(self.partial, bool):
            raise ValueError("partial must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot into JSON-compatible dict with Decimal strings."""
        return {
            "as_of": self.as_of.isoformat(),
            "ledger_watermark": (
                self.ledger_watermark.isoformat()
                if self.ledger_watermark is not None
                else None
            ),
            "max_entry_id": self.max_entry_id,
            "total_assets_try": str(self.total_assets_try),
            "customer_liabilities_try": str(self.customer_liabilities_try),
            "house_equity_try": str(self.house_equity_try),
            "by_location": {k: str(v) for k, v in sorted(self.by_location.items())},
            "by_asset": {k: v.to_dict() for k, v in sorted(self.by_asset.items())},
            "by_counterparty": {
                k: str(v) for k, v in sorted(self.by_counterparty.items())
            },
            "stale_inputs": sorted(self.stale_inputs),
            "prices_used": {
                k: v.to_dict() for k, v in sorted(self.prices_used.items())
            },
            "partial": self.partial,
        }
