"""The AI agent's tools: four read-only api endpoints, nothing else (FR-7.1, NFR-9, ADR-0007).

Two deliberately separate HTTP surfaces (SYSTEM_DESIGN §2.2 "agent-runner ve NFR-9"):

* :class:`ReadOnlyApi` — what the LLM's tool handlers hold. GET-only, and only the four
  paths in :data:`TOOL_ENDPOINTS` (``/agent/tools/*``). It has no method that could reach
  ``/internal/notes``, ``/actions/{id}/decision`` or any other write path.
* :class:`NoteSink` — used by agent-runner's OWN code (never wrapped as a tool) to post a
  verified note to ``POST /internal/notes`` and to check idempotency via ``GET /notes``.

Every tool is pinned to the breach ``as_of`` (``cap``): the model cannot ask for data after
the event it is explaining (no look-ahead in replays). agent-runner has no DB connection.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

import httpx

from agent.llm import ToolError, ToolSpec
from events.envelope import parse_aware_utc

TOOL_ENDPOINTS: dict[str, str] = {
    "get_exposure": "/agent/tools/exposure",
    "get_limit_breach": "/agent/tools/limit_breach",
    "get_price_history": "/agent/tools/price_history",
    "get_news": "/agent/tools/news",
}
READ_ONLY_TOOLS: frozenset[str] = frozenset(TOOL_ENDPOINTS)
PRICE_INTERVALS = ("raw", "5m", "15m", "1h", "4h", "1d")
INTERNAL_TOKEN_HEADER = "X-Internal-Token"


class ReadOnlyApi:
    """GET-only client restricted to the agent tool endpoints."""

    def __init__(self, http: httpx.Client) -> None:
        self._http = http

    def get(self, path: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if path not in TOOL_ENDPOINTS.values():
            raise PermissionError(f"agent tools may only GET {sorted(TOOL_ENDPOINTS.values())}")
        clean = {k: (v.isoformat() if isinstance(v, datetime) else v)
                 for k, v in params.items() if v is not None}
        try:
            resp = self._http.get(path, params=clean)
        except httpx.HTTPError as exc:
            raise ToolError(f"api unreachable: {exc}") from exc
        if resp.status_code != 200:
            try:
                detail = resp.json().get("detail")
            except ValueError:
                detail = resp.text[:200]
            raise ToolError(f"HTTP {resp.status_code}: {detail}")
        return resp.json()  # type: ignore[no-any-return]


class NoteSinkError(RuntimeError):
    """The api rejected or could not store a note (retry later)."""


class NoteSink:
    """agent-runner's note write path (``POST /internal/notes``). NOT a tool."""

    def __init__(self, http: httpx.Client, token: str | None = None) -> None:
        self._http = http
        self._headers = {INTERNAL_TOKEN_HEADER: token} if token else {}

    def existing_breach_note(self, breach_id: int) -> dict[str, Any] | None:
        resp = self._http.get("/notes", params={"kind": "breach_note", "breach_id": breach_id,
                                                "limit": 1})
        resp.raise_for_status()
        items = resp.json().get("items") or []
        return items[0] if items else None

    def save(self, note: Mapping[str, Any]) -> dict[str, Any]:
        resp = self._http.post("/internal/notes", json=dict(note), headers=self._headers)
        if resp.status_code not in (200, 201):
            raise NoteSinkError(f"POST /internal/notes -> {resp.status_code}: {resp.text[:300]}")
        return resp.json()  # type: ignore[no-any-return]


def _cap(value: Any, cap: datetime) -> datetime:
    """Parse an optional model-supplied time and clamp it to ``cap`` (no look-ahead)."""
    if value in (None, ""):
        return cap
    try:
        t = parse_aware_utc(str(value), "as_of")
    except (TypeError, ValueError) as exc:
        raise ToolError(f"invalid timestamp {value!r}; use ISO-8601 with offset") from exc
    return min(t, cap)


def _int(inp: Mapping[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    v = inp.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, (int, str)):
        raise ToolError(f"{key} must be an integer")
    try:
        n = int(v)
    except ValueError as exc:
        raise ToolError(f"{key} must be an integer") from exc
    if not lo <= n <= hi:
        raise ToolError(f"{key} must be in [{lo}, {hi}]")
    return n


def build_breach_tools(api: ReadOnlyApi, *, cap: datetime) -> list[ToolSpec]:
    """The four read-only tools, all bounded by ``cap`` (= the breach ``as_of``)."""
    cap_s = cap.isoformat()

    def get_exposure(inp: dict[str, Any]) -> dict[str, Any]:
        return api.get(TOOL_ENDPOINTS["get_exposure"], {"as_of": _cap(inp.get("as_of"), cap)})

    def get_limit_breach(inp: dict[str, Any]) -> dict[str, Any]:
        bid, lid = inp.get("breach_id"), inp.get("limit_id")
        if (bid is None) == (lid is None):
            raise ToolError("give exactly one of breach_id or limit_id")
        params: dict[str, Any] = {"as_of": cap}
        if bid is not None:
            params["breach_id"] = _int(inp, "breach_id", 0, 1, 2**62)
        else:
            params["limit_id"] = str(lid)
        return api.get(TOOL_ENDPOINTS["get_limit_breach"], params)

    def get_price_history(inp: dict[str, Any]) -> dict[str, Any]:
        asset = str(inp.get("asset") or "").strip().upper()
        if not asset:
            raise ToolError("asset is required, e.g. BTC, USDT, FTT")
        hours = _int(inp, "lookback_hours", 48, 1, 24 * 30)
        interval = str(inp.get("interval") or "1h")
        if interval not in PRICE_INTERVALS:
            raise ToolError(f"interval must be one of {list(PRICE_INTERVALS)}")
        return api.get(TOOL_ENDPOINTS["get_price_history"], {
            "asset": asset, "start": cap - timedelta(hours=hours), "end": cap,
            "as_of": cap, "interval": interval,
        })

    def get_news(inp: dict[str, Any]) -> dict[str, Any]:
        hours = _int(inp, "window_hours", 72, 1, 24 * 30)
        return api.get(TOOL_ENDPOINTS["get_news"], {"as_of": cap, "window_hours": hours})

    return [
        ToolSpec(
            name="get_exposure",
            description=(
                "Borsanın bilanço, karşı taraf maruziyeti, net açık pozisyon, likidite (LCR) ve "
                f"stres özetini döndürür (TRY, salt-okunur). Varsayılan zaman {cap_s}; daha "
                "ileri bir zaman istenemez. Her bölümde as_of ve stale bayrağı vardır; stale "
                "ise notta belirt."
            ),
            input_schema={
                "type": "object",
                "properties": {"as_of": {
                    "type": "string",
                    "description": f"ISO-8601 (ofsetli). Boş bırak = {cap_s}. Sonrası kırpılır.",
                }},
                "additionalProperties": False,
            },
            handler=get_exposure,
        ),
        ToolSpec(
            name="get_limit_breach",
            description=(
                "Bir limit ihlalinin kaydını döndürür: değer, eşik, önceki/yeni renk, eşik "
                "farkı, limit tanımı, önerilen aksiyonlar (yalnızca öneri; onay insanın) ve "
                "önceki geçişler. breach_id ya da limit_id'den tam olarak birini ver."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "breach_id": {"type": "integer", "description": "limit_breaches.id"},
                    "limit_id": {"type": "string",
                                 "description": "ör. stress.worst_loss_to_equity"},
                },
                "additionalProperties": False,
            },
            handler=get_limit_breach,
        ),
        ToolSpec(
            name="get_price_history",
            description=(
                "Bir varlığın TRY fiyat geçmişi (ihlal anına kadar) ve hazır özet: ilk, son, "
                "min, max, değişim yüzdesi (change_pct), zirveden düşüş yüzdesi "
                "(drawdown_from_max_pct)."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "asset": {"type": "string", "description": "Varlık kodu, ör. BTC, FTT, USDT"},
                    "lookback_hours": {"type": "integer", "minimum": 1, "maximum": 720,
                                       "description": "Geriye bakış (saat), varsayılan 48"},
                    "interval": {"type": "string", "enum": list(PRICE_INTERVALS),
                                 "description": "Örnekleme aralığı, varsayılan 1h"},
                },
                "required": ["asset"],
                "additionalProperties": False,
            },
            handler=get_price_history,
        ),
        ToolSpec(
            name="get_news",
            description=(
                "İhlal anına kadar yayımlanmış haberler (ileriye bakış yok): başlık, özet, "
                "kaynak, etiketler, ilgili varlıklar ve karşı taraflar."
            ),
            input_schema={
                "type": "object",
                "properties": {"window_hours": {
                    "type": "integer", "minimum": 1, "maximum": 720,
                    "description": "Geriye bakış penceresi (saat), varsayılan 72",
                }},
                "additionalProperties": False,
            },
            handler=get_news,
        ),
    ]


_WRITE_HINTS = ("decision", "approve", "reject", "execute", "transfer", "note", "post",
                "write", "insert", "update", "delete", "hedge", "stop", "withdraw")


def assert_read_only(tools: Iterable[ToolSpec]) -> None:
    """NFR-9 guard: the tool list may only contain the four read-only tools."""
    for t in tools:
        if t.name not in READ_ONLY_TOOLS:
            raise PermissionError(f"tool {t.name!r} is not an allowed read-only agent tool")
        if not t.read_only:
            raise PermissionError(f"tool {t.name!r} is not read-only")
        if any(h in t.name.lower() for h in _WRITE_HINTS):
            raise PermissionError(f"tool {t.name!r} looks like a write tool")
