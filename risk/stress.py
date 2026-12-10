"""Stress engine (FR-5.4) and what-if listing simulation (FR-5.5).

Full revaluation of the **current** balance sheet (ledger balances + `ValuationSnapshot`
prices) under each scenario of `config/stress_scenarios.yaml`; see ADR-0006.

Accounting identity used throughout (ADR-0003): customer liabilities are owed **in kind**.
A BTC price drop lowers both BTC assets and BTC liabilities, so for asset ``a`` the house
equity changes only through the house net position ``NOP_a = assets_a − liabilities_a``:

    loss = Σ_a NOP_a · (p_a − p'_a)                       (market: crypto, depeg, FX legs)
         + Σ_{cp defaulted} (1 − recovery_cp) · Σ_a q_{cp,a} · p'_a   (counterparty)
         [+ liquidation cost of the house net position, if the scenario includes it]

* Prices: ``p'_a = p_a · (1 + shock_a) · (1 + usdt_try_shock)``; a depegged stablecoin gets
  ``p'_a = depeg_a · USDT/TRY · (1 + usdt_try_shock)`` (§2.6: TRY = ASSET/USDT × USDT/TRY).
* Correlation (ADR-0006): the crypto legs ``L_a = NOP_a (p_a − p'_a)`` are aggregated with
  ``rho``: ``rho = 1`` (default, "stressed") is the plain sum = simultaneous full
  revaluation; otherwise ``sqrt(Σ L_a² + rho · ((Σ L_a)² − Σ L_a²))`` (gains are never
  diversified: a net gain is reported as the plain sum).
* Counterparty exposure uses the §2.4 attribution rule: an account's `counterparty_ref`
  (in_transit accounts point to their risk owner) or the account itself if
  `is_counterparty`.
* Post-stress LCR reuses `risk.liquidity.compute_lcr` with stressed prices, alpha ×
  withdrawal multiplier, bank tiers made unreachable and defaulted counterparties frozen.
* Liquidation cost reuses the ADR-0008 synthetic depth (`synthetic_order_book`) with the
  scenario's liquidity multiplier.

Everything is a pure, deterministic `Decimal` function of its inputs (NFR-3).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, localcontext
from functools import lru_cache
from typing import Any

from events.envelope import parse_aware_utc
from risk.liquidity import (
    compute_lcr,
    detect_overdue,
    estimate_slippage_try,
    lcr_band,
    load_liquidity_config,
    synthetic_order_book,
)
from risk.liquidity_models import (
    IN_TRANSIT_TIER,
    LcrResult,
    LiquidityConfig,
    OpenTransfer,
    TierRule,
    normalize_counterparty,
)
from risk.stress_models import (
    DEFAULT_STRESS_CONFIG_PATH,
    ONE,
    ZERO,
    AssetStress,
    CounterpartySignal,
    CounterpartyStress,
    ListingSpec,
    ScenarioResult,
    SignalHit,
    StressConfig,
    StressReport,
    StressScenario,
    WhatIfResult,
    WhatIfSide,
)
from valuation.models import AccountBalanceState, AssetValuation, ValuationSnapshot

__all__ = [
    "StressConfig",
    "StressReport",
    "StressScenario",
    "balance_counterparty",
    "counterparty_exposures",
    "evaluate_signals",
    "herfindahl",
    "load_stress_config",
    "run_scenario",
    "run_stress",
    "stressed_prices",
    "what_if_listing",
]

_PREC = 60


@lru_cache(maxsize=4)
def _cached_config(path: str) -> StressConfig:
    return StressConfig.from_yaml(path)


def load_stress_config(path: str | None = None) -> StressConfig:
    """Load (and cache) `config/stress_scenarios.yaml`."""
    return _cached_config(str(path or DEFAULT_STRESS_CONFIG_PATH))


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def balance_counterparty(b: AccountBalanceState) -> str | None:
    """§2.4 attribution: `counterparty_ref` (in_transit -> risk owner) or the account."""
    if b.counterparty_ref is not None:
        return normalize_counterparty(b.counterparty_ref)
    return b.account_code if b.is_counterparty else None


def _usdt_try(snapshot: ValuationSnapshot) -> Decimal | None:
    pt = snapshot.prices_used.get("USDT/TRY")
    if pt is not None and pt.price > ZERO:
        return pt.price
    av = snapshot.by_asset.get("USDT")
    if av is not None and av.price_try > ZERO:
        return av.price_try
    return None


def _current_prices(
    snapshot: ValuationSnapshot, assets: Iterable[str], base: str
) -> tuple[dict[str, Decimal], set[str], bool]:
    """TRY price per asset from the snapshot; missing/zero prices -> 0 + stale + partial."""
    prices: dict[str, Decimal] = {}
    stale: set[str] = set()
    partial = False
    for a in sorted(set(assets)):
        if a == base:
            prices[a] = ONE
            continue
        av = snapshot.by_asset.get(a)
        if av is None or av.price_try <= ZERO:
            prices[a] = ZERO
            stale.add(a)
            partial = True
        else:
            prices[a] = av.price_try
        if av is not None:
            stale.update(av.stale_inputs)
    return prices, stale, partial


def herfindahl(exposures: Mapping[str, Decimal]) -> Decimal | None:
    """HHI = Σ s_i², s_i = exposure share among counterparties (positive exposures only)."""
    pos = {k: v for k, v in exposures.items() if v > ZERO}
    total = sum(pos.values(), ZERO)
    if total <= ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = _PREC
        return sum(((v / total) ** 2 for _k, v in sorted(pos.items())), ZERO)


def counterparty_exposures(
    balances: Iterable[AccountBalanceState], prices: Mapping[str, Decimal]
) -> dict[str, Decimal]:
    """TRY exposure per counterparty (asset balances, in_transit attributed to owner)."""
    out: dict[str, Decimal] = {}
    for b in sorted(balances, key=lambda x: (x.account_code, x.asset)):
        if b.account_type != "asset":
            continue
        cp = balance_counterparty(b)
        if cp is None:
            continue
        out[cp] = out.get(cp, ZERO) + b.normal_balance * prices.get(b.asset, ZERO)
    return out


# --------------------------------------------------------------------------------------
# Stressed prices
# --------------------------------------------------------------------------------------


def stressed_prices(
    prices: Mapping[str, Decimal],
    scenario: StressScenario,
    config: StressConfig,
    usdt_try: Decimal | None,
) -> tuple[dict[str, Decimal], dict[str, str], set[str]]:
    """Return (stressed TRY price, driver, extra stale inputs) per asset."""
    base = config.base_currency
    fx = ONE + scenario.usdt_try_shock
    out: dict[str, Decimal] = {}
    driver: dict[str, str] = {}
    stale: set[str] = set()
    with localcontext() as ctx:
        ctx.prec = _PREC
        for a in sorted(prices):
            p = prices[a]
            if a == base:
                out[a], driver[a] = ONE, "none"
                continue
            if a == "USDT":
                out[a] = p * fx
                driver[a] = "fx" if fx != ONE else "none"
                continue
            if a in scenario.depegs:
                if usdt_try is None:
                    out[a] = p * fx
                    stale.add("USDT/TRY")
                else:
                    out[a] = scenario.depegs[a] * usdt_try * fx
                driver[a] = "depeg"
                continue
            shock = scenario.price_shocks.get(a)
            if shock is None and config.is_crypto(a) and scenario.default_crypto_shock is not None:
                shock = scenario.default_crypto_shock
            if shock is not None and shock != ZERO:
                out[a] = p * (ONE + shock) * fx
                driver[a] = "crypto" if config.is_crypto(a) else "depeg"
            else:
                out[a] = p * fx
                driver[a] = "fx" if fx != ONE else "none"
    return out, driver, stale


def _aggregate(legs: Sequence[Decimal], rho: Decimal) -> Decimal:
    total = sum(legs, ZERO)
    if rho == ONE or total <= ZERO:
        return total
    with localcontext() as ctx:
        ctx.prec = _PREC
        sq = sum((x * x for x in legs), ZERO)
        quad = sq + rho * (total * total - sq)
        return quad.sqrt() if quad > ZERO else ZERO


# --------------------------------------------------------------------------------------
# Counterparty-stress signals
# --------------------------------------------------------------------------------------


def evaluate_signals(
    snapshot: ValuationSnapshot,
    config: StressConfig,
    frozen_counterparties: Iterable[str],
) -> tuple[SignalHit, ...]:
    """Deterministically evaluate `counterparty_signals` on the current snapshot."""
    frozen = {c for c in (normalize_counterparty(f) for f in frozen_counterparties) if c}
    usdt_try = _usdt_try(snapshot)
    hits: list[SignalHit] = []
    for sig in config.signals:
        for rule in sig.rules:
            if rule.when == "frozen":
                if sig.counterparty in frozen:
                    hits.append(
                        SignalHit(
                            counterparty=sig.counterparty,
                            when="frozen",
                            detail=f"{sig.counterparty} frozen / OVERDUE",
                            scenarios=sig.scenarios,
                            weight=rule.weight,
                            recovery_rate=rule.recovery_rate,
                        )
                    )
                continue
            drop = _token_drop(snapshot, sig, usdt_try)
            if drop is not None and rule.threshold is not None and drop > rule.threshold:
                hits.append(
                    SignalHit(
                        counterparty=sig.counterparty,
                        when="token_drop",
                        detail=(
                            f"{sig.native_token}/USDT {drop * 100:.2f}% below reference "
                            f"{sig.reference_price_usdt} (> {rule.threshold * 100:.0f}%)"
                        ),
                        scenarios=sig.scenarios,
                        weight=rule.weight,
                        recovery_rate=rule.recovery_rate,
                        observed=drop.quantize(Decimal("0.00000001")),
                    )
                )
    return tuple(hits)


def _token_drop(
    snapshot: ValuationSnapshot, sig: CounterpartySignal, usdt_try: Decimal | None
) -> Decimal | None:
    if sig.native_token is None or sig.reference_price_usdt is None or usdt_try is None:
        return None
    av = snapshot.by_asset.get(sig.native_token)
    if av is None or av.price_try <= ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = _PREC
        px_usdt = av.price_try / usdt_try
        return ONE - px_usdt / sig.reference_price_usdt


def _apply_signals(
    scenario: StressScenario, hits: Sequence[SignalHit]
) -> tuple[StressScenario, tuple[str, ...]]:
    weight = scenario.weight
    defaults = dict(scenario.counterparty_defaults)
    fired: list[str] = []
    for h in hits:
        if scenario.name not in h.scenarios:
            continue
        fired.append(f"{h.counterparty}:{h.when}")
        if h.weight is not None and h.weight > weight:
            weight = h.weight
        if h.recovery_rate is not None and h.counterparty in defaults:
            defaults[h.counterparty] = min(defaults[h.counterparty], h.recovery_rate)
    if not fired:
        return scenario, ()
    eff = dataclasses.replace(scenario, weight=weight, counterparty_defaults=defaults)
    return eff, tuple(dict.fromkeys(fired))


# --------------------------------------------------------------------------------------
# Liquidity helpers
# --------------------------------------------------------------------------------------


def _stressed_liquidity_config(cfg: LiquidityConfig, scenario: StressScenario) -> LiquidityConfig:
    alpha = min(ONE, cfg.alpha * scenario.withdrawal_multiplier)
    tiers = dict(cfg.tiers)
    unreachable_min = int(cfg.horizon.total_seconds() // 60) + 1
    for tier in scenario.unreachable_tiers:
        if tier == IN_TRANSIT_TIER:
            continue  # already 0 (FR-1.4)
        tiers[tier] = TierRule(tier=tier, mode="latency", latency_minutes=unreachable_min)
    return dataclasses.replace(cfg, alpha=alpha, tiers=tiers)


def _with_prices(snapshot: ValuationSnapshot, prices: Mapping[str, Decimal]) -> ValuationSnapshot:
    by_asset: dict[str, AssetValuation] = {}
    for a, px in sorted(prices.items()):
        av = snapshot.by_asset.get(a)
        if av is None:
            by_asset[a] = AssetValuation(
                asset=a, price_try=px, assets_qty=ZERO, assets_try=ZERO,
                liabilities_qty=ZERO, liabilities_try=ZERO, house_equity_qty=ZERO,
                house_equity_try=ZERO, net_open_position_qty=ZERO, net_open_position_try=ZERO,
            )
        else:
            by_asset[a] = dataclasses.replace(av, price_try=px)
    for a, av in snapshot.by_asset.items():
        by_asset.setdefault(a, av)
    return dataclasses.replace(snapshot, by_asset=by_asset)


def _liquidation(
    asset: str,
    qty: Decimal,
    price_try: Decimal,
    usdt_try: Decimal | None,
    scenario: StressScenario,
    liq_cfg: LiquidityConfig,
    as_of: datetime,
) -> tuple[Decimal, bool, str | None]:
    """Cost of flattening `qty` (house net position) at the stressed price (ADR-0008)."""
    if qty == ZERO:
        return ZERO, False, None
    if price_try <= ZERO or usdt_try is None or usdt_try <= ZERO:
        return ZERO, False, "no_price"
    side = "sell" if qty > ZERO else "buy"
    with localcontext() as ctx:
        ctx.prec = _PREC
        notional = abs(qty) * price_try
        try:
            if asset == "USDT":
                params = liq_cfg.depth_params(asset)
                params = dataclasses.replace(
                    params, base_depth_quote=params.base_depth_quote * usdt_try
                )
                book = synthetic_order_book(
                    asset, price_try, as_of, params=params,
                    liquidity_multiplier=scenario.liquidity_multiplier,
                    spread_multiplier=scenario.spread_multiplier, quote_asset="TRY",
                    source="stress_synthetic",
                )
                quote_try = ONE
            else:
                book = synthetic_order_book(
                    asset, price_try / usdt_try, as_of, config=liq_cfg,
                    liquidity_multiplier=scenario.liquidity_multiplier,
                    spread_multiplier=scenario.spread_multiplier,
                    source="stress_synthetic",
                )
                quote_try = usdt_try
            res = estimate_slippage_try(
                book, notional, quote_price_try=quote_try, asset_price_try=price_try,
                side=side,  # type: ignore[arg-type]
            )
        except ValueError as exc:
            return ZERO, False, str(exc)
    return (res.cost_try or ZERO), res.insufficient_depth, None


# --------------------------------------------------------------------------------------
# One scenario
# --------------------------------------------------------------------------------------


def run_scenario(
    balances: Sequence[AccountBalanceState],
    snapshot: ValuationSnapshot,
    scenario: StressScenario,
    *,
    config: StressConfig,
    liquidity_config: LiquidityConfig,
    open_transfers: Sequence[OpenTransfer] = (),
    frozen_counterparties: Iterable[str] = (),
    lcr_base: LcrResult | None = None,
    base_weight: Decimal | None = None,
    base_recovery: Mapping[str, Decimal] | None = None,
    signals: Sequence[str] = (),
) -> ScenarioResult:
    """Revalue the current balance sheet under one (already signal-adjusted) scenario."""
    base = config.base_currency
    frozen_now = {c for c in (normalize_counterparty(f) for f in frozen_counterparties) if c}
    assets = {b.asset for b in balances}
    prices, stale, partial = _current_prices(snapshot, assets, base)
    usdt_try = _usdt_try(snapshot)
    if usdt_try is None and any(a != base for a in assets):
        stale.add("USDT/TRY")
    stressed, driver, extra_stale = stressed_prices(prices, scenario, config, usdt_try)
    stale |= extra_stale
    stressed_usdt_try = (
        usdt_try * (ONE + scenario.usdt_try_shock) if usdt_try is not None else None
    )

    with localcontext() as ctx:
        ctx.prec = _PREC
        assets_qty: dict[str, Decimal] = {}
        liab_qty: dict[str, Decimal] = {}
        lost_qty: dict[str, Decimal] = {}
        cp_exposure: dict[str, Decimal] = {}
        cp_stressed: dict[str, Decimal] = {}
        cp_loss: dict[str, Decimal] = {}
        cp_accounts: dict[str, set[str]] = {}
        cp_by_asset: dict[str, dict[str, Decimal]] = {}
        cp_loss_by_asset: dict[str, Decimal] = {}

        for b in sorted(balances, key=lambda x: (x.account_code, x.asset)):
            q = b.normal_balance
            if b.account_type == "liability":
                if b.account_code == liquidity_config.customer_liability_account:
                    liab_qty[b.asset] = liab_qty.get(b.asset, ZERO) + q
                continue
            if b.account_type != "asset":
                continue
            assets_qty[b.asset] = assets_qty.get(b.asset, ZERO) + q
            cp = balance_counterparty(b)
            if cp is None:
                continue
            cp_exposure[cp] = cp_exposure.get(cp, ZERO) + q * prices[b.asset]
            cp_stressed[cp] = cp_stressed.get(cp, ZERO) + q * stressed[b.asset]
            cp_accounts.setdefault(cp, set()).add(b.account_code)
            cp_by_asset.setdefault(cp, {})
            cp_by_asset[cp][b.asset] = cp_by_asset[cp].get(b.asset, ZERO) + q * stressed[b.asset]
            if cp in scenario.counterparty_defaults and q > ZERO:
                lgd = ONE - scenario.counterparty_defaults[cp]
                lost = lgd * q
                lost_qty[b.asset] = lost_qty.get(b.asset, ZERO) + lost
                loss = lost * stressed[b.asset]
                cp_loss[cp] = cp_loss.get(cp, ZERO) + loss
                cp_loss_by_asset[b.asset] = cp_loss_by_asset.get(b.asset, ZERO) + loss

        all_assets = sorted(set(assets_qty) | set(liab_qty))
        crypto_legs: list[Decimal] = []
        depeg_loss = ZERO
        fx_loss = ZERO
        total_assets = ZERO
        total_liab = ZERO
        post_assets = ZERO
        post_liab = ZERO
        by_asset: dict[str, AssetStress] = {}
        liq_total = ZERO

        for a in all_assets:
            aq = assets_qty.get(a, ZERO)
            lq = liab_qty.get(a, ZERO)
            nop = aq - lq
            p, ps = prices[a], stressed[a]
            leg = nop * (p - ps)
            if driver[a] == "crypto":
                crypto_legs.append(leg)
            elif driver[a] == "depeg":
                depeg_loss += leg
            elif driver[a] == "fx":
                fx_loss += leg
            total_assets += aq * p
            total_liab += lq * p
            aq_post = aq - lost_qty.get(a, ZERO)
            post_assets += aq_post * ps
            post_liab += lq * ps
            short_qty = max(ZERO, lq - aq_post)
            cost, insufficient, err = (ZERO, False, None)
            if a != base:
                cost, insufficient, err = _liquidation(
                    a, nop, ps, stressed_usdt_try, scenario, liquidity_config, snapshot.as_of
                )
            liq_total += cost
            by_asset[a] = AssetStress(
                asset=a,
                driver=driver[a],
                price_try=p,
                stressed_price_try=ps,
                house_net_qty=nop,
                market_loss_try=leg,
                counterparty_loss_try=cp_loss_by_asset.get(a, ZERO),
                assets_qty_post=aq_post,
                liabilities_qty=lq,
                coverage_shortfall_qty=short_qty,
                coverage_shortfall_try=short_qty * ps,
                liquidation_cost_try=cost,
                liquidation_insufficient_depth=insufficient,
                liquidation_error=err,
            )

        crypto_loss = _aggregate(crypto_legs, scenario.rho)
        crypto_comonotonic = sum(crypto_legs, ZERO)
        crypto_independent = _aggregate(crypto_legs, ZERO)
        market_loss = crypto_loss + depeg_loss + fx_loss
        counterparty_loss = sum(cp_loss.values(), ZERO)
        revaluation = market_loss + counterparty_loss
        loss = revaluation + (liq_total if scenario.include_liquidation_cost else ZERO)
        equity = total_assets - total_liab
        weighted = scenario.weight * loss
        post_equity = equity - loss
        loss_to_equity = loss / equity if equity > ZERO else None
        weighted_to_equity = weighted / equity if equity > ZERO else None
        coverage = (post_liab + post_equity) / post_liab if post_liab > ZERO else None
        market_comonotonic = crypto_comonotonic + depeg_loss + fx_loss
        market_independent = crypto_independent + depeg_loss + fx_loss

    by_cp = {
        cp: CounterpartyStress(
            counterparty=cp,
            exposure_try=cp_exposure[cp],
            stressed_exposure_try=cp_stressed[cp],
            defaulted=cp in scenario.counterparty_defaults,
            recovery_rate=scenario.counterparty_defaults.get(cp),
            loss_try=cp_loss.get(cp, ZERO),
            accounts=tuple(sorted(cp_accounts[cp])),
            by_asset_try=dict(cp_by_asset[cp]),
        )
        for cp in sorted(cp_exposure)
    }

    # Post-stress LCR: stressed prices, alpha × withdrawal multiplier, unreachable bank
    # tiers, defaulted counterparties frozen (on top of those frozen now).
    stressed_cfg = _stressed_liquidity_config(liquidity_config, scenario)
    frozen_post = frozen_now | set(scenario.counterparty_defaults)
    lcr_post = compute_lcr(
        balances,
        _with_prices(snapshot, stressed),
        open_transfers=open_transfers,
        frozen_counterparties=sorted(frozen_post),
        config=stressed_cfg,
        as_of=snapshot.as_of,
    )
    stale |= set(lcr_post.stale_inputs)

    return ScenarioResult(
        scenario=scenario,
        base_weight=base_weight if base_weight is not None else scenario.weight,
        base_recovery=dict(base_recovery or scenario.counterparty_defaults),
        signals=tuple(signals),
        market_loss_try=market_loss,
        market_loss_comonotonic_try=market_comonotonic,
        market_loss_independent_try=market_independent,
        crypto_loss_try=crypto_loss,
        depeg_loss_try=depeg_loss,
        fx_loss_try=fx_loss,
        counterparty_loss_try=counterparty_loss,
        revaluation_loss_try=revaluation,
        liquidation_cost_try=liq_total,
        loss_try=loss,
        weighted_loss_try=weighted,
        house_equity_try=equity,
        post_stress_equity_try=post_equity,
        loss_to_equity=loss_to_equity,
        weighted_loss_to_equity=weighted_to_equity,
        post_stress_assets_try=post_assets,
        post_stress_liabilities_try=post_liab,
        customer_shortfall_try=max(ZERO, -post_equity),
        customer_coverage_ratio=coverage,
        insolvent=post_equity < ZERO,
        lcr_base=lcr_base.lcr if lcr_base is not None else None,
        lcr_post=lcr_post.lcr,
        lcr_band_post=lcr_band(lcr_post.lcr, stressed_cfg),
        stressed_alpha=stressed_cfg.alpha,
        liquid_assets_post_try=lcr_post.liquid_assets_try,
        frozen_counterparties=tuple(sorted(lcr_post.frozen_counterparties)),
        by_asset=by_asset,
        by_counterparty=by_cp,
        stale_inputs=frozenset(stale),
        partial=partial or snapshot.partial,
    )


# --------------------------------------------------------------------------------------
# All scenarios
# --------------------------------------------------------------------------------------


def _frozen_from_lcr_payload(payload: Mapping[str, Any] | None) -> set[str]:
    if not payload:
        return set()
    out: set[str] = set()
    for ref in payload.get("frozen_counterparties") or ():
        n = normalize_counterparty(str(ref))
        if n:
            out.add(n)
    for item in payload.get("overdue") or ():
        if not isinstance(item, Mapping):
            continue
        n = normalize_counterparty(item.get("counterparty_ref"))
        if n:
            out.add(n)
    return out


def run_stress(
    balances: Iterable[AccountBalanceState],
    snapshot: ValuationSnapshot,
    *,
    config: StressConfig | None = None,
    liquidity_config: LiquidityConfig | None = None,
    open_transfers: Iterable[OpenTransfer] = (),
    frozen_counterparties: Iterable[str] = (),
    lcr_payload: Mapping[str, Any] | None = None,
    rho_override: Decimal | None = None,
    scenario_names: Iterable[str] | None = None,
) -> StressReport:
    """Run every configured scenario on the current balance sheet (FR-5.4).

    * `open_transfers`: transfers open at `as_of`; OVERDUE ones freeze their risk owner
      (Akış C) for the LCR and fire the `frozen` counterparty signal.
    * `frozen_counterparties`: statically flagged counterparties (ops / replay).
    * `lcr_payload`: an `lcr` metric payload; its `frozen_counterparties` / `overdue`
      count as frozen (offline use, e.g. backtests over stored snapshots).
    * `rho_override`: force one correlation for every scenario (e.g. ``0`` to compare
      with the independent assumption).
    """
    cfg = config if config is not None else load_stress_config()
    liq = liquidity_config if liquidity_config is not None else load_liquidity_config()
    bals = sorted(balances, key=lambda b: (b.account_code, b.asset))
    transfers = list(open_transfers)
    as_of = snapshot.as_of

    overdue = detect_overdue(
        transfers, as_of, grace=liq.overdue_grace,
        freeze_counterparty=liq.overdue_freezes_counterparty,
    )
    frozen: set[str] = set(overdue.frozen_counterparties)
    for ref in frozen_counterparties:
        n = normalize_counterparty(ref)
        if n:
            frozen.add(n)
    frozen |= _frozen_from_lcr_payload(lcr_payload)

    lcr_base = compute_lcr(
        bals, snapshot, open_transfers=transfers, frozen_counterparties=sorted(frozen),
        config=liq, as_of=as_of,
    )
    hits = evaluate_signals(snapshot, cfg, frozen)

    wanted = set(scenario_names) if scenario_names is not None else None
    results: list[ScenarioResult] = []
    for sc in cfg.scenarios:
        if wanted is not None and sc.name not in wanted:
            continue
        base_sc = sc if rho_override is None else dataclasses.replace(sc, rho=rho_override)
        eff, fired = _apply_signals(base_sc, hits)
        results.append(
            run_scenario(
                bals, snapshot, eff, config=cfg, liquidity_config=liq,
                open_transfers=transfers, frozen_counterparties=frozen, lcr_base=lcr_base,
                base_weight=sc.weight, base_recovery=sc.counterparty_defaults, signals=fired,
            )
        )

    worst: ScenarioResult | None = None
    worst_full: ScenarioResult | None = None
    for r in results:
        if worst is None or r.weighted_loss_try > worst.weighted_loss_try:
            worst = r
        if worst_full is None or r.loss_try > worst_full.loss_try:
            worst_full = r

    stale: set[str] = set(snapshot.stale_inputs) | set(lcr_base.stale_inputs)
    partial = snapshot.partial
    for r in results:
        stale |= r.stale_inputs
        partial = partial or r.partial

    assets_try, liab_try = _totals(bals, snapshot, cfg.base_currency, liq)
    equity = assets_try - liab_try
    worst_ratio = worst.weighted_loss_to_equity if worst is not None else None
    worst_full_ratio = worst_full.loss_to_equity if worst_full is not None else None

    return StressReport(
        as_of=as_of,
        ledger_watermark=snapshot.ledger_watermark,
        max_entry_id=snapshot.max_entry_id,
        total_assets_try=assets_try,
        customer_liabilities_try=liab_try,
        house_equity_try=equity,
        lcr_base=lcr_base.lcr,
        scenarios=tuple(results),
        signals=hits,
        frozen_counterparties=tuple(sorted(frozen)),
        worst_scenario=worst.name if worst is not None else None,
        worst_loss_try=worst.weighted_loss_try if worst is not None else ZERO,
        worst_loss_to_equity=worst_ratio,
        worst_full_scenario=worst_full.name if worst_full is not None else None,
        worst_full_loss_try=worst_full.loss_try if worst_full is not None else ZERO,
        worst_full_loss_to_equity=worst_full_ratio,
        insolvent_scenarios=tuple(r.name for r in results if r.insolvent),
        stale_inputs=frozenset(stale),
        partial=partial,
        config_version=cfg.version,
    )


def _totals(
    balances: Sequence[AccountBalanceState],
    snapshot: ValuationSnapshot,
    base: str,
    liq: LiquidityConfig,
) -> tuple[Decimal, Decimal]:
    prices, _stale, _partial = _current_prices(snapshot, {b.asset for b in balances}, base)
    assets = ZERO
    liab = ZERO
    with localcontext() as ctx:
        ctx.prec = _PREC
        for b in balances:
            if b.account_type == "asset":
                assets += b.normal_balance * prices[b.asset]
            elif b.account_type == "liability" and b.account_code == liq.customer_liability_account:
                liab += b.normal_balance * prices[b.asset]
    return assets, liab


# --------------------------------------------------------------------------------------
# What-if listing (FR-5.5)
# --------------------------------------------------------------------------------------


def _merge_balance(
    book: dict[tuple[str, str], AccountBalanceState],
    template: AccountBalanceState,
    asset: str,
    delta_normal: Decimal,
) -> None:
    key = (template.account_code, asset)
    sign = ONE if template.account_type == "asset" else -ONE
    prev = book.get(key)
    normal = (prev.normal_balance if prev is not None else ZERO) + delta_normal
    book[key] = dataclasses.replace(
        template, asset=asset, normal_balance=normal, signed_balance=sign * normal
    )


def _template(
    balances: Sequence[AccountBalanceState], account_code: str
) -> AccountBalanceState | None:
    for b in balances:
        if b.account_code == account_code:
            return b
    return None


def _side(
    balances: Sequence[AccountBalanceState],
    snapshot: ValuationSnapshot,
    report: StressReport,
    base: str,
) -> WhatIfSide:
    prices, _s, _p = _current_prices(snapshot, {b.asset for b in balances}, base)
    exposures = counterparty_exposures(balances, prices)
    total_cp = sum((v for v in exposures.values() if v > ZERO), ZERO)
    largest = None
    share = None
    if total_cp > ZERO:
        largest = max(sorted(exposures), key=lambda k: exposures[k])
        with localcontext() as ctx:
            ctx.prec = _PREC
            share = exposures[largest] / total_cp
    return WhatIfSide(
        total_assets_try=report.total_assets_try,
        customer_liabilities_try=report.customer_liabilities_try,
        house_equity_try=report.house_equity_try,
        counterparty_exposure_try=exposures,
        counterparty_total_try=total_cp,
        hhi=herfindahl(exposures),
        largest_counterparty=largest,
        largest_counterparty_share=share,
        lcr=report.lcr_base,
        worst_scenario=report.worst_scenario,
        worst_loss_try=report.worst_loss_try,
        worst_loss_to_equity=report.worst_loss_to_equity,
        worst_full_loss_try=report.worst_full_loss_try,
        scenario_losses_try={r.name: r.loss_try for r in report.scenarios},
    )


def what_if_listing(
    balances: Iterable[AccountBalanceState],
    snapshot: ValuationSnapshot,
    listing: ListingSpec,
    *,
    config: StressConfig | None = None,
    liquidity_config: LiquidityConfig | None = None,
    open_transfers: Iterable[OpenTransfer] = (),
    frozen_counterparties: Iterable[str] = (),
    customer_liability_account: str | None = None,
    equity_account: str = "equity:house_inventory",
) -> WhatIfResult:
    """Simulate listing `listing.asset` and report its marginal effect (FR-5.5).

    Balance sheet: customer deposits enter `liabilities:customer_pool` in kind and, with
    the house inventory, are held at `listing.locations`; the inventory is bought from
    `funding_account`/`funding_asset` at current prices (equity unchanged) or, without
    funding, is a capital injection. Concentration: counterparty HHI before/after.
    Liquidity: LCR with the listing's haircut. Stress: every scenario re-run before and
    after with the listed asset shocked (`stress_shocks`, else the scenario's
    `default_crypto_shock` scaled by `daily_volatility / reference_daily_volatility`).
    A listing held at a counterparty that no scenario defaults adds a
    `whatif_default_<cp>` scenario (run on both sides for a fair comparison).
    """
    cfg = config if config is not None else load_stress_config()
    liq = liquidity_config if liquidity_config is not None else load_liquidity_config()
    base = cfg.base_currency
    bals = sorted(balances, key=lambda b: (b.account_code, b.asset))
    transfers = list(open_transfers)
    frozen = list(frozen_counterparties)
    asset = listing.asset
    if any(b.asset == asset for b in bals):
        raise ValueError(f"{asset} already has balances; what-if is for a new listing")
    liab_account = customer_liability_account or liq.customer_liability_account

    usdt_try = _usdt_try(snapshot)
    stale: set[str] = set()
    with localcontext() as ctx:
        ctx.prec = _PREC
        if listing.price_try is not None:
            price = listing.price_try
        else:
            if usdt_try is None:
                raise ValueError("price_usdt needs a USDT/TRY price in the snapshot")
            assert listing.price_usdt is not None
            price = listing.price_usdt * usdt_try

        # --- balances after listing ---------------------------------------------------
        book = {(b.account_code, b.asset): b for b in bals}
        liab_t = _template(bals, liab_account)
        eq_t = _template(bals, equity_account)
        if liab_t is None or eq_t is None:
            raise ValueError("balances must contain the customer pool and house equity accounts")
        total_qty = listing.customer_deposits_qty + listing.house_inventory_qty
        if listing.customer_deposits_qty > ZERO:
            _merge_balance(book, liab_t, asset, listing.customer_deposits_qty)
        if listing.house_inventory_qty > ZERO:
            _merge_balance(book, eq_t, asset, listing.house_inventory_qty)
        new_cps: list[str] = []
        for loc in listing.locations:
            tmpl = _template(bals, loc.account_code)
            if tmpl is None:
                if loc.access_tier is None or loc.is_counterparty is None:
                    raise ValueError(
                        f"new location {loc.account_code} needs access_tier and is_counterparty"
                    )
                tmpl = AccountBalanceState(
                    account_code=loc.account_code,
                    account_name=loc.account_code,
                    account_type="asset",
                    category=loc.category,
                    access_tier=loc.access_tier,
                    is_counterparty=loc.is_counterparty,
                    counterparty_ref=(
                        loc.counterparty_ref
                        if loc.counterparty_ref is not None
                        else (loc.account_code if loc.is_counterparty else None)
                    ),
                    asset=asset,
                    signed_balance=ZERO,
                    normal_balance=ZERO,
                )
            qty = total_qty * loc.share
            if qty > ZERO:
                _merge_balance(book, tmpl, asset, qty)
            cp = balance_counterparty(tmpl)
            if cp is not None and cp not in new_cps:
                new_cps.append(cp)
        if listing.funding_account is not None and listing.house_inventory_qty > ZERO:
            assert listing.funding_asset is not None
            fa = listing.funding_asset.strip().upper()
            fprices, fstale, _ = _current_prices(snapshot, {fa}, base)
            stale |= fstale
            if fprices[fa] <= ZERO:
                raise ValueError(f"no price for funding asset {fa}")
            fqty = listing.house_inventory_qty * price / fprices[fa]
            f_t = book.get((listing.funding_account, fa)) or _template(
                bals, listing.funding_account
            )
            if f_t is None:
                raise ValueError(f"unknown funding account {listing.funding_account}")
            _merge_balance(book, f_t, fa, -fqty)
            _merge_balance(book, eq_t, fa, -fqty)
        after_bals = sorted(
            (b for b in book.values() if b.normal_balance != ZERO),
            key=lambda b: (b.account_code, b.asset),
        )

        # --- shocks for the listed asset per scenario -------------------------------------
        shocks: dict[str, Decimal] = {}
        new_scenarios: list[StressScenario] = []
        for sc in cfg.scenarios:
            shock = listing.stress_shocks.get(sc.name)
            if shock is None and not listing.is_stablecoin and sc.default_crypto_shock is not None:
                shock = sc.default_crypto_shock
                if listing.daily_volatility is not None:
                    ref_vol = cfg.what_if.reference_daily_volatility
                    shock = shock * listing.daily_volatility / ref_vol
                shock = max(shock, cfg.what_if.max_shock)
            if shock is not None:
                shocks[sc.name] = shock
                ps = dict(sc.price_shocks)
                ps[asset] = shock
                sc = dataclasses.replace(sc, price_shocks=ps)
            new_scenarios.append(sc)
        defaulted = {cp for sc in cfg.scenarios for cp in sc.counterparty_defaults}
        added: list[str] = []
        for cp in new_cps:
            if cp in defaulted:
                continue
            name = f"whatif_default_{cp.split(':', 1)[-1]}"
            new_scenarios.append(
                StressScenario(
                    name=name,
                    description=f"What-if: {cp} temerrüdü ({asset} listelemesi)",
                    weight=cfg.what_if.new_counterparty_default_weight,
                    counterparty_defaults={cp: cfg.what_if.new_counterparty_recovery_rate},
                    tags=("what_if", "counterparty"),
                )
            )
            added.append(name)

    stablecoins = set(cfg.stablecoins) | ({asset} if listing.is_stablecoin else set())
    wi_cfg = dataclasses.replace(
        cfg, scenarios=tuple(new_scenarios), stablecoins=frozenset(stablecoins)
    )
    haircuts = dict(liq.asset_haircuts)
    haircuts[asset] = listing.haircut
    wi_liq = dataclasses.replace(liq, asset_haircuts=haircuts)
    after_snap = _with_prices(snapshot, {asset: price})

    before_rep = run_stress(
        bals, snapshot, config=wi_cfg, liquidity_config=wi_liq,
        open_transfers=transfers, frozen_counterparties=frozen,
    )
    after_rep = run_stress(
        after_bals, after_snap, config=wi_cfg, liquidity_config=wi_liq,
        open_transfers=transfers, frozen_counterparties=frozen,
    )
    stale |= set(before_rep.stale_inputs) | set(after_rep.stale_inputs)

    return WhatIfResult(
        as_of=parse_aware_utc(snapshot.as_of, "as_of"),
        asset=asset,
        price_try=price,
        listed_value_try=total_qty * price,
        before=_side(bals, snapshot, before_rep, base),
        after=_side(after_bals, after_snap, after_rep, base),
        asset_shocks=shocks,
        added_scenarios=tuple(added),
        stale_inputs=frozenset(stale),
    )

