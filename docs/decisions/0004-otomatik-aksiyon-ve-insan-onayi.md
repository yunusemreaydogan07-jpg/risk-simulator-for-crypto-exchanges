# ADR 0004: Limit Aşımında Otomatik Aksiyon ve İnsan Onayı Sınırı

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0004 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `config/limits.yaml`, `limits/` (`config.py`, `store.py`, `engine.py`, `python -m limits`), `risk/counterparty.py`, `migrations/0004_week5_limits.sql`, `api/` (`/limits`, `/breaches`, `/actions`, `POST /actions/{id}/decision`) (Hafta 5) |
| **İlişkili Dokümanlar** | [RFC-0001 §5 tasarım notu, §7 ADR #4](../RFC.md), [SYSTEM_DESIGN FR-5.3, FR-6.*, NFR-7/8/9/10, §2.2, §2.3 Akış C, §2.6, §2.9](../SYSTEM_DESIGN.md), [ADR-0002](0002-streaming-ve-periyodik-metrikler.md), [ADR-0008](0008-sentetik-likidite-ve-slippage.md) |

---

## Durum

**Kabul Edildi.** Bu karar, `limit-engine` sürecinin limitleri nasıl değerlendirdiğini, bir renk değişiminde hangi aksiyonların **kendiliğinden** üretildiğini, hangilerinin **insan onayına** bağlandığını ve onay/ret kararının sistemde nasıl kaydedildiğini bağlar.

---

## Bağlam

Hafta 5 ile risk motoru epoch başına tek `metrics` mesajında likidite (`lcr`), piyasa (`net_open_position`, saatlik `market_risk`) ve karşı taraf/yoğunlaşma (`counterparty`) metriklerini yayınlar; Hafta 6'da saatlik `stress` ailesi eklenecektir. Bu metriklerin eşik aşımları iki zıt riski birlikte taşır:

1. **Geç kalma riski:** FTX tipi bir karşı taraf çöküşünde dakikalar önemlidir (RFC §5: FTX maruziyeti toplam varlığın yalnızca %9,08'i ama özsermayenin **2,48 katı**).
2. **Yanlış alarm ve panik riski:** Kendiliğinden çekim yavaşlatmak veya bir karşı tarafa transferi durdurmak, yanlış bir sinyalde müşteri güvenini bozar ve kendi kendini gerçekleştiren bir bank run başlatabilir (NFR-10: normal günde haftada ≤ 3 yanlış alarm).

Ayrıca proje kapsamı gereği sistem **hiçbir zaman gerçek para hareketi yapmaz** (RFC §3) ve para hareketi niteliğindeki her aksiyon insan onayından geçmelidir (NFR-9).

---

## Karar

### 1. Otomatik olan yalnızca uyarıdır

| Aksiyon tipi | Ne zaman | Onay | Başlangıç durumu |
|---|---|---|---|
| `alert` (uyarı, sorumlu kişiye bildirim) | SARI ve KIRMIZI | **Gerekmez** | `NOTIFIED` (son durum) |
| `hedge_suggestion` (hedge önerisi) | Yalnızca KIRMIZI | **Gerekir** | `PENDING_APPROVAL` |
| `withdrawal_slowdown` (çekim yavaşlatma önerisi) | Yalnızca KIRMIZI | **Gerekir** | `PENDING_APPROVAL` |
| `stop_new_transfers` ("X karşı tarafına yeni transferleri durdur") | Yalnızca KIRMIZI | **Gerekir** | `PENDING_APPROVAL` |

- Kural koddadır, yapılandırmada değil: `requires_approval = (type != "alert")`. YAML'da tersini yazmak yükleme hatasıdır; onay gerektiren bir aksiyonun SARI seviyesine konması da reddedilir.
- **Onay bile hiçbir şeyi icra etmez.** `MITIGATED`, "insan azaltıcı aksiyonu onayladı ve karar kaydedildi" demektir; icra (varsa) sistem dışında, operasyon ekibince yapılır. Kodda para hareketi yapan ya da başka bir sürece emir gönderen hiçbir yol yoktur.

### 2. Durum makinesi

Limitin dışarıdan görünen durumu, renk ve o kırmızı dönemin aksiyonlarından türetilir:

```
GREEN ──▶ YELLOW ──▶ RED_PENDING_APPROVAL ──▶ MITIGATED
  ▲         │  ▲            │                  │
  │         │  │            └──────────────▶ REJECTED
  └─────────┴──┴──── metrik düzelir (histerezisle) ◀──┘
```

- **Renk (`GREEN`/`YELLOW`/`RED`)** yalnızca metrikten gelir ve `limit_breaches`'ta geçiş olarak tutulur. `GREEN → RED` doğrudan geçiş mümkündür (bu durumda SARI'nın aynı anahtarlı uyarısı tekrar üretilmez).
- **Aksiyon durumu (`action_requests.status`)**: `NOTIFIED` | `PENDING_APPROVAL` → `MITIGATED` (onay) | `REJECTED` (ret) | `EXPIRED` (karar verilmeden limit KIRMIZI'dan çıktı; hiçbir şey icra edilmeden kapanır).
- **Türetilmiş limit durumu:** KIRMIZI iken bekleyen onay varsa `RED_PENDING_APPROVAL`; bekleyen yoksa ve en az biri onaylandıysa `MITIGATED`; hepsi reddedildiyse `REJECTED`; onay gerektiren aksiyonu olmayan kırmızı limit `RED`.
- Aksiyonlar **yalnızca kötüleşen** geçişte, geçilen her seviye için üretilir. Düzelen geçiş yeni aksiyon üretmez; ihlal kaydı ve `breaches` mesajı bildirimin kendisidir.
- `MITIGATED`/`REJECTED` limiti yeşile döndürmez: renk metrik düzelene kadar KIRMIZI kalır. Limit tekrar SARI'ya inip yeniden KIRMIZI'ya çıkarsa yeni bir dönem ve yeni onay talepleri açılır.

### 3. Değerlendirme kuralları (`limits/config.py`)

- **Sıralı ve tekil tüketim:** `metrics` mesajları `cg:limits` altında kesin `as_of` sırasıyla değerlendirilir; son değerlendirilen `as_of`'tan büyük olmayan mesaj tekrar (risk-engine aynı `event_id`'yi yeniden gönderebilir) ya da geç mesajdır ve atlanır.
- **Eksik metrik geçiş üretmez:** Mesajda o ailenin olmaması (ör. saatlik `market_risk`/`stress` bu epoch'ta yok), alanın `null` olması (VaR `insufficient_data`) durumu değiştirmez — "yeşil" sayılmaz. Böylece `stress.worst_loss_to_equity` Hafta 6'daki sağlayıcı yayınlanmaya başladığı anda kod değişikliği olmadan çalışır.
- **Bayatlık:** Bayat metrik durumu **ağırlaştırabilir ama iyileştiremez** (SYSTEM_DESIGN §2.6). Bayatlık, değerin dayandığı her metrik ailesinin `stale_inputs` birleşimidir. Fiyat beslemesinin kendisi ayrı bir `data_quality.price_feed_stale` SARI limitiyle izlenir.
- **Histerezis (flapping önleme, NFR-10):** Kötüleşme ham eşikle anında olur; düzelme için değerin eşiği `hysteresis × |eşik|` kadar (varsayılan %5) geçmesi gerekir. Örnek: LCR SARI eşiği 1,5 ise YEŞİL'e dönüş için LCR > 1,575 gerekir; 1,49–1,57 arasında salınan LCR tek bir ihlal üretir.
- **Oran limitleri:** `metric.denominator` ile pay/payda tanımlanır (ör. ES / özsermaye). Payda ≤ 0 ve pay > 0 ise (özsermaye silinmişse) oran en kötü değer kabul edilir (`above` yönünde KIRMIZI); iflas anında alarmın "tanımsız" diye susması engellenir.

### 4. Başlangıç limitleri (`config/limits.yaml`)

| Limit | Metrik | Yön | SARI | KIRMIZI | Sorumlu | KIRMIZI'da onaylı aksiyon |
|---|---|---|---:|---:|---|---|
| `liquidity.lcr` | `lcr.lcr` | altında | 1,5 | 1,0 | Hazine Müdürü | çekim yavaşlatma |
| `counterparty.max_exposure_to_equity` | en büyük maruziyet / özsermaye | üstünde | 3,0× | 5,0× | Karşı Taraf Risk Yön. | X'e transfer durdur |
| `counterparty.largest_share` | `counterparty.max_share_of_total_assets` | üstünde | %15 | %25 | Karşı Taraf Risk Yön. | X'e transfer durdur |
| `counterparty.hhi` | `counterparty.hhi` (0–1) | üstünde | 0,25 | 0,40 | Karşı Taraf Risk Yön. | — (yalnızca uyarı) |
| `market_risk.es_to_equity` | tarihsel ES / özsermaye (saatlik) | üstünde | 0,25 | 0,50 | Piyasa Riski Yön. | hedge önerisi |
| `market_risk.nop_gross_to_equity` | brüt açık pozisyon / özsermaye | üstünde | 1,0 | 1,5 | Piyasa Riski Yön. | hedge önerisi |
| `stress.worst_loss_to_equity` | `stress.worst_loss_to_equity` (saatlik, Hafta 6) | üstünde | 0,5 | 1,0 | CRO | X'e transfer durdur + hedge |
| `data_quality.price_feed_stale` | mesaj düzeyi `stale` | bayrak | SARI | — | Veri Operasyonları | — |

Seed bilançosunda (FTX 192,5 mn TL = özsermayenin 2,48 katı, toplam varlığın %9,08'i, karşı taraf HHI ≈ 0,187, brüt açık pozisyon/özsermaye ≈ 0,74, LCR ≈ 4,9) tüm limitler YEŞİL'dir. Bu bilinçli bir seçimdir: RFC §5 tasarım notu gereği FTX erken uyarısı ham maruziyete değil **stres kaybı / özsermaye** metriğine dayanır; aksi hâlde sistem ilk dakikadan kalıcı bir alarmla başlar ve FTX replay'indeki "ilk alarm" ölçümü anlamsızlaşır. Eşikler Hafta 6'da FTX/LUNA/USDC replay'leri ve normal gün yanlış alarm sayımıyla kalibre edilecektir.

### 5. Kalıcılık, yayın ve yetki sınırı

- **Önce PostgreSQL, sonra `XADD`:** Bir epoch'un tüm geçişleri (`limit_breaches`) ve aksiyon önerileri (`action_requests`) tek transaction'da yazılır, ardından her geçiş `breaches` akışına `limit_breach` (`event_id = breach:<run_id>:<limit_id>:<as_of>`) olarak, her aksiyon durum değişimi `action_status_changed` (`event_id = action:<run_id>:<id>:<status>`) olarak yayınlanır. `UNIQUE (run_id, limit_id, as_of)` ve `UNIQUE (breach_id, action_key)` yeniden işlemeyi zararsız kılar.
- **Denetim (NFR-8):** Her ihlal ve aksiyon satırı `as_of`, `price_snapshot_id`, `ledger_watermark`, `max_entry_id` ve kaynak `metrics` mesajının `event_id`'sini taşır.
- **Alan bazlı sahiplik:** `limit-engine` öneriyi ve `status`'ü yazar; `api` yalnızca karar alanlarını (`decision`, `decided_by`, `decided_at`, `reason`, `decision_as_of`) yazar. Gerekçe zorunludur. Veritabanı kısıtları bunu ayrıca korur: uyarılar karar alamaz, `MITIGATED` yalnızca `approve` ile, `REJECTED` yalnızca `reject` ile, `EXPIRED` yalnızca kararsız satırda mümkündür.
- **Tek yazma yolu:** `POST /actions/{id}/decision`, ayrı ve tek bir sabit `UPDATE` cümlesi çalıştıran yazma bağlantısını (`DecisionWriter`) kullanır; tüm okuma uçları salt-okunur oturumla çalışır. Satır zaten karara bağlanmış, süresi dolmuş ya da onay gerektirmiyorsa **409** döner. Karar PG'ye yazıldıktan sonra `approvals` akışına yayınlanır; `limit-engine` kararı **PG'den okuyarak** aksiyonu `MITIGATED`/`REJECTED` yapar (akıştaki içerik değil, PG doğruluk kaynağıdır).
- **Toparlanma (NFR-7):** Açılışta her limitin rengi son `limit_breaches` satırından kurulur, son geçiş grubu yeniden yayınlanır (COMMIT ile XADD arasında çökmeyi kapatır) ve PG'de karara bağlanmış ama durumu ilerletilmemiş talepler (kaybolan `approvals` mesajı) uzlaştırılır.

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **NFR-9 tasarıma gömülüdür:** Otomatik yol yalnızca bildirim üretir; para hareketi veya müşteri kısıtı içeren her öneri bir insanın adı, zamanı ve gerekçesiyle kaydedilmeden ilerlemez; onay bile icra etmez.
- **Gürültüye dayanıklılık:** Histerezis ve "bayat veri iyileştiremez" kuralı, eşik çevresinde salınım ve fiyat kesintilerinde yanlış "her şey yolunda" sinyalini önler.
- **Deterministik:** Değerlendirme yalnızca `metrics` içeriğine ve kalıcı renge bağlıdır; aynı replay aynı ihlalleri aynı `as_of`'larda üretir (NFR-3). Onay kararları replay'de determinizm sözleşmesinin dışındadır (Akış C).
- **Genişletilebilirlik (NFR-13):** Yeni limit yalnızca YAML'a eklenir; yeni metrik ailesi (ör. `stress`) göründüğünde limit kendiliğinden değerlendirilir.

### Ödünleşimler ve Maliyetler
- **İnsan gecikmesi:** KIRMIZI'da azaltıcı aksiyon, karar verilene kadar uygulanmaz. Bu bilinçli olarak kabul edilen gecikmedir; telafisi SARI erken uyarı (≥ 24 saat hedefi) ve sorumlu kişiye anında giden uyarıdır.
- **Histerezis düzelmeyi geciktirir:** Limit, eşiğin %5 iyi tarafına geçmeden yeşile dönmez; kısa süreli gerçek düzelmeler raporlanmaz.
- **Eksik metrik sessizdir:** Saatlik metrik hiç hesaplanamazsa (ör. VaR için yetersiz geçmiş) ilgili limit değerlendirilmez. Bu durum `data_quality` ve `/health` üzerinden izlenir; limit "yeşil" gösterilmez, `/limits` yanıtında `evaluated: false` ve `current: null` olarak görünür.
- **Süresi dolan talepler:** Limit karar verilmeden KIRMIZI'dan çıkarsa bekleyen talepler `EXPIRED` olur; yeniden KIRMIZI'ya çıkışta yeni talep açılır. Bu, eski bir öneriyi değişmiş koşullarda onaylama riskini kaldırır ama karar geçmişini dönemlere böler.
- **Veritabanı rolü:** Karar yazımının yalnızca karar kolonlarıyla sınırlanması şimdilik kod (tek sabit `UPDATE`) ve tablo kısıtlarıyla sağlanır; ayrı bir PG rolüne kolon bazlı `GRANT UPDATE (...)` verilmesi dağıtım (Hafta 8) işidir.
