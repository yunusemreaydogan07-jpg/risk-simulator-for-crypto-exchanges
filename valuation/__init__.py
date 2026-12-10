"""Decimal-only Mark-to-Market valuation engine and streaming service."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from valuation.models import (
    AccountBalanceState,
    AccountMeta,
    AssetValuation,
    PricePoint,
    ValuationSnapshot,
)
from valuation.mtm import LedgerSyncError, MarkToMarketEngine

if TYPE_CHECKING:
    from valuation.service import ValuationService

__all__ = [
    "AccountBalanceState",
    "AccountMeta",
    "AssetValuation",
    "LedgerSyncError",
    "MarkToMarketEngine",
    "PricePoint",
    "ValuationService",
    "ValuationSnapshot",
]


def __getattr__(name: str) -> Any:
    if name == "ValuationService":
        from valuation import service as _service

        return _service.ValuationService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
