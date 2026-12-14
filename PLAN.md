# Uygulama Planı: Gerçek Zamanlı Finansal Risk Platformu

> Süre: ~8 hafta (haftada 10-15 saat). Her hafta sonunda çalışan bir şey ve bir commit olsun.
> Kural: Kodu agent'lara yazdırabilirsin, ama her modülün **mantığını ve kararlarını** RFC'ye kendin yaz.

---

## 0. Kapsam ve varsayımlar

**Hayali borsa: "DemoBorsa"**
- Kullanıcı varlıkları: ~2 milyar TL karşılığı (BTC, ETH, USDT, USDC, SOL, birkaç küçük coin + TL)
- Varlıkların durduğu yerler: sıcak cüzdan, soğuk cüzdan, 2 Türk bankası, 1 saklama kuruluşu, 2 market maker, 1 yurt dışı borsa hesabı (FTX benzeri)
- Borsanın kendi pozisyonu: market making'den kalan küçük net açık pozisyonlar

**Kapsam dışı (bilerek):** gerçek kullanıcı hesabı, fraud, KYC, gerçek para hareketi, kimlik doğrulama.

---

## 1. Teknoloji

| Katman | Seçim | Neden |
|---|---|---|
| Dil | Python 3.12 | Finans + veri ekosistemi |
| API | FastAPI | Basit, hızlı, otomatik dokümantasyon |
| Veritabanı | PostgreSQL | Ledger için işlem güvenliği (ACID) |
| Olay akışı | Redis Streams | Kafka'dan basit, yeterli |
| Analiz | pandas, numpy, scipy | VaR, ES, stres |
| Dashboard | Next.js (TypeScript) | < 2 sn canlı veri akışı (SSE/WebSocket), kurumsal risk terminali arayüzü ve güçlü demo görselliği |
| AI | Claude API (tool use) | Agent ve rapor |
| Paketleme | Docker Compose | Tek komutla ayağa kalkar |
| Test | pytest | Özellikle ledger için şart |

**Veri kaynakları**
- Fiyat ve mum verisi: Binance açık API + `data.binance.vision` (geçmiş günlük/dakikalık veri, ücretsiz)
- Anlık emir defteri: Binance / OKX açık `depth` endpoint'i
- Geçmiş emir defteri ücretli (ör. Tardis.dev) → krizlerde likiditeyi **simülatörle modelle**, bunu RFC'de açıkça yaz.
- Kriz dönemleri: LUNA/UST (7-13 Mayıs 2022), FTX (6-11 Kasım 2022), USDC depeg (10-13 Mart 2023)
- Arşiv ve delist verisi: Kriz sonrası delist edilen pariteler (`FTTUSDT`, eski `LUNAUSDT`, `USTUSDT`/`USTBUSD`) için ilgili tarih aralıklarındaki `data.binance.vision` arşiv dosyaları indirilip yerel önbellekte (`parquet`/`csv`) saklanır.

---

## 2. Klasör yapısı

```
risk-platform/
├── docs/
│   ├── RFC.md              # tasarım dokümanı (en önemli dosya)
│   └── decisions/          # her önemli karar için kısa not (ADR)
├── ledger/                 # çift taraflı kayıt defteri
├── ingest/                 # fiyat ve emir defteri çekiciler
├── simulator/              # sahte trafik + kriz senaryoları
├── risk/
│   ├── market.py           # net pozisyon, VaR, ES
│   ├── liquidity.py        # çekim karşılama, slippage
│   ├── counterparty.py     # karşı taraf + yoğunlaşma
│   └── stress.py           # senaryo motoru + yeni ürün/listeleme etki simülasyonu
├── limits/                 # limit tanımları + aksiyon motoru
├── agent/                  # AI risk agent'ı + rapor üretici
├── api/                    # FastAPI
├── dashboard/              # Next.js (canlı risk terminali)
├── backtest/               # kriz replay + sonuç analizi
└── docker-compose.yml
```

---

## 3. Haftalık plan

### Hafta 1 — RFC v0 ve veri modeli
- [x] RFC iskeleti: problem, hedefler, kapsam dışı, mimari, açık sorular
- [x] DemoBorsa'nın bilançosunu tanımla (varlıklar, yükümlülükler, karşı taraflar) → `seed.yaml`
- [x] Ledger veri modeli: `accounts`, `journal_entries`, `postings` tabloları
- [x] Kural: `postings` tutarları orijinal varlık biriminde (`BTC`, `USDT`, `TRY` vb.) tutulur ve her `journal_entry` kendi varlık cinsinden sıfıra toplanır (`SUM(amount) = 0`) → test yaz
- **Çıktı:** Postgres'te çalışan ledger + 10 test

### Hafta 2 — Olay akışı ve fiyat servisi
- [x] Redis Streams kurulumu: `prices`, `transfers`, `trades` akışları
- [x] Binance'ten anlık fiyat ve emir defteri çekici
- [x] **Fiyat kaynağı kararı:** birden fazla borsanın medyanı + sapma kontrolü → ADR yaz
- [x] Ledger'ı akıştan güncelleyen consumer
- [x] **Değerleme (mark-to-market) katmanı:** muhasebe kayıtlarını bozmadan, anlık varlık fiyatları ve `USDT/TRY` kuru üzerinden bakiyelerin TL karşılığını hesaplayan katman
- **Çıktı:** fiyat değiştikçe değerleme katmanındaki TL karşılıkları anlık güncelleniyor (ledger'daki orijinal varlık kayıtları değişmez kalıyor)

### Hafta 3 — Simülatör
- [x] Normal gün simülatörü: rastgele yatırma/çekme, alım-satım
- [x] Kriz senaryoları: geçmiş fiyatları yeniden oynat + davranış ekle (ör. FTX'te çekim talebi 5 katına çıkar, karşı taraf hesabı dondurulur)
- [x] Hız ayarı: 1 gün = 1 dakika gibi
- **Çıktı:** `python -m simulator --scenario ftx` çalışıyor

### Hafta 4 — Piyasa ve likidite riski
- [x] Net açık pozisyon (coin bazında)
- [x] Tarihsel ve parametrik VaR (%99, 1 gün), Expected Shortfall
- [x] EWMA volatilite (kriz anında hızlı tepki için)
- [x] Likidite: emir defterinden slippage ("X tutarı satarsam fiyat ne kadar kayar?")
- [x] **Kripto LCR:** 24 saat içinde ulaşılabilir likit varlık / stres altında beklenen çekim
- [x] Hangi metrik anlık, hangisi saatlik → ADR
- **Çıktı:** her metriğin değeri API'den okunuyor

### Hafta 5 — Karşı taraf, yoğunlaşma, limitler
- [x] Karşı taraf maruziyeti: banka, saklama, market maker, yurt dışı borsa
- [x] Yoğunlaşma: en büyük karşı tarafın payı, HHI endeksi
- [x] Limit tanımları (YAML): yeşil / sarı / kırmızı eşikler, sorumlu kişi, aksiyon
- [x] Aksiyon motoru: uyarı, hedge önerisi, çekim yavaşlatma, **insan onayı gerektiren** aksiyonlar
- [x] Otomatik mi, insan mı → ADR
- **Çıktı:** limit aşımı olay olarak kaydediliyor ve aksiyon tetikleniyor

### Hafta 6 — Stres motoru ve backtest
- [x] Senaryo formatı: fiyat şokları, depeg, karşı taraf iflası, banka transfer durması
- [x] Senaryoları her saat mevcut bilanço üzerinde çalıştır
- [ ] Kriz replay: LUNA, FTX, USDC
- [ ] Ölç: ilk alarm ne zaman, kaç saat önce, kaç yanlış alarm, en kötü anda maruziyet
- [ ] VaR backtest: aşım sayısı beklenenle uyumlu mu?
- [x] Yeni ürün / coin listeleme simülasyonu (what-if): yeni eklenecek bir varlığın bilançoya, yoğunlaşmaya ve likiditeye marjinal etkisini stres motoru üzerinde simüle et
- **Çıktı:** `backtest/results.md` + grafikler

### Hafta 7 — AI katmanı
- [x] Agent'ın araçları: `get_exposure`, `get_limit_breach`, `get_price_history`, `get_news` (haber için basit kaynak veya elle hazırlanmış olay listesi)
- [x] Limit aşımında: neden → etki → öneri formatında risk notu
- [x] Haftalık yönetim kurulu raporu (tek sayfa, rakamlar sistemden, yorum AI'dan)
- [x] Senaryo önerisi: "Şu habere göre şu senaryo eklenmeli"
- [x] Güvenlik: agent **aksiyon almaz**, sadece önerir → ADR
- **Çıktı:** FTX replay sırasında agent'ın yazdığı gerçek notlar

### Hafta 8 — Dashboard, RFC final, demo
- [x] Dashboard: bilanço, metrikler, limit durumu, alarm akışı, agent notları
- [x] RFC'nin son hali (reddedilen alternatifler dahil)
- [x] README: tek komutla çalıştırma
- [ ] 3-4 dakikalık demo videosu: FTX replay (demo rehberi ve çalıştırıcı hazır: `docs/DEMO_SCRIPT.md`, `scripts/run_demo.py`; video kaydı kullanıcıya bırakıldı)
- [x] LinkedIn / CV için kısa açıklama
- **Çıktı:** GitHub reposu + demo rehberi + RFC (video kaydı hariç)

---

## 4. Yazman gereken tasarım kararları (ADR listesi)
1. Fiyat kaynağı ve manipülasyon koruması
2. Gerçek zamanlı ve periyodik metriklerin ayrımı
3. Ledger'da tutarlılık ve çoklu varlık değerlemesi: idempotency + orijinal varlık kaydı ile anlık TL (mark-to-market) değerleme katmanının ayrımı
4. Limit aşımında otomatik aksiyon ve insan onayı sınırı
5. VaR yöntemi seçimi (tarihsel / parametrik / EWMA) ve kriptoda neden
6. Stres altında korelasyon varsayımı
7. AI agent'ın yetki sınırı (öneri ve aksiyon)
8. Geçmiş emir defteri olmadan likiditeyi nasıl modellediğin

---

## 5. Başarı ölçütleri
- FTX replay'de, karşı taraf çökmeden **en az 24 saat önce** sarı alarm
- Normal günlerde yanlış alarm oranı düşük (haftada birkaç taneden az)
- VaR backtest'inde aşım sayısı %99 için beklenen aralıkta
- Fiyat değişiminden dashboard'a yansıma < 2 saniye
- Ledger testlerinin hepsi geçiyor, toplam her an sıfır

---

## 6. Paralel öğrenme listesi
- Hafta 1-2: double-entry muhasebe mantığı, PostgreSQL temelleri, SQL join / window functions
- Hafta 3-4: VaR, ES, EWMA; emir defteri ve slippage
- Hafta 5-6: Basel likidite (LCR) mantığı, karşı taraf riski, HHI; FTX ve SVB vaka analizleri
- Hafta 7: Claude API tool use, agent tasarımı

---

## 7. Riskler ve önlemler
| Risk | Önlem |
|---|---|
| Kapsam büyür, proje bitmez | Hafta 6 sonunda çalışan bir backtest yoksa AI katmanını küçült |
| Geçmiş likidite verisi yok | Simülatörle modelle, RFC'de varsayımı açıkça yaz |
| Kodu anlamadan ilerlemek | Her hafta sonunda modülü 2 dakikada sesli anlatabiliyor musun, test et |
| Agent saçmalar | Rakamları sadece sistemden alsın, yorum ile rakamı ayır |
