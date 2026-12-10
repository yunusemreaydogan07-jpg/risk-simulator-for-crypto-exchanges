"""Multi-exchange median aggregation, outlier filtering, and orderbook summarization."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from events.envelope import parse_decimal_str
from ingest.clients import OrderBookDepth, PriceQuote

DEFAULT_OUTLIER_DEVIATION_PCT = Decimal("0.02")
DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT = Decimal("0.01")


def _decimal_median(values: Sequence[Decimal]) -> Decimal:
    """Compute exact Decimal median (average of middle two for even length)."""
    if not values:
        raise ValueError("Cannot compute median of empty sequence")
    ordered = sorted(values)
    n = len(ordered)
    mid_idx = n // 2
    if n % 2 == 1:
        return ordered[mid_idx]
    return (ordered[mid_idx - 1] + ordered[mid_idx]) / Decimal("2")


@dataclass(frozen=True)
class AggregatedPrice:
    """Result of multi-source spot price aggregation and outlier filtering."""

    asset: str
    quote_asset: str
    price: Decimal
    event_time: datetime
    accepted_sources: list[str]
    rejected_sources: list[str] = field(default_factory=list)
    is_derived: bool = False
    single_source: bool = False
    spread_warning: bool = False
    raw_quotes: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class OrderBookSummary:
    """Aggregated L2 orderbook liquidity metrics in Decimal."""

    source: str
    asset: str
    quote_asset: str
    event_time: datetime
    best_bid: Decimal
    best_ask: Decimal
    mid: Decimal
    spread_bps: Decimal
    bid_depth_usdt: Decimal
    ask_depth_usdt: Decimal


def aggregate_quotes(
    quotes: Sequence[PriceQuote],
    *,
    outlier_deviation_pct: Decimal = DEFAULT_OUTLIER_DEVIATION_PCT,
    two_source_max_spread_pct: Decimal = DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT,
    last_trusted_price: Decimal | None = None,
) -> AggregatedPrice:
    """Aggregate quotes from 1+ exchanges with ADR-0001 median and outlier rules.

    Note: `ingest` never converts crypto prices into TRY; each pair is aggregated
    strictly in its own `quote_asset` (e.g. `BTC/USDT` or `USDT/TRY`).
    """
    if not quotes:
        raise ValueError("quotes cannot be empty")

    outlier_tol = parse_decimal_str(
        outlier_deviation_pct, "outlier_deviation_pct", allow_zero=True
    )
    spread_tol = parse_decimal_str(
        two_source_max_spread_pct, "two_source_max_spread_pct", allow_zero=True
    )
    trusted: Decimal | None = None
    if last_trusted_price is not None:
        trusted = parse_decimal_str(
            last_trusted_price, "last_trusted_price", allow_zero=False
        )

    base_asset = quotes[0].asset
    quote_asset = quotes[0].quote_asset
    dedup_by_source: dict[str, PriceQuote] = {}
    for q in quotes:
        if q.asset != base_asset or q.quote_asset != quote_asset:
            raise ValueError(
                f"Mismatched pairs in aggregate_quotes: expected {base_asset}/{quote_asset}, "
                f"got {q.asset}/{q.quote_asset}"
            )
        prev = dedup_by_source.get(q.source)
        if prev is None or q.event_time >= prev.event_time:
            dedup_by_source[q.source] = q

    unique_quotes = list(dedup_by_source.values())
    raw_quotes = {q.source: q.price for q in unique_quotes}
    n = len(unique_quotes)

    if n == 1:
        only = unique_quotes[0]
        return AggregatedPrice(
            asset=base_asset,
            quote_asset=quote_asset,
            price=only.price,
            event_time=only.event_time,
            accepted_sources=[only.source],
            rejected_sources=[],
            is_derived=only.is_derived,
            single_source=True,
            spread_warning=False,
            raw_quotes=raw_quotes,
        )

    if n == 2:
        q1, q2 = unique_quotes[0], unique_quotes[1]
        low = min(q1.price, q2.price)
        rel_spread = abs(q1.price - q2.price) / low
        if rel_spread <= spread_tol:
            mid_price = (q1.price + q2.price) / Decimal("2")
            return AggregatedPrice(
                asset=base_asset,
                quote_asset=quote_asset,
                price=mid_price,
                event_time=max(q1.event_time, q2.event_time),
                accepted_sources=[q1.source, q2.source],
                rejected_sources=[],
                is_derived=q1.is_derived or q2.is_derived,
                single_source=False,
                spread_warning=False,
                raw_quotes=raw_quotes,
            )

        if trusted is not None:
            d1 = abs(q1.price - trusted)
            d2 = abs(q2.price - trusted)
            chosen, rejected = (q1, q2) if d1 <= d2 else (q2, q1)
            return AggregatedPrice(
                asset=base_asset,
                quote_asset=quote_asset,
                price=chosen.price,
                event_time=chosen.event_time,
                accepted_sources=[chosen.source],
                rejected_sources=[rejected.source],
                is_derived=chosen.is_derived,
                single_source=True,
                spread_warning=True,
                raw_quotes=raw_quotes,
            )

        mid_price = (q1.price + q2.price) / Decimal("2")
        return AggregatedPrice(
            asset=base_asset,
            quote_asset=quote_asset,
            price=mid_price,
            event_time=max(q1.event_time, q2.event_time),
            accepted_sources=[q1.source, q2.source],
            rejected_sources=[],
            is_derived=q1.is_derived or q2.is_derived,
            single_source=False,
            spread_warning=True,
            raw_quotes=raw_quotes,
        )

    # n >= 3: compute initial median and filter sources deviating > outlier_deviation_pct
    initial_median = _decimal_median([q.price for q in unique_quotes])
    accepted: list[PriceQuote] = []
    rejected_sources: list[str] = []

    for q in unique_quotes:
        deviation = abs(q.price - initial_median) / initial_median
        if deviation > outlier_tol:
            rejected_sources.append(q.source)
        else:
            accepted.append(q)

    if not accepted:
        # Fallback for an even bimodal split where initial_median lies > tol from every quote
        if trusted is not None:
            closest = min(unique_quotes, key=lambda q: abs(q.price - trusted))
            return AggregatedPrice(
                asset=base_asset,
                quote_asset=quote_asset,
                price=closest.price,
                event_time=closest.event_time,
                accepted_sources=[closest.source],
                rejected_sources=[q.source for q in unique_quotes if q.source != closest.source],
                is_derived=closest.is_derived,
                single_source=True,
                spread_warning=True,
                raw_quotes=raw_quotes,
            )
        return AggregatedPrice(
            asset=base_asset,
            quote_asset=quote_asset,
            price=initial_median,
            event_time=max(q.event_time for q in unique_quotes),
            accepted_sources=[q.source for q in unique_quotes],
            rejected_sources=[],
            is_derived=any(q.is_derived for q in unique_quotes),
            single_source=False,
            spread_warning=True,
            raw_quotes=raw_quotes,
        )

    final_price = _decimal_median([q.price for q in accepted])
    return AggregatedPrice(
        asset=base_asset,
        quote_asset=quote_asset,
        price=final_price,
        event_time=max(q.event_time for q in accepted),
        accepted_sources=[q.source for q in accepted],
        rejected_sources=rejected_sources,
        is_derived=any(q.is_derived for q in accepted),
        single_source=len(accepted) == 1,
        spread_warning=False,
        raw_quotes=raw_quotes,
    )


def summarize_orderbook(depth: OrderBookDepth) -> OrderBookSummary:
    """Summarize L2 orderbook bids and asks into top-of-book and depth metrics in Decimal."""
    if not depth.bids or not depth.asks:
        raise ValueError(
            f"Orderbook depth for {depth.asset}/{depth.quote_asset} ({depth.source}) "
            "must have non-empty bids and asks"
        )

    sorted_bids = sorted(depth.bids, key=lambda lvl: lvl[0], reverse=True)
    sorted_asks = sorted(depth.asks, key=lambda lvl: lvl[0])

    best_bid = sorted_bids[0][0]
    best_ask = sorted_asks[0][0]
    mid = (best_bid + best_ask) / Decimal("2")
    spread_bps = (
        ((best_ask - best_bid) / mid) * Decimal("10000")
        if mid > Decimal("0")
        else Decimal("0")
    )
    bid_depth_usdt = sum((px * qty for px, qty in sorted_bids), Decimal("0"))
    ask_depth_usdt = sum((px * qty for px, qty in sorted_asks), Decimal("0"))

    return OrderBookSummary(
        source=depth.source,
        asset=depth.asset,
        quote_asset=depth.quote_asset,
        event_time=depth.event_time,
        best_bid=best_bid,
        best_ask=best_ask,
        mid=mid,
        spread_bps=spread_bps,
        bid_depth_usdt=bid_depth_usdt,
        ask_depth_usdt=ask_depth_usdt,
    )
