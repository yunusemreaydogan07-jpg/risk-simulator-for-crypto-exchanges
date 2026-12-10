"""Offline, deterministic tests for Week 3 scenarios, price providers and traffic generator."""

from __future__ import annotations

import io
import json
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from events.envelope import EventEnvelope
from ledger.mapper import EventMapper, LocationsConfig, load_static_account_chart
from simulator.archive import (
    ArchiveFetchError,
    BinanceArchiveFetcher,
    CachedPriceSeries,
    SyntheticCrisisPriceSeries,
    resolve_price_series,
)
from simulator.generator import TrafficGenerator
from simulator.models import (
    EpochEventGenerator,
    PriceSeriesProvider,
    ScenarioConfig,
    load_scenario,
)

SCENARIOS = ("normal", "ftx", "luna", "usdc")
BANKS = {"assets:tr_bank_a", "assets:tr_bank_b"}
OFFSHORE = "assets:offshore_ftx"


@pytest.fixture(scope="module")
def mapper() -> EventMapper:
    return EventMapper(load_static_account_chart(), LocationsConfig.from_yaml())


def _epochs(scenario: ScenarioConfig, start_min: int, count: int) -> Iterator[datetime]:
    for i in range(count):
        yield scenario.start_time + timedelta(minutes=start_min + i)


def _run(
    scenario: ScenarioConfig,
    start_min: int,
    count: int,
    *,
    seed: int = 42,
    gen: TrafficGenerator | None = None,
    **kwargs: Any,
) -> tuple[TrafficGenerator, list[EventEnvelope]]:
    gen = gen or TrafficGenerator(scenario, seed=seed, **kwargs)
    prices = SyntheticCrisisPriceSeries(scenario, seed=seed)
    out: list[EventEnvelope] = []
    for epoch in _epochs(scenario, start_min, count):
        bundle = gen.generate_epoch(epoch, prices.get_frame(epoch))
        out.extend(bundle.price_events + bundle.transfer_events + bundle.trade_events)
    return gen, out


def _assert_no_float(obj: Any) -> None:
    assert not isinstance(obj, float), f"float leaked: {obj!r}"
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_float(value)
    elif isinstance(obj, list):
        for value in obj:
            _assert_no_float(value)


def _kline_zip(rows: list[tuple[int, str]]) -> bytes:
    """Synthetic headerless 12-column Binance spot kline CSV, zipped."""
    lines = [
        f"{ts},{px},{px},{px},{px},1.0,{ts + 59_999},100.0,10,0.5,50.0,0" for ts, px in rows
    ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("BTCUSDT-1m-2022-11-06.csv", "\n".join(lines) + "\n")
    return buf.getvalue()


def _ms(dt: datetime) -> int:
    return int(dt.timestamp()) * 1000


# --------------------------------------------------------------------------------------
# Scenario configs
# --------------------------------------------------------------------------------------


def test_all_scenarios_load_with_decimal_fields() -> None:
    expected_epochs = {"normal": 1440, "ftx": 8640, "luna": 10080, "usdc": 5760}
    for name in SCENARIOS:
        sc = load_scenario(name)
        assert sc.name == name
        assert sc.total_epochs() == expected_epochs[name]
        assert sc.epoch_seconds == 60
        assert all(isinstance(v, Decimal) for v in sc.fallback_prices_usdt.values())
    ftx = load_scenario("ftx")
    freeze = ftx.start_time + timedelta(minutes=2880)
    assert ftx.frozen_accounts_at(freeze) == frozenset({OFFSHORE})
    assert ftx.effective_multipliers(freeze) == (Decimal("5.0"), Decimal("0.3"))
    usdc = load_scenario("usdc")
    assert usdc.is_bank_halted(usdc.start_time + timedelta(minutes=2000))
    assert not usdc.is_bank_halted(usdc.start_time + timedelta(minutes=4320))
    assert "LUNA" in load_scenario("luna").assets


def test_float_yaml_multiplier_is_rejected(tmp_path: Path) -> None:
    text = (Path(__file__).parent.parent / "config/scenarios/ftx.yaml").read_text()
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace('withdrawal_multiplier: "5.0"', "withdrawal_multiplier: 5.0"))
    with pytest.raises(ValueError, match="float"):
        load_scenario(bad)


# --------------------------------------------------------------------------------------
# Determinism (FR-4.4)
# --------------------------------------------------------------------------------------


def _serialize(events: list[EventEnvelope]) -> list[str]:
    return [json.dumps(e.to_dict(), sort_keys=True) for e in events]


def test_same_seed_is_byte_identical_and_different_seed_differs() -> None:
    sc = load_scenario("ftx")
    windows = ((0, 60), (2870, 60))
    runs = []
    for seed in (42, 42, 43):
        gen = TrafficGenerator(sc, seed=seed, run_id="det")
        events: list[EventEnvelope] = []
        for start, count in windows:
            events.extend(_run(sc, start, count, seed=seed, gen=gen)[1])
        runs.append(_serialize(events))
    assert runs[0] == runs[1]
    assert runs[0] != runs[2]


def test_generator_protocol_and_price_ticks() -> None:
    sc = load_scenario("normal")
    gen = TrafficGenerator(sc, run_id="r1", source_name="simx")
    prices = SyntheticCrisisPriceSeries(sc)
    assert isinstance(gen, EpochEventGenerator)
    assert isinstance(prices, PriceSeriesProvider)
    frame = prices.get_frame(sc.start_time)
    bundle = gen.generate_epoch(sc.start_time, frame)
    assert {(e.payload["asset"], e.payload["quote_asset"]) for e in bundle.price_events} == set(frame.prices)
    for env in bundle.price_events:
        assert env.event_type == "price_tick"
        assert env.run_id == "r1" and env.source == "simx"
        assert env.event_time == env.emitted_at == sc.start_time
        assert env.payload["quote_asset"] in ("USDT", "TRY")
    usdc_tick = next(e for e in bundle.price_events if e.payload["asset"] == "USDC")
    assert usdc_tick.payload["is_derived"] is True  # configured fallback is flagged
    all_events = bundle.price_events + bundle.transfer_events + bundle.trade_events
    seqs = [e.seq for e in all_events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert len({e.event_id for e in all_events}) == len(all_events)


def test_small_events_per_day_override_still_yields_traffic() -> None:
    sc = load_scenario("normal")
    _, events = _run(sc, 0, 60, events_per_day_override=10)
    kinds = Counter(e.event_type for e in events)
    assert kinds["deposit"] + kinds["withdrawal"] + kinds["house_trade"] >= 20


# --------------------------------------------------------------------------------------
# Normal day / crisis behaviour
# --------------------------------------------------------------------------------------


def test_normal_day_rebalances_respect_max_tranche() -> None:
    sc = load_scenario("normal")
    gen = TrafficGenerator(sc)
    prices = SyntheticCrisisPriceSeries(sc)
    initiated = 0
    for epoch in sc.iter_epochs():
        frame = prices.get_frame(epoch)
        bundle = gen.generate_epoch(epoch, frame)
        for env in bundle.transfer_events:
            if env.event_type != "transfer_initiated":
                continue
            initiated += 1
            p = env.payload
            asset = p["asset"]
            usdt_try = frame.prices[("USDT", "TRY")]
            px_try = Decimal("1") if asset == "TRY" else (
                usdt_try if asset == "USDT" else frame.prices[(asset, "USDT")] * usdt_try
            )
            route = f"{p['source_account']}->{p['dest_account']}"
            limit = gen.max_tranche_try.get(route, gen.max_tranche_try["default"])
            assert Decimal(p["amount"]) * px_try <= limit, (route, p)
    assert initiated > 0
    assert gen.frozen_transfers_initiated == 0


def test_ftx_withdrawals_scale_under_freeze_shock() -> None:
    sc = load_scenario("ftx")
    _, calm = _run(sc, 0, 120)
    _, crisis = _run(sc, 2880, 120)
    calm_n = sum(e.event_type == "withdrawal" for e in calm)
    crisis_n = sum(e.event_type == "withdrawal" for e in crisis)
    assert 3.5 <= crisis_n / calm_n <= 7.0, (calm_n, crisis_n)
    assert sum(e.event_type == "deposit" for e in crisis) < sum(e.event_type == "deposit" for e in calm)


def test_ftx_frozen_offshore_transfers_never_settle() -> None:
    sc = load_scenario("ftx")
    freeze_at = sc.start_time + timedelta(minutes=2880)
    gen, events = _run(sc, 2820, 480)
    recovery = [
        e for e in events
        if e.event_type == "transfer_initiated" and e.payload["source_account"] == OFFSHORE
        and e.event_time >= freeze_at
    ]
    assert recovery and gen.frozen_transfers_initiated >= 1
    assert all(e.payload["purpose"] == "frozen_recovery" for e in recovery)
    for env in events:
        if env.event_type == "transfer_settled" and env.event_time >= freeze_at:
            assert OFFSHORE not in (env.payload["source_account"], env.payload["dest_account"])
    for env in recovery:
        assert env.correlation_id in gen.open_transfers


def test_usdc_depegs_and_bank_transfers_stall_during_halt() -> None:
    sc = load_scenario("usdc")
    prices = SyntheticCrisisPriceSeries(sc)
    shock_min = min(
        prices.get_frame(e).prices[("USDC", "USDT")] for e in _epochs(sc, 1440, 2880) if e.minute % 10 == 0
    )
    assert Decimal("0.86") <= shock_min <= Decimal("0.89")
    assert prices.get_frame(sc.start_time).prices[("USDC", "USDT")] >= Decimal("0.995")
    assert ("USDC", "USDT") not in prices.get_frame(sc.start_time).derived_pairs

    halt_start, halt_end = sc.start_time + timedelta(minutes=1440), sc.start_time + timedelta(minutes=4320)
    gen, events = _run(sc, 1380, 240)
    bank_inits = [
        e for e in events if e.event_type == "transfer_initiated"
        and BANKS & {e.payload["source_account"], e.payload["dest_account"]}
        and e.event_time >= halt_start
    ]
    assert bank_inits, "expected a bank sweep attempted during the halt"
    assert not any(
        e.event_type in ("deposit", "withdrawal") and e.payload["account"] in BANKS and e.event_time >= halt_start
        for e in events
    )
    for env in events:
        if env.event_type == "transfer_settled" and halt_start <= env.event_time < halt_end:
            assert not BANKS & {env.payload["source_account"], env.payload["dest_account"]}
    stuck = bank_inits[0].correlation_id
    assert stuck in gen.open_transfers
    # Once the halt lifts (Monday business hours), the stalled sweep settles.
    _, later = _run(sc, 4320, 480, gen=gen)
    assert any(e.event_type == "transfer_settled" and e.correlation_id == stuck for e in later)


def test_luna_and_ust_collapse_in_synthetic_series() -> None:
    sc = load_scenario("luna")
    prices = SyntheticCrisisPriceSeries(sc, seed=1)
    start = prices.get_frame(sc.start_time)
    end = prices.get_frame(sc.end_time - timedelta(minutes=1))
    assert start.prices[("LUNA", "USDT")] > Decimal("70")
    assert end.prices[("LUNA", "USDT")] < Decimal("0.05")
    assert start.prices[("UST", "USDT")] > Decimal("0.99")
    assert end.prices[("UST", "USDT")] < Decimal("0.2")
    assert end.prices[("BTC", "USDT")] < start.prices[("BTC", "USDT")]
    assert end.prices[("FTT", "USDT")] == Decimal("35.00") and ("FTT", "USDT") in end.derived_pairs
    # Frames depend only on (scenario, seed, epoch_time), not call order.
    again = SyntheticCrisisPriceSeries(sc, seed=1).get_frame(sc.end_time - timedelta(minutes=1))
    assert again.prices == end.prices


# --------------------------------------------------------------------------------------
# Archive fetch + cached replay
# --------------------------------------------------------------------------------------


def test_fetcher_and_cached_series_forward_fill_and_usdt_try_fallback(tmp_path: Path) -> None:
    sc = load_scenario("normal")
    t0 = sc.start_time
    payload = _kline_zip([(_ms(t0), "21000.10"), (_ms(t0 + timedelta(minutes=1)), "21005.50")])
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if "BTCUSDT" in request.url.path:
            return httpx.Response(200, content=payload)
        if "ETHUSDT" in request.url.path:
            return httpx.Response(500)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    fetcher = BinanceArchiveFetcher(tmp_path, client=client)
    day = date(2022, 11, 6)
    path = fetcher.fetch_day("normal", "BTCUSDT", day)
    assert path == tmp_path / "normal" / "BTCUSDT-1m-2022-11-06.csv" and path.exists()
    assert fetcher.fetch_day("normal", "BTCUSDT", day) == path and len(calls) == 1  # idempotent
    assert fetcher.fetch_day("normal", "SOLUSDT", day) is None  # optional 404 skipped
    with pytest.raises(ArchiveFetchError):
        fetcher.fetch_day("normal", "ETHUSDT", day)

    # Primary USDTTRY absent: USD/TRY × USDT/USD fallback from named-header CSVs.
    (tmp_path / "normal" / "USDTRY-1m-2022-11-06.csv").write_text(f"open_time,close\n{_ms(t0)},18.60\n")
    (tmp_path / "normal" / "USDTUSD-1m-2022-11-06.csv").write_text(f"open_time,close\n{_ms(t0)},1.0010\n")
    series = CachedPriceSeries(sc, tmp_path)

    frame = series.get_frame(t0 + timedelta(minutes=30))  # gap: forward-filled
    assert frame.prices[("BTC", "USDT")] == Decimal("21005.50")
    assert frame.prices[("USDT", "TRY")] == Decimal("18.60") * Decimal("1.0010")
    assert ("USDT", "TRY") in frame.derived_pairs
    assert frame.prices[("USDC", "USDT")] == Decimal("1.0000") and ("USDC", "USDT") in frame.derived_pairs
    assert ("BTC", "USDT") not in frame.derived_pairs
    assert series.get_frame(t0).prices[("BTC", "USDT")] == Decimal("21000.10")
    assert ("BTC", "USDT") not in series.get_frame(t0 - timedelta(minutes=1)).prices

    # Fresh primary USDT/TRY wins over the derived path.
    primary = CachedPriceSeries(sc, series={("USDT", "TRY"): [(t0, Decimal("18.62"))]})
    assert primary.get_frame(t0).prices[("USDT", "TRY")] == Decimal("18.62")
    assert ("USDT", "TRY") not in primary.get_frame(t0).derived_pairs


def test_resolve_price_series_offline_and_cached(tmp_path: Path) -> None:
    sc = load_scenario("usdc")
    assert isinstance(resolve_price_series(sc, tmp_path), SyntheticCrisisPriceSeries)
    scenario_dir = tmp_path / "usdc"
    scenario_dir.mkdir()
    ts = _ms(sc.start_time)
    for symbol in sc.archive_pairs.values():
        (scenario_dir / f"{symbol}-1m-2023-03-10.csv").write_text(
            f"{ts},1,1,1,0.9900,1,{ts + 59_999},1,1,1,1,0\n"
        )
    provider = resolve_price_series(sc, tmp_path)
    assert isinstance(provider, CachedPriceSeries)
    assert provider.get_frame(sc.start_time).prices[("USDC", "USDT")] == Decimal("0.9900")


# --------------------------------------------------------------------------------------
# Ledger compatibility
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", SCENARIOS)
def test_every_ledger_event_maps_cleanly_without_floats(name: str, mapper: EventMapper) -> None:
    sc = load_scenario(name)
    gen = TrafficGenerator(sc, seed=11)
    kinds: Counter[str] = Counter()
    for start in (0, 1430, 2875, 4320):
        if start >= sc.total_epochs():
            continue
        _, events = _run(sc, start, 45, seed=11, gen=gen)
        for env in events:
            _assert_no_float(env.to_dict())
            json.dumps(env.to_dict())
            if env.event_type != "price_tick":
                mapper.map(env)
                kinds[env.event_type] += 1
                for key in ("amount", "base_amount", "quote_amount"):
                    if key in env.payload:
                        assert isinstance(env.payload[key], str) and "E" not in env.payload[key]
    assert kinds["deposit"] and kinds["withdrawal"] and kinds["house_trade"]
    assert kinds["transfer_initiated"]
