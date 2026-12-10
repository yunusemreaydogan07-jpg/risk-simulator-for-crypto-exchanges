# System Design: DemoBorsa Risk Platformu

| Alan | Değer |
|---|---|
| **Durum** | Bölüm 1 kabul edildi · Bölüm 2 (Mimari ve Veri Akışı) uzlaşıyla revize edildi — Hafta 2 uygulamasına hazır |
| **İlişkili** | [RFC-0001](RFC.md) (neden), [PLAN.md](../PLAN.md) (ne zaman), [ADR İndeksi](decisions/README.md), [Tasarım soruları (kapatıldı)](tasarim-sorulari.md) |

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

  Sonuç: Canlı modda yük önemsiz; darboğaz **kriz replay'inde defter yazma hızıdır** (~1.000 olay/sn). Her olayı ayrı commit etmek sınırda kalır; gruplu commit gibi bir çözüm gerekir (karar: [§2.5](#25-zaman-modeli-replay-determinizmi-ve-gruplu-commit); bkz. [tasarım soruları, madde 8](tasarim-sorulari.md)). İleride hacim 5–10 katına çıkarsa aynı soru büyüyerek geri gelir, bu yüzden yazma yolu baştan buna göre tasarlanır.
- **İlk sürüm tek makinede çalışır, ama tek makineye kilitlenmez:** Bileşenler baştan ayrı süreçler olarak tasarlanır ve aralarında yalnızca olay akışı ve veritabanı üzerinden konuşur. İleride yatay ölçeklemeyi (ör. birden fazla consumer, ayrı risk worker'ları) engelleyecek bir karar alınmaz.
- **Hedef rakamlar ilk sürüm içindir:** NFR-4, 6, 10, 11 ve yukarıdaki hacim rakamları kabul edildi; ölçüm sonuçlarına göre ilgili ADR'lerde güncellenebilir.

### 1.4 Sonraki fazlar (şimdilik kapsamda değil)

Proje 8 haftalık planın ötesinde geliştirilecek. Aşağıdakiler bilinçli olarak ertelendi; mimari bunları sonradan eklemeye izin verecek şekilde kurulur.

- **Bakiye mutabakatı:** Defter bakiyesinin karşı tarafın bildirdiği bakiyeyle (banka ekstresi, saklama raporu, zincir üstü bakiye) periyodik karşılaştırılması. Ertelendi çünkü (1) FTX tipi krizlerde bakiye çöküşe kadar doğru görünür, asıl sinyal FR-1.4'teki gecikmiş çekimdir; (2) simülasyon ortamında hem defteri hem dış bakiyeyi aynı kaynak ürettiği için fark yalnızca yapay olarak eklenebilir. Gerçek veri kaynağı (ör. zincir üstü bakiye okuma) eklendiğinde anlamlı hâle gelir.
- **Ödenmemiş müşteri çekim kuyruğu (`withdrawal_requested`):** Müşterinin talep ettiği ama borsanın henüz ödemediği çekimlerin defter dışı bir olay olarak izlenmesi ve LCR paydasına doğrudan girmesi. Ertelendi çünkü ilk sürümde LCR paydası model tabanlıdır (`α × customer_pool`) ve simülatörün kriz çekim dalgası (5×) gerçek `withdrawal` olayları olarak hem payı hem paydayı zaten düşürür; yani bank run sinyali bu kuyruk olmadan da görünür. Talep–ödeme arasındaki gecikmenin kendisi ayrı bir sinyal olarak istendiğinde eklenir.

---

## 2. Mimari ve Veri Akışı

> **Durum: Çekirdek mimari kesinleşti.** Bu bölüm, gereksinimlerden yola çıkılarak tartışılan ve uzlaşıyla kabul edilen mimaridir; [tasarim-sorulari.md](tasarim-sorulari.md) içindeki 1–9 numaralı soruların tamamı burada karara bağlanmıştır (§2.8). Kesinleşen şey **yapıdır**: süreçler, akışlar, sahiplik, zaman modeli ve muhasebe sözleşmesi. Sayısal parametreler (eşikler, `α`, SLA süreleri, batch boyutu, `max_tranche`) Hafta 2–8 boyunca ilgili ADR'lerde ölçüme göre kalibre edilir; kalibrasyon bu yapıyı değiştirmez.

Olay güdümlü tek kod tabanı, ayrı süreçler. PostgreSQL defteri **tek doğruluk kaynağıdır**; Redis Streams olayları taşır ve kaybolursa Postgres'ten yeniden kurulur. Darboğaz kriz replay'inde defter yazımıdır (~1.000 olay/sn); çözüm ön doğrulamalı gruplu commit (§2.5). Replay determinizmi akış içi `epoch_end` bariyerleri ve `ledger_committed` watermark'ı ile sağlanır. AI agent yalnızca okur ve önerir; para hareketi niteliğindeki her aksiyon insan onayından geçer.

### 2.1 Genel bakış

![Mimari: bileşenler ve veri akışı](diagrams/mimari.svg)

<details>
<summary>Aynı diyagramın Mermaid sürümü (12 bileşen, 8 Redis akışı; kesikli oklar yalnızca replay — SVG'de tek veri yolu olan SSE bağlantısı Mermaid'de 4 ayrı ok olarak açılır)</summary>

```mermaid
flowchart LR
    EX["Binance · OKX<br/>canlı fiyat, emir defteri"]
    AR[("data.binance.vision<br/>+ kriz senaryo YAML")]
    ING["ingest<br/>fiyat çeker, medyan alır,<br/>sapan kaynağı eler"]
    SIM["simulator<br/>normal gün + kriz senaryoları;<br/>replay'de fiyatı da yayınlar"]

    subgraph RS["Redis Streams"]
        subgraph RIN["Giriş akışları"]
            P[["prices"]]
            T[["transfers"]]
            TR[["trades"]]
        end
        subgraph ROUT["Türetilmiş akışlar"]
            LC[["ledger_committed"]]
            M[["metrics"]]
            B[["breaches"]]
            APR[["approvals"]]
            DLQ[["dlq"]]
        end
    end

    LW["ledger-writer<br/>olay → yevmiye, idempotent,<br/>gruplu commit"]
    PG[("PostgreSQL<br/>defter + transferler + snapshot,<br/>ihlal, aksiyon, not geçmişi")]
    RE["risk-engine<br/>TL değerleme, anlık metrikler,<br/>periyodik VaR/ES ve stres"]
    LE["limit-engine<br/>yeşil / sarı / kırmızı,<br/>ihlal + aksiyon önerisi"]
    AGR["agent-runner (AI agent)<br/>kırmızıda not yazar;<br/>LLM araçları salt-okunur"]
    API["api (FastAPI)<br/>okuma uçları + SSE,<br/>onay ve not kaydı"]
    UI["dashboard (Next.js)<br/>izleme + insan onayı"]

    EX --> ING
    AR -.-> SIM
    ING --> P
    SIM -.-> P
    SIM --> T
    SIM --> TR
    T --> LW
    TR --> LW
    LW -- "defter · transferler · watermark" --> PG
    LW --> LC
    LW --> DLQ
    P --> RE
    LC -- "deltas" --> RE
    PG -- "kurtarma / mutabakat" --> RE
    RE --> M
    RE -- "snapshot'lar" --> PG
    M --> LE
    LE --> B
    LE <-- "ihlal · aksiyon (açılışta okur)" --> PG
    B --> AGR
    AGR -- "salt-okunur araçlar · not kaydı" --> API
    API <-- "okur · onay/not yazar" --> PG
    API --> APR
    APR --> LE
    LC & M & B & DLQ -- "XREAD → SSE" --> API
    API <--> UI
    LC -. "geri basınç" .-> SIM

    classDef truth fill:#fde68a,stroke:#92400e,color:#111;
    classDef stream fill:#e0f2fe,stroke:#0369a1,color:#111;
    class PG truth;
    class P,T,TR,LC,M,B,APR,DLQ stream;
```

</details>

**Lejant:** sarı = tek doğruluk kaynağı · kesikli çerçeve = dış kaynak/dosya · mavi = Redis akışı · kesikli ok = yalnızca replay modunda kullanılan yol. Ana olay akışını sade tutmak için akış dışı iki yardımcı yol diyagramda ayrı ok olarak çizilmez: canlıda `ingest`'in kurtarma amaçlı PG `price_ticks` yazması (§2.2, §2.6) ve `risk-engine`'in son fiyatları Redis `px:last` hash önbelleğine yazıp `api`'nin oradan okuması (§2.2, §2.6).

**Defter değişikliği bildirimi:** Taslaktaki "`ledger-writer`, `risk-engine`'e defter değişikliğini nasıl haber verir?" sorusu `ledger_committed` akışıyla çözüldü. `ledger-writer` her batch'in `COMMIT`'inden sonra bu akışa batch'in watermark'ını ve bakiye deltalarını yazar; `risk-engine` bakiyeleri bellekte artımlı günceller ve Postgres'i yalnızca açılışta, kurtarmada ve periyodik mutabakatta okur (§2.5).

**Ana prensip:** Canlı mod ile replay modu arasındaki **tek fark olayların kaynağıdır** (canlıda fiyatları `ingest`, replay'de `simulator` yayınlar) ve watermark'ın nasıl ilerlediğidir (canlıda heartbeat, replay'de simüle dakika sonu; §2.5). Akışlardan sonraki her şey iki modda da aynı koddur. Böylece FTX replay'inde test edilen şey, canlıda çalışacak kodun kendisidir.

**Çift yazım kuralı:** Postgres'e yazmak ile Redis'e `XADD` etmek atomik değildir. Her yazıcı **önce Postgres'e yazar, sonra `XADD` eder**; çökme sonrası yeniden başlarken son kalıcı durumu Postgres'ten okuyup gerekirse yeniden yayınlar. Tüm tüketiciler idempotent olduğu için tekrar yayın güvenlidir.

### 2.2 Süreçler, Redis Streams ve PostgreSQL sahipliği

#### Süreçler

| Süreç | Ne okur | Ne yapar | Ne yazar |
|---|---|---|---|
| `ingest` | Binance/OKX API | Varlık/USDT fiyatlarını ve `USDT/TRY` kurunu çeker, medyanını alır, sapan kaynağı eler; emir defteri derinliği; canlıda heartbeat bariyeri basar. **TL hesaplamaz.** | `prices`; PG `price_ticks` |
| `simulator` | Arşiv + senaryo YAML + `config/`; `ledger_committed` (geri basınç) | Normal gün ve kriz olaylarını `event_time` sırasıyla üretir; replay'de her simüle dakika sonunda her akışa `epoch_end`, canlıda `heartbeat` yazar; replay'de tarihsel fiyatları yayınlar; `ledger_committed` watermark'ına göre geri basınç uygular | `prices` (replay), `transfers`, `trades` |
| `ledger-writer` | `transfers`, `trades` | Olayı yevmiye kaydına çevirir; ön doğrulama, idempotency, gruplu commit; transfer durum makinesini yevmiyeyle aynı transaction'da günceller | PG defter, `internal_transfers`, `ledger_watermarks`; `ledger_committed`, `dlq` |
| `risk-engine` | `prices`, `ledger_committed`; PG (açılış/kurtarma/mutabakat) | Epoch kapanınca TL değerleme ve metrikleri hesaplar; periyodik VaR/ES ve stres; bayatlık yayılımı; son fiyatları Redis `px:last`'e yansıtır | `metrics`; Redis `px:last`; PG `price_snapshots`, `metric_snapshots` |
| `limit-engine` | `metrics`, `approvals`; PG `limit_breaches`, `action_requests` (açılış/kurtarma) | `config/limits.yaml` eşiklerini `as_of` sırasıyla kontrol eder (tekrar/geç mesajı atlar, bayat metrik iyileştiremez, histerezis); renk değişince ihlal ve kötüleşmede aksiyon önerisi üretir (yalnızca `alert` otomatik, diğerleri `PENDING_APPROVAL`); onay/ret gelince kararı PG'den okuyup aksiyonu `MITIGATED`/`REJECTED` yapar, hiçbir şey icra etmez; yeniden başlatmada mevcut renk durumlarını bu iki tablodan kurar, son geçiş grubunu yeniden yayınlar ve karara bağlanmış bekleyen talepleri uzlaştırır (NFR-7; [ADR-0004](decisions/0004-otomatik-aksiyon-ve-insan-onayi.md)) | `breaches`; PG `limit_breaches`, `action_requests` |
| `agent-runner` | `breaches`; api'nin salt-okunur uçları | Kırmızı ihlalde LLM'i çalıştırır; *Neden → Etki → Öneri* notu üretir; nottaki her rakamı araç çıktılarına karşı doğrular. Haftalık yönetim kurulu raporu (`python -m agent.board_report`, FR-7.3) ve haberlere dayalı senaryo önerisi (`python -m agent.scenario_suggest`, FR-7.4) aynı kurallarla çalışan ayrı komutlardır: rakamlar api'den, yorum AI'dan; öneriler uygulanmaz ([ADR-0007](decisions/0007-ai-agent-yetki-siniri.md)) | api `POST /internal/notes` (PG'ye api yazar) |
| `api` | PG; `ledger_committed`, `metrics`, `breaches`, `dlq` (XREAD); Redis `px:last` (son fiyatlar) | Salt-okunur oturumlarla okuma uçları (`/limits`, `/breaches`, `/actions` dahil); SSE canlı yayın; onay/ret ve not kaydı; `/health` (lag, son fiyat yaşı, dlq sayısı). Onay/retin tek yazma yolu `POST /actions/{id}/decision`'dır: ayrı bir yazma bağlantısıyla (`DecisionWriter`) yalnızca karar alanlarını tek sabit `UPDATE` ile yazar (gerekçe zorunlu; zaten karara bağlanmış, süresi dolmuş ya da onay gerektirmeyen talepte 409), ardından `approvals`'a yayınlar. İkinci ve son yazma tutamağı `NoteWriter`'dır: `POST /internal/notes` (agent süreçlerinin not kanalı, LLM aracı değil; isteğe bağlı `X-Internal-Token` / `AGENT_INTERNAL_TOKEN`) `agent_notes`'a tek sabit `INSERT` ile yalnızca ekleme yapar ([ADR-0007](decisions/0007-ai-agent-yetki-siniri.md)) | PG `action_requests` (karar alanları), `agent_notes`; `approvals` |
| `dashboard` | `api` | Risk ekibinin ekranı; onay/ret buradan verilir | — |

**`agent-runner` ve NFR-9 güvencesi:** İki katman bilinçli olarak ayrılmıştır.

1. **LLM'e verilen araçlar** yalnızca api'nin salt-okunur uçlarıdır (`get_exposure`, `get_limit_breach`, `get_price_history`, `get_news`). LLM'in eline yazma, onay veya para hareketi yapan hiçbir araç verilmez.
2. **Notu kaydeden, LLM değil `agent-runner` sürecinin kendi kodudur.** LLM çıktısını alır, sayı doğrulamasından geçirir ve `POST /internal/notes` ucuna yazar. Bu uç LLM'e araç olarak açılmaz ve yalnızca not ekleyebilir.

`agent-runner`'ın veritabanı bağlantısı yoktur. Böylece "agent aksiyon almaz" kuralı bir sözden çıkıp tasarımın kendisine yerleşir.

#### Redis Streams sözleşmeleri

| Akış | Üretici | Tüketici grubu | İçerik |
|---|---|---|---|
| `prices` | `ingest` (canlı), `simulator` (replay) | `cg:risk` (api bu akışı okumaz; son fiyatları Redis `px:last` hash'inden alır, §2.6) | `price_tick` (varlık/USDT, `USDT/TRY`), emir defteri derinlik özeti, `epoch_end`, canlıda `heartbeat` |
| `transfers` | `simulator` | `cg:ledger` | `deposit`, `withdrawal`, `transfer_initiated`, `transfer_settled`, `transfer_failed_reversal`, `epoch_end`, canlıda `heartbeat` |
| `trades` | `simulator` | `cg:ledger` | `house_trade` (iç ve dış venue), `epoch_end`, canlıda `heartbeat` |
| `ledger_committed` | `ledger-writer` | `cg:risk`, `cg:sim` (geri basınç); api XREAD | `batch_seq`, `prev_watermark`, `watermark`, sayımlar, `max_entry_id`, `deltas` (§2.5) |
| `metrics` | `risk-engine` | `cg:limits`; api XREAD | Epoch başına **tek** mesaj: `as_of`, tüm metrikler, `stale_inputs`, `price_snapshot_id` |
| `breaches` | `limit-engine` | `cg:agent`; api XREAD | `limit_breach`: durum geçişi, değer, eşik, önceki/yeni renk, aksiyon önerileri, `as_of` ve snapshot referansları (`event_id = breach:<run_id>:<limit_id>:<as_of>`); `action_status_changed`: aksiyon durum değişimi (`PENDING_APPROVAL → MITIGATED / REJECTED / EXPIRED`) |
| `approvals` | `api` (PG'ye yazdıktan sonra) | `cg:limits` | `action_decision`: `action_request_id`, karar, `decided_by`, `decided_at`, gerekçe, `decision_as_of` (PG doğruluk kaynağıdır; mesaj kaybolursa `limit-engine` açılışta PG'den uzlaştırır) |
| `dlq` | `ledger-writer` (ve diğer tüketiciler) | operatör; api XREAD + `/health` | Orijinal zarf, sınıf (`validation`, `conflict`, `poison`, `late`), hata, teslim sayısı |

**Ortak tüketim ve saklama politikası:**

- **Teslim:** En az bir kez. Tüketici işi bitirip kalıcı hâle getirdikten sonra `XACK` eder.
- **Sahipsiz mesaj:** Ölü tüketicinin bekleyen mesajları `XAUTOCLAIM` ile devralınır (min-idle varsayılanı 30 sn). Teslim sayısı `N`'yi (varsayılan 5) aşan mesaj `dlq(poison)` olur ve ack edilir.
- **Trim:** `XADD MAXLEN` kullanılmaz, çünkü tüketici gruplarına bakmadan okunmamış olayları silebilir. Periyodik görev her akışı, o akıştaki **en yavaş grubun ack ettiği ID'nin** altından `XTRIM MINID` ile kırpar. Grupsuz okuyan api trim hesabına katılmaz; SSE istemcisi `Last-Event-ID` ile döner, ID kırpılmışsa api son durumu PG'deki snapshot'lardan verir.

#### PostgreSQL okuma/yazma sahipliği

`W` = yazar (tek sahip), `R` = okur, `—` = erişmez. Her tablonun tek yazıcısı vardır; `action_requests` istisnadır ve satır içinde alan bazında bölünür.

| Tablo / nesne | `ledger-writer` | `risk-engine` | `limit-engine` | `api` | `ingest` | `agent-runner` |
|---|---|---|---|---|---|---|
| `accounts` (seed/config yükleyicisi yazar) | R | R | — | R | — | — |
| `journal_entries`, `postings` | **W** | R | — | R | — | — |
| `internal_transfers` | **W** | R | — | R | — | — |
| `ledger_watermarks` | **W** | R | — | R | — | — |
| `price_ticks` | — | R | — | R | **W** | — |
| `price_snapshots`, `metric_snapshots` | — | **W** | R | R | — | — |
| `limit_breaches` | — | — | **R/W** (açılış/kurtarma okuması) | R | — | — |
| `action_requests` | — | — | **R/W** (öneri, durum; açılış/kurtarma okuması) | **W** (karar alanları) | — | — |
| `agent_notes` | — | — | — | **W** | — | — (api üzerinden) |

`simulator` ve `dashboard` Postgres'e bağlanmaz.

### 2.3 Örnek akışlar

![Örnek akışlar: fiyat düşüşü, müşteri çekimi ve krizde gecikmiş çekim](diagrams/akislar.svg)

#### Akış A — BTC fiyatı %5 düştü (canlı mod)

1. **`ingest`:** 3 kaynaktan `BTC/USDT` alır; medyan **95.000**, sapma yok. Ayrıca `USDT/TRY = 35,00`. İkisini de `prices`'a yazar. `ingest` **TL hesaplamaz**.
2. **`risk-engine`:** Son fiyatları bellekte günceller; deftere dokunmaz. Heartbeat watermark'ı epoch'u kapatınca hesap başlar.
3. **TL değerleme:** `95.000 × 35,00 = 3.325.000 TL/BTC`. House'taki 10 BTC **35,0 → 33,25 mn TL**; özsermaye **77,75 → 76,0 mn TL**. Müşterilerin 300 BTC'si özsermayeyi etkilemez (o risk müşterinindir).
4. **Metrikler:** Net pozisyon, en büyük pay, HHI vb. `as_of` ve `price_snapshot_id` ile tek bir `metrics` mesajı olarak yayınlanır.
5. **`limit-engine`:** Eşikleri kontrol eder; renk değişmediyse `breaches`'a olay yazmaz.
6. **`dashboard`:** api, `metrics`'i SSE ile iletir; uçtan uca p95 `< 2 sn`.

#### Akış B — Müşteri 0,5 BTC çekti (canlı veya replay, aynı yol)

```mermaid
sequenceDiagram
    participant SIM as simulator
    participant T as transfers
    participant LW as ledger-writer
    participant PG as PostgreSQL
    participant LC as ledger_committed
    participant RE as risk-engine
    participant LE as limit-engine
    participant UI as dashboard

    SIM->>T: withdrawal (event_id w-1842, event_time, 0,5 BTC @ hot_wallet)
    T->>LW: olay teslim edilir (cg:ledger)
    Note over LW: ön doğrulama: ≥2 bacak, varlık bazında Σ=0, Decimal, hesap kodu
    LW->>PG: INSERT … ON CONFLICT (idempotency_key) DO NOTHING (payload_hash ile)
    LW->>PG: hot_wallet −0,5 BTC · customer_pool +0,5 BTC
    Note over PG: COMMIT: trigger kayıt bazında Σ=0 doğrular; ledger_watermarks aynı tx'te
    LW->>LC: {batch_seq, prev_watermark, watermark, deltas}
    LW->>T: XACK
    LC->>RE: deltas → bellekteki bakiyeler güncellenir
    Note over RE: LCR = H/(αL): pay (1−h)·ΔW, payda α·ΔW azalır; H/L < 1−h iken oran düşer
    RE->>LE: metrics (as_of = epoch E)
    LE-->>UI: eşik aşılmadı → breaches yok, yalnızca rakamlar SSE ile güncellenir
```

**LCR etkisi (Hafta 4'te haircut ile güncellendi):** `LCR = H / (α·L)`. Burada `H` 24 saatte erişilebilir likit varlık (varlık ve erişim katmanı haircut'ları uygulanmış), `L` müşteri yükümlülüğü (tam değer), `α` stres çekim oranıdır ([ADR-0008](decisions/0008-sentetik-likidite-ve-slippage.md)). Haircut'ı `h` olan bir varlıkla ödenen `ΔW` tutarındaki çekimde pay `(1−h)·ΔW`, payda `α·ΔW` azalır:

$$\frac{H-(1-h)\Delta W}{\alpha(L-\Delta W)} < \frac{H}{\alpha L} \iff \frac{H}{L} < 1-h$$

Yani çekim LCR'yi **`H/L < 1−h` olduğu sürece** düşürür. Haircut'sız varlıklarda (`TRY`, `h = 0`) bu koşul `H < L`'ye indirgenir ve gerçekçi her bilançoda sağlanır. Neredeyse tam rezervli seed bilançosunda (`H/L ≈ 0,973`) ise `h = %5` olan BTC çekimi LCR'yi ihmal edilebilir ölçüde **yükseltir**: haircut'la (indirimli) sayılan bir varlıkla tam değerli bir borç kapanmıştır. Bank run sinyali bu yüzden ağırlıkla stablecoin/TL çekimlerinden, sıcak cüzdan tükenmesinden ve `in_transit`'e giren beslemelerden gelir; bunlar oranı düşürür. Örnek (yalnızca açıklama amaçlı, haircut'sız `h = 0` TL çekimi; gerçek `α`, `H` ve haircut'lar ADR-0008'dedir): `H = 378 mn TL`, `L = 2.043 mn TL`, `α = %10`, `ΔW = 1,75 mn TL` için LCR **1,850 → 1,843**. Eşik aşılmadığından yalnızca rakamlar güncellenir. Tek çekimde küçük görünen bu düşüşün birikmesi bank run'ın ta kendisidir; bu yüzden LCR her epoch'ta hesaplanır (§2.6).

**Aynı olay tekrar gelirse** (Redis yeniden teslimi): `ON CONFLICT` satır döndürmez. `payload_hash` aynıysa olay duplicate'tir, yazılmaz ve ack edilir. Farklıysa `dlq(conflict)` olur ve operatör inceler (§2.5).

#### Akış C — Krizde gecikmiş çekim / FTX senaryosu (FR-1.4, FR-6, FR-7)

1. **`simulator`:** `transfer_initiated` (`correlation_id = t-ftx-01`): `offshore_ftx → hot_wallet`, **3.000.000 USDT**, `expected_by = initiated_at + 30 dk` (rota SLA'sı).
2. **`ledger-writer`:** `offshore_ftx −3M USDT` · `assets:in_transit:offshore_ftx +3M USDT`; `internal_transfers` durumu `INITIATED`. Karşı taraf atfı kaynakta kaldığı için **FTX maruziyeti değişmez: 192,50 mn TL, özsermayenin 2,48 katı**. FR-1.4 gereği 105 mn TL (3M × 35) bu andan itibaren LCR payına girmez ve dashboard'da "beklenen varışlar" listesinde görünür.
3. **Dondurma şoku:** Senaryo `transfer_settled` üretmez. Watermark `expected_by`'ı geçince `risk-engine` transferi **`OVERDUE`** olarak türetir (yevmiye yazılmaz). Kalem "beklenen varışlar"dan çıkar ve gecikmiş çekim sinyaline dönüşür. Kaynak karşı taraf `frozen` şüphelisi sayılır: `offshore_ftx`'teki kalan bakiye de LCR payından düşer ve stres hesabında karşı taraf temerrüdü senaryosu devreye girer.
4. **`limit-engine`:** *Stres kaybı / özsermaye* eşiği aşıldı → **KIRMIZI**. Bu, `config/limits.yaml`'daki `stress.worst_loss_to_equity` limitidir (saatlik `stress` metriği; SARI 0,5, KIRMIZI 1,0). Metrik sinyal ağırlıklıdır ([ADR-0006](decisions/0006-stres-altinda-korelasyon.md)): seed'de uyarısız FTX temerrüdü 0,10 ağırlıkla ≈ 0,248 (YEŞİL) sayılır; `offshore_ftx` dondurulunca ya da `OVERDUE` transferin sahibi olunca ağırlık 1,0'a çıkar ve metrik ≈ 2,48 olur (KIRMIZI). FTT düşüşü (`token_drop`) ağırlığı dondurmadan önce 0,50/0,80'e çekerek sarı/kırmızı erken uyarı üretir. LCR düşer (gecikmiş çekim ve dondurulan `offshore_ftx` bakiyesi paydan çıkar) ve destekleyici sinyal olarak ihlal kaydına eklenir; ancak FTX tipi bir **karşı taraf** çöküşünde kırmızıyı LCR değil özsermayeye oranlı stres kaybı tetikler (RFC §5 tasarım notu: FTX maruziyeti toplam varlığın %9'u ama özsermayenin 2,48 katı). LCR'nin asıl görevi toplu çekim dalgasını (bank run) yakalamaktır. Hafta 4 parametreleriyle seed LCR'si ≈ 4,9 olduğundan FTX dondurması tek başına LCR'yi 1,0'ın altına indirmez; `α`, haircut'lar ve erişim katmanı kuralları Hafta 6'da FTX replay'i üzerinde ölçülerek kalibre edilir ([ADR-0008](decisions/0008-sentetik-likidite-ve-slippage.md)). `limit_breaches` kaydı: `as_of`, değer, eşik, önceki/yeni durum, `price_snapshot_id`, `ledger_watermark`. "`offshore_ftx`'e yeni transferleri durdur" önerisi `action_requests`'e **`PENDING_APPROVAL`** durumunda yazılır (otomatik uyarı ise `NOTIFIED`) ve `breaches`'a yayınlanır; limitin dışarıdan görünen durumu bu sırada **`RED_PENDING_APPROVAL`**'dır (renk + bekleyen onaydan türetilir, ayrı saklanmaz).
5. **`agent-runner`:** `get_limit_breach`, `get_exposure`, `get_price_history`, `get_news` araçlarını çağırır ve *Neden → Etki → Öneri* notu üretir. **Sayı doğrulaması:** nottaki her rakam araç çıktılarında birebir bulunmak zorundadır; bulunmazsa not reddedilir ve yeniden üretilir. Geçen not `POST /internal/notes` ile kaydedilir.
6. **`dashboard`:** Risk sorumlusu ihlali, notu ve öneriyi görür. Onaylar veya reddeder; gerekçe zorunludur.
7. **`api`:** Kararı `action_requests`'e yazar (kim, ne zaman, neden, hangi `as_of`), ardından `approvals` akışına yayınlar. `limit-engine` aksiyonu **`MITIGATED`** (ya da `REJECTED`) durumuna geçirir. Onay bile hiçbir şeyi icra etmez; yalnızca kararı kaydeder. Aksiyon durumları `NOTIFIED` / `PENDING_APPROVAL` / `MITIGATED` / `REJECTED` / `EXPIRED`'dır; limit KIRMIZI'dan karar verilmeden çıkarsa bekleyen talep `EXPIRED` olur. Ayrıntılar: [ADR-0004](decisions/0004-otomatik-aksiyon-ve-insan-onayi.md).

Replay'de 5. ve 6. adımlar determinizm sözleşmesinin dışındadır: agent kapalı ya da mock'lu çalışır, onay/ret kararları senaryo YAML'ından scriptlenir. Kırmızı alarmın zamanı (4. adım) ise deterministiktir.

```mermaid
sequenceDiagram
    participant SIM as simulator
    participant LW as ledger-writer
    participant PG as PostgreSQL
    participant RE as risk-engine
    participant LE as limit-engine
    participant AG as agent-runner
    participant API as api
    participant UI as dashboard

    SIM->>LW: transfer_initiated t-ftx-01 (3M USDT, expected_by = +30 dk)
    LW->>PG: offshore_ftx −3M · in_transit:offshore_ftx +3M · INITIATED
    LW->>RE: ledger_committed (deltas)
    Note over RE: FTX maruziyeti 192,50 mn TL (2,48× özsermaye) değişmez;<br/>105 mn TL LCR payında 0 (FR-1.4), "beklenen varışlar"da
    Note over SIM: dondurma şoku: transfer_settled üretilmez
    RE->>RE: watermark > expected_by → OVERDUE (türetilmiş, yevmiye yok)
    RE->>LE: metrics: stres kaybı / özsermaye eşik üstü · LCR düşer (destekleyici)
    LE->>PG: limit_breaches + action_requests (PENDING_APPROVAL → limit RED_PENDING_APPROVAL)
    LE->>AG: breaches (KIRMIZI)
    AG->>API: salt-okunur araçlar (get_limit_breach, get_exposure, …)
    AG->>API: POST /internal/notes (sayı doğrulamalı not)
    API-->>UI: SSE: ihlal + not + öneri
    UI->>API: onay (decided_by, gerekçe)
    API->>PG: action_requests karar alanları
    API->>LE: approvals
    LE->>PG: action_requests → MITIGATED
```

### 2.4 Ortak olay zarfı, idempotency_key ve yevmiye eşleme sözleşmesi

#### Olay zarfı

Her akıştaki her mesaj aynı zarfı taşır:

| Alan | Açıklama |
|---|---|
| `event_id` | Kaynağın verdiği tekil kimlik; yaşam döngüsü olaylarında `t-77.initiated`, `t-77.settled` gibi |
| `event_type` | `price_tick`, `deposit`, `withdrawal`, `transfer_initiated`, `transfer_settled`, `transfer_failed_reversal`, `house_trade`, `epoch_end`, `heartbeat` … |
| `event_time` | Olayın gerçekleştiği an; iş mantığı sistem saatini **hiçbir zaman** kullanmaz |
| `source` | Olayı üreten (`ingest`, `sim`, …) |
| `schema_version` | Payload şemasının sürümü |
| `seq` | Kaynak başına monoton artan sayaç; eşit `event_time` için sıralamayı belirler |
| `correlation_id` | Bir transferin yaşam döngüsü olaylarını bağlar (`transfer_id`) |
| `run_id` | Senaryo + seed + kod sürümü; replay izolasyonu ve denetim izi |
| `emitted_at` | Yalnızca gecikme ölçümü için (NFR-4); hiçbir iş kararında kullanılmaz |
| `payload` | Olay tipine özgü içerik; tutarlar `Decimal`'ın string temsili |

- **`idempotency_key = source:event_id`.** Defter bu anahtarla `UNIQUE`'tir. Aynı anahtar ve aynı içerik → yazılmaz. Aynı anahtar ve farklı içerik → `dlq(conflict)`.
- **Replay izolasyonu:** Her replay çalıştırması kendi veritabanında/şemasında koşar ve `seed.yaml` ile başlatılır. Paylaşılan Redis'te de izolasyon gerekir: akış anahtarları ve tüketici grupları `run_id` önekiyle ayrılır (ör. `{run_id}:transfers`) ya da koşu başında önceki replay'in akış mesajları ve grup offset'leri temizlenir. Aynı veritabanında ikinci çalıştırma tüm olayları duplicate sayıp **sessizce hiçbir şey yazmaz**; eski Redis mesajları ise yeni koşunun watermark'ını kirletir. Bu yüzden izolasyon zorunludur.
- `price_tick` deftere girmez; `(source, asset, event_time)` ile tekilleştirilir.

#### Olay → yevmiye eşlemesi

İşaret kuralı ADR-0003'tür: `asset` hesabında `+` artış, `liability`/`equity` hesabında `−` artış demektir. Her satır, her varlık için ayrı ayrı `Σ = 0`'dır.

| Olay | Bacaklar | Not |
|---|---|---|
| `genesis` | `seed.yaml` `initial_postings` | Başlangıç bilançosu |
| `deposit` X @ L | `L +X` · `liabilities:customer_pool −X` | Varlık ve müşteri borcu artar |
| `withdrawal` X @ L | `L −X` · `liabilities:customer_pool +X` | Varlık ve müşteri borcu azalır (RFC örneğiyle aynı) |
| `transfer_initiated` S → D | `S −X` · `assets:in_transit:<ref> +X` | `<ref>` atıf kuralına göre seçilir (aşağıda) |
| `transfer_settled` | `assets:in_transit:<ref> −X` · `D +X` | Transfer tamamlandı |
| ↳ ağ ücreti `f` ile | `assets:in_transit:<ref> −X` · `D +(X−f)` · `equity:house_inventory +f` | Ücret özsermayeyi düşürür |
| `transfer_failed_reversal` | `assets:in_transit:<ref> −X` · `S +X` | Para kaynağa iade edilir; zarar yazımı ayrı bir olaydır (sonraki faz) |
| `house_trade`, iç venue (müşteri 1 BTC'yi house'a 3.500.000 TL'ye satar) | BTC: `customer_pool +1` · `house_inventory −1`; TRY: `customer_pool −3.500.000` · `house_inventory +3.500.000` | Fiziksel varlık değişmez; house'un net BTC pozisyonu +1 |
| `house_trade`, dış venue (`mm_1`'de 1 BTC → 100.000 USDT hedge satışı) | BTC: `assets:mm_1 −1` · `house_inventory +1`; USDT: `assets:mm_1 +100.000` · `house_inventory −100.000` | Karşı taraftaki varlık kompozisyonu değişir |

- **`trades` akışı** yalnızca house'a karşı işlemleri taşır. Müşteriler arası işlemler havuz modelinde bilançoyu değiştirmez.
- `house_trade` payload'ı `venue` (`internal` | `mm_1` | `offshore_ftx` …), `base_amount` ve `quote_amount` taşır. Yuvarlama üreticide bir kez yapılır; defter çarpma yapmaz.

#### Yoldaki varlıklar (`in_transit`) ve karşı taraf atfı

**Kural:** Para yoldayken maruziyet, parayı **o anda kontrol edene** atfedilir. `assets:in_transit:<ref>` hesaplarının `access_tier`'i `in_transit`'tir ve `counterparty_ref` kolonu risk sahibini gösterir.

| Rota | Risk sahibi (`counterparty_ref`) | Hesap |
|---|---|---|
| karşı taraf → kendi (ör. `offshore_ftx → hot_wallet`) | **kaynak** | `assets:in_transit:offshore_ftx` |
| kendi → karşı taraf (ör. `hot_wallet → mm_1`) | **hedef** | `assets:in_transit:mm_1` |
| karşı taraf → karşı taraf | **kaynak** (para henüz serbest bırakılmadı) | `assets:in_transit:<kaynak>` |
| kendi → kendi (ör. `cold_wallet → hot_wallet`) | yok (`self`) | `assets:in_transit:self` |

Karşı taraf maruziyeti, en büyük pay ve HHI `COALESCE(counterparty_ref, code)` ile gruplanır. Böylece FTX çekimi dondurduğunda FTX maruziyeti kağıt üzerinde düşmez.

**Likidite (FR-1.4):** `in_transit` bakiyesi LCR payında **her zaman 0** sayılır. Rutin transferlerin yanlış alarm üretmemesi (NFR-10) muhasebe değiştirilerek değil operasyonla sağlanır:

- **Dilimli transfer:** `config/locations.yaml` içinde rota başına `max_tranche` tanımlanır. Simülatörün normal gün rebalance politikası bu sınırı aşmaz. Dilim, transfer süresince LCR'nin yeşil bantta kalacağı şekilde seçilir. NFR-10 testinde rebalance kaynaklı alarm çıkarsa değişen şey FR-1.4 değil `max_tranche` olur.
- **"Beklenen varışlar" merdiveni:** Dashboard ve agent, LCR oranının yanında gecikmemiş `in_transit` kalemlerini `expected_by` zamanlarıyla gösterir. Bu liste orana girmez, yalnızca bağlam verir. `OVERDUE` olan kalem listeden çıkar ve gecikmiş çekim sinyaline dönüşür.

#### `internal_transfers` durum makinesi

```mermaid
stateDiagram-v2
    [*] --> INITIATED: transfer_initiated (yevmiye)
    INITIATED --> SETTLED: transfer_settled (yevmiye)
    INITIATED --> OVERDUE: watermark > expected_by
    INITIATED --> FAILED_REVERSED: transfer_failed_reversal (yevmiye)
    OVERDUE --> SETTLED: geç varış (yevmiye)
    OVERDUE --> FAILED_REVERSED: transfer_failed_reversal (yevmiye)
    SETTLED --> [*]
    FAILED_REVERSED --> [*]
    note right of OVERDUE
        Türetilmiş durum: tabloya yazılmaz,
        yevmiyesi yoktur; expected_by < as_of
        sorgusuyla bulunur.
    end note
```

- `internal_transfers` satırı yevmiye kaydıyla **aynı transaction'da** yazılır ve güncellenir. Kalıcı durumlar yalnızca `INITIATED`, `SETTLED` ve `FAILED_REVERSED`'dir.
- `OVERDUE` zamanlayıcıyla değil watermark sorgusuyla bulunur; bu yüzden deterministiktir.
- `expected_by = f(initiated_at, rota SLA'sı, takvim)`. SLA'lar ve TR mesai/tatil takvimi `config/locations.yaml` içinde `event_time`'a göre tanımlanır (ör. soğuk cüzdan ~6 saat, yurt dışı borsa ~30 dk, banka mesai dışında bir sonraki iş günü).
- **Test edilecek değişmez:** Her `(ref, asset)` için açık transferlerin toplamı, `as_of` anındaki `assets:in_transit:<ref>` bakiyesine eşittir.

### 2.5 Zaman Modeli, Replay Determinizmi ve Gruplu Commit

#### Canlı ve replay

| | Canlı | Replay |
|---|---|---|
| Olay kaynağı | `ingest` + `simulator` (normal gün) | `simulator` + arşiv |
| Saat | `event_time` ≈ şimdi | `event_time` = 2022 tarihi, 1 gün = 1 dk |
| Watermark nasıl ilerler | `heartbeat` bariyerleri (250–500 ms) | Her simüle dakika sonunda `epoch_end` |
| Batch yazma tetikleyicisi | 500 olay, 200 ms veya `heartbeat` bariyeri, hangisi önce gelirse | `epoch_end` bariyeri gelince hemen |
| Yük | ~1 olay/sn | ~1.000 olay/sn (kriz günü) |
| Defterden sonrası | aynı kod | aynı kod |
| Tekrarlanabilir | hayır (canlı veri) | evet: aynı seed → aynı alarm zamanları |

#### Determinizm: bariyer ve watermark

Bakiye sorgusu (`event_time <= as_of`) yazılma sırasından bağımsızdır. Bu yüzden determinizm sorunu aslında bir **eksiksizlik** sorunudur: E anı hesaplanırken E'ye kadarki tüm olayların yazılmış olması gerekir. Tasarım:

1. **Epoch = 1 simüle dakika** (`epoch_seconds = 60`, config parametresi). Dakikalık mumlarla 1:1 örtüşür. Replay'de bir epoch ≈ 41,7 ms duvar saati eder; kriz zirvesinde epoch başına ~42 olay düşer.
2. **Akış içi bariyer:** `simulator` olayları `event_time` sırasıyla üretir ve her epoch sonunda **her akışa ayrı ayrı** `epoch_end{E, seq}` yazar. Akışlar arasında sıra garantisi olmadığı için bariyer ayrı bir kontrol akışına konmaz.
3. **`ledger-writer`:** Bir bariyer gelince tamponunu hemen yazar ve `ledger_committed{watermark = safe_watermark}` yayınlar. Burada `safe_watermark = min(son_bariyer[transfers], son_bariyer[trades])`. Batch sınırları sonucu etkilemez.
4. **Çift saatli bekletme (`risk-engine`):** Fiyatlar `event_time`'a göre tamponlanır. E epoch'u ancak **`price_barrier ≥ E` VE `ledger_watermark ≥ E`** olduğunda hesaplanır. Fiyat olarak `event_time ≤ E` olan son tik kullanılır (eşitlikte `seq`). Çıktı `metrics{as_of: E}` olur.
5. **`limit-engine`** `metrics`'i kesin `as_of` sırasıyla işler. İhlal zamanı `as_of`'tur, işlem hızından bağımsızdır.
6. **Zamanlanmış işler** (dakikalık, saatlik VaR/ES ve stres, `OVERDUE` tespiti) duvar saatiyle değil watermark koşuluyla tetiklenir (ör. saat başı = `E`'nin dakikası 0).
7. **Geri basınç:** `simulator` yalnızca `E ≤ ledger_watermark + K` olduğunda ilerler (varsayılan `K = 5`). Redis belleği sınırlı kalır; NFR-6 gecikmesi doğrudan `simulator_epoch − watermark` farkı olarak ölçülür.
8. **Geç olay:** Kapanmış bir epoch'a ait olay `dlq(late)`'e gider. Replay'de bu bir hatadır ve çalıştırma geçersiz işaretlenir.
9. **Canlı mod:** `ingest` ve `simulator` 250–500 ms'de bir `heartbeat` bariyeri basar. Bir kaynak tanımlı süreden uzun susarsa "boşta" sayılıp min hesabından çıkarılır ve o andaki metrikler `partial` işaretlenir. Duvar saatine tek bağımlılık budur ve yalnızca canlıda vardır. Gecikme bütçesi: heartbeat (≤ 0,5 sn) + risk (< 0,3 sn) + SSE (< 0,2 sn) → p95 `< 2 sn`.
10. **Sayısal determinizm:** Risk katmanında float toplama sırası sabittir; BLAS tek iş parçacığıyla çalışır (`OMP_NUM_THREADS=1` ve eşdeğerleri). Bu olmadan NFR-3'teki `1e-9` toleransı bile garanti edilemez.
11. **Kapsam:** AI notu ve insan onayı determinizm sözleşmesinin dışındadır. Replay'de agent kapalı ya da mock'lu çalışır, onaylar senaryodan scriptlenir.

#### `risk-engine` bakiye senkronizasyonu

- Bakiyeler bellekte, `ledger_committed.deltas` ile **artımlı** tutulur. Her epoch'ta tüm `postings` tablosunu taramak 6 günlük krizde ~1 milyon satır demektir ve epoch bütçesine sığmaz.
- **Idempotent uygulama:** Mesaj `batch_seq` ve `prev_watermark` taşır. `batch_seq ≤ son_uygulanan` olan mesaj yoksayılır. Boşluk görülürse (`prev_watermark` beklenenle uyuşmazsa) bellek Postgres'ten yeniden kurulur.
- **Açılış ve kurtarma (NFR-7):** `W` `ledger_watermarks`'tan okunur, `get_balances(as_of=W)` belleğe yüklenir, akış `batch_seq > son` noktasından devam eder.
- **Periyodik mutabakat:** Her 60 epoch'ta (simüle saat başı) bellekteki bakiye `get_balances(as_of=W)` ile karşılaştırılır. Uyuşmazlık olursa bellek yeniden kurulur ve `data_quality` limiti SARI'ya geçer.

#### `ledger-writer` yazım hattı

Mevcut `LedgerRepository.record_entry` her kayıt için yeni bağlantı açar; ~1.000 olay/sn bu yoldan geçemez. Gruplu yazma ayrı bir toplu yoldur; `record_entry` tekil fallback ve test aracı olarak kalır.

1. **Bağlantı havuzu:** `psycopg_pool`; batch başına tek bağlantı ve tek transaction.
2. **Uygulamada ön doğrulama:** Trigger'la birebir aynı kurallar: ≥ 2 bacak, varlık bazında `Σ = 0`, `Decimal` tipi, hesap kodunun bellekteki hesap planında bulunması. Batch içindeki tekrar eden anahtarlar ayıklanır. Geçemeyen olay `dlq(validation)`'a gider. Böylece trigger son savunma hattı olur ve pratikte hiç tetiklenmez.
3. **Toplu yazma:** `INSERT INTO journal_entries … SELECT FROM unnest(…) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id, idempotency_key`, ardından `postings` için `COPY` (ya da `executemany`). `internal_transfers` ve `ledger_watermarks` aynı transaction'da güncellenir.
4. **Çakışma ayrımı:** `RETURNING`'de dönmeyen anahtarlar için tek sorguyla `payload_hash` okunur. Hash aynıysa duplicate'tir (ack edilir), farklıysa `dlq(conflict)`.
5. **Beklenmedik `COMMIT` hatası → ikili bölme (bisect):** Batch ikiye bölünüp yeniden denenir. Zehirli olay ~log₂(500) ≈ 9 turda yalıtılır, tekil yolla doğrulanır ve `dlq(poison)`'a gider. Idempotency sayesinde yeniden denemeler güvenlidir.
6. **`SAVEPOINT` neden kullanılmaz:**
   - Denge trigger'ı `DEFERRABLE INITIALLY DEFERRED` olduğu için savepoint serbest bırakılırken değil `COMMIT` anında çalışır. Tek dengesiz kayıt yine 500 kaydın hepsini düşürür.
   - Yazma yapan her savepoint kendi alt-işlem kimliğini (subxid) alır. Backend başına 64'ü aşınca PGPROC alt-işlem önbelleği taşar ve eşzamanlı okuyucular `pg_subtrans` aramalarıyla yavaşlar. Batch başına 500 savepoint tam olarak bunu tetikler.
7. **Kesin sıralama:** `COMMIT` → `XADD dlq` (varsa) → `XADD ledger_committed` → `XACK`. Arada çökme olursa olaylar yeniden teslim edilir, duplicate olarak ack edilir **ve `ledger_committed` yine yayınlanır**. Yalnızca duplicate'lardan oluşan bir batch de watermark'ı ilerletir.

**`ledger_committed` içeriği:**

```json
{
  "batch_seq": 1842,
  "prev_watermark": "2022-11-08T14:36:00Z",
  "watermark": "2022-11-08T14:37:00Z",
  "committed": 42, "duplicates": 3, "dlq": 0,
  "max_entry_id": 918273,
  "stream_ids": {"transfers": "1667918220000-0", "trades": "1667918220000-0"},
  "deltas": [
    {"account": "assets:hot_wallet", "asset": "BTC", "amount": "-0.5"},
    {"account": "liabilities:customer_pool", "asset": "BTC", "amount": "0.5"}
  ]
}
```

### 2.6 MTM değerleme, USDT/TRY zinciri, bayat fiyat ve hesaplama sıklığı

#### Fiyatların tutulduğu yerler

| Katman | Ne tutar | Amaç |
|---|---|---|
| `risk-engine` belleği | `asset → {price_usdt, event_time, seq, sources}` + `USDT/TRY` | Asıl hesaplama kaynağı |
| Redis `px:last` (hash) | Son fiyatlar; yazan `risk-engine` (canlı ve replay'de aynı kod) | api'nin son fiyat kaynağı (api `prices` akışını okumaz); yeniden başlatmada hızlı açılış |
| Postgres `price_ticks` | Canlıda 1 dk bar | Redis kaybında fiyat kurtarma (replay'de kaynak parquet arşividir) |
| Postgres `price_snapshots` | İçerik hash'iyle tekilleştirilmiş tam fiyat vektörü | Her metrik, ihlal, onay ve notun hangi fiyatlara dayandığının denetim izi (NFR-8) |

#### `Varlık → USDT → TRY` zinciri

- `p_TRY(A) = p_USDT(A) × USDT/TRY`; `p_TRY(TRY) = 1`; `p_TRY(USDT) = USDT/TRY`.
- **`USDC` asla `1 USDT` sayılmaz;** `USDCUSDT` piyasa fiyatı kullanılır. Aksi hâlde SVB senaryosundaki depeg hiç görünmez.
- `USDT/TRY` kaynağı Binance `USDTTRY`'dir (canlı + arşiv). Arşivde eksik aralık varsa yedek yol `USD/TRY × USDT/USD`'dir ve fiyat `source = derived` olarak işaretlenir. Hangi yolun seçildiği yalnızca o `event_time` için veri olup olmamasına bağlıdır, yani deterministiktir.

#### Bayatlık ve yayılımı

- **Tanım (event-time'a göre):** `stale ⇔ as_of − last_tick.event_time > eşik[varlık]`. Eşikler `config/` içindedir. Canlıda `as_of`'u ilerleten heartbeat watermark'ıdır; o olmadan bayatlık tespit edilemez.
- **Yayılım:** Her değerleme `stale_inputs: set[asset]` taşır; türetilmiş her metrik girdilerininkinin birleşimini alır. **`USDT/TRY` bayatlarsa TRY dışındaki tüm TL değerlemeleri bayat sayılır.** Bu bilinçli bir davranıştır.
- **`limit-engine` semantiği:** Bayat bir metrik durumu **ağırlaştırabilir ama iyileştiremez**; bayat veriyle "YEŞİL'e döndü" denmez. Ayrıca `data_quality.price_feed_stale` adında ayrı bir **SARI** limit vardır.
- **Gösterim:** Dashboard bayat değerleri gri rozetle gösterir. Agent araç çıktısında `stale` bayrağını görür ve notunda belirtmek zorundadır.
- **Denetim (NFR-8):** `metric_snapshots`, `limit_breaches`, `action_requests` ve `agent_notes` satırlarının her biri `as_of`, `ledger_watermark`, `max_entry_id` ve `price_snapshot_id` taşır. Replay'de snapshot `(dataset_hash, as_of)` referansıyla temsil edilebilir.

#### Hesaplama sıklığı ([ADR-0002](decisions/0002-streaming-ve-periyodik-metrikler.md))

| Sıklık | Metrikler |
|---|---|
| **Her epoch / her `ledger_committed` watermark ilerlemesi** (< 2 sn) | TL değerleme ve özsermaye, net açık pozisyon, karşı taraf maruziyeti (`counterparty`: en büyük karşı taraf payı, maruziyet/özsermaye, HHI), stablecoin fiyatı, gecikmiş çekim (`OVERDUE`) kontrolü, **kripto LCR** (saate ve erişim katmanına göre) |
| **Dakikada bir** (simüle dakika) | Slippage (emir defteri), EWMA volatilite güncellemesi |
| **Saatte bir / talep üzerine** | Tarihsel ve parametrik VaR, ES (`market_risk`), stres senaryoları (`stress` sağlayıcısı, `risk/providers_stress.py`: stres kaybı / özsermaye = `worst_loss_to_equity`; [ADR-0006](decisions/0006-stres-altinda-korelasyon.md)), what-if (yeni listeleme), haftalık yönetim raporu |

- LCR "dakikada bir" satırından "her epoch" satırına taşındı. Bellekteki bakiyelerle ucuz bir hesaptır ve bank run sinyali tam olarak oradadır (Akış B).
- **Epoch kuantizasyonu:** "Her olayda" hesaplanan metrikler replay'de epoch sonunda bir kez hesaplanır; alarm zamanının çözünürlüğü 1 simüle dakikadır. Canlıda heartbeat sıklığında hesaplanır.
- Tüm sıklıklar `event_time`'a göredir: replay'de "saatte bir", simüle edilen saatte bir demektir.

### 2.7 Hata durumları ve toparlanma

| Ne bozulur | Sistem ne yapar |
|---|---|
| Consumer çöker | Ack edilmemiş olaylar `XAUTOCLAIM` ile devralınır ve yeniden işlenir; idempotency çift yazımı önler. `risk-engine` `batch_seq` ile kaldığı yerden devam eder |
| Bozuk olay (dengesiz, bilinmeyen hesap, `float`) | Ön doğrulamada yakalanır → `dlq(validation)`; batch'in geri kalanı yazılır |
| Aynı anahtar, farklı içerik | `payload_hash` uyuşmaz → `dlq(conflict)`, operatör inceler |
| Beklenmedik `COMMIT` hatası | İkili bölme ile zehirli olay yalıtılır → `dlq(poison)`; geri kalanı yazılır |
| Mesaj tekrar tekrar düşer | Teslim sayısı `N`'yi aşınca → `dlq(poison)` ve ack |
| Kapanmış epoch'a geç olay | `dlq(late)`; replay'de çalıştırma geçersiz işaretlenir |
| Redis bellek baskısı | Trim yalnızca `XTRIM MINID` ile, en yavaş grubun ack noktasının altından; okunmamış olay silinmez. Replay'de geri basınç (`K`) üst sınırı belirler |
| Redis verisi kaybolur | Postgres tek gerçektir: `ledger_watermarks`'tan `W` okunur, bakiyeler `get_balances(as_of=W)` ile, son fiyatlar `price_ticks`'ten (replay'de arşivden) kurulur; `simulator` `W`'den sonrasını yeniden yayınlar, canlıda `ingest` yayına kaldığı yerden devam eder; idempotency tekrarı zararsız kılar |
| Fiyat kaynağı durur | Fiyat event-time'a göre bayat işaretlenir; ona dayanan metrik ve alarm da işaretli gösterilir; `data_quality.price_feed_stale` SARI |
| Bir borsada sapma | Medyandan sapan kaynak elenir (ADR-0001) |
| Canlıda bir kaynak susar | Heartbeat zaman aşımıyla "boşta" sayılır; watermark ilerlemeye devam eder, metrikler `partial` işaretlenir |
| Replay geri kalır | Bariyerle tetiklenen gruplu commit; `simulator_epoch − watermark` farkı izlenir (NFR-6) ve geri basınç devreye girer |
| Bellekteki bakiye ile defter ayrışır | Saatlik mutabakat yakalar; bellek yeniden kurulur, `data_quality` SARI |
| Replay aynı DB'de ikinci kez çalıştırılır | İzin verilmez: her çalıştırma ayrı DB/şema ve `run_id` ile koşar; Redis akışları ve tüketici grupları `run_id` önekiyle ayrılır ya da koşu başında temizlenir (§2.4) |
| Agent hatalı yorum yapar | Rakamlar sistemden gelir; sayı doğrulaması tutmayan not reddedilir; agent'ın yazma ya da aksiyon yetkisi yoktur |

`/health` ucu tüketici gecikmesini (lag), son fiyatın yaşını, watermark farkını, işlenen olay sayısını ve sınıf bazında `dlq` sayılarını gösterir (NFR-12).

### 2.8 Karara bağlanan tasarım soruları

Ayrıntılı liste: [tasarim-sorulari.md](tasarim-sorulari.md). Numaralar o dosyayla aynıdır.

| # | Soru | Karar |
|---|---|---|
| 1 | Süreç topolojisi | 8 süreç (`ingest`, `simulator`, `ledger-writer`, `risk-engine`, `limit-engine`, `agent-runner`, `api`, `dashboard`), 8 Redis akışı, tek yazıcılı PG sahipliği. `risk-engine` ve `limit-engine` ayrı süreçtir (§2.2) |
| 2 | Olay zarfı ve `idempotency_key` | 10 alanlı ortak zarf; `idempotency_key = source:event_id`; her replay çalıştırması ayrı DB/şemada (§2.4) |
| 3 | Olay → yevmiye eşlemesi ve `trades` içeriği | Tüm olay tipleri için ADR-0003 işaret kuralıyla bacak tablosu; `trades` yalnızca house'a karşı işlemleri taşır, `venue` iç/dış ayrımını yapar (§2.4) |
| 4 | Replay'de sıralama ve determinizm | Epoch = 1 simüle dakika; akış içi `epoch_end` bariyerleri; `ledger_committed` watermark'ı; çift saatli bekletme; alarm zamanı = `as_of = E` (§2.5) |
| 5 | MTM durumu ve `USDT/TRY` | Bellek (asıl) + Redis `px:last` + PG `price_ticks`/`price_snapshots`; `Varlık → USDT → TRY`; `USDC` piyasadan; yedek yol `derived`; event-time bayatlığı ve yayılımı (§2.6) |
| 6 | Mutabakat | Sonraki faza ertelendi (§1.4); yerine gecikmiş çekim sinyali (FR-1.4) |
| 7 | Yoldaki para | `assets:in_transit:<ref>`; risk sahibi atfı (karşı taraftan çıkışta kaynak, karşı tarafa girişte hedef); LCR payında 0; `max_tranche` ve "beklenen varışlar"; `internal_transfers` durum makinesi; SLA ve takvim `config/locations.yaml`'da (§2.4) |
| 8 | Replay yazma hızı | Simülatör tekil olay üretir (toplulaştırma yok); canlıda 500 olay / 200 ms, replay'de bariyerle yazma; ön doğrulama + `ON CONFLICT DO NOTHING` + `payload_hash` + bisect; savepoint yok (§2.5) |
| 9 | Hata senaryoları | `dlq` sınıfları, `XAUTOCLAIM`, `MINID` trim, Postgres'ten tam kurtarma, bayat fiyat semantiği (§2.6, §2.7) |

### 2.9 Hafta 2-7 uygulama sözleşmesi: şema genişlemesi

Hafta 1'de teslim edilen `ledger/` dosyaları (`schema.sql`, `repository.py`, testler) **olduğu gibi kalır**. Aşağıdaki nesneler bu dokümandaki kararların uygulanması için gereklidir ve Hafta 2'den itibaren sürümlü migrasyonlarla eklenir. İsimler bu tabloda sabitlenmiştir.

| Nesne | Amaç | Yazan | Hafta |
|---|---|---|---|
| `journal_entries.payload_hash BYTEA` | Toplu yolda çakışma tespiti (aynı anahtar, farklı içerik) | `ledger-writer` | H2 |
| `accounts.counterparty_ref TEXT NULL` | Risk sahibi atfı; `NULL` = borsanın kendisi | seed/config yükleyicisi | H2 |
| `assets:in_transit:<ref>` hesapları | `access_tier = 'in_transit'`; yoldaki varlıklar | seed/config yükleyicisi | H2 |
| `internal_transfers` | Transfer durum makinesi (`INITIATED` / `SETTLED` / `FAILED_REVERSED`; `OVERDUE` türetilir), `expected_by`, `correlation_id` | `ledger-writer` (yevmiyeyle aynı tx) | H2–H3 |
| `ledger_watermarks` | Kalıcı `W` ve `batch_seq`; batch ile aynı tx'te yazılır; Redis kaybında kurtarma noktası | `ledger-writer` | H2 |
| `price_ticks` | Canlı 1 dk bar; Redis kaybında fiyat kurtarma | `ingest` | H2 |
| `price_snapshots` | İçerik hash'li tam fiyat vektörü | `risk-engine` | H4 |
| `metric_snapshots` | `as_of`, `ledger_watermark`, `max_entry_id`, `price_snapshot_id`, `stale_inputs` | `risk-engine` | H4 |
| `limit_breaches` | Durum geçişi (`run_id`, `as_of`, `limit_id`, `metric_kind`, `metric_path`, `value`, `threshold`, `previous_state`, `new_state`, `stale`, `stale_inputs`, `details`), snapshot referansları (`price_snapshot_id`, `ledger_watermark`, `max_entry_id`, `metrics_event_id`); `UNIQUE (run_id, limit_id, as_of)` | `limit-engine` | H5 (`migrations/0004_week5_limits.sql`) |
| `action_requests` | Aksiyon önerisi (`breach_id`, `action_key`, `action_type`, `requires_approval`, `severity`, `target`, `message`, `owner`, snapshot referansları) ve `limit-engine`'in yazdığı `status` (`NOTIFIED`/`PENDING_APPROVAL`/`MITIGATED`/`REJECTED`/`EXPIRED`), `status_as_of`, `resolution_note`; `api`'nin yazdığı karar alanları (`decision`, `decided_by`, `decided_at`, `reason`, `decision_as_of`); ayrı onay tablosu yok, durum makinesi CHECK kısıtlarıyla korunur | `limit-engine` (öneri, durum) / `api` (karar) | H5 (`migrations/0004_week5_limits.sql`) |
| `agent_notes` | `kind` (`breach_note` / `board_report` / `scenario_suggestion`), `subject_key`, `breach_id`, `limit_id`, `as_of`, snapshot referansları (`ledger_watermark`, `max_entry_id`, `price_snapshot_id`), `model`, `note_markdown`, `structured`, araç çağrı günlüğü (`tool_calls`), sayı doğrulama sonucu (`verification`, `verification_passed`), `attempts`; `UNIQUE (run_id, kind, subject_key)`, yalnızca ekleme | `api` (`POST /internal/notes`, `agent-runner` / rapor / öneri süreçleri adına) | H7 (`migrations/0005_week7_agent_notes.sql`; [ADR-0007](decisions/0007-ai-agent-yetki-siniri.md)) |

**Batch boyutu ve ADR-0003:** ADR-0003, olay tüketicilerinin "makul boyutlu tekil/küçük transaction'lar" kullanmasını şart koşar. 500 olaylık batch bu sınırın içindedir: kayıt başına 2–4 bacakla transaction başına ~2.000 `postings` satırı ve 200 ms'lik üst süre, denge trigger'ının `COMMIT` anındaki doğrulama maliyetini milisaniyeler düzeyinde tutar. Batch boyutu ölçüme göre bu sınır içinde kalibre edilir.
