"""Exchange market data clients and historical archive CSV loader."""

from __future__ import annotations

import csv
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from events.envelope import EventEnvelope, parse_aware_utc, parse_decimal_str


class PriceSourceError(RuntimeError):
    """Raised when an exchange price or orderbook source fails or returns invalid data."""


def _parse_positive_decimal(value: Any, field_name: str) -> Decimal:
    parsed = parse_decimal_str(value, field_name, allow_zero=False)
    if parsed <= Decimal("0"):
        raise ValueError(f"{field_name} must be > 0, got {parsed}")
    return parsed


def _parse_non_negative_decimal(value: Any, field_name: str) -> Decimal:
    parsed = parse_decimal_str(value, field_name, allow_zero=True)
    if parsed < Decimal("0"):
        raise ValueError(f"{field_name} must be >= 0, got {parsed}")
    return parsed


def _normalize_symbol_token(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip().upper()


def _normalize_source_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("source must be a non-empty string")
    return value.strip()


def _parse_json_no_float(raw_text: str) -> Any:
    """Decode JSON text converting any unquoted JSON float directly to Decimal."""
    return json.loads(raw_text, parse_float=Decimal)


def _parse_epoch_timestamp(raw_ts: str | int | Decimal) -> datetime:
    """Parse seconds, milliseconds, microseconds, or ISO-8601 timestamp into UTC datetime."""
    if isinstance(raw_ts, datetime):
        return parse_aware_utc(raw_ts, "timestamp")

    text = str(raw_ts).strip()
    if not text:
        raise ValueError("timestamp cannot be empty")

    # Try integer epoch (seconds / ms / us) first
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        val = int(text)
        abs_val = abs(val)
        if abs_val >= 10**14:
            # Microseconds
            sec, micros = divmod(val, 1_000_000)
            return datetime.fromtimestamp(sec, tz=timezone.utc) + timedelta(
                microseconds=micros
            )
        if abs_val >= 10**11:
            # Milliseconds
            sec, millis = divmod(val, 1_000)
            return datetime.fromtimestamp(sec, tz=timezone.utc) + timedelta(
                milliseconds=millis
            )
        # Seconds
        return datetime.fromtimestamp(val, tz=timezone.utc)

    return parse_aware_utc(text, "timestamp")


@dataclass(frozen=True)
class PriceQuote:
    """Normalized spot price observation from a single market source."""

    source: str
    asset: str
    quote_asset: str
    price: Decimal
    event_time: datetime
    is_derived: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _normalize_source_name(self.source))
        object.__setattr__(self, "asset", _normalize_symbol_token(self.asset, "asset"))
        object.__setattr__(
            self, "quote_asset", _normalize_symbol_token(self.quote_asset, "quote_asset")
        )
        object.__setattr__(self, "price", _parse_positive_decimal(self.price, "price"))
        object.__setattr__(
            self, "event_time", parse_aware_utc(self.event_time, "event_time")
        )
        if not isinstance(self.is_derived, bool):
            raise ValueError("is_derived must be a boolean")


@dataclass(frozen=True)
class OrderBookDepth:
    """Normalized L2 orderbook snapshot from a single market source."""

    source: str
    asset: str
    quote_asset: str
    event_time: datetime
    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _normalize_source_name(self.source))
        object.__setattr__(self, "asset", _normalize_symbol_token(self.asset, "asset"))
        object.__setattr__(
            self, "quote_asset", _normalize_symbol_token(self.quote_asset, "quote_asset")
        )
        object.__setattr__(
            self, "event_time", parse_aware_utc(self.event_time, "event_time")
        )
        parsed_bids = [
            (
                _parse_positive_decimal(px, "bid_price"),
                _parse_non_negative_decimal(qty, "bid_qty"),
            )
            for px, qty in self.bids
        ]
        parsed_asks = [
            (
                _parse_positive_decimal(px, "ask_price"),
                _parse_non_negative_decimal(qty, "ask_qty"),
            )
            for px, qty in self.asks
        ]
        object.__setattr__(self, "bids", parsed_bids)
        object.__setattr__(self, "asks", parsed_asks)


@runtime_checkable
class PriceSourceClient(Protocol):
    """Protocol implemented by exchange spot price and orderbook clients."""

    def fetch_spot_price(
        self,
        asset: str,
        quote_asset: str = "USDT",
    ) -> PriceQuote | None: ...

    def fetch_orderbook(
        self,
        asset: str,
        quote_asset: str = "USDT",
        limit: int = 20,
    ) -> OrderBookDepth | None: ...


class BinanceClient:
    """HTTP client for Binance Spot public ticker and orderbook endpoints."""

    source_name = "binance"

    def __init__(
        self,
        *,
        base_url: str = "https://api.binance.com",
        timeout: float = 5.0,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        symbol_overrides: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
        )
        self._symbol_overrides: dict[tuple[str, str], str] = {
            (k[0].strip().upper(), k[1].strip().upper()): v.strip().upper()
            for k, v in (symbol_overrides or {}).items()
        }

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _resolve_symbol(self, asset: str, quote_asset: str) -> str:
        pair = (_normalize_symbol_token(asset, "asset"), _normalize_symbol_token(quote_asset, "quote_asset"))
        return self._symbol_overrides.get(pair, f"{pair[0]}{pair[1]}")

    def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        url = path if self._owns_client else f"{self.base_url}{path}"
        try:
            resp = self._client.get(url, params=params)
            resp.raise_for_status()
            return _parse_json_no_float(resp.text)
        except httpx.HTTPError as exc:
            raise PriceSourceError(f"Binance HTTP error on {path}: {exc}") from exc
        except (ValueError, InvalidOperation) as exc:
            raise PriceSourceError(f"Binance invalid JSON payload on {path}: {exc}") from exc

    def fetch_spot_price(
        self,
        asset: str,
        quote_asset: str = "USDT",
        *,
        event_time: datetime | None = None,
    ) -> PriceQuote:
        norm_asset = _normalize_symbol_token(asset, "asset")
        norm_quote = _normalize_symbol_token(quote_asset, "quote_asset")
        symbol = self._resolve_symbol(norm_asset, norm_quote)
        data = self._get_json("/api/v3/ticker/price", {"symbol": symbol})
        if not isinstance(data, dict) or "price" not in data:
            raise PriceSourceError(f"Binance ticker response missing 'price': {data!r}")
        price = _parse_positive_decimal(data["price"], "binance.price")
        ts = parse_aware_utc(event_time, "event_time") if event_time is not None else datetime.now(timezone.utc)
        return PriceQuote(
            source=self.source_name,
            asset=norm_asset,
            quote_asset=norm_quote,
            price=price,
            event_time=ts,
            is_derived=False,
        )

    def fetch_orderbook(
        self,
        asset: str,
        quote_asset: str = "USDT",
        limit: int = 20,
        *,
        event_time: datetime | None = None,
    ) -> OrderBookDepth:
        norm_asset = _normalize_symbol_token(asset, "asset")
        norm_quote = _normalize_symbol_token(quote_asset, "quote_asset")
        symbol = self._resolve_symbol(norm_asset, norm_quote)
        data = self._get_json("/api/v3/depth", {"symbol": symbol, "limit": int(limit)})
        if not isinstance(data, dict) or "bids" not in data or "asks" not in data:
            raise PriceSourceError(f"Binance depth response missing bids/asks: {data!r}")

        try:
            bids = [
                (_parse_positive_decimal(lvl[0], "bid_price"), _parse_non_negative_decimal(lvl[1], "bid_qty"))
                for lvl in data["bids"]
            ]
            asks = [
                (_parse_positive_decimal(lvl[0], "ask_price"), _parse_non_negative_decimal(lvl[1], "ask_qty"))
                for lvl in data["asks"]
            ]
        except (IndexError, TypeError, ValueError) as exc:
            raise PriceSourceError(f"Binance malformed orderbook levels: {exc}") from exc

        ts = parse_aware_utc(event_time, "event_time") if event_time is not None else datetime.now(timezone.utc)
        return OrderBookDepth(
            source=self.source_name,
            asset=norm_asset,
            quote_asset=norm_quote,
            event_time=ts,
            bids=bids,
            asks=asks,
        )


class OkxClient:
    """HTTP client for OKX v5 public market ticker and orderbook endpoints."""

    source_name = "okx"

    def __init__(
        self,
        *,
        base_url: str = "https://www.okx.com",
        timeout: float = 5.0,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        inst_id_overrides: Mapping[tuple[str, str], str] | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
        )
        self._inst_id_overrides: dict[tuple[str, str], str] = {
            (k[0].strip().upper(), k[1].strip().upper()): v.strip().upper()
            for k, v in (inst_id_overrides or {}).items()
        }

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _resolve_inst_id(self, asset: str, quote_asset: str) -> str:
        pair = (_normalize_symbol_token(asset, "asset"), _normalize_symbol_token(quote_asset, "quote_asset"))
        return self._inst_id_overrides.get(pair, f"{pair[0]}-{pair[1]}")

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        url = path if self._owns_client else f"{self.base_url}{path}"
        try:
            resp = self._client.get(url, params=params)
            resp.raise_for_status()
            payload = _parse_json_no_float(resp.text)
        except httpx.HTTPError as exc:
            raise PriceSourceError(f"OKX HTTP error on {path}: {exc}") from exc
        except (ValueError, InvalidOperation) as exc:
            raise PriceSourceError(f"OKX invalid JSON payload on {path}: {exc}") from exc

        if not isinstance(payload, dict):
            raise PriceSourceError(f"OKX unexpected response type: {type(payload).__name__}")
        if str(payload.get("code", "")) != "0":
            raise PriceSourceError(
                f"OKX API error code={payload.get('code')!r} msg={payload.get('msg')!r}"
            )
        data = payload.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise PriceSourceError(f"OKX response missing data entry: {payload!r}")
        return data[0]

    def fetch_spot_price(
        self,
        asset: str,
        quote_asset: str = "USDT",
        *,
        event_time: datetime | None = None,
    ) -> PriceQuote:
        norm_asset = _normalize_symbol_token(asset, "asset")
        norm_quote = _normalize_symbol_token(quote_asset, "quote_asset")
        inst_id = self._resolve_inst_id(norm_asset, norm_quote)
        entry = self._get_json("/api/v5/market/ticker", {"instId": inst_id})
        if "last" not in entry:
            raise PriceSourceError(f"OKX ticker missing 'last': {entry!r}")

        price = _parse_positive_decimal(entry["last"], "okx.last")
        if event_time is not None:
            ts = parse_aware_utc(event_time, "event_time")
        elif entry.get("ts") is not None and str(entry["ts"]).strip():
            ts = _parse_epoch_timestamp(str(entry["ts"]))
        else:
            ts = datetime.now(timezone.utc)

        return PriceQuote(
            source=self.source_name,
            asset=norm_asset,
            quote_asset=norm_quote,
            price=price,
            event_time=ts,
            is_derived=False,
        )

    def fetch_orderbook(
        self,
        asset: str,
        quote_asset: str = "USDT",
        limit: int = 20,
        *,
        event_time: datetime | None = None,
    ) -> OrderBookDepth:
        norm_asset = _normalize_symbol_token(asset, "asset")
        norm_quote = _normalize_symbol_token(quote_asset, "quote_asset")
        inst_id = self._resolve_inst_id(norm_asset, norm_quote)
        entry = self._get_json("/api/v5/market/books", {"instId": inst_id, "sz": int(limit)})
        if "bids" not in entry or "asks" not in entry:
            raise PriceSourceError(f"OKX books response missing bids/asks: {entry!r}")

        try:
            bids = [
                (_parse_positive_decimal(lvl[0], "bid_price"), _parse_non_negative_decimal(lvl[1], "bid_qty"))
                for lvl in entry["bids"]
            ]
            asks = [
                (_parse_positive_decimal(lvl[0], "ask_price"), _parse_non_negative_decimal(lvl[1], "ask_qty"))
                for lvl in entry["asks"]
            ]
        except (IndexError, TypeError, ValueError) as exc:
            raise PriceSourceError(f"OKX malformed orderbook levels: {exc}") from exc

        if event_time is not None:
            ts = parse_aware_utc(event_time, "event_time")
        elif entry.get("ts") is not None and str(entry["ts"]).strip():
            ts = _parse_epoch_timestamp(str(entry["ts"]))
        else:
            ts = datetime.now(timezone.utc)

        return OrderBookDepth(
            source=self.source_name,
            asset=norm_asset,
            quote_asset=norm_quote,
            event_time=ts,
            bids=bids,
            asks=asks,
        )


def _is_header_row(row: list[str]) -> bool:
    """Detect whether the first CSV row is a header rather than numeric/data values."""
    if not row:
        return False
    first = row[0].strip().lower()
    header_tokens = {
        "open_time",
        "opentime",
        "timestamp",
        "time",
        "event_time",
        "trade_id",
        "id",
        "date",
        "datetime",
    }
    if first in header_tokens:
        return True
    # Also detect non-numeric text headers
    lowered = {cell.strip().lower() for cell in row}
    return bool(lowered & {"open", "high", "low", "close", "price", "quote_qty"})


def _looks_like_epoch_number(cell: str) -> bool:
    text = cell.strip()
    return text.isdigit() and int(text) >= 1_000_000_000


def _parse_archive_row(
    row: list[str],
    header_map: dict[str, int] | None,
) -> tuple[datetime, Decimal, str]:
    """Parse one CSV row (kline, trade, or named header) into (event_time, price, row_kind)."""
    if header_map is not None:
        ts_idx = next(
            (
                header_map[k]
                for k in (
                    "event_time",
                    "open_time",
                    "opentime",
                    "timestamp",
                    "time",
                    "close_time",
                    "closetime",
                )
                if k in header_map
            ),
            None,
        )
        px_idx = next(
            (
                header_map[k]
                for k in ("price", "close", "last")
                if k in header_map
            ),
            None,
        )
        if ts_idx is None or px_idx is None:
            raise ValueError(
                f"CSV header missing timestamp/price columns: {sorted(header_map)}"
            )
        ts = _parse_epoch_timestamp(row[ts_idx])
        price = _parse_positive_decimal(row[px_idx], "csv.price")
        kind = "kline" if "close" in header_map else "trade"
        return ts, price, kind

    # Headerless data.binance.vision formats:
    # 1) Spot/Futures kline (12 cols): [open_time, open, high, low, close, volume, close_time, ...]
    if len(row) >= 7 and _looks_like_epoch_number(row[0]) and _looks_like_epoch_number(row[6]):
        ts = _parse_epoch_timestamp(row[0])
        price = _parse_positive_decimal(row[4], "kline.close")
        return ts, price, "kline"

    # 2) Spot/Futures trade (5-7 cols): [trade_id, price, qty, quote_qty, time, is_buyer_maker, ...]
    if len(row) >= 5 and _looks_like_epoch_number(row[4]):
        ts = _parse_epoch_timestamp(row[4])
        price = _parse_positive_decimal(row[1], "trade.price")
        return ts, price, "trade"

    # 3) Minimal 2-col [timestamp, price]
    if len(row) >= 2:
        ts = _parse_epoch_timestamp(row[0])
        price = _parse_positive_decimal(row[1], "csv.price")
        return ts, price, "tick"

    raise ValueError(f"Unrecognized CSV price row format: {row!r}")


def load_cached_prices_csv(
    csv_path: Path | str,
    asset: str,
    quote_asset: str = "USDT",
    source: str = "binance_archive",
    *,
    run_id: str = "live",
    is_derived: bool = False,
    start_seq: int = 1,
) -> list[EventEnvelope]:
    """Load cached data.binance.vision kline or trade CSV rows into price_tick EventEnvelopes."""
    path = Path(csv_path)
    norm_asset = _normalize_symbol_token(asset, "asset")
    norm_quote = _normalize_symbol_token(quote_asset, "quote_asset")
    norm_source = _normalize_source_name(source)

    envelopes: list[EventEnvelope] = []
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.reader(fh)
        header_map: dict[str, int] | None = None
        seq = start_seq

        for row_idx, raw_row in enumerate(reader):
            row = [cell.strip() for cell in raw_row]
            if not row or all(cell == "" for cell in row):
                continue
            if row_idx == 0 and _is_header_row(row):
                header_map = {col.lower(): idx for idx, col in enumerate(row)}
                continue

            event_time, price, row_kind = _parse_archive_row(row, header_map)
            envelopes.append(
                EventEnvelope(
                    event_id=f"px-{norm_source}-{norm_asset}-{norm_quote}-{event_time.isoformat()}-{seq}",
                    event_type="price_tick",
                    event_time=event_time,
                    source=norm_source,
                    schema_version=1,
                    seq=seq,
                    run_id=run_id,
                    emitted_at=event_time,
                    payload={
                        "asset": norm_asset,
                        "quote_asset": norm_quote,
                        "price": str(price),
                        "sources": [norm_source],
                        "rejected_sources": [],
                        "is_derived": is_derived,
                        "single_source": True,
                        "spread_warning": False,
                        "row_kind": row_kind,
                    },
                )
            )
            seq += 1

    return envelopes
