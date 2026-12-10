"""Frozen result and configuration models for DemoBorsa market risk (FR-5.1, Hafta 4).

All money values crossing the module boundary are `decimal.Decimal` (ADR-0003) and are
serialized as strings by `to_dict()`. Dimensionless statistics (volatility, correlation
inputs) are carried as quantized `Decimal` as well so that JSON output is byte-stable
across replays (NFR-3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml

from events.envelope import parse_aware_utc, parse_decimal_str

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MARKET_RISK_CONFIG_PATH = REPO_ROOT / "config" / "market_risk.yaml"

VarMethod = Literal["historical", "parametric", "parametric_ewma"]
VAR_METHODS: tuple[str, ...] = ("historical", "parametric", "parametric_ewma")
Direction = Literal["long", "short", "flat"]

MINUTES_PER_DAY = 1440


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dec_str(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketRiskConfig:
    """Calibration of the market risk engine (`config/market_risk.yaml`)."""

    confidence: Decimal = Decimal("0.99")
    horizon_days: int = 1
    sample_period_minutes: int = MINUTES_PER_DAY
    lookback_days: int = 365
    min_observations: int = 30
    ewma_lambda: Decimal = Decimal("0.94")
    annualization_days: int = 365
    history_max_age_minutes: int = 2 * MINUTES_PER_DAY
    methods: tuple[str, ...] = VAR_METHODS
    money_quantum: Decimal = Decimal("0.01")
    ratio_quantum: Decimal = Decimal("0.000000000001")

    def __post_init__(self) -> None:
        conf = parse_decimal_str(self.confidence, "confidence")
        if not Decimal("0.5") <= conf < Decimal("1"):
            raise ValueError(f"confidence must be in [0.5, 1), got {conf}")
        object.__setattr__(self, "confidence", conf)

        lam = parse_decimal_str(self.ewma_lambda, "ewma_lambda")
        if not Decimal("0") < lam < Decimal("1"):
            raise ValueError(f"ewma_lambda must be in (0, 1), got {lam}")
        object.__setattr__(self, "ewma_lambda", lam)

        for name in (
            "horizon_days",
            "sample_period_minutes",
            "lookback_days",
            "min_observations",
            "annualization_days",
            "history_max_age_minutes",
        ):
            raw = getattr(self, name)
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"{name} must be an integer, got {raw!r}")
            if raw <= 0:
                raise ValueError(f"{name} must be > 0, got {raw}")
        if self.min_observations < 2:
            raise ValueError("min_observations must be >= 2 (covariance needs two points)")
        horizon_minutes = self.horizon_days * MINUTES_PER_DAY
        if self.sample_period_minutes > horizon_minutes:
            raise ValueError(
                "sample_period_minutes cannot exceed the VaR horizon "
                f"({self.sample_period_minutes} > {horizon_minutes})"
            )
        if MINUTES_PER_DAY % self.sample_period_minutes != 0:
            raise ValueError(
                "sample_period_minutes must divide one day evenly so buckets are "
                f"UTC-aligned, got {self.sample_period_minutes}"
            )

        methods = tuple(str(m) for m in self.methods)
        unknown = [m for m in methods if m not in VAR_METHODS]
        if unknown or not methods:
            raise ValueError(f"methods must be a non-empty subset of {VAR_METHODS}, got {methods}")
        object.__setattr__(self, "methods", methods)
        object.__setattr__(
            self, "money_quantum", parse_decimal_str(self.money_quantum, "money_quantum")
        )
        object.__setattr__(
            self, "ratio_quantum", parse_decimal_str(self.ratio_quantum, "ratio_quantum")
        )

    @property
    def horizon_minutes(self) -> int:
        return self.horizon_days * MINUTES_PER_DAY

    @property
    def is_intraday_sample(self) -> bool:
        """True when returns are sampled more finely than the VaR horizon."""
        return self.sample_period_minutes < self.horizon_minutes

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> MarketRiskConfig:
        """Build config from a parsed YAML mapping; unknown keys are ignored."""
        kwargs: dict[str, Any] = {}
        for key in (
            "horizon_days",
            "sample_period_minutes",
            "lookback_days",
            "min_observations",
            "annualization_days",
            "history_max_age_minutes",
        ):
            if key in raw:
                kwargs[key] = int(raw[key])
        for key in ("confidence", "ewma_lambda", "money_quantum", "ratio_quantum"):
            if key in raw:
                value = raw[key]
                # Unquoted YAML numbers arrive as float; use their shortest repr so
                # `0.99` becomes Decimal("0.99") and never a binary approximation.
                kwargs[key] = repr(value) if isinstance(value, float) else value
        if "methods" in raw:
            kwargs["methods"] = tuple(raw["methods"])
        return cls(**kwargs)

    @classmethod
    def from_yaml(
        cls,
        path: Path | str = DEFAULT_MARKET_RISK_CONFIG_PATH,
        *,
        profile: str | None = None,
    ) -> MarketRiskConfig:
        """Load YAML; `profile` overlays `profiles.<profile>` keys on the base settings."""
        data = dict(yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})
        profiles = data.pop("profiles", None) or {}
        if profile is not None:
            if profile not in profiles:
                raise ValueError(f"unknown market risk profile {profile!r}")
            data.update(profiles[profile] or {})
        return cls.from_mapping(data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "confidence": str(self.confidence),
            "horizon_days": self.horizon_days,
            "sample_period_minutes": self.sample_period_minutes,
            "lookback_days": self.lookback_days,
            "min_observations": self.min_observations,
            "ewma_lambda": str(self.ewma_lambda),
            "annualization_days": self.annualization_days,
            "history_max_age_minutes": self.history_max_age_minutes,
            "methods": list(self.methods),
        }


# ---------------------------------------------------------------------------
# Net open position
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NetOpenPosition:
    """House (`equity:house_inventory`) net open position in one asset."""

    asset: str
    qty: Decimal
    price_try: Decimal
    exposure_try: Decimal
    stale: bool = False
    stale_inputs: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset", str(self.asset).strip().upper())
        for name in ("qty", "price_try", "exposure_try"):
            object.__setattr__(
                self, name, parse_decimal_str(getattr(self, name), name, allow_zero=True)
            )
        object.__setattr__(self, "stale_inputs", frozenset(self.stale_inputs))

    @property
    def direction(self) -> Direction:
        if self.qty > 0:
            return "long"
        if self.qty < 0:
            return "short"
        return "flat"

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "qty": str(self.qty),
            "price_try": str(self.price_try),
            "exposure_try": str(self.exposure_try),
            "direction": self.direction,
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
        }


@dataclass(frozen=True)
class NetOpenPositionReport:
    """Per-asset and portfolio-level house net open position at `as_of`.

    `positions` excludes the base currency (TRY): a TRY balance has no market risk in
    TRY terms and is reported separately as `base_currency_try`.
    """

    as_of: datetime
    ledger_watermark: datetime | None
    max_entry_id: int
    positions: dict[str, NetOpenPosition]
    base_currency_try: Decimal
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "as_of", parse_aware_utc(self.as_of, "as_of"))
        if self.ledger_watermark is not None:
            object.__setattr__(
                self,
                "ledger_watermark",
                parse_aware_utc(self.ledger_watermark, "ledger_watermark"),
            )
        object.__setattr__(
            self, "positions", {k: self.positions[k] for k in sorted(self.positions)}
        )
        object.__setattr__(
            self,
            "base_currency_try",
            parse_decimal_str(self.base_currency_try, "base_currency_try", allow_zero=True),
        )
        object.__setattr__(self, "stale_inputs", frozenset(self.stale_inputs))

    @property
    def net_exposure_try(self) -> Decimal:
        """Signed sum of non-TRY exposures (long minus short)."""
        return sum((p.exposure_try for p in self.positions.values()), Decimal("0"))

    @property
    def gross_long_try(self) -> Decimal:
        return sum(
            (p.exposure_try for p in self.positions.values() if p.exposure_try > 0),
            Decimal("0"),
        )

    @property
    def gross_short_try(self) -> Decimal:
        """Absolute size of short exposures (non-negative)."""
        return -sum(
            (p.exposure_try for p in self.positions.values() if p.exposure_try < 0),
            Decimal("0"),
        )

    @property
    def gross_exposure_try(self) -> Decimal:
        return self.gross_long_try + self.gross_short_try

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "ledger_watermark": _iso(self.ledger_watermark),
            "max_entry_id": self.max_entry_id,
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "net_exposure_try": str(self.net_exposure_try),
            "gross_long_try": str(self.gross_long_try),
            "gross_short_try": str(self.gross_short_try),
            "gross_exposure_try": str(self.gross_exposure_try),
            "base_currency_try": str(self.base_currency_try),
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
        }


# ---------------------------------------------------------------------------
# Volatility / VaR results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EwmaVolatility:
    """RiskMetrics EWMA volatility of one asset's TRY log returns."""

    asset: str
    as_of: datetime
    ewma_lambda: Decimal
    observations: int
    sample_period_minutes: int
    volatility_per_period: Decimal | None
    volatility_horizon: Decimal | None
    volatility_annualized: Decimal | None
    last_return_time: datetime | None = None
    insufficient_data: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "as_of": self.as_of.isoformat(),
            "ewma_lambda": str(self.ewma_lambda),
            "observations": self.observations,
            "sample_period_minutes": self.sample_period_minutes,
            "volatility_per_period": _dec_str(self.volatility_per_period),
            "volatility_horizon": _dec_str(self.volatility_horizon),
            "volatility_annualized": _dec_str(self.volatility_annualized),
            "last_return_time": _iso(self.last_return_time),
            "insufficient_data": self.insufficient_data,
        }


@dataclass(frozen=True)
class VarResult:
    """One VaR / ES estimate of the house net open position P&L (losses positive)."""

    method: str
    as_of: datetime
    confidence: Decimal
    horizon_days: int
    var_try: Decimal | None
    es_try: Decimal | None
    observations: int
    sample_period_minutes: int
    time_scaling_factor: Decimal
    exposure_try: Decimal
    insufficient_data: bool = False
    zero_position: bool = False
    missing_history: tuple[str, ...] = ()
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False
    window_start: datetime | None = None
    window_end: datetime | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stale_inputs", frozenset(self.stale_inputs))
        object.__setattr__(self, "missing_history", tuple(sorted(self.missing_history)))
        object.__setattr__(self, "details", dict(self.details))

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "as_of": self.as_of.isoformat(),
            "confidence": str(self.confidence),
            "horizon_days": self.horizon_days,
            "var_try": _dec_str(self.var_try),
            "es_try": _dec_str(self.es_try),
            "observations": self.observations,
            "sample_period_minutes": self.sample_period_minutes,
            "time_scaling_factor": str(self.time_scaling_factor),
            "exposure_try": str(self.exposure_try),
            "insufficient_data": self.insufficient_data,
            "zero_position": self.zero_position,
            "missing_history": list(self.missing_history),
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
            "window_start": _iso(self.window_start),
            "window_end": _iso(self.window_end),
            "details": {k: self.details[k] for k in sorted(self.details)},
        }


@dataclass(frozen=True)
class MarketRiskReport:
    """Hourly batch output of the market risk module (FR-5.1)."""

    as_of: datetime
    net_open_positions: NetOpenPositionReport
    var: dict[str, VarResult]
    ewma_volatility: dict[str, EwmaVolatility]
    config: MarketRiskConfig
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "stale_inputs", frozenset(self.stale_inputs))

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "net_open_positions": self.net_open_positions.to_dict(),
            "var": {m: self.var[m].to_dict() for m in self.var},
            "ewma_volatility": {
                a: self.ewma_volatility[a].to_dict() for a in sorted(self.ewma_volatility)
            },
            "config": self.config.to_dict(),
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
        }
