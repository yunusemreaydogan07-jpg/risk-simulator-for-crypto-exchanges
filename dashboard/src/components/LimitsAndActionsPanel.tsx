"use client";

import { useState } from "react";
import {
  actionStatusLabelTr,
  actionTypeLabelTr,
  formatNumberTr,
  formatTimestampTr,
  limitStatusLabelTr,
} from "@/lib/format";
import type {
  ActionRecord,
  BreachRecord,
  LimitItem,
  LimitStatus,
} from "@/lib/types";

export interface LimitsAndActionsPanelProps {
  limits: LimitItem[];
  limitsVersion: string | null;
  actions: ActionRecord[];
  breaches: BreachRecord[];
  onSelectActionForDecision: (action: ActionRecord) => void;
  limitsError?: string;
  actionsError?: string;
  breachesError?: string;
}

function statusBadgeClass(status: string): string {
  switch (status) {
    case "GREEN":
    case "MITIGATED":
      return "badge badge-green";
    case "YELLOW":
    case "NOTIFIED":
      return "badge badge-yellow";
    case "RED":
    case "RED_PENDING_APPROVAL":
    case "PENDING_APPROVAL":
    case "REJECTED":
      return "badge badge-red";
    case "EXPIRED":
    default:
      return "badge badge-neutral";
  }
}

function formatLimitMetricValue(
  limit: LimitItem,
  rawVal: string | null | undefined,
  infinite = false,
): string {
  if (infinite) return "∞ (Negatif Özs.)";
  if (rawVal === null || rawVal === undefined) return "—";
  if (limit.direction === "flag") {
    return rawVal === "1" || rawVal === "true" ? "AKTİF (Bayat)" : "Temiz (0)";
  }
  if (limit.id === "counterparty.largest_share") {
    return formatNumberTr(rawVal, 4, true);
  }
  if (limit.id === "counterparty.hhi") {
    return formatNumberTr(rawVal, 4, true);
  }
  return formatNumberTr(rawVal, 2, true);
}

export function LimitsAndActionsPanel({
  limits,
  limitsVersion,
  actions,
  breaches,
  onSelectActionForDecision,
  limitsError,
  actionsError,
  breachesError,
}: LimitsAndActionsPanelProps) {
  const [actionFilter, setActionFilter] = useState<
    "ALL" | "PENDING_APPROVAL" | "RESOLVED"
  >("ALL");

  const pendingActions = actions.filter((a) => a.status === "PENDING_APPROVAL");
  const historyActions = actions.filter((a) => a.status !== "PENDING_APPROVAL");

  const visibleHistory =
    actionFilter === "PENDING_APPROVAL"
      ? []
      : historyActions;

  const visiblePending =
    actionFilter === "RESOLVED" ? [] : pendingActions;

  const limitSortOrder: Record<LimitStatus, number> = {
    RED_PENDING_APPROVAL: 0,
    RED: 1,
    YELLOW: 2,
    REJECTED: 3,
    MITIGATED: 4,
    GREEN: 5,
  };

  const sortedLimits = [...limits].sort((a, b) => {
    const diff =
      (limitSortOrder[a.status] ?? 9) - (limitSortOrder[b.status] ?? 9);
    return diff !== 0 ? diff : a.id.localeCompare(b.id);
  });

  return (
    <div className="stack-lg">
      {/* Limit Durum Matrisi */}
      <section className="panel" aria-labelledby="heading-limits-matrix">
        <div className="panel-header">
          <div>
            <h2 id="heading-limits-matrix" className="panel-title">
              Limit Matrisi &amp; Anlık Durum
            </h2>
            <p className="panel-subtitle">
              <span className="mono">config/limits.yaml</span>{" "}
              {limitsVersion ? `(v${limitsVersion})` : ""} · Histerezis &amp;
              bayat veri kuralı aktif
            </p>
          </div>
          <div className="panel-meta">
            <span className="badge badge-neutral mono">
              {limits.length} limit
            </span>
          </div>
        </div>

        {limitsError && limits.length === 0 ? (
          <div className="empty-state">
            Limit matrisi alınamıyor: <span className="mono">{limitsError}</span>
          </div>
        ) : limits.length === 0 ? (
          <div className="empty-state">Limit tanımları yükleniyor…</div>
        ) : (
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Limit &amp; Açıklama</th>
                  <th className="num">Güncel Değer</th>
                  <th className="num">Sarı / Kırmızı Eşik</th>
                  <th>Durum</th>
                  <th>Sorumlu Birim</th>
                  <th>Son Geçiş / Değerlendirme</th>
                </tr>
              </thead>
              <tbody>
                {sortedLimits.map((lim) => {
                  const isRed =
                    lim.status === "RED" ||
                    lim.status === "RED_PENDING_APPROVAL";
                  return (
                    <tr
                      key={lim.id}
                      className={isRed ? "row-critical" : undefined}
                    >
                      <td>
                        <div className="mono">{lim.id}</div>
                        <div className="cell-sub">{lim.description}</div>
                      </td>
                      <td className="num">
                        <div className="mono">
                          {formatLimitMetricValue(
                            lim,
                            lim.current?.value,
                            lim.current?.infinite,
                          )}
                        </div>
                        {lim.current?.stale && (
                          <span className="badge badge-stale">Bayat</span>
                        )}
                      </td>
                      <td className="num mono">
                        {lim.direction === "flag" ? (
                          <span>Bayrak ({lim.flag_state ?? "YELLOW"})</span>
                        ) : (
                          <span>
                            {lim.direction === "below" ? "≤ " : "≥ "}
                            {lim.thresholds.yellow ?? "—"} /{" "}
                            {lim.thresholds.red ?? "—"}
                          </span>
                        )}
                      </td>
                      <td>
                        <span className={statusBadgeClass(lim.status)}>
                          {limitStatusLabelTr(lim.status)}
                        </span>
                      </td>
                      <td>{lim.owner}</td>
                      <td className="mono">
                        {lim.since
                          ? formatTimestampTr(lim.since)
                          : lim.current?.as_of
                            ? formatTimestampTr(lim.current.as_of)
                            : "Değerlendirilmedi"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* İnsan Onayı Kuyruğu & Canlı İhlal Akışı */}
      <div className="two-col-grid">
        <section className="panel" aria-labelledby="heading-actions-queue">
          <div className="panel-header">
            <div>
              <h2 id="heading-actions-queue" className="panel-title">
                İnsan Onayı Kuyruğu &amp; Aksiyonlar
              </h2>
              <p className="panel-subtitle">
                Yalnızca <span className="mono">alert</span> otomatik bildirimdir;
                diğer aksiyonlar insan onayı gerektirir (ADR-0004)
              </p>
            </div>
            <div className="filter-group" role="group" aria-label="Aksiyon filtresi">
              <button
                type="button"
                className={
                  actionFilter === "ALL"
                    ? "filter-btn filter-btn-active"
                    : "filter-btn"
                }
                onClick={() => setActionFilter("ALL")}
              >
                Tümü ({actions.length})
              </button>
              <button
                type="button"
                className={
                  actionFilter === "PENDING_APPROVAL"
                    ? "filter-btn filter-btn-active"
                    : "filter-btn"
                }
                onClick={() => setActionFilter("PENDING_APPROVAL")}
              >
                Bekleyen ({pendingActions.length})
              </button>
              <button
                type="button"
                className={
                  actionFilter === "RESOLVED"
                    ? "filter-btn filter-btn-active"
                    : "filter-btn"
                }
                onClick={() => setActionFilter("RESOLVED")}
              >
                Geçmiş ({historyActions.length})
              </button>
            </div>
          </div>

          {actionsError && actions.length === 0 ? (
            <div className="empty-state">
              Aksiyonlar alınamıyor:{" "}
              <span className="mono">{actionsError}</span>
            </div>
          ) : visiblePending.length === 0 && visibleHistory.length === 0 ? (
            <div className="empty-state">
              Bu filtreye uygun aksiyon talebi bulunmuyor.
            </div>
          ) : (
            <div className="action-list">
              {visiblePending.map((act) => (
                <div
                  key={act.action_request_id}
                  className="action-row action-row-pending"
                >
                  <div className="action-main">
                    <div className="action-top">
                      <span className="badge badge-red">
                        {actionStatusLabelTr(act.status)}
                      </span>
                      <span className="mono action-id">
                        #{act.action_request_id}
                      </span>
                      <strong className="action-type">
                        {actionTypeLabelTr(act.action_type)}
                      </strong>
                      {act.target && (
                        <span className="badge badge-neutral mono">
                          {act.target}
                        </span>
                      )}
                    </div>
                    <p className="action-message">{act.message}</p>
                    <div className="action-meta mono">
                      <span>{act.limit_id}</span>
                      <span>·</span>
                      <span>{act.owner}</span>
                      <span>·</span>
                      <span>{formatTimestampTr(act.as_of)}</span>
                    </div>
                    {act.decision && (
                      <div className="action-pending-note">
                        Karar kaydedildi (<span className="mono">{act.decision}</span>{" "}
                        / {act.decided_by}); limit-engine uzlaştırması bekleniyor.
                      </div>
                    )}
                  </div>
                  <div className="action-cta">
                    <button
                      type="button"
                      id={`btn-decide-action-${act.action_request_id}`}
                      className="btn btn-primary btn-sm"
                      disabled={act.decision !== null}
                      onClick={() => onSelectActionForDecision(act)}
                    >
                      {act.decision !== null ? "Karar İletildi" : "Karar Ver"}
                    </button>
                  </div>
                </div>
              ))}

              {visibleHistory.map((act) => (
                <div key={act.action_request_id} className="action-row">
                  <div className="action-main">
                    <div className="action-top">
                      <span className={statusBadgeClass(act.status)}>
                        {actionStatusLabelTr(act.status)}
                      </span>
                      <span className="mono action-id">
                        #{act.action_request_id}
                      </span>
                      <span className="action-type">
                        {actionTypeLabelTr(act.action_type)}
                      </span>
                      {act.target && (
                        <span className="badge badge-neutral mono">
                          {act.target}
                        </span>
                      )}
                    </div>
                    <p className="action-message">{act.message}</p>
                    <div className="action-meta mono">
                      <span>{act.limit_id}</span>
                      <span>·</span>
                      <span>{formatTimestampTr(act.as_of)}</span>
                      {act.decided_by && (
                        <>
                          <span>·</span>
                          <span>
                            Karar: {act.decision} ({act.decided_by})
                          </span>
                        </>
                      )}
                    </div>
                    {(act.reason || act.resolution_note) && (
                      <div className="action-resolution">
                        {act.reason && (
                          <div>
                            <strong>Gerekçe:</strong> {act.reason}
                          </div>
                        )}
                        {act.resolution_note && (
                          <div className="cell-sub mono">
                            {act.resolution_note}
                          </div>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="panel" aria-labelledby="heading-breaches-feed">
          <div className="panel-header">
            <div>
              <h2 id="heading-breaches-feed" className="panel-title">
                Canlı Limit İhlal Akışı
              </h2>
              <p className="panel-subtitle">
                Her durum geçişi <span className="mono">price_snapshot_id</span>{" "}
                ve <span className="mono">ledger_watermark</span> ile izlenir
                (NFR-8)
              </p>
            </div>
            <span className="badge badge-neutral mono">
              {breaches.length} kayıt
            </span>
          </div>

          {breachesError && breaches.length === 0 ? (
            <div className="empty-state">
              İhlal akışı alınamıyor:{" "}
              <span className="mono">{breachesError}</span>
            </div>
          ) : breaches.length === 0 ? (
            <div className="empty-state">
              Henüz kaydedilmiş limit durum geçişi bulunmuyor.
            </div>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Zaman (as_of)</th>
                    <th>Limit</th>
                    <th>Geçiş</th>
                    <th className="num">Değer / Eşik</th>
                    <th>Denetim İzi</th>
                  </tr>
                </thead>
                <tbody>
                  {breaches.map((b) => (
                    <tr
                      key={b.breach_id}
                      className={
                        b.new_state === "RED" && b.transition === "worsened"
                          ? "row-critical"
                          : undefined
                      }
                    >
                      <td className="mono">{formatTimestampTr(b.as_of)}</td>
                      <td>
                        <div className="mono">{b.limit_id}</div>
                        {b.stale && (
                          <span
                            className="badge badge-stale"
                            title={b.stale_inputs.join(", ")}
                          >
                            Bayat Girdi
                          </span>
                        )}
                      </td>
                      <td>
                        <div className="transition-cell">
                          <span className={statusBadgeClass(b.previous_state)}>
                            {b.previous_state}
                          </span>
                          <span aria-hidden="true">→</span>
                          <span className={statusBadgeClass(b.new_state)}>
                            {b.new_state}
                          </span>
                        </div>
                      </td>
                      <td className="num mono">
                        {b.value !== null ? formatNumberTr(b.value, 4, true) : "—"}
                        {" / "}
                        {b.threshold !== null
                          ? formatNumberTr(b.threshold, 4, true)
                          : "—"}
                      </td>
                      <td className="mono">
                        <div>#{b.breach_id}</div>
                        <div className="cell-sub">
                          px:{" "}
                          {b.price_snapshot_id !== null
                            ? `#${b.price_snapshot_id}`
                            : "—"}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
