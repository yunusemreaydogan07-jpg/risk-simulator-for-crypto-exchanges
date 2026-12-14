# DemoBorsa — Kripto Borsaları İçin Gerçek Zamanlı Finansal Risk Platformu

Hayali kripto borsası **DemoBorsa**'nın bireysel müşteri fraud'unu değil, kendi kurumsal finansal sağlığını (varlık-yükümlülük dengesi, likidite erişim hızı, karşı taraf yoğunlaşması ve net piyasa pozisyonu) gerçek zamanlı izleyen finansal risk ve bilanço simülatörüdür. Sistem, çift taraflı maruziyet defteri (`ledger/`) üzerinden limit ihlallerinde erken uyarı üretmek ve FTX, LUNA/UST ile USDC/SVB krizleri üzerinde geriye dönük test edilmek üzere tasarlanmıştır.

![Mimari](docs/diagrams/mimari.svg)

---

## Mevcut Durum (Hafta 1–8)

- **Hafta 1 tamamlandı:** RFC v0 ([docs/RFC.md](docs/RFC.md)), [ADR-0003](docs/decisions/0003-ledger-tutarlilik-ve-degerleme.md), başlangıç bilançosu ([seed.yaml](seed.yaml)), PostgreSQL çift taraflı muhasebe defteri (`ledger/`) ve 14 entegrasyon testi (`tests/test_ledger.py`) hazır.
- **Hafta 2 tamamlandı:** Ortak olay zarfı & Redis Streams katmanı (`events/`), Week 2 şema migrasyonu (`migrations/0002_week2_streaming.sql`), `ADR-0001` ([docs/decisions/0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md](docs/decisions/0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md)), bisect tabanlı gruplu `ledger-writer` (`ledger/mapper.py`, `ledger/writer.py`), çoklu borsa medyan/sapma korumalı `ingest/` servisi, `Varlık → USDT → TRY` Mark-to-Market değerleme katmanı (`valuation/`) ve toplam 67 entegrasyon testi (`tests/test_ledger.py`, `tests/test_ledger_writer.py`, `tests/test_ingest_mtm.py`, `tests/test_week2_e2e.py`) hazır.
- **Hafta 3 tamamlandı:** Normal gün ve kriz senaryoları (`config/scenarios/*.yaml`: `normal`, `ftx`, `luna`, `usdc`), `data.binance.vision` arşiv önbelleği + çevrimdışı sentetik kriz fiyat sağlayıcısı (`simulator/archive.py`), seed-deterministik trafik üreticisi (`simulator/generator.py`), hız ayarlı saat (`simulator/clock.py`), `ledger_committed` watermark geri basıncı (`simulator/backpressure.py`), akış içi `epoch_end`/`heartbeat` bariyerli `python -m simulator` CLI'ı ve toplam 99 geçen entegrasyon testi (`tests/test_simulator_generator.py`, `tests/test_simulator_runner.py`, `tests/test_week3_e2e.py` dahil) hazır.
- **Hafta 4 tamamlandı:** Piyasa riski (`risk/market.py`: coin bazında net açık pozisyon, %99 1 günlük tarihsel/parametrik/EWMA VaR, Expected Shortfall, EWMA volatilite; [ADR-0005](docs/decisions/0005-var-yontemi-ve-kripto-kalibrasyonu.md)), likidite riski (`risk/liquidity.py`: erişim katmanı ve TR mesai takvimine duyarlı kripto LCR, `OVERDUE` gecikmiş çekim ve karşı taraf dondurma, emir defteri ve sentetik derinlik üzerinden slippage; [ADR-0008](docs/decisions/0008-sentetik-likidite-ve-slippage.md)), epoch/saatlik metrikleri `metric_snapshots` + `metrics` akışına yazan streaming `risk-engine` (`python -m risk`, `migrations/0003_week4_risk_metrics.sql`; [ADR-0002](docs/decisions/0002-streaming-ve-periyodik-metrikler.md)) ve salt-okunur FastAPI (`python -m api`: `/health`, `/prices/latest`, `/metrics/latest`, `/metrics/{kind}`, `/risk/market`, `/risk/liquidity`, `/balance-sheet`) hazır; toplam 177 test geçiyor.
- **Hafta 5 tamamlandı:** Karşı taraf maruziyeti ve yoğunlaşma (`risk/counterparty.py`: `COALESCE(counterparty_ref, code)` gruplaması, yoldaki varlıkların risk sahibine atfı, kategori kırılımı, en büyük pay, maruziyet/özsermaye — seed'de FTX 2,48×, HHI), YAML limit tanımları (`config/limits.yaml`: yeşil/sarı/kırmızı eşikler, sorumlu kişi, aksiyon şablonları, histerezis), `metrics` + `approvals` akışlarını tüketip `limit_breaches`/`action_requests` yazan ve `breaches` akışına yayınlayan `limit-engine` (`python -m limits`, `migrations/0004_week5_limits.sql`) ile insan onaylı aksiyon akışı (`/limits`, `/breaches`, `/actions`, `/actions/{id}`, `POST /actions/{id}/decision`; [ADR-0004](docs/decisions/0004-otomatik-aksiyon-ve-insan-onayi.md)) hazır.
- **Hafta 6 tamamlandı (stres motoru); backtest raporu ertelendi:** Stres motoru (`risk/stress.py`; fiyat şoku, depeg, karşı taraf temerrüdü, banka tatili, `ρ → 1`; saatlik `stress` metriği, `stress.worst_loss_to_equity` limiti ve what-if listeleme; [ADR-0006](docs/decisions/0006-stres-altinda-korelasyon.md)) hazır; toplam 237 test geçiyor. Kriz replay ölçümü ve VaR backtest'i (`backtest/`) **yarım bırakıldı, ertelendi**: kod ve testleri hazır, `results.md` ve grafikler henüz üretilmedi; durum için [backtest/DURUM.md](backtest/DURUM.md).
- **Hafta 7 tamamlandı (kod):** Claude tabanlı salt-okunur AI risk agent'ı (`agent/`; [ADR-0007](docs/decisions/0007-ai-agent-yetki-siniri.md)). Kırmızı ihlalde *Neden → Etki → Öneri* notu yazan `agent-runner` (`python -m agent`) yalnızca dört salt-okunur araç kullanır (`get_exposure`, `get_limit_breach`, `get_price_history`, `get_news`) ve nottaki her rakamı araç çıktılarına karşı doğrular (`agent/verify.py`). Haftalık tek sayfalık yönetim kurulu raporu (`python -m agent.board_report`) rakamları sistemden, yorumu AI'dan alır. Haberlere dayalı stres senaryosu önerisi (`python -m agent.scenario_suggest`) `config/stress_scenarios.yaml` şemasıyla doğrulanır ama uygulanmaz. Elle derlenmiş, look-ahead'siz haber listesi `config/news/` altındadır; notlar `agent_notes` tablosuna yazılır (`migrations/0005_week7_agent_notes.sql`). Toplam 330 test geçiyor (testler sahte LLM ile, ağsız). FTX replay'inde gerçek model notlarının üretimi API anahtarı gerektirir.
- **Hafta 8 tamamlandı:** `GET /stream` (Redis `XREAD` → SSE, `Last-Event-ID` ve PostgreSQL anlık görüntü yedeği), `/risk/counterparty`, `/risk/stress`, `/transfers/in-transit` uçları ve `Next.js` canlı risk terminali (`dashboard/`: bilanço, MTM, Kripto LCR ve `OVERDUE` yoldaki transferler, VaR/ES, stres, limit matrisi + insan onayı modalı, AI notları ve araç çağrısı denetim izi), `docker compose up --build` ile tek komut paketleme, `scripts/run_demo.py` hızlı FTX demosu, RFC v1.0 ([docs/RFC.md](docs/RFC.md)) ve demo rehberi ([docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md)).

> **Dürüst not (Backtest):** Hafta 6 backtest paketinin kodu ve 15 testi hazırdır; ancak çok senaryolu kriz raporu `backtest/results.md` ve grafikler bilinçli olarak ertelenmiştir, üretilmemiştir. Bu yüzden "FTX'te çöküşten ≥ 24 saat önce `YELLOW`" ve VaR backtest ölçütleri henüz ölçülüp raporlanmış değildir. Ayrıntı: [backtest/DURUM.md](backtest/DURUM.md).

---

## Tek Komutla Çalıştırma (Docker Compose)

```bash
# Tüm yığın: postgres, redis, bootstrap (migrasyonlar), api, ledger-writer, risk-engine,
# limit-engine, agent-runner ve dashboard -> http://localhost:3000 (API: http://localhost:8000)
docker compose up --build

# FTX kriz simülatörü dahil tam canlı demo (simulator-ftx, profil: demo)
docker compose --profile demo up --build
```

Ayarlanabilir ortam değişkenleri: `RUN_ID` (varsayılan `live`), `AGENT_LLM` (`offline` | `anthropic`, varsayılan `offline`), `ANTHROPIC_API_KEY`, `AGENT_INTERNAL_TOKEN`, `MARKET_RISK_PROFILE`, `LIQUIDITY_MULTIPLIER`, `DEMO_SCENARIO`, `SIM_SPEED`, `CORS_ORIGINS`.

## Yerel Geliştirme ve Hızlı FTX Demo (`scripts/run_demo.py`)

```bash
docker compose up -d postgres redis
uv venv .venv && uv pip install --python .venv/bin/python -e ".[dev]"

# FTX senaryosunu önceden yükle (preload), sonra API ve dashboard'u başlat
.venv/bin/python scripts/run_demo.py --mode preload --scenario ftx --run-id demo-ftx --reset
.venv/bin/python -m api --run-id demo-ftx
cd dashboard && npm install && npm run dev      # http://localhost:3000
```

Adım adım 3–4 dakikalık demo akışı ve LinkedIn/CV metinleri: [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md).

## API Uç Noktaları Özeti

| Uç nokta | Açıklama |
|---|---|
| `GET /health` | Sağlık ve akış/tüketici grubu gözlemlenebilirliği |
| `GET /stream` | Canlı SSE akışı (`metrics`, `breaches`; `Last-Event-ID` desteği) |
| `GET /balance-sheet` | Lokasyon × varlık bilançosu ve MTM değerleme |
| `GET /prices/latest` | Güncel medyan fiyatlar |
| `GET /risk/market` · `/risk/liquidity` | Net pozisyon, VaR/ES · Kripto LCR, slippage |
| `GET /risk/counterparty` · `/risk/stress` | Karşı taraf yoğunlaşma (maruziyet/özsermaye, HHI) · stres senaryoları |
| `GET /transfers/in-transit` | Yoldaki transferler ve `OVERDUE` durumu |
| `GET /limits` · `/breaches` · `/actions` | Limit durumları, ihlal geçmişi, aksiyonlar |
| `POST /actions/{id}/decision` | İnsan onay/ret kararı (gerekçe zorunlu; para hareketi yapmaz) |
| `GET /notes` · `/notes/{id}` | AI risk notları ve haftalık rapor |
| `GET /agent/tools/*` | Agent'ın dört salt-okunur aracı (`exposure`, `limit_breach`, `price_history`, `news`) |
| `POST /internal/notes` | Yalnızca agent kodunun not kaydı (LLM'e araç olarak verilmez) |

---

## Hızlı Başlangıç (Hafta 1)

PostgreSQL ve Redis altyapısını ayağa kaldırıp başlangıç bilançosunu yüklemek ve entegrasyon testlerini çalıştırmak için:

```bash
# 1. PostgreSQL ve Redis servislerini başlat
docker compose up -d

# 2. Sanal ortamı oluştur ve bağımlılıkları kur
uv venv .venv && uv pip install --python .venv/bin/python -e ".[dev]"

# 3. Başlangıç bilançosunu (seed.yaml) idempotent olarak yükle
.venv/bin/python -m ledger.seed_loader

# 4. Çift taraflı defter entegrasyon testlerini çalıştır (14 test)
.venv/bin/pytest -v
```

### Risk motoru ve API (Hafta 4)

```bash
# Risk motoru: prices + ledger_committed akışlarını tüketir, her epoch'ta valuation / net_open_position / lcr / slippage / counterparty,
# simüle saat başında market_risk (VaR/ES/EWMA) ve stress hesaplar; metric_snapshots tablosunu (migration 0003) kendisi kurar
.venv/bin/python -m risk --run-id live

# Kriz replay'i için: saatlik örneklemeli VaR profili ve sentetik derinlikte kriz likidite çarpanı
.venv/bin/python -m risk --run-id ftx-replay --market-risk-profile replay --liquidity-multiplier 0.25

# API (varsayılan http://127.0.0.1:8000; ör. /health, /risk/liquidity, /risk/market)
.venv/bin/python -m api --run-id live
```

### Limit motoru ve insan onayı (Hafta 5)

```bash
# limit-engine: metrics + approvals akışlarını cg:limits altında tüketir, config/limits.yaml eşiklerini
# as_of sırasıyla değerlendirir; renk değişiminde limit_breaches/action_requests (migration 0004) yazar
# ve breaches akışına yayınlar. Yalnızca uyarılar otomatiktir; diğer aksiyonlar insan onayı bekler.
.venv/bin/python -m limits --run-id live

# Limit durumları, ihlal geçmişi ve aksiyonlar (salt-okunur)
curl http://127.0.0.1:8000/limits
curl "http://127.0.0.1:8000/breaches?limit=20"
curl "http://127.0.0.1:8000/actions?status=PENDING_APPROVAL"
curl http://127.0.0.1:8000/actions/1

# Tek yazma yolu: onay/ret (gerekçe zorunlu; yalnızca karar alanları yazılır, para hareketi yapılmaz)
curl -X POST http://127.0.0.1:8000/actions/1/decision \
  -H 'Content-Type: application/json' \
  -d '{"decision": "approve", "decided_by": "cro", "reason": "FTX çekimleri gecikti"}'
```

### AI risk agent'ı (Hafta 7)

```bash
# Kimlik bilgisi: `ant auth login` (tarayıcıyla giriş) ya da ANTHROPIC_API_KEY ortam değişkeni.
# Varsayılan model claude-opus-5-5 (AGENT_MODEL / AGENT_EFFORT ile değiştirilebilir).
# api'de AGENT_INTERNAL_TOKEN tanımlıysa agent süreçleri aynı değeri kullanmalıdır.
export AGENT_INTERNAL_TOKEN=yerel-gizli-deger
.venv/bin/python -m api --run-id live                      # agent araç uçları + not uçları

# agent-runner: breaches akışını cg:agent altında tüketir, kırmızı ihlalde doğrulanmış not yazar
.venv/bin/python -m agent --run-id live --api-url http://127.0.0.1:8000
.venv/bin/python -m agent --run-id ftx-replay --llm offline   # replay / anahtarsız şablon not

# Haftalık yönetim kurulu raporu (FR-7.3) ve haberlere göre senaryo önerisi (FR-7.4)
.venv/bin/python -m agent.board_report --week-ending 2022-11-12T00:00:00+00:00
.venv/bin/python -m agent.scenario_suggest --as-of 2022-11-08T13:00:00+00:00 --dry-run

# Agent'ın salt-okunur araç uçları ve kaydedilen notlar
curl "http://127.0.0.1:8000/agent/tools/news?as_of=2022-11-08T13:00:00%2B00:00&window_hours=72"
curl "http://127.0.0.1:8000/notes?kind=board_report"
curl http://127.0.0.1:8000/notes/1
```

Agent hiçbir aksiyonu uygulamaz ya da onaylamaz. Notları model değil agent kodu `POST /internal/notes` ile kaydeder; senaryo önerileri `config/stress_scenarios.yaml`'a yazılmaz.

> **Not:** `ledger.seed_loader` varsayılan olarak `DATABASE_URL=postgresql://risk:riskpass@localhost:5432/demoborsa_risk` bağlantısını kullanır; `pytest` test paketi ise ana veritabanına dokunmadan izole `demoborsa_risk_test` veritabanı üzerinde çalışır.

---

## Dokümantasyon

| Doküman | İçerik |
|---|---|
| [PROJE_OZETI.md](PROJE_OZETI.md) | Projenin kapsamı, bilanço mantığı, risk modülleri ve FTX replay hikâyesi |
| [PLAN.md](PLAN.md) | 8 haftalık uygulama yol haritası, teknik yığın, klasör yapısı ve başarı ölçütleri |
| [docs/RFC.md](docs/RFC.md) | RFC-0001 v1.0 (Final): Hafta 1 çekirdek kararları, reddedilen alternatifler, ADR özeti ve Hafta 8 gerçekleme/ertelenenler |
| [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | 3–4 dakikalık FTX demo rehberi, LinkedIn gönderi taslağı ve CV maddeleri |
| [backtest/DURUM.md](backtest/DURUM.md) | Hafta 6 backtest durumu: kod ve 15 test hazır, `results.md`/grafikler ertelendi |
| [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md) | Sistem mimarisi, Redis Streams sözleşmeleri, veri akışları, watermark determinizmi ve Hafta 2–7 şema genişlemesi |
| [docs/tasarim-sorulari.md](docs/tasarim-sorulari.md) | Hafta 2 öncesi mimari ve veri akışı kararlarının dizini (1–9 tamamı kapatıldı) |
| [docs/decisions/README.md](docs/decisions/README.md) | Mimari Karar Kayıtları (ADR) indeksi (`0001–0008` kabul edildi) |

## Klasör Yapısı

`ledger/` · `events/` · `ingest/` · `valuation/` · `simulator/` · `risk/` · `limits/` · `agent/` · `api/` · `backtest/` · `dashboard/` · `config/` · `migrations/` · `scripts/` · `docs/` · `tests/`. Konteyner imajları: kök `Dockerfile` (Python 3.12) ve `dashboard/Dockerfile` (Next.js standalone).