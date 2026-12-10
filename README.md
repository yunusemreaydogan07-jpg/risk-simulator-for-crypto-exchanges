# DemoBorsa — Kripto Borsaları İçin Gerçek Zamanlı Finansal Risk Platformu

Hayali kripto borsası **DemoBorsa**'nın bireysel müşteri fraud'unu değil, kendi kurumsal finansal sağlığını (varlık-yükümlülük dengesi, likidite erişim hızı, karşı taraf yoğunlaşması ve net piyasa pozisyonu) gerçek zamanlı izleyen finansal risk ve bilanço simülatörüdür. Sistem, çift taraflı maruziyet defteri (`ledger/`) üzerinden limit ihlallerinde erken uyarı üretmek ve FTX, LUNA/UST ile USDC/SVB krizleri üzerinde geriye dönük test edilmek üzere tasarlanmıştır.

---

## Mevcut Durum

- **Hafta 1 tamamlandı:** RFC v0 ([docs/RFC.md](docs/RFC.md)), [ADR-0003](docs/decisions/0003-ledger-tutarlilik-ve-degerleme.md), başlangıç bilançosu ([seed.yaml](seed.yaml)), PostgreSQL çift taraflı muhasebe defteri (`ledger/`) ve 14 entegrasyon testi (`tests/test_ledger.py`) hazır.
- **Hafta 2 tamamlandı:** Ortak olay zarfı & Redis Streams katmanı (`events/`), Week 2 şema migrasyonu (`migrations/0002_week2_streaming.sql`), `ADR-0001` ([docs/decisions/0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md](docs/decisions/0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md)), bisect tabanlı gruplu `ledger-writer` (`ledger/mapper.py`, `ledger/writer.py`), çoklu borsa medyan/sapma korumalı `ingest/` servisi, `Varlık → USDT → TRY` Mark-to-Market değerleme katmanı (`valuation/`) ve toplam 67 entegrasyon testi (`tests/test_ledger.py`, `tests/test_ledger_writer.py`, `tests/test_ingest_mtm.py`, `tests/test_week2_e2e.py`) hazır.
- **Hafta 3 tamamlandı:** Normal gün ve kriz senaryoları (`config/scenarios/*.yaml`: `normal`, `ftx`, `luna`, `usdc`), `data.binance.vision` arşiv önbelleği + çevrimdışı sentetik kriz fiyat sağlayıcısı (`simulator/archive.py`), seed-deterministik trafik üreticisi (`simulator/generator.py`), hız ayarlı saat (`simulator/clock.py`), `ledger_committed` watermark geri basıncı (`simulator/backpressure.py`), akış içi `epoch_end`/`heartbeat` bariyerli `python -m simulator` CLI'ı ve toplam 99 geçen entegrasyon testi (`tests/test_simulator_generator.py`, `tests/test_simulator_runner.py`, `tests/test_week3_e2e.py` dahil) hazır.
- **Hafta 4 tamamlandı:** Piyasa riski (`risk/market.py`: coin bazında net açık pozisyon, %99 1 günlük tarihsel/parametrik/EWMA VaR, Expected Shortfall, EWMA volatilite; [ADR-0005](docs/decisions/0005-var-yontemi-ve-kripto-kalibrasyonu.md)), likidite riski (`risk/liquidity.py`: erişim katmanı ve TR mesai takvimine duyarlı kripto LCR, `OVERDUE` gecikmiş çekim ve karşı taraf dondurma, emir defteri ve sentetik derinlik üzerinden slippage; [ADR-0008](docs/decisions/0008-sentetik-likidite-ve-slippage.md)), epoch/saatlik metrikleri `metric_snapshots` + `metrics` akışına yazan streaming `risk-engine` (`python -m risk`, `migrations/0003_week4_risk_metrics.sql`; [ADR-0002](docs/decisions/0002-streaming-ve-periyodik-metrikler.md)) ve salt-okunur FastAPI (`python -m api`: `/health`, `/prices/latest`, `/metrics/latest`, `/metrics/{kind}`, `/risk/market`, `/risk/liquidity`, `/balance-sheet`) hazır; toplam 177 test geçiyor.
- **Hafta 5–8 devam ediyor:** Karşı taraf/stres risk modülleri ve limit motoru (Hafta 5–6), salt-okunur AI risk agent'ı (Hafta 7) ve canlı `Next.js` risk terminali (Hafta 8) yol haritasına göre geliştiriliyor.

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
# Risk motoru: prices + ledger_committed akışlarını tüketir, her epoch'ta valuation / net_open_position / lcr / slippage,
# simüle saat başında market_risk (VaR/ES/EWMA) hesaplar; metric_snapshots tablosunu (migration 0003) kendisi kurar
.venv/bin/python -m risk --run-id live

# Kriz replay'i için: saatlik örneklemeli VaR profili ve sentetik derinlikte kriz likidite çarpanı
.venv/bin/python -m risk --run-id ftx-replay --market-risk-profile replay --liquidity-multiplier 0.25

# Salt-okunur API (varsayılan http://127.0.0.1:8000; ör. /health, /risk/liquidity, /risk/market)
.venv/bin/python -m api --run-id live
```

> **Not:** `ledger.seed_loader` varsayılan olarak `DATABASE_URL=postgresql://risk:riskpass@localhost:5432/demoborsa_risk` bağlantısını kullanır; `pytest` test paketi ise ana veritabanına dokunmadan izole `demoborsa_risk_test` veritabanı üzerinde çalışır.

---

## Dokümantasyon

| Doküman | İçerik |
|---|---|
| [PROJE_OZETI.md](PROJE_OZETI.md) | Projenin kapsamı, bilanço mantığı, risk modülleri ve FTX replay hikâyesi |
| [PLAN.md](PLAN.md) | 8 haftalık uygulama yol haritası, teknik yığın, klasör yapısı ve başarı ölçütleri |
| [docs/RFC.md](docs/RFC.md) | RFC-0001 mimari tasarım dokümanı, Hafta 1 çekirdek kararları ve reddedilen alternatifler |
| [docs/SYSTEM_DESIGN.md](docs/SYSTEM_DESIGN.md) | Sistem mimarisi, Redis Streams sözleşmeleri, veri akışları, watermark determinizmi ve Hafta 2–7 şema genişlemesi |
| [docs/tasarim-sorulari.md](docs/tasarim-sorulari.md) | Hafta 2 öncesi mimari ve veri akışı kararlarının dizini (1–9 tamamı kapatıldı) |
| [docs/decisions/README.md](docs/decisions/README.md) | Mimari Karar Kayıtları (ADR) indeksi (`ADR-0003` kabul edildi; `0001–0008` yol haritası) |