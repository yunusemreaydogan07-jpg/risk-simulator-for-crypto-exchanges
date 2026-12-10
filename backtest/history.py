"""Seed-deterministic synthetic price histories for the backtest (NFR-3, NFR-11).

The data.binance.vision archive is the preferred source; when it is not cached (and the
network is blocked) two synthetic substitutes are used and always flagged in the results:

* `pre_scenario_history`: hourly TRY price path for the `days` before a replay starts,
  ending exactly at the scenario's first price frame (feeds RiskEngine.price_history so
  the in-replay VaR has a window, ADR-0005 `replay` profile).
* `long_daily_series`: ~500 daily closes (Nov 2021 – Mar 2023) with GARCH(1,1) volatility
  clustering, Student-t(4) shocks and a common crypto factor; the LUNA, FTX and USDC
  windows are replaced by the daily moves of `SyntheticCrisisPriceSeries` so crisis
  exceedances can be counted (FR-9.2).

Randomness: SHA-256 of `(seed, key, index)` -> uniform -> `NormalDist.inv_cdf`; a value
depends only on its key, never on call order. Floats are used for the return model only;
emitted prices are `Decimal` quantized to 1e-8.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from statistics import NormalDist

from simulator.archive import SyntheticCrisisPriceSeries
from simulator.models import ScenarioConfig

UTC = timezone.utc
PRICE_Q = Decimal("0.00000001")
_ND = NormalDist()

# Daily volatility assumptions (2021–2023 crypto regime; ADR-0005 calibration ranges).
DAILY_VOL: dict[str, float] = {
    "BTC": 0.035, "ETH": 0.045, "SOL": 0.065, "FTT": 0.06, "LUNA": 0.07,
    "USDC": 0.0008, "UST": 0.002, "USDT": 0.006,  # USDT = USDT/TRY
}
FACTOR_LOADING: dict[str, float] = {
    "BTC": 0.85, "ETH": 0.85, "SOL": 0.75, "FTT": 0.65, "LUNA": 0.7,
}
# Anchor levels at the start of the long series (USDT; USDT -> TRY per USDT).
LONG_START_USDT: dict[str, str] = {
    "BTC": "61000", "ETH": "4300", "SOL": "200", "FTT": "55", "USDC": "1.0000",
    "USDT": "9.70",
}
# TRY depreciation drift of USDT/TRY (≈ 9.7 → 19 over 17 months).
USDT_TRY_DAILY_DRIFT = 0.0013


def hash_uniform(seed: int, key: str, index: int) -> float:
    digest = hashlib.sha256(f"{seed}|{key}|{index}".encode()).digest()
    # 53 bits -> (0, 1), never exactly 0 or 1.
    return (int.from_bytes(digest[:7], "big") >> 3) / float(1 << 53) + 2.0**-54


def hash_normal(seed: int, key: str, index: int) -> float:
    return _ND.inv_cdf(hash_uniform(seed, key, index))


def student_t(seed: int, key: str, index: int, nu: int = 4) -> float:
    """Unit-variance Student-t(nu) draw."""
    z = hash_normal(seed, key, index)
    chi2 = sum(hash_normal(seed, f"{key}|chi", index * nu + k) ** 2 for k in range(nu))
    return z / math.sqrt(chi2 / nu) * math.sqrt((nu - 2) / nu)


def _d(x: float) -> Decimal:
    return Decimal(repr(x)).quantize(PRICE_Q, rounding=ROUND_HALF_EVEN)


# --------------------------------------------------------------------------------------
# Pre-scenario hourly history (replay VaR window)
# --------------------------------------------------------------------------------------


def pre_scenario_history(
    end_time: datetime,
    start_prices_usdt: Mapping[str, Decimal],
    usdt_try: Decimal,
    *,
    days: int,
    sample_minutes: int = 60,
    seed: int = 42,
) -> dict[str, list[tuple[datetime, Decimal]]]:
    """Hourly TRY closes over `[end_time - days, end_time]`, ending at the given prices.

    Walks backwards from the scenario's first frame with a common crypto factor, so the
    last point equals `start_price_usdt × usdt_try` exactly. USDT's series is USDT/TRY.
    """
    steps = days * 1440 // sample_minutes
    scale = math.sqrt(sample_minutes / 1440)
    fx_path = [float(usdt_try)]
    for i in range(steps):
        r = DAILY_VOL["USDT"] * scale * hash_normal(seed, "pre|USDT", i)
        fx_path.append(fx_path[-1] / math.exp(r))
    fx_path.reverse()  # oldest first, last == usdt_try

    out: dict[str, list[tuple[datetime, Decimal]]] = {}
    times = [end_time - timedelta(minutes=sample_minutes * (steps - i)) for i in range(steps + 1)]
    for asset in sorted(start_prices_usdt):
        if asset in ("TRY", "USDT"):
            continue
        vol = DAILY_VOL.get(asset, 0.05) * scale
        beta = FACTOR_LOADING.get(asset, 0.0)
        path = [float(start_prices_usdt[asset])]
        for i in range(steps):
            m = hash_normal(seed, "pre|factor", i)
            e = hash_normal(seed, f"pre|{asset}", i)
            z = beta * m + math.sqrt(1 - beta * beta) * e
            path.append(path[-1] / math.exp(vol * z))
        path.reverse()
        series = [(t, _d(p * fx)) for t, p, fx in zip(times, path, fx_path)]
        series[-1] = (times[-1], (start_prices_usdt[asset] * usdt_try).quantize(PRICE_Q))
        out[asset] = series
    out["USDT"] = [(t, _d(fx)) for t, fx in zip(times, fx_path)]
    out["USDT"][-1] = (times[-1], usdt_try.quantize(PRICE_Q))
    return out


# --------------------------------------------------------------------------------------
# Long daily series (VaR backtest)
# --------------------------------------------------------------------------------------


def _crisis_daily_returns(
    scenarios: Sequence[ScenarioConfig], seed: int
) -> dict[tuple[date, str], float]:
    """Daily log returns of each crisis' synthetic curve, keyed by (day, asset)."""
    out: dict[tuple[date, str], float] = {}
    for sc in scenarios:
        series = SyntheticCrisisPriceSeries(sc, seed=seed)
        days = (sc.end_time - sc.start_time).days
        for k in range(1, days + 1):
            t0 = sc.start_time + timedelta(days=k - 1)
            t1 = min(sc.start_time + timedelta(days=k), sc.end_time - timedelta(minutes=1))
            f0, f1 = series.get_frame(t0), series.get_frame(t1)
            for (asset, quote), p1 in f1.prices.items():
                p0 = f0.prices.get((asset, quote))
                if p0 is None or p0 <= 0 or p1 <= 0:
                    continue
                key = "USDT" if (asset, quote) == ("USDT", "TRY") else asset
                if quote == "USDT" or key == "USDT":
                    # return from day t0 00:00 to the next day's 00:00 close
                    out[((t0 + timedelta(days=1)).date(), key)] = math.log(float(p1) / float(p0))
    return out


def long_daily_series(
    start: date,
    end: date,
    *,
    seed: int = 42,
    crisis_scenarios: Sequence[ScenarioConfig] = (),
) -> tuple[dict[str, list[tuple[datetime, Decimal]]], set[date]]:
    """Daily 00:00 UTC TRY closes for BTC/ETH/SOL/FTT/USDC/USDT from `start` to `end`.

    Returns (series, crisis_days): `crisis_days` are the days whose returns come from the
    crisis curves. Volatility follows GARCH(1,1) (alpha 0.08, beta 0.90) around each
    asset's daily vol with Student-t(4) shocks and a common crypto factor.
    """
    crisis = _crisis_daily_returns(crisis_scenarios, seed)
    crisis_days = {d for d, _a in crisis}
    n = (end - start).days
    assets = sorted(LONG_START_USDT)
    level = {a: math.log(float(LONG_START_USDT[a])) for a in assets}
    var = {a: DAILY_VOL[a] ** 2 for a in assets}
    alpha, beta_g = 0.08, 0.90
    out: dict[str, list[tuple[datetime, Decimal]]] = {a: [] for a in assets}
    usdt_levels: list[float] = []

    def stamp(day: date) -> datetime:
        return datetime.combine(day, time(0), tzinfo=UTC)

    for i in range(n + 1):
        day = start + timedelta(days=i)
        if i > 0:
            m = student_t(seed, "long|factor", i)
            for a in assets:
                if (day, a) in crisis:
                    r = crisis[(day, a)]
                else:
                    b = FACTOR_LOADING.get(a, 0.0)
                    e = student_t(seed, f"long|{a}", i)
                    z = b * m + math.sqrt(1 - b * b) * e
                    r = math.sqrt(var[a]) * z
                    if a == "USDT":
                        r += USDT_TRY_DAILY_DRIFT
                    if a == "USDC":
                        r = -0.5 * (level[a]) + r  # mean-revert to the 1.0 peg
                omega = DAILY_VOL[a] ** 2 * (1 - alpha - beta_g)
                var[a] = omega + alpha * r * r + beta_g * var[a]
                level[a] += r
        usdt_levels.append(math.exp(level["USDT"]))
        fx = usdt_levels[-1]
        for a in assets:
            px = math.exp(level[a]) if a == "USDT" else math.exp(level[a]) * fx
            out[a].append((stamp(day), _d(px)))
    return out, crisis_days
