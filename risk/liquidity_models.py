"""Typed Decimal-only configuration and result models for liquidity risk (FR-5.2, FR-1.4)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml

from events.envelope import parse_aware_utc, parse_decimal_str
from ledger.mapper import LocationsConfig

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIQUIDITY_CONFIG_PATH = REPO_ROOT / "config" / "liquidity.yaml"
DEFAULT_LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"

IN_TRANSIT_TIER = "in_transit"
TierMode = Literal["latency", "business_window", "settlement_days"]
_VALID_MODES: frozenset[str] = frozenset({"latency", "business_window", "settlement_days"})
Side = Literal["sell", "buy"]

ZERO = Decimal("0")
ONE = Decimal("1")


def _dec(value: Any, name: str) -> Decimal:
    return parse_decimal_str(value, name, allow_zero=True)


def _fraction(value: Any, name: str) -> Decimal:
    parsed = _dec(value, name)
    if parsed < ZERO or parsed > ONE:
        raise ValueError(f"{name} must be within [0, 1], got {parsed}")
    return parsed


def _opt_iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _opt_str(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def normalize_counterparty(ref: str | None) -> str | None:
    """Canonical counterparty key: `assets:<name>` (accepts bare `offshore_ftx`)."""
    if ref is None:
        return None
    stripped = ref.strip()
    if not stripped:
        return None
    return stripped if ":" in stripped else f"assets:{stripped}"


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TierRule:
    """Accessibility rule of one `access_tier` (see config/liquidity.yaml)."""

    tier: str
    mode: TierMode
    haircut: Decimal = ZERO
    deferred_haircut: Decimal = ZERO
    latency_minutes: int | None = None
    min_open_minutes: int | None = None
    settlement_business_days: int = 1

    def __post_init__(self) -> None:
        if self.mode not in _VALID_MODES:
            raise ValueError(f"tier {self.tier!r}: unknown mode {self.mode!r}")
        if self.tier == IN_TRANSIT_TIER:
            raise ValueError("in_transit is not configurable: it always counts 0 (FR-1.4)")
        object.__setattr__(self, "haircut", _fraction(self.haircut, f"{self.tier}.haircut"))
        object.__setattr__(
            self,
            "deferred_haircut",
            _fraction(self.deferred_haircut, f"{self.tier}.deferred_haircut"),
        )
        if self.settlement_business_days < 0:
            raise ValueError("settlement_business_days must be >= 0")

    @classmethod
    def from_dict(cls, tier: str, data: Mapping[str, Any]) -> TierRule:
        lat = data.get("latency_minutes")
        mom = data.get("min_open_minutes")
        return cls(
            tier=tier,
            mode=str(data.get("mode", "latency")),  # type: ignore[arg-type]
            haircut=_dec(data.get("haircut", "0"), f"{tier}.haircut"),
            deferred_haircut=_dec(data.get("deferred_haircut", "0"), f"{tier}.deferred"),
            latency_minutes=int(lat) if lat is not None else None,
            min_open_minutes=int(mom) if mom is not None else None,
            settlement_business_days=int(data.get("settlement_business_days", 1)),
        )


@dataclass(frozen=True)
class SyntheticDepthParams:
    """Parametric L2 depth around mid (ADR-0008). Quote notionals in the book's quote asset."""

    levels: int = 20
    half_spread_bps: Decimal = Decimal("5")
    tick_bps: Decimal = Decimal("10")
    base_depth_quote: Decimal = Decimal("100000")
    decay: Decimal = Decimal("0.85")

    def __post_init__(self) -> None:
        if self.levels < 1:
            raise ValueError("levels must be >= 1")
        for name in ("half_spread_bps", "tick_bps", "base_depth_quote", "decay"):
            object.__setattr__(self, name, _dec(getattr(self, name), name))
        if self.half_spread_bps < ZERO or self.tick_bps <= ZERO:
            raise ValueError("half_spread_bps must be >= 0 and tick_bps > 0")
        if self.base_depth_quote <= ZERO:
            raise ValueError("base_depth_quote must be > 0")
        if self.decay <= ZERO or self.decay > ONE:
            raise ValueError("decay must be within (0, 1]")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SyntheticDepthParams:
        base = cls()
        return cls(
            levels=int(data.get("levels", base.levels)),
            half_spread_bps=_dec(data.get("half_spread_bps", base.half_spread_bps), "hs"),
            tick_bps=_dec(data.get("tick_bps", base.tick_bps), "tick_bps"),
            base_depth_quote=_dec(data.get("base_depth_quote", base.base_depth_quote), "bdq"),
            decay=_dec(data.get("decay", base.decay), "decay"),
        )


@dataclass(frozen=True)
class LiquidityConfig:
    """Full liquidity configuration: LCR, tier rules, haircuts, overdue, synthetic depth."""

    alpha: Decimal = Decimal("0.20")
    horizon: timedelta = timedelta(hours=24)
    customer_liability_account: str = "liabilities:customer_pool"
    red_below: Decimal = Decimal("1.0")
    yellow_below: Decimal = Decimal("1.5")
    tiers: Mapping[str, TierRule] = field(default_factory=dict)
    asset_haircuts: Mapping[str, Decimal] = field(default_factory=dict)
    default_asset_haircut: Decimal = Decimal("0.20")
    overdue_grace: timedelta = timedelta(0)
    overdue_freezes_counterparty: bool = True
    synthetic_depth_default: SyntheticDepthParams = field(default_factory=SyntheticDepthParams)
    synthetic_depth_assets: Mapping[str, SyntheticDepthParams] = field(default_factory=dict)
    locations: LocationsConfig = field(default_factory=LocationsConfig)

    def __post_init__(self) -> None:
        alpha = _dec(self.alpha, "alpha")
        if alpha <= ZERO or alpha > ONE:
            raise ValueError(f"alpha must be within (0, 1], got {alpha}")
        object.__setattr__(self, "alpha", alpha)
        if self.horizon <= timedelta(0):
            raise ValueError("horizon must be positive")
        object.__setattr__(self, "red_below", _dec(self.red_below, "red_below"))
        object.__setattr__(self, "yellow_below", _dec(self.yellow_below, "yellow_below"))
        if self.yellow_below < self.red_below:
            raise ValueError("yellow_below must be >= red_below")
        if IN_TRANSIT_TIER in self.tiers:
            raise ValueError("in_transit is not configurable: it always counts 0 (FR-1.4)")
        object.__setattr__(self, "tiers", dict(self.tiers))
        object.__setattr__(
            self,
            "asset_haircuts",
            {
                str(k).upper(): _fraction(v, f"asset_haircuts[{k}]")
                for k, v in self.asset_haircuts.items()
            },
        )
        object.__setattr__(
            self,
            "default_asset_haircut",
            _fraction(self.default_asset_haircut, "default_asset_haircut"),
        )
        object.__setattr__(
            self,
            "synthetic_depth_assets",
            {str(k).upper(): v for k, v in self.synthetic_depth_assets.items()},
        )

    def asset_haircut(self, asset: str) -> Decimal:
        return self.asset_haircuts.get(asset.upper(), self.default_asset_haircut)

    def depth_params(self, asset: str) -> SyntheticDepthParams:
        return self.synthetic_depth_assets.get(asset.upper(), self.synthetic_depth_default)

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        locations: LocationsConfig | None = None,
    ) -> LiquidityConfig:
        lcr = data.get("lcr") or {}
        thresholds = lcr.get("thresholds") or {}
        overdue = data.get("overdue") or {}
        depth = data.get("synthetic_depth") or {}
        return cls(
            alpha=_dec(lcr.get("alpha", "0.20"), "alpha"),
            horizon=timedelta(hours=int(lcr.get("horizon_hours", 24))),
            customer_liability_account=str(
                lcr.get("customer_liability_account", "liabilities:customer_pool")
            ),
            red_below=_dec(thresholds.get("red_below", "1.0"), "red_below"),
            yellow_below=_dec(thresholds.get("yellow_below", "1.5"), "yellow_below"),
            tiers={
                str(tier): TierRule.from_dict(str(tier), rule or {})
                for tier, rule in (data.get("tiers") or {}).items()
            },
            asset_haircuts={
                str(k): _dec(v, f"asset_haircuts[{k}]")
                for k, v in (data.get("asset_haircuts") or {}).items()
            },
            default_asset_haircut=_dec(
                data.get("default_asset_haircut", "0.20"), "default_asset_haircut"
            ),
            overdue_grace=timedelta(minutes=int(overdue.get("grace_minutes", 0))),
            overdue_freezes_counterparty=bool(overdue.get("freeze_counterparty", True)),
            synthetic_depth_default=SyntheticDepthParams.from_dict(depth.get("default") or {}),
            synthetic_depth_assets={
                str(k): SyntheticDepthParams.from_dict(v or {})
                for k, v in (depth.get("assets") or {}).items()
            },
            locations=locations if locations is not None else LocationsConfig(),
        )

    @classmethod
    def from_yaml(
        cls,
        path: Path | str = DEFAULT_LIQUIDITY_CONFIG_PATH,
        *,
        locations_path: Path | str = DEFAULT_LOCATIONS_PATH,
    ) -> LiquidityConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.from_dict(data, locations=LocationsConfig.from_yaml(locations_path))


# --------------------------------------------------------------------------------------
# Internal transfers: input + derived OVERDUE / expected arrivals
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenTransfer:
    """An `internal_transfers` row that is open (not yet settled/reversed) at `as_of`."""

    correlation_id: str
    source_account_code: str
    dest_account_code: str
    in_transit_account_code: str
    counterparty_ref: str | None
    asset: str
    amount: Decimal
    initiated_at: datetime
    expected_by: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset", str(self.asset).strip().upper())
        amount = parse_decimal_str(self.amount, "amount", allow_zero=False)
        if amount <= ZERO:
            raise ValueError("amount must be > 0")
        object.__setattr__(self, "amount", amount)
        object.__setattr__(
            self, "counterparty_ref", normalize_counterparty(self.counterparty_ref)
        )
        object.__setattr__(
            self, "initiated_at", parse_aware_utc(self.initiated_at, "initiated_at")
        )
        object.__setattr__(
            self, "expected_by", parse_aware_utc(self.expected_by, "expected_by")
        )

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> OpenTransfer:
        """Build from an `internal_transfers` row mapping (column names as in 0002 migration)."""
        return cls(
            correlation_id=str(row["correlation_id"]),
            source_account_code=str(row["source_account_code"]),
            dest_account_code=str(row["dest_account_code"]),
            in_transit_account_code=str(row["in_transit_account_code"]),
            counterparty_ref=row.get("counterparty_ref"),
            asset=str(row["asset"]),
            amount=row["amount"],
            initiated_at=row["initiated_at"],
            expected_by=row["expected_by"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "correlation_id": self.correlation_id,
            "source_account_code": self.source_account_code,
            "dest_account_code": self.dest_account_code,
            "in_transit_account_code": self.in_transit_account_code,
            "counterparty_ref": self.counterparty_ref,
            "asset": self.asset,
            "amount": str(self.amount),
            "initiated_at": self.initiated_at.isoformat(),
            "expected_by": self.expected_by.isoformat(),
        }


@dataclass(frozen=True)
class OverdueTransfer:
    """Derived OVERDUE item (never persisted): `as_of > expected_by + grace`."""

    transfer: OpenTransfer
    overdue_by: timedelta
    value_try: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.transfer.to_dict(),
            "status": "OVERDUE",
            "overdue_seconds": int(self.overdue_by.total_seconds()),
            "value_try": _opt_str(self.value_try),
        }


@dataclass(frozen=True)
class ExpectedArrival:
    """Non-overdue in_transit item ("beklenen varışlar"); context only, never in the ratio."""

    transfer: OpenTransfer
    due_in: timedelta
    value_try: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.transfer.to_dict(),
            "status": "INITIATED",
            "due_in_seconds": int(self.due_in.total_seconds()),
            "value_try": _opt_str(self.value_try),
        }


@dataclass(frozen=True)
class OverdueReport:
    """Result of OVERDUE detection at `as_of`."""

    as_of: datetime
    overdue: tuple[OverdueTransfer, ...]
    expected_arrivals: tuple[ExpectedArrival, ...]
    frozen_counterparties: frozenset[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "overdue": [o.to_dict() for o in self.overdue],
            "expected_arrivals": [e.to_dict() for e in self.expected_arrivals],
            "frozen_counterparties": sorted(self.frozen_counterparties),
        }


# --------------------------------------------------------------------------------------
# LCR results
# --------------------------------------------------------------------------------------

AccessStatus = Literal[
    "reachable",       # inside horizon, tier haircut applies
    "deferred",        # bank closed now but opens inside the horizon
    "unreachable",     # not reachable within the horizon (weekend bank, T+1 too late, ...)
    "frozen",          # counterparty frozen / suspect (explicit or OVERDUE-derived)
    "in_transit",      # FR-1.4: always 0
    "unknown_tier",    # conservative 0
]


@dataclass(frozen=True)
class TierAccess:
    """Accessibility verdict of one location at `as_of`."""

    access_tier: str
    status: AccessStatus
    haircut: Decimal
    available_at: datetime | None
    reason: str

    @property
    def counts(self) -> bool:
        return self.status in ("reachable", "deferred") and self.haircut < ONE

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_tier": self.access_tier,
            "status": self.status,
            "haircut": str(self.haircut),
            "available_at": _opt_iso(self.available_at),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LocationLiquidity:
    """Per-location contribution to H."""

    account_code: str
    access_tier: str
    counterparty: str | None
    access: TierAccess
    gross_try: Decimal
    liquid_try: Decimal
    by_asset_liquid_try: Mapping[str, Decimal]

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_code": self.account_code,
            "access_tier": self.access_tier,
            "counterparty": self.counterparty,
            "access": self.access.to_dict(),
            "gross_try": str(self.gross_try),
            "liquid_try": str(self.liquid_try),
            "by_asset_liquid_try": {
                k: str(v) for k, v in sorted(self.by_asset_liquid_try.items())
            },
        }


@dataclass(frozen=True)
class TierLiquidity:
    access_tier: str
    gross_try: Decimal
    liquid_try: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_tier": self.access_tier,
            "gross_try": str(self.gross_try),
            "liquid_try": str(self.liquid_try),
        }


LcrBand = Literal["green", "yellow", "red"]


@dataclass(frozen=True)
class LcrResult:
    """Crypto LCR = H / (alpha * L) at `as_of` with full breakdown (FR-5.2, FR-1.4)."""

    as_of: datetime
    lcr: Decimal | None  # None when alpha * L == 0 (no liabilities)
    band: LcrBand
    liquid_assets_try: Decimal  # H
    customer_liabilities_try: Decimal  # L
    alpha: Decimal
    stressed_outflow_try: Decimal  # alpha * L
    horizon: timedelta
    by_location: Mapping[str, LocationLiquidity]
    by_tier: Mapping[str, TierLiquidity]
    by_asset: Mapping[str, Decimal]
    in_transit_try: Decimal
    frozen_counterparties: frozenset[str]
    overdue: tuple[OverdueTransfer, ...]
    expected_arrivals: tuple[ExpectedArrival, ...]
    stale_inputs: frozenset[str]
    partial: bool = False
    price_snapshot_as_of: datetime | None = None

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "lcr": _opt_str(self.lcr),
            "band": self.band,
            "liquid_assets_try": str(self.liquid_assets_try),
            "customer_liabilities_try": str(self.customer_liabilities_try),
            "alpha": str(self.alpha),
            "stressed_outflow_try": str(self.stressed_outflow_try),
            "horizon_seconds": int(self.horizon.total_seconds()),
            "by_location": {k: v.to_dict() for k, v in sorted(self.by_location.items())},
            "by_tier": {k: v.to_dict() for k, v in sorted(self.by_tier.items())},
            "by_asset": {k: str(v) for k, v in sorted(self.by_asset.items())},
            "in_transit_try": str(self.in_transit_try),
            "frozen_counterparties": sorted(self.frozen_counterparties),
            "overdue": [o.to_dict() for o in self.overdue],
            "expected_arrivals": [e.to_dict() for e in self.expected_arrivals],
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
            "price_snapshot_as_of": _opt_iso(self.price_snapshot_as_of),
        }


# --------------------------------------------------------------------------------------
# Slippage results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SlippageResult:
    """Outcome of walking an L2 book for a market order of `requested_qty`."""

    source: str
    asset: str
    quote_asset: str
    side: Side
    event_time: datetime
    requested_qty: Decimal
    filled_qty: Decimal
    unfilled_qty: Decimal
    notional_quote: Decimal  # sum(price * qty) of filled levels
    vwap: Decimal | None
    mid: Decimal
    best_price: Decimal | None
    worst_price: Decimal | None
    levels_consumed: int
    slippage_bps: Decimal | None  # vs mid, positive = cost to us
    cost_quote: Decimal  # |mid * filled - notional|, signed as cost (>= 0 normally)
    insufficient_depth: bool
    notional_try: Decimal | None = None
    cost_try: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "asset": self.asset,
            "quote_asset": self.quote_asset,
            "side": self.side,
            "event_time": self.event_time.isoformat(),
            "requested_qty": str(self.requested_qty),
            "filled_qty": str(self.filled_qty),
            "unfilled_qty": str(self.unfilled_qty),
            "notional_quote": str(self.notional_quote),
            "vwap": _opt_str(self.vwap),
            "mid": str(self.mid),
            "best_price": _opt_str(self.best_price),
            "worst_price": _opt_str(self.worst_price),
            "levels_consumed": self.levels_consumed,
            "slippage_bps": _opt_str(self.slippage_bps),
            "cost_quote": str(self.cost_quote),
            "insufficient_depth": self.insufficient_depth,
            "notional_try": _opt_str(self.notional_try),
            "cost_try": _opt_str(self.cost_try),
        }
