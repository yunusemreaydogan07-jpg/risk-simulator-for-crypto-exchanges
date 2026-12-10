"""Market data ingestion, multi-exchange aggregation, and historical CSV loading."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ingest.aggregator import (
    DEFAULT_OUTLIER_DEVIATION_PCT,
    DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT,
    AggregatedPrice,
    OrderBookSummary,
    aggregate_quotes,
    summarize_orderbook,
)
from ingest.clients import (
    BinanceClient,
    OkxClient,
    OrderBookDepth,
    PriceQuote,
    PriceSourceClient,
    PriceSourceError,
    load_cached_prices_csv,
)

if TYPE_CHECKING:
    from ingest.service import IngestService, PollResult

__all__ = [
    "AggregatedPrice",
    "BinanceClient",
    "DEFAULT_OUTLIER_DEVIATION_PCT",
    "DEFAULT_TWO_SOURCE_MAX_SPREAD_PCT",
    "IngestService",
    "OkxClient",
    "OrderBookDepth",
    "OrderBookSummary",
    "PollResult",
    "PriceQuote",
    "PriceSourceClient",
    "PriceSourceError",
    "aggregate_quotes",
    "load_cached_prices_csv",
    "summarize_orderbook",
]


def __getattr__(name: str) -> Any:
    if name in {"IngestService", "PollResult"}:
        from ingest import service as _service

        return getattr(_service, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
