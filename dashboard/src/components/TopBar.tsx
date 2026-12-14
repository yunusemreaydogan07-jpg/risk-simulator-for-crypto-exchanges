"use client";

import { formatClockUtc, formatTimestampTr } from "@/lib/format";
import type { SseConnectionState, TerminalTab } from "@/lib/types";

export interface TopBarProps {
  runId: string;
  asOf: string | null;
  sseState: SseConnectionState;
  eventCount: number;
  lastEventType: string | null;
  lastEventAt: string | null;
  staleInputs: string[];
  refreshing: boolean;
  onRefresh: () => void;
  activeTab: TerminalTab;
  onTabChange: (tab: TerminalTab) => void;
  pendingApprovalCount: number;
  overdueCount: number;
  notesCount: number;
  degraded: boolean;
}

const TABS: { id: TerminalTab; label: string }[] = [
  { id: "overview", label: "Genel Bakış" },
  { id: "balance", label: "Bilanço & Karşı Taraf" },
  { id: "liquidity", label: "Likidite & Stres" },
  { id: "limits", label: "Limitler & Onay" },
  { id: "notes", label: "AI Notları" },
  { id: "health", label: "Sistem Sağlığı" },
];

export function TopBar({
  runId,
  asOf,
  sseState,
  eventCount,
  lastEventType,
  lastEventAt,
  staleInputs,
  refreshing,
  onRefresh,
  activeTab,
  onTabChange,
  pendingApprovalCount,
  overdueCount,
  notesCount,
  degraded,
}: TopBarProps) {
  const sseClass =
    sseState === "CANLI SSE"
      ? "sse-pill sse-live"
      : sseState === "YENİDEN BAĞLANIYOR"
        ? "sse-pill sse-reconnecting"
        : "sse-pill sse-connecting";

  return (
    <header className="topbar">
      <div className="topbar-inner">
        <div className="topbar-row">
          <div className="brand-block">
            <div className="brand-mark" aria-hidden="true">
              DB
            </div>
            <div>
              <div className="brand-title-line">
                <span className="brand-name">DemoBorsa</span>
                <span className="brand-sep" aria-hidden="true">
                  /
                </span>
                <span className="brand-sub">
                  Kurumsal Finansal Risk Terminali
                </span>
              </div>
            </div>
          </div>

          <div className="topbar-telemetry">
            <div className="telemetry-item">
              <span className="telemetry-label">KOŞU</span>
              <span className="badge badge-neutral mono">{runId}</span>
            </div>

            <div className="telemetry-item">
              <span className="telemetry-label">BİLANÇO ANI (AS OF)</span>
              <time
                className="telemetry-time mono"
                dateTime={asOf ?? undefined}
              >
                {formatTimestampTr(asOf)}
              </time>
            </div>

            {staleInputs.length > 0 && (
              <span
                className="badge badge-stale"
                title={`Bayat fiyat/girdi: ${staleInputs.join(", ")}`}
              >
                BAYAT VERİ ({staleInputs.length})
              </span>
            )}

            <div
              className={sseClass}
              title={
                lastEventAt
                  ? `Son olay: ${lastEventType ?? "—"} (${formatClockUtc(lastEventAt)} UTC)`
                  : "SSE akış bağlantısı"
              }
            >
              <span className="sse-dot" aria-hidden="true" />
              <span className="sse-label">{sseState}</span>
              <span className="sse-count mono">#{eventCount}</span>
              {lastEventType && (
                <span className="sse-evtype mono">{lastEventType}</span>
              )}
            </div>

            <button
              type="button"
              id="btn-terminal-refresh"
              className="btn btn-secondary btn-sm"
              onClick={onRefresh}
              disabled={refreshing}
            >
              {refreshing ? "Yenileniyor…" : "Yenile"}
            </button>
          </div>
        </div>

        <nav className="tab-nav" aria-label="Risk modülleri">
          {TABS.map((tab) => {
            const isActive = activeTab === tab.id;
            let countBadge: number | null = null;
            let countTone = "tab-count";
            if (tab.id === "limits" && pendingApprovalCount > 0) {
              countBadge = pendingApprovalCount;
              countTone = "tab-count tab-count-red";
            } else if (tab.id === "liquidity" && overdueCount > 0) {
              countBadge = overdueCount;
              countTone = "tab-count tab-count-red";
            } else if (tab.id === "notes" && notesCount > 0) {
              countBadge = notesCount;
            } else if (tab.id === "health" && degraded) {
              countBadge = 1;
              countTone = "tab-count tab-count-yellow";
            }

            return (
              <button
                key={tab.id}
                type="button"
                id={`tab-nav-${tab.id}`}
                className={isActive ? "tab-btn tab-btn-active" : "tab-btn"}
                aria-current={isActive ? "page" : undefined}
                onClick={() => onTabChange(tab.id)}
              >
                <span>{tab.label}</span>
                {countBadge !== null && (
                  <span className={`${countTone} mono`}>{countBadge}</span>
                )}
              </button>
            );
          })}
        </nav>
      </div>
    </header>
  );
}
