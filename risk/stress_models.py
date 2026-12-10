"""Typed Decimal-only configuration and result models for the stress engine (FR-5.4, FR-5.5).

Configuration lives in `config/stress_scenarios.yaml` (NFR-13: a new scenario is a YAML
change only). All money is `Decimal` (ADR-0003); ratios and shocks are decimal strings in
YAML. See `docs/decisions/0006-stres-altinda-korelasyon.md` for the design rationale.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import yaml

from events.envelope import parse_decimal_str
from risk.liquidity_models import normalize_counterparty

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STRESS_CONFIG_PATH = REPO_ROOT / "config" / "stress_scenarios.yaml"

ZERO = Decimal("0")
ONE = Decimal("1")
MONEY_QUANT = Decimal("0.01")
RATIO_QUANT = Decimal("0.00000001")
PRICE_QUANT = Decimal("0.00000001")

SignalKind = Literal["token_drop", "frozen"]
_VALID_SIGNALS: frozenset[str] = frozenset({"token_drop", "frozen"})


def _dec(value: Any, name: str) -> Decimal:
    return parse_decimal_str(value, name, allow_zero=True)


def _fraction(value: Any, name: str) -> Decimal:
    parsed = _dec(value, name)
    if parsed < ZERO or parsed > ONE:
        raise ValueError(f"{name} must be within [0, 1], got {parsed}")
    return parsed


def _shock(value: Any, name: str) -> Decimal:
    parsed = _dec(value, name)
    if parsed <= -ONE:
        raise ValueError(f"{name} must be > -1 (price cannot reach zero), got {parsed}")
    return parsed


def _positive(value: Any, name: str) -> Decimal:
    parsed = _dec(value, name)
    if parsed <= ZERO:
        raise ValueError(f"{name} must be > 0, got {parsed}")
    return parsed


def _s(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def money(value: Decimal) -> Decimal:
    """Quantize a TRY amount for reporting (banker's rounding, 0.01 TRY; no `-0.00`)."""
    return value.quantize(MONEY_QUANT) + ZERO


def ratio(value: Decimal) -> Decimal:
    return value.quantize(RATIO_QUANT) + ZERO


def ratio_str(value: Decimal | None) -> str | None:
    """Ratio as a plain decimal string with 8 places (never exponent notation)."""
    return format(ratio(value), "f") if value is not None else None


# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class StressScenario:
    """One named stress scenario applied to the *current* balance sheet.

    * `price_shocks`: relative change of the ``ASSET/USDT`` price (``-0.30`` = -30 %).
    * `default_crypto_shock`: shock for every crypto asset without an explicit one
      (also used, volatility-scaled, for a what-if listed asset).
    * `depegs`: absolute stressed ``ASSET/USDT`` price of a stablecoin (``USDC: 0.87``).
    * `usdt_try_shock`: relative change of ``USDT/TRY``; moves every non-TRY asset (the
      TRY price is always ``ASSET/USDT × USDT/TRY``, SYSTEM_DESIGN §2.6).
    * `counterparty_defaults`: counterparty -> recovery rate in [0, 1]; the loss is
      ``(1 - recovery) ×`` stressed value of every asset balance attributed to that
      counterparty, including its `in_transit` accounts (§2.4 attribution).
    * `unreachable_tiers`: access tiers unreachable for the LCR horizon (bank holiday /
      transfer halt) — liquidity only, never solvency.
    * `withdrawal_multiplier`: multiplies LCR ``alpha`` (capped at 1).
    * `liquidity_multiplier` / `spread_multiplier`: synthetic depth (ADR-0008) used for the
      liquidation cost of the house net position.
    * `rho`: correlation of the crypto price-shock legs. ``1`` (`stressed`, ADR-0006
      default) = all shocks hit simultaneously (full revaluation); ``0`` (`independent`) =
      square-root-of-sum-of-squares aggregation.
    * `weight`: plausibility in [0, 1]; the early-warning loss is ``weight × loss``.
      Counterparty-stress signals can raise it (and lower recovery) dynamically.
    """

    name: str
    description: str = ""
    weight: Decimal = ONE
    price_shocks: Mapping[str, Decimal] = field(default_factory=dict)
    default_crypto_shock: Decimal | None = None
    depegs: Mapping[str, Decimal] = field(default_factory=dict)
    usdt_try_shock: Decimal = ZERO
    counterparty_defaults: Mapping[str, Decimal] = field(default_factory=dict)
    unreachable_tiers: tuple[str, ...] = ()
    withdrawal_multiplier: Decimal = ONE
    liquidity_multiplier: Decimal = ONE
    spread_multiplier: Decimal | None = None
    rho: Decimal = ONE
    include_liquidation_cost: bool = False
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        name = str(self.name).strip()
        if not name:
            raise ValueError("scenario name must be non-empty")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "weight", _fraction(self.weight, f"{name}.weight"))
        object.__setattr__(
            self,
            "price_shocks",
            {
                str(k).strip().upper(): _shock(v, f"{name}.price_shocks[{k}]")
                for k, v in sorted(self.price_shocks.items())
            },
        )
        if "TRY" in self.price_shocks or "USDT" in self.price_shocks:
            raise ValueError(f"{name}: shock USDT via usdt_try_shock; TRY is the base currency")
        if self.default_crypto_shock is not None:
            object.__setattr__(
                self,
                "default_crypto_shock",
                _shock(self.default_crypto_shock, f"{name}.default_crypto_shock"),
            )
        depegs = {
            str(k).strip().upper(): _positive(v, f"{name}.depegs[{k}]")
            for k, v in sorted(self.depegs.items())
        }
        if "USDT" in depegs or "TRY" in depegs:
            raise ValueError(f"{name}: USDT is the numeraire; use usdt_try_shock instead")
        overlap = set(depegs) & set(self.price_shocks)
        if overlap:
            raise ValueError(f"{name}: assets both depegged and shocked: {sorted(overlap)}")
        object.__setattr__(self, "depegs", depegs)
        object.__setattr__(
            self, "usdt_try_shock", _shock(self.usdt_try_shock, f"{name}.usdt_try_shock")
        )
        defaults: dict[str, Decimal] = {}
        for k, v in sorted(self.counterparty_defaults.items()):
            cp = normalize_counterparty(str(k))
            if cp is None:
                raise ValueError(f"{name}: empty counterparty in counterparty_defaults")
            defaults[cp] = _fraction(v, f"{name}.counterparty_defaults[{k}]")
        object.__setattr__(self, "counterparty_defaults", defaults)
        object.__setattr__(
            self, "unreachable_tiers", tuple(sorted({str(t) for t in self.unreachable_tiers}))
        )
        object.__setattr__(
            self,
            "withdrawal_multiplier",
            _positive(self.withdrawal_multiplier, f"{name}.withdrawal_multiplier"),
        )
        object.__setattr__(
            self,
            "liquidity_multiplier",
            _positive(self.liquidity_multiplier, f"{name}.liquidity_multiplier"),
        )
        if self.spread_multiplier is not None:
            object.__setattr__(
                self,
                "spread_multiplier",
                _positive(self.spread_multiplier, f"{name}.spread_multiplier"),
            )
        object.__setattr__(self, "rho", _fraction(self.rho, f"{name}.rho"))
        if not isinstance(self.include_liquidation_cost, bool):
            raise ValueError(f"{name}.include_liquidation_cost must be a boolean")
        object.__setattr__(self, "tags", tuple(str(t) for t in self.tags))

    @property
    def correlation_mode(self) -> str:
        if self.rho == ONE:
            return "stressed"
        if self.rho == ZERO:
            return "independent"
        return "custom"

    @classmethod
    def from_dict(
        cls, name: str, data: Mapping[str, Any], defaults: Mapping[str, Any] | None = None
    ) -> StressScenario:
        merged: dict[str, Any] = dict(defaults or {})
        merged.update(data or {})
        corr = merged.get("correlation", "stressed")
        if "rho" in merged:
            rho = _dec(merged["rho"], f"{name}.rho")
        elif corr == "stressed":
            rho = ONE
        elif corr == "independent":
            rho = ZERO
        else:
            raise ValueError(f"{name}: correlation must be 'stressed' or 'independent'")
        dcs = merged.get("default_crypto_shock")
        sm = merged.get("spread_multiplier")
        return cls(
            name=name,
            description=str(merged.get("description", "")),
            weight=_dec(merged.get("weight", "1"), f"{name}.weight"),
            price_shocks=dict(merged.get("price_shocks") or {}),
            default_crypto_shock=_dec(dcs, f"{name}.dcs") if dcs is not None else None,
            depegs=dict(merged.get("depegs") or {}),
            usdt_try_shock=_dec(merged.get("usdt_try_shock", "0"), f"{name}.usdt_try_shock"),
            counterparty_defaults=dict(merged.get("counterparty_defaults") or {}),
            unreachable_tiers=tuple(merged.get("unreachable_tiers") or ()),
            withdrawal_multiplier=_dec(merged.get("withdrawal_multiplier", "1"), "wm"),
            liquidity_multiplier=_dec(merged.get("liquidity_multiplier", "1"), "lm"),
            spread_multiplier=_dec(sm, f"{name}.spread_multiplier") if sm is not None else None,
            rho=rho,
            include_liquidation_cost=bool(merged.get("include_liquidation_cost", False)),
            tags=tuple(merged.get("tags") or ()),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "weight": str(self.weight),
            "price_shocks": {k: str(v) for k, v in sorted(self.price_shocks.items())},
            "default_crypto_shock": _s(self.default_crypto_shock),
            "depegs": {k: str(v) for k, v in sorted(self.depegs.items())},
            "usdt_try_shock": str(self.usdt_try_shock),
            "counterparty_defaults": {
                k: str(v) for k, v in sorted(self.counterparty_defaults.items())
            },
            "unreachable_tiers": list(self.unreachable_tiers),
            "withdrawal_multiplier": str(self.withdrawal_multiplier),
            "liquidity_multiplier": str(self.liquidity_multiplier),
            "spread_multiplier": _s(self.spread_multiplier),
            "rho": str(self.rho),
            "correlation_mode": self.correlation_mode,
            "include_liquidation_cost": self.include_liquidation_cost,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class SignalRule:
    """One escalation step of a counterparty-stress signal.

    * ``token_drop``: fires when the native token's ``ASSET/USDT`` price is more than
      `threshold` below `reference_price_usdt` (e.g. FTT -30 %).
    * ``frozen``: fires when the counterparty is frozen (static flag, scenario replay) or
      owns an OVERDUE transfer at `as_of` (SYSTEM_DESIGN Akış C step 3).

    When it fires, the target scenarios' weight becomes ``max(weight, rule.weight)`` and,
    if given, the recovery rate becomes ``min(recovery, rule.recovery_rate)``.
    """

    when: SignalKind
    weight: Decimal | None = None
    recovery_rate: Decimal | None = None
    threshold: Decimal | None = None

    def __post_init__(self) -> None:
        if self.when not in _VALID_SIGNALS:
            raise ValueError(f"signal rule `when` must be one of {sorted(_VALID_SIGNALS)}")
        if self.weight is not None:
            object.__setattr__(self, "weight", _fraction(self.weight, "rule.weight"))
        if self.recovery_rate is not None:
            object.__setattr__(
                self, "recovery_rate", _fraction(self.recovery_rate, "rule.recovery_rate")
            )
        if self.when == "token_drop":
            if self.threshold is None:
                raise ValueError("token_drop rule needs a threshold")
            object.__setattr__(self, "threshold", _fraction(self.threshold, "rule.threshold"))
        if self.weight is None and self.recovery_rate is None:
            raise ValueError("signal rule must set weight and/or recovery_rate")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SignalRule:
        w, r, t = data.get("weight"), data.get("recovery_rate"), data.get("threshold")
        return cls(
            when=str(data.get("when", "")),  # type: ignore[arg-type]
            weight=_dec(w, "weight") if w is not None else None,
            recovery_rate=_dec(r, "recovery_rate") if r is not None else None,
            threshold=_dec(t, "threshold") if t is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "when": self.when,
            "threshold": _s(self.threshold),
            "weight": _s(self.weight),
            "recovery_rate": _s(self.recovery_rate),
        }


@dataclass(frozen=True)
class CounterpartySignal:
    """Dynamic counterparty-stress rule (RFC §1 design note, Akış C step 3)."""

    counterparty: str
    scenarios: tuple[str, ...]
    rules: tuple[SignalRule, ...]
    native_token: str | None = None
    reference_price_usdt: Decimal | None = None

    def __post_init__(self) -> None:
        cp = normalize_counterparty(self.counterparty)
        if cp is None:
            raise ValueError("counterparty signal needs a counterparty")
        object.__setattr__(self, "counterparty", cp)
        object.__setattr__(self, "scenarios", tuple(self.scenarios))
        object.__setattr__(self, "rules", tuple(self.rules))
        if self.native_token is not None:
            object.__setattr__(self, "native_token", self.native_token.strip().upper())
        if self.reference_price_usdt is not None:
            object.__setattr__(
                self,
                "reference_price_usdt",
                _positive(self.reference_price_usdt, "reference_price_usdt"),
            )
        if any(r.when == "token_drop" for r in self.rules) and (
            self.native_token is None or self.reference_price_usdt is None
        ):
            raise ValueError(
                f"{cp}: token_drop rules need native_token and reference_price_usdt"
            )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CounterpartySignal:
        ref = data.get("reference_price_usdt")
        tok = data.get("native_token")
        return cls(
            counterparty=str(data.get("counterparty", "")),
            scenarios=tuple(str(s) for s in data.get("scenarios") or ()),
            rules=tuple(SignalRule.from_dict(r) for r in data.get("rules") or ()),
            native_token=str(tok) if tok is not None else None,
            reference_price_usdt=_dec(ref, "reference_price_usdt") if ref is not None else None,
        )


@dataclass(frozen=True)
class WhatIfDefaults:
    """`what_if` section: how a listed asset is shocked and its counterparty stressed."""

    reference_daily_volatility: Decimal = Decimal("0.04")
    max_shock: Decimal = Decimal("-0.95")
    new_counterparty_default_weight: Decimal = Decimal("0.10")
    new_counterparty_recovery_rate: Decimal = ZERO

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "reference_daily_volatility",
            _positive(self.reference_daily_volatility, "reference_daily_volatility"),
        )
        object.__setattr__(self, "max_shock", _shock(self.max_shock, "max_shock"))
        object.__setattr__(
            self,
            "new_counterparty_default_weight",
            _fraction(self.new_counterparty_default_weight, "new_cp_weight"),
        )
        object.__setattr__(
            self,
            "new_counterparty_recovery_rate",
            _fraction(self.new_counterparty_recovery_rate, "new_cp_recovery"),
        )


@dataclass(frozen=True)
class StressConfig:
    """Full `config/stress_scenarios.yaml`."""

    scenarios: tuple[StressScenario, ...]
    signals: tuple[CounterpartySignal, ...] = ()
    stablecoins: frozenset[str] = frozenset({"USDT", "USDC"})
    base_currency: str = "TRY"
    what_if: WhatIfDefaults = field(default_factory=WhatIfDefaults)
    version: str = "1.0"

    def __post_init__(self) -> None:
        names = [s.name for s in self.scenarios]
        if len(names) != len(set(names)):
            raise ValueError("duplicate stress scenario names")
        if not names:
            raise ValueError("at least one stress scenario is required")
        object.__setattr__(self, "scenarios", tuple(self.scenarios))
        object.__setattr__(self, "signals", tuple(self.signals))
        object.__setattr__(self, "stablecoins", frozenset(s.upper() for s in self.stablecoins))
        known = set(names)
        for sig in self.signals:
            missing = set(sig.scenarios) - known
            if missing:
                raise ValueError(f"signal {sig.counterparty}: unknown scenarios {sorted(missing)}")

    def scenario(self, name: str) -> StressScenario:
        for s in self.scenarios:
            if s.name == name:
                return s
        raise KeyError(name)

    def is_crypto(self, asset: str) -> bool:
        a = asset.upper()
        return a != self.base_currency and a not in self.stablecoins

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StressConfig:
        defaults = data.get("defaults") or {}
        raw = data.get("scenarios") or {}
        if isinstance(raw, Mapping):
            items: Sequence[tuple[str, Mapping[str, Any]]] = [
                (str(k), v or {}) for k, v in raw.items()
            ]
        else:
            items = [(str(v["name"]), v) for v in raw]
        scenarios = tuple(StressScenario.from_dict(n, d, defaults) for n, d in items)
        wi = data.get("what_if") or {}
        base_wi = WhatIfDefaults()
        return cls(
            scenarios=scenarios,
            signals=tuple(
                CounterpartySignal.from_dict(s) for s in data.get("counterparty_signals") or ()
            ),
            stablecoins=frozenset(
                str(s).upper() for s in data.get("stablecoins") or ("USDT", "USDC")
            ),
            base_currency=str(data.get("base_currency", "TRY")).upper(),
            what_if=WhatIfDefaults(
                reference_daily_volatility=_dec(
                    wi.get("reference_daily_volatility", base_wi.reference_daily_volatility),
                    "reference_daily_volatility",
                ),
                max_shock=_dec(wi.get("max_shock", base_wi.max_shock), "max_shock"),
                new_counterparty_default_weight=_dec(
                    wi.get(
                        "new_counterparty_default_weight",
                        base_wi.new_counterparty_default_weight,
                    ),
                    "new_counterparty_default_weight",
                ),
                new_counterparty_recovery_rate=_dec(
                    wi.get(
                        "new_counterparty_recovery_rate",
                        base_wi.new_counterparty_recovery_rate,
                    ),
                    "new_counterparty_recovery_rate",
                ),
            ),
            version=str(data.get("version", "1.0")),
        )

    @classmethod
    def from_yaml(cls, path: Path | str = DEFAULT_STRESS_CONFIG_PATH) -> StressConfig:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.from_dict(data)


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalHit:
    """A counterparty-stress signal that fired at `as_of`."""

    counterparty: str
    when: SignalKind
    detail: str
    scenarios: tuple[str, ...]
    weight: Decimal | None
    recovery_rate: Decimal | None
    observed: Decimal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "counterparty": self.counterparty,
            "when": self.when,
            "detail": self.detail,
            "scenarios": list(self.scenarios),
            "weight": _s(self.weight),
            "recovery_rate": _s(self.recovery_rate),
            "observed": _s(self.observed),
        }


@dataclass(frozen=True)
class AssetStress:
    """Per-asset breakdown of one scenario."""

    asset: str
    driver: str  # crypto | depeg | fx | none
    price_try: Decimal
    stressed_price_try: Decimal
    house_net_qty: Decimal
    market_loss_try: Decimal  # NOP × (p − p'), before correlation aggregation
    counterparty_loss_try: Decimal
    assets_qty_post: Decimal
    liabilities_qty: Decimal
    coverage_shortfall_qty: Decimal  # max(0, liabilities − post-stress assets), in kind
    coverage_shortfall_try: Decimal
    liquidation_cost_try: Decimal
    liquidation_insufficient_depth: bool = False
    liquidation_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "driver": self.driver,
            "price_try": str(self.price_try),
            "stressed_price_try": str(self.stressed_price_try),
            "house_net_qty": str(self.house_net_qty),
            "market_loss_try": str(money(self.market_loss_try)),
            "counterparty_loss_try": str(money(self.counterparty_loss_try)),
            "assets_qty_post": str(self.assets_qty_post),
            "liabilities_qty": str(self.liabilities_qty),
            "coverage_shortfall_qty": str(self.coverage_shortfall_qty),
            "coverage_shortfall_try": str(money(self.coverage_shortfall_try)),
            "liquidation_cost_try": str(money(self.liquidation_cost_try)),
            "liquidation_insufficient_depth": self.liquidation_insufficient_depth,
            "liquidation_error": self.liquidation_error,
        }


@dataclass(frozen=True)
class CounterpartyStress:
    """Per-counterparty exposure and (if defaulted) loss in one scenario."""

    counterparty: str
    exposure_try: Decimal  # at current prices, incl. attributed in_transit
    stressed_exposure_try: Decimal  # at stressed prices
    defaulted: bool
    recovery_rate: Decimal | None
    loss_try: Decimal
    accounts: tuple[str, ...]
    by_asset_try: Mapping[str, Decimal]

    def to_dict(self) -> dict[str, Any]:
        return {
            "counterparty": self.counterparty,
            "exposure_try": str(money(self.exposure_try)),
            "stressed_exposure_try": str(money(self.stressed_exposure_try)),
            "defaulted": self.defaulted,
            "recovery_rate": _s(self.recovery_rate),
            "loss_try": str(money(self.loss_try)),
            "accounts": list(self.accounts),
            "by_asset_try": {k: str(money(v)) for k, v in sorted(self.by_asset_try.items())},
        }


@dataclass(frozen=True)
class ScenarioResult:
    """Outcome of one scenario on the current balance sheet."""

    scenario: StressScenario  # effective (after dynamic signals)
    base_weight: Decimal
    base_recovery: Mapping[str, Decimal]
    signals: tuple[str, ...]
    market_loss_try: Decimal  # crypto bucket at scenario rho + depeg + fx legs
    market_loss_comonotonic_try: Decimal  # rho = 1
    market_loss_independent_try: Decimal  # rho = 0
    crypto_loss_try: Decimal
    depeg_loss_try: Decimal
    fx_loss_try: Decimal
    counterparty_loss_try: Decimal
    revaluation_loss_try: Decimal
    liquidation_cost_try: Decimal
    loss_try: Decimal
    weighted_loss_try: Decimal
    house_equity_try: Decimal
    post_stress_equity_try: Decimal
    loss_to_equity: Decimal | None
    weighted_loss_to_equity: Decimal | None
    post_stress_assets_try: Decimal
    post_stress_liabilities_try: Decimal
    customer_shortfall_try: Decimal
    customer_coverage_ratio: Decimal | None
    insolvent: bool
    lcr_base: Decimal | None
    lcr_post: Decimal | None
    lcr_band_post: str
    stressed_alpha: Decimal
    liquid_assets_post_try: Decimal
    frozen_counterparties: tuple[str, ...]
    by_asset: Mapping[str, AssetStress]
    by_counterparty: Mapping[str, CounterpartyStress]
    stale_inputs: frozenset[str]
    partial: bool

    @property
    def name(self) -> str:
        return self.scenario.name

    def to_dict(self) -> dict[str, Any]:
        r = ratio_str

        return {
            "name": self.scenario.name,
            "description": self.scenario.description,
            "definition": self.scenario.to_dict(),
            "base_weight": str(self.base_weight),
            "weight": str(self.scenario.weight),
            "base_recovery": {k: str(v) for k, v in sorted(self.base_recovery.items())},
            "signals": list(self.signals),
            "correlation_mode": self.scenario.correlation_mode,
            "rho": str(self.scenario.rho),
            "market_loss_try": str(money(self.market_loss_try)),
            "market_loss_comonotonic_try": str(money(self.market_loss_comonotonic_try)),
            "market_loss_independent_try": str(money(self.market_loss_independent_try)),
            "crypto_loss_try": str(money(self.crypto_loss_try)),
            "depeg_loss_try": str(money(self.depeg_loss_try)),
            "fx_loss_try": str(money(self.fx_loss_try)),
            "counterparty_loss_try": str(money(self.counterparty_loss_try)),
            "revaluation_loss_try": str(money(self.revaluation_loss_try)),
            "liquidation_cost_try": str(money(self.liquidation_cost_try)),
            "liquidation_cost_included": self.scenario.include_liquidation_cost,
            "loss_try": str(money(self.loss_try)),
            "weighted_loss_try": str(money(self.weighted_loss_try)),
            "house_equity_try": str(money(self.house_equity_try)),
            "post_stress_equity_try": str(money(self.post_stress_equity_try)),
            "loss_to_equity": r(self.loss_to_equity),
            "weighted_loss_to_equity": r(self.weighted_loss_to_equity),
            "post_stress_assets_try": str(money(self.post_stress_assets_try)),
            "post_stress_liabilities_try": str(money(self.post_stress_liabilities_try)),
            "customer_shortfall_try": str(money(self.customer_shortfall_try)),
            "customer_coverage_ratio": r(self.customer_coverage_ratio),
            "insolvent": self.insolvent,
            "lcr_base": _s(self.lcr_base),
            "lcr_post": _s(self.lcr_post),
            "lcr_band_post": self.lcr_band_post,
            "stressed_alpha": str(self.stressed_alpha),
            "liquid_assets_post_try": str(money(self.liquid_assets_post_try)),
            "frozen_counterparties": list(self.frozen_counterparties),
            "by_asset": {k: v.to_dict() for k, v in sorted(self.by_asset.items())},
            "by_counterparty": {
                k: v.to_dict() for k, v in sorted(self.by_counterparty.items())
            },
            "stale": bool(self.stale_inputs),
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
        }


@dataclass(frozen=True)
class StressReport:
    """Hourly stress run over all scenarios (FR-5.4).

    `worst_*` drive the early warning (RFC §1 design note): they use the signal-weighted
    loss ``weight × loss``, so a 0 %-recovery counterparty default contributes only its
    baseline plausibility until FTT falls or the counterparty freezes/goes OVERDUE.
    `worst_full_*` report the unweighted severe-but-plausible worst case.
    """

    as_of: datetime
    ledger_watermark: datetime | None
    max_entry_id: int | None
    total_assets_try: Decimal
    customer_liabilities_try: Decimal
    house_equity_try: Decimal
    lcr_base: Decimal | None
    scenarios: tuple[ScenarioResult, ...]
    signals: tuple[SignalHit, ...]
    frozen_counterparties: tuple[str, ...]
    worst_scenario: str | None
    worst_loss_try: Decimal
    worst_loss_to_equity: Decimal | None
    worst_full_scenario: str | None
    worst_full_loss_try: Decimal
    worst_full_loss_to_equity: Decimal | None
    insolvent_scenarios: tuple[str, ...]
    stale_inputs: frozenset[str]
    partial: bool
    config_version: str = "1.0"

    @property
    def stale(self) -> bool:
        return bool(self.stale_inputs)

    def result(self, name: str) -> ScenarioResult:
        for s in self.scenarios:
            if s.name == name:
                return s
        raise KeyError(name)

    def to_dict(self) -> dict[str, Any]:
        r = ratio_str

        return {
            "as_of": self.as_of.isoformat(),
            "ledger_watermark": (
                self.ledger_watermark.isoformat() if self.ledger_watermark is not None else None
            ),
            "max_entry_id": self.max_entry_id,
            "config_version": self.config_version,
            "total_assets_try": str(money(self.total_assets_try)),
            "customer_liabilities_try": str(money(self.customer_liabilities_try)),
            "house_equity_try": str(money(self.house_equity_try)),
            "lcr_base": _s(self.lcr_base),
            "worst_scenario": self.worst_scenario,
            "worst_loss_try": str(money(self.worst_loss_try)),
            "worst_loss_to_equity": r(self.worst_loss_to_equity),
            "worst_full_scenario": self.worst_full_scenario,
            "worst_full_loss_try": str(money(self.worst_full_loss_try)),
            "worst_full_loss_to_equity": r(self.worst_full_loss_to_equity),
            "insolvent_scenarios": list(self.insolvent_scenarios),
            "scenario_names": [s.name for s in self.scenarios],
            "signals": [s.to_dict() for s in self.signals],
            "frozen_counterparties": list(self.frozen_counterparties),
            "scenarios": {s.name: s.to_dict() for s in self.scenarios},
            "stale": self.stale,
            "stale_inputs": sorted(self.stale_inputs),
            "partial": self.partial,
        }


# --------------------------------------------------------------------------------------
# What-if listing (FR-5.5)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListingLocation:
    """Where (part of) a listed asset is held. A new `account_code` needs its metadata."""

    account_code: str
    share: Decimal  # fraction of (customer deposits + house inventory) held here
    access_tier: str | None = None
    is_counterparty: bool | None = None
    category: str = "listing"
    counterparty_ref: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "share", _fraction(self.share, "share"))


@dataclass(frozen=True)
class ListingSpec:
    """A hypothetical new asset listing (FR-5.5).

    * `price_try`: TRY price of one unit (or derive from `price_usdt × USDT/TRY`).
    * `customer_deposits_qty`: expected customer deposits (in kind, liability).
    * `house_inventory_qty`: house's own inventory; funded from
      (`funding_account`, `funding_asset`) at current prices when given, otherwise a
      capital injection (equity grows by its value).
    * `locations`: where the asset sits; shares must sum to 1.
    * `haircut`: LCR asset haircut; `daily_volatility` scales the scenario
      `default_crypto_shock` (relative to `what_if.reference_daily_volatility`);
      `stress_shocks` overrides per scenario; `is_stablecoin` exempts it from crypto shocks.
    """

    asset: str
    customer_deposits_qty: Decimal
    house_inventory_qty: Decimal
    locations: tuple[ListingLocation, ...]
    price_try: Decimal | None = None
    price_usdt: Decimal | None = None
    haircut: Decimal = Decimal("0.20")
    daily_volatility: Decimal | None = None
    stress_shocks: Mapping[str, Decimal] = field(default_factory=dict)
    is_stablecoin: bool = False
    funding_account: str | None = None
    funding_asset: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "asset", self.asset.strip().upper())
        for name in ("customer_deposits_qty", "house_inventory_qty"):
            v = _dec(getattr(self, name), name)
            if v < ZERO:
                raise ValueError(f"{name} must be >= 0")
            object.__setattr__(self, name, v)
        if self.price_try is None and self.price_usdt is None:
            raise ValueError("listing needs price_try or price_usdt")
        if self.price_try is not None:
            object.__setattr__(self, "price_try", _positive(self.price_try, "price_try"))
        if self.price_usdt is not None:
            object.__setattr__(self, "price_usdt", _positive(self.price_usdt, "price_usdt"))
        object.__setattr__(self, "haircut", _fraction(self.haircut, "haircut"))
        if self.daily_volatility is not None:
            object.__setattr__(
                self, "daily_volatility", _positive(self.daily_volatility, "daily_volatility")
            )
        object.__setattr__(
            self,
            "stress_shocks",
            {str(k): _shock(v, f"stress_shocks[{k}]") for k, v in self.stress_shocks.items()},
        )
        locs = tuple(self.locations)
        if not locs:
            raise ValueError("listing needs at least one location")
        if sum((loc.share for loc in locs), ZERO) != ONE:
            raise ValueError("listing location shares must sum to 1")
        object.__setattr__(self, "locations", locs)
        if (self.funding_account is None) != (self.funding_asset is None):
            raise ValueError("funding_account and funding_asset go together")


@dataclass(frozen=True)
class WhatIfSide:
    """One side (before / after) of a what-if comparison."""

    total_assets_try: Decimal
    customer_liabilities_try: Decimal
    house_equity_try: Decimal
    counterparty_exposure_try: Mapping[str, Decimal]
    counterparty_total_try: Decimal
    hhi: Decimal | None
    largest_counterparty: str | None
    largest_counterparty_share: Decimal | None
    lcr: Decimal | None
    worst_scenario: str | None
    worst_loss_try: Decimal
    worst_loss_to_equity: Decimal | None
    worst_full_loss_try: Decimal
    scenario_losses_try: Mapping[str, Decimal]

    def to_dict(self) -> dict[str, Any]:
        r = ratio_str

        return {
            "total_assets_try": str(money(self.total_assets_try)),
            "customer_liabilities_try": str(money(self.customer_liabilities_try)),
            "house_equity_try": str(money(self.house_equity_try)),
            "counterparty_exposure_try": {
                k: str(money(v)) for k, v in sorted(self.counterparty_exposure_try.items())
            },
            "counterparty_total_try": str(money(self.counterparty_total_try)),
            "hhi": r(self.hhi),
            "largest_counterparty": self.largest_counterparty,
            "largest_counterparty_share": r(self.largest_counterparty_share),
            "lcr": _s(self.lcr),
            "worst_scenario": self.worst_scenario,
            "worst_loss_try": str(money(self.worst_loss_try)),
            "worst_loss_to_equity": r(self.worst_loss_to_equity),
            "worst_full_loss_try": str(money(self.worst_full_loss_try)),
            "scenario_losses_try": {
                k: str(money(v)) for k, v in sorted(self.scenario_losses_try.items())
            },
        }


@dataclass(frozen=True)
class WhatIfResult:
    """Marginal effect of a listing on balance sheet, concentration, LCR and stress."""

    as_of: datetime
    asset: str
    price_try: Decimal
    listed_value_try: Decimal
    before: WhatIfSide
    after: WhatIfSide
    asset_shocks: Mapping[str, Decimal]
    added_scenarios: tuple[str, ...]
    stale_inputs: frozenset[str]

    @property
    def hhi_delta(self) -> Decimal | None:
        if self.before.hhi is None or self.after.hhi is None:
            return None
        return self.after.hhi - self.before.hhi

    @property
    def lcr_delta(self) -> Decimal | None:
        if self.before.lcr is None or self.after.lcr is None:
            return None
        return self.after.lcr - self.before.lcr

    @property
    def worst_loss_delta_try(self) -> Decimal:
        return self.after.worst_loss_try - self.before.worst_loss_try

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "asset": self.asset,
            "price_try": str(self.price_try),
            "listed_value_try": str(money(self.listed_value_try)),
            "before": self.before.to_dict(),
            "after": self.after.to_dict(),
            "deltas": {
                "total_assets_try": str(
                    money(self.after.total_assets_try - self.before.total_assets_try)
                ),
                "house_equity_try": str(
                    money(self.after.house_equity_try - self.before.house_equity_try)
                ),
                "hhi": ratio_str(self.hhi_delta) if self.hhi_delta is not None else None,
                "lcr": str(self.lcr_delta) if self.lcr_delta is not None else None,
                "worst_loss_try": str(money(self.worst_loss_delta_try)),
            },
            "asset_shocks": {k: str(v) for k, v in sorted(self.asset_shocks.items())},
            "added_scenarios": list(self.added_scenarios),
            "stale": bool(self.stale_inputs),
            "stale_inputs": sorted(self.stale_inputs),
        }
