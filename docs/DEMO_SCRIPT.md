# DemoBorsa — FTX Demo Rehberi, LinkedIn Taslağı ve CV Maddeleri

> Not: Backtest raporu (`backtest/results.md`) bilinçli olarak ertelenmiştir ([backtest/DURUM.md](../backtest/DURUM.md)). Demoda **hiçbir "X saat önce alarm verdi" veya VaR aşım sayısı iddiası yapılmaz**; gösterilen her şey canlı sistemin o anki çıktısıdır.

## 1. 3–4 Dakikalık Canlı FTX Demo Rehberi

### Hazırlık (demodan önce)

```bash
docker compose up -d postgres redis
.venv/bin/python scripts/run_demo.py --mode preload --scenario ftx --run-id demo-ftx --reset
.venv/bin/python -m api --run-id demo-ftx
cd dashboard && npm run dev        # http://localhost:3000
```

Tam canlı akış için alternatif: `docker compose --profile demo up --build` (simülatör dahil).

### Zamanlı Anlatım

| Zaman | Ekran | Söylenecek / Gösterilecek |
|---|---|---|
| **0:00–0:45** | Bilanço | **Bilanço gerçeği vs. tuzak.** Seed bilançoda 2,12 milyar TL varlık var; `assets:offshore_ftx` yalnızca **%9,08** pay tutuyor, naif %25 yoğunlaşma kuralında `GREEN` görünür. Oysa 192,50 mn TL'lik bu maruziyet 77,75 mn TL özsermayenin **2,48 katı**. Metrik bu yüzden özsermayeye oranlıdır. |
| **0:45–1:45** | Likidite / yoldaki transferler | **Yoldaki para ve `OVERDUE` (FR-1.4).** Para `in_transit` hesabına geçse bile risk sahibi `offshore_ftx` kalır (`COALESCE(counterparty_ref, code)`). `expected_by` aşıldığında transfer `OVERDUE` olur; o karşı taraf LCR'da sıfırlanır ve stres sinyali yükselir. İlk somut belirti: paranın gelmemesi. |
| **1:45–2:45** | Canlı akış + limit matrisi | **Gerçek zamanlı akış.** `GET /stream` (`XREAD → SSE`) ile `metrics` ve `breaches` sayfa yenilenmeden güncellenir (hedef `< 2 sn`, NFR-4). Limit matrisinde `RED_PENDING_APPROVAL` aksiyonunu aç: CRO onay modalı, **zorunlu gerekçe** (`POST /actions/{id}/decision`). Sistem hiçbir zaman kendi başına para hareketi yapmaz ([ADR-0004](decisions/0004-otomatik-aksiyon-ve-insan-onayi.md)). |
| **2:45–3:30** | AI risk notları | **Denetlenebilir AI ([ADR-0007](decisions/0007-ai-agent-yetki-siniri.md)).** *Neden → Etki → Öneri* notu; deterministik sayı doğrulama rozeti (`verification_passed`); agent'ın çağırdığı **4 salt-okunur araç**ın denetim listesi. Agent'ın yazma/onay aracı ve DB bağlantısı yoktur. (`AGENT_LLM=offline` ile anahtarsız şablon not, `anthropic` ile gerçek model notu.) |
| **3:30–4:00** | Kapanış | `docker compose up --build` ile tek komutta aynı yığın; ertelenen backtest raporu konusunda dürüst not. |

## 2. LinkedIn Gönderi Taslağı

### Türkçe

> Kripto borsalarının en büyük riski çoğu zaman müşteri değil, kendi bilançosu. FTX, LUNA ve USDC/SVB krizlerinden ilham alan **DemoBorsa** adlı bir gerçek zamanlı finansal risk platformu geliştirdim.
>
> Öne çıkanlar:
> • PostgreSQL'de çift taraflı, değişmez muhasebe defteri (`NUMERIC(36,18)`, varlık bazında `SUM = 0` değişmezi)
> • Redis Streams üzerinde olay güdümlü hat: fiyat, transfer, risk ve limit motorları
> • Basel esinli Kripto LCR, VaR / Expected Shortfall ve `ρ → 1` stres testleri
> • Karşı taraf yoğunlaşması: FTX benzeri bir lokasyon varlıkların %9'u kadar olsa da özsermayenin 2,48 katı; naif kural bunu göremez
> • İnsan onayı kapısı: yalnızca uyarılar otomatik, para hareketi içeren aksiyonlar insan kararı bekler
> • Salt-okunur Claude tabanlı risk agent'ı: nottaki her rakam araç çıktılarına karşı doğrulanır
> • Next.js + SSE ile canlı risk terminali, `docker compose up` ile tek komut kurulum
>
> Not: Kriz backtest raporu bilinçli olarak sonraya bırakıldı; kodu ve testleri hazır, sonuçları henüz yayınlamıyorum.
>
> #RiskManagement #Fintech #Python #PostgreSQL #Redis #NextJS

### English

> A crypto exchange's biggest risk is often its own balance sheet. Inspired by FTX, LUNA and USDC/SVB, I built **DemoBorsa**, a real-time financial risk platform.
>
> • Double-entry immutable ledger in PostgreSQL (`NUMERIC(36,18)`, per-asset `SUM = 0` invariant)
> • Event-driven pipeline on Redis Streams: ledger writer, risk engine, limit engine
> • Basel-style crypto LCR, VaR / Expected Shortfall and `ρ → 1` stress tests
> • Counterparty concentration relative to equity: an FTX-like venue held only ~9% of assets yet 2.48x the firm's equity, which a naive share rule misses
> • Human-in-the-loop: only warnings are automatic; any money-moving action needs human approval
> • Read-only Claude risk agent whose notes are checked number by number against tool outputs
> • Next.js SSE risk terminal; one-command `docker compose up`
>
> Note: the crisis backtest report is deliberately deferred; code and tests exist, results are not published yet.
>
> #RiskManagement #Fintech #Python #PostgreSQL #Redis #NextJS

## 3. Özgeçmiş (CV) Maddeleri

### Türkçe

- PostgreSQL üzerinde `NUMERIC(36,18)` hassasiyetli, değişmez, çift taraflı muhasebe defteri ve ayrı Mark-to-Market katmanı tasarladım; deferred constraint trigger ile varlık bazında sıfır toplam değişmezini zorunlu kıldım.
- Redis Streams ile tüketici gruplu, idempotent olay hattı (ledger-writer, risk-engine, limit-engine) kurdum; Kripto LCR, VaR/ES, karşı taraf yoğunlaşması ve `ρ → 1` stres motorlarını geliştirdim.
- İnsan onaylı limit/aksiyon durum makinesi (ADR-0004) ve salt-okunur 4 araçlı, sayıları deterministik doğrulayan Claude tabanlı risk agent'ı (ADR-0007) uyguladım.
- FastAPI SSE akışı, Next.js canlı risk terminali ve çok servisli `docker compose` paketlemesi ile uçtan uca teslim ettim; 8 ADR ve RFC v1.0 ile kararları belgeledim.

### English

- Designed an immutable double-entry ledger on PostgreSQL (`NUMERIC(36,18)`) with a separate mark-to-market layer, enforcing a per-asset zero-sum invariant via deferred constraint triggers.
- Built an idempotent Redis Streams pipeline with consumer groups (ledger writer, risk engine, limit engine) and implemented crypto LCR, VaR/ES, counterparty concentration and `ρ → 1` stress engines.
- Implemented a human-approved limit/action state machine (ADR-0004) and a read-only Claude risk agent with 4 tools and deterministic numeric verification (ADR-0007).
- Delivered end to end with a FastAPI SSE stream, a Next.js live risk terminal and multi-service `docker compose` packaging, documenting 8 ADRs and RFC v1.0.
