export type TerminalTab =
  | "overview"
  | "balance"
  | "liquidity"
  | "limits"
  | "notes"
  | "health";

export type SseConnectionState =
  | "CANLI SSE"
  | "BAĞLANIYOR"
  | "YENİDEN BAĞLANIYOR";

export type ColourState = "GREEN" | "YELLOW" | "RED";

export type LimitStatus =
  | "GREEN"
  | "YELLOW"
  | "RED"
  | "RED_PENDING_APPROVAL"
  | "MITIGATED"
  | "REJECTED";

export type ActionStatus =
  | "NOTIFIED"
  | "PENDING_APPROVAL"
  | "MITIGATED"
  | "REJECTED"
  | "EXPIRED";

export type AccessStatus =
  | "reachable"
  | "deferred"
  | "unreachable"
  | "frozen"
  | "in_transit"
  | "unknown_tier";

export type NoteKind = "breach_note" | "board_report" | "scenario_suggestion";

export interface MetricEnvelope<TPayload> {
  id?: number;
  run_id: string;
  source?: string;
  as_of: string;
  kind: string;
  ledger_watermark: string | null;
  max_entry_id: number;
  price_snapshot_id: number | null;
  price_snapshot_hash?: string | null;
  stale_inputs: string[];
  stale: boolean;
  partial: boolean;
  payload: TPayload;
  computed_at?: string;
}

export interface HealthResponse {
  run_id: string;
  checked_at: string;
  status: "ok" | "degraded";
  postgres: { ok: boolean; error?: string };
  redis: { ok: boolean; error?: string };
  ledger: {
    watermark: {
      stream_scope: string;
      batch_seq: number;
      watermark: string | null;
      transfers_barrier: string | null;
      trades_barrier: string | null;
      max_entry_id: number;
      updated_at: string;
    } | null;
    watermark_age_seconds: string | null;
  };
  metrics: {
    latest_as_of: string | null;
    watermark_gap_seconds: string | null;
  };
  prices: {
    key: string;
    pairs: Record<
      string,
      {
        event_time: string | null;
        age_seconds?: string;
        age_vs_watermark_seconds?: string | null;
        error?: string;
      }
    >;
    oldest_event_time: string | null;
    max_age_seconds: string | null;
    max_age_vs_watermark_seconds: string | null;
  } | null;
  streams: Record<
    string,
    {
      key?: string;
      length?: number;
      groups?: Record<
        string,
        {
          lag: number | null;
          pending: number;
          consumers: number;
          last_delivered_id: string | null;
          entries_read: number | null;
        }
      >;
      missing_groups?: string[];
      error?: string;
    }
  > | null;
  dlq: {
    key: string;
    length: number;
    by_class: Record<string, number>;
    by_class_truncated: boolean;
  } | null;
}

export interface AssetValuation {
  asset: string;
  price_try: string;
  assets_qty: string;
  assets_try: string;
  liabilities_qty: string;
  liabilities_try: string;
  house_equity_qty: string;
  house_equity_try: string;
  net_open_position_qty: string;
  net_open_position_try: string;
  stale: boolean;
  stale_inputs: string[];
}

export interface ValuationPayload {
  as_of?: string;
  ledger_watermark?: string | null;
  max_entry_id?: number;
  total_assets_try: string;
  customer_liabilities_try: string;
  house_equity_try: string;
  by_location: Record<string, string>;
  by_asset: Record<string, AssetValuation>;
  by_counterparty: Record<string, string>;
  stale_inputs: string[];
  partial: boolean;
}

export interface NetOpenPositionItem {
  asset: string;
  qty: string;
  price_try: string;
  exposure_try: string;
  direction: "long" | "short" | "flat";
  stale: boolean;
  stale_inputs: string[];
}

export interface NetOpenPositionPayload {
  positions: Record<string, NetOpenPositionItem>;
  net_exposure_try: string;
  gross_long_try: string;
  gross_short_try: string;
  gross_exposure_try: string;
  base_currency_try: string;
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
}

export interface VarResultPayload {
  method: string;
  as_of: string;
  confidence: string;
  horizon_days: number;
  var_try: string | null;
  es_try: string | null;
  observations: number;
  sample_period_minutes: number;
  time_scaling_factor: string;
  exposure_try: string;
  insufficient_data: boolean;
  zero_position: boolean;
  missing_history: string[];
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
  window_start: string | null;
  window_end: string | null;
  details: Record<string, unknown>;
}

export interface EwmaVolatilityPayload {
  asset: string;
  as_of: string;
  ewma_lambda: string;
  observations: number;
  sample_period_minutes: number;
  volatility_per_period: string | null;
  volatility_horizon: string | null;
  volatility_annualized: string | null;
  last_return_time: string | null;
  insufficient_data: boolean;
}

export interface MarketRiskPayload {
  var: Record<string, VarResultPayload>;
  ewma_volatility: Record<string, EwmaVolatilityPayload>;
  config: {
    confidence: string;
    horizon_days: number;
    sample_period_minutes: number;
    lookback_days: number;
    min_observations: number;
    ewma_lambda: string;
    annualization_days: number;
    history_max_age_minutes: number;
    methods: string[];
  };
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
}

export interface RiskMarketResponse {
  run_id: string;
  as_of: string | null;
  source: string;
  net_open_position:
    | MetricEnvelope<NetOpenPositionPayload>
    | {
        source: string;
        as_of: string;
        payload: NetOpenPositionPayload;
        stale_inputs: string[];
        stale: boolean;
        partial: boolean;
      }
    | null;
  market_risk: MetricEnvelope<MarketRiskPayload> | null;
}

export interface TierAccessPayload {
  access_tier: string;
  status: AccessStatus;
  haircut: string;
  available_at: string | null;
  reason: string;
}

export interface LocationLiquidityPayload {
  account_code: string;
  access_tier: string;
  counterparty: string | null;
  access: TierAccessPayload;
  gross_try: string;
  liquid_try: string;
  by_asset_liquid_try: Record<string, string>;
}

export interface TierLiquidityPayload {
  access_tier: string;
  gross_try: string;
  liquid_try: string;
}

export interface LcrTransferItem {
  correlation_id: string;
  source_account_code: string;
  dest_account_code: string;
  in_transit_account_code: string;
  counterparty_ref: string | null;
  asset: string;
  amount: string;
  initiated_at: string;
  expected_by: string;
  status: "OVERDUE" | "INITIATED";
  overdue_seconds?: number;
  due_in_seconds?: number;
  value_try: string | null;
}

export interface LcrPayload {
  as_of: string;
  lcr: string | null;
  band: "green" | "yellow" | "red";
  liquid_assets_try: string;
  customer_liabilities_try: string;
  alpha: string;
  stressed_outflow_try: string;
  horizon_seconds: number;
  by_location: Record<string, LocationLiquidityPayload>;
  by_tier: Record<string, TierLiquidityPayload>;
  by_asset: Record<string, string>;
  in_transit_try: string;
  frozen_counterparties: string[];
  overdue: LcrTransferItem[];
  expected_arrivals: LcrTransferItem[];
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
  price_snapshot_as_of: string | null;
  open_transfers_source?: string;
}

export interface CounterpartyExposureItem {
  counterparty: string;
  category: string;
  exposure_try: string;
  in_transit_try: string;
  by_location: Record<string, string>;
  by_asset: Record<string, string>;
  share_of_total_assets: string | null;
  share_of_counterparty_exposure: string | null;
  exposure_to_equity: string | null;
  stale: boolean;
  stale_inputs: string[];
}

export interface CounterpartyPayload {
  total_assets_try: string;
  house_equity_try: string;
  equity_non_positive: boolean;
  total_counterparty_exposure_try: string;
  counterparty_share_of_total_assets: string | null;
  counterparties: Record<string, CounterpartyExposureItem>;
  by_category: Record<
    string,
    {
      exposure_try: string;
      share_of_total_assets: string | null;
      share_of_counterparty_exposure: string | null;
      exposure_to_equity: string | null;
      counterparties: string[];
    }
  >;
  max_exposure_counterparty: string | null;
  max_exposure_try: string;
  max_share_of_total_assets: string | null;
  max_exposure_to_equity: string | null;
  hhi: string | null;
  hhi_points: string | null;
  hhi_all_locations: string | null;
  hhi_all_locations_points: string | null;
  effective_counterparties: string | null;
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
}

export interface StressSignalHit {
  counterparty: string;
  when: "token_drop" | "frozen";
  detail: string;
  scenarios: string[];
  weight: string | null;
  recovery_rate: string | null;
  observed: string | null;
}

export interface StressScenarioItem {
  name: string;
  description: string;
  base_weight: string;
  weight: string;
  signals: string[];
  correlation_mode: string;
  rho: string;
  market_loss_try: string;
  market_loss_comonotonic_try: string;
  market_loss_independent_try: string;
  crypto_loss_try: string;
  depeg_loss_try: string;
  fx_loss_try: string;
  counterparty_loss_try: string;
  revaluation_loss_try: string;
  liquidation_cost_try: string;
  liquidation_cost_included: boolean;
  loss_try: string;
  weighted_loss_try: string;
  house_equity_try: string;
  post_stress_equity_try: string;
  loss_to_equity: string | null;
  weighted_loss_to_equity: string | null;
  post_stress_assets_try: string;
  post_stress_liabilities_try: string;
  customer_shortfall_try: string;
  customer_coverage_ratio: string | null;
  insolvent: boolean;
  lcr_base: string | null;
  lcr_post: string | null;
  lcr_band_post: string;
  stressed_alpha: string;
  liquid_assets_post_try: string;
  frozen_counterparties: string[];
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
}

export interface StressPayload {
  as_of: string;
  ledger_watermark: string | null;
  max_entry_id: number | null;
  config_version: string;
  total_assets_try: string;
  customer_liabilities_try: string;
  house_equity_try: string;
  lcr_base: string | null;
  worst_scenario: string | null;
  worst_loss_try: string;
  worst_loss_to_equity: string | null;
  worst_full_scenario: string | null;
  worst_full_loss_try: string;
  worst_full_loss_to_equity: string | null;
  insolvent_scenarios: string[];
  scenario_names: string[];
  signals: StressSignalHit[];
  frozen_counterparties: string[];
  scenarios: Record<string, StressScenarioItem>;
  stale: boolean;
  stale_inputs: string[];
  partial: boolean;
}

export interface InTransitItem {
  transfer_id: string;
  from_account: string;
  to_account: string;
  in_transit_account: string;
  asset: string;
  amount: string;
  value_try: string | null;
  initiated_at: string;
  expected_by: string;
  risk_owner: string | null;
  status: "OVERDUE" | "IN_TRANSIT";
  overdue_seconds: number;
}

export interface InTransitResponse {
  run_id: string;
  as_of: string;
  open_count: number;
  overdue_count: number;
  total_in_transit_try: string;
  total_overdue_try: string;
  frozen_counterparties: string[];
  items: InTransitItem[];
}

export interface ActionRecord {
  action_request_id: number;
  breach_id: number;
  limit_id: string;
  action_key: string;
  action_type: string;
  requires_approval: boolean;
  severity: string;
  target: string | null;
  message: string;
  owner: string;
  status: ActionStatus;
  as_of: string;
  price_snapshot_id: number | null;
  ledger_watermark: string | null;
  max_entry_id: number;
  status_as_of: string;
  resolution_note: string | null;
  decision: "approve" | "reject" | null;
  decided_by: string | null;
  decided_at: string | null;
  reason: string | null;
  decision_as_of: string | null;
}

export interface BreachRecord {
  breach_id: number;
  run_id: string;
  as_of: string;
  limit_id: string;
  metric: { kind: string; path: string };
  value: string | null;
  threshold: string | null;
  previous_state: ColourState;
  new_state: ColourState;
  transition: "worsened" | "improved";
  stale: boolean;
  stale_inputs: string[];
  price_snapshot_id: number | null;
  ledger_watermark: string | null;
  max_entry_id: number;
  metrics_event_id: string;
  details: Record<string, unknown>;
  actions: ActionRecord[];
}

export interface LimitItem {
  id: string;
  description: string;
  metric: {
    kind: string;
    path: string;
    denominator?: { kind: string; path: string };
  };
  direction: "above" | "below" | "flag";
  thresholds: { yellow: string | null; red: string | null };
  flag_state: string | null;
  hysteresis: string;
  owner: string;
  colour: ColourState;
  status: LimitStatus;
  since: string | null;
  evaluated: boolean;
  last_breach: BreachRecord | null;
  pending_actions: ActionRecord[];
  current: {
    value: string | null;
    infinite: boolean;
    stale: boolean;
    stale_inputs: string[];
    as_of: string;
  } | null;
}

export interface LimitsResponse {
  run_id: string;
  version: string | null;
  limits: LimitItem[];
}

export interface BreachesResponse {
  run_id: string;
  as_of: string | null;
  limit: number;
  limit_id: string | null;
  items: BreachRecord[];
}

export interface ActionsResponse {
  run_id: string;
  status: string | null;
  limit_id: string | null;
  items: ActionRecord[];
}

export interface DecisionRequest {
  decision: "approve" | "reject";
  decided_by: string;
  reason: string;
}

export interface DecisionResponse {
  run_id: string;
  action: ActionRecord;
  published: boolean;
  approvals_message_id: string | null;
}

export interface NoteToolCall {
  attempt?: number;
  turn?: number;
  tool_use_id?: string;
  name: string;
  input: Record<string, unknown>;
  output: unknown;
  is_error?: boolean;
  error?: string | null;
}

export interface NoteSummary {
  note_id: number;
  run_id: string;
  kind: NoteKind;
  subject_key: string;
  breach_id: number | null;
  limit_id: string | null;
  as_of: string;
  ledger_watermark: string | null;
  max_entry_id: number;
  price_snapshot_id: number | null;
  model: string;
  note_markdown: string;
  structured: Record<string, unknown>;
  verification: {
    passed?: boolean;
    checked_count?: number;
    unmatched?: string[];
    recommendation_errors?: string[];
    source_count?: number;
    [key: string]: unknown;
  };
  verification_passed: boolean;
  attempts: number;
  created_at: string | null;
  tool_call_count?: number;
}

export interface NoteDetail extends NoteSummary {
  tool_calls: NoteToolCall[];
}

export interface NotesListResponse {
  run_id: string;
  kind: string | null;
  limit: number;
  items: NoteSummary[];
}

export interface LatestPriceItem {
  asset: string;
  quote_asset: string;
  price: string;
  price_try?: string | null;
  event_time: string;
  seq: number;
  source: string;
  is_derived: boolean;
  rejected_sources?: string[];
}

export interface PricesLatestResponse {
  run_id: string;
  key: string;
  prices: Record<string, LatestPriceItem>;
}

export interface StreamDiagnosticEvent {
  type: string;
  receivedAt: string;
  summary: string;
}
