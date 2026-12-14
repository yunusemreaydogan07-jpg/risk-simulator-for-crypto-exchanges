"use client";

import {
  formatDurationSeconds,
  formatNumberTr,
  formatTimestampTr,
  formatTry,
} from "@/lib/format";
import type {
  HealthResponse,
  LatestPriceItem,
  StreamDiagnosticEvent,
} from "@/lib/types";

export interface SystemHealthPanelProps {
  health: HealthResponse | null;
  prices: Record<string, LatestPriceItem>;
  recentEvents: StreamDiagnosticEvent[];
  healthError?: string;
}

export function SystemHealthPanel({
  health,
  prices,
  recentEvents,
  healthError,
}: SystemHealthPanelProps) {
  const streams = health?.streams ? Object.entries(health.streams) : [];
  const pricePairs = health?.prices?.pairs
    ? Object.entries(health.prices.pairs)
    : Object.entries(prices).map(([pair, item]) => [
        pair,
        { event_time: item.event_time, age_seconds: undefined, age_vs_watermark_seconds: undefined },
      ] as const);

  const dlqClasses = health?.dlq?.by_class
    ? Object.entries(health.dlq.by_class)
    : [];

  return (
    <div className="stack-lg">
      <section className="panel" aria-labelledby="heading-health-summary">
        <div className="panel-header">
          <div>
            <h2 id="heading-health-summary" className="panel-title">
              Sistem Sağlığı &amp; Gecikme Telemetrisi (NFR-12)
            </h2>
            <p className="panel-subtitle">
              PostgreSQL, Redis, Ledger Watermark, Risk Engine gecikmesi ve
              fiyat tazeliği
            </p>
          </div>
          {health && (
            <span
              className={
                health.status === "ok"
                  ? "badge badge-green mono"
                  : "badge badge-red mono"
              }
            >
              {health.status.toUpperCase()} · {health.run_id}
            </span>
          )}
        </div>

        {healthError && !health ? (
          <div className="empty-state">
            Sağlık verisi alınamıyor:{" "}
            <span className="mono">{healthError}</span>
          </div>
        ) : !health ? (
          <div className="empty-state">Sistem sağlığı sorgulanıyor…</div>
        ) : (
          <div className="health-grid">
            <div className="health-cell">
              <div className="kpi-label">PostgreSQL</div>
              <div className="health-status-row">
                <span
                  className={
                    health.postgres.ok
                      ? "badge badge-green"
                      : "badge badge-red"
                  }
                >
                  {health.postgres.ok ? "BAĞLI (OK)" : "HATA"}
                </span>
              </div>
              {health.postgres.error && (
                <div className="cell-sub text-red mono">
                  {health.postgres.error}
                </div>
              )}
            </div>

            <div className="health-cell">
              <div className="kpi-label">Redis Streams</div>
              <div className="health-status-row">
                <span
                  className={
                    health.redis.ok ? "badge badge-green" : "badge badge-red"
                  }
                >
                  {health.redis.ok ? "BAĞLI (OK)" : "HATA"}
                </span>
              </div>
              {health.redis.error && (
                <div className="cell-sub text-red mono">
                  {health.redis.error}
                </div>
              )}
            </div>

            <div className="health-cell">
              <div className="kpi-label">Ledger Watermark</div>
              <div className="health-val mono">
                {formatTimestampTr(health.ledger.watermark?.watermark)}
              </div>
              <div className="cell-sub mono">
                batch #{health.ledger.watermark?.batch_seq ?? "—"} · max_entry{" "}
                {health.ledger.watermark?.max_entry_id ?? "—"} · yaş:{" "}
                {formatDurationSeconds(health.ledger.watermark_age_seconds)}
              </div>
            </div>

            <div className="health-cell">
              <div className="kpi-label">Risk Engine Gecikmesi</div>
              <div className="health-val mono">
                {health.metrics.watermark_gap_seconds !== null
                  ? `${formatNumberTr(health.metrics.watermark_gap_seconds, 2)} sn`
                  : "—"}
              </div>
              <div className="cell-sub mono">
                Son metrik: {formatTimestampTr(health.metrics.latest_as_of)}
              </div>
            </div>

            <div className="health-cell">
              <div className="kpi-label">Dead-Letter Queue (DLQ)</div>
              <div className="health-val mono">
                {health.dlq ? `${health.dlq.length} kayıt` : "—"}
              </div>
              <div className="cell-sub mono">
                {dlqClasses.length > 0
                  ? dlqClasses.map(([k, v]) => `${k}:${v}`).join(" · ")
                  : "Hata kuyruğu temiz"}
              </div>
            </div>
          </div>
        )}
      </section>

      <div className="two-col-grid">
        <section className="panel" aria-labelledby="heading-streams-lag">
          <div className="panel-header">
            <div>
              <h2 id="heading-streams-lag" className="panel-title">
                Redis Streams Tüketici Grupları
              </h2>
              <p className="panel-subtitle">
                Her akış için mesaj uzunluğu, lag, pending ve tüketici sayısı
              </p>
            </div>
          </div>

          {streams.length === 0 ? (
            <div className="empty-state">Akış bilgisi mevcut değil.</div>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Akış</th>
                    <th className="num">Uzunluk</th>
                    <th>Tüketici Grubu</th>
                    <th className="num">Lag</th>
                    <th className="num">Pending</th>
                    <th className="num">Tüketici</th>
                  </tr>
                </thead>
                <tbody>
                  {streams.map(([streamName, info]) => {
                    if (info.error) {
                      return (
                        <tr key={streamName}>
                          <td className="mono">{streamName}</td>
                          <td colSpan={5} className="text-red mono">
                            {info.error}
                          </td>
                        </tr>
                      );
                    }
                    const groupEntries = info.groups
                      ? Object.entries(info.groups)
                      : [];
                    if (groupEntries.length === 0) {
                      return (
                        <tr key={streamName}>
                          <td className="mono">{streamName}</td>
                          <td className="num mono">{info.length ?? 0}</td>
                          <td colSpan={4} className="cell-sub mono">
                            {info.missing_groups?.length
                              ? `Eksik grup: ${info.missing_groups.join(", ")}`
                              : "Tüketici grubu yok"}
                          </td>
                        </tr>
                      );
                    }
                    return groupEntries.map(([groupName, g], idx) => (
                      <tr key={`${streamName}-${groupName}`}>
                        <td className="mono">
                          {idx === 0 ? streamName : ""}
                        </td>
                        <td className="num mono">
                          {idx === 0 ? (info.length ?? 0) : ""}
                        </td>
                        <td className="mono">{groupName}</td>
                        <td className="num mono">
                          {g.lag !== null && g.lag !== undefined ? g.lag : "—"}
                        </td>
                        <td className="num mono">{g.pending}</td>
                        <td className="num mono">{g.consumers}</td>
                      </tr>
                    ));
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="panel" aria-labelledby="heading-prices-freshness">
          <div className="panel-header">
            <div>
              <h2 id="heading-prices-freshness" className="panel-title">
                Fiyat Pariteleri &amp; Tazelik
              </h2>
              <p className="panel-subtitle">
                Redis <span className="mono">px:last</span> son fiyatlar ve
                watermark yaşı
              </p>
            </div>
            {health?.prices?.max_age_vs_watermark_seconds && (
              <span className="badge badge-neutral mono">
                Max Fark:{" "}
                {formatDurationSeconds(
                  health.prices.max_age_vs_watermark_seconds,
                )}
              </span>
            )}
          </div>

          {pricePairs.length === 0 ? (
            <div className="empty-state">Fiyat verisi henüz yayınlanmadı.</div>
          ) : (
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Parite</th>
                    <th className="num">Son Fiyat</th>
                    <th className="num">TRY Karşılığı</th>
                    <th>Kaynak</th>
                    <th>Event Time</th>
                    <th className="num">Watermark Farkı</th>
                  </tr>
                </thead>
                <tbody>
                  {pricePairs.map(([pair, meta]) => {
                    const px = prices[pair];
                    return (
                      <tr key={pair}>
                        <td className="mono">{pair}</td>
                        <td className="num mono">
                          {px ? formatNumberTr(px.price, 4, true) : "—"}
                        </td>
                        <td className="num mono">
                          {px?.price_try
                            ? formatTry(px.price_try, { compact: false })
                            : "—"}
                        </td>
                        <td>
                          <span className="badge badge-neutral mono">
                            {px?.source ?? "—"}
                          </span>
                        </td>
                        <td className="mono">
                          {formatTimestampTr(meta.event_time)}
                        </td>
                        <td className="num mono">
                          {"age_vs_watermark_seconds" in meta &&
                          meta.age_vs_watermark_seconds !== null &&
                          meta.age_vs_watermark_seconds !== undefined
                            ? formatDurationSeconds(
                                meta.age_vs_watermark_seconds,
                              )
                            : "—"}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}

          {recentEvents.length > 0 && (
            <div className="panel-subsection">
              <div className="subsection-head">
                <h3 className="subsection-title">Son SSE Akış Olayları</h3>
              </div>
              <div className="sse-log">
                {recentEvents.slice(0, 6).map((ev, i) => (
                  <div key={`${ev.receivedAt}-${i}`} className="sse-log-row mono">
                    <span className="badge badge-neutral">{ev.type}</span>
                    <span>{ev.summary}</span>
                  </div>
                ))}
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
