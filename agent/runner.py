"""agent-runner: AI risk notes on limit breaches (Hafta 7; FR-7.1/7.2, NFR-8, NFR-9).

Consumes ``breaches`` under ``cg:agent``. For a ``limit_breach`` that worsens into a
configured severity (default RED only; YELLOW optional) it:

1. skips if a note for that ``breach_id`` already exists (idempotent on re-delivery;
   ``agent_notes`` UNIQUE (run_id, kind, subject_key) is the hard guarantee);
2. runs the LLM tool loop with ONLY the four read-only tools (:mod:`agent.tools`), every
   tool pinned to the breach ``as_of`` (no look-ahead);
3. verifies every number of the structured note against the tool outputs of this run
   (:mod:`agent.verify`) and checks that recommendations reference only the breach's own
   proposed actions; on failure it regenerates with feedback (``max_attempts``);
4. saves the note through ``POST /internal/notes`` — from THIS code, never from the LLM.
   Exhausted retries are saved with ``verification.passed = false`` (or skipped, if
   ``on_failure="skip"``).

agent-runner has no database connection: it only talks to Redis (``breaches``) and the api
over HTTP. The LLM never sees a write tool (``assert_read_only``) and never calls the
decision/approval endpoint.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from agent.llm import (
    DEFAULT_MAX_TURNS,
    LLMClient,
    LLMError,
    LLMRefusalError,
    LLMResponse,
    LLMUnavailableError,
    StructuredOutputError,
    ToolLoopExhausted,
    complete_structured,
    text_response,
    tool_use_response,
)
from agent.prompts import (
    BREACH_NOTE_SCHEMA,
    BREACH_SYSTEM_PROMPT,
    breach_user_prompt,
    render_breach_note,
)
from agent.tools import NoteSink, NoteSinkError, ReadOnlyApi, assert_read_only, build_breach_tools
from agent.verify import text_leaves, verify_numbers
from events.envelope import EventEnvelope, parse_aware_utc
from events.streams import CG_AGENT, STREAM_BREACHES, StreamClient

logger = logging.getLogger("agent")

BREACH_EVENT_TYPE = "limit_breach"
NOTE_KIND = "breach_note"


@dataclass(frozen=True)
class AgentConfig:
    severities: frozenset[str] = frozenset({"RED"})
    max_attempts: int = 3
    on_failure: str = "save_failed"  # "save_failed" | "skip"
    trivial_int_max: int = 10
    max_turns: int = DEFAULT_MAX_TURNS

    def __post_init__(self) -> None:
        bad = set(self.severities) - {"RED", "YELLOW"}
        if bad or not self.severities:
            raise ValueError(f"severities must be a non-empty subset of RED/YELLOW, got {bad}")
        if self.on_failure not in ("save_failed", "skip"):
            raise ValueError("on_failure must be save_failed|skip")
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")


@dataclass
class NoteOutcome:
    breach_id: int | None
    limit_id: str | None
    status: str  # saved | saved_unverified | exists | failed_skipped | ignored | invalid
    attempts: int = 0
    note_id: int | None = None
    created: bool = False
    verification: dict[str, Any] | None = None


@dataclass
class RunnerResult:
    outcomes: list[NoteOutcome] = field(default_factory=list)
    acked: int = 0
    deferred: int = 0


def _proposed_actions(payload: Mapping[str, Any], outputs: Sequence[Any]) -> dict[int, str]:
    """action_request_id -> action_type of this breach (stream payload + tool outputs)."""
    out: dict[int, str] = {}
    sources = [payload.get("actions") or []]
    for o in outputs:
        if isinstance(o, Mapping) and o.get("tool") == "get_limit_breach":
            b = o.get("breach") or {}
            if b.get("breach_id") == payload.get("breach_id"):
                sources.append(b.get("actions") or [])
    for acts in sources:
        for a in acts:
            if a.get("action_request_id") is not None:
                out[int(a["action_request_id"])] = str(a.get("action_type"))
    return out


def check_recommendations(data: Mapping[str, Any], proposed: Mapping[int, str]) -> list[str]:
    """Recommendations may only reference the breach's own proposed actions."""
    errs: list[str] = []
    types = set(proposed.values())
    for o in data.get("oneri") or []:
        aid, atype = o.get("action_request_id"), o.get("action_type")
        if aid is not None:
            if aid not in proposed:
                errs.append(f"öneri #{aid} bu ihlalin aksiyonlarından biri değil")
            elif proposed[aid] != atype:
                errs.append(f"öneri #{aid} türü {proposed[aid]}, {atype} değil")
        elif atype not in types:
            errs.append(f"öneri türü {atype} bu ihlal için önerilmemiş")
    return errs


class AgentRunner:
    def __init__(
        self,
        *,
        stream_client: StreamClient,
        llm: LLMClient,
        api_http: httpx.Client,
        config: AgentConfig | None = None,
        consumer_name: str = "agent-runner-1",
        internal_token: str | None = None,
    ) -> None:
        self.stream_client = stream_client
        self.llm = llm
        self.api = ReadOnlyApi(api_http)
        self.sink = NoteSink(api_http, internal_token)
        self.config = config or AgentConfig()
        self.consumer_name = consumer_name
        self._initialized = False

    def initialize(self) -> None:
        self.stream_client.ensure_group(STREAM_BREACHES, CG_AGENT, start_id="0")
        self._initialized = True

    # -- selection ----------------------------------------------------------------------

    def should_handle(self, env: EventEnvelope) -> bool:
        if env.event_type != BREACH_EVENT_TYPE:
            return False  # action_status_changed etc.
        p = env.payload
        return (
            p.get("new_state") in self.config.severities
            and p.get("transition", "worsened") == "worsened"
            and p.get("breach_id") is not None
        )

    # -- one breach ---------------------------------------------------------------------

    def handle_breach(self, payload: Mapping[str, Any]) -> NoteOutcome:
        breach_id = int(payload["breach_id"])
        limit_id = payload.get("limit_id")
        existing = self.sink.existing_breach_note(breach_id)
        if existing is not None:
            return NoteOutcome(breach_id, limit_id, "exists", note_id=existing.get("note_id"),
                               verification=existing.get("verification"))

        cap = parse_aware_utc(payload["as_of"], "as_of")
        tools = build_breach_tools(self.api, cap=cap)
        assert_read_only(tools)

        outputs: list[Any] = []
        call_log: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        feedback: list[str] = []
        last: tuple[dict[str, Any], str, dict[str, Any]] | None = None
        attempt = 0
        for attempt in range(1, self.config.max_attempts + 1):
            try:
                res = complete_structured(
                    self.llm, system=BREACH_SYSTEM_PROMPT,
                    prompt=breach_user_prompt(payload, feedback),
                    schema=BREACH_NOTE_SCHEMA, tools=tools, max_turns=self.config.max_turns,
                )
            except (StructuredOutputError, ToolLoopExhausted) as exc:
                history.append({"attempt": attempt, "passed": False, "error": str(exc)})
                feedback = [f"Cevap geçersizdi: {exc}. Yalnızca şemaya uyan JSON döndür."]
                continue
            except LLMRefusalError as exc:
                history.append({"attempt": attempt, "passed": False, "error": str(exc)})
                break
            for c in res.tool_calls:
                call_log.append({"attempt": attempt, **c.to_dict()})
                if not c.is_error:
                    outputs.append(c.output)
            ver = verify_numbers(text_leaves(res.data), outputs,
                                 trivial_int_max=self.config.trivial_int_max)
            rec_errs = check_recommendations(res.data, _proposed_actions(payload, outputs))
            vdict = {**ver.to_dict(), "recommendation_errors": rec_errs}
            vdict["passed"] = ver.passed and not rec_errs
            history.append({"attempt": attempt, "passed": vdict["passed"],
                            "unmatched": ver.unmatched, "recommendation_errors": rec_errs})
            last = (res.data, res.model, vdict)
            if vdict["passed"]:
                break
            feedback = []
            if ver.unmatched:
                feedback.append("Araç çıktılarında bulunmayan rakamlar: "
                                + ", ".join(ver.unmatched))
            feedback.extend(rec_errs)

        if last is None or (not last[2]["passed"] and self.config.on_failure == "skip"):
            logger.warning("breach %s: no verified note after %s attempts", breach_id, attempt)
            return NoteOutcome(breach_id, limit_id, "failed_skipped", attempts=attempt,
                               verification={"passed": False, "history": history})
        data, model, vdict = last
        vdict["history"] = history
        body = {
            "kind": NOTE_KIND,
            "breach_id": breach_id,
            "limit_id": limit_id,
            "as_of": cap.isoformat(),
            "model": model or self.llm.model,
            "note_markdown": render_breach_note(data, payload),
            "structured": data,
            "tool_calls": call_log,
            "verification": vdict,
            "attempts": attempt,
        }
        saved = self.sink.save(body)
        note = saved.get("note") or {}
        return NoteOutcome(
            breach_id, limit_id, "saved" if vdict["passed"] else "saved_unverified",
            attempts=attempt, note_id=note.get("note_id"), created=bool(saved.get("created")),
            verification=vdict,
        )

    # -- stream loop --------------------------------------------------------------------

    def _process(self, cursor: str, count: int, block_ms: int) -> RunnerResult:
        if not self._initialized:
            self.initialize()
        raw = self.stream_client.read_group_raw(
            streams={STREAM_BREACHES: cursor}, group=CG_AGENT, consumer=self.consumer_name,
            count=count, block_ms=block_ms,
        )
        result = RunnerResult()
        for _stream, mid, fields in raw:
            try:
                env = EventEnvelope.from_redis_fields(fields)
            except (KeyError, ValueError, TypeError) as exc:
                self.stream_client.publish_dlq(
                    "validation", fields, f"unparseable envelope: {exc}",
                    source_stream=STREAM_BREACHES, source_message_id=mid,
                )
                self.stream_client.ack(STREAM_BREACHES, CG_AGENT, mid)
                result.acked += 1
                continue
            if not self.should_handle(env):
                self.stream_client.ack(STREAM_BREACHES, CG_AGENT, mid)
                result.acked += 1
                continue
            try:
                outcome = self.handle_breach(env.payload)
            except (LLMUnavailableError, httpx.HTTPError, NoteSinkError) as exc:
                # transient (LLM or api down): leave pending, retried by recover_pending
                logger.warning("breach message %s deferred: %s", mid, exc)
                result.deferred += 1
                continue
            except LLMError as exc:
                logger.error("breach message %s: LLM error %s", mid, exc)
                outcome = NoteOutcome(env.payload.get("breach_id"), env.payload.get("limit_id"),
                                      "invalid")
            result.outcomes.append(outcome)
            self.stream_client.ack(STREAM_BREACHES, CG_AGENT, mid)
            result.acked += 1
        return result

    def process_once(self, *, count: int = 50, block_ms: int = 0) -> RunnerResult:
        return self._process(">", count, block_ms)

    def recover_pending(self, count: int = 50) -> RunnerResult:
        """Re-process this consumer's unacknowledged messages (crash / deferred)."""
        return self._process("0", count, 0)


# --------------------------------------------------------------------------------------
# Offline (mock) LLM for replays: deterministic, no network (SYSTEM_DESIGN §2.5 item 11)
# --------------------------------------------------------------------------------------

_BREACH_ID = re.compile(r"breach_id:\s*(\d+)")


class OfflineBreachLLM:
    """Deterministic template "LLM": calls get_limit_breach + get_exposure, then writes a
    note that quotes tool output values verbatim. For replays/demos without an API key."""

    model = "offline-template"

    def create(self, *, system: str, messages: list[dict[str, Any]],
               tools: list[dict[str, Any]], output_schema: dict[str, Any] | None,
               max_tokens: int) -> LLMResponse:
        first = messages[0]["content"]
        m = _BREACH_ID.search(first if isinstance(first, str) else str(first))
        if len(messages) == 1:
            return tool_use_response(
                ("get_limit_breach", {"breach_id": int(m.group(1)) if m else 0}),
                ("get_exposure", {}), model=self.model,
            )
        results: dict[str, Any] = {}
        for msg in messages:
            if msg["role"] != "user" or isinstance(msg["content"], str):
                continue
            for block in msg["content"]:
                if block.get("type") == "tool_result" and not block.get("is_error"):
                    try:
                        out = json.loads(block["content"])
                    except (TypeError, ValueError):
                        continue
                    results[out.get("tool", "")] = out
        lb = results.get("get_limit_breach") or {}
        b = lb.get("breach") or {}
        bs = ((results.get("get_exposure") or {}).get("sections") or {}).get(
            "balance_sheet") or {}
        stale = sorted(set(lb.get("stale_inputs") or [])
                       | set((results.get("get_exposure") or {}).get("stale_inputs") or []))
        data = {
            "baslik": f"{b.get('limit_id')} {b.get('new_state')}",
            "neden": (f"{b.get('limit_id')} değeri {b.get('value')}, eşik {b.get('threshold')}; "
                      f"durum {b.get('previous_state')} → {b.get('new_state')}."),
            "etki": (f"Borsa özsermayesi {bs.get('house_equity_try')} TRY, toplam varlık "
                     f"{bs.get('total_assets_try')} TRY."),
            "oneri": [
                {"action_type": a["action_type"], "action_request_id": a["action_request_id"],
                 "aciklama": a.get("message") or ""}
                for a in b.get("actions") or []
            ],
            "veri_uyarilari": [f"bayat girdi: {s}" for s in stale],
        }
        return text_response(data, model=self.model)
