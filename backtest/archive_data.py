"""Real price data for the backtest from data.binance.vision (NFR-11; PLAN §3 Hafta 6).

Three uses, all cached under `data/cache` (gitignored) and fetched once:

* **Scenario 1m klines** via `simulator.archive.BinanceArchiveFetcher.fetch_scenario`
  (`data/cache/<scenario>/<SYMBOL>-1m-<day>.csv`), replayed by `CachedPriceSeries`.
  `GapFilledPriceSeries` fills pairs that the archive does not cover at an epoch (USDCUSDT
  was not listed on Binance spot between 2022-09 and 2023-03-11 14:00 UTC) from the
  offline `SyntheticCrisisPriceSeries` for that pair only, and records the filled spans.
* **Hourly closes** before each scenario (monthly 1h archives, `data/cache/history/`)
  preloaded into `RiskEngine.price_history` so the in-replay VaR/ES has its window.
* **Daily closes** (monthly 1d archives) for the 2021-08 – 2023-03 VaR backtest.

Binance kline rows are stamped with the candle OPEN time while the price is the CLOSE;
for 1h / 1d candles that would leak up to a day of future into the VaR history, so this
module re-stamps every hourly/daily close at the candle's close boundary (open + interval).
"""

from __future__ import annotations

import bisect
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from simulator.archive import (
    BinanceArchiveFetcher,
    CachedPriceSeries,
    SyntheticCrisisPriceSeries,
    _cache_covers,
    _split_pair,
    load_price_csv,
)
from simulator.models import PriceFrame, ScenarioConfig

logger = logging.getLogger(__name__)

UTC = timezone.utc
PRICE_Q = Decimal("0.00000001")
MONTHLY_KLINE_URL = (
    "https://data.binance.vision/data/spot/monthly/klines/{symbol}/{interval}/"
    "{symbol}-{interval}-{date:.7}.zip"  # `{date:.7}` -> "YYYY-MM" of the month's 1st day
)
INTERVALS: dict[str, timedelta] = {"1h": timedelta(hours=1), "1d": timedelta(days=1)}
Pair = tuple[str, str]
Series = list[tuple[datetime, Decimal]]


# --------------------------------------------------------------------------------------
# Scenario archives (1m)
# --------------------------------------------------------------------------------------


def ensure_scenario_archive(
    scenario: ScenarioConfig, cache_dir: Path, *, allow_download: bool
) -> tuple[bool, list[str]]:
    """Make sure the scenario's 1m CSVs are cached; returns (covers, notes)."""
    notes: list[str] = []
    scenario_dir = Path(cache_dir) / scenario.name
    if not _cache_covers(scenario, scenario_dir) or allow_download:
        if allow_download:
            try:
                with BinanceArchiveFetcher(cache_dir) as fetcher:
                    fetcher.fetch_scenario(scenario)  # idempotent: cached days are skipped
            except Exception as exc:  # noqa: BLE001 - network / proxy -> synthetic fallback
                notes.append(f"archive download failed ({type(exc).__name__}: {exc})")
                logger.warning("archive download failed for %s: %s", scenario.name, exc)
    return _cache_covers(scenario, scenario_dir), notes


@dataclass
class GapFilledPriceSeries:
    """`CachedPriceSeries` + per-pair synthetic fill where the archive has no data yet.

    A pair is filled only while the archive has no observation at or before the epoch
    (listing gaps); after the first archive point `CachedPriceSeries` forward-fills as
    usual. Filled pairs are flagged `derived` in the frame and every filled span is kept
    in `filled_spans` for the results.
    """

    cached: CachedPriceSeries
    synthetic: SyntheticCrisisPriceSeries
    source: str = "binance_archive"
    filled_spans: dict[str, list[datetime]] = field(default_factory=dict)

    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        frame = self.cached.get_frame(epoch_time)
        prices = dict(frame.prices)
        derived = set(frame.derived_pairs)
        for pair in self.cached.pairs:
            if pair in prices or pair not in self.synthetic._curves:
                continue
            prices[pair] = self.synthetic.price(pair, frame.epoch_time)
            derived.add(pair)
            span = self.filled_spans.setdefault(f"{pair[0]}/{pair[1]}", [])
            if len(span) < 2:
                span.append(frame.epoch_time)
            else:
                span[1] = frame.epoch_time
        return PriceFrame(frame.epoch_time, prices, frozenset(derived), source=self.source)

    def describe_fills(self) -> list[str]:
        out = []
        for pair, span in sorted(self.filled_spans.items()):
            first, last = span[0], span[-1]
            out.append(
                f"{pair}: Binance arşivinde veri yok {first:%Y-%m-%d %H:%M} – "
                f"{last:%Y-%m-%d %H:%M} UTC; bu aralık `SyntheticCrisisPriceSeries` "
                "eğrisiyle dolduruldu"
            )
        return out


def scenario_price_series(
    scenario: ScenarioConfig, cache_dir: Path, *, allow_download: bool, seed: int
) -> tuple[Any, str, list[str]]:
    """(price series, source label, notes): archive (+gap fill) or offline synthetic."""
    covers, notes = ensure_scenario_archive(scenario, cache_dir, allow_download=allow_download)
    synthetic = SyntheticCrisisPriceSeries(scenario, seed=seed)
    if not covers:
        notes.append("archive not cached/complete; offline synthetic prices used")
        return synthetic, "synthetic", notes
    cached = CachedPriceSeries(scenario, cache_dir)
    missing = [
        f"{a}/{q}" for a, q in cached.pairs
        if not cached.has_series((a, q)) and f"{a}/{q}" not in scenario.fallback_prices_usdt
    ]
    if missing:
        notes.append(f"archive pairs without any data: {missing}")
    return GapFilledPriceSeries(cached, synthetic), "binance_archive", notes


# --------------------------------------------------------------------------------------
# Monthly hourly / daily closes
# --------------------------------------------------------------------------------------


class MonthlyKlineFetcher(BinanceArchiveFetcher):
    """`BinanceArchiveFetcher` on the monthly archives (`fetch_day` with a month's 1st)."""

    def __init__(self, cache_dir: Path | str, interval: str, **kwargs: Any) -> None:
        if interval not in INTERVALS:
            raise ValueError(f"interval must be one of {sorted(INTERVALS)}")
        self.interval = interval
        super().__init__(
            cache_dir,
            url_template=MONTHLY_KLINE_URL.replace("{interval}", interval),
            **kwargs,
        )

    def csv_path(self, scenario_name: str, symbol: str, day: date) -> Path:
        return (
            self.cache_dir / scenario_name
            / f"{symbol.upper()}-{self.interval}-{day.isoformat()[:7]}.csv"
        )


def months_between(start: date, end: date) -> list[date]:
    """First days of every month touched by [start, end]."""
    out = []
    cur = date(start.year, start.month, 1)
    while cur <= end:
        out.append(cur)
        cur = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
    return out


def load_closes(
    cache_dir: Path,
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    allow_download: bool,
) -> Series:
    """Candle closes of `symbol` re-stamped at their close boundary, within [start, end].

    Missing months (404 = not listed) are skipped silently; the caller fills gaps.
    """
    step = INTERVALS[interval]
    out: dict[datetime, Decimal] = {}
    with MonthlyKlineFetcher(cache_dir, interval) as fetcher:
        for month in months_between((start - step).date(), end.date()):
            path = fetcher.csv_path("history", symbol, month)
            if not path.exists():
                if not allow_download:
                    continue
                path = fetcher.fetch_day("history", symbol, month, optional=True)
                if path is None:
                    continue
            for t_open, px in load_price_csv(path):
                t = t_open + step
                if start <= t <= end:
                    out[t] = px
    return sorted(out.items())


def _asof(series: Series, times: list[datetime], t: datetime) -> Decimal | None:
    k = bisect.bisect_right(times, t) - 1
    return series[k][1] if k >= 0 else None


def compose_try_closes(
    usdt_closes: Mapping[str, Series],
    usdt_try: Series,
    grid: Sequence[datetime],
    *,
    constants_usdt: Mapping[str, Decimal] | None = None,
    factors: Mapping[str, Decimal] | None = None,
) -> tuple[dict[str, Series], dict[str, int]]:
    """TRY closes on `grid`: ``ASSET/USDT × f_asset × USDT/TRY × f_usdt`` (as-of joins).

    Assets without an observation at a grid point use `constants_usdt` (the scenario's
    fallback peg price) if given, else are skipped there. Returns (series, filled counts).
    `factors` are the replay's re-basing factors keyed by asset ("USDT" for USDT/TRY).
    """
    factors = factors or {}
    constants = constants_usdt or {}
    fx_times = [t for t, _ in usdt_try]
    f_fx = factors.get("USDT", Decimal(1))
    out: dict[str, Series] = {}
    filled: dict[str, int] = {}
    idx = {a: [t for t, _ in s] for a, s in usdt_closes.items()}
    for t in grid:
        fx = _asof(usdt_try, fx_times, t)
        if fx is None:
            continue
        fx = fx * f_fx
        out.setdefault("USDT", []).append((t, fx.quantize(PRICE_Q)))
        for a in sorted(set(usdt_closes) | set(constants)):
            px = _asof(usdt_closes[a], idx[a], t) if a in usdt_closes else None
            if px is None:
                if a not in constants:
                    continue
                px = constants[a]
                filled[a] = filled.get(a, 0) + 1
            px = px * factors.get(a, Decimal(1))
            out.setdefault(a, []).append((t, (px * fx).quantize(PRICE_Q)))
    return out, filled


def archive_pre_scenario_history(
    scenario: ScenarioConfig,
    cache_dir: Path,
    *,
    days: int,
    sample_minutes: int,
    factors: Mapping[str, Decimal],
    allow_download: bool,
) -> tuple[dict[str, Series], list[str]]:
    """Real hourly TRY closes for the `days` before the scenario start (re-based).

    Only `archive_pairs` are fetched; fallback pairs (e.g. USDC/USDT 1.0000 in 2022) are
    held at their fallback price, as in the replay frames.
    """
    if sample_minutes != 60:
        raise ValueError("archive history is hourly; use the `replay` market-risk profile")
    end = scenario.start_time
    start = end - timedelta(days=days)
    grid = [start + timedelta(hours=i) for i in range(days * 24)]  # ends 1 h before t0
    usdt: dict[str, Series] = {}
    fx: Series = []
    notes: list[str] = []
    for key, symbol in sorted(scenario.archive_pairs.items()):
        pair = _split_pair(key)
        closes = load_closes(cache_dir, symbol, "1h", start - timedelta(hours=1), end,
                             allow_download=allow_download)
        if pair == ("USDT", "TRY"):
            fx = closes
        elif pair[1] == "USDT":
            usdt[pair[0]] = closes
        if not closes:
            notes.append(f"{symbol} 1h: no archive data before {end:%Y-%m-%d}")
    if not fx:
        raise ValueError("USDTTRY hourly history unavailable")
    constants = {
        _split_pair(k)[0]: v for k, v in scenario.fallback_prices_usdt.items()
        if _split_pair(k)[1] == "USDT"
    }
    # A stablecoin archive pair with no history (USDCUSDT unlisted 2022-09 .. 2023-03-11)
    # is held at its peg before the scenario.
    for a, peg in DAILY_CONSTANTS.items():
        if a in usdt and not usdt[a]:
            constants.setdefault(a, peg)
            del usdt[a]
    hist, filled = compose_try_closes(usdt, fx, grid, constants_usdt=constants, factors=factors)
    for a, n in sorted(filled.items()):
        notes.append(f"{a}: {n} saatlik geçmiş noktası arşivde yok → sabit {constants[a]} USDT")
    return hist, notes


# --------------------------------------------------------------------------------------
# Daily series for the VaR backtest
# --------------------------------------------------------------------------------------

DAILY_SYMBOLS: dict[str, str] = {
    "BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", "FTT": "FTTUSDT",
    "USDC": "USDCUSDT",
}
# USDC/USDT was not listed on Binance spot from 2022-09 to 2023-03-11: held at the peg.
DAILY_CONSTANTS: dict[str, Decimal] = {"USDC": Decimal("1.0000")}


@dataclass(frozen=True)
class DailyArchive:
    series: dict[str, Series]
    filled_days: dict[str, int]
    source: str


def archive_daily_series(
    start: date, end: date, cache_dir: Path, *, allow_download: bool
) -> DailyArchive:
    """Daily 00:00 UTC TRY closes (close of the previous UTC day) from the 1d archives."""
    t0 = datetime(start.year, start.month, start.day, tzinfo=UTC)
    t1 = datetime(end.year, end.month, end.day, tzinfo=UTC)
    grid = [t0 + timedelta(days=i) for i in range((t1 - t0).days + 1)]
    usdt = {
        a: load_closes(cache_dir, s, "1d", t0 - timedelta(days=1), t1,
                       allow_download=allow_download)
        for a, s in sorted(DAILY_SYMBOLS.items())
    }
    fx = load_closes(cache_dir, "USDTTRY", "1d", t0 - timedelta(days=1), t1,
                     allow_download=allow_download)
    if len(fx) < len(grid) // 2 or any(len(usdt[a]) < len(grid) // 2
                                       for a in ("BTC", "ETH")):
        raise ValueError("daily archive incomplete")
    usdc = dict(usdt.pop("USDC", []))
    hist, filled = compose_try_closes(usdt, fx, grid)
    # USDC: Binance close where listed, else the 1.0000 peg (no forward-fill of a stale
    # pre-delisting close).
    hist["USDC"] = [
        (t, (usdc.get(t, DAILY_CONSTANTS["USDC"]) * fx_t).quantize(PRICE_Q))
        for t, fx_t in hist["USDT"]
    ]
    filled["USDC"] = sum(1 for t, _ in hist["USDT"] if t not in usdc)
    # Other assets are forward-filled (as-of join) after their last Binance close, e.g.
    # FTTUSDT whose archive ends on 2022-11-15: count those days.
    for a, s in usdt.items():
        have = {t for t, _ in s}
        stale = sum(1 for t in grid if t not in have)
        if stale:
            filled[a] = stale
    return DailyArchive(
        series=hist,
        filled_days=filled,
        source="binance_archive(1d: " + ", ".join(sorted(DAILY_SYMBOLS.values())) + ", USDTTRY)",
    )


def preload_history(
    risk_price_history: Any, hist: Mapping[str, Iterable[tuple[datetime, Decimal]]]
) -> None:
    for asset, pts in sorted(hist.items()):
        risk_price_history.extend(asset, pts)
