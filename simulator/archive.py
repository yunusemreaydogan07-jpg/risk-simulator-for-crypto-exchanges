"""Price archive providers for scenario replay (SYSTEM_DESIGN.md §2.5, §2.6, NFR-11).

* `BinanceArchiveFetcher` downloads data.binance.vision daily 1m kline zips into
  `data/cache/{scenario}/{SYMBOL}-1m-{YYYY-MM-DD}.csv` (idempotent).
* `CachedPriceSeries` replays those CSVs with forward-fill, the `USD/TRY × USDT/USD`
  fallback for `USDT/TRY`, and configured fallback prices (flagged as derived).
* `SyntheticCrisisPriceSeries` is a fully offline, seed-deterministic `Decimal`
  price model so replay always works without internet.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import io
import logging
import zipfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

import httpx

from events.envelope import parse_aware_utc
from ingest.clients import _is_header_row, _parse_archive_row
from simulator.models import REPO_ROOT, PriceFrame, PriceSeriesProvider, ScenarioConfig

logger = logging.getLogger(__name__)

DEFAULT_CACHE_DIR = REPO_ROOT / "data" / "cache"
BINANCE_KLINE_URL = (
    "https://data.binance.vision/data/spot/daily/klines/{symbol}/1m/{symbol}-1m-{date}.zip"
)
USDT_TRY: tuple[str, str] = ("USDT", "TRY")
USD_TRY: tuple[str, str] = ("USD", "TRY")
USDT_USD: tuple[str, str] = ("USDT", "USD")
# Non-Binance series that may be dropped into the cache dir to back the USDT/TRY fallback.
FALLBACK_SOURCE_SYMBOLS: dict[str, tuple[str, str]] = {"USDTRY": USD_TRY, "USDTUSD": USDT_USD}

Pair = tuple[str, str]
Series = list[tuple[datetime, Decimal]]


class ArchiveFetchError(RuntimeError):
    """Raised when an archive download fails for a reason other than an optional 404."""


def _split_pair(key: str) -> Pair:
    base, _, quote = key.partition("/")
    if not base or not quote:
        raise ValueError(f"Pair key must look like 'BASE/QUOTE', got {key!r}")
    return base.strip().upper(), quote.strip().upper()


def scenario_days(scenario: ScenarioConfig) -> list[date]:
    """UTC calendar days touched by `[start_time, end_time)`."""
    first = scenario.start_time.date()
    last = (scenario.end_time - timedelta(microseconds=1)).date()
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


# --------------------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------------------


class BinanceArchiveFetcher:
    """Downloads daily Binance spot 1m klines and caches the extracted CSVs."""

    def __init__(
        self,
        cache_dir: Path | str = DEFAULT_CACHE_DIR,
        *,
        client: httpx.Client | None = None,
        url_template: str = BINANCE_KLINE_URL,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.url_template = url_template
        self._owns_client = client is None
        self.client = client if client is not None else httpx.Client(timeout=httpx.Timeout(30.0))

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def __enter__(self) -> BinanceArchiveFetcher:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def csv_path(self, scenario_name: str, symbol: str, day: date) -> Path:
        return self.cache_dir / scenario_name / f"{symbol.upper()}-1m-{day.isoformat()}.csv"

    def fetch_day(
        self,
        scenario_name: str,
        symbol: str,
        day: date,
        *,
        force: bool = False,
        optional: bool = True,
    ) -> Path | None:
        """Fetch one daily zip; return the CSV path, or None for an optional 404."""
        target = self.csv_path(scenario_name, symbol, day)
        if target.exists() and not force:
            return target

        url = self.url_template.format(symbol=symbol.upper(), date=day.isoformat())
        try:
            resp = self.client.get(url)
        except httpx.HTTPError as exc:
            raise ArchiveFetchError(f"Download failed for {url}: {exc}") from exc
        if resp.status_code == 404 and optional:
            logger.warning("archive not found (skipped): %s", url)
            return None
        if resp.status_code != 200:
            raise ArchiveFetchError(f"Download failed for {url}: HTTP {resp.status_code}")

        try:
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                if not members:
                    raise ArchiveFetchError(f"No CSV member inside {url}")
                data = zf.read(members[0])
        except zipfile.BadZipFile as exc:
            raise ArchiveFetchError(f"Corrupt zip from {url}: {exc}") from exc

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".csv.part")
        tmp.write_bytes(data)
        tmp.replace(target)  # atomic: a half-written CSV is never observed as cached
        return target

    def fetch_scenario(
        self,
        scenario: ScenarioConfig,
        *,
        force: bool = False,
        optional: bool = True,
    ) -> list[Path]:
        """Fetch every `archive_pairs` symbol for every day of the scenario."""
        paths: list[Path] = []
        for symbol in sorted(set(scenario.archive_pairs.values())):
            for day in scenario_days(scenario):
                path = self.fetch_day(scenario.name, symbol, day, force=force, optional=optional)
                if path is not None:
                    paths.append(path)
        return paths


# --------------------------------------------------------------------------------------
# Cached CSV replay
# --------------------------------------------------------------------------------------


def load_price_csv(path: Path | str) -> Series:
    """Parse a headerless Binance kline/trade CSV or a named-header CSV into `Decimal`s."""
    rows: Series = []
    with Path(path).open("r", encoding="utf-8", newline="") as fh:
        header_map: dict[str, int] | None = None
        for idx, raw in enumerate(csv.reader(fh)):
            row = [cell.strip() for cell in raw]
            if not row or all(cell == "" for cell in row):
                continue
            if idx == 0 and _is_header_row(row):
                header_map = {col.lower(): i for i, col in enumerate(row)}
                continue
            ts, price, _kind = _parse_archive_row(row, header_map)
            rows.append((ts, price))
    return rows


def _symbol_of(path: Path) -> str:
    return path.stem.split("-")[0].upper()


class CachedPriceSeries:
    """`PriceSeriesProvider` over cached archive CSVs with forward-fill and fallbacks."""

    def __init__(
        self,
        scenario: ScenarioConfig,
        cache_dir: Path | str = DEFAULT_CACHE_DIR,
        *,
        series: Mapping[Pair, Sequence[tuple[datetime, Decimal]]] | None = None,
        stale_after: timedelta = timedelta(minutes=5),
        source: str = "binance_archive",
    ) -> None:
        self.scenario = scenario
        self.stale_after = stale_after
        self.source = source
        self.pairs: list[Pair] = [_split_pair(k) for k in sorted(scenario.archive_pairs)]
        raw = dict(series) if series is not None else self._load_dir(Path(cache_dir) / scenario.name)
        self._times: dict[Pair, list[datetime]] = {}
        self._prices: dict[Pair, list[Decimal]] = {}
        for pair, points in raw.items():
            dedup = {parse_aware_utc(ts, "event_time"): px for ts, px in points}
            ordered = sorted(dedup.items())
            self._times[pair] = [t for t, _ in ordered]
            self._prices[pair] = [p for _, p in ordered]

    def _load_dir(self, scenario_dir: Path) -> dict[Pair, Series]:
        by_symbol = {sym: _split_pair(key) for key, sym in self.scenario.archive_pairs.items()}
        by_symbol.update(FALLBACK_SOURCE_SYMBOLS)
        out: dict[Pair, Series] = {}
        for path in sorted(scenario_dir.glob("*.csv")):
            pair = by_symbol.get(_symbol_of(path))
            if pair is None:
                logger.debug("ignoring unmapped archive file %s", path)
                continue
            out.setdefault(pair, []).extend(load_price_csv(path))
        return out

    def has_series(self, pair: Pair) -> bool:
        return bool(self._times.get(pair))

    def _latest(self, pair: Pair, at: datetime) -> tuple[datetime, Decimal] | None:
        times = self._times.get(pair)
        if not times:
            return None
        idx = bisect.bisect_right(times, at) - 1
        if idx < 0:
            return None
        return times[idx], self._prices[pair][idx]

    def _derived_usdt_try(self, at: datetime, *, fresh_only: bool) -> Decimal | None:
        usd_try = self._latest(USD_TRY, at)
        usdt_usd = self._latest(USDT_USD, at)
        if usd_try is None or usdt_usd is None:
            return None
        if fresh_only and min(usd_try[0], usdt_usd[0]) < at - self.stale_after:
            return None
        return usd_try[1] * usdt_usd[1]

    def _resolve_usdt_try(self, at: datetime) -> tuple[Decimal | None, bool]:
        """Primary fresh → derived fresh → primary forward-filled → derived forward-filled."""
        primary = self._latest(USDT_TRY, at)
        if primary is not None and primary[0] >= at - self.stale_after:
            return primary[1], False
        derived = self._derived_usdt_try(at, fresh_only=True)
        if derived is not None:
            return derived, True
        if primary is not None:
            return primary[1], False
        derived = self._derived_usdt_try(at, fresh_only=False)
        return derived, derived is not None

    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        at = parse_aware_utc(epoch_time, "epoch_time")
        prices: dict[Pair, Decimal] = {}
        derived: set[Pair] = set()
        for pair in self.pairs:
            if pair == USDT_TRY:
                px, is_derived = self._resolve_usdt_try(at)
                if px is not None:
                    prices[pair] = px
                    if is_derived:
                        derived.add(pair)
                continue
            latest = self._latest(pair, at)
            if latest is not None:
                prices[pair] = latest[1]
        for key, px in sorted(self.scenario.fallback_prices_usdt.items()):
            pair = _split_pair(key)
            if pair not in prices:
                prices[pair] = px
                derived.add(pair)
        return PriceFrame(at, prices, frozenset(derived), source=self.source)


# --------------------------------------------------------------------------------------
# Offline synthetic model
# --------------------------------------------------------------------------------------

# Anchor trajectories: (offset_minutes, USDT price). Linear interpolation in Decimal.
_Curve = tuple[tuple[int, str], ...]
_FLAT_ANCHORS: dict[Pair, str] = {
    ("BTC", "USDT"): "21000", ("ETH", "USDT"): "1600", ("SOL", "USDT"): "36.00",
    ("FTT", "USDT"): "22.00", ("USDC", "USDT"): "1.0000", ("LUNA", "USDT"): "78.00",
    ("UST", "USDT"): "0.9990", ("USDT", "TRY"): "18.60",
}
_SCENARIO_CURVES: dict[str, dict[Pair, _Curve]] = {
    "normal": {("USDT", "TRY"): ((0, "35.00"), (1440, "35.00"))},
    "ftx": {
        ("BTC", "USDT"): ((0, "21200"), (1440, "20900"), (2880, "20200"), (3600, "18500"),
                          (4320, "18300"), (5400, "15800"), (6480, "17400"), (7560, "17000"),
                          (8640, "16900")),
        ("ETH", "USDT"): ((0, "1600"), (1440, "1570"), (2880, "1520"), (3600, "1340"),
                          (4320, "1330"), (5400, "1150"), (6480, "1290"), (8640, "1260")),
        ("SOL", "USDT"): ((0, "36.00"), (1440, "32.00"), (2880, "30.00"), (3600, "20.00"),
                          (4320, "18.00"), (5400, "13.00"), (6480, "15.50"), (8640, "14.20")),
        ("FTT", "USDT"): ((0, "22.00"), (1440, "21.50"), (2880, "18.00"), (3600, "5.00"),
                          (4320, "3.20"), (5400, "2.40"), (6480, "2.80"), (7560, "1.60"),
                          (8640, "1.50")),
        ("USDT", "TRY"): ((0, "18.60"), (8640, "18.65")),
    },
    "luna": {
        ("LUNA", "USDT"): ((0, "78.00"), (1440, "72.00"), (2880, "64.00"), (3600, "30.00"),
                           (4320, "18.00"), (5040, "5.00"), (5760, "1.20"), (6480, "0.10"),
                           (7200, "0.05"), (8640, "0.01"), (10080, "0.01")),
        ("UST", "USDT"): ((0, "0.9990"), (1440, "0.9980"), (2880, "0.9850"), (3600, "0.7000"),
                          (4320, "0.7500"), (5040, "0.4000"), (5760, "0.3000"),
                          (7200, "0.1500"), (10080, "0.1200")),
        ("BTC", "USDT"): ((0, "35500"), (1440, "34300"), (2880, "33500"), (3600, "31000"),
                          (4320, "30500"), (5040, "29000"), (5760, "28500"), (10080, "28000")),
        ("ETH", "USDT"): ((0, "2650"), (2880, "2400"), (4320, "2300"), (5760, "1950"),
                          (10080, "1800")),
        ("SOL", "USDT"): ((0, "88.00"), (2880, "78.00"), (4320, "65.00"), (5760, "50.00"),
                          (10080, "45.00")),
        ("USDT", "TRY"): ((0, "15.00"), (10080, "15.40")),
    },
    "usdc": {
        ("USDC", "USDT"): ((0, "1.0000"), (1200, "0.9990"), (1440, "0.9700"), (1700, "0.9000"),
                           (1900, "0.8780"), (2100, "0.8750"), (2600, "0.9200"),
                           (2880, "0.9400"), (3600, "0.9700"), (4320, "0.9880"),
                           (5760, "0.9990")),
        ("BTC", "USDT"): ((0, "20200"), (1440, "20100"), (2880, "22000"), (4320, "22300"),
                          (5760, "24000")),
        ("ETH", "USDT"): ((0, "1430"), (1440, "1500"), (2880, "1650"), (5760, "1700")),
        ("SOL", "USDT"): ((0, "18.50"), (2880, "20.50"), (5760, "22.00")),
        ("USDT", "TRY"): ((0, "19.00"), (5760, "19.05")),
    },
}
_STABLE = frozenset({"USDC", "UST"})
_QUANTUM: dict[str, Decimal] = {
    "BTC": Decimal("0.01"), "ETH": Decimal("0.01"), "SOL": Decimal("0.0001"),
    "FTT": Decimal("0.0001"), "LUNA": Decimal("0.00000001"), "UST": Decimal("0.00001"),
    "USDC": Decimal("0.0001"), "USDT": Decimal("0.0001"),
}
_DEFAULT_QUANTUM = Decimal("0.00000001")
_BPS = Decimal("10000")


def _interpolate(curve: _Curve, minute: int) -> Decimal:
    if minute <= curve[0][0]:
        return Decimal(curve[0][1])
    for (t0, p0), (t1, p1) in zip(curve, curve[1:]):
        if minute <= t1:
            d0, d1 = Decimal(p0), Decimal(p1)
            return d0 + (d1 - d0) * Decimal(minute - t0) / Decimal(t1 - t0)
    return Decimal(curve[-1][1])


class SyntheticCrisisPriceSeries:
    """Offline, seed-deterministic `Decimal` price model (NFR-11, FR-4.4).

    price(t) = anchor(t) × (1 + noise_bps(t) / 10000), where the anchor is a scenario
    trajectory and the noise is a bounded, mean-reverting hourly knot curve plus a small
    per-minute jitter. Noise comes from SHA-256 of `(seed, scenario, pair, index)`, so a
    frame depends only on `(scenario, seed, epoch_time)`, never on call order.
    """

    def __init__(self, scenario: ScenarioConfig, *, seed: int = 42, source: str = "sim_synthetic") -> None:
        self.scenario = scenario
        self.seed = seed
        self.source = source
        curves = _SCENARIO_CURVES.get(scenario.name, {})
        self._curves: dict[Pair, _Curve] = {}
        for key in sorted(scenario.archive_pairs):
            pair = _split_pair(key)
            if pair in curves:
                self._curves[pair] = curves[pair]
            elif pair in _FLAT_ANCHORS:
                self._curves[pair] = ((0, _FLAT_ANCHORS[pair]),)
        self._fallback = {
            _split_pair(k): v for k, v in sorted(scenario.fallback_prices_usdt.items())
        }

    def _noise(self, pair: Pair, kind: str, index: int, amplitude: int) -> int:
        if amplitude <= 0:
            return 0
        token = f"{self.seed}|{self.scenario.name}|{pair[0]}/{pair[1]}|{kind}|{index}"
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        return int.from_bytes(digest[:8], "big") % (2 * amplitude + 1) - amplitude

    def _amplitudes(self, pair: Pair, epoch_time: datetime) -> tuple[int, int]:
        if pair == USDT_TRY:
            knot, jitter = 5, 1
        elif pair[0] in _STABLE:
            knot, jitter = 4, 1
        else:
            knot, jitter = (40 if self.scenario.mode == "normal" else 80), 10
        spread = Decimal("1")
        for shock in self.scenario.active_shocks(epoch_time):
            spread *= shock.liquidity_spread_multiplier
        scale = max(spread, Decimal("1"))
        return int(knot * scale), int(jitter * scale)

    def price(self, pair: Pair, epoch_time: datetime) -> Decimal:
        minute = self.scenario.offset_minutes(epoch_time)
        anchor = _interpolate(self._curves[pair], minute)
        knot_amp, jitter_amp = self._amplitudes(pair, epoch_time)
        hour, frac = divmod(minute, 60)
        n0 = self._noise(pair, "knot", hour, knot_amp)
        n1 = self._noise(pair, "knot", hour + 1, knot_amp)
        bps = Decimal(n0) + Decimal(n1 - n0) * Decimal(frac) / Decimal(60)
        bps += Decimal(self._noise(pair, "jitter", minute, jitter_amp))
        quantum = _QUANTUM.get(pair[0], _DEFAULT_QUANTUM)
        px = (anchor * (Decimal("1") + bps / _BPS)).quantize(quantum, rounding=ROUND_HALF_EVEN)
        return max(px, quantum)

    def get_frame(self, epoch_time: datetime) -> PriceFrame:
        at = parse_aware_utc(epoch_time, "epoch_time")
        prices = {pair: self.price(pair, at) for pair in self._curves}
        derived: set[Pair] = set()
        for pair, px in self._fallback.items():
            if pair not in prices:
                prices[pair] = px
                derived.add(pair)
        return PriceFrame(at, prices, frozenset(derived), source=self.source)


# --------------------------------------------------------------------------------------
# Resolution
# --------------------------------------------------------------------------------------


def _cache_covers(scenario: ScenarioConfig, scenario_dir: Path) -> bool:
    """True when every archive pair has ≥1 CSV, a configured fallback, or (USDT/TRY) a
    derivable USD/TRY × USDT/USD pair of CSVs. Missing days are forward-filled."""
    if not scenario_dir.is_dir():
        return False
    symbols = {_symbol_of(p) for p in scenario_dir.glob("*.csv")}
    if not symbols:
        return False
    for key, symbol in scenario.archive_pairs.items():
        if symbol in symbols or key in scenario.fallback_prices_usdt:
            continue
        if _split_pair(key) == USDT_TRY and set(FALLBACK_SOURCE_SYMBOLS) <= symbols:
            continue
        return False
    return True


def resolve_price_series(
    scenario: ScenarioConfig,
    cache_dir: Path | str = DEFAULT_CACHE_DIR,
    *,
    allow_download: bool = False,
    seed: int = 42,
    client: httpx.Client | None = None,
) -> PriceSeriesProvider:
    """Cached archive if it covers the scenario, else download (opt-in), else synthetic."""
    scenario_dir = Path(cache_dir) / scenario.name
    if _cache_covers(scenario, scenario_dir):
        return CachedPriceSeries(scenario, cache_dir)
    if allow_download:
        with BinanceArchiveFetcher(cache_dir, client=client) as fetcher:
            fetcher.fetch_scenario(scenario)
        if _cache_covers(scenario, scenario_dir):
            return CachedPriceSeries(scenario, cache_dir)
        logger.warning("archive for %r incomplete after download; using synthetic prices", scenario.name)
    else:
        logger.info("no cached archive for %r; using offline synthetic prices", scenario.name)
    return SyntheticCrisisPriceSeries(scenario, seed=seed)
