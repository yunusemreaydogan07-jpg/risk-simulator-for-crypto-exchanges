"""Liquidity metric providers for the risk-engine (FR-5.2, FR-1.4; SYSTEM_DESIGN §2.6).

* `LcrProvider` (kind `"lcr"`, every epoch): crypto LCR over in-memory ledger balances,
  the epoch's `ValuationSnapshot` and the `internal_transfers` open at `as_of` (read-only
  PG, one reused autocommit connection). OVERDUE transfers freeze their risk owner
  (Akış C). Without a DSN, open transfers are treated as empty and the payload says
  `open_transfers_source: "none"`.
* `SlippageProvider` (kind `"slippage"`, every epoch = per simulated minute): cost of
  liquidating the house net open position per asset (and an optional fixed TRY stress
  notional) by walking an order book. The book comes from a pluggable
  `OrderBookSource` (e.g. `LatestOrderBookCache` in live mode); when none is available
  the deterministic `synthetic_order_book` (ADR-0008) is used with
  `mid_usdt = price_try / USDT/TRY` from the snapshot.

The liquidity math itself lives in `risk.liquidity` (pure, Decimal-only).
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

import psycopg

from events.envelope import parse_aware_utc, parse_decimal_str
from ingest.clients import OrderBookDepth
from risk.engine import MetricContext, MetricOutput, Schedule
from risk.liquidity import (
    compute_lcr,
    estimate_slippage_try,
    fetch_open_transfers,
    load_liquidity_config,
    synthetic_order_book,
)
from risk.liquidity_models import LiquidityConfig, OpenTransfer, SlippageResult

logger = logging.getLogger(__name__)

BASE_CURRENCY = "TRY"
DEFAULT_STRESS_NOTIONAL_TRY = Decimal("10000000")
_ZERO = Decimal("0")
_ONE = Decimal("1")


# ---------------------------------------------------------------------------
# LCR
# ---------------------------------------------------------------------------


class LcrProvider:
    """Crypto LCR = H / (alpha * L) every epoch; payload = `LcrResult.to_dict()` + source."""

    name = "lcr"
    schedule: Schedule = "epoch"

    def __init__(
        self,
        *,
        dsn: str | None = None,
        config: LiquidityConfig | None = None,
        frozen_counterparties: Iterable[str] = (),
        transfers_fetcher: Callable[[datetime], Iterable[OpenTransfer]] | None = None,
    ) -> None:
        self.dsn = dsn
        self.config = config if config is not None else load_liquidity_config()
        self.frozen_counterparties = tuple(sorted(frozen_counterparties))
        self._fetcher = transfers_fetcher
        self._conn: psycopg.Connection[Any] | None = None

    def _connection(self) -> psycopg.Connection[Any]:
        if self._conn is None or self._conn.closed:
            assert self.dsn is not None
            conn = psycopg.connect(self.dsn, autocommit=True)
            conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            self._conn = conn
        return self._conn

    def open_transfers(self, as_of: datetime) -> tuple[list[OpenTransfer], str]:
        """Open transfers at `as_of` and where they came from (`postgres|callable|none`)."""
        if self._fetcher is not None:
            return list(self._fetcher(as_of)), "callable"
        if self.dsn is None:
            return [], "none"
        try:
            return fetch_open_transfers(self._connection(), as_of), "postgres"
        except psycopg.OperationalError:
            logger.warning("LCR transfers query failed; reconnecting once", exc_info=True)
            self.close()
            return fetch_open_transfers(self._connection(), as_of), "postgres"

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def compute(self, ctx: MetricContext) -> MetricOutput:
        transfers, source = self.open_transfers(ctx.as_of)
        result = compute_lcr(
            ctx.mtm.get_account_balances(),
            ctx.snapshot,
            open_transfers=transfers,
            frozen_counterparties=self.frozen_counterparties,
            config=self.config,
            as_of=ctx.as_of,
        )
        payload = result.to_dict()
        payload["open_transfers_source"] = source
        payload["static_frozen_counterparties"] = list(self.frozen_counterparties)
        return MetricOutput(
            payload=payload,
            stale_inputs=frozenset(result.stale_inputs),
            partial=result.partial or ctx.snapshot.partial,
        )


# ---------------------------------------------------------------------------
# Order-book sources
# ---------------------------------------------------------------------------


class OrderBookSource(Protocol):
    """Returns a usable L2 book for `asset` at `as_of`, or None to fall back to synthetic."""

    def get(self, asset: str, as_of: datetime) -> OrderBookDepth | None: ...


class LatestOrderBookCache:
    """Small in-memory cache of the latest `OrderBookDepth` per asset (live mode).

    Books arrive via `update(book)` or, if `fetch` is given, by calling `fetch(asset)` on
    each `get` (e.g. a thin wrapper around `ingest` clients — never called in replay). A
    book is used only if `event_time <= as_of` and it is at most `max_age` old.
    """

    def __init__(
        self,
        fetch: Callable[[str], OrderBookDepth | None] | None = None,
        *,
        max_age: timedelta = timedelta(seconds=60),
    ) -> None:
        self._fetch = fetch
        self.max_age = max_age
        self._books: dict[str, OrderBookDepth] = {}

    def update(self, book: OrderBookDepth) -> None:
        prev = self._books.get(book.asset)
        if prev is None or book.event_time >= prev.event_time:
            self._books[book.asset] = book

    def get(self, asset: str, as_of: datetime) -> OrderBookDepth | None:
        name = asset.strip().upper()
        if self._fetch is not None:
            try:
                fetched = self._fetch(name)
            except Exception:  # noqa: BLE001 - a dead feed must not stop the engine
                logger.warning("order book fetch failed for %s", name, exc_info=True)
                fetched = None
            if fetched is not None:
                self.update(fetched)
        book = self._books.get(name)
        if book is None or book.event_time > as_of or as_of - book.event_time > self.max_age:
            return None
        return book


# ---------------------------------------------------------------------------
# Slippage
# ---------------------------------------------------------------------------


class SlippageProvider:
    """Liquidation cost of the house net open position (and a stress notional) per asset.

    For an asset `A` with house quantity `q` (long -> `sell`, short -> `buy`):

    * book: `order_book_source.get(A, as_of)` if it returns a book quoted in USDT,
      otherwise `synthetic_order_book(A, mid_usdt, as_of, liquidity_multiplier=m)` with
      `mid_usdt = price_try(A) / USDT/TRY`.
    * `USDT` itself is liquidated against TRY: the synthetic book is quoted in TRY with
      `mid = USDT/TRY` and its depth parameters are read as USDT-equivalent notionals
      (`base_depth_quote × USDT/TRY` TRY per level).
    * `position`: `estimate_slippage_try(book, |exposure_try|, …)`; `stress_notional`:
      the same for `stress_notional_try` (default 10M TRY, `None` disables), computed for
      every priced non-TRY asset even when the house is flat.
    """

    name = "slippage"
    schedule: Schedule = "epoch"

    def __init__(
        self,
        *,
        config: LiquidityConfig | None = None,
        liquidity_multiplier: Decimal | int | str = _ONE,
        spread_multiplier: Decimal | int | str | None = None,
        stress_notional_try: Decimal | int | str | None = DEFAULT_STRESS_NOTIONAL_TRY,
        order_book_source: OrderBookSource | None = None,
    ) -> None:
        self.config = config if config is not None else load_liquidity_config()
        self.liquidity_multiplier = parse_decimal_str(
            liquidity_multiplier, "liquidity_multiplier"
        )
        if self.liquidity_multiplier <= _ZERO:
            raise ValueError("liquidity_multiplier must be > 0")
        self.spread_multiplier = (
            parse_decimal_str(spread_multiplier, "spread_multiplier")
            if spread_multiplier is not None
            else None
        )
        self.stress_notional_try = (
            parse_decimal_str(stress_notional_try, "stress_notional_try")
            if stress_notional_try is not None
            else None
        )
        self.order_book_source = order_book_source

    def _usdt_try(self, ctx: MetricContext) -> Decimal | None:
        pt = ctx.snapshot.prices_used.get("USDT/TRY")
        if pt is not None and pt.price > _ZERO:
            return pt.price
        av = ctx.snapshot.by_asset.get("USDT")
        if av is not None and av.price_try > _ZERO:
            return av.price_try
        return None

    def _book(
        self, asset: str, price_try: Decimal, usdt_try: Decimal, as_of: datetime
    ) -> tuple[OrderBookDepth, Decimal, str]:
        """Return (book, quote_price_try, book_kind)."""
        if asset == "USDT":
            if self.order_book_source is not None:
                live = self.order_book_source.get(asset, as_of)
                if live is not None and live.quote_asset == "TRY":
                    return live, _ONE, "live"
            params = self.config.depth_params(asset)
            params = dataclasses.replace(
                params, base_depth_quote=params.base_depth_quote * usdt_try
            )
            book = synthetic_order_book(
                asset,
                price_try,
                as_of,
                params=params,
                liquidity_multiplier=self.liquidity_multiplier,
                spread_multiplier=self.spread_multiplier,
                quote_asset="TRY",
            )
            return book, _ONE, "synthetic"

        if self.order_book_source is not None:
            live = self.order_book_source.get(asset, as_of)
            if live is not None and live.quote_asset == "USDT":
                return live, usdt_try, "live"
        book = synthetic_order_book(
            asset,
            price_try / usdt_try,
            as_of,
            config=self.config,
            liquidity_multiplier=self.liquidity_multiplier,
            spread_multiplier=self.spread_multiplier,
        )
        return book, usdt_try, "synthetic"

    @staticmethod
    def _estimate(
        book: OrderBookDepth,
        notional_try: Decimal,
        quote_price_try: Decimal,
        price_try: Decimal,
        side: str,
    ) -> tuple[SlippageResult | None, str | None]:
        try:
            return (
                estimate_slippage_try(
                    book,
                    notional_try,
                    quote_price_try=quote_price_try,
                    asset_price_try=price_try,
                    side=side,  # type: ignore[arg-type]
                ),
                None,
            )
        except ValueError as exc:
            return None, str(exc)

    def compute(self, ctx: MetricContext) -> MetricOutput:
        as_of = parse_aware_utc(ctx.as_of, "as_of")
        snap = ctx.snapshot
        usdt_try = self._usdt_try(ctx)
        stale: set[str] = set()
        assets_out: dict[str, Any] = {}
        insufficient: list[str] = []
        total_cost = _ZERO
        skipped: dict[str, str] = {}

        for asset in sorted(snap.by_asset):
            if asset == BASE_CURRENCY:
                continue
            av = snap.by_asset[asset]
            if av.price_try <= _ZERO or usdt_try is None:
                skipped[asset] = "no_price"
                stale.update(av.stale_inputs or {asset})
                continue
            stale.update(av.stale_inputs)
            book, quote_price_try, kind = self._book(asset, av.price_try, usdt_try, as_of)
            qty = av.house_equity_qty
            entry: dict[str, Any] = {
                "book_kind": kind,
                "book_source": book.source,
                "book_event_time": book.event_time.isoformat(),
                "quote_asset": book.quote_asset,
                "quote_price_try": str(quote_price_try),
                "price_try": str(av.price_try),
                "house_qty": str(qty),
                "exposure_try": str(av.house_equity_try),
                "position": None,
                "position_error": None,
                "stress_notional": None,
                "stress_notional_error": None,
                "stale": av.stale,
                "stale_inputs": sorted(av.stale_inputs),
            }
            if qty != _ZERO:
                side = "sell" if qty > _ZERO else "buy"
                res, err = self._estimate(
                    book, abs(av.house_equity_try), quote_price_try, av.price_try, side
                )
                entry["position"] = res.to_dict() if res is not None else None
                entry["position_error"] = err
                if res is not None:
                    total_cost += res.cost_try or _ZERO
                    if res.insufficient_depth:
                        insufficient.append(asset)
            if self.stress_notional_try is not None:
                res, err = self._estimate(
                    book, self.stress_notional_try, quote_price_try, av.price_try, "sell"
                )
                entry["stress_notional"] = res.to_dict() if res is not None else None
                entry["stress_notional_error"] = err
            assets_out[asset] = entry

        payload: dict[str, Any] = {
            "as_of": as_of.isoformat(),
            "liquidity_multiplier": str(self.liquidity_multiplier),
            "spread_multiplier": (
                str(self.spread_multiplier) if self.spread_multiplier is not None else None
            ),
            "stress_notional_try": (
                str(self.stress_notional_try) if self.stress_notional_try is not None else None
            ),
            "usdt_try": str(usdt_try) if usdt_try is not None else None,
            "assets": assets_out,
            "skipped": skipped,
            "total_position_cost_try": str(total_cost),
            "insufficient_depth_assets": sorted(insufficient),
            "stale": bool(stale),
            "stale_inputs": sorted(stale),
            "partial": snap.partial,
        }
        return MetricOutput(payload=payload, stale_inputs=frozenset(stale), partial=snap.partial)
