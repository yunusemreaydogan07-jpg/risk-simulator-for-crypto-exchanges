# RFC-0001: DemoBorsa Gerçek Zamanlı Finansal Risk ve Bilanço İzleme Platformu

| Alan | Değer |
|---|---|
| **Durum** | Final (v1.0) — Hafta 1–8 Platformu Tamamlandı (Backtest raporu bilinçli ertelenmiş durumda) |
| **Hedef Kurum (Referans)** | DemoBorsa (Simüle Edilmiş Kripto Varlık Platformu) |
| **Kapsam** | 8 Haftalık Uygulama Yol Haritası (`ledger/`, `ingest/`, `simulator/`, `risk/`, `limits/`, `agent/`, `api/`, `dashboard/`, `backtest/`) |
| **Referans Seed** | [seed.yaml](../seed.yaml) (`genesis-demoborsa-seed-v1`, `2022-11-06T00:00:00+00:00`) |
| **İlgili ADR'ler** | [ADR İndeksi](decisions/README.md) · Kabul edilenler: ADR-0001, 0002, 0003, 0004, 0005, 0006, 0007, 0008 · Dağıtım: `docker compose up --build` |

> **Özet:** Bu doküman, hayali bir kripto borsası olan **DemoBorsa**'nın bireysel müşteri fraud'unu değil, **kendi kurumsal finansal sağlığını** (varlık-yükümlülük dengesi, likidite erişim hızı, karşı taraf yoğunlaşması, net piyasa pozisyonu) gerçek zamanlı izleyen, limit ihlallerinde erken uyarı üreten ve FTX, LUNA/UST ile USDC/SVB krizleri üzerinde geriye dönük test edilebilen risk platformunun mimari tasarımını tanımlar.

---

## 1. Problem ve Motivasyon

Kripto varlık borsaları, geleneksel finansal aracılar gibi müşteri varlıklarını emanet olarak tutar ve anlık çekim taleplerini karşılamakla yükümlüdür; ancak 2022–2023 döneminde yaşanan üç büyük kriz, borsalarda ve saklama zincirlerinde **gerçek zamanlı bilanço körlüğünün** yıkıcı sonuçlarını ortaya koymuştur:

1. **FTX Çöküşü (6–11 Kasım 2022):** Müşteri yükümlülüklerini karşılaması gereken varlıkların tek bir ilişkili karşı tarafta (Alameda) yoğunlaşması, teminat kalitesinin borsanın kendi ihraç ettiği düşük likiditeli token (`FTT`) ağırlıklı olması ve güven kaybıyla eşzamanlı gelen çekim dalgasının anlık likiditeyi tüketmesi. Çift taraflı ve denetlenebilir bir maruziyet defteri bulunmadığı için yönetim ve risk ekipleri gerçek açığı ancak iflas anında görebilmiştir.
2. **LUNA / UST Çöküşü (7–13 Mayıs 2022):** Sabit değer varsayımı taşıyan bir varlığın günler içinde neredeyse sıfırlanması, normal piyasa günlerinde bağımsız görünen kripto varlıkların kriz anında korelasyonlarının `1`'e yakınsaması ve emir defteri likiditesinin saatler içinde buharlaşması.
3. **USDC / SVB Depeg Krizi (10–13 Mart 2023):** Stabil kripto paranın rezervlerinin bir kısmını tutan geleneksel bankanın (Silicon Valley Bank) hafta sonu/mesai dışı saatlerde tıkanmasıyla `USDC`'nin `0,87 USD` bandına düşmesi; böylece kripto saklama riskinin geleneksel banka ve mesai saati erişim riskiyle doğrudan bağlantılı olduğunun görülmesi.

Finansal suç veya KYC/fraud izleme sistemleri *"hangi müşteri kötü niyetli?"* sorusunu yanıtlar; buna karşılık bu platformun çözmek istediği problem farklıdır: **"Borsanın kendisi şu an ödeme gücüne (solvency) ve kısa vadeli likiditeye sahip mi?"**

DemoBorsa özelinde yaklaşık **2,12 milyar TL** büyüklüğündeki varlık havuzu; soğuk ve sıcak cüzdanlara, iki Türk bankasına, bir kurumsal saklama kuruluşuna, iki market maker'a ve bir yurt dışı borsaya dağılmış durumdadır. Bu varlıkların gün sonu Excel mutabakatlarıyla izlenmesi; fiyatların saniyeler içinde oynadığı, karşı tarafların aniden çekim dondurabildiği ve bankaların mesai saatlerine bağlı kaldığı bir yapıda kritik karar penceresinin kaçırılmasına neden olur. Bu nedenle borsanın **varlık-yükümlülük dengesini, lokasyon bazlı likidite erişim hızını ve karşı taraf yoğunlaşmasını** olay güdümlü (event-driven) olarak izleyen bir risk motoruna ihtiyaç vardır.

---

## 2. Hedefler ve Başarı Ölçütleri

Platformun başarısı aşağıdaki somut, ölçülebilir ve test edilebilir ölçütlerle doğrulanacaktır:

| Ölçüt | Hedef Eşik | Doğrulama Yöntemi |
|---|---|---|
| **Kriz Erken Uyarısı (FTX Replay)** | Karşı taraf çöküşünden (11 Kasım 2022) **en az 24 saat önce** sarı alarm (`YELLOW`) üretilmesi | `backtest/` modülünde `seed.yaml` (`6 Kasım 2022`) bilançosu üzerinde FTX replay çalıştırılarak ilk alarm zaman damgasının ölçülmesi |
| **Uçtan Uca Gecikme (Latency)** | Fiyat değişimi veya bakiye transferi olayından `Next.js` dashboard'a yansımanın **`< 2 saniye`** olması | `ingest/` → `Redis Streams` → değerleme/risk → `FastAPI` SSE/WebSocket → `dashboard/` uçtan uca zaman damgası farkı ölçümü |
| **Muhasebe Tutarlılığı (Zero-Sum Invariant)** | Her varlık (`BTC`, `ETH`, `USDT`, `USDC`, `SOL`, `FTT`, `TRY`) ve her `journal_entry` için her an **`SUM(amount) = 0`** | PostgreSQL `DEFERRABLE INITIALLY DEFERRED` constraint trigger + `pytest` ledger test paketinin %100 geçmesi |
| **Sinyal Kalitesi (Düşük Yanlış Alarm)** | Normal piyasa günü simülasyonlarında düşük yanlış alarm oranı (**haftada en fazla birkaç adet**, operasyonel gürültü yaratmayan eşikler) | Normal gün `simulator/` akışı üzerinde üretilen alarm yoğunluğu ve false-positive incelemesi |
| **%99 VaR Backtest Tutarlılığı** | 1 günlük %99 güven düzeyindeki VaR modelinin gözlenen aşım (exceedance) sayısının istatistiksel olarak beklenen aralıkta kalması | Tarihsel veri ve kriz replay'leri üzerinde VaR aşım oranı / backtest raporu (`backtest/results.md`) |
| **Tek Komutla Çalıştırılabilirlik** | Tüm altyapının (`PostgreSQL`, `Redis`, API, simülatör, dashboard) `docker compose up` ile ayağa kalkması | Temiz ortamda kurulum ve uçtan uca duman testi (smoke test) |

---

## 3. Kapsam Dışı (Bilerek)

Odak kaymasını (scope creep) önlemek ve kurumsal bilanço riski çekirdeğini derinlemesine kurmak için aşağıdaki alanlar **bilerek kapsam dışında** bırakılmıştır:

1. **Bireysel Müşteri KYC, AML ve Hesap Fraud İzleme:** Müşteri kimlik doğrulama, kara para aklama kuralları, hesap ele geçirme (account takeover) veya tekil kullanıcı davranış puanlaması yapılmaz. Sistem bireysel kullanıcıları değil, borsanın kendi bilançosunu ve kurumsal karşı taraflarını izler.
2. **Emir Eşleştirme Motoru (Matching Engine):** Alım-satım emirlerini eşleştiren, kullanıcı bakiyesinden komisyon kesen veya borsa arayüzü sunan bir trading engine geliştirilmez; alım-satım ve para hareketleri simülatör olayları olarak modellenir.
3. **Gerçek Blokzincir / Banka EFT Transfer İmzalama:** Sıcak/soğuk cüzdan özel anahtar (private key) yönetimi, on-chain işlem imzalama/yayınlama veya gerçek banka FAST/EFT entegrasyonu yapılmaz.
4. **AI Agent'ın İnsan Onayı Olmadan Aksiyon Alması:** Claude API tabanlı risk agent'ı yalnızca salt-okunur araçlarla veri sorgular, limit ihlallerini açıklar ve aksiyon önerir. Çekim durdurma, para transferi veya hedge emri gönderme yetkisine kesinlikle sahip değildir.

---

## 4. Yüksek Seviye Mimari

Sistem, olay güdümlü (event-driven) ve gevşek bağlı katmanlardan oluşur. Çekirdekteki muhasebe gerçeği (`ledger/`) ile fiyatlara bağlı anlık değerleme (`mark-to-market`) birbirinden ayrılmıştır.

```mermaid
flowchart LR
    DS["Veri Kaynakları: Binance/OKX API, data.binance.vision, simulator"] --> RS["Redis Streams: prices, transfers, trades"]
    RS --> LEDGER["PostgreSQL Ledger: accounts, journal_entries, postings"]
    RS --> MTM["Mark-to-Market Katmanı: Anlık TL Değerleme ve USDT/TRY"]
    LEDGER --> MTM
    MTM --> RISK["Risk Modülleri: market, liquidity, counterparty, stress, what-if"]
    RISK --> LIMITS["Limit ve Aksiyon Motoru: Yeşil / Sarı / Kırmızı + İnsan Onayı"]
    LIMITS --> API["FastAPI ve AI Risk Agent: api/ + agent/ Claude tool-use"]
    MTM --> API
    API --> UI["Next.js Canlı Risk Terminali: dashboard/ 2 sn altı SSE/WS"]
```

### Katman Sorumlulukları

1. **Veri Kaynakları (`ingest/` ve `simulator/`):**
   - **Canlı Piyasa Verisi:** Binance ve OKX açık API'lerinden anlık fiyat ve `depth` emir defteri verileri çekilir.
   - **Tarihsel ve Delist Arşivleri:** Kriz sonrası delist edilmiş pariteler (`FTTUSDT`, eski `LUNAUSDT`, `USTUSDT`/`USTBUSD`) için `data.binance.vision` arşiv dosyaları indirilip yerel önbellekte (`parquet`/`csv`) saklanır.
   - **Simülatör (`simulator/`):** Gerçek borsa trafiği olmadığı için normal gün yatırma/çekme ve işlem akışını üretir; kriz replay modunda (`1 gün = 1 dk`) gerçek tarihsel fiyatların üzerine davranışsal şoklar (çekim dalgaları, karşı taraf hesap dondurulması, sentetik likidite daralması) ekler.
2. **Olay Akışı (`Redis Streams`):**
   - `prices`, `transfers` ve `trades` akışları üzerinden sistem bileşenleri asenkron haberleşir. Tüketici (consumer) yeniden başlatmaları veya tekrarlı teslimatlar idempotency kurallarıyla güvenli biçimde yönetilir.
3. **Çift Taraflı Maruziyet Defteri (`PostgreSQL` — `ledger/`) ve Ayrı `Mark-to-Market` Katmanı:**
   - `ledger/` katmanı `accounts`, `journal_entries` ve `postings` tablolarını yönetir. Tüm kayıtlar orijinal varlık biriminde (`NUMERIC(36, 18)`), değişmez (append-only) ve kendi varlık cinsinden sıfıra dengeli olarak saklanır (ayrıntılar için [ADR-0003](decisions/0003-ledger-tutarlilik-ve-degerleme.md)).
   - `Mark-to-Market` değerleme katmanı deftere dokunmadan güncel fiyatları ve `USDT/TRY` kurunu kullanarak her lokasyonun ve toplam bilançonun anlık TL karşılığını üretir.
4. **Risk Modülleri (`risk/`):**
   - `market.py`: Borsa özsermaye/envanteri (`equity:house_inventory`) üzerindeki net açık pozisyonlar, tarihsel/parametrik %99 1 günlük VaR, Expected Shortfall (ES) ve EWMA volatilite.
   - `liquidity.py`: 24 saatlik erişim katmanı (`access_tier`) merdivenine göre **Kripto LCR** (24 saat içinde ulaşılabilir likit varlık / stres altında beklenen çekim) ve emir defterinden slippage hesabı.
   - `counterparty.py`: Karşı taraf bazlı maruziyet, en büyük karşı taraf payı ve **HHI** yoğunlaşma endeksi.
   - `stress.py`: Mevcut bilanço üzerinde saatlik çalışan fiyat şoku, depeg, karşı taraf iflası, banka tatili senaryoları ve **yeni ürün / coin listeleme what-if simülasyonu**.
5. **Limit ve Aksiyon Motoru (`limits/`):**
   - YAML formatında tanımlanan Yeşil / Sarı / Kırmızı eşikleri sürekli değerlendirir; ihlal durumunda olay (breach event) üretir, uyarı/hedge önerisi oluşturur ve kritik aksiyonları **insan onayı** kapısına yönlendirir.
6. **Sunum ve AI Katmanı (`api/`, `dashboard/`, `agent/`):**
   - `FastAPI` REST + SSE/WebSocket uçlarıyla `Next.js` canlı risk terminalini besler (`< 2 sn` güncelleme).
   - `agent/` katmanı, Claude API `tool-use` mekanizması üzerinden deterministik sistem sayılarını okuyarak (`get_exposure`, `get_limit_breach`, `get_price_history`, `get_news`) limit ihlallerinde *Neden → Etki → Öneri* formatında risk notu ve haftalık tek sayfalık yönetim kurulu raporu hazırlar.

---

## 5. Hafta 1 Onaylanan Çekirdek Kararlar (Seçenek A)

Hafta 1 kapsamında platformun veri modelini ve ilk bilançosunu sabitleyen üç çekirdek karar ("Seçenek A") onaylanmıştır. Bu kararların tam teknik tanımı [seed.yaml](../seed.yaml) ve [ADR-0003](decisions/0003-ledger-tutarlilik-ve-degerleme.md) içinde yer alır.

### Karar 1: Başlangıç Bilançosu (8 Lokasyon, 7 Varlık, 2.120,75 mn TL)

Referans başlangıç anı **`2022-11-06T00:00:00+00:00`** (FTX krizinin hemen öncesi) olarak belirlenmiştir (`idempotency_key: "genesis-demoborsa-seed-v1"`). Başlangıç bilançosu **7 varlık** (`BTC`, `ETH`, `USDT`, `USDC`, `SOL`, `FTT`, `TRY`) ve **8 varlık lokasyonu** (`cold_wallet`, `hot_wallet`, `tr_bank_a`, `tr_bank_b`, `custody_1`, `mm_1`, `mm_2`, `offshore_ftx`) üzerinden tanımlanır:

**Varlık Bazında Başlangıç Bilançosu (Referans Fiyatlarla TL Karşılığı)**

| Varlık | Referans Fiyat (TRY) | Toplam Varlık (Miktar / TL) | Müşteri Yükümlülüğü (Miktar / TL) | Borsa Özsermaye & Envanteri (Miktar / TL) |
|---|---:|---:|---:|---:|
| **BTC** | 3.500.000,00 | 310 BTC / 1.085,00 mn | 300 BTC / 1.050,00 mn | 10 BTC / 35,00 mn |
| **ETH** | 105.000,00 | 1.550 ETH / 162,75 mn | 1.500 ETH / 157,50 mn | 50 ETH / 5,25 mn |
| **USDT** | 35,00 | 10.200.000 USDT / 357,00 mn | 10.000.000 USDT / 350,00 mn | 200.000 USDT / 7,00 mn |
| **USDC** | 35,00 | 3.100.000 USDC / 108,50 mn | 3.000.000 USDC / 105,00 mn | 100.000 USDC / 3,50 mn |
| **SOL** | 7.000,00 | 10.000 SOL / 70,00 mn | 10.000 SOL / 70,00 mn | 0 SOL / 0,00 mn |
| **FTT** | 700,00 | 25.000 FTT / 17,50 mn | 15.000 FTT / 10,50 mn | 10.000 FTT / 7,00 mn |
| **TRY** | 1,00 | 320.000.000 TRY / 320,00 mn | 300.000.000 TRY / 300,00 mn | 20.000.000 TRY / 20,00 mn |
| **TOPLAM** | — | **2.120,75 mn TL** | **2.043,00 mn TL** | **77,75 mn TL** |

**Lokasyon Bazında Varlık Dağılımı ve Erişim Profili**

| Hesap Kodu | Lokasyon | Kategori | Erişim Katmanı (`access_tier`) | Karşı Taraf mı? | Başlangıç Değeri (TL) | Pay (%) |
|---|---|---|---|---|---:|---:|
| `assets:cold_wallet` | Soğuk Cüzdan | `self_custody` | `hours_6` (~6 saat) | Hayır | 1.022,00 mn | %48,19 |
| `assets:hot_wallet` | Sıcak Cüzdan | `self_custody` | `instant` (anında) | Hayır | 245,00 mn | %11,55 |
| `assets:offshore_ftx` | Yurt Dışı Borsa (FTX Benzeri) | `offshore_exchange` | `instant_or_frozen` (krizde donabilir) | Evet | 192,50 mn | %9,08 |
| `assets:tr_bank_a` | Türk Bankası A | `bank` | `tr_business_hours` (mesai saati) | Evet | 190,00 mn | %8,96 |
| `assets:custody_1` | Saklama Kuruluşu | `qualified_custodian` | `t_plus_1` (1 iş günü) | Evet | 178,50 mn | %8,42 |
| `assets:tr_bank_b` | Türk Bankası B | `bank` | `tr_business_hours` (mesai saati) | Evet | 130,00 mn | %6,13 |
| `assets:mm_1` | Market Maker 1 | `market_maker` | `variable` (değişken) | Evet | 105,00 mn | %4,95 |
| `assets:mm_2` | Market Maker 2 | `market_maker` | `variable` (değişken) | Evet | 57,75 mn | %2,72 |
| **Toplam** | **8 Lokasyon** | — | — | **6 Karşı Taraf (%40,26)** | **2.120,75 mn** | **%100,00** |

*Tasarım notu (Erken Uyarı vs. Ham Yoğunlaşma):* Toplam `2.120,75 mn TL` varlığın `853,75 mn TL` (%40,26) kısmı dış karşı taraflarda tutulmaktadır. Yalnızca `assets:offshore_ftx` lokasyonundaki maruziyet (`192,50 mn TL`: `5.000.000 USDT` + `25.000 FTT`), toplam varlıkların yalnızca **%9,08**'ini oluşturduğundan `%25` seviyesindeki kaba toplam varlık yoğunlaşma eşiğinin altında kalır ve naif bir yoğunlaşma kuralı `GREEN` görünür. Buna karşılık aynı maruziyet, DemoBorsa'nın tüm özsermayesinin (`77,75 mn TL`) **2,48 katıdır**. Bu nedenle Basel *Large Exposures* ilkelerinden esinlenilerek, `>= 24 saat` erken uyarı alarmı (`YELLOW`) bilinçli olarak yalnızca ham varlık payına değil **stres/karşı taraf motorunun özsermayeye oranlı kayıp metriğine** (`Stres Kaybı / Borsa Özsermayesi [77,75 mn TL]`) dayandırılmıştır; `FTT` fiyat düşüşü veya çekim gecikmesi gibi karşı taraf stres sinyalleri tahmini stres kaybını `equity:house_inventory` sermayesinin tanımlı bir oranının üzerine ittiğinde sistem erken uyarı üretir.

### Karar 2: Havuz Hesap Planı ve Muhasebe İşaret Kuralı

- **Havuz Hesap Planı:** Tekil müşteri hesapları (`customer:ali`, `customer:ayse`) yerine tüm müşteri emanetleri varlık bazında tek bir toplu yükümlülük hesabında (**`liabilities:customer_pool`**) izlenir. Borsanın kendi net açık pozisyonları ve işletme sermayesi ise (**`equity:house_inventory`**) hesabında tutulur.
- **İşaret Kuralı (Sign Convention):**
  - `asset` hesapları **pozitif (`+`)** normal bakiye taşır.
  - `liability` ve `equity` hesapları **negatif (`-`)** normal bakiye taşır.
- **Sıfır Toplam Değişmezi:** Her `journal_entry` içindeki her bir varlık (`asset`) grubu için ve defterin tamamında her varlık için ayrı ayrı:

$$\sum \text{amount}_{\text{asset}} = 0$$

Örneğin bir müşterinin sıcak cüzdandan `0,5 BTC` çekmesi şu şekilde kaydedilir:
- `assets:hot_wallet` (`BTC`): `-0.500000000000000000` (varlık azaldı)
- `liabilities:customer_pool` (`BTC`): `+0.500000000000000000` (müşteri borcu azaldı)
- Net toplam (`BTC`): `0`

### Karar 3: Zaman Modeli (`event_time` Güveni)

Defter ve risk hesapları hiçbir zaman veritabanı sunucusunun sistem saatine (`now()` / `CURRENT_TIMESTAMP`) güvenmez; tüm yevmiye kayıtları, fiyat tikleri, pencere fonksiyonları, EWMA volatilite güncellemeleri ve saatlik stres testleri **olayın kendi zaman damgasına (`event_time`)** göre çalışır:
- **Canlı Mod:** Ağ gecikmesi veya sırasız gelen mesajlarda olaylar gerçekleşme zamanına göre doğru zaman sırasına yerleşir.
- **Kriz Replay Modu (`1 gün = 1 dakika`):** 6–11 Kasım 2022 gibi geçmiş kriz dönemleri hızlandırılmış olarak oynatıldığında tüm tarihî pencereler, mesai saati kontrolleri (`tr_bank_a` / `tr_bank_b`) ve saatlik stres testleri sistem saatinden bağımsız olarak birebir aynı determinizmle çalışır. (`created_at` alanı yalnızca teknik denetim izi için tutulur.)

---

## 6. Reddedilen Alternatifler

Mimari sadeliği, finansal doğruluğu ve operasyonel güvenliği korumak adına aşağıdaki alternatifler bilinçli olarak reddedilmiştir. İlk üçü Hafta 1 çekirdeğinden, son dördü Hafta 2–8 mimari kararlarından gelir.

| Reddedilen Alternatif | Neden Reddedildi? | Ne Zaman Yeniden Değerlendirilir? |
|---|---|---|
| **1. Tekil Kullanıcı Bazlı 500 Bin Hesap Tutmak** | Borsanın kurumsal bilanço ve likidite sağlığını ölçmek için `liabilities:customer_pool` yeterlidir. 500 bin tekil müşteri alt-defteri tutmak gereksiz yazma yükü, indeks şişmesi ve KVKK/PII kapsamı yaratır; risk motoruna analitik katkı sağlamaz. | Müşteri segmenti bazlı davranışsal çekim modeli (ör. perakende vs. VIP çekim hızı ayrımı) gerektiğinde en fazla 2–3 toplu kova (bucket) eklenebilir; tekil kullanıcı hesabı yine tutulmaz. |
| **2. Defterde Doğrudan TL Karşılığı Yazıp Fiyat Değiştikçe Geçmiş Satırları Güncellemek** | Muhasebenin değişmezlik (immutability) ilkesini bozar; fiilî varlık hareketleriyle fiyat kaynaklı gerçekleşmemiş kâr/zararı (MTM) birbirine karıştırır ve her fiyat tikinde geçmiş satırlara `UPDATE` gerektirerek `SUM(amount) = 0` tutarlılığını tehlikeye atar. | Hiçbir koşulda önerilmez; TL değerlemesi daima ayrı `Mark-to-Market` katmanında hesaplanacaktır ([ADR-0003](decisions/0003-ledger-tutarlilik-ve-degerleme.md)). |
| **3. Kayan Noktalı `FLOAT` / `DOUBLE PRECISION` Veri Tipi Kullanmak** | IEEE 754 ikili kayan nokta temsili 18 ondalık basamaklı kripto kesirlerinde yuvarlama artığı üretir (`0.1 + 0.2 != 0.3`). Uzun replay serilerinde hayalet artıklar birikerek defter denge doğrulamasını bozar. | Defterde (`ledger/`) asla kullanılmaz; yalnızca `risk/` katmanında matris/istatistik hesapları (VaR, ES) sınırında kontrollü `Decimal → float64` dönüşümü yapılabilir. |
| **4. Kafka Kullanmak (Redis Streams yerine)** | Tek makinede çalışan, tek komutla ayağa kalkması hedeflenen bir platform için Kafka + koordinasyon altyapısı gereksiz operasyonel yük getirir. Redis Streams tüketici grupları, `XTRIM MINID` ile bellek sınırlama ve `XAUTOCLAIM` ile takılı mesaj devralma ihtiyaçları için yeterlidir ([ADR-0002](decisions/0002-streaming-ve-periyodik-metrikler.md), [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md)). | Yatay bölme (partition) veya çok bölgeli, kalıcı ve uzun süreli olay saklama gerektiğinde. |
| **5. LLM'e Yazma / Onay / Serbest SQL Aracı Vermek** | Halüsinasyon veya prompt injection durumunda yetkisiz aksiyon ya da yanlış rakam riski doğar. Bunun yerine agent'a yalnızca **4 salt-okunur HTTP ucu** (`get_exposure`, `get_limit_breach`, `get_price_history`, `get_news`) verilir, veritabanı bağlantısı yoktur ve nottaki her rakam araç çıktılarına karşı deterministik olarak doğrulanır (`agent/verify.py`, `NFR-9`, [ADR-0007](decisions/0007-ai-agent-yetki-siniri.md)). | Yetki genişletmesi yalnızca ayrı bir ADR, ayrı kimlik/denetim izi ve insan onayı kapısıyla düşünülür; bugün planlı değildir. |
| **6. Otomatik Çekim Dondurma / Transfer Kesme** | Yanlış alarm, borsanın kendi eliyle müşteri paniği ve bank-run başlatmasına yol açabilir. Yalnızca uyarılar otomatiktir (`NOTIFIED`); para hareketi veya müşteri kısıtı içeren her aksiyon `PENDING_APPROVAL` ile insan onayı kapısına gider ve onay bile sistemde icra tetiklemez ([ADR-0004](decisions/0004-otomatik-aksiyon-ve-insan-onayi.md)). | Alarm hassasiyeti ve yanlış alarm oranı yeterli süre boyunca ölçülüp hukuki/operasyonel çerçeve netleştiğinde. |
| **7. Geçmiş L2/L3 Emir Defteri Verisi Satın Almak (`Tardis.dev`)** | Ücretli veriye bağımlılık, projenin tek komutla yeniden üretilebilirliğini bozar. Bunun yerine parametrik sentetik kriz derinliği ve slippage eğrisi ile stres altında korelasyonun `ρ → 1` alındığı stres motoru kullanılır ([ADR-0008](decisions/0008-sentetik-likidite-ve-slippage.md), [ADR-0006](decisions/0006-stres-altinda-korelasyon.md)). | Gerçek kriz derinliğiyle kalibrasyon gerektiğinde ve veri maliyeti gerekçelendirildiğinde. |

---

## 7. Mimari Karar Kayıtları (ADR 0001–0008)

Hafta 1–8 boyunca açılan sekiz mimari sorunun tamamı **karara bağlanmıştır**. İndeks için bkz. [decisions/README.md](decisions/README.md).

| ADR | Soru | Durum | Karar Özeti |
|---|---|---|---|
| [ADR-0001](decisions/0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md) | Çoklu borsa medyan fiyat ve outlier filtresi | **Karara bağlandı** | Birden fazla kaynaktan medyan fiyat, sapma eşiğiyle aykırı değer reddi; delist pariteler `data.binance.vision` arşivinden beslenir. |
| [ADR-0002](decisions/0002-streaming-ve-periyodik-metrikler.md) | Streaming vs. periyodik hesaplama sınırı | **Karara bağlandı** | Net pozisyon, MTM, LCR ve karşı taraf metrikleri epoch başına streaming; VaR/ES/EWMA ve stres saatlik periyodik çalışır. |
| [ADR-0003](decisions/0003-ledger-tutarlilik-ve-degerleme.md) | Ledger tutarlılığı ve çoklu varlık değerlemesi | **Karara bağlandı** | Değişmez, orijinal birimde `NUMERIC(36,18)` çift taraflı defter; TL değerleme ayrı MTM katmanında. |
| [ADR-0004](decisions/0004-otomatik-aksiyon-ve-insan-onayi.md) | Otomatik aksiyon vs. insan onayı | **Karara bağlandı** | Yalnızca uyarılar otomatik; para hareketi/müşteri kısıtı içeren her aksiyon `PENDING_APPROVAL` ile insan kararına bağlı, onay bile icra etmez. |
| [ADR-0005](decisions/0005-var-yontemi-ve-kripto-kalibrasyonu.md) | VaR / ES / EWMA seçimi ve kripto kalibrasyonu | **Karara bağlandı** | %99 1 günlük tarihsel, parametrik ve EWMA VaR birlikte; kalın kuyruk için Expected Shortfall raporlanır. |
| [ADR-0006](decisions/0006-stres-altinda-korelasyon.md) | Kriz anında korelasyon varsayımı | **Karara bağlandı** | Stres senaryolarında `ρ → 1`; saatlik stres motoru ve `stress.worst_loss_to_equity` limiti. |
| [ADR-0007](decisions/0007-ai-agent-yetki-siniri.md) | AI agent yetki sınırı | **Karara bağlandı** | Dört salt-okunur araç, veritabanı bağlantısı yok; rakamlar deterministik doğrulanır; notu agent kodu `POST /internal/notes` ile kaydeder; senaryo önerileri uygulanmaz. |
| [ADR-0008](decisions/0008-sentetik-likidite-ve-slippage.md) | Sentetik kriz emir defteri ve slippage | **Karara bağlandı** | Parametrik sentetik derinlik ve likidite çarpanı ile slippage; Hafta 6 kalibrasyonu. |

---

## 8. Hafta 8 Gerçekleme Özeti, Operasyonel Sınırlar ve Bilerek Ertelenenler

### 8.1 API (`api/`)

- **Gerçek zamanlı akış:** `GET /stream`, Redis'ten tüketici grubu kullanmadan `XREAD` ile okuyup SSE olarak iletir; `Last-Event-ID` ile kaldığı yerden devam eder ve geri dönüşte PostgreSQL anlık görüntüsüne düşer (snapshot fallback).
- **Yeni okuma uçları:** `GET /risk/counterparty`, `GET /risk/stress`, `GET /transfers/in-transit`; ayrıca CORS yapılandırması.
- **Yazma sınırı:** Bağlantılar PostgreSQL tarafında `default_transaction_read_only=on` ile açılır; yalnızca iki sabit yazma tutamacı vardır (`POST /actions/{id}/decision` ve `POST /internal/notes`).

### 8.2 Dashboard (`dashboard/`)

`Next.js` (TypeScript) canlı risk terminali: bilanço, MTM, Kripto LCR ve `OVERDUE` yoldaki transferler, VaR/ES, stres senaryoları, limit matrisi ve insan onayı modalı, AI risk notları ile araç çağrısı denetim izi, `/health` gözlemlenebilirliği.

### 8.3 Paketleme

`docker compose up --build` tüm yığını tek komutla ayağa kaldırır: `postgres`, `redis`, `bootstrap` (migrasyonlar + hesap planı), `api`, `ledger-writer`, `risk-engine`, `limit-engine`, `agent-runner` ve `dashboard` (`http://localhost:3000`). `--profile demo` ile FTX simülatörü (`simulator-ftx`) eklenir. Hızlı yerel demo için `scripts/run_demo.py` kullanılır. Ayrıntılar [README.md](../README.md) ve [DEMO_SCRIPT.md](DEMO_SCRIPT.md) içindedir.

### 8.4 Backtest (Hafta 6) — Dürüst Durum

Backtest paketinin **kodu ve testleri hazırdır**: kriz replay harness'ı (`backtest/replay.py`), VaR backtest modülleri (`backtest/var_backtest.py`: Kupiec POF, Basel trafik ışığı), ölçüm (`backtest/measures.py`), rapor/grafik üreticileri ve `tests/test_backtest.py` içindeki 15 test. Buna karşılık çok senaryolu tam kriz raporu (`backtest/results.md`) ve grafikler (`backtest/charts/*.png`) **kullanıcı kararıyla bilinçli olarak ertelenmiştir**; üretilmemiştir. Bu nedenle §2'deki "FTX'te çöküşten ≥ 24 saat önce `YELLOW`" ve "%99 VaR backtest tutarlılığı" ölçütleri **bu sürümde ölçülmüş ve kanıtlanmış değildir**; bu dokümanda hiçbir alarm zamanı veya VaR aşım sayısı raporlanmaz. Ayrıntı ve devam komutu: [backtest/DURUM.md](../backtest/DURUM.md).

### 8.5 Diğer Sınırlar

- Platform bir simülasyondur; gerçek para hareketi, blokzincir imzalama veya banka entegrasyonu yoktur (§3).
- AI agent'ın gerçek model notları `ANTHROPIC_API_KEY` gerektirir; `--llm offline` anahtarsız şablon not üretir.
- Haber listesi elle derlenmiştir (`config/news/`); senaryo önerileri `config/stress_scenarios.yaml`'a otomatik yazılmaz.
