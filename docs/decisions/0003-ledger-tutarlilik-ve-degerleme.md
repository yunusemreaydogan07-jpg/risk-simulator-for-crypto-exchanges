# ADR 0003: Ledger Tutarlılığı, Idempotency ve Mark-to-Market Değerleme Ayrımı

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0003 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `ledger/` (Çift Taraflı Maruziyet Defteri) ve Değerleme Katmanı (Hafta 1–2) |
| **İlişkili Dokümanlar** | [RFC v0](../RFC.md), [seed.yaml](../../seed.yaml) |

---

## Durum

**Kabul Edildi.** Bu karar, DemoBorsa risk platformunun çekirdek muhasebe veri modeli (`accounts`, `journal_entries`, `postings`) ve `mark-to-market` TL değerleme katmanı için bağlayıcı mimari kural olarak uygulanacaktır.

---

## Bağlam

Gerçek zamanlı bir kripto borsa risk platformunda tüm piyasa, likidite, karşı taraf ve stres metrikleri tek bir doğruluk kaynağından (single source of truth) beslenir: **çift taraflı maruziyet defteri (`ledger/`)**. Defterdeki en küçük bir tutarsızlık, tüm risk sinyallerinin ve erken uyarıların yanlış üretilmesine yol açar.

Tasarım aşamasında birbiriyle doğrudan çarpışan üç temel teknik ve finansal risk tespit edilmiştir:

1. **Olay Akışında Tekrarlı Mesaj (Duplicate Delivery) Riski:** `Redis Streams` ve dağıtık consumer yapısında "en az bir kez teslimat" (at-least-once delivery), ağ zaman aşımı, yeniden deneme (retry) veya servis yeniden başlatmaları nedeniyle aynı finansal olayın deftere birden fazla kez iletilmesi kaçınılmazdır. Ayrıca aynı anahtarın farklı tutar veya hesaplarla hatalı yeniden gönderilmesi durumunda sessiz veri bozulması (silent corruption) tehlikesi vardır.
2. **Kayan Nokta (Floating-Point) Yuvarlama Hatası:** Kripto varlıklar 18 ondalık basamağa kadar bölünebilirken (`ETH`/`wei` ölçeği), itibari para bakiyeleri (`TRY`) yüz milyonlarca birimlik ölçeklerde hareket eder. IEEE 754 `FLOAT` / `DOUBLE PRECISION` tipleri ikili tabanda ondalık kesirleri tam temsil edemediği için binlerce yevmiye kaydı sonrasında `10^-12` düzeyinde artıklar birikir ve `SUM(amount) = 0` denge değişmezini bozar.
3. **Yüksek Fiyat Oynaklığı ile Muhasebe Değişmezliğinin (Immutability) Çarpışması:** Kripto varlık fiyatları saniyeler içinde dalgalanırken risk ekibinin bilançoyu tek bir baz para biriminde (`TRY`) izlemesi gerekir. Eğer defter kayıtları doğrudan TL karşılığıyla tutulur veya fiyat değiştikçe geçmiş muhasebe satırları güncellenirse, gerçekleşmemiş değerleme farkları (unrealized PnL) ile fiilî varlık hareketleri birbirine karışır, denetim izi (audit trail) kaybolur ve her fiyat tikinde geçmiş satırlara `UPDATE` atma zorunluluğu doğar.

---

## Karar

Yukarıdaki riskleri ortadan kaldırmak için aşağıdaki dört kural zorunlu tutulmuştur:

### 1. Kesin Sayısal Hassasiyet (`NUMERIC(36, 18)` ve `Decimal`)
- Veritabanında tüm miktar (`postings.amount`) ve referans fiyat alanları **`NUMERIC(36, 18)`** veri tipinde saklanır. Bu tip, toplam 36 anlamlı basamak ve virgülden sonra 18 ondalık basamak ile hem büyük `TRY` tutarlarını hem de en küçük kripto birimlerini sıfır kayıpla tutar.
- Python uygulama ve domain katmanında tüm parasal/miktar hesaplamaları yalnızca **`decimal.Decimal`** ile yapılır; `float` veri tipi defter arayüzlerinde ve yevmiye kayıtlarında **kesinlikle reddedilir** (tip kontrolü ve doğrulama ile engellenir).

### 2. Zorunlu Idempotency (`UNIQUE(idempotency_key)` ve Payload Çakışma Kontrolü)
- Her `journal_entry` kaydı boş bırakılamaz ve tekil bir `idempotency_key` taşımak zorundadır; veritabanı şemasında **`UNIQUE(idempotency_key)`** kısıtı bulunur.
- Defter yazma servisi aynı `idempotency_key` ile yeniden çağrıldığında gelen payload mevcut kayıtla deterministik olarak karşılaştırılır:
  - **Aynı anahtar + aynı payload:** İşlem tekrarlı teslimat (idempotent replay) olarak kabul edilir; yeni `journal_entry` veya `posting` oluşturulmaz, mevcut kayıt döndürülür (`created=False`).
  - **Aynı anahtar + farklı payload:** Sessizce yoksayılmaz ve mevcut kayıt üzerine yazılmaz; **`IdempotencyConflictError`** fırlatılır. Bu durum yukarı akışta bir anahtar üretim hatasına veya tutarsız mesaj mutasyonuna işaret ettiği için işlem reddedilir ve incelemeye ayrılır.

### 3. Veritabanı Seviyesinde Ertelenmiş Denge Güvencesi (`DEFERRABLE INITIALLY DEFERRED`)
- Uygulama katmanındaki ön kontrollere ek olarak, muhasebe bütünlüğü doğrudan PostgreSQL motoru tarafından korunur.
- `postings` tablosu üzerinde transaction `COMMIT` anında tetiklenen **`DEFERRABLE INITIALLY DEFERRED`** özellikli bir constraint trigger (**`trg_verify_journal_entry_balance`**) tanımlanır.
- Trigger, ilgili `journal_entry` için iki koşulu zorunlu kılar:
  1. Kayıt en az **2 adet `posting`** satırına sahip olmalıdır (tek taraflı/eksik kayıt engeli).
  2. Kayıttaki her bir varlık (`asset`) grubu için **`SUM(amount) = 0`** olmalıdır (işaret kuralı gereği varlık hesapları `+`, yükümlülük ve özsermaye hesapları `-` taşır).
- Trigger'ın `DEFERRABLE INITIALLY DEFERRED` olması sayesinde aynı `journal_entry` içindeki tüm `posting` satırları sırayla `INSERT` edilebilir; denetim `COMMIT` aşamasında topluca yapılır ve dengesiz hiçbir işlem kalıcı hâle gelemez.

### 4. Orijinal Birimde Muhasebe ve Ayrı `Mark-to-Market` Değerleme Katmanı
- `ledger/` içerisindeki tüm muhasebe kayıtları her zaman işlemin gerçekleştiği **orijinal varlık biriminde** (`BTC`, `ETH`, `USDT`, `USDC`, `SOL`, `FTT`, `TRY`) tutulur ve yazıldıktan sonra değiştirilemez (**append-only**; hatalı kayıtlar yalnızca ters kayıt / reversal ile düzeltilir).
- Anlık TL karşılığı hesaplaması (**`mark-to-market`**), `ledger/` şemasından tamamen ayrılmış ayrı bir değerleme katmanında yürütülür:
  - Bu katman, `ledger/`'dan okuduğu orijinal varlık bakiyelerini, `prices` akışından gelen güncel fiyatlar ve `USDT/TRY` kuru ile çarparak anlık `TRY` değerlemesini üretir.
  - Her `journal_entry` sistem saati (`now()`) yerine olayın kendi zaman damgası (**`event_time`**) ile kaydedildiği için değerleme katmanı hem canlı modda hem de tarihsel kriz replay'lerinde (`1 gün = 1 dk`) belirli bir `event_time` kesitindeki TL bilançosunu deterministik olarak üretebilir.

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **Kırılmaz Muhasebe Doğruluğu:** Uygulama kodunda veya eşzamanlı consumer'larda bir hata oluşsa bile PostgreSQL `trg_verify_journal_entry_balance` tetikleyicisi ve `NUMERIC(36, 18)` hassasiyeti sayesinde dengesiz bir `journal_entry` commit edilemez.
- **Güvenli Olay Tüketimi:** `Redis Streams` yeniden teslimatlarında aynı olay defteri bozmaz (`created=False`), anahtar çakışmaları ise `IdempotencyConflictError` ile anında görünür hâle gelir.
- **Yüksek Yazma Performansı ve Temiz Denetim İzi:** Fiyat her değiştiğinde geçmiş defter satırlarını güncellemek gerekmediği için `ledger/` salt eklemeli (append-only) kalır; fiyat hareketlerinden doğan MTM değişimleri ile nakit/varlık akışları net biçimde ayrışır.
- **Replay Determinizmi:** `event_time` ve orijinal varlık birimi kombinasyonu sayesinde `seed.yaml` (`2022-11-06T00:00:00+00:00`) başlangıç bilançosu üzerinden yürütülen tüm kriz simülasyonları birebir tekrarlanabilir (reproducible) sonuç verir.

### Ödünleşimler ve Maliyetler
- **Hesaplama ve Tip Disiplini Maliyeti:** `NUMERIC(36, 18)` ve Python `Decimal`, `float`/`numpy.float64` işlemlerine göre daha fazla bellek ve CPU tüketir ve seri hâle getirme (JSON/YAML içinde string temsili) disiplini gerektirir. VaR/ES gibi matris yoğun istatistiksel hesaplamalarda, yalnızca `risk/` katmanı sınırında kontrollü dönüşüm yapılması kabul edilmiştir; `ledger/` içinde kesinlikle kullanılmaz.
- **Trigger ve Transaction Boyutu Kısıtı:** `DEFERRABLE INITIALLY DEFERRED` constraint trigger'ı `COMMIT` anında ilgili kayıtların dengesini doğruladığı için tek bir transaction içine binlerce `journal_entry` yığmak kilitleme ve commit gecikmesini artırabilir. Bu nedenle olay tüketicilerinin her finansal olayı makul boyutlu tekil/küçük transaction'lar hâlinde commit etmesi gerekir.
- **Okuma Katmanında Birleştirme (Join) İhtiyacı:** Borsa genelindeki toplam `TRY` maruziyetini görmek için orijinal birim bakiyelerinin güncel fiyat tablosu/önbelleği ile birleştirilmesi gerekir. Bu ek bir değerleme servisi bileşeni anlamına gelse de `< 2 sn` gecikme hedefi için Redis/bellek içi anlık fiyat eşleşmesiyle kolayca karşılanabilir.
- **Çakışma Yönetimi Operasyonu:** `IdempotencyConflictError` fırlatıldığında consumer'ın döngüye girmemesi için olayın bir dead-letter akışına veya hata günlüğüne yönlendirilip operatör incelemesine sunulması gerekir.
