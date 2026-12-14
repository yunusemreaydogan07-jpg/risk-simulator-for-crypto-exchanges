"use client";

import {
  accessStatusLabelTr,
  accessTierLabelTr,
  accountLabelTr,
  compareDecimalStrings,
  formatDurationSeconds,
  formatMultiple,
  formatPercent,
  formatQty,
  formatRatio,
  formatTimestampTr,
  formatTry,
} from "@/lib/format";
import type {
  InTransitResponse,
  LcrPayload,
  MetricEnvelope,
  RiskMarketResponse,
  StressPayload,
} from "@/lib/types";

export interface LiquidityAndMarketPanelProps {
  liquidity: MetricEnvelope<LcrPayload> | null;
  transfers: InTransitResponse | null;
  market: RiskMarketResponse | null;
  stress: MetricEnvelope<StressPayload> | null;
  liquidityError?: string;
  transfersError?: string;
  marketError?: string;
  stressError?: string;
}

const VAR_METHOD_LABELS: Record<string, string> = {
  historical: "Tarihsel (%99, 1g)",
  parametric: "Parametrik (%99, 1g)",
  parametric_ewma: "EWMA Parametrik (%99, 1g)",
};

export function LiquidityAndMarketPanel({
  liquidity,
  transfers,
  market,
  stress,
  liquidityError,
  transfersError,
  marketError,
  stressError,
}: LiquidityAndMarketPanelProps) {
  const lcr = liquidity?.payload ?? null;
  const nopEnvelope = market?.net_open_position ?? null;
  const nop = nopEnvelope?.payload ?? null;
  const mktRisk = market?.market_risk?.payload ?? null;
  const stressPayload = stress?.payload ?? null;

  const locations = lcr
    ? Object.values(lcr.by_location).sort((a, b) =>
        compareDecimalStrings(b.gross_try, a.gross_try),
      )
    : [];

  const tiers = lcr
    ? Object.values(lcr.by_tier).sort((a, b) =>
        compareDecimalStrings(b.gross_try, a.gross_try),
      )
    : [];

  const transferItems = transfers?.items ?? [];

  const scenarioList = stressPayload
    ? (stressPayload.scenario_names?.length
        ? stressPayload.scenario_names.map(
            (name) => stressPayload.scenarios[name],
          )
        : Object.values(stressPayload.scenarios)
      ).filter(Boolean)
    : [];

  const nopPositions = nop
    ? Object.values(nop.positions).sort((a, b) =>
        compareDecimalStrings(b.exposure_try, a.exposure_try),
      )
    : [];

  return (
    <div className="stack-lg">
      {/* ROW 1: LCR Ladder & In-Transit / OVERDUE Transfers */}
      <div className="two-col-grid">
        <section className="panel" aria-labelledby="heading-lcr">
          <div className="panel-header">
            <div>
              <h2 id="heading-lcr" className="panel-title">
                24 Saatlik Likidite Merdiveni (Kripto LCR)
              </h2>
              <p className="panel-subtitle">
                Formül: <span className="mono">LCR = H / (α × L)</span> · Yolda
                (<span className="mono">in_transit</span>) ve donmuş karşı taraf
                daima <span className="mono">0</span> sayılır (FR-1.4)
              </p>
            </div>
            {lcr && (
              <div className="panel-meta">
                <span
                  className={
                    lcr.band === "red"
                      ? "badge badge-red mono"
                      : lcr.band === "yellow"
                        ? "badge badge-yellow mono"
                        : "badge badge-green mono"
                  }
                >
                  LCR {lcr.lcr ? formatRatio(lcr.lcr, 2) : "—"}
                </span>
              </div>
            )}
          </div>

          {liquidityError && !lcr ? (
            <div className="empty-state">
              Likidite verisi alınamıyor:{" "}
              <span className="mono">{liquidityError}</span>
            </div>
          ) : !lcr ? (
            <div className="empty-state">LCR hesaplaması yükleniyor…</div>
          ) : (
            <>
              <div className="formula-strip">
                <div className="formula-item">
                  <span className="formula-label">Likit Varlık (H)</span>
                  <span className="formula-val mono">
                    {formatTry(lcr.liquid_assets_try, { compact: true })}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Müşteri Borcu (L)</span>
                  <span className="formula-val mono">
                    {formatTry(lcr.customer_liabilities_try, { compact: true })}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Stres Çekim (α)</span>
                  <span className="formula-val mono">
                    {formatPercent(lcr.alpha, 0)}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Stresli Çıkış (α × L)</span>
                  <span className="formula-val mono">
                    {formatTry(lcr.stressed_outflow_try, { compact: true })}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Yoldaki (0 Sayılan)</span>
                  <span className="formula-val mono">
                    {formatTry(lcr.in_transit_try, { compact: true })}
                  </span>
                </div>
              </div>

              {lcr.frozen_counterparties.length > 0 && (
                <div className="callout callout-danger">
                  <strong>Dondurulmuş / Şüpheli Karşı Taraflar:</strong>{" "}
                  <span className="mono">
                    {lcr.frozen_counterparties.join(", ")}
                  </span>{" "}
                  — bu hesaplardaki bakiyeler LCR payında sıfırlanmıştır.
                </div>
              )}

              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Lokasyon</th>
                      <th>Katman</th>
                      <th>Erişim Statüsü</th>
                      <th className="num">Kesinti</th>
                      <th className="num">Brüt (TRY)</th>
                      <th className="num">Likit Katkı (H)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {locations.map((loc) => {
                      const st = loc.access.status;
                      const badgeCls =
                        st === "reachable"
                          ? "badge badge-green"
                          : st === "deferred"
                            ? "badge badge-yellow"
                            : st === "frozen"
                              ? "badge badge-red"
                              : "badge badge-neutral";
                      return (
                        <tr key={loc.account_code}>
                          <td>
                            <div>{accountLabelTr(loc.account_code)}</div>
                            <div className="cell-sub mono">
                              {loc.account_code}
                            </div>
                          </td>
                          <td className="mono">
                            {accessTierLabelTr(loc.access_tier)}
                          </td>
                          <td>
                            <span className={badgeCls} title={loc.access.reason}>
                              {accessStatusLabelTr(st)}
                            </span>
                          </td>
                          <td className="num mono">
                            {formatPercent(loc.access.haircut, 0)}
                          </td>
                          <td className="num mono">
                            {formatTry(loc.gross_try, { compact: true })}
                          </td>
                          <td className="num mono">
                            {formatTry(loc.liquid_try, { compact: true })}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              {tiers.length > 0 && (
                <div className="panel-subsection">
                  <div className="subsection-head">
                    <h3 className="subsection-title">Katman Özeti</h3>
                  </div>
                  <div className="tier-pills">
                    {tiers.map((t) => (
                      <div key={t.access_tier} className="tier-item">
                        <span className="tier-name">
                          {accessTierLabelTr(t.access_tier)}
                        </span>
                        <span className="mono">
                          {formatTry(t.liquid_try, { compact: true })} /{" "}
                          {formatTry(t.gross_try, { compact: true })}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}
        </section>

        <section className="panel" aria-labelledby="heading-transfers">
          <div className="panel-header">
            <div>
              <h2 id="heading-transfers" className="panel-title">
                Beklenen Varışlar &amp; Gecikmiş Transferler
              </h2>
              <p className="panel-subtitle">
                Açık <span className="mono">internal_transfers</span> kayıtları ·{" "}
                <span className="mono">as_of &gt; expected_by</span> ise{" "}
                <span className="mono">OVERDUE</span> türetilir
              </p>
            </div>
            {transfers && (
              <div className="panel-meta">
                {transfers.overdue_count > 0 ? (
                  <span className="badge badge-red mono">
                    {transfers.overdue_count} OVERDUE
                  </span>
                ) : (
                  <span className="badge badge-green mono">
                    {transfers.open_count} AÇIK
                  </span>
                )}
              </div>
            )}
          </div>

          {transfersError && !transfers ? (
            <div className="empty-state">
              Transfer listesi alınamıyor:{" "}
              <span className="mono">{transfersError}</span>
            </div>
          ) : !transfers ? (
            <div className="empty-state">Açık transferler yükleniyor…</div>
          ) : transferItems.length === 0 ? (
            <div className="empty-state">
              Şu an bekleyen veya gecikmiş iç transfer bulunmuyor.
            </div>
          ) : (
            <>
              <div className="formula-strip">
                <div className="formula-item">
                  <span className="formula-label">Açık Transfer</span>
                  <span className="formula-val mono">
                    {transfers.open_count}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Yoldaki Toplam</span>
                  <span className="formula-val mono">
                    {formatTry(transfers.total_in_transit_try, {
                      compact: true,
                    })}
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Gecikmiş (OVERDUE)</span>
                  <span className="formula-val mono text-red">
                    {transfers.overdue_count} (
                    {formatTry(transfers.total_overdue_try, { compact: true })})
                  </span>
                </div>
              </div>

              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Transfer / Rota</th>
                      <th className="num">Tutar</th>
                      <th>Risk Sahibi</th>
                      <th>Beklenen Varış</th>
                      <th>Durum</th>
                    </tr>
                  </thead>
                  <tbody>
                    {transferItems.map((tr) => {
                      const isOverdue = tr.status === "OVERDUE";
                      return (
                        <tr
                          key={tr.transfer_id}
                          className={isOverdue ? "row-critical" : undefined}
                        >
                          <td>
                            <div className="mono">{tr.transfer_id}</div>
                            <div className="cell-sub">
                              {accountLabelTr(tr.from_account)} →{" "}
                              {accountLabelTr(tr.to_account)}
                            </div>
                          </td>
                          <td className="num">
                            <div className="mono">
                              {formatTry(tr.value_try, { compact: true })}
                            </div>
                            <div className="cell-sub mono">
                              {formatQty(tr.amount)} {tr.asset}
                            </div>
                          </td>
                          <td>
                            {tr.risk_owner ? (
                              <span className="mono">{tr.risk_owner}</span>
                            ) : (
                              <span className="cell-sub">self</span>
                            )}
                          </td>
                          <td className="mono">
                            {formatTimestampTr(tr.expected_by)}
                          </td>
                          <td>
                            {isOverdue ? (
                              <div className="overdue-stack">
                                <span className="badge badge-red">OVERDUE</span>
                                <span className="cell-sub mono text-red">
                                  +{formatDurationSeconds(tr.overdue_seconds)}
                                </span>
                              </div>
                            ) : (
                              <span className="badge badge-yellow">YOLDA</span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      </div>

      {/* ROW 2: Market Risk (VaR/ES/EWMA) & Stress Testing */}
      <div className="two-col-grid">
        <section className="panel" aria-labelledby="heading-market-risk">
          <div className="panel-header">
            <div>
              <h2 id="heading-market-risk" className="panel-title">
                Piyasa Riski (VaR / ES / EWMA)
              </h2>
              <p className="panel-subtitle">
                Saatlik %99 1 günlük Risk Metrikleri &amp; Net Açık Pozisyon (NOP)
              </p>
            </div>
            {market?.market_risk?.as_of && (
              <span className="mono meta-stamp">
                {formatTimestampTr(market.market_risk.as_of)}
              </span>
            )}
          </div>

          {marketError && !market ? (
            <div className="empty-state">
              Piyasa riski alınamıyor:{" "}
              <span className="mono">{marketError}</span>
            </div>
          ) : (
            <>
              {nop && (
                <div className="formula-strip">
                  <div className="formula-item">
                    <span className="formula-label">Net Açık Pozisyon</span>
                    <span className="formula-val mono">
                      {formatTry(nop.net_exposure_try, { compact: true })}
                    </span>
                  </div>
                  <div className="formula-item">
                    <span className="formula-label">Brüt Uzun</span>
                    <span className="formula-val mono">
                      {formatTry(nop.gross_long_try, { compact: true })}
                    </span>
                  </div>
                  <div className="formula-item">
                    <span className="formula-label">Brüt Kısa</span>
                    <span className="formula-val mono">
                      {formatTry(nop.gross_short_try, { compact: true })}
                    </span>
                  </div>
                  <div className="formula-item">
                    <span className="formula-label">Brüt Maruziyet</span>
                    <span className="formula-val mono">
                      {formatTry(nop.gross_exposure_try, { compact: true })}
                    </span>
                  </div>
                </div>
              )}

              {!mktRisk ? (
                <div className="empty-state">
                  Yeterli saatlik veri bekleniyor (ilk saatlik VaR/ES penceresi
                  henüz oluşmadı).
                </div>
              ) : (
                <div className="table-scroll">
                  <table className="data-table">
                    <thead>
                      <tr>
                        <th>Yöntem</th>
                        <th className="num">VaR (%99, 1g)</th>
                        <th className="num">Expected Shortfall</th>
                        <th className="num">Gözlem</th>
                        <th>Durum</th>
                      </tr>
                    </thead>
                    <tbody>
                      {Object.entries(mktRisk.var).map(([key, vr]) => (
                        <tr key={key}>
                          <td>{VAR_METHOD_LABELS[key] ?? key}</td>
                          <td className="num mono">
                            {vr.insufficient_data
                              ? "Yetersiz veri"
                              : formatTry(vr.var_try, { compact: true })}
                          </td>
                          <td className="num mono">
                            {vr.insufficient_data
                              ? "—"
                              : formatTry(vr.es_try, { compact: true })}
                          </td>
                          <td className="num mono">{vr.observations}</td>
                          <td>
                            {vr.insufficient_data ? (
                              <span className="badge badge-neutral">
                                Veri Bekleniyor
                              </span>
                            ) : vr.stale ? (
                              <span className="badge badge-stale">Bayat</span>
                            ) : (
                              <span className="badge badge-green">Güncel</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {(nopPositions.length > 0 ||
                (mktRisk &&
                  Object.keys(mktRisk.ewma_volatility).length > 0)) && (
                <div className="panel-subsection">
                  <div className="subsection-head">
                    <h3 className="subsection-title">
                      Varlık Bazında NOP &amp; EWMA Volatilitesi
                    </h3>
                  </div>
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Varlık</th>
                          <th>Yön</th>
                          <th className="num">Net Miktar</th>
                          <th className="num">Maruziyet (TRY)</th>
                          <th className="num">1g Vol.</th>
                          <th className="num">Yıllık Vol.</th>
                        </tr>
                      </thead>
                      <tbody>
                        {nopPositions.map((pos) => {
                          const ewma = mktRisk?.ewma_volatility?.[pos.asset];
                          return (
                            <tr key={pos.asset}>
                              <td className="mono">{pos.asset}</td>
                              <td>
                                <span className="badge badge-neutral mono">
                                  {pos.direction.toUpperCase()}
                                </span>
                              </td>
                              <td className="num mono">{formatQty(pos.qty)}</td>
                              <td className="num mono">
                                {formatTry(pos.exposure_try, { compact: true })}
                              </td>
                              <td className="num mono">
                                {ewma && !ewma.insufficient_data
                                  ? formatPercent(ewma.volatility_horizon, 2)
                                  : "—"}
                              </td>
                              <td className="num mono">
                                {ewma && !ewma.insufficient_data
                                  ? formatPercent(ewma.volatility_annualized, 1)
                                  : "—"}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </>
          )}
        </section>

        <section className="panel" aria-labelledby="heading-stress">
          <div className="panel-header">
            <div>
              <h2 id="heading-stress" className="panel-title">
                Stres Testi (<span className="mono">ρ → 1</span> Eşzamanlı Şok)
              </h2>
              <p className="panel-subtitle">
                Korelasyon varsayımı: krizde <span className="mono">ρ = 1</span>{" "}
                tam yeniden değerleme (ADR-0006) · Sinyal ağırlıklı erken uyarı
              </p>
            </div>
            {stressPayload?.worst_scenario && (
              <span className="badge badge-red mono">
                En Kötü: {stressPayload.worst_scenario}
              </span>
            )}
          </div>

          {stressError && !stressPayload ? (
            <div className="empty-state">
              Stres raporu alınamıyor:{" "}
              <span className="mono">{stressError}</span>
            </div>
          ) : !stressPayload ? (
            <div className="empty-state">
              Stres testi sonucu henüz mevcut değil (saatlik veya talep üzerine
              üretilir).
            </div>
          ) : (
            <>
              <div className="formula-strip">
                <div className="formula-item">
                  <span className="formula-label">Ağırlıklı En Kötü</span>
                  <span className="formula-val mono">
                    {formatMultiple(stressPayload.worst_loss_to_equity, 2)} (
                    {formatTry(stressPayload.worst_loss_try, { compact: true })}
                    )
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Ağırlıksız En Kötü</span>
                  <span className="formula-val mono">
                    {formatMultiple(
                      stressPayload.worst_full_loss_to_equity,
                      2,
                    )}{" "}
                    (
                    {formatTry(stressPayload.worst_full_loss_try, {
                      compact: true,
                    })}
                    )
                  </span>
                </div>
                <div className="formula-item">
                  <span className="formula-label">Ödeme Gücü Bozan</span>
                  <span className="formula-val mono">
                    {stressPayload.insolvent_scenarios.length} senaryo
                  </span>
                </div>
              </div>

              {stressPayload.signals.length > 0 && (
                <div className="callout callout-warning">
                  <strong>Tetiklenen Karşı Taraf Sinyalleri:</strong>{" "}
                  {stressPayload.signals.map((sig, idx) => (
                    <span key={`${sig.counterparty}-${sig.when}-${idx}`} className="signal-chip mono">
                      {sig.counterparty} ({sig.when}): {sig.detail} → ağırlık{" "}
                      {sig.weight ?? "—"}
                    </span>
                  ))}
                </div>
              )}

              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Senaryo</th>
                      <th className="num">Ağırlık / ρ</th>
                      <th className="num">Tam Kayıp</th>
                      <th className="num">Ağırlıklı Kayıp</th>
                      <th className="num">Kayıp / Özs.</th>
                      <th className="num">Stres LCR</th>
                      <th>Ödeme Gücü</th>
                    </tr>
                  </thead>
                  <tbody>
                    {scenarioList.map((sc) => {
                      const isWorst =
                        sc.name === stressPayload.worst_scenario;
                      return (
                        <tr
                          key={sc.name}
                          className={sc.insolvent ? "row-critical" : undefined}
                        >
                          <td>
                            <div className="scenario-name-row">
                              <span className="mono">{sc.name}</span>
                              {isWorst && (
                                <span className="badge badge-red">EN KÖTÜ</span>
                              )}
                            </div>
                            {sc.description && (
                              <div className="cell-sub">{sc.description}</div>
                            )}
                          </td>
                          <td className="num">
                            <div className="mono">
                              {formatPercent(sc.weight, 0)}
                            </div>
                            <div className="cell-sub mono">ρ = {sc.rho}</div>
                          </td>
                          <td className="num mono">
                            {formatTry(sc.loss_try, { compact: true })}
                          </td>
                          <td className="num mono">
                            {formatTry(sc.weighted_loss_try, { compact: true })}
                          </td>
                          <td className="num">
                            <div className="mono">
                              {formatMultiple(sc.weighted_loss_to_equity, 2)}
                            </div>
                            <div className="cell-sub mono">
                              Tam: {formatMultiple(sc.loss_to_equity, 2)}
                            </div>
                          </td>
                          <td className="num">
                            <span
                              className={
                                sc.lcr_band_post === "red"
                                  ? "badge badge-red mono"
                                  : sc.lcr_band_post === "yellow"
                                    ? "badge badge-yellow mono"
                                    : "badge badge-green mono"
                              }
                            >
                              {sc.lcr_post ? formatRatio(sc.lcr_post, 2) : "—"}
                            </span>
                          </td>
                          <td>
                            {sc.insolvent ? (
                              <span className="badge badge-red">
                                Özsermaye Tükendi
                              </span>
                            ) : (
                              <span className="badge badge-green">Yeterli</span>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  );
}
