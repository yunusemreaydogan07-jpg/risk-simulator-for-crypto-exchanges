# System Design: DemoBorsa Risk Platformu

| Alan | Değer |
|---|---|
| **Durum** | Bölüm 1 (Gereksinimler) kabul edildi · Bölüm 2 (Taslak Mimari) tartışmaya açık |
| **İlişkili** | [RFC-0001](RFC.md) (neden), [PLAN.md](../PLAN.md) (ne zaman), [ADR İndeksi](decisions/README.md) |

> RFC sistemin **neden** böyle tasarlandığını anlatır; bu doküman **nasıl çalıştığını** anlatır: hangi süreç neyi okuyup neyi yazar, veri nasıl akar, zaman nasıl işler, bir şey bozulursa ne olur.

---

## 1. Gereksinimler

Etiketler: `[Hn]` = PLAN'daki hafta. `(yeni)` = PLAN/RFC'de olmayan, tasarım sırasında eklenen ve onay bekleyen madde.

### 1.1 Fonksiyonel gereksinimler

**FR-1 — Defter (ledger)**
- **FR-1.1** Varlık hareketleri çift taraflı, orijinal birimde ve dengeli olarak kaydedilir: müşteri yatırma, müşteri çekme, lokasyonlar arası iç transfer, borsanın kendi envanterine (`house_inventory`) karşı alım-satım. `[H1–H2]`
- **FR-1.2** Herhangi bir `event_time` anı için lokasyon × varlık bakiyeleri sorgulanabilir (`as_of` sorgusu). `[H2]`
- **FR-1.3** Kayıtlar değiştirilmez; hatalar yalnızca ters kayıtla düzeltilir. `[H1]`
- **FR-1.4** Yoldaki varlıklar ve gecikmiş çekimler: `(yeni)`
  - Lokasyonlar arası her transfer (soğuk → sıcak, karşı taraftan geri çekim, mesai dışı bekleyen EFT) tamamlanana kadar "yolda" olarak ayrı izlenir ve erişilebilir likiditeye sayılmaz.
  - Her lokasyon türü için beklenen tamamlanma süresi tanımlanır (ör. soğuk cüzdan ~6 saat, yurt dışı borsa ~30 dk).
  - Beklenen süreyi aşan transfer **gecikmiş çekim** sinyali üretir. Bu sinyal LCR'ye (o para erişilemez sayılır), stres hesabına ve limit motoruna girdi olur.
  - Gerekçe: FTX ve USDC/SVB krizlerinde bakiyeler çöküşe kadar doğru görünüyordu; ilk somut belirti paranın **gelmemesiydi**.

**FR-2 — Piyasa verisi**
- **FR-2.1** Canlı fiyatlar birden fazla borsadan alınır; medyan fiyat ve sapma kontrolü uygulanır. `[H2, ADR-0001]`
- **FR-2.2** Bir varlığın fiyatı belirli bir süreden uzun güncellenmezse "bayat" olarak işaretlenir. `(yeni)`
- **FR-2.3** Kriz dönemlerinin tarihsel fiyatları, delist edilmiş pariteler dahil (`FTT`, `LUNA`, `UST`), yerel önbellekten okunur. `[H2–H3]`
- **FR-2.4** Anlık emir defteri derinliği alınır (slippage için). `[H2, H4]`
- **FR-2.5** `USDT/TRY` kuru hem canlı hem tarihsel modda sağlanır. `[H2]`

**FR-3 — Değerleme (mark-to-market)**
- **FR-3.1** Herhangi bir `as_of` anı için lokasyon, varlık, karşı taraf ve toplam bazında TL değerleme üretilir; deftere yazılmaz. `[H2]`
- **FR-3.2** Borsa özsermayesinin (`equity:house_inventory`) anlık TL değeri hesaplanır. `[H2]`

**FR-4 — Simülatör**
- **FR-4.1** Normal gün akışı: yatırma, çekme, iç transferler, house işlemleri. `[H3]`
- **FR-4.2** Kriz senaryoları: FTX, LUNA/UST, USDC; tarihsel fiyatların üzerine davranış şokları eklenir (çekim çarpanı, karşı taraf hesabı dondurma, banka transferi durması). `[H3]`
- **FR-4.3** Hız ayarı (ör. 1 gün = 1 dk). `[H3]`
- **FR-4.4** Aynı senaryo ve aynı rastgelelik tohumu (seed) aynı olay dizisini üretir. `[H3]`

**FR-5 — Risk metrikleri**
- **FR-5.1** Piyasa: varlık bazında net açık pozisyon, %99 1 günlük tarihsel ve parametrik VaR, ES, EWMA volatilite. `[H4]`
- **FR-5.2** Likidite: kripto LCR (erişim katmanlarına ve saate göre), emir defterinden slippage. `[H4]`
- **FR-5.3** Karşı taraf: karşı taraf bazında maruziyet, en büyük karşı tarafın payı, HHI. `[H5]`
- **FR-5.4** Stres: fiyat şoku, depeg, karşı taraf iflası ve banka tatili senaryolarının o anki bilanço üzerinde periyodik çalıştırılması; çıktı olarak kayıp ve **stres kaybı / özsermaye** oranı. `[H6]`
- **FR-5.5** What-if: yeni bir coin veya karşı taraf eklenmesinin bilanço, yoğunlaşma ve LCR üzerindeki etkisi. `[H6]`

**FR-6 — Limitler ve aksiyonlar**
- **FR-6.1** Limitler YAML'da tanımlanır: metrik, yeşil/sarı/kırmızı eşikler, sorumlu kişi, aksiyon. `[H5]`
- **FR-6.2** Limit durumu değiştiğinde bir ihlal olayı kaydedilir: zaman, metrik değeri, eşik, önceki ve yeni durum. `[H5]`
- **FR-6.3** Aksiyonlar üretilir: uyarı, hedge önerisi, çekim yavaşlatma önerisi. `[H5]`
- **FR-6.4** İnsan onayı gerektiren aksiyonlar onay/ret kaydıyla izlenir (kim, ne zaman, neden). `[H5, ADR-0004]`

**FR-7 — AI risk agent'ı**
- **FR-7.1** Agent yalnızca salt-okunur araçlarla veri okur (`get_exposure`, `get_limit_breach`, `get_price_history`, `get_news`). `[H7, ADR-0007]`
- **FR-7.2** Kırmızı ihlalde *Neden → Etki → Öneri* formatında not yazar; nottaki rakamlar sistemden gelir. `[H7]`
- **FR-7.3** Haftalık tek sayfalık yönetim kurulu raporu üretir. `[H7]`
- **FR-7.4** Haberlere göre yeni stres senaryosu önerir. `[H7]`

**FR-8 — API ve dashboard**
- **FR-8.1** Bilanço, metrikler, limit durumları, alarm akışı ve agent notları API'den okunur. `[H4–H8]`
- **FR-8.2** Dashboard değişiklikleri sayfayı yenilemeden canlı alır (SSE/WebSocket). `[H8]`

**FR-9 — Backtest**
- **FR-9.1** Kriz replay'i sonunda ölçülür: ilk sarı ve kırmızı alarm zamanı, çöküşten kaç saat önce olduğu, yanlış alarm sayısı, en kötü andaki maruziyet. `[H6]`
- **FR-9.2** VaR backtest: gözlenen aşım sayısı beklenen aralıkla karşılaştırılır. `[H6]`
- **FR-9.3** Sonuçlar `backtest/results.md` ve grafiklerle raporlanır. `[H6]`

### 1.2 Fonksiyonel olmayan gereksinimler

| ID | Gereksinim | Hedef (ölçülebilir) | Nasıl doğrulanır |
|---|---|---|---|
| **NFR-1** | Muhasebe doğruluğu | Her kayıtta ve tüm defterde varlık bazında `SUM(amount) = 0`; defterde `float` yok | Postgres trigger + pytest |
| **NFR-2** | Tekrarlı teslimata dayanıklılık | Aynı olay kaç kez gelirse gelsin deftere bir kez yazılır; aynı anahtar ve farklı içerik reddedilir | Aynı olayı N kez gönderen test |
| **NFR-3** | Replay determinizmi | Aynı senaryo + aynı seed → aynı olaylar, aynı alarm zamanları, aynı metrikler (risk katmanında `float` toleransı `1e-9`) | Replay'i iki kez çalıştırıp çıktıları karşılaştıran test |
| **NFR-4** | Uçtan uca gecikme (canlı mod) | Fiyat olayından dashboard'a p95 `< 2 sn` (anlık metrikler için) | Olaya zaman damgası koyup dashboard'da ölçmek |
| **NFR-5** | Metrik tazeliği | Anlık metrikler `< 2 sn`; VaR/ES ve stres en fazla 1 saat eski (bilanço zamanına göre); bayat fiyata dayanan metrik işaretlenir | Her metrik `as_of` ve hesaplanma zamanı taşır |
| **NFR-6** | Replay süresi | 6 günlük FTX replay'i, 1 gün = 1 dk hızında ~6 dk içinde biter ve geri kalmaz; bunun için kriz günü hacminde ~1.000 olay/sn işlenebilmeli (bkz. §1.3) | Replay saati ile olay zamanı arasındaki gecikmeyi izlemek |
| **NFR-7** | Hata sonrası toparlanma | Consumer çökerse kaldığı yerden devam eder, olay kaybetmez, çift yazmaz; Redis kaybolursa durum Postgres'ten yeniden kurulur | Consumer'ı ortasında öldürüp yeniden başlatan test |
| **NFR-8** | Denetlenebilirlik | Her alarm, aksiyon, onay ve agent notu hangi `as_of` anına ve hangi fiyatlara dayandığını kaydeder | Alarm kaydından girdileri geri izlemek |
| **NFR-9** | Yetki sınırı | Agent'ın yazma aracı yoktur; para hareketi niteliğindeki aksiyonlar insan onayı olmadan uygulanmaz | Araç listesi testi + onay akışı testi |
| **NFR-10** | Sinyal kalitesi | Normal gün simülasyonunda yanlış alarm **haftada ≤ 3** | Normal gün simülasyonu üzerinde alarm sayımı |
| **NFR-11** | Kurulum ve çalıştırma | `docker compose up` ile tek komutta açılır; laptopta çalışır (~8 GB RAM); replay internet olmadan çalışır (arşiv önbellekte) | Temiz makinede duman testi |
| **NFR-12** | Gözlemlenebilirlik | Consumer gecikmesi (lag), son fiyatın yaşı ve işlenen olay sayısı görülebilir | API'de sağlık uç noktası |
| **NFR-13** | Genişletilebilirlik | Yeni varlık, lokasyon/karşı taraf, stres senaryosu veya limit eklemek yapılandırma (YAML) değişikliğiyle yapılır, çekirdek kod değişmez; yeni bir risk metriği yalnızca kendi modülünü ekleyerek bağlanır | Yeni bir coin ve senaryoyu sadece config ile ekleyen test |

### 1.3 Varsayımlar ve henüz açık olanlar

- **Hacim:** DemoBorsa (~2 milyar TL müşteri varlığı, orta ölçekli Türk borsası) için:

  | | Normal gün | Kriz günü (5×) |
  |---|---:|---:|
  | Müşteri yatırma/çekme | ~10.000 olay/gün | ~50.000 olay/gün |
  | Canlı modda ortalama | ~0,1 olay/sn | ~0,6 olay/sn |
  | Replay'de (1 gün = 1 dk, 1.440× hız) | ~170 olay/sn | **~830 olay/sn** |
  | Fiyat olayları, replay'de (7 varlık, dakikalık mum) | ~170 olay/sn | ~170 olay/sn |

  Sonuç: Canlı modda yük önemsiz; darboğaz **kriz replay'inde defter yazma hızıdır** (~1.000 olay/sn). Her olayı ayrı commit etmek sınırda kalır; gruplu commit gibi bir çözüm gerekir ([açık soru 8](acik-tasarim-sorulari.md)). İleride hacim 5–10 katına çıkarsa aynı soru büyüyerek geri gelir, bu yüzden yazma yolu baştan buna göre tasarlanır.
- **İlk sürüm tek makinede çalışır, ama tek makineye kilitlenmez:** Bileşenler baştan ayrı süreçler olarak tasarlanır ve aralarında yalnızca olay akışı ve veritabanı üzerinden konuşur. İleride yatay ölçeklemeyi (ör. birden fazla consumer, ayrı risk worker'ları) engelleyecek bir karar alınmaz.
- **Hedef rakamlar ilk sürüm içindir:** NFR-4, 6, 10, 11 ve yukarıdaki hacim rakamları kabul edildi; ölçüm sonuçlarına göre ilgili ADR'lerde güncellenebilir.

### 1.4 Sonraki fazlar (şimdilik kapsamda değil)

Proje 8 haftalık planın ötesinde geliştirilecek. Aşağıdakiler bilinçli olarak ertelendi; mimari bunları sonradan eklemeye izin verecek şekilde kurulur.

- **Bakiye mutabakatı:** Defter bakiyesinin karşı tarafın bildirdiği bakiyeyle (banka ekstresi, saklama raporu, zincir üstü bakiye) periyodik karşılaştırılması. Ertelendi çünkü (1) FTX tipi krizlerde bakiye çöküşe kadar doğru görünür, asıl sinyal FR-1.4'teki gecikmiş çekimdir; (2) simülasyon ortamında hem defteri hem dış bakiyeyi aynı kaynak ürettiği için fark yalnızca yapay olarak eklenebilir. Gerçek veri kaynağı (ör. zincir üstü bakiye okuma) eklendiğinde anlamlı hâle gelir.

---

## 2. Taslak Mimari

> **Durum: Taslak — tartışmaya açık.** Bu bölüm, gereksinimlerden yola çıkarak önerilen ilk mimaridir. Henüz kesinleşmiş karar değildir; §2.8'deki açık sorular cevaplandıkça ve ilgili ADR'ler yazıldıkça güncellenecektir.

Olay güdümlü tek kod tabanı, ayrı süreçler. PostgreSQL defteri **tek doğruluk kaynağıdır**; Redis Streams olayları taşır. Darboğaz kriz replay'inde defter yazımıdır (~1.000 olay/sn), çözüm gruplu commit. AI agent yalnızca okur ve önerir.

### 2.1 Genel bakış

![Taslak mimari: bileşenler ve veri akışı](diagrams/mimari.svg)

<details>
<summary>Aynı diyagramın Mermaid sürümü (metin olarak düzenlenebilir; yerleşimi Mermaid otomatik yapar)</summary>

```mermaid
flowchart LR
    EX["Binance · OKX<br/>canlı fiyat, emir defteri"]
    AR[("data.binance.vision arşivi<br/>+ senaryo YAML")]
    ING["ingest<br/>fiyat çeker, medyan alır,<br/>sapan kaynağı eler"]
    SIM["simulator<br/>normal gün + kriz senaryoları;<br/>replay'de fiyatı da yayınlar"]

    subgraph RS["Redis Streams"]
        P[["prices"]]
        T[["transfers<br/>yatırma · çekme · iç transfer"]]
        TR[["trades<br/>yalnızca house'a karşı"]]
    end

    RE["risk-engine<br/>TL değerleme, anlık metrikler,<br/>periyodik VaR/ES ve stres"]
    PG[("PostgreSQL<br/>defter + metrik, ihlal<br/>ve not geçmişi")]
    LW["ledger-writer<br/>olay → yevmiye,<br/>idempotent, gruplu commit"]
    LE["limit-engine<br/>yeşil / sarı / kırmızı,<br/>ihlal + aksiyon önerisi"]
    AG["AI agent<br/>kırmızıda not yazar"]
    API["api (FastAPI)<br/>okuma uçları + SSE"]
    UI["dashboard (Next.js)<br/>izleme + insan onayı"]

    EX --> ING
    AR -.-> SIM
    ING --> P
    SIM --> T
    SIM --> TR
    SIM -.-> P
    P --> RE
    T --> LW
    TR --> LW
    LW --> PG
    PG --> RE
    RE -- "metrics akışı" --> LE
    LE -- "kırmızı ihlal" --> AG
    AG <--> API
    PG -- "okur" --> API
    API <--> UI

    classDef truth fill:#fde68a,stroke:#92400e,color:#111;
    classDef stream fill:#e0f2fe,stroke:#0369a1,color:#111;
    class PG truth;
    class P,T,TR stream;
```

</details>

Kesikli oklar yalnızca replay modunda kullanılan yolları gösterir. `ledger-writer`'ın `risk-engine`'e defter değişikliğini nasıl haber vereceği henüz açık sorudur (§2.8, soru 4), bu yüzden diyagramda ok olarak yer almaz.

**Ana prensip:** Canlı mod ile replay modu arasındaki **tek fark olayların kaynağıdır** (canlıda fiyatları `ingest`, replay'de `simulator` yayınlar). Akışlardan sonraki her şey iki modda da aynı koddur. Böylece FTX replay'inde test edilen şey, canlıda çalışacak kodun kendisidir ve simülasyon için ayrı bir sistem yazılmaz.

### 2.2 Bileşenler

| Süreç | Ne okur | Ne yapar | Ne yazar |
|---|---|---|---|
| `ingest` | Binance/OKX API | Fiyatları çeker, medyanını alır, sapan kaynağı eler; emir defteri derinliği | `prices` |
| `simulator` | Arşiv + senaryo YAML | Normal gün transfer/işlem olayları; kriz senaryolarında davranış şokları; replay'de tarihsel fiyatlar | `prices`, `transfers`, `trades` |
| `ledger-writer` | `transfers`, `trades` | Olayı yevmiye kaydına çevirir; idempotency kontrolü; gruplu commit | Postgres (defter) |
| `risk-engine` | `prices` + Postgres | TL değerleme, anlık metrikler, periyodik VaR/ES ve stres | `metrics` + Postgres |
| `limit-engine` | `metrics` | Eşikleri kontrol eder; durum değişince ihlal ve aksiyon önerisi üretir | `breaches` + Postgres |
| AI agent | `breaches` | *Neden → Etki → Öneri* notu yazar; **veritabanı erişimi yoktur**, araçları yalnızca api'nin salt-okunur uçlarıdır | api üzerinden not |
| `api` | Postgres + akışlar | Okuma uçları ve SSE ile canlı yayın; insan onayı kayıtları | Postgres (onay/ret) |
| `dashboard` | `api` | Risk ekibinin ekranı; onay/ret buradan verilir | — |

Altyapı: **PostgreSQL** (kalıcı gerçek) ve **Redis** (olay akışı, son fiyatlar). Agent'ın veritabanına hiç bağlanmaması, "agent aksiyon almaz" kuralını (NFR-9) bir sözden çıkarıp tasarımın kendisine yerleştirir.

### 2.3 Örnek akışlar

![Örnek akışlar: BTC fiyatı düştü ve müşteri 0,5 BTC çekti](diagrams/akislar.svg)

**Akış A — BTC fiyatı %5 düştü (canlı mod)**

1. `ingest`: 3 kaynaktan BTC fiyatı; medyan 3.325.000 TL, sapma yok → `prices`.
2. `risk-engine`: son fiyatı günceller; deftere dokunmaz.
3. TL değerleme: house'taki 10 BTC 35,0 → 33,25 mn TL; özsermaye 77,75 → 76,0 mn TL. Müşterilerin 300 BTC'si özsermayeyi etkilemez (o risk müşterinindir).
4. Anlık metrikler (net pozisyon, en büyük pay, HHI) → `metrics`.
5. `limit-engine`: eşikleri kontrol eder; renk değişmediyse olay üretmez.
6. `dashboard`: api SSE ile yeni rakamları alır; uçtan uca < 2 sn.

**Akış B — Müşteri 0,5 BTC çekti (canlı veya replay, aynı yol)**

<details>
<summary>Akış B'nin sıra diyagramı (Mermaid)</summary>

```mermaid
sequenceDiagram
    participant SIM as simulator
    participant T as transfers
    participant LW as ledger-writer
    participant PG as PostgreSQL
    participant RE as risk-engine
    participant LE as limit-engine
    participant UI as dashboard

    SIM->>T: withdrawal (event_id w-1842, event_time)
    T->>LW: olay teslim edilir
    LW->>PG: idempotency_key sim:w-1842 var mı?
    PG-->>LW: yok
    LW->>PG: hot_wallet −0,5 BTC · customer_pool +0,5 BTC
    Note over PG: COMMIT: trigger varlık bazında toplam = 0 doğrular
    LW-->>RE: COMMIT sonrası haber (açık soru 4)
    RE->>PG: yeni bakiyeleri okur
    RE->>LE: LCR ve diğer metrikler (metrics)
    LE-->>UI: eşik aşılmadıysa yalnızca rakamlar güncellenir
```

</details>

**Aynı olay tekrar gelirse** (Redis yeniden teslimi): aynı içerik → yazılmaz (`created=False`); farklı içerik → `IdempotencyConflictError` → dead-letter akışı, operatör incelemesi.

### 2.4 Olay zarfı

Her akıştaki her mesaj aynı zarfı taşır:

| Alan | Açıklama |
|---|---|
| `event_id` | Kaynağın verdiği tekil kimlik |
| `event_type` | `price_tick`, `deposit`, `withdrawal`, `internal_transfer`, `house_trade` … |
| `event_time` | Olayın gerçekleştiği an; sistem saati **hiçbir zaman** kullanılmaz |
| `source` | Olayı üreten (`ingest`, `sim`, …) |
| `payload` | Olay tipine özgü içerik (tutarlar `Decimal`'ın string temsili) |

`idempotency_key = source:event_id`

### 2.5 Zaman modeli: canlı mod ve replay

| | Canlı | Replay |
|---|---|---|
| Olay kaynağı | `ingest` + `simulator` (normal gün) | `simulator` + arşiv |
| Saat | `event_time` ≈ şimdi | `event_time` = 2022 tarihi, 1 gün = 1 dk |
| Yük | ~1 olay/sn | ~1.000 olay/sn (kriz günü) |
| Defterden sonrası | aynı kod | aynı kod |
| Tekrarlanabilir | hayır (canlı veri) | evet: aynı seed → aynı alarm zamanları |

### 2.6 Hesaplama sıklığı (ADR-0002 taslağı)

| Sıklık | Metrikler |
|---|---|
| **Her olayda** (< 2 sn) | TL değerleme ve özsermaye, net açık pozisyon, en büyük karşı taraf payı, HHI, stablecoin fiyatı, gecikmiş çekim kontrolü |
| **Dakikada bir** | Kripto LCR (saate göre), slippage (emir defteri), EWMA volatilite güncellemesi |
| **Saatte bir / talep üzerine** | Tarihsel ve parametrik VaR, ES, stres senaryoları (stres kaybı / özsermaye), what-if (yeni listeleme), haftalık yönetim raporu |

Saatlerin tamamı `event_time`'a göredir: replay'de "saatte bir", simüle edilen saatte bir demektir.

### 2.7 Hata durumları

| Ne bozulur | Sistem ne yapar |
|---|---|
| Consumer çöker | Onaylanmamış olaylar Redis'ten yeniden teslim edilir; idempotency çift yazımı önler |
| Aynı anahtar, farklı içerik | `IdempotencyConflictError` → dead-letter akışı, operatör inceler |
| Redis verisi kaybolur | Postgres tek gerçektir; son fiyatlar ve durum yeniden kurulur |
| Fiyat kaynağı durur | Fiyat bayat işaretlenir; ona dayanan metrik ve alarm da işaretli gösterilir |
| Bir borsada sapma | Medyandan sapan kaynak elenir (ADR-0001) |
| Replay geri kalır | Gruplu commit; replay saati ile olay zamanı arasındaki fark izlenir (NFR-6) |
| Agent hatalı yorum yapar | Rakamlar sistemden gelir; agent'ın yazma ya da aksiyon yetkisi yoktur |

### 2.8 Açık sorular ve önerilen cevaplar

Aşağıdaki cevaplar öneridir; tartışılıp kabul edilince ilgili bölüme veya ADR'ye taşınır. Ayrıntılı soru listesi: [acik-tasarim-sorulari.md](acik-tasarim-sorulari.md).

| # | Soru | Önerilen cevap |
|---|---|---|
| 1 | `risk-engine` ile `limit-engine` ayrı süreç mi? | Ayrı: limitler ve onay akışı zamanla büyük bir modül olur |
| 2 | `trades` akışında ne taşınır? | Yalnızca borsanın kendi envanterine karşı işlemler; müşteriler arası işlem havuz modelinde bilançoyu değiştirmez |
| 3 | Replay'de olay sırası ve determinizm nasıl korunur? | Zaman kesiti (`as_of`): her simüle dakika tamamen işlendikten sonra hesap yapılır |
| 4 | `risk-engine` defterin değiştiğini nasıl öğrenir? | `ledger-writer` COMMIT sonrası haber olayı yayınlar; `risk-engine` bakiyeyi Postgres'ten okur |
| 5 | Yoldaki para hangi hesapta durur? | `assets:in_transit:<lokasyon>`; beklenen süreler lokasyon config'inde |
| 6 | `USDT/TRY` kuru nereden gelir? | Binance `USDTTRY` (canlı + arşiv); eksik aralıkta USD/TRY × USDT/USD |
| 7 | Gruplu commit ne büyüklükte olur? | ~500 olay veya 200 ms, hangisi önce dolarsa |
| 8 | Senaryo, limit ve lokasyonlar nerede tanımlanır? | `config/` altında YAML; kod değişmeden eklenir (NFR-13) |
