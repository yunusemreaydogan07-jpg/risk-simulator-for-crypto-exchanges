"""LLM interface for the AI risk agent (Hafta 7; FR-7, NFR-9).

This module is the ONE place that talks to an LLM. Everything else (breach notes in
``agent.runner``, the weekly board report, scenario suggestions) goes through the small
interface below, so tests run with :class:`ScriptedLLMClient` and never touch the network.

Public interface (stable; other agent modules import these)
-----------------------------------------------------------

``LLMClient`` (Protocol)
    ``create(*, system, messages, tools, output_schema, max_tokens) -> LLMResponse``.
    ``model`` attribute: the model id recorded in ``agent_notes.model``.

``AnthropicLLMClient(model=DEFAULT_MODEL, *, effort=DEFAULT_EFFORT, ...)``
    Claude implementation (``anthropic`` SDK, Messages API, manual tool loop driven by
    :func:`run_tool_loop`). Adaptive thinking, ``output_config.effort``, structured output
    via ``output_config.format`` (JSON schema), automatic prompt caching and server-side
    refusal fallbacks (``fallbacks="default"``; pass ``fallbacks=None`` to disable).
    Credentials are resolved by the SDK (``ANTHROPIC_API_KEY`` or an ``ant auth login``
    profile). The SDK is imported lazily.

``ScriptedLLMClient(script)``
    Deterministic fake for tests and offline replays: returns pre-built responses (or
    calls a function per request) and records every request in ``.requests``. Build
    responses with :func:`text_response` / :func:`tool_use_response`.

``ToolSpec(name, description, input_schema, handler, read_only=True)``
    A client-side tool. ``handler(input: dict) -> JSON-able``; raise :class:`ToolError`
    for a clean ``is_error`` tool result.

``run_tool_loop(llm, *, system, prompt, tools=(), output_schema=None, ...) -> ToolLoopResult``
    Request -> execute tools -> loop until the model stops calling tools. Every executed
    call is logged as a :class:`ToolCall` (input, output, error) in ``result.tool_calls``
    — this log is what :mod:`agent.verify` checks numbers against and what is stored in
    ``agent_notes.tool_calls``.

``complete_structured(llm, *, system, prompt, schema, tools=(), ...) -> StructuredResult``
    ``run_tool_loop`` + parse the final text as JSON + validate it against ``schema``
    (subset of JSON Schema: type/properties/required/items/enum/additionalProperties).
    ``result.data`` is the parsed object, ``result.tool_calls`` the tool log. With
    ``tools=()`` it is a single structured completion.

Errors: :class:`LLMError` (base), :class:`LLMUnavailableError` (network / 5xx / rate limit
— retry later), :class:`LLMRefusalError`, :class:`StructuredOutputError`,
:class:`ToolLoopExhausted`.
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

DEFAULT_MODEL = os.getenv("AGENT_MODEL", "claude-opus-5-5")
DEFAULT_EFFORT = os.getenv("AGENT_EFFORT", "high")
DEFAULT_MAX_TOKENS = 16000
DEFAULT_MAX_TURNS = 10
FALLBACK_BETA = "server-side-fallback-2026-07-01"


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------


class LLMError(RuntimeError):
    """Base error of the LLM layer (non-retryable unless a subclass says otherwise)."""


class LLMUnavailableError(LLMError):
    """Transient: network error, 429 or 5xx after the SDK's own retries. Retry later."""


class LLMRefusalError(LLMError):
    """The model declined (``stop_reason == "refusal"``)."""

    def __init__(self, message: str, category: str | None = None) -> None:
        super().__init__(message)
        self.category = category


class StructuredOutputError(LLMError):
    """Final text was not valid JSON or did not match the schema."""

    def __init__(self, message: str, text: str = "") -> None:
        super().__init__(message)
        self.text = text


class ToolLoopExhausted(LLMError):
    """The model kept calling tools past ``max_turns``."""


class ToolError(Exception):
    """Raised by a tool handler; becomes an ``is_error`` tool_result for the model."""


# --------------------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------------------


def to_jsonable(obj: Any) -> Any:
    """JSON-safe copy: Decimal/float -> str (never float), datetime -> isoformat."""
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, float):
        return str(Decimal(repr(obj)))
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_jsonable(v) for v in obj]
    return str(obj)


@dataclass(frozen=True)
class ToolSpec:
    """A client-side tool exposed to the model. ``read_only`` is asserted by agent.tools."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    read_only: bool = True

    def to_api(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


@dataclass(frozen=True)
class ToolCall:
    """One executed tool call (audit log; stored in ``agent_notes.tool_calls``)."""

    turn: int
    tool_use_id: str
    name: str
    input: dict[str, Any]
    output: Any
    is_error: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn": self.turn,
            "tool_use_id": self.tool_use_id,
            "name": self.name,
            "input": to_jsonable(self.input),
            "output": to_jsonable(self.output),
            "is_error": self.is_error,
            "error": self.error,
        }


@dataclass(frozen=True)
class LLMResponse:
    """Provider-neutral response.

    ``content`` holds normalized ``text`` / ``tool_use`` blocks (dicts); ``raw_content`` is
    sent back unchanged as the assistant turn (keeps thinking/fallback blocks intact).
    """

    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str | None = None
    raw_content: list[Any] | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    stop_details: dict[str, Any] | None = None

    @property
    def text(self) -> str:
        return "".join(b.get("text", "") for b in self.content if b.get("type") == "text")

    @property
    def tool_uses(self) -> list[dict[str, Any]]:
        return [b for b in self.content if b.get("type") == "tool_use"]

    def assistant_content(self) -> list[Any]:
        return list(self.raw_content) if self.raw_content is not None else list(self.content)


@runtime_checkable
class LLMClient(Protocol):
    """Minimal LLM surface used by the agent. Implementations: Anthropic, scripted fake."""

    model: str

    def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        output_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMResponse: ...


# --------------------------------------------------------------------------------------
# Anthropic implementation
# --------------------------------------------------------------------------------------


class AnthropicLLMClient:
    """Claude via the official ``anthropic`` SDK (Messages API).

    * ``thinking={"type": "adaptive"}`` and ``output_config.effort`` (default ``high``).
    * ``output_config.format`` = JSON schema when ``output_schema`` is given.
    * Top-level ``cache_control`` (automatic prompt caching of the growing tool loop).
    * ``fallbacks="default"`` (beta ``server-side-fallback-2026-07-01``): on a refusal the
      API re-runs the request on a fallback model. ``fallbacks=None`` disables it.
    """

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        effort: str | None = DEFAULT_EFFORT,
        fallbacks: str | list[dict[str, str]] | None = "default",
        api_key: str | None = None,
        timeout: float | None = 300.0,
        max_retries: int = 2,
        client: Any = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.fallbacks = fallbacks
        if client is None:
            import anthropic  # lazy: keep `import agent` SDK-free

            kwargs: dict[str, Any] = {"max_retries": max_retries}
            if api_key:
                kwargs["api_key"] = api_key
            if timeout is not None:
                kwargs["timeout"] = timeout
            client = anthropic.Anthropic(**kwargs)
        self._client = client

    def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        output_schema: dict[str, Any] | None,
        max_tokens: int,
    ) -> LLMResponse:
        import anthropic

        output_config: dict[str, Any] = {}
        if self.effort:
            output_config["effort"] = self.effort
        if output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": output_schema}
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system,
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "cache_control": {"type": "ephemeral"},
        }
        if output_config:
            kwargs["output_config"] = output_config
        if tools:
            kwargs["tools"] = tools
        try:
            if self.fallbacks:
                resp = self._client.beta.messages.create(
                    **kwargs, betas=[FALLBACK_BETA], fallbacks=self.fallbacks
                )
            else:
                resp = self._client.messages.create(**kwargs)
        except anthropic.BadRequestError as exc:
            raise LLMError(f"bad request: {exc.message}") from exc
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise LLMError(f"credentials rejected: {exc.message}") from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailableError(f"rate limited: {exc.message}") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailableError(f"api error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailableError(f"connection error: {exc}") from exc

        content: list[dict[str, Any]] = []
        for block in resp.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                content.append({"type": "text", "text": block.text})
            elif btype == "tool_use":
                content.append({
                    "type": "tool_use", "id": block.id, "name": block.name,
                    "input": dict(block.input or {}),
                })
        stop_details = None
        sd = getattr(resp, "stop_details", None)
        if sd is not None:
            stop_details = {
                "category": getattr(sd, "category", None),
                "explanation": getattr(sd, "explanation", None),
            }
        usage = {}
        if getattr(resp, "usage", None) is not None:
            u = resp.usage
            usage = {
                k: getattr(u, k, None)
                for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                          "cache_creation_input_tokens")
            }
        return LLMResponse(
            content=content,
            stop_reason=resp.stop_reason,
            model=getattr(resp, "model", self.model),
            raw_content=list(resp.content),
            usage=usage,
            stop_details=stop_details,
        )


def default_client(model: str | None = None, **kwargs: Any) -> AnthropicLLMClient:
    """Claude client with the project defaults (model from ``AGENT_MODEL`` or Opus 5.5)."""
    return AnthropicLLMClient(model or DEFAULT_MODEL, **kwargs)


# --------------------------------------------------------------------------------------
# Scripted fake (tests / offline replay)
# --------------------------------------------------------------------------------------

_fake_ids = iter(range(1, 10**9))


def text_response(text_or_obj: Any, *, stop_reason: str = "end_turn",
                  model: str = "fake-model") -> LLMResponse:
    """A final response whose text is ``text_or_obj`` (dicts/lists are JSON-encoded)."""
    text = text_or_obj if isinstance(text_or_obj, str) else json.dumps(
        to_jsonable(text_or_obj), ensure_ascii=False
    )
    return LLMResponse(content=[{"type": "text", "text": text}], stop_reason=stop_reason,
                       model=model)


def tool_use_response(*calls: tuple[str, dict[str, Any]] | dict[str, Any],
                      text: str | None = None, model: str = "fake-model") -> LLMResponse:
    """A ``tool_use`` turn: ``calls`` are ``(name, input)`` tuples or ``{name, input}``."""
    content: list[dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    for c in calls:
        name, inp = (c["name"], c.get("input", {})) if isinstance(c, Mapping) else c
        content.append({"type": "tool_use", "id": f"toolu_fake_{next(_fake_ids)}",
                        "name": name, "input": dict(inp)})
    return LLMResponse(content=content, stop_reason="tool_use", model=model)


ScriptStep = LLMResponse | Callable[[dict[str, Any]], LLMResponse]


class ScriptedLLMClient:
    """Deterministic fake LLM.

    ``script`` is either a sequence of steps (each an :class:`LLMResponse` or a callable
    ``request -> LLMResponse``) consumed in order, or a single callable used for every
    request. ``request`` is ``{"system", "messages", "tools", "output_schema",
    "max_tokens"}`` (deep copy). All requests are kept in ``self.requests``.
    """

    def __init__(self, script: Sequence[ScriptStep] | Callable[[dict[str, Any]], LLMResponse],
                 model: str = "fake-model") -> None:
        self.model = model
        self._fn = script if callable(script) else None
        self._steps = list(script) if not callable(script) else []
        self.requests: list[dict[str, Any]] = []

    def create(self, *, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]], output_schema: dict[str, Any] | None,
               max_tokens: int) -> LLMResponse:
        request = copy.deepcopy({
            "system": system, "messages": messages, "tools": tools,
            "output_schema": output_schema, "max_tokens": max_tokens,
        })
        self.requests.append(request)
        if self._fn is not None:
            return self._fn(request)
        if not self._steps:
            raise LLMError("ScriptedLLMClient: script exhausted")
        step = self._steps.pop(0)
        return step(request) if callable(step) else step

    @property
    def remaining(self) -> int:
        return len(self._steps)


# --------------------------------------------------------------------------------------
# Tool loop / structured completion
# --------------------------------------------------------------------------------------


@dataclass
class ToolLoopResult:
    text: str
    tool_calls: list[ToolCall]
    messages: list[dict[str, Any]]
    responses: list[LLMResponse]
    model: str

    @property
    def turns(self) -> int:
        return len(self.responses)


@dataclass
class StructuredResult:
    data: Any
    text: str
    tool_calls: list[ToolCall]
    model: str
    turns: int
    usage: list[dict[str, Any]] = field(default_factory=list)


def _execute(tool: ToolSpec | None, name: str, inp: dict[str, Any]) -> tuple[Any, str | None]:
    if tool is None:
        return None, f"unknown tool {name!r}"
    try:
        return tool.handler(dict(inp)), None
    except ToolError as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 - surfaced to the model, logged in tool_calls
        return None, f"{type(exc).__name__}: {exc}"


def run_tool_loop(
    llm: LLMClient,
    *,
    system: str,
    prompt: str | list[dict[str, Any]],
    tools: Sequence[ToolSpec] = (),
    output_schema: dict[str, Any] | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> ToolLoopResult:
    """Manual agentic loop: call the model, run requested tools, feed results back.

    All tool results of one turn go back in ONE user message (parallel tool use). Tool
    errors are returned as ``is_error`` results, never dropped.
    """
    tool_map = {t.name: t for t in tools}
    if len(tool_map) != len(tools):
        raise ValueError("duplicate tool names")
    api_tools = [t.to_api() for t in tools]
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    calls: list[ToolCall] = []
    responses: list[LLMResponse] = []
    for turn in range(1, max_turns + 1):
        resp = llm.create(system=system, messages=messages, tools=api_tools,
                          output_schema=output_schema, max_tokens=max_tokens)
        responses.append(resp)
        if resp.stop_reason == "refusal":
            cat = (resp.stop_details or {}).get("category")
            raise LLMRefusalError(f"model refused (category={cat})", cat)
        if resp.stop_reason == "max_tokens":
            raise LLMError("response truncated at max_tokens")
        messages.append({"role": "assistant", "content": resp.assistant_content()})
        if resp.stop_reason == "pause_turn":
            continue
        uses = resp.tool_uses
        if not uses:
            return ToolLoopResult(text=resp.text, tool_calls=calls, messages=messages,
                                  responses=responses, model=resp.model or llm.model)
        results: list[dict[str, Any]] = []
        for tu in uses:
            out, err = _execute(tool_map.get(tu["name"]), tu["name"], tu.get("input") or {})
            calls.append(ToolCall(turn=turn, tool_use_id=tu["id"], name=tu["name"],
                                  input=dict(tu.get("input") or {}), output=out,
                                  is_error=err is not None, error=err))
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": tu["id"],
                "content": (f"Error: {err}" if err is not None
                            else json.dumps(to_jsonable(out), ensure_ascii=False)),
            }
            if err is not None:
                block["is_error"] = True
            results.append(block)
        messages.append({"role": "user", "content": results})
    raise ToolLoopExhausted(f"no final answer after {max_turns} turns")


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def parse_json_text(text: str) -> Any:
    """Parse model text as JSON (tolerates code fences / surrounding prose)."""
    s = text.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass
    m = _FENCE.search(s)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    start, end = s.find("{"), s.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(s[start:end + 1])
        except json.JSONDecodeError:
            pass
    raise StructuredOutputError("final text is not valid JSON", text)


_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,), "array": (list,), "string": (str,), "boolean": (bool,),
    "integer": (int,), "number": (int, float), "null": (type(None),),
}


def schema_errors(data: Any, schema: Mapping[str, Any], path: str = "$") -> list[str]:
    """Errors of ``data`` against a JSON-Schema subset (type, properties, required,
    additionalProperties=false, items, enum, minItems, anyOf)."""
    errs: list[str] = []
    if "anyOf" in schema:
        if all(schema_errors(data, s, path) for s in schema["anyOf"]):
            errs.append(f"{path}: matches no anyOf branch")
        return errs
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        ok = False
        for name in types:
            py = _TYPES.get(name, ())
            if isinstance(data, bool) and name in ("integer", "number"):
                continue
            if isinstance(data, py):
                ok = True
        if not ok:
            return [f"{path}: expected {t}, got {type(data).__name__}"]
    if "enum" in schema and data not in schema["enum"]:
        errs.append(f"{path}: {data!r} not in {schema['enum']}")
    if isinstance(data, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in data:
                errs.append(f"{path}: missing {req!r}")
        if schema.get("additionalProperties") is False:
            for k in data:
                if k not in props:
                    errs.append(f"{path}: unexpected {k!r}")
        for k, sub in props.items():
            if k in data:
                errs.extend(schema_errors(data[k], sub, f"{path}.{k}"))
    if isinstance(data, list):
        if len(data) < int(schema.get("minItems", 0)):
            errs.append(f"{path}: fewer than {schema['minItems']} items")
        if "items" in schema:
            for i, item in enumerate(data):
                errs.extend(schema_errors(item, schema["items"], f"{path}[{i}]"))
    return errs


def complete_structured(
    llm: LLMClient,
    *,
    system: str,
    prompt: str | list[dict[str, Any]],
    schema: dict[str, Any],
    tools: Sequence[ToolSpec] = (),
    max_turns: int = DEFAULT_MAX_TURNS,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> StructuredResult:
    """Tool loop + JSON-schema'd final answer. Raises StructuredOutputError on a bad answer."""
    loop = run_tool_loop(llm, system=system, prompt=prompt, tools=tools,
                         output_schema=schema, max_turns=max_turns, max_tokens=max_tokens)
    data = parse_json_text(loop.text)
    errs = schema_errors(data, schema)
    if errs:
        raise StructuredOutputError("schema mismatch: " + "; ".join(errs[:5]), loop.text)
    return StructuredResult(
        data=data, text=loop.text, tool_calls=loop.tool_calls, model=loop.model,
        turns=loop.turns, usage=[r.usage for r in loop.responses],
    )


__all__ = [
    "DEFAULT_EFFORT", "DEFAULT_MAX_TOKENS", "DEFAULT_MAX_TURNS", "DEFAULT_MODEL",
    "AnthropicLLMClient", "LLMClient", "LLMError", "LLMRefusalError", "LLMResponse",
    "LLMUnavailableError", "ScriptedLLMClient", "StructuredOutputError", "StructuredResult",
    "ToolCall", "ToolError", "ToolLoopExhausted", "ToolLoopResult", "ToolSpec",
    "complete_structured", "default_client", "parse_json_text", "run_tool_loop",
    "schema_errors", "text_response", "to_jsonable", "tool_use_response",
]
