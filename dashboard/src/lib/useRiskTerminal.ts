"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  fetchActions,
  fetchBalanceSheet,
  fetchBreaches,
  fetchHealth,
  fetchLatestPrices,
  fetchLimits,
  fetchNoteDetail,
  fetchNotes,
  fetchRiskCounterparty,
  fetchRiskLiquidity,
  fetchRiskMarket,
  fetchRiskStress,
  fetchTransfersInTransit,
  postActionDecision,
} from "./api";
import type {
  ActionRecord,
  BreachRecord,
  CounterpartyPayload,
  DecisionRequest,
  DecisionResponse,
  HealthResponse,
  InTransitResponse,
  LatestPriceItem,
  LcrPayload,
  LimitItem,
  MetricEnvelope,
  NoteDetail,
  NoteSummary,
  RiskMarketResponse,
  SseConnectionState,
  StreamDiagnosticEvent,
  StressPayload,
  ValuationPayload,
} from "./types";

export interface RiskTerminalState {
  loading: boolean;
  refreshing: boolean;
  health: HealthResponse | null;
  balanceSheet: MetricEnvelope<ValuationPayload> | null;
  market: RiskMarketResponse | null;
  liquidity: MetricEnvelope<LcrPayload> | null;
  counterparty: MetricEnvelope<CounterpartyPayload> | null;
  stress: MetricEnvelope<StressPayload> | null;
  transfers: InTransitResponse | null;
  limits: LimitItem[];
  limitsVersion: string | null;
  breaches: BreachRecord[];
  actions: ActionRecord[];
  notes: NoteSummary[];
  prices: Record<string, LatestPriceItem>;
  sliceErrors: Record<string, string>;
  sseState: SseConnectionState;
  lastEventAt: string | null;
  lastEventType: string | null;
  eventCount: number;
  recentEvents: StreamDiagnosticEvent[];
  selectedNoteId: number | null;
  selectedNote: NoteDetail | null;
  noteLoading: boolean;
  noteError: string | null;
}

function summarizeError(reason: unknown): string {
  if (reason instanceof ApiError) {
    return `${reason.status}: ${reason.message}`;
  }
  if (reason instanceof Error) {
    return reason.message;
  }
  return "Veri alınamadı";
}

function safeParseJson(raw: string): Record<string, unknown> | null {
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object"
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

export function useRiskTerminal() {
  const [state, setState] = useState<RiskTerminalState>({
    loading: true,
    refreshing: false,
    health: null,
    balanceSheet: null,
    market: null,
    liquidity: null,
    counterparty: null,
    stress: null,
    transfers: null,
    limits: [],
    limitsVersion: null,
    breaches: [],
    actions: [],
    notes: [],
    prices: {},
    sliceErrors: {},
    sseState: "BAĞLANIYOR",
    lastEventAt: null,
    lastEventType: null,
    eventCount: 0,
    recentEvents: [],
    selectedNoteId: null,
    selectedNote: null,
    noteLoading: false,
    noteError: null,
  });

  const refreshInFlightRef = useRef(false);
  const pendingRefreshRef = useRef(false);
  const debounceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const selectedNoteIdRef = useRef<number | null>(null);
  const loadedNoteIdRef = useRef<number | null>(null);

  const loadNoteDetail = useCallback(async (noteId: number) => {
    selectedNoteIdRef.current = noteId;
    setState((prev) => ({
      ...prev,
      selectedNoteId: noteId,
      noteLoading: true,
      noteError: null,
    }));
    try {
      const detail = await fetchNoteDetail(noteId);
      if (selectedNoteIdRef.current === noteId) {
        loadedNoteIdRef.current = noteId;
        setState((prev) => ({
          ...prev,
          selectedNote: detail,
          noteLoading: false,
          noteError: null,
        }));
      }
    } catch (err) {
      if (selectedNoteIdRef.current === noteId) {
        setState((prev) => ({
          ...prev,
          noteLoading: false,
          noteError: summarizeError(err),
        }));
      }
    }
  }, []);

  const refreshAll = useCallback(async (isInitial = false) => {
    if (refreshInFlightRef.current) {
      pendingRefreshRef.current = true;
      return;
    }
    refreshInFlightRef.current = true;
    if (!isInitial) {
      setState((prev) => ({ ...prev, refreshing: true }));
    }

    try {
      const results = await Promise.allSettled([
        fetchHealth(),
        fetchBalanceSheet(),
        fetchRiskMarket(),
        fetchRiskLiquidity(),
        fetchRiskCounterparty(),
        fetchRiskStress(),
        fetchTransfersInTransit(),
        fetchLimits(),
        fetchBreaches(50),
        fetchActions(50),
        fetchNotes(30),
        fetchLatestPrices(),
      ]);

      const [
        healthRes,
        bsRes,
        marketRes,
        liqRes,
        cpRes,
        stressRes,
        transfersRes,
        limitsRes,
        breachesRes,
        actionsRes,
        notesRes,
        pricesRes,
      ] = results;

      const errors: Record<string, string> = {};
      const keys = [
        "health",
        "balanceSheet",
        "market",
        "liquidity",
        "counterparty",
        "stress",
        "transfers",
        "limits",
        "breaches",
        "actions",
        "notes",
        "prices",
      ] as const;

      results.forEach((res, idx) => {
        if (res.status === "rejected") {
          errors[keys[idx]] = summarizeError(res.reason);
        }
      });

      const fetchedNotes =
        notesRes.status === "fulfilled" ? notesRes.value.items ?? [] : null;
      let targetNoteId = selectedNoteIdRef.current;
      if (fetchedNotes) {
        const stillExists =
          targetNoteId !== null &&
          fetchedNotes.some((n) => n.note_id === targetNoteId);
        if (!stillExists) {
          targetNoteId = fetchedNotes[0]?.note_id ?? null;
          selectedNoteIdRef.current = targetNoteId;
        }
      }

      setState((prev) => ({
        ...prev,
        loading: false,
        refreshing: false,
        health: healthRes.status === "fulfilled" ? healthRes.value : prev.health,
        balanceSheet:
          bsRes.status === "fulfilled" ? bsRes.value : prev.balanceSheet,
        market: marketRes.status === "fulfilled" ? marketRes.value : prev.market,
        liquidity: liqRes.status === "fulfilled" ? liqRes.value : prev.liquidity,
        counterparty:
          cpRes.status === "fulfilled" ? cpRes.value : prev.counterparty,
        stress: stressRes.status === "fulfilled" ? stressRes.value : prev.stress,
        transfers:
          transfersRes.status === "fulfilled"
            ? transfersRes.value
            : prev.transfers,
        limits:
          limitsRes.status === "fulfilled"
            ? limitsRes.value.limits ?? []
            : prev.limits,
        limitsVersion:
          limitsRes.status === "fulfilled"
            ? limitsRes.value.version
            : prev.limitsVersion,
        breaches:
          breachesRes.status === "fulfilled"
            ? breachesRes.value.items ?? []
            : prev.breaches,
        actions:
          actionsRes.status === "fulfilled"
            ? actionsRes.value.items ?? []
            : prev.actions,
        notes: fetchedNotes ?? prev.notes,
        prices:
          pricesRes.status === "fulfilled"
            ? pricesRes.value.prices ?? {}
            : prev.prices,
        sliceErrors: errors,
        selectedNoteId: targetNoteId,
      }));

      if (
        targetNoteId !== null &&
        loadedNoteIdRef.current !== targetNoteId
      ) {
        void loadNoteDetail(targetNoteId);
      }
    } finally {
      refreshInFlightRef.current = false;
      if (pendingRefreshRef.current) {
        pendingRefreshRef.current = false;
        void refreshAll(false);
      }
    }
  }, [loadNoteDetail]);

  const scheduleDebouncedRefresh = useCallback(() => {
    if (debounceTimerRef.current !== null) {
      clearTimeout(debounceTimerRef.current);
    }
    debounceTimerRef.current = setTimeout(() => {
      debounceTimerRef.current = null;
      void refreshAll(false);
    }, 200);
  }, [refreshAll]);

  const submitDecision = useCallback(
    async (
      actionRequestId: number,
      body: DecisionRequest,
    ): Promise<DecisionResponse> => {
      const response = await postActionDecision(actionRequestId, body);
      await refreshAll(false);
      return response;
    },
    [refreshAll],
  );

  // Initial parallel load
  useEffect(() => {
    void refreshAll(true);
  }, [refreshAll]);

  // Live SSE subscription + fallback polling ONLY while EventSource is not OPEN
  useEffect(() => {
    const source = new EventSource("/api/stream");

    const recordStreamEvent = (
      type: string,
      summary: string,
      shouldRefresh: boolean,
    ) => {
      const receivedAt = new Date().toISOString();
      setState((prev) => ({
        ...prev,
        sseState: "CANLI SSE",
        lastEventAt: receivedAt,
        lastEventType: type,
        eventCount: prev.eventCount + 1,
        recentEvents: [
          { type, receivedAt, summary },
          ...prev.recentEvents.slice(0, 14),
        ],
      }));
      if (shouldRefresh) {
        scheduleDebouncedRefresh();
      }
    };

    source.onopen = () => {
      setState((prev) => ({ ...prev, sseState: "CANLI SSE" }));
    };

    source.onerror = () => {
      const nextState: SseConnectionState =
        source.readyState === EventSource.CONNECTING
          ? "YENİDEN BAĞLANIYOR"
          : "BAĞLANIYOR";
      setState((prev) => ({ ...prev, sseState: nextState }));
    };

    const onSnapshot = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const reason = typeof data?.reason === "string" ? data.reason : "snapshot";
      const asOf = typeof data?.as_of === "string" ? data.as_of : "";
      recordStreamEvent("snapshot", `${reason}${asOf ? ` · ${asOf}` : ""}`, true);
    };

    const onLedger = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const payload =
        data?.payload && typeof data.payload === "object"
          ? (data.payload as Record<string, unknown>)
          : null;
      const wm =
        typeof payload?.watermark === "string"
          ? payload.watermark
          : typeof data?.event_time === "string"
            ? data.event_time
            : "";
      recordStreamEvent("ledger_committed", wm || "defter kaydı", true);
    };

    const onMetrics = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const payload =
        data?.payload && typeof data.payload === "object"
          ? (data.payload as Record<string, unknown>)
          : null;
      const asOf =
        typeof payload?.as_of === "string"
          ? payload.as_of
          : typeof data?.event_time === "string"
            ? data.event_time
            : "";
      recordStreamEvent("metrics", asOf || "yeni metrik epoch", true);
    };

    const onBreaches = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const payload =
        data?.payload && typeof data.payload === "object"
          ? (data.payload as Record<string, unknown>)
          : null;
      const limitId =
        typeof payload?.limit_id === "string" ? payload.limit_id : "ihlal";
      const newState =
        typeof payload?.new_state === "string"
          ? ` → ${payload.new_state}`
          : typeof payload?.status === "string"
            ? ` · ${payload.status}`
            : "";
      recordStreamEvent("breaches", `${limitId}${newState}`, true);
    };

    const onDlq = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const payload =
        data?.payload && typeof data.payload === "object"
          ? (data.payload as Record<string, unknown>)
          : null;
      const cls =
        typeof payload?.dlq_class === "string" ? payload.dlq_class : "dlq";
      recordStreamEvent("dlq", `sınıf: ${cls}`, true);
    };

    const onHeartbeat = (ev: MessageEvent<string>) => {
      const data = safeParseJson(ev.data);
      const ts = typeof data?.ts === "string" ? data.ts : "canlı nabız";
      recordStreamEvent("heartbeat", ts, false);
    };

    source.addEventListener("snapshot", onSnapshot as EventListener);
    source.addEventListener("ledger_committed", onLedger as EventListener);
    source.addEventListener("metrics", onMetrics as EventListener);
    source.addEventListener("breaches", onBreaches as EventListener);
    source.addEventListener("dlq", onDlq as EventListener);
    source.addEventListener("heartbeat", onHeartbeat as EventListener);

    const pollInterval = setInterval(() => {
      if (source.readyState !== EventSource.OPEN) {
        void refreshAll(false);
      }
    }, 15_000);

    return () => {
      clearInterval(pollInterval);
      if (debounceTimerRef.current !== null) {
        clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      source.close();
    };
  }, [refreshAll, scheduleDebouncedRefresh]);

  return {
    ...state,
    refreshAll: () => refreshAll(false),
    loadNoteDetail,
    submitDecision,
  };
}
