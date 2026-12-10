"""Market risk metrics for DemoBorsa (FR-5.1, Hafta 4): net open position, VaR, ES, EWMA.

Pure, deterministic computations over a `ValuationSnapshot` and a TRY price history.
No I/O besides optional YAML config loading; the streaming `risk-engine` wires these
functions in (net open position per epoch, VaR/ES hourly batch; SYSTEM_DESIGN §2.6).

Numerical conventions (ADR-0005, ADR-0003, SYSTEM_DESIGN §2.5 item 10):

* Money values enter and leave as `Decimal`. Inside the statistics, prices and exposures
  are converted to IEEE-754 `float` (allowed only in `risk/`), all sums use `math.fsum`
  (correctly rounded, hence independent of summation order) over a fixed, sorted
  iteration order, and outputs are quantized back to `Decimal`. Pure Python / stdlib only,
  so there is no BLAS threading non-determinism.
* Returns are **log returns** of TRY prices, `r = ln(P_t / P_{t-1})`. They are
  time-additive (sqrt-of-time scaling and intraday aggregation are consistent) and
  full revaluation `V * (exp(r) - 1)` can never push a price below zero, which matters
  for the -90% FTT/LUNA type moves. TRY itself has constant price 1 and is skipped.
* Prices are resampled to right-closed, UTC-anchored buckets `(end - Δ, end]`; the
  bucket close is the last observation in the bucket. Only buckets with
  `end <= as_of` are used, so there is no look-ahead in replays. A return is formed only
  between *consecutive* buckets present for **all** exposed assets.
* Losses are positive numbers. `VaR_α` is the empirical α-quantile of the loss
  distribution, `L_(k)` with `k = ceil(N·α)` (ascending order); `ES_α` is the mean of the
  `N - k + 1` losses at or beyond it (so `ES >= VaR` always holds).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_HALF_EVEN, Decimal
from pathlib import Path
from statistics import NormalDist

from events.envelope import parse_aware_utc, parse_decimal_str
from risk.market_models import (
    DEFAULT_MARKET_RISK_CONFIG_PATH,
    EwmaVolatility,
    MarketRiskConfig,
    MarketRiskReport,
    NetOpenPosition,
    NetOpenPositionReport,
    VarResult,
)
from valuation.models import ValuationSnapshot

__all__ = [
    "BASE_CURRENCY",
    "AlignedReturns",
    "PriceSeries",
    "aligned_log_returns",
    "bucket_end",
    "compose_try_prices",
    "compute_market_risk",
    "compute_var",
    "ewma_covariance",
    "ewma_variance",
    "ewma_volatility",
    "historical_var_es",
    "load_market_risk_config",
    "log_returns",
    "net_open_positions",
    "parametric_var_es",
    "portfolio_variance",
    "resample_closes",
    "sample_covariance",
]

BASE_CURRENCY = "TRY"
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ONE_US = timedelta(microseconds=1)
_ZERO = Decimal("0")

PriceSeries = Sequence[tuple[datetime, Decimal]]


def load_market_risk_config(
    path: Path | str = DEFAULT_MARKET_RISK_CONFIG_PATH,
    *,
    profile: str | None = None,
) -> MarketRiskConfig:
    """Load `config/market_risk.yaml` (falls back to defaults when the file is absent).

    `profile` (e.g. `"replay"`) overlays the keys of `profiles.<profile>` on top of the
    base settings.
    """
    p = Path(path)
    if not p.exists():
        return MarketRiskConfig()
    return MarketRiskConfig.from_yaml(p, profile=profile)


# ---------------------------------------------------------------------------
# Net open position (per epoch)
# ---------------------------------------------------------------------------


def net_open_positions(snapshot: ValuationSnapshot) -> NetOpenPositionReport:
    """Derive house net open positions per asset from an MTM snapshot.

    The house position is the `equity:house_inventory` balance (`house_equity_qty` in
    normal-balance sign: positive = long). Because every asset balances to zero in the
    ledger, this equals `assets - customer liabilities` (`net_open_position_qty`) as long
    as house inventory is the only equity account, which is the case for the seed chart
    of accounts. TRY is excluded from `positions` and reported as `base_currency_try`.
    """
    positions: dict[str, NetOpenPosition] = {}
    base_try = _ZERO
    for asset in sorted(snapshot.by_asset):
        av = snapshot.by_asset[asset]
        if asset == BASE_CURRENCY:
            base_try = av.house_equity_try
            continue
        positions[asset] = NetOpenPosition(
            asset=asset,
            qty=av.house_equity_qty,
            price_try=av.price_try,
            exposure_try=av.house_equity_try,
            stale=av.stale,
            stale_inputs=frozenset(av.stale_inputs),
        )
    return NetOpenPositionReport(
        as_of=snapshot.as_of,
        ledger_watermark=snapshot.ledger_watermark,
        max_entry_id=snapshot.max_entry_id,
        positions=positions,
        base_currency_try=base_try,
        stale_inputs=frozenset(snapshot.stale_inputs),
        partial=snapshot.partial,
    )


# ---------------------------------------------------------------------------
# Price history -> returns
# ---------------------------------------------------------------------------


def bucket_end(t: datetime, sample_period_minutes: int) -> datetime:
    """Right-closed UTC-anchored bucket end: smallest multiple of the period >= `t`."""
    return _bucket_end(parse_aware_utc(t, "t"), timedelta(minutes=sample_period_minutes))


def _bucket_end(t: datetime, period: timedelta) -> datetime:
    elapsed_us = (t - _EPOCH) // _ONE_US
    period_us = period // _ONE_US
    return _EPOCH + timedelta(microseconds=-(-elapsed_us // period_us) * period_us)


def _clean_series(series: Iterable[tuple[datetime, Decimal]], asset: str) -> list[tuple[datetime, Decimal]]:
    cleaned: list[tuple[datetime, Decimal]] = []
    for i, (t, p) in enumerate(series):
        ts = parse_aware_utc(t, f"{asset}[{i}].time")
        px = parse_decimal_str(p, f"{asset}[{i}].price")
        if px <= _ZERO:
            raise ValueError(f"{asset}[{i}].price must be > 0, got {px}")
        cleaned.append((ts, px))
    # Stable sort: for equal timestamps the later input element wins as bucket close.
    cleaned.sort(key=lambda item: item[0])
    return cleaned


def resample_closes(
    series: Iterable[tuple[datetime, Decimal]],
    sample_period_minutes: int,
    as_of: datetime,
    *,
    asset: str = "series",
) -> list[tuple[datetime, Decimal]]:
    """Resample a TRY price series to bucket closes `(bucket_end, last price)`.

    Observations after `as_of` are ignored and only fully elapsed buckets
    (`bucket_end <= as_of`) are returned, in ascending order.
    """
    cutoff = parse_aware_utc(as_of, "as_of")
    period = timedelta(minutes=sample_period_minutes)
    closes: dict[datetime, Decimal] = {}
    for t, px in _clean_series(series, asset):
        if t > cutoff:
            continue
        end = _bucket_end(t, period)
        if end > cutoff:
            continue
        closes[end] = px
    return sorted(closes.items())


def compose_try_prices(
    asset_usdt: Iterable[tuple[datetime, Decimal]],
    usdt_try: Iterable[tuple[datetime, Decimal]],
    sample_period_minutes: int,
    as_of: datetime,
) -> list[tuple[datetime, Decimal]]:
    """Build an `ASSET/TRY` close series from `ASSET/USDT` x `USDT/TRY` (ADR-0001 chain).

    Both legs are resampled to the same buckets first; only buckets present in both are
    kept. Multiplication happens in `Decimal`.
    """
    a = dict(resample_closes(asset_usdt, sample_period_minutes, as_of, asset="ASSET/USDT"))
    fx = dict(resample_closes(usdt_try, sample_period_minutes, as_of, asset="USDT/TRY"))
    return [(t, a[t] * fx[t]) for t in sorted(a.keys() & fx.keys())]


def log_returns(
    closes: Sequence[tuple[datetime, Decimal]],
    sample_period_minutes: int,
) -> list[tuple[datetime, float]]:
    """Log returns between consecutive buckets; gaps (missing buckets) are skipped."""
    period = timedelta(minutes=sample_period_minutes)
    out: list[tuple[datetime, float]] = []
    for (t0, p0), (t1, p1) in zip(closes, closes[1:]):
        if t1 - t0 != period:
            continue
        out.append((t1, float((p1 / p0).ln())))
    return out


@dataclass(frozen=True)
class AlignedReturns:
    """Return matrix aligned on common bucket ends: `returns[asset][i]` at `times[i]`."""

    assets: tuple[str, ...]
    times: tuple[datetime, ...]
    returns: dict[str, tuple[float, ...]]
    missing_history: tuple[str, ...] = ()

    @property
    def observations(self) -> int:
        return len(self.times)

    def scenario(self, i: int) -> dict[str, float]:
        return {a: self.returns[a][i] for a in self.assets}


def aligned_log_returns(
    price_history: Mapping[str, Iterable[tuple[datetime, Decimal]]],
    assets: Iterable[str],
    *,
    sample_period_minutes: int,
    lookback_days: int,
    as_of: datetime,
) -> AlignedReturns:
    """Per-asset log returns restricted to the lookback window and aligned across assets.

    TRY (base currency) is dropped. Assets with no usable history are listed in
    `missing_history` and the matrix is then empty.
    """
    cutoff = parse_aware_utc(as_of, "as_of")
    window_start = cutoff - timedelta(days=lookback_days)
    wanted = sorted({a.strip().upper() for a in assets} - {BASE_CURRENCY})
    history = {k.strip().upper(): v for k, v in price_history.items()}

    per_asset: dict[str, dict[datetime, float]] = {}
    missing: list[str] = []
    for asset in wanted:
        if asset not in history:
            missing.append(asset)
            continue
        closes = resample_closes(history[asset], sample_period_minutes, cutoff, asset=asset)
        rets = {
            t: r
            for t, r in log_returns(closes, sample_period_minutes)
            if t > window_start
        }
        if not rets:
            missing.append(asset)
            continue
        per_asset[asset] = rets

    if missing or not wanted:
        return AlignedReturns(
            assets=tuple(wanted),
            times=(),
            returns={a: () for a in wanted},
            missing_history=tuple(missing),
        )

    common = set.intersection(*(set(r) for r in per_asset.values()))
    times = tuple(sorted(common))
    return AlignedReturns(
        assets=tuple(wanted),
        times=times,
        returns={a: tuple(per_asset[a][t] for t in times) for a in wanted},
    )


# ---------------------------------------------------------------------------
# Statistics (float64, fixed order, fsum)
# ---------------------------------------------------------------------------


def _quantile_index(n: int, confidence: Decimal) -> int:
    """1-based rank `k = ceil(n·α)` computed exactly in Decimal."""
    k = int((Decimal(n) * confidence).to_integral_value(rounding=ROUND_CEILING))
    return min(max(k, 1), n)


def historical_var_es(losses: Sequence[float], confidence: Decimal) -> tuple[float, float]:
    """Empirical VaR/ES of a loss sample (losses positive).

    `VaR = L_(k)`, `k = ceil(N·α)` in ascending order; `ES = mean(L_(k..N))`.
    """
    if not losses:
        raise ValueError("losses must be non-empty")
    ordered = sorted(losses)
    k = _quantile_index(len(ordered), confidence)
    tail = ordered[k - 1 :]
    return ordered[k - 1], math.fsum(tail) / len(tail)


def sample_covariance(aligned: AlignedReturns) -> dict[tuple[str, str], float]:
    """Unbiased (N-1) equally weighted sample covariance of aligned returns."""
    n = aligned.observations
    if n < 2:
        raise ValueError("sample covariance needs at least two observations")
    means = {a: math.fsum(aligned.returns[a]) / n for a in aligned.assets}
    cov: dict[tuple[str, str], float] = {}
    for i, a in enumerate(aligned.assets):
        for b in aligned.assets[i:]:
            ra, rb = aligned.returns[a], aligned.returns[b]
            c = math.fsum((x - means[a]) * (y - means[b]) for x, y in zip(ra, rb)) / (n - 1)
            cov[(a, b)] = c
            cov[(b, a)] = c
    return cov


def ewma_variance(returns: Sequence[float], ewma_lambda: float) -> list[float]:
    """RiskMetrics EWMA variance path (zero mean).

    `v_1 = r_1²`, `v_t = λ·v_{t-1} + (1-λ)·r_t²`. `v_t` is the variance forecast for
    period `t+1` given returns up to `t`; the last element is the current estimate.
    """
    out: list[float] = []
    v = 0.0
    for i, r in enumerate(returns):
        v = r * r if i == 0 else ewma_lambda * v + (1.0 - ewma_lambda) * r * r
        out.append(v)
    return out


def ewma_covariance(aligned: AlignedReturns, ewma_lambda: float) -> dict[tuple[str, str], float]:
    """EWMA covariance matrix with the same recursion/seed as `ewma_variance`.

    Being a positive combination of rank-one outer products, the result is always
    positive semi-definite.
    """
    if aligned.observations < 1:
        raise ValueError("EWMA covariance needs at least one observation")
    cov: dict[tuple[str, str], float] = {}
    for i, a in enumerate(aligned.assets):
        for b in aligned.assets[i:]:
            c = 0.0
            for j, (x, y) in enumerate(zip(aligned.returns[a], aligned.returns[b])):
                c = x * y if j == 0 else ewma_lambda * c + (1.0 - ewma_lambda) * x * y
            cov[(a, b)] = c
            cov[(b, a)] = c
    return cov


def portfolio_variance(
    exposures: Mapping[str, float],
    cov: Mapping[tuple[str, str], float],
) -> float:
    """`wᵀ Σ w` over sorted assets with a correctly rounded sum."""
    names = sorted(exposures)
    total = math.fsum(
        exposures[a] * exposures[b] * cov[(a, b)] for a in names for b in names
    )
    return max(total, 0.0)


def parametric_var_es(sigma_try: float, confidence: Decimal) -> tuple[float, float]:
    """Zero-mean normal VaR `z·σ` and ES `σ·φ(z)/(1-α)` for a P&L std-dev in TRY."""
    alpha = float(confidence)
    nd = NormalDist()
    z = nd.inv_cdf(alpha)
    return z * sigma_try, sigma_try * nd.pdf(z) / (1.0 - alpha)


# ---------------------------------------------------------------------------
# VaR / ES (hourly batch)
# ---------------------------------------------------------------------------


def _q(value: float, quantum: Decimal) -> Decimal:
    if not math.isfinite(value):
        raise ValueError(f"non-finite risk statistic: {value!r}")
    return Decimal(repr(value)).quantize(quantum, rounding=ROUND_HALF_EVEN)


def _time_scale(config: MarketRiskConfig) -> float:
    return math.sqrt(config.horizon_minutes / config.sample_period_minutes)


def _history_staleness(
    price_history: Mapping[str, Iterable[tuple[datetime, Decimal]]],
    assets: Iterable[str],
    as_of: datetime,
    max_age: timedelta,
) -> set[str]:
    history = {k.strip().upper(): v for k, v in price_history.items()}
    stale: set[str] = set()
    for asset in assets:
        latest: datetime | None = None
        for t, _p in history.get(asset, ()):
            ts = parse_aware_utc(t, f"{asset}.time")
            if ts <= as_of and (latest is None or ts > latest):
                latest = ts
        if latest is not None and as_of - latest > max_age:
            stale.add(f"history:{asset}")
    return stale


def compute_var(
    positions: NetOpenPositionReport,
    price_history: Mapping[str, Iterable[tuple[datetime, Decimal]]],
    method: str,
    config: MarketRiskConfig | None = None,
    *,
    aligned: AlignedReturns | None = None,
) -> VarResult:
    """1-day (configurable) VaR/ES of the house net open position for one method.

    `price_history` maps asset -> `(time, TRY price)` observations (USDT -> USDT/TRY).
    Methods:

    * `historical`: full revaluation `ΔV_s = Σ_a V_a·(exp(k·r_{a,s}) - 1)` over every
      aligned historical scenario `s`, `k = sqrt(horizon / sample_period)`.
    * `parametric`: delta-normal, `σ_P = k·sqrt(Vᵀ Σ V)` with the equally weighted
      sample covariance of log returns; VaR `z_α σ_P`, ES `σ_P φ(z_α)/(1-α)`.
    * `parametric_ewma`: as `parametric` but with the RiskMetrics EWMA covariance.

    Never raises on data problems: insufficient or missing history yields a result with
    `insufficient_data=True` and `var_try=None`.
    """
    cfg = config or MarketRiskConfig()
    if method not in ("historical", "parametric", "parametric_ewma"):
        raise ValueError(f"unknown VaR method {method!r}")
    as_of = positions.as_of
    scale = _time_scale(cfg)
    scale_dec = _q(scale, cfg.ratio_quantum)

    exposed = {
        a: p for a, p in positions.positions.items() if p.exposure_try != _ZERO
    }
    exposure_total = sum((p.exposure_try for p in exposed.values()), _ZERO)
    stale_inputs: set[str] = set()
    for p in exposed.values():
        stale_inputs.update(p.stale_inputs)

    base = dict(
        method=method,
        as_of=as_of,
        confidence=cfg.confidence,
        horizon_days=cfg.horizon_days,
        sample_period_minutes=cfg.sample_period_minutes,
        time_scaling_factor=scale_dec,
        exposure_try=exposure_total,
        partial=positions.partial,
    )

    if not exposed:
        return VarResult(
            **base,
            var_try=_ZERO.quantize(cfg.money_quantum),
            es_try=_ZERO.quantize(cfg.money_quantum),
            observations=0,
            zero_position=True,
            stale_inputs=frozenset(stale_inputs),
        )

    stale_inputs |= _history_staleness(
        price_history,
        exposed,
        as_of,
        timedelta(minutes=cfg.history_max_age_minutes),
    )

    if aligned is None or set(aligned.assets) != set(exposed):
        aligned = aligned_log_returns(
            price_history,
            exposed,
            sample_period_minutes=cfg.sample_period_minutes,
            lookback_days=cfg.lookback_days,
            as_of=as_of,
        )

    n = aligned.observations
    window = dict(
        window_start=aligned.times[0] if n else None,
        window_end=aligned.times[-1] if n else None,
    )
    if aligned.missing_history or n < cfg.min_observations:
        return VarResult(
            **base,
            var_try=None,
            es_try=None,
            observations=n,
            insufficient_data=True,
            missing_history=aligned.missing_history,
            stale_inputs=frozenset(stale_inputs),
            details={"min_observations": cfg.min_observations},
            **window,
        )

    w = {a: float(exposed[a].exposure_try) for a in sorted(exposed)}
    details: dict[str, object] = {
        "exposures_try": {a: str(exposed[a].exposure_try) for a in sorted(exposed)},
    }

    if method == "historical":
        pnl = [
            math.fsum(
                w[a] * math.expm1(scale * aligned.returns[a][i]) for a in sorted(w)
            )
            for i in range(n)
        ]
        var_f, es_f = historical_var_es([-x for x in pnl], cfg.confidence)
        k = _quantile_index(n, cfg.confidence)
        details["tail_rank"] = k
        details["tail_size"] = n - k + 1
        details["worst_loss_try"] = str(_q(-min(pnl), cfg.money_quantum))
    else:
        if method == "parametric":
            cov = sample_covariance(aligned)
        else:
            cov = ewma_covariance(aligned, float(cfg.ewma_lambda))
            details["ewma_lambda"] = str(cfg.ewma_lambda)
        sigma = math.sqrt(portfolio_variance(w, cov)) * scale
        var_f, es_f = parametric_var_es(sigma, cfg.confidence)
        details["portfolio_sigma_try"] = str(_q(sigma, cfg.money_quantum))
        details["z_score"] = str(_q(NormalDist().inv_cdf(float(cfg.confidence)), cfg.ratio_quantum))
        details["asset_volatility_per_period"] = {
            a: str(_q(math.sqrt(max(cov[(a, a)], 0.0)), cfg.ratio_quantum)) for a in sorted(w)
        }

    return VarResult(
        **base,
        var_try=_q(var_f, cfg.money_quantum),
        es_try=_q(es_f, cfg.money_quantum),
        observations=n,
        stale_inputs=frozenset(stale_inputs),
        details=details,
        **window,
    )


def ewma_volatility(
    asset: str,
    series: Iterable[tuple[datetime, Decimal]],
    as_of: datetime,
    config: MarketRiskConfig | None = None,
) -> EwmaVolatility:
    """Current RiskMetrics EWMA volatility of one asset's TRY log returns.

    `volatility_horizon` applies sqrt-of-time scaling to the VaR horizon and
    `volatility_annualized` to `annualization_days` (crypto trades 365 days a year).
    """
    cfg = config or MarketRiskConfig()
    cutoff = parse_aware_utc(as_of, "as_of")
    name = asset.strip().upper()
    window_start = cutoff - timedelta(days=cfg.lookback_days)
    closes = resample_closes(series, cfg.sample_period_minutes, cutoff, asset=name)
    rets = [(t, r) for t, r in log_returns(closes, cfg.sample_period_minutes) if t > window_start]
    n = len(rets)
    if n < cfg.min_observations:
        return EwmaVolatility(
            asset=name,
            as_of=cutoff,
            ewma_lambda=cfg.ewma_lambda,
            observations=n,
            sample_period_minutes=cfg.sample_period_minutes,
            volatility_per_period=None,
            volatility_horizon=None,
            volatility_annualized=None,
            last_return_time=rets[-1][0] if rets else None,
            insufficient_data=True,
        )
    var_path = ewma_variance([r for _t, r in rets], float(cfg.ewma_lambda))
    sigma = math.sqrt(var_path[-1])
    periods_per_year = cfg.annualization_days * 1440 / cfg.sample_period_minutes
    return EwmaVolatility(
        asset=name,
        as_of=cutoff,
        ewma_lambda=cfg.ewma_lambda,
        observations=n,
        sample_period_minutes=cfg.sample_period_minutes,
        volatility_per_period=_q(sigma, cfg.ratio_quantum),
        volatility_horizon=_q(sigma * _time_scale(cfg), cfg.ratio_quantum),
        volatility_annualized=_q(sigma * math.sqrt(periods_per_year), cfg.ratio_quantum),
        last_return_time=rets[-1][0],
    )


def compute_market_risk(
    snapshot: ValuationSnapshot,
    price_history: Mapping[str, Iterable[tuple[datetime, Decimal]]],
    config: MarketRiskConfig | None = None,
) -> MarketRiskReport:
    """Full FR-5.1 market risk report at `snapshot.as_of` (hourly batch entry point)."""
    cfg = config or load_market_risk_config()
    history = {
        k.strip().upper(): list(v) for k, v in sorted(price_history.items())
    }
    positions = net_open_positions(snapshot)
    exposed = sorted(a for a, p in positions.positions.items() if p.exposure_try != _ZERO)
    aligned = (
        aligned_log_returns(
            history,
            exposed,
            sample_period_minutes=cfg.sample_period_minutes,
            lookback_days=cfg.lookback_days,
            as_of=snapshot.as_of,
        )
        if exposed
        else None
    )
    results = {
        m: compute_var(positions, history, m, cfg, aligned=aligned) for m in cfg.methods
    }
    vols = {
        asset: ewma_volatility(asset, series, snapshot.as_of, cfg)
        for asset, series in history.items()
        if asset != BASE_CURRENCY
    }
    stale: set[str] = set(positions.stale_inputs)
    for r in results.values():
        stale.update(r.stale_inputs)
    return MarketRiskReport(
        as_of=snapshot.as_of,
        net_open_positions=positions,
        var=results,
        ewma_volatility=vols,
        config=cfg,
        stale_inputs=frozenset(stale),
        partial=positions.partial,
    )
