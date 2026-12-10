"""`backtest/results.md` (Turkish) + charts from replay and VaR backtest results (FR-9.3)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from backtest.config import BACKTEST_DIR, BacktestConfig, ScenarioBacktestSpec
from backtest.measures import (
    AlarmEvent,
    Extremum,
    FalseAlarmStats,
    FirstAlarm,
    false_alarms,
    first_alarm_after_start,
    first_alarms,
    lead_hours,
    value_at,
    worst_moments,
)
from backtest.replay import ReplayResult
from backtest.var_backtest import METHODS, VarBacktestResult, scenario_crisis_days
from simulator.models import load_scenario

DATA_QUALITY_LIMITS = ("data_quality.price_feed_stale",)
CRISES = ("ftx", "ftx_market_only", "luna", "usdc")
VAR_WINDOWS = ("luna", "ftx", "usdc")
# Crisis-specific early-warning families (counterparty / stress / liquidity), as opposed to
# generic market-risk limits that also move on normal days.
SPECIFIC_PREFIXES = ("stress.", "counterparty.", "liquidity.")
SCENARIO_TITLES = {
    "ftx": "FTX (6–12 Kasım 2022)",
    "ftx_market_only": "FTX, dondurma senaryosu olmadan (karşı-olgusal)",
    "luna": "LUNA/UST (7–14 Mayıs 2022)",
    "usdc": "USDC/SVB (10–14 Mart 2023)",
    "normal": "Normal gün (6 Kasım 2022)",
    "normal_week": "Sakin hafta (17–24 Ekim 2022)",
}


# --------------------------------------------------------------------------------------
# Measurements per scenario
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScenarioMeasures:
    name: str
    spec: ScenarioBacktestSpec
    result: ReplayResult
    first: Mapping[str, Mapping[str, FirstAlarm]]
    first_yellow: FirstAlarm | None
    first_red: FirstAlarm | None
    new_yellow: AlarmEvent | None  # first new episode after the first evaluated epoch
    new_red: AlarmEvent | None
    lead_yellow_h: Decimal | None
    lead_red_h: Decimal | None
    lead_yellow_secondary_h: Decimal | None
    worst: Mapping[str, Extremum]
    false_alarm: FalseAlarmStats | None
    alarm_transitions: int
    data_quality_alarms: int
    specific_yellow: FirstAlarm | None = None  # earliest stress/counterparty/liquidity alarm
    lead_specific_h: Decimal | None = None
    lead_specific_secondary_h: Decimal | None = None
    target_hours: Decimal = Decimal("24")

    @property
    def success_specific(self) -> bool | None:
        if not self.spec.success_criterion or self.spec.collapse_time is None:
            return None
        return self.lead_specific_h is not None and self.lead_specific_h >= self.target_hours

    @property
    def success(self) -> bool | None:
        """FTX criterion: first YELLOW >= target hours before the collapse reference."""
        if not self.spec.success_criterion or self.spec.collapse_time is None:
            return None
        if self.first_yellow is None or self.lead_yellow_h is None:
            return False
        return self.lead_yellow_h >= self.target_hours


def measure(result: ReplayResult, spec: ScenarioBacktestSpec,
            target_hours: Decimal = Decimal("24")) -> ScenarioMeasures:
    start = result.first_as_of
    first = first_alarms(result.alarms, start=start, exclude=DATA_QUALITY_LIMITS)
    overall = first.get("*", {})
    fy, fr = overall.get("YELLOW"), overall.get("RED")
    ny = first_alarm_after_start(result.alarms, "YELLOW", start=start, exclude=DATA_QUALITY_LIMITS)
    nr = first_alarm_after_start(result.alarms, "RED", start=start, exclude=DATA_QUALITY_LIMITS)
    fa = None
    if spec.collapse_time is None:
        fa = false_alarms(
            result.alarms, simulated_hours=result.simulated_hours, exclude=DATA_QUALITY_LIMITS
        )
    lead_y = lead_hours(fy.as_of if fy else None, spec.collapse_time)
    specific = [
        first[lid]["YELLOW"] for lid in sorted(first)
        if lid.startswith(SPECIFIC_PREFIXES) and "YELLOW" in first[lid]
    ]
    sy = min(specific, key=lambda f: f.as_of) if specific else None
    m = ScenarioMeasures(
        name=result.scenario,
        spec=spec,
        result=result,
        first=first,
        first_yellow=fy,
        first_red=fr,
        new_yellow=ny,
        new_red=nr,
        lead_yellow_h=lead_y,
        lead_red_h=lead_hours(fr.as_of if fr else None, spec.collapse_time),
        lead_yellow_secondary_h=lead_hours(fy.as_of if fy else None, spec.secondary_time),
        worst=worst_moments(result.series),
        false_alarm=fa,
        alarm_transitions=sum(
            1 for a in result.alarms if a.worsened and a.limit_id not in DATA_QUALITY_LIMITS
        ),
        data_quality_alarms=sum(
            1 for a in result.alarms if a.worsened and a.limit_id in DATA_QUALITY_LIMITS
        ),
        specific_yellow=sy,
        lead_specific_h=lead_hours(sy.as_of if sy else None, spec.collapse_time),
        lead_specific_secondary_h=lead_hours(sy.as_of if sy else None, spec.secondary_time),
        target_hours=target_hours,
    )
    return m


# --------------------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------------------


def _t(t: datetime | None) -> str:
    return "—" if t is None else t.strftime("%Y-%m-%d %H:%M")


def _n(v: Decimal | None, places: int = 2) -> str:
    if v is None:
        return "—"
    q = Decimal(1).scaleb(-places)
    return format(v.quantize(q), ",f").replace(",", " ")


def _mn(v: Decimal | None) -> str:
    return "—" if v is None else f"{_n(v / Decimal(1_000_000), 2)} mn"


def _h(v: Decimal | None) -> str:
    return "—" if v is None else f"{_n(v, 1)} sa"


def _fa(f: FirstAlarm | None) -> str:
    if f is None:
        return "yok"
    s = f"{_t(f.as_of)} (`{f.limit_id}`)" if f.limit_id != "*" else _t(f.as_of)
    return s + (" — başlangıçta aktif" if f.at_start else "")


def _first_limit(first: Mapping[str, Mapping[str, FirstAlarm]], colour: str) -> str:
    """Which limit raised the overall first alarm of `colour`."""
    overall = first.get("*", {}).get(colour)
    if overall is None:
        return "—"
    names = sorted(
        lid for lid, d in first.items()
        if lid != "*" and colour in d and d[colour].as_of == overall.as_of
    )
    return ", ".join(f"`{n}`" for n in names)


def _yesno(v: bool | None) -> str:
    return "—" if v is None else ("**GEÇTİ**" if v else "**KALDI**")


# --------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------


def build_report(
    results: Mapping[str, ReplayResult],
    var_result: VarBacktestResult | None,
    config: BacktestConfig,
    *,
    out_path: Path = BACKTEST_DIR / "results.md",
    charts_dir: Path = BACKTEST_DIR / "charts",
    make_charts: bool = True,
) -> str:
    measures = {
        n: measure(r, config.scenario(n), config.lead_time_target_hours)
        for n, r in results.items()
    }
    charts: dict[str, Path] = {}
    if make_charts:
        from backtest.charts import scenario_chart, var_chart

        for n, m in measures.items():
            charts[n] = scenario_chart(
                charts_dir / f"{n}.png",
                title=f"{SCENARIO_TITLES.get(n, n)} — metrikler ve alarmlar",
                series=m.result.series,
                alarms=m.result.alarms,
                thresholds=m.result.thresholds,
                collapse_time=m.spec.collapse_time,
                secondary_time=m.spec.secondary_time,
            )
        if var_result is not None:
            charts["var"] = var_chart(
                charts_dir / "var_backtest.png", var_result.observations,
                title="%99 1 günlük VaR vs gerçekleşen P&L (sabit ev pozisyonu)",
            )

    L: list[str] = []
    w = L.append
    w("# Hafta 6 — Backtest Sonuçları")
    w("")
    w("> Bu dosya `python -m backtest` tarafından üretilir (FR-9.1–9.3). Elle düzenlemeyin; "
      "yeniden üretmek için komutu çalıştırın.")
    w("")
    synthetic_runs = sorted(n for n, r in results.items() if "synthetic" in r.price_source)
    w("## 0. Veri kaynağı ve önemli uyarılar")
    w("")
    if not synthetic_runs:
        w("- **Fiyat kaynağı: gerçek Binance arşivi** (`data.binance.vision` spot 1 dakikalık "
          "kline, `simulator.archive.BinanceArchiveFetcher` ile `data/cache/` altına indirildi; "
          "`CachedPriceSeries` ileri-doldurma ile oynatır). Arşivin kapsamadığı parite/aralıklar "
          "senaryo bazında aşağıda listelenmiştir; bunlar dışında hiçbir fiyat sentetik değildir.")
    else:
        w("- **Fiyat kaynağı:** " + ", ".join(
            f"{n}: `{results[n].price_source}`" for n in results) + ". Sentetik koşular ("
          + ", ".join(synthetic_runs) + ") arşive erişilemediği için çevrimdışı, "
          "seed-deterministik `SyntheticCrisisPriceSeries` ile koşturuldu; sonuçları bu "
          "eğrilerin doğruluğu kadar geçerlidir.")
    if config.rebase_prices_to_seed:
        w("- **Fiyat seviyesi seed'e yeniden bazlandı** (`rebase_prices_to_seed: true`): "
          "`seed.yaml` bilançoyu varsayımsal seviyelerde (USDT/TRY 35, BTC 100.000 USDT) "
          "fiyatlar; 2022–23 serileri ise USDT/TRY ≈ 15–19 ile başlar. Ham seviyede TL banka "
          "bakiyeleri bilançoya hükmeder (FTX t0'da `tr_bank_a` özsermayenin 5,4 katı, "
          "varlıkların %25'i → karşı taraf limitleri ilk dakikada KIRMIZI) ve seed'in "
          "tasarım oranları (FTX = 2,48× özsermaye) anlamını yitirir. Her parite sabit bir "
          "`referans / ilk fiyat` çarpanıyla ölçeklendi: getiriler, depeg'ler ve çöküşler "
          "birebir korunur, yalnızca seviye değişir. Çarpanlar aşağıdaki tabloda.")
    w(f"- **Replay içi VaR geçmişi:** `{config.market_risk_profile}` piyasa riski profili "
      "(saatlik getiri, 30 günlük pencere, √24 ölçekleme; ADR-0005). Senaryo başlangıcından "
      f"önceki {config.history_days} günün saatlik kapanışları (Binance aylık 1h arşivi, aynı "
      "seviye çarpanlarıyla yeniden bazlanmış) `RiskEngine.price_history`'ye önceden yüklendi "
      "(kaynak senaryo tablosunda). Binance kline satırları mum AÇILIŞ zamanıyla damgalanır; "
      "saatlik/günlük kapanışlar ileriye bakmamak için mum KAPANIŞ sınırına taşındı.")
    w("- **Uçtan uca zincir:** simulator → Redis akışları → ledger-writer → risk-engine "
      "(varsayılan sağlayıcılar + `stress`) → limit-engine; tek iş parçacığı, duvar saati "
      "beklemesi yok, izole veritabanı (`" + config.database + "`) ve senaryo başına `run_id`. "
      "AI agent kapalı; onay gerektiren aksiyonlar `PENDING_APPROVAL`'da kalır (senaryolu onay "
      "yok). Limit eşikleri `config/limits.yaml`'dan **değiştirilmeden** kullanıldı.")
    w("- **Alarm tanımı:** bir limitin GREEN'den YELLOW/RED'e (veya YELLOW'dan RED'e) geçişi "
      "(`limit_breaches`). \"İlk SARI\" = herhangi bir risk limitinin ilk kez ≥ YELLOW olduğu "
      "`as_of`. Veri kalitesi bayrağı (`data_quality.price_feed_stale`) risk alarmı sayılmaz, "
      "ayrıca raporlanır.")
    w("")
    w("| Senaryo | Pencere (UTC) | Fiyat kaynağı | VaR geçmişi | Simüle epoch | Senaryo epoch "
      "| Süre (sn) | FTT sinyal ref. (USDT) | Seviye çarpanları |")
    w("|---|---|---|---|---:|---:|---:|---|---|")
    for n, r in results.items():
        factors = ", ".join(
            f"{k}×{Decimal(v).quantize(Decimal('0.0001')).normalize():f}"
            for k, v in r.rebase_factors.items()
        )
        w(f"| {n} | {_t(r.start_time)} – {_t(r.end_time)} | `{r.price_source}` | "
          f"`{r.history_source}` | {r.epochs} | {r.full_scenario_epochs} | "
          f"{r.runtime_seconds:.0f} | {r.signal_reference_usdt.get('FTT', '—')} | "
          f"{factors or '—'} |")
    w("")
    total_rt = sum(r.runtime_seconds for r in results.values())
    total_ep = sum(r.epochs for r in results.values())
    if total_ep:
        w(f"Toplam replay süresi {total_rt / 60:.1f} dk, {total_ep} epoch "
          f"(≈ {1000 * total_rt / total_ep:.0f} ms/epoch; her epoch simulator + ledger-writer + "
          "risk-engine + limit-engine, 15 epoch'luk partiler halinde, duvar saati beklemesi "
          "olmadan).")
        w("")
    w("Veri boşlukları ve notlar (senaryo bazında):")
    w("")
    for n, r in results.items():
        for note in r.notes:
            w(f"- {n}: {note}")
    if not any(r.notes for r in results.values()):
        w("- yok")
    w("")

    # --- 1. Summary ------------------------------------------------------------------
    w("## 1. Özet: kriz replay'lerinde ilk alarm (FR-9.1)")
    w("")
    w("| Kriz | Çöküş referansı | İlk SARI | Kaç saat önce | İlk KIRMIZI | Kaç saat önce | "
      "İlk SARI'yı veren limit | Krize özgü ilk SARI (stres/karşı taraf/likidite) | "
      "Kaç saat önce | Başarı ≥ 24 sa (genel / krize özgü) |")
    w("|---|---|---|---:|---|---:|---|---|---:|---|")
    for n in CRISES:
        if n not in measures:
            continue
        m = measures[n]
        w(f"| {SCENARIO_TITLES.get(n, n)} | {m.spec.collapse_label} ({_t(m.spec.collapse_time)}) | "
          f"{_fa(m.first_yellow)} | {_h(m.lead_yellow_h)} | {_fa(m.first_red)} | "
          f"{_h(m.lead_red_h)} | {_first_limit(m.first, 'YELLOW')} | "
          f"{_fa(m.specific_yellow) if m.specific_yellow else 'yok'} | "
          f"{_h(m.lead_specific_h)} | "
          + (f"{_yesno(m.success)} / {_yesno(m.success_specific)}"
             if m.spec.success_criterion else "bilgi amaçlı") + " |")
    w("")
    for n in CRISES:
        if n in measures and measures[n].spec.secondary_time is not None:
            m = measures[n]
            w(f"- {n}: ikincil referansa göre ({m.spec.secondary_label}, "
              f"{_t(m.spec.secondary_time)}) ilk SARI {_h(m.lead_yellow_secondary_h)}, "
              f"krize özgü ilk SARI {_h(m.lead_specific_secondary_h)} önce (negatif = sonra).")
    w("")

    # --- 2. Per-limit -----------------------------------------------------------------
    w("## 2. Limit bazında ilk SARI / KIRMIZI")
    w("")
    limit_ids = sorted({lid for r in results.values() for lid in r.thresholds})
    header = "| Limit | Eşikler (sarı / kırmızı) | " + " | ".join(
        f"{n} SARI | {n} KIRMIZI" for n in results
    ) + " |"
    w(header)
    w("|---|---|" + "---|---|" * len(results))
    for lid in limit_ids:
        th = next((r.thresholds[lid] for r in results.values() if lid in r.thresholds), {})
        cells = []
        for n in results:
            d = measures[n].first.get(lid, {})
            cells.append(_t(d["YELLOW"].as_of) if "YELLOW" in d else "—")
            cells.append(_t(d["RED"].as_of) if "RED" in d else "—")
        w(f"| `{lid}` | {th.get('yellow') or '—'} / {th.get('red') or '—'} "
          f"({th.get('direction', '')}) | " + " | ".join(cells) + " |")
    w("")
    w("Toplam kötüleşen geçiş (risk limitleri) / veri kalitesi bayrağı: " + ", ".join(
        f"{n}: {m.alarm_transitions} / {m.data_quality_alarms}" for n, m in measures.items()
    ) + ".")
    w("")
    w("### 2.1 Limit bazında öncülük (saat; pozitif = referanstan önce)")
    w("")
    w("Genel \"ilk SARI\" herhangi bir limitten gelebilir; krizin kendisine özgü sinyali "
      "ayırt etmek için her limitin ilk SARI/KIRMIZI'sının çöküş ve ikincil referansa göre "
      "öncülüğü:")
    w("")
    w("| Kriz | Limit | İlk SARI | Çöküşe göre | İkincil ref. göre | İlk KIRMIZI | Çöküşe göre |")
    w("|---|---|---|---:|---:|---|---:|")
    for n in CRISES:
        if n not in measures:
            continue
        m = measures[n]
        for lid in sorted(k for k in m.first if k != "*"):
            d = m.first[lid]
            y, r = d.get("YELLOW"), d.get("RED")
            w(f"| {n} | `{lid}` | {_t(y.as_of if y else None)} | "
              f"{_h(lead_hours(y.as_of if y else None, m.spec.collapse_time))} | "
              f"{_h(lead_hours(y.as_of if y else None, m.spec.secondary_time))} | "
              f"{_t(r.as_of if r else None)} | "
              f"{_h(lead_hours(r.as_of if r else None, m.spec.collapse_time))} |")
    w("")

    # --- 3. False alarms --------------------------------------------------------------
    w("## 3. Normal günlerde yanlış alarm (NFR-10)")
    w("")
    normals = [n for n, m in measures.items() if m.false_alarm is not None]
    if normals:
        w("Krizsiz bir koşuda her yeni alarm epizodu (GREEN → SARI/KIRMIZI) yanlış alarmdır; "
          "haftalık oran = alarm × 168 / simüle saat. NFR-10 kararı en uzun normal koşuya "
          "göre verilir (tek gün × 7 ölçeği gürültülüdür).")
        w("")
        w("| Koşu | Simüle saat | Yeni alarm | Tüm kötüleşmeler | Haftalığa ölçekli | Hedef "
          "| Sonuç | Limit bazında | Veri kalitesi bayrağı |")
        w("|---|---:|---:|---:|---:|---:|---|---|---:|")
        for n in normals:
            m = measures[n]
            fa = m.false_alarm
            assert fa is not None
            ok = fa.per_week <= config.false_alarm_target_per_week
            by = ", ".join(f"`{k}` = {v}" for k, v in fa.by_limit.items()) or "—"
            w(f"| {SCENARIO_TITLES.get(n, n)} | {_n(fa.simulated_hours, 1)} | {fa.alarms} | "
              f"{fa.escalations} | {_n(fa.per_week)} | ≤ "
              f"{_n(config.false_alarm_target_per_week, 0)} | {_yesno(ok)} | {by} | "
              f"{m.data_quality_alarms} |")
        w("")
        main = primary_normal(measures)
        if main is not None:
            fa = main.false_alarm
            assert fa is not None
            w(f"**NFR-10 kararı ({main.name}): {_n(fa.per_week)} yanlış alarm/hafta → "
              f"{_yesno(fa.per_week <= config.false_alarm_target_per_week)}.**")
            w("")
        w("Not: 6 Kasım 2022 (`normal.yaml`) tamamen sakin bir gün değildir (CZ'nin FTT "
          "satış duyurusu ~15:47 UTC); bu yüzden sakin hafta koşusu ayrıca yapıldı.")
    else:
        w("Normal senaryo koşturulmadı.")
    w("")

    # --- 4. Worst moments -------------------------------------------------------------
    w("## 4. En kötü an maruziyetleri")
    w("")
    w("| Senaryo | Maks. karşı taraf / özsermaye | Min. LCR | Maks. stres kaybı / özsermaye "
      "(ağırlıklı) | Maks. ağırlıksız stres / özsermaye | Min. özsermaye (TL) | Maks. ES / özsermaye |")
    w("|---|---|---|---|---|---|---|")
    for n, m in measures.items():
        wm = m.worst

        def cell(key: str, money: bool = False) -> str:
            e = wm[key]
            if e.value is None:
                return "—"
            v = _mn(e.value) if money else _n(e.value, 3)
            return f"{v} @ {_t(e.as_of)}"

        w(f"| {n} | {cell('cp_max_exposure_to_equity')} | {cell('lcr')} | "
          f"{cell('stress_loss_to_equity')} | {cell('stress_full_loss_to_equity')} | "
          f"{cell('house_equity_try', True)} | {cell('es_to_equity')} |")
    w("")
    for n in CRISES:
        if n in measures and measures[n].spec.collapse_time is not None:
            m = measures[n]
            ct = m.spec.collapse_time
            assert ct is not None
            s = m.result.series
            w(f"- {n} çöküş referansında ({_t(ct)}): stres/özsermaye "
              f"{_n(value_at(s, 'stress_loss_to_equity', ct), 3)}, LCR "
              f"{_n(value_at(s, 'lcr', ct), 3)}, karşı taraf/özsermaye "
              f"{_n(value_at(s, 'cp_max_exposure_to_equity', ct), 3)}, özsermaye "
              f"{_mn(value_at(s, 'house_equity_try', ct))} TL.")
    w("")

    # --- 5. VaR backtest --------------------------------------------------------------
    w("## 5. VaR backtest (FR-9.2)")
    w("")
    if var_result is not None:
        summ = var_result.summary()
        synthetic = var_result.source.startswith("synthetic")
        w(f"Kaynak: `{var_result.source}`"
          + (" (**sentetik**, arşiv erişilemedi)" if synthetic else
             " (gerçek Binance günlük kapanışları; TRY fiyatı = ASSET/USDT × USDT/TRY, "
             "00:00 UTC'de önceki günün kapanışı)")
          + ". Test dönemi "
          f"{var_result.start} – {var_result.end}, {var_result.lookback_days} günlük pencere, "
          f"%{_n(var_result.confidence * 100, 0)} güven, 1 gün ufuk. Pozisyon: seed ev net açık "
          "pozisyonu, sabit (" + ", ".join(
              f"{a} {Decimal(q).normalize():f}" for a, q in var_result.position.items()
          ) + "). Gerçekleşen P&L = hipotetik (statik portföy) ertesi gün değer değişimi.")
        w("")
        w("| Yöntem | Gözlem | Aşım | Beklenen | Kupiec LR | p-değeri | %95'te | Basel bölgesi "
          "(son 250) | Kriz günü aşımı |")
        w("|---|---:|---:|---:|---:|---:|---|---|---|")
        for meth in METHODS:
            s = summ[meth]
            k = s["kupiec"] or {}
            w(f"| `{meth}` | {s['n']} | {s['exceedances']} | {k.get('expected', '—')} | "
              f"{k.get('lr', '—')} | {k.get('p_value', '—')} | "
              f"{'ret' if k.get('reject_95') else 'kabul'} | {s['basel_zone']} "
              f"({s['basel_exceedances']}/{s['basel_window']}) | "
              f"{s['crisis_exceedances']}/{s['crisis_days']} |")
        w("")
        for meth in METHODS:
            days = summ[meth]["exceedance_days"]
            w(f"- `{meth}` aşım günleri: {', '.join(days) if days else 'yok'}")
        w("")
        w("Kriz pencereleri içinde (P&L günü pencerede; aşım / gün):")
        w("")
        w("| Pencere | Gün | " + " | ".join(f"`{m}`" for m in METHODS) + " | En kötü P&L (mn TL) "
          "| O günün VaR'ı (historical, mn TL) |")
        w("|---|---:|" + "---:|" * len(METHODS) + "---:|---:|")
        for n in VAR_WINDOWS:
            window = scenario_crisis_days([load_scenario(n)])
            obs = [o for o in var_result.observations
                   if (o.day + timedelta(days=1)) in window]
            if not obs:
                continue
            worst = min(obs, key=lambda o: o.pnl_try)
            cells = [str(sum(1 for o in obs if o.exceeded(m))) for m in METHODS]
            w(f"| {SCENARIO_TITLES.get(n, n)} | {len(obs)} | " + " | ".join(cells)
              + f" | {_n(worst.pnl_try / Decimal(1_000_000), 3)} ({worst.day}) | "
              f"{_n((worst.var_try.get('historical') or Decimal(0)) / Decimal(1_000_000), 3)} |")
        w("")
    else:
        w("VaR backtest koşturulmadı.")
        w("")

    # --- 6. Interpretation ------------------------------------------------------------
    w("## 6. Yorum")
    w("")
    for line in interpret(measures, var_result, config):
        w(f"- {line}")
    w("")

    # --- 7. Recommendations -----------------------------------------------------------
    w("## 7. Öneriler (eşikler DEĞİŞTİRİLMEDİ)")
    w("")
    w("Aşağıdakiler yalnızca öneridir; `config/limits.yaml` ve `config/stress_scenarios.yaml` "
      "bu backtest sırasında değiştirilmedi. Bir eşik değişikliği ayrı bir ADR/inceleme ve "
      "yeniden backtest gerektirir (eşiği sonuca göre ayarlamak örneklem içi aşırı uyumdur).")
    w("")
    for line in recommendations(measures, var_result, config):
        w(f"- {line}")
    w("")

    # --- 8. Limitations ---------------------------------------------------------------
    w("## 8. Sınırlamalar")
    w("")
    for line in limitations(results, var_result):
        w(f"- {line}")
    w("")

    # --- 9. Charts --------------------------------------------------------------------
    if charts:
        w("## 9. Grafikler")
        w("")
        w("Senaryo grafikleri: LCR, stres kaybı/özsermaye ve en büyük karşı taraf/özsermaye; "
          "kesikli çizgiler sarı/kırmızı eşikler, dikey renkli çizgiler o limitin kötüleşen "
          "geçişleri (alarm), siyah çizgi çöküş referansı, gri noktalı çizgi ikincil referans.")
        w("")
        for n, p in charts.items():
            rel = p.relative_to(out_path.parent) if p.is_relative_to(out_path.parent) else p
            w(f"![{n}]({rel.as_posix()})")
            w("")
    text = "\n".join(L).rstrip() + "\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    return text


def primary_normal(measures: Mapping[str, ScenarioMeasures]) -> ScenarioMeasures | None:
    """The longest no-crisis run (the NFR-10 verdict is based on it)."""
    normals = [m for m in measures.values() if m.false_alarm is not None]
    if not normals:
        return None
    return max(normals, key=lambda m: (m.false_alarm.simulated_hours, m.name))  # type: ignore[union-attr]


def noisy_limits(measures: Mapping[str, ScenarioMeasures]) -> dict[str, int]:
    """Limits that raised alarms on no-crisis runs (summed new alarm episodes)."""
    out: dict[str, int] = {}
    for m in measures.values():
        if m.false_alarm is not None:
            for lid, k in m.false_alarm.by_limit.items():
                out[lid] = out.get(lid, 0) + k
    return out


def _specific_line(m: ScenarioMeasures, target: Decimal) -> str:
    sy = m.specific_yellow
    if sy is None:
        return (f"{m.name}: krize özgü (stres / karşı taraf / likidite) hiçbir limit SARI'ya "
                "geçmedi.")
    lead = m.lead_specific_h
    ok = lead is not None and lead >= target
    txt = (f"{m.name}: krize özgü ilk sinyal `{sy.limit_id}` {_t(sy.as_of)} (değer "
           f"{_n(sy.value, 3)}), çöküş referansından {_h(lead)} önce "
           f"({'≥' if ok else '<'} {_n(target, 0)} sa)")
    if m.spec.secondary_time is not None:
        txt += f", ikincil referansa ({m.spec.secondary_label}) göre {_h(m.lead_specific_secondary_h)}"
    return txt + "."


def interpret(
    measures: Mapping[str, ScenarioMeasures],
    var_result: VarBacktestResult | None,
    config: BacktestConfig,
) -> Sequence[str]:
    out: list[str] = []
    target = config.lead_time_target_hours
    noisy = noisy_limits(measures)
    ftx = measures.get("ftx")
    if ftx is not None:
        r = ftx.result
        partial = r.epochs < r.full_scenario_epochs
        first_lids = [x.strip("`") for x in _first_limit(ftx.first, "YELLOW").split(", ")]
        out.append(
            f"**FTX başarı ölçütü (ilk SARI çöküşten ≥ {_n(target, 0)} sa önce), tanım gereği "
            f"(herhangi bir limit): {'GEÇTİ' if ftx.success else 'KALDI'}** — ilk SARI "
            f"{_fa(ftx.first_yellow)}, {_h(ftx.lead_yellow_h)} önce, limit "
            f"{_first_limit(ftx.first, 'YELLOW')}."
            + (" (Replay kısmi koşturuldu.)" if partial else "")
        )
        bad = [lid for lid in first_lids if lid in noisy]
        clock = {
            mm.first[lid]["YELLOW"].as_of.strftime("%H:%M")
            for mm in measures.values() for lid in bad
            if "YELLOW" in mm.first.get(lid, {})
        }
        if bad:
            out.append(
                "**Bu geçiş FTX'e özgü bir erken uyarı DEĞİLDİR:** ilk SARI'yı veren "
                + ", ".join(f"`{x}`" for x in bad)
                + " normal koşularda da alarm veriyor (toplam "
                + ", ".join(f"{noisy[x]}" for x in bad)
                + " yanlış alarm)."
                + (
                    (f" Tüm koşularda günün aynı saatinde ({next(iter(clock))}) tetiklenmesi, "
                     "nedenin fiyat değil" if len(clock) == 1 else " Nedeni fiyat değil")
                    + " `TrafficGenerator`'ın aynı seed'le ürettiği rastgele `house_trade` "
                    "dizisi olduğunu gösterir: ev envanteri yönsüz bir rastgele yürüyüşle "
                    "büyür (hedge/envanter geri çekme yok) ve brüt NOP/özsermaye seed'deki "
                    "0,74'ten 1,0 eşiğine ulaşır."
                    if "market_risk.nop_gross_to_equity" in bad else ""
                )
                + " Dürüst okuma krize özgü sinyale göredir."
            )
        out.append(
            "**FTX, krize özgü sinyalle: "
            + ("GEÇTİ" if ftx.success_specific else "KALDI") + "** — "
            + _specific_line(ftx, target)
        )
        if (ftx.lead_specific_secondary_h is not None and ftx.lead_specific_secondary_h < 0):
            out.append(
                "Ancak bu sinyal senaryodaki `offshore_ftx` dondurmasından (8 Kasım 00:00, "
                "senaryo girdisi) SONRA gelir: dondurma → kurtarma transferi 30 dk SLA'yı "
                "aşıp `OVERDUE` olur → `frozen` sinyali `ftx_counterparty_default` ağırlığını "
                "1'e çıkarır → bir sonraki saatlik stres koşusunda KIRMIZI. Yani öncülüğün "
                "kaynağı senaryonun dondurma zamanlamasıdır; bu zamanlama tarihle uyumludur "
                "(FTX çekimleri 8 Kasım'da fiilen durdu) ama sistem tarafından keşfedilmemiştir."
            )
    mo = measures.get("ftx_market_only")
    if mo is not None:
        out.append(
            "**Karşı-olgusal (dondurma senaryosu yok, yalnızca piyasa verisi):** "
            + _specific_line(mo, target)
            + " Bu koşuda karşı taraf/stres alarmı yalnızca FTT fiyatından (`token_drop`, "
            "referansın %30 / %60 altı) gelebilir; bu, sistemin FTX erken uyarısını gerçekten "
            "piyasadan keşfedip keşfetmediğinin testidir."
        )
    for n in ("luna", "usdc"):
        m = measures.get(n)
        if m is None:
            continue
        line = (f"{n}: ilk SARI {_fa(m.first_yellow)} ({_h(m.lead_yellow_h)} önce), limit "
                f"{_first_limit(m.first, 'YELLOW')}")
        lids = [x.strip("`") for x in _first_limit(m.first, "YELLOW").split(", ")]
        if any(x in noisy for x in lids):
            line += " (normal günlerde de tetiklenen limit → krize özgü değil)"
        out.append(line + ". " + _specific_line(m, target))
    pn = primary_normal(measures)
    for n, m in measures.items():
        if m.false_alarm is None:
            continue
        fa = m.false_alarm
        out.append(
            f"{n}: {_n(fa.simulated_hours, 0)} saatte {fa.alarms} yanlış alarm (haftalık ≈ "
            f"{_n(fa.per_week)}; hedef ≤ {_n(config.false_alarm_target_per_week, 0)})"
            + (" — NFR-10 kararı bu koşuya göre." if m is pn else ".")
        )
    if var_result is not None:
        summ = var_result.summary()
        for meth in METHODS:
            s = summ[meth]
            k = s["kupiec"] or {}
            out.append(
                f"VaR `{meth}`: {s['exceedances']} aşım / {s['n']} gün (beklenen "
                f"{k.get('expected')}), Kupiec LR = {k.get('lr')}, p = {k.get('p_value')} → "
                f"%95'te {'RED' if k.get('reject_95') else 'kabul'}; Basel (son "
                f"{s['basel_window']} gün) {s['basel_zone']}; kriz günlerinde "
                f"{s['crisis_exceedances']}/{s['crisis_days']} aşım."
            )
    out.append("Eşikler bu sonuçlara göre ayarlanmadı; tüm sayılar `config/limits.yaml` ve "
               "`config/stress_scenarios.yaml`'ın commit'lenmiş değerleriyle üretildi.")
    return out


def limitations(
    results: Mapping[str, ReplayResult], var_result: VarBacktestResult | None
) -> Sequence[str]:
    out = [
        "Bilanço `seed.yaml`'dan gelir ve fiyat seviyeleri seed'e yeniden bazlanır; müşteri "
        "trafiği `TrafficGenerator`'ın sentetik modelidir. Davranışsal şoklar (çekim "
        "çarpanları, `offshore_ftx` dondurması, banka transferi durması) senaryo YAML'larında "
        "**girdi** olarak zamanlanmıştır: dondurmaya bağlı alarmların zamanı kısmen "
        "senaryonun tasarımından gelir, piyasa verisinden keşfedilmez. Gerçek erken uyarı "
        "kanıtı, yalnızca piyasa fiyatından beslenen sinyallerdir (FTT `token_drop`, depeg, "
        "VaR/ES).",
        "Çöküş referansları gün başıdır (00:00 UTC); ölçülen öncülük süresi olayın gün içi "
        "saatine göre bir alt sınırdır.",
        "1 dakikalık kline satırı mumun açılış zamanıyla damgalanır ve kapanış fiyatını taşır; "
        "`CachedPriceSeries` epoch `t`'de `[t, t+1dk)` mumunun kapanışını kullanır (≤ 1 dk "
        "ileriye bakış; saatlik ölçekte ihmal edilebilir).",
        "Onay gerektiren aksiyonlar `PENDING_APPROVAL`'da kalır ve hiçbir şey icra edilmez; "
        "gerçekte bir hedge/transfer durdurma maruziyeti azaltırdı. Ölçülen \"en kötü an\" "
        "değerleri müdahalesiz senaryoya aittir.",
    ]
    if any(r.scenario == "luna" for r in results.values()):
        out.append("LUNAUSDT/USTUSDT Binance'te 13 Mayıs 2022 ~00:40 UTC'de işlemden "
                   "kaldırıldı; sonrası son fiyatla ileri-dolduruldu (bayatlık bayrağı "
                   "kaldırılmış fiyat için tetiklenmez).")
    if any(r.scenario == "usdc" for r in results.values()):
        out.append("USDCUSDT Binance spotta 2022-09 – 2023-03-11 14:00 UTC arasında listelenmemişti; "
                   "USDC depeg'inin dibi (~0,87, 11 Mart sabahı) bu boşluğa düşer ve replay'de "
                   "`SyntheticCrisisPriceSeries` eğrisiyle (dip 0,875) dolduruldu. USDC "
                   "senaryosundaki USDC fiyatları bu aralıkta gerçek değil, tarihî seviyeye "
                   "çapalanmış sentetiktir.")
    if var_result is not None:
        out.append(
            "VaR backtest statik seed ev pozisyonunu kullanır (hipotetik P&L; işlem/ücret yok). "
            "FTTUSDT günlük arşivi 2022-11-15'te biter (sonrası ileri taşındı → FTT P&L = 0) ve "
            "USDC listelenmediği günlerde 1,0000 USDT kabul edildi."
        )
    normal_runs = [r for r in results.values() if r.scenario.startswith("normal")]
    if normal_runs and max(r.simulated_hours for r in normal_runs) < 168:
        out.append("Yanlış alarm oranı bir haftadan kısa örneklemden ölçeklenmiştir.")
    return out


def recommendations(
    measures: Mapping[str, ScenarioMeasures],
    var_result: VarBacktestResult | None,
    config: BacktestConfig,
) -> Sequence[str]:
    return []
