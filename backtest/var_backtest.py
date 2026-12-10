"""VaR backtest (FR-9.2): daily 99 % VaR vs realised next-day P&L, Kupiec POF, Basel zones.

For every test day ``t`` the house's (static) net open position is valued at the day-``t``
close and `risk.market.compute_market_risk` produces historical, parametric and EWMA 1-day
VaR from the history up to ``t`` (daily closes, `lookback_days` window). The realised P&L
is the hypothetical (static-portfolio) next-day change ``Σ q_a (p_{a,t+1} − p_{a,t})``; an
exceedance is ``−P&L > VaR``.

* Kupiec (1995) proportion-of-failures test:
  ``LR = −2 ln[(1−p)^{n−x} p^x] + 2 ln[(1−x/n)^{n−x} (x/n)^x]`` ~ χ²(1);
  reject at 95 % when ``LR > 3.841`` (p-value < 0.05).
* Basel traffic light (250 observations, 99 %): green 0–4, yellow 5–9, red ≥ 10
  exceedances; other sample sizes use the binomial cumulative probability cut-offs
  (green < 95 %, yellow < 99.99 %, red otherwise).
"""

from __future__ import annotations

import bisect
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from backtest.archive_data import archive_daily_series
from backtest.history import long_daily_series
from risk.market import compute_market_risk
from risk.market_models import MarketRiskConfig
from simulator.models import ScenarioConfig, load_scenario
from valuation.models import AssetValuation, ValuationSnapshot

logger = logging.getLogger(__name__)
CHI2_1_95 = 3.841458820694124
METHODS = ("historical", "parametric", "parametric_ewma")
# Static house net open position of the seed balance sheet (seed.yaml equity column).
SEED_HOUSE_POSITION: dict[str, Decimal] = {
    "BTC": Decimal("10"), "ETH": Decimal("50"), "USDT": Decimal("200000"),
    "USDC": Decimal("100000"), "SOL": Decimal("0"), "FTT": Decimal("10000"),
}


# --------------------------------------------------------------------------------------
# Statistics
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class KupiecResult:
    n: int
    exceedances: int
    expected: float
    p: float
    lr: float
    p_value: float
    reject: bool  # at 95 %

    def to_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "exceedances": self.exceedances,
            "expected": round(self.expected, 4),
            "failure_rate": round(self.exceedances / self.n, 6) if self.n else None,
            "p": self.p,
            "lr": round(self.lr, 6),
            "p_value": round(self.p_value, 6),
            "reject_95": self.reject,
        }


def _xlogy(x: float, y: float) -> float:
    return 0.0 if x == 0 else x * math.log(y)


def kupiec_pof(n: int, x: int, p: float = 0.01) -> KupiecResult:
    """Kupiec proportion-of-failures likelihood-ratio test (χ²(1), 95 %)."""
    if n <= 0 or not 0 <= x <= n:
        raise ValueError("need n > 0 and 0 <= x <= n")
    if not 0 < p < 1:
        raise ValueError("p must be in (0, 1)")
    phat = x / n
    ll_null = _xlogy(n - x, 1 - p) + _xlogy(x, p)
    ll_alt = _xlogy(n - x, 1 - phat) + _xlogy(x, phat)
    lr = max(0.0, -2.0 * (ll_null - ll_alt))
    p_value = math.erfc(math.sqrt(lr / 2.0))  # survival of χ²(1)
    return KupiecResult(n, x, n * p, p, lr, p_value, lr > CHI2_1_95)


def binom_cdf(x: int, n: int, p: float) -> float:
    return math.fsum(math.comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(x + 1))


def basel_zone(exceedances: int, n: int = 250, p: float = 0.01) -> str:
    """Basel traffic-light zone; exact 250×99 % table, binomial cut-offs otherwise."""
    if n == 250 and abs(p - 0.01) < 1e-12:
        return "green" if exceedances <= 4 else ("yellow" if exceedances <= 9 else "red")
    cdf = binom_cdf(exceedances, n, p)
    if cdf < 0.95:
        return "green"
    return "yellow" if cdf < 0.9999 else "red"


# --------------------------------------------------------------------------------------
# Backtest
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VarObservation:
    day: date  # VaR estimated at the close of `day`; P&L realised over the next day
    var_try: Mapping[str, Decimal | None]
    pnl_try: Decimal
    crisis: bool

    def exceeded(self, method: str) -> bool | None:
        v = self.var_try.get(method)
        return None if v is None else (-self.pnl_try > v)


@dataclass
class VarBacktestResult:
    source: str
    start: date
    end: date
    lookback_days: int
    confidence: Decimal
    position: Mapping[str, Decimal]
    observations: list[VarObservation] = field(default_factory=list)
    crisis_days: set[date] = field(default_factory=set)

    def summary(self) -> dict[str, Any]:
        p = float(1 - self.confidence)
        out: dict[str, Any] = {}
        for m in METHODS:
            valid = [o for o in self.observations if o.var_try.get(m) is not None]
            exc = [o for o in valid if o.exceeded(m)]
            last = valid[-250:]
            exc_last = sum(1 for o in last if o.exceeded(m))
            crisis = [o for o in valid if o.crisis]
            out[m] = {
                "n": len(valid),
                "exceedances": len(exc),
                "kupiec": kupiec_pof(len(valid), len(exc), p).to_dict() if valid else None,
                "basel_window": len(last),
                "basel_exceedances": exc_last,
                "basel_zone": basel_zone(exc_last, len(last), p) if last else None,
                "crisis_days": len(crisis),
                "crisis_exceedances": sum(1 for o in crisis if o.exceeded(m)),
                "exceedance_days": [o.day.isoformat() for o in exc],
            }
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "lookback_days": self.lookback_days,
            "confidence": str(self.confidence),
            "position": {k: str(v) for k, v in sorted(self.position.items())},
            "summary": self.summary(),
            "observations": [
                {
                    "day": o.day.isoformat(),
                    "pnl_try": str(o.pnl_try),
                    "crisis": o.crisis,
                    **{f"var_{m}": (None if o.var_try.get(m) is None else str(o.var_try[m]))
                       for m in METHODS},
                }
                for o in self.observations
            ],
        }


def _snapshot(day_time: datetime, prices: Mapping[str, Decimal],
              position: Mapping[str, Decimal]) -> ValuationSnapshot:
    zero = Decimal("0")
    by_asset = {}
    for a, q in sorted(position.items()):
        px = prices[a]
        by_asset[a] = AssetValuation(
            asset=a, price_try=px, assets_qty=q, assets_try=q * px, liabilities_qty=zero,
            liabilities_try=zero, house_equity_qty=q, house_equity_try=q * px,
            net_open_position_qty=q, net_open_position_try=q * px,
        )
    return ValuationSnapshot(
        as_of=day_time, ledger_watermark=day_time, max_entry_id=0,
        total_assets_try=zero, customer_liabilities_try=zero, house_equity_try=zero,
        by_location={}, by_asset=by_asset, by_counterparty={},
    )


def run_var_backtest(
    series: Mapping[str, Sequence[tuple[datetime, Decimal]]],
    *,
    position: Mapping[str, Decimal] = SEED_HOUSE_POSITION,
    lookback_days: int = 250,
    confidence: Decimal = Decimal("0.99"),
    crisis_days: Iterable[date] = (),
    source: str = "synthetic",
    min_observations: int = 30,
) -> VarBacktestResult:
    """Daily VaR backtest over aligned daily close `series` (asset -> [(t, TRY price)])."""
    assets = sorted(a for a in position if a in series)
    pos = {a: position[a] for a in assets}
    times = [t for t, _ in series[assets[0]]]
    idx = {a: {t: p for t, p in series[a]} for a in assets}
    cfg = MarketRiskConfig(
        sample_period_minutes=1440,
        lookback_days=lookback_days,
        min_observations=min_observations,
        confidence=confidence,
    )
    crisis = set(crisis_days)
    result = VarBacktestResult(
        source=source, start=times[lookback_days].date(), end=times[-1].date(),
        lookback_days=lookback_days, confidence=confidence, position=pos, crisis_days=crisis,
    )
    for i in range(lookback_days, len(times) - 1):
        t, t1 = times[i], times[i + 1]
        prices = {a: idx[a][t] for a in assets}
        hist = {}
        for a in assets:
            pts = series[a]
            k = bisect.bisect_right([x for x, _ in pts], t)
            hist[a] = list(pts[max(0, k - lookback_days - 2):k])
        report = compute_market_risk(_snapshot(t, prices, pos), hist, cfg)
        pnl = sum((pos[a] * (idx[a][t1] - idx[a][t]) for a in assets), Decimal("0"))
        result.observations.append(
            VarObservation(
                day=t.date(),
                var_try={m: report.var[m].var_try for m in METHODS if m in report.var},
                pnl_try=pnl.quantize(Decimal("0.01")),
                crisis=t1.date() in crisis,
            )
        )
    return result


def synthetic_var_backtest(
    start: date,
    end: date,
    *,
    seed: int = 42,
    lookback_days: int = 250,
    confidence: Decimal = Decimal("0.99"),
    crisis_scenarios: Sequence[ScenarioConfig] | None = None,
) -> VarBacktestResult:
    """VaR backtest on the flagged synthetic long series (archive unavailable)."""
    scs = (
        list(crisis_scenarios)
        if crisis_scenarios is not None
        else [load_scenario(n) for n in ("luna", "ftx", "usdc")]
    )
    series, crisis_days = long_daily_series(start, end, seed=seed, crisis_scenarios=scs)
    return run_var_backtest(
        series, lookback_days=lookback_days, confidence=confidence,
        crisis_days=crisis_days,
        source=f"synthetic_garch_t4(seed={seed}) + crisis curves {[s.name for s in scs]}",
    )


def scenario_crisis_days(scenarios: Sequence[ScenarioConfig]) -> set[date]:
    """P&L dates whose 1-day interval [d-1, d] lies inside a crisis replay window."""
    out: set[date] = set()
    for sc in scenarios:
        days = (sc.end_time - sc.start_time).days
        for k in range(1, days + 1):
            out.add((sc.start_time + timedelta(days=k)).date())
    return out


def archive_var_backtest(
    start: date,
    end: date,
    cache_dir: Path,
    *,
    allow_download: bool = True,
    lookback_days: int = 250,
    confidence: Decimal = Decimal("0.99"),
    crisis_scenarios: Sequence[ScenarioConfig] | None = None,
) -> VarBacktestResult:
    """VaR backtest on real Binance daily closes (raises if the archive is unavailable)."""
    scs = (
        list(crisis_scenarios)
        if crisis_scenarios is not None
        else [load_scenario(n) for n in ("luna", "ftx", "usdc")]
    )
    daily = archive_daily_series(start, end, cache_dir, allow_download=allow_download)
    filled = ", ".join(f"{a}: {n} gün" for a, n in sorted(daily.filled_days.items()) if n)
    return run_var_backtest(
        daily.series, lookback_days=lookback_days, confidence=confidence,
        crisis_days=scenario_crisis_days(scs),
        source=daily.source + (f"; doldurulan/ileri taşınan: {filled}" if filled else ""),
    )


def var_backtest(
    start: date,
    end: date,
    *,
    cache_dir: Path,
    allow_download: bool,
    seed: int = 42,
    lookback_days: int = 250,
    confidence: Decimal = Decimal("0.99"),
) -> VarBacktestResult:
    """Real archive first; seed-deterministic synthetic series if it cannot be loaded."""
    try:
        return archive_var_backtest(
            start, end, cache_dir, allow_download=allow_download,
            lookback_days=lookback_days, confidence=confidence,
        )
    except Exception as exc:  # noqa: BLE001 - offline -> flagged synthetic series
        logger.warning("daily archive unavailable (%s); synthetic VaR backtest", exc)
        return synthetic_var_backtest(
            start, end, seed=seed, lookback_days=lookback_days, confidence=confidence
        )
