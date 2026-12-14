"use client";

import {
  accountLabelTr,
  categoryLabelTr,
  compareDecimalStrings,
  formatMultiple,
  formatPercent,
  formatQty,
  formatRatio,
  formatTimestampTr,
  formatTry,
  toSafeNumber,
} from "@/lib/format";
import type {
  CounterpartyPayload,
  MetricEnvelope,
  ValuationPayload,
} from "@/lib/types";

export interface BalanceSheetPanelProps {
  balanceSheet: MetricEnvelope<ValuationPayload> | null;
  counterparty: MetricEnvelope<CounterpartyPayload> | null;
  balanceError?: string;
  counterpartyError?: string;
}

export function BalanceSheetPanel({
  balanceSheet,
  counterparty,
  balanceError,
  counterpartyError,
}: BalanceSheetPanelProps) {
  const val = balanceSheet?.payload ?? null;
  const cp = counterparty?.payload ?? null;

  const assets = val
    ? Object.values(val.by_asset).sort((a, b) =>
        compareDecimalStrings(b.assets_try, a.assets_try),
      )
    : [];

  const locations = val
    ? Object.entries(val.by_location).sort((a, b) =>
        compareDecimalStrings(b[1], a[1]),
      )
    : [];

  const totalAssetsNum = toSafeNumber(val?.total_assets_try) ?? 0;

  const counterparties = cp
    ? Object.values(cp.counterparties).sort((a, b) =>
        compareDecimalStrings(b.exposure_try, a.exposure_try),
      )
    : [];

  const maxCpEquityNum =
    counterparties.reduce((acc, item) => {
      const n = toSafeNumber(item.exposure_to_equity) ?? 0;
      return Math.max(acc, n);
    }, 0) || 1;

  return (
    <div className="two-col-grid">
      {/* LEFT: Varlık Bazında Bilanço */}
      <section className="panel" aria-labelledby="heading-balance-sheet">
        <div className="panel-header">
          <div>
            <h2 id="heading-balance-sheet" className="panel-title">
              Varlık Bazında Bilanço (Mark-to-Market)
            </h2>
            <p className="panel-subtitle">
              Çift taraflı defter bakiyelerinin anlık TL değerlemesi · Kaynak:{" "}
              <span className="mono">
                {balanceSheet?.source ?? "metric_snapshots"}
              </span>
            </p>
          </div>
          <div className="panel-meta">
            {balanceSheet?.as_of && (
              <span className="mono meta-stamp">
                {formatTimestampTr(balanceSheet.as_of)}
              </span>
            )}
          </div>
        </div>

        {balanceError && !val ? (
          <div className="empty-state">
            Bilanço verisi şu an alınamıyor: <span className="mono">{balanceError}</span>
          </div>
        ) : !val ? (
          <div className="empty-state">Bilanço değerlemesi yükleniyor…</div>
        ) : (
          <>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Varlık</th>
                    <th className="num">Fiyat (TRY)</th>
                    <th className="num">Toplam Varlık</th>
                    <th className="num">Müşteri Borcu</th>
                    <th className="num">Özsermaye / NOP</th>
                    <th>Durum</th>
                  </tr>
                </thead>
                <tbody>
                  {assets.map((row) => (
                    <tr key={row.asset}>
                      <td>
                        <span className="asset-code mono">{row.asset}</span>
                      </td>
                      <td className="num mono">
                        {formatTry(row.price_try, { compact: false })}
                      </td>
                      <td className="num">
                        <div className="mono">
                          {formatTry(row.assets_try, { compact: true })}
                        </div>
                        <div className="cell-sub mono">
                          {formatQty(row.assets_qty)} {row.asset}
                        </div>
                      </td>
                      <td className="num">
                        <div className="mono">
                          {formatTry(row.liabilities_try, { compact: true })}
                        </div>
                        <div className="cell-sub mono">
                          {formatQty(row.liabilities_qty)} {row.asset}
                        </div>
                      </td>
                      <td className="num">
                        <div className="mono">
                          {formatTry(row.house_equity_try, { compact: true })}
                        </div>
                        <div className="cell-sub mono">
                          NOP: {formatQty(row.net_open_position_qty)}{" "}
                          {row.asset}
                        </div>
                      </td>
                      <td>
                        {row.stale ? (
                          <span
                            className="badge badge-stale"
                            title={row.stale_inputs.join(", ")}
                          >
                            Bayat
                          </span>
                        ) : (
                          <span className="badge badge-green">Güncel</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <th>Toplam</th>
                    <th className="num">—</th>
                    <th className="num mono">
                      {formatTry(val.total_assets_try, { compact: true })}
                    </th>
                    <th className="num mono">
                      {formatTry(val.customer_liabilities_try, {
                        compact: true,
                      })}
                    </th>
                    <th className="num mono">
                      {formatTry(val.house_equity_try, { compact: true })}
                    </th>
                    <th>
                      {val.stale_inputs.length > 0 ? (
                        <span className="badge badge-stale">
                          {val.stale_inputs.length} Bayat
                        </span>
                      ) : (
                        <span className="badge badge-green">Tam</span>
                      )}
                    </th>
                  </tr>
                </tfoot>
              </table>
            </div>

            <div className="panel-subsection">
              <div className="subsection-head">
                <h3 className="subsection-title">Lokasyon Bazında Varlık Dağılımı</h3>
                <span className="subsection-note mono">
                  {locations.length} hesap
                </span>
              </div>
              <div className="location-grid">
                {locations.map(([code, amount]) => {
                  const valNum = toSafeNumber(amount) ?? 0;
                  const share =
                    totalAssetsNum > 0 ? valNum / totalAssetsNum : 0;
                  return (
                    <div key={code} className="location-row">
                      <div className="location-name">
                        <span>{accountLabelTr(code)}</span>
                        <span className="cell-sub mono">{code}</span>
                      </div>
                      <div className="location-metrics">
                        <span className="mono">
                          {formatTry(amount, { compact: true })}
                        </span>
                        <span className="cell-sub mono">
                          {formatPercent(share.toFixed(4), 1)}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          </>
        )}
      </section>

      {/* RIGHT: Karşı Taraf Yoğunlaşması */}
      <section className="panel" aria-labelledby="heading-counterparty">
        <div className="panel-header">
          <div>
            <h2 id="heading-counterparty" className="panel-title">
              Karşı Taraf Yoğunlaşması
            </h2>
            <p className="panel-subtitle">
              Basel Large Exposures perspektifi · Risk sahibi atfı (
              <span className="mono">in_transit</span> dahil)
            </p>
          </div>
          <div className="panel-meta">
            {cp?.hhi && (
              <span className="badge badge-neutral mono">
                HHI: {formatRatio(cp.hhi, 4)} (
                {formatRatio(cp.hhi_points, 0)} puan)
              </span>
            )}
          </div>
        </div>

        {counterpartyError && !cp ? (
          <div className="empty-state">
            Karşı taraf raporu alınamıyor:{" "}
            <span className="mono">{counterpartyError}</span>
          </div>
        ) : !cp ? (
          <div className="empty-state">Karşı taraf verileri yükleniyor…</div>
        ) : (
          <>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Karşı Taraf</th>
                    <th>Kategori</th>
                    <th className="num">Maruziyet (TRY)</th>
                    <th className="num">Yoldaki Tutar</th>
                    <th className="num">Varlık Payı</th>
                    <th className="num">Özsermaye Katı</th>
                  </tr>
                </thead>
                <tbody>
                  {counterparties.map((item) => {
                    const eqMult = toSafeNumber(item.exposure_to_equity) ?? 0;
                    const barPct = Math.min(
                      100,
                      Math.max(4, (eqMult / Math.max(maxCpEquityNum, 3)) * 100),
                    );
                    const highMultiple = eqMult >= 2.0;
                    return (
                      <tr key={item.counterparty}>
                        <td>
                          <div className="cp-name">
                            {accountLabelTr(item.counterparty)}
                          </div>
                          <div className="cell-sub mono">
                            {item.counterparty}
                          </div>
                        </td>
                        <td>
                          <span className="badge badge-neutral">
                            {categoryLabelTr(item.category)}
                          </span>
                        </td>
                        <td className="num mono">
                          {formatTry(item.exposure_try, { compact: true })}
                        </td>
                        <td className="num mono">
                          {compareDecimalStrings(item.in_transit_try, "0") > 0 ? (
                            <span className="text-amber">
                              {formatTry(item.in_transit_try, { compact: true })}
                            </span>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td className="num mono">
                          {formatPercent(item.share_of_total_assets, 2)}
                        </td>
                        <td className="num">
                          <div className="mult-cell">
                            <span
                              className={`mono ${highMultiple ? "text-navy-bold" : ""}`}
                            >
                              {formatMultiple(item.exposure_to_equity, 2)}
                            </span>
                            <div
                              className="hairline-bar-track"
                              aria-hidden="true"
                            >
                              <div
                                className={
                                  eqMult >= 3
                                    ? "hairline-bar-fill bar-red"
                                    : eqMult >= 2
                                      ? "hairline-bar-fill bar-amber"
                                      : "hairline-bar-fill"
                                }
                                style={{ width: `${barPct}%` }}
                              />
                            </div>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            <div className="callout callout-info">
              <div className="callout-header">
                <strong>Basel Large Exposures &amp; HHI Değerlendirmesi</strong>
                <span className="mono">
                  Efektif Karşı Taraf:{" "}
                  {formatRatio(cp.effective_counterparties, 2)} · Tüm
                  Lokasyon HHI: {formatRatio(cp.hhi_all_locations, 4)}
                </span>
              </div>
              <p className="callout-body">
                Ham varlık payı (%25 kuralı) müşteri yükümlülükleriyle şişen
                bilançoda yoğunlaşmayı maskeleyebilir: örneğin{" "}
                <span className="mono">
                  {cp.max_exposure_counterparty ?? "assets:offshore_ftx"}
                </span>{" "}
                toplam varlığın yalnızca{" "}
                <strong className="mono">
                  {formatPercent(cp.max_share_of_total_assets, 2)}
                </strong>
                &rsquo;i görünürken, borsa özsermayesinin{" "}
                <strong className="mono">
                  {formatMultiple(cp.max_exposure_to_equity, 2)}
                </strong>{" "}
                katı büyüklüğünde tekil temerrüt riski taşır; ayrıca yoldaki
                transferler (<span className="mono">in_transit</span>) kağıt
                üzerinde riski azaltmaz, kaynak/hedef risk sahibine atfedilir.
              </p>
            </div>
          </>
        )}
      </section>
    </div>
  );
}
