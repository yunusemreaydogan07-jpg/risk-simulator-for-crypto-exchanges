"use client";

import { useState } from "react";
import { actionTypeLabelTr } from "@/lib/format";
import type {
  ActionRecord,
  DecisionRequest,
  TerminalTab,
} from "@/lib/types";
import { useRiskTerminal } from "@/lib/useRiskTerminal";
import { AgentNotesPanel } from "./AgentNotesPanel";
import { BalanceSheetPanel } from "./BalanceSheetPanel";
import { DecisionModal } from "./DecisionModal";
import { KpiStrip } from "./KpiStrip";
import { LimitsAndActionsPanel } from "./LimitsAndActionsPanel";
import { LiquidityAndMarketPanel } from "./LiquidityAndMarketPanel";
import { SystemHealthPanel } from "./SystemHealthPanel";
import { TopBar } from "./TopBar";

interface ToastNotice {
  tone: "success" | "info";
  text: string;
}

export function RiskTerminal() {
  const terminal = useRiskTerminal();
  const [activeTab, setActiveTab] = useState<TerminalTab>("overview");
  const [modalAction, setModalAction] = useState<ActionRecord | null>(null);
  const [toast, setToast] = useState<ToastNotice | null>(null);

  const effectiveRunId =
    terminal.health?.run_id ??
    terminal.balanceSheet?.run_id ??
    terminal.market?.run_id ??
    "live";

  const effectiveAsOf =
    terminal.balanceSheet?.as_of ??
    terminal.liquidity?.as_of ??
    terminal.counterparty?.as_of ??
    terminal.stress?.as_of ??
    terminal.health?.metrics?.latest_as_of ??
    terminal.health?.ledger?.watermark?.watermark ??
    null;

  const staleUnion = Array.from(
    new Set([
      ...(terminal.balanceSheet?.stale_inputs ?? []),
      ...(terminal.liquidity?.stale_inputs ?? []),
      ...(terminal.counterparty?.stale_inputs ?? []),
      ...(terminal.stress?.stale_inputs ?? []),
    ]),
  ).sort();

  const pendingApprovalCount = terminal.actions.filter(
    (a) => a.status === "PENDING_APPROVAL",
  ).length;
  const overdueCount =
    terminal.transfers?.overdue_count ??
    terminal.liquidity?.payload?.overdue?.length ??
    0;

  const degraded =
    terminal.health !== null && terminal.health.status !== "ok";

  const handleDecisionSubmit = async (
    actionRequestId: number,
    payload: DecisionRequest,
  ) => {
    const res = await terminal.submitDecision(actionRequestId, payload);
    setModalAction(null);
    const label = actionTypeLabelTr(res.action.action_type);
    const decisionTr =
      res.action.decision === "approve" ? "Onaylandı" : "Reddedildi";
    setToast({
      tone: "success",
      text: `#${res.action.action_request_id} (${label}) kararı kaydedildi: ${decisionTr} · ${res.action.decided_by}. (Yalnızca denetim kaydı güncellendi, otomatik icra yapılmaz.)`,
    });
  };

  return (
    <div className="terminal-shell">
      <TopBar
        runId={effectiveRunId}
        asOf={effectiveAsOf}
        sseState={terminal.sseState}
        eventCount={terminal.eventCount}
        lastEventType={terminal.lastEventType}
        lastEventAt={terminal.lastEventAt}
        staleInputs={staleUnion}
        refreshing={terminal.refreshing}
        onRefresh={() => {
          void terminal.refreshAll();
        }}
        activeTab={activeTab}
        onTabChange={setActiveTab}
        pendingApprovalCount={pendingApprovalCount}
        overdueCount={overdueCount}
        notesCount={terminal.notes.length}
        degraded={degraded}
      />

      <main className="terminal-main">
        {toast && (
          <div className="toast-banner" role="status">
            <span>{toast.text}</span>
            <button
              type="button"
              className="btn-icon"
              aria-label="Bildirimi kapat"
              onClick={() => setToast(null)}
            >
              ✕
            </button>
          </div>
        )}

        {terminal.loading && !terminal.balanceSheet && !terminal.health ? (
          <div className="panel loading-panel">
            DemoBorsa Risk Terminali verileri yükleniyor…
          </div>
        ) : (
          <div className="stack-lg">
            <KpiStrip
              valuation={terminal.balanceSheet?.payload ?? null}
              lcr={terminal.liquidity?.payload ?? null}
              counterparty={terminal.counterparty?.payload ?? null}
              stress={terminal.stress?.payload ?? null}
              transfers={terminal.transfers}
              actions={terminal.actions}
              onNavigateTab={(tab) => setActiveTab(tab)}
            />

            {(activeTab === "overview" || activeTab === "limits") && (
              <LimitsAndActionsPanel
                limits={terminal.limits}
                limitsVersion={terminal.limitsVersion}
                actions={terminal.actions}
                breaches={terminal.breaches}
                onSelectActionForDecision={(act) => setModalAction(act)}
                limitsError={terminal.sliceErrors.limits}
                actionsError={terminal.sliceErrors.actions}
                breachesError={terminal.sliceErrors.breaches}
              />
            )}

            {(activeTab === "overview" || activeTab === "balance") && (
              <BalanceSheetPanel
                balanceSheet={terminal.balanceSheet}
                counterparty={terminal.counterparty}
                balanceError={terminal.sliceErrors.balanceSheet}
                counterpartyError={terminal.sliceErrors.counterparty}
              />
            )}

            {(activeTab === "overview" || activeTab === "liquidity") && (
              <LiquidityAndMarketPanel
                liquidity={terminal.liquidity}
                transfers={terminal.transfers}
                market={terminal.market}
                stress={terminal.stress}
                liquidityError={terminal.sliceErrors.liquidity}
                transfersError={terminal.sliceErrors.transfers}
                marketError={terminal.sliceErrors.market}
                stressError={terminal.sliceErrors.stress}
              />
            )}

            {(activeTab === "overview" || activeTab === "notes") && (
              <AgentNotesPanel
                notes={terminal.notes}
                selectedNoteId={terminal.selectedNoteId}
                selectedNote={terminal.selectedNote}
                noteLoading={terminal.noteLoading}
                noteError={terminal.noteError}
                onSelectNote={(id) => {
                  void terminal.loadNoteDetail(id);
                }}
                notesError={terminal.sliceErrors.notes}
              />
            )}

            {(activeTab === "overview" || activeTab === "health") && (
              <SystemHealthPanel
                health={terminal.health}
                prices={terminal.prices}
                recentEvents={terminal.recentEvents}
                healthError={terminal.sliceErrors.health}
              />
            )}
          </div>
        )}
      </main>

      <DecisionModal
        key={modalAction ? modalAction.action_request_id : "closed"}
        action={modalAction}
        onClose={() => setModalAction(null)}
        onSubmit={handleDecisionSubmit}
      />
    </div>
  );
}
