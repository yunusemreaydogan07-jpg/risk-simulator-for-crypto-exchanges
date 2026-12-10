"""Liquidity risk (FR-5.2, FR-1.4): crypto LCR, OVERDUE detection, order-book slippage.

Pure, deterministic computations over ledger balances and a `ValuationSnapshot`:

* **Crypto LCR** ``= H / (alpha * L)`` (SYSTEM_DESIGN Akış B). ``H`` is the haircut TRY value
  of assets reachable within the horizon (24h) from ``as_of``; accessibility is a function of
  ``access_tier`` and ``as_of`` (event_time, never the wall clock). ``in_transit`` always
  counts 0 (FR-1.4); a frozen counterparty always counts 0 (Akış C).
* **OVERDUE** is derived (never persisted): an open transfer with ``as_of > expected_by``.
  Its risk owner (``counterparty_ref``) is treated as frozen/suspect.
* **Slippage**: walk an L2 ``OrderBookDepth``; a parametric **synthetic depth** model stands in
  for historical L2 during crisis replay (ADR-0008).

All money math is ``Decimal`` (ADR-0003).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_UP, Decimal, localcontext
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from events.envelope import parse_aware_utc, parse_decimal_str
from ingest.clients import OrderBookDepth
from ledger.mapper import BusinessHours, LocationsConfig
from risk.liquidity_models import (
    DEFAULT_LIQUIDITY_CONFIG_PATH,
    DEFAULT_LOCATIONS_PATH,
    IN_TRANSIT_TIER,
    ONE,
    ZERO,
    ExpectedArrival,
    LcrBand,
    LcrResult,
    LiquidityConfig,
    LocationLiquidity,
    OpenTransfer,
    OverdueReport,
    OverdueTransfer,
    Side,
    SlippageResult,
    SyntheticDepthParams,
    TierAccess,
    TierLiquidity,
    TierRule,
    normalize_counterparty,
)
from valuation.models import AccountBalanceState, ValuationSnapshot

__all__ = [
    "LiquidityConfig",
    "OpenTransfer",
    "assess_access",
    "business_open_time",
    "compute_lcr",
    "detect_overdue",
    "estimate_slippage_try",
    "fetch_open_transfers",
    "lcr_band",
    "load_liquidity_config",
    "synthetic_order_book",
    "walk_order_book",
]

LCR_QUANT = Decimal("0.00000001")
BPS_QUANT = Decimal("0.000001")
PRICE_QUANT = Decimal("0.00000001")
QTY_QUANT = Decimal("0.00000001")
VWAP_QUANT = Decimal("0.000000000000000001")
BPS = Decimal("10000")
_MAX_CALENDAR_SCAN_DAYS = 60


@lru_cache(maxsize=4)
def _cached_config(path: str, locations_path: str) -> LiquidityConfig:
    return LiquidityConfig.from_yaml(path, locations_path=locations_path)


def load_liquidity_config(
    path: str | None = None,
    *,
    locations_path: str | None = None,
) -> LiquidityConfig:
    """Load (and cache) `config/liquidity.yaml` + `config/locations.yaml`."""
    return _cached_config(
        str(path or DEFAULT_LIQUIDITY_CONFIG_PATH),
        str(locations_path or DEFAULT_LOCATIONS_PATH),
    )


# --------------------------------------------------------------------------------------
# Calendar helpers (Europe/Istanbul, locations.yaml `tr_business_hours`)
# --------------------------------------------------------------------------------------


def _window(bh: BusinessHours, day: Any, tz: ZoneInfo) -> tuple[datetime, datetime]:
    return (
        datetime.combine(day, time(bh.open_hour, bh.open_minute), tzinfo=tz),
        datetime.combine(day, time(bh.close_hour, bh.close_minute), tzinfo=tz),
    )


def business_open_time(bh: BusinessHours, start: datetime, end: datetime) -> timedelta:
    """Total TR business-window time inside `[start, end]` (weekday, non-holiday, open..close)."""
    tz = ZoneInfo(bh.timezone)
    s = parse_aware_utc(start, "start").astimezone(tz)
    e = parse_aware_utc(end, "end").astimezone(tz)
    total = timedelta(0)
    day = s.date()
    while day <= e.date():
        if bh.is_business_day(day):
            open_at, close_at = _window(bh, day, tz)
            lo, hi = max(open_at, s), min(close_at, e)
            if hi > lo:
                total += hi - lo
        day += timedelta(days=1)
    return total


def _is_open(bh: BusinessHours, at: datetime) -> bool:
    tz = ZoneInfo(bh.timezone)
    local = at.astimezone(tz)
    if not bh.is_business_day(local.date()):
        return False
    open_at, close_at = _window(bh, local.date(), tz)
    return open_at <= local < close_at


def _next_open(bh: BusinessHours, at: datetime) -> datetime:
    """`at` if the business window is open, else the next window opening (UTC)."""
    if _is_open(bh, at):
        return at
    tz = ZoneInfo(bh.timezone)
    local = at.astimezone(tz)
    day = local.date()
    for _ in range(_MAX_CALENDAR_SCAN_DAYS):
        if bh.is_business_day(day):
            open_at, _close = _window(bh, day, tz)
            if open_at >= local:
                return open_at.astimezone(timezone.utc)
        day += timedelta(days=1)
    raise ValueError("No TR business window within the calendar scan range")


def _t_plus_n_settlement(bh: BusinessHours, as_of: datetime, n_days: int) -> datetime:
    """Trade date = today if business day and before close, else next business day.

    Settlement = trade date + N business days at the locations.yaml settle time (UTC).
    """
    tz = ZoneInfo(bh.timezone)
    local = as_of.astimezone(tz)
    today = local.date()
    close_t = time(bh.close_hour, bh.close_minute)
    trade_day = (
        today
        if bh.is_business_day(today) and local.time() < close_t
        else bh.next_business_day(today)
    )
    settle_day = trade_day
    for _ in range(n_days):
        settle_day = bh.next_business_day(settle_day)
    settle_local = datetime.combine(
        settle_day,
        time(bh.next_business_day_settle_hour, bh.next_business_day_settle_minute),
        tzinfo=tz,
    )
    return max(settle_local.astimezone(timezone.utc), as_of)


# --------------------------------------------------------------------------------------
# Tier accessibility
# --------------------------------------------------------------------------------------


def _route_sla(locations: LocationsConfig, account_code: str) -> timedelta:
    minutes = locations.route_slas_minutes.get(account_code, locations.default_sla_minutes)
    return timedelta(minutes=int(minutes))


def assess_access(
    account_code: str,
    access_tier: str,
    as_of: datetime,
    config: LiquidityConfig,
) -> TierAccess:
    """Decide whether a location is reachable within the horizon from `as_of`.

    Rules (config/liquidity.yaml `tiers`, ADR-0008):

    * ``in_transit`` -> always 0 (FR-1.4, not configurable).
    * ``latency`` mode (instant, hours_6, variable, instant_or_frozen): reachable iff the
      route SLA (or ``latency_minutes``) <= horizon; tier haircut applies.
    * ``business_window`` (tr_business_hours): reachable iff the TR business window offers at
      least ``min_open_minutes`` (default: route SLA) inside ``[as_of, as_of + horizon]``.
      Open now -> ``reachable`` with ``haircut``; closed now -> ``deferred`` with
      ``deferred_haircut``. Otherwise (e.g. Friday evening, Saturday) ``unreachable``.
    * ``settlement_days`` (t_plus_1): T+N business-day settlement must land inside the horizon.
    * unknown tier -> conservative 0.
    """
    as_of = parse_aware_utc(as_of, "as_of")
    horizon_end = as_of + config.horizon

    if access_tier == IN_TRANSIT_TIER:
        return TierAccess(access_tier, "in_transit", ONE, None, "FR-1.4: in_transit counts 0")

    rule: TierRule | None = config.tiers.get(access_tier)
    if rule is None:
        return TierAccess(access_tier, "unknown_tier", ONE, None, "no rule: conservative 0")

    locations = config.locations
    sla = (
        timedelta(minutes=rule.latency_minutes)
        if rule.latency_minutes is not None
        else _route_sla(locations, account_code)
    )

    if rule.mode == "latency":
        available_at = as_of + sla
        if available_at <= horizon_end:
            return TierAccess(
                access_tier, "reachable", rule.haircut, available_at,
                f"latency {int(sla.total_seconds() // 60)}m <= horizon",
            )
        return TierAccess(
            access_tier, "unreachable", ONE, available_at,
            f"latency {int(sla.total_seconds() // 60)}m > horizon",
        )

    bh = locations.business_hours
    if rule.mode == "business_window":
        needed = (
            timedelta(minutes=rule.min_open_minutes)
            if rule.min_open_minutes is not None
            else sla
        )
        open_time = business_open_time(bh, as_of, horizon_end)
        next_open = _next_open(bh, as_of)
        available_at = next_open + sla
        minutes = int(open_time.total_seconds() // 60)
        if open_time >= needed and open_time > timedelta(0):
            if _is_open(bh, as_of):
                return TierAccess(
                    access_tier, "reachable", rule.haircut, available_at,
                    f"TR business window open; {minutes}m open in horizon",
                )
            return TierAccess(
                access_tier, "deferred", rule.deferred_haircut, available_at,
                f"TR business window closed; opens in horizon ({minutes}m open)",
            )
        return TierAccess(
            access_tier, "unreachable", ONE, available_at,
            f"TR business window offers {minutes}m < {int(needed.total_seconds() // 60)}m "
            "in horizon",
        )

    # settlement_days
    settle_at = _t_plus_n_settlement(bh, as_of, rule.settlement_business_days)
    if settle_at <= horizon_end:
        return TierAccess(
            access_tier, "reachable", rule.haircut, settle_at,
            f"T+{rule.settlement_business_days} settles inside horizon",
        )
    return TierAccess(
        access_tier, "unreachable", ONE, settle_at,
        f"T+{rule.settlement_business_days} settles after horizon",
    )


# --------------------------------------------------------------------------------------
# OVERDUE detection (derived, never persisted)
# --------------------------------------------------------------------------------------


def detect_overdue(
    open_transfers: Iterable[OpenTransfer],
    as_of: datetime,
    *,
    grace: timedelta = timedelta(0),
    freeze_counterparty: bool = True,
) -> OverdueReport:
    """Split open transfers into OVERDUE (``as_of > expected_by + grace``) and expected arrivals.

    Transfers initiated after `as_of` are ignored. The risk owner (`counterparty_ref`) of each
    OVERDUE transfer becomes a frozen/suspect counterparty (SYSTEM_DESIGN Akış C); self
    transfers (`counterparty_ref` None) freeze nothing.
    """
    as_of = parse_aware_utc(as_of, "as_of")
    overdue: list[OverdueTransfer] = []
    arrivals: list[ExpectedArrival] = []
    frozen: set[str] = set()
    for tr in open_transfers:
        if tr.initiated_at > as_of:
            continue
        if as_of > tr.expected_by + grace:
            overdue.append(OverdueTransfer(transfer=tr, overdue_by=as_of - tr.expected_by))
            if freeze_counterparty and tr.counterparty_ref is not None:
                frozen.add(tr.counterparty_ref)
        else:
            arrivals.append(ExpectedArrival(transfer=tr, due_in=tr.expected_by - as_of))
    overdue.sort(key=lambda o: (o.transfer.expected_by, o.transfer.correlation_id))
    arrivals.sort(key=lambda a: (a.transfer.expected_by, a.transfer.correlation_id))
    return OverdueReport(
        as_of=as_of,
        overdue=tuple(overdue),
        expected_arrivals=tuple(arrivals),
        frozen_counterparties=frozenset(frozen),
    )


def fetch_open_transfers(conn: Any, as_of: datetime) -> list[OpenTransfer]:
    """Read transfers open at `as_of` from PostgreSQL `internal_transfers` (read-only).

    Open at `as_of` = initiated at or before `as_of` and either still INITIATED or finalized
    (settled/reversed) strictly after `as_of` — so replays at past `as_of` stay deterministic.
    `conn` is a psycopg connection.
    """
    as_of = parse_aware_utc(as_of, "as_of")
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT correlation_id, source_account_code, dest_account_code,
                   in_transit_account_code, counterparty_ref, asset, amount,
                   initiated_at, expected_by
            FROM internal_transfers
            WHERE initiated_at <= %s
              AND (status = 'INITIATED' OR (settled_at IS NOT NULL AND settled_at > %s))
            ORDER BY expected_by, correlation_id
            """,
            (as_of, as_of),
        )
        cols = [d.name for d in cur.description]
        return [OpenTransfer.from_row(dict(zip(cols, row))) for row in cur.fetchall()]


# --------------------------------------------------------------------------------------
# Crypto LCR
# --------------------------------------------------------------------------------------


def lcr_band(lcr: Decimal | None, config: LiquidityConfig) -> LcrBand:
    """Informational reference band (limit engine is Week 5)."""
    if lcr is None:
        return "green"
    if lcr < config.red_below:
        return "red"
    if lcr < config.yellow_below:
        return "yellow"
    return "green"


def _balance_counterparty(b: AccountBalanceState) -> str | None:
    if b.counterparty_ref is not None:
        return normalize_counterparty(b.counterparty_ref)
    return b.account_code if b.is_counterparty else None


def compute_lcr(
    balances: Iterable[AccountBalanceState],
    valuation: ValuationSnapshot,
    *,
    open_transfers: Iterable[OpenTransfer] = (),
    frozen_counterparties: Iterable[str] = (),
    config: LiquidityConfig | None = None,
    as_of: datetime | None = None,
) -> LcrResult:
    """Compute crypto LCR = H / (alpha * L) at `as_of` (default: `valuation.as_of`).

    * `balances`: ledger balances at `as_of` (e.g. `MarkToMarketEngine.get_account_balances()`).
    * `valuation`: supplies `price_try` per asset and stale flags (`by_asset`).
    * `open_transfers`: `internal_transfers` open at `as_of` (see `fetch_open_transfers`).
    * `frozen_counterparties`: externally flagged counterparties (e.g. scenario / ops),
      unioned with those derived from OVERDUE transfers.
    """
    cfg = config if config is not None else load_liquidity_config()
    target = parse_aware_utc(as_of, "as_of") if as_of is not None else valuation.as_of

    stale: set[str] = set()
    price_cache: dict[str, Decimal] = {}

    def price_try(asset: str) -> Decimal:
        if asset in price_cache:
            return price_cache[asset]
        if asset == "TRY":
            px = ONE
        else:
            av = valuation.by_asset.get(asset)
            if av is None or av.price_try <= ZERO:
                px = ZERO
                stale.add(asset)
            else:
                px = av.price_try
            if av is not None:
                stale.update(av.stale_inputs)
        price_cache[asset] = px
        return px

    report = detect_overdue(
        open_transfers,
        target,
        grace=cfg.overdue_grace,
        freeze_counterparty=cfg.overdue_freezes_counterparty,
    )
    frozen: set[str] = set(report.frozen_counterparties)
    for ref in frozen_counterparties:
        norm = normalize_counterparty(ref)
        if norm is not None:
            frozen.add(norm)

    liabilities = ZERO
    in_transit_try = ZERO
    access_cache: dict[str, TierAccess] = {}
    loc_gross: dict[str, Decimal] = {}
    loc_liquid: dict[str, Decimal] = {}
    loc_assets: dict[str, dict[str, Decimal]] = {}
    loc_meta: dict[str, tuple[str, str | None]] = {}
    tier_gross: dict[str, Decimal] = {}
    tier_liquid: dict[str, Decimal] = {}
    by_asset: dict[str, Decimal] = {}

    for b in sorted(balances, key=lambda x: (x.account_code, x.asset)):
        if b.account_type == "liability" and b.account_code == cfg.customer_liability_account:
            liabilities += b.normal_balance * price_try(b.asset)
            continue
        if b.account_type != "asset":
            continue

        value = b.normal_balance * price_try(b.asset)
        code = b.account_code
        counterparty = _balance_counterparty(b)
        if code not in access_cache:
            if b.access_tier == IN_TRANSIT_TIER:
                access = assess_access(code, b.access_tier, target, cfg)
            elif counterparty is not None and counterparty in frozen:
                access = TierAccess(
                    b.access_tier, "frozen", ONE, None,
                    f"counterparty {counterparty} frozen/suspect",
                )
            else:
                access = assess_access(code, b.access_tier, target, cfg)
            access_cache[code] = access
            loc_meta[code] = (b.access_tier, counterparty)
        access = access_cache[code]

        if access.status == "in_transit":
            in_transit_try += value

        if value < ZERO:
            liquid = value  # negative asset balance: no haircut benefit (conservative)
        elif access.counts:
            liquid = value * (ONE - cfg.asset_haircut(b.asset)) * (ONE - access.haircut)
        else:
            liquid = ZERO

        loc_gross[code] = loc_gross.get(code, ZERO) + value
        loc_liquid[code] = loc_liquid.get(code, ZERO) + liquid
        loc_assets.setdefault(code, {})
        loc_assets[code][b.asset] = loc_assets[code].get(b.asset, ZERO) + liquid
        tier_gross[b.access_tier] = tier_gross.get(b.access_tier, ZERO) + value
        tier_liquid[b.access_tier] = tier_liquid.get(b.access_tier, ZERO) + liquid
        by_asset[b.asset] = by_asset.get(b.asset, ZERO) + liquid

    h = sum(loc_liquid.values(), ZERO)
    outflow = cfg.alpha * liabilities
    if outflow > ZERO:
        with localcontext() as ctx:
            ctx.prec = 50
            lcr: Decimal | None = (h / outflow).quantize(LCR_QUANT, rounding=ROUND_HALF_EVEN)
    else:
        lcr = None

    by_location = {
        code: LocationLiquidity(
            account_code=code,
            access_tier=loc_meta[code][0],
            counterparty=loc_meta[code][1],
            access=access_cache[code],
            gross_try=loc_gross[code],
            liquid_try=loc_liquid[code],
            by_asset_liquid_try=dict(loc_assets[code]),
        )
        for code in sorted(loc_gross)
    }
    by_tier = {
        tier: TierLiquidity(tier, tier_gross[tier], tier_liquid[tier])
        for tier in sorted(tier_gross)
    }
    overdue = tuple(
        replace(o, value_try=o.transfer.amount * price_try(o.transfer.asset))
        for o in report.overdue
    )
    arrivals = tuple(
        replace(a, value_try=a.transfer.amount * price_try(a.transfer.asset))
        for a in report.expected_arrivals
    )

    return LcrResult(
        as_of=target,
        lcr=lcr,
        band=lcr_band(lcr, cfg),
        liquid_assets_try=h,
        customer_liabilities_try=liabilities,
        alpha=cfg.alpha,
        stressed_outflow_try=outflow,
        horizon=cfg.horizon,
        by_location=by_location,
        by_tier=by_tier,
        by_asset=by_asset,
        in_transit_try=in_transit_try,
        frozen_counterparties=frozenset(frozen),
        overdue=overdue,
        expected_arrivals=arrivals,
        stale_inputs=frozenset(stale),
        partial=valuation.partial,
        price_snapshot_as_of=valuation.as_of,
    )


# --------------------------------------------------------------------------------------
# Order-book slippage
# --------------------------------------------------------------------------------------


def _mid(book: OrderBookDepth) -> Decimal:
    best_bid = max((p for p, q in book.bids if q > ZERO), default=None)
    best_ask = min((p for p, q in book.asks if q > ZERO), default=None)
    if best_bid is not None and best_ask is not None:
        return (best_bid + best_ask) / Decimal("2")
    if best_bid is not None:
        return best_bid
    if best_ask is not None:
        return best_ask
    raise ValueError(f"Empty order book for {book.asset}/{book.quote_asset} ({book.source})")


def walk_order_book(
    book: OrderBookDepth,
    quantity: Decimal | int | str,
    side: Side = "sell",
) -> SlippageResult:
    """Walk the book for a market order of `quantity` base units.

    `sell` consumes bids from the best (highest) price down, `buy` consumes asks upward.
    Slippage is measured vs mid in bps, positive = cost. If depth is exhausted the remainder
    is reported as `unfilled_qty` with `insufficient_depth=True`.
    """
    if side not in ("sell", "buy"):
        raise ValueError(f"side must be 'sell' or 'buy', got {side!r}")
    qty = parse_decimal_str(quantity, "quantity", allow_zero=False)
    if qty <= ZERO:
        raise ValueError("quantity must be > 0")
    mid = _mid(book)

    if side == "sell":
        levels = sorted(((p, q) for p, q in book.bids if q > ZERO), key=lambda x: -x[0])
    else:
        levels = sorted(((p, q) for p, q in book.asks if q > ZERO), key=lambda x: x[0])

    remaining = qty
    filled = ZERO
    notional = ZERO
    consumed = 0
    worst: Decimal | None = None
    for price, level_qty in levels:
        if remaining <= ZERO:
            break
        take = min(remaining, level_qty)
        filled += take
        notional += take * price
        remaining -= take
        consumed += 1
        worst = price

    with localcontext() as ctx:
        ctx.prec = 60
        if filled > ZERO:
            vwap: Decimal | None = (notional / filled).quantize(VWAP_QUANT, ROUND_HALF_EVEN)
            diff = (mid - vwap) if side == "sell" else (vwap - mid)
            bps: Decimal | None = (diff / mid * BPS).quantize(BPS_QUANT, ROUND_HALF_EVEN)
        else:
            vwap = None
            bps = None
    cost = (mid * filled - notional) if side == "sell" else (notional - mid * filled)

    return SlippageResult(
        source=book.source,
        asset=book.asset,
        quote_asset=book.quote_asset,
        side=side,
        event_time=book.event_time,
        requested_qty=qty,
        filled_qty=filled,
        unfilled_qty=remaining,
        notional_quote=notional,
        vwap=vwap,
        mid=mid,
        best_price=levels[0][0] if levels else None,
        worst_price=worst,
        levels_consumed=consumed,
        slippage_bps=bps,
        cost_quote=cost,
        insufficient_depth=remaining > ZERO,
    )


def estimate_slippage_try(
    book: OrderBookDepth,
    notional_try: Decimal | int | str,
    *,
    quote_price_try: Decimal | int | str,
    asset_price_try: Decimal | int | str | None = None,
    side: Side = "sell",
) -> SlippageResult:
    """"If we sell (or buy) X TRY worth of asset A, how far does price slip?"

    Quantity = `notional_try / asset_price_try` (MTM price; default `mid * quote_price_try`),
    rounded down to 1e-8. The cost in quote currency is converted with `quote_price_try`
    (e.g. USDT/TRY) into `cost_try`.
    """
    n_try = parse_decimal_str(notional_try, "notional_try", allow_zero=False)
    q_try = parse_decimal_str(quote_price_try, "quote_price_try", allow_zero=False)
    if n_try <= ZERO or q_try <= ZERO:
        raise ValueError("notional_try and quote_price_try must be > 0")
    if asset_price_try is None:
        a_try = _mid(book) * q_try
    else:
        a_try = parse_decimal_str(asset_price_try, "asset_price_try", allow_zero=False)
        if a_try <= ZERO:
            raise ValueError("asset_price_try must be > 0")
    with localcontext() as ctx:
        ctx.prec = 60
        qty = (n_try / a_try).quantize(QTY_QUANT, rounding=ROUND_DOWN)
    if qty <= ZERO:
        raise ValueError("notional_try too small for 1e-8 quantity resolution")
    result = walk_order_book(book, qty, side)
    return replace(result, notional_try=n_try, cost_try=result.cost_quote * q_try)


# --------------------------------------------------------------------------------------
# Synthetic depth (ADR-0008)
# --------------------------------------------------------------------------------------


def synthetic_order_book(
    asset: str,
    mid: Decimal | int | str,
    event_time: datetime,
    *,
    params: SyntheticDepthParams | None = None,
    config: LiquidityConfig | None = None,
    liquidity_multiplier: Decimal | int | str = ONE,
    spread_multiplier: Decimal | int | str | None = None,
    quote_asset: str = "USDT",
    source: str = "synthetic",
) -> OrderBookDepth:
    """Deterministic parametric L2 book around `mid` for replay without historical depth.

    Level i (0-based) is at ``mid * (1 -/+ (half_spread_bps + i * tick_bps) * s / 10000)``
    with quote notional ``base_depth_quote * decay^i * m`` where ``m`` is the
    `liquidity_multiplier` (< 1 in crisis) and ``s`` the `spread_multiplier`
    (default ``1 / m``, e.g. scenario `liquidity_spread_multiplier`). Bid prices round down,
    ask prices round up and quantities round down (conservative), all to 1e-8.
    """
    mid_d = parse_decimal_str(mid, "mid", allow_zero=False)
    m = parse_decimal_str(liquidity_multiplier, "liquidity_multiplier", allow_zero=False)
    if mid_d <= ZERO or m <= ZERO:
        raise ValueError("mid and liquidity_multiplier must be > 0")
    if params is None:
        params = (config if config is not None else load_liquidity_config()).depth_params(asset)

    with localcontext() as ctx:
        ctx.prec = 50
        if spread_multiplier is None:
            s = ONE / m
        else:
            s = parse_decimal_str(spread_multiplier, "spread_multiplier", allow_zero=False)
            if s <= ZERO:
                raise ValueError("spread_multiplier must be > 0")

        bids: list[tuple[Decimal, Decimal]] = []
        asks: list[tuple[Decimal, Decimal]] = []
        level_notional = params.base_depth_quote * m
        for i in range(params.levels):
            frac = (params.half_spread_bps + params.tick_bps * i) * s / BPS
            if frac >= ONE:
                break
            bid_px = (mid_d * (ONE - frac)).quantize(PRICE_QUANT, rounding=ROUND_DOWN)
            ask_px = (mid_d * (ONE + frac)).quantize(PRICE_QUANT, rounding=ROUND_UP)
            if bid_px > ZERO:
                bids.append(
                    (bid_px, (level_notional / bid_px).quantize(QTY_QUANT, rounding=ROUND_DOWN))
                )
            asks.append(
                (ask_px, (level_notional / ask_px).quantize(QTY_QUANT, rounding=ROUND_DOWN))
            )
            level_notional = level_notional * params.decay

    return OrderBookDepth(
        source=source,
        asset=asset,
        quote_asset=quote_asset,
        event_time=event_time,
        bids=bids,
        asks=asks,
    )
