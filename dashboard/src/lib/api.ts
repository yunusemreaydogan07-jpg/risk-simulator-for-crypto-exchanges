import type {
  ActionsResponse,
  BreachesResponse,
  CounterpartyPayload,
  DecisionRequest,
  DecisionResponse,
  HealthResponse,
  InTransitResponse,
  LcrPayload,
  LimitsResponse,
  MetricEnvelope,
  NoteDetail,
  NotesListResponse,
  PricesLatestResponse,
  RiskMarketResponse,
  StressPayload,
  ValuationPayload,
} from "./types";

export class ApiError extends Error {
  status: number;
  detail: unknown;

  constructor(status: number, message: string, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

const BACKEND_PREFIX = "/api/backend";

function extractErrorMessage(payload: unknown, fallback: string): string {
  if (!payload || typeof payload !== "object") return fallback;
  const obj = payload as Record<string, unknown>;
  if (typeof obj.detail === "string") return obj.detail;
  if (obj.detail && typeof obj.detail === "object") {
    const inner = obj.detail as Record<string, unknown>;
    if (typeof inner.error === "string") return inner.error;
  }
  if (typeof obj.error === "string") return obj.error;
  return fallback;
}

async function fetchJson<T>(
  path: string,
  init?: RequestInit & { acceptStatuses?: number[] },
): Promise<T> {
  const url = `${BACKEND_PREFIX}${path}`;
  const response = await fetch(url, {
    ...init,
    cache: "no-store",
    headers: {
      Accept: "application/json",
      ...init?.headers,
    },
  });

  const acceptStatuses = init?.acceptStatuses ?? [];
  const text = await response.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }

  if (!response.ok && !acceptStatuses.includes(response.status)) {
    const msg = extractErrorMessage(
      parsed,
      `HTTP ${response.status}: ${response.statusText}`,
    );
    throw new ApiError(response.status, msg, parsed);
  }

  return parsed as T;
}

export async function fetchHealth(): Promise<HealthResponse> {
  return fetchJson<HealthResponse>("/health", { acceptStatuses: [503] });
}

export async function fetchBalanceSheet(): Promise<
  MetricEnvelope<ValuationPayload>
> {
  return fetchJson<MetricEnvelope<ValuationPayload>>("/balance-sheet");
}

export async function fetchRiskMarket(): Promise<RiskMarketResponse> {
  return fetchJson<RiskMarketResponse>("/risk/market");
}

export async function fetchRiskLiquidity(): Promise<
  MetricEnvelope<LcrPayload>
> {
  return fetchJson<MetricEnvelope<LcrPayload>>("/risk/liquidity");
}

export async function fetchRiskCounterparty(): Promise<
  MetricEnvelope<CounterpartyPayload>
> {
  return fetchJson<MetricEnvelope<CounterpartyPayload>>("/risk/counterparty");
}

export async function fetchRiskStress(): Promise<
  MetricEnvelope<StressPayload>
> {
  return fetchJson<MetricEnvelope<StressPayload>>("/risk/stress");
}

export async function fetchTransfersInTransit(): Promise<InTransitResponse> {
  return fetchJson<InTransitResponse>("/transfers/in-transit");
}

export async function fetchLimits(): Promise<LimitsResponse> {
  return fetchJson<LimitsResponse>("/limits");
}

export async function fetchBreaches(limit = 50): Promise<BreachesResponse> {
  return fetchJson<BreachesResponse>(`/breaches?limit=${limit}`);
}

export async function fetchActions(limit = 50): Promise<ActionsResponse> {
  return fetchJson<ActionsResponse>(`/actions?limit=${limit}`);
}

export async function fetchNotes(limit = 30): Promise<NotesListResponse> {
  return fetchJson<NotesListResponse>(`/notes?limit=${limit}`);
}

export async function fetchNoteDetail(noteId: number): Promise<NoteDetail> {
  return fetchJson<NoteDetail>(`/notes/${noteId}`);
}

export async function fetchLatestPrices(): Promise<PricesLatestResponse> {
  return fetchJson<PricesLatestResponse>("/prices/latest");
}

export async function postActionDecision(
  actionRequestId: number,
  body: DecisionRequest,
): Promise<DecisionResponse> {
  return fetchJson<DecisionResponse>(`/actions/${actionRequestId}/decision`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
}
