"use client";

import {
  accountLabelTr,
  formatMultiple,
  formatPercent,
  formatRatio,
  formatTry,
} from "@/lib/format";
import type {
  ActionRecord,
  CounterpartyPayload,
  InTransitResponse,
  LcrPayload,
  StressPayload,
  ValuationPayload,
} from "@/lib/types";

export interface KpiStripProps {
  valuation: ValuationPayload | null;
  lcr: LcrPayload | null;
  counterparty: CounterpartyPayload | null;
  stress: StressPayload | null;
  transfers: InTransitResponse | null;
  actions: ActionRecord[];
  onNavigateTab: (
    tab: "balance" | "liquidity" | "limits",
  ) => void;
}

export function KpiStrip({
  valuation,
  lcr,
  counterparty,
  stress,
  transfers,
  actions,
  onNavigateTab,
}: KpiStripProps) {
  const pendingCount = actions.filter(
    (a) => a.status === "PENDING_APPROVAL",
  ).length;
  const overdueCount =
    transfers?.overdue_count ?? lcr?.overdue?.length ?? 0;

  const lcrBand = lcr?.band ?? "green";
  const lcrBandLabel =
    lcrBand === "red"
      ? "KIRMIZI"
      : lcrBand === "yellow"
        ? "SARI"
        : "YEŞİL";

  const lcrBadgeClass =
    lcrBand === "red"
      ? "badge badge-red"
      : lcrBand === "yellow"
        ? "badge badge-yellow"
        : "badge badge-green";

  const maxCpCode = counterparty?.max_exposure_counterparty ?? null;
  const maxCpMult = counterparty?.max_exposure_to_equity ?? null;

  const worstRatio = stress?.worst_loss_to_equity ?? null;
  const worstScenario = stress?.worst_scenario ?? null;

  return (
    <section className="kpi-strip" aria-label="Temel Risk Göstergeleri">
      <div className="kpi-cell">
        <div className="kpi-head">
          <span className="kpi-label">Toplam Varlık</span>
          {valuation?.partial && (
            <span className="badge badge-stale">KISMİ</span>
          )}
        </div>
        <div className="kpi-value mono">
          {formatTry(valuation?.total_assets_try, { compact: true })}
        </div>
        <div className="kpi-sub">
          Müşteri Yükümlülüğü:{" "}
          <strong className="mono">
            {formatTry(valuation?.customer_liabilities_try, { compact: true })}
          </strong>
        </div>
      </div>

      <div className="kpi-cell">
        <div className="kpi-head">
          <span className="kpi-label">Borsa Özsermayesi</span>
          <span className="kpi-code mono">equity:house_inventory</span>
        </div>
        <div className="kpi-value mono">
          {formatTry(valuation?.house_equity_try, { compact: true })}
        </div>
        <div className="kpi-sub">
          Tam Değer:{" "}
          <strong className="mono">
            {formatTry(valuation?.house_equity_try, { compact: false })}
          </strong>
        </div>
      </div>

      <div className="kpi-cell">
        <div className="kpi-head">
          <span className="kpi-label">Kripto LCR (24s)</span>
          {lcr && <span className={lcrBadgeClass}>{lcrBandLabel}</span>}
        </div>
        <div className="kpi-value mono">
          {lcr?.lcr ? formatRatio(lcr.lcr, 2) : "—"}
        </div>
        <div className="kpi-sub">
          {overdueCount > 0 ? (
            <button
              type="button"
              className="inline-alert-link"
              onClick={() => onNavigateTab("liquidity")}
            >
              <span className="badge badge-red mono">
                {overdueCount} OVERDUE TRANSFER
              </span>
            </button>
          ) : (
            <span>
              Likit Varlık:{" "}
              <strong className="mono">
                {formatTry(lcr?.liquid_assets_try, { compact: true })}
              </strong>
            </span>
          )}
        </div>
      </div>

      <div className="kpi-cell">
        <div className="kpi-head">
          <span className="kpi-label">En Büyük Karşı Taraf</span>
          {maxCpMult && (
            <span className="badge badge-neutral mono">
              {formatMultiple(maxCpMult, 2)} ÖZS.
            </span>
          )}
        </div>
        <div className="kpi-value kpi-value-text">
          <button
            type="button"
            className="kpi-link"
            onClick={() => onNavigateTab("balance")}
          >
            {maxCpCode ? accountLabelTr(maxCpCode) : "—"}
          </button>
          {maxCpMult && (
            <span className="kpi-inline-mult mono">
              {" "}
              · {formatMultiple(maxCpMult, 2)}
            </span>
          )}
        </div>
        <div className="kpi-sub">
          HHI:{" "}
          <strong className="mono">
            {counterparty?.hhi ? formatRatio(counterparty.hhi, 4) : "—"}
          </strong>{" "}
          · Pay:{" "}
          <strong className="mono">
            {formatPercent(counterparty?.max_share_of_total_assets, 2)}
          </strong>
        </div>
      </div>

      <div className="kpi-cell">
        <div className="kpi-head">
          <span className="kpi-label">En Kötü Stres / Özsermaye</span>
          {pendingCount > 0 ? (
            <button
              type="button"
              className="inline-alert-link"
              onClick={() => onNavigateTab("limits")}
            >
              <span className="badge badge-red mono">
                {pendingCount} ONAY BEKLİYOR
              </span>
            </button>
          ) : (
            <span className="badge badge-neutral mono">0 ONAY</span>
          )}
        </div>
        <div className="kpi-value mono">
          {worstRatio ? formatMultiple(worstRatio, 2) : "—"}
        </div>
        <div className="kpi-sub">
          {worstScenario ? (
            <>
              Senaryo: <strong className="mono">{worstScenario}</strong> (
              <span className="mono">
                {formatTry(stress?.worst_loss_try, { compact: true })}
              </span>
              )
            </>
          ) : (
            <span>Saatlik stres bekleniyor</span>
          )}
        </div>
      </div>
    </section>
  );
}
