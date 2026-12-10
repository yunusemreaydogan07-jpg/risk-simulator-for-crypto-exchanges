# ADR 0002: Gerçek Zamanlı (Streaming) ve Periyodik Metriklerin Ayrımı

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0002 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `risk/engine.py`, `risk/providers_liquidity.py`, `risk/store.py`, `migrations/0003_week4_risk_metrics.sql`, `api/` (Hafta 4) |
| **İlişkili Dokümanlar** | [RFC-0001](../RFC.md), [SYSTEM_DESIGN §2.2, §2.5, §2.6, NFR-4, NFR-5, NFR-8](../SYSTEM_DESIGN.md), [ADR-0001](0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md), [ADR-0005](0005-var-yontemi-ve-kripto-kalibrasyonu.md), [ADR-0008](0008-sentetik-likidite-ve-slippage.md) |

---

## Durum

**Kabul Edildi.** Bu karar, `risk-engine` sürecinin hangi metriği hangi sıklıkta hesapladığını, hesaplamayı neyin tetiklediğini ve sonucun nasıl kalıcı hâle getirilip yayınlandığını bağlar.

---

## Bağlam

Hafta 4 ile birlikte risk motoru iki farklı maliyet sınıfında metrik üretir:

1. **Ucuz ve zamana duyarlı metrikler:** TL değerleme, özsermaye, coin bazında net açık pozisyon, kripto LCR, gecikmiş çekim (`OVERDUE`) tespiti ve slippage. Bunlar bellekteki bakiyeler ve son fiyatlarla milisaniyeler içinde hesaplanır; bank run ve karşı taraf dondurması sinyali tam olarak bu metriklerdedir. NFR-4 gereği fiyat olayından dashboard'a p95 `< 2 sn` hedeflenir.
2. **Pahalı ve tarih penceresine dayalı metrikler:** Tarihsel ve parametrik VaR, Expected Shortfall ve EWMA volatilite. Bunlar yüzlerce günlük fiyat geçmişi ve kovaryans hesabı ister; her fiyat tikinde yeniden hesaplamak hem gereksiz CPU harcar hem de 1 günlük ufuklu bir metrikte bilgi değeri üretmez. (Stres senaryoları Hafta 6'da aynı sınıfa eklenecektir.)

Ek olarak replay determinizmi (NFR-3) her iki sınıfın da **duvar saatinden bağımsız**, yalnızca `event_time` ve watermark ile tetiklenmesini zorunlu kılar.

---

## Karar

### 1. İki zamanlama sınıfı: `epoch` ve `hourly`

| Sınıf | Tetikleyici | Metrik aileleri (`metric_snapshots.kind`) |
|---|---|---|
| **`epoch`** | Her hazır epoch (`price_barrier ≥ E` ve `ledger_watermark ≥ E`; replay'de 1 simüle dakika, canlıda heartbeat) | `valuation`, `net_open_position`, `lcr` (OVERDUE ve beklenen varışlar dahil), `slippage` |
| **`hourly`** | Watermark'ın simüle saat sınırını geçtiği epoch (`E` tam saat başı ya da bir önceki değerlenen epoch'tan bu yana saat değişti) | `market_risk` (tarihsel/parametrik/EWMA VaR, ES, EWMA volatilite) |

- Saat başı kuralı canlıda `12:59:59.8 → 13:00:00.3` gibi heartbeat geçişlerini de yakalar; hiçbir koşulda `now()` kullanılmaz.
- EWMA volatilite ve VaR için fiyat geçmişi, her epoch'un snapshot fiyatlarından bellekte `PriceHistoryBuffer` ile örnekleme kovası başına tutulur ve `lookback_days + 2` ile sınırlanır; böylece saatlik hesap yeni bir PG taraması gerektirmez.
- Slippage tasarımda "dakikada bir" satırındaydı; epoch = 1 simüle dakika olduğu için `epoch` sınıfında çalıştırılır.

### 2. Sağlayıcı (provider) arayüzü

Her metrik ailesi `MetricProvider` protokolünü (`name`, `schedule ∈ {epoch, hourly}`, `compute(ctx) → MetricOutput | None`) uygular ve `RiskEngine`'e kaydedilir. Sağlayıcılar isim sırasıyla çalışır. Yeni bir metrik (ör. Hafta 5 karşı taraf/HHI, Hafta 6 stres) yalnızca yeni bir sağlayıcı eklenerek bağlanır; motorun çekirdeği değişmez (NFR-13).

### 3. Kalıcılık ve yayın: önce PostgreSQL, sonra `metrics`

- Bir epoch'un fiyat vektörü içerik hash'iyle `price_snapshots`'a (tekil) ve her metrik ailesi `metric_snapshots`'a `(run_id, as_of, kind)` tekilliğiyle **tek transaction'da** yazılır; ardından epoch başına **tek** `metrics` mesajı `XADD` edilir (SYSTEM_DESIGN §2.1 çift yazım kuralı).
- Aynı epoch yeniden işlenirse PG'deki ilk kayıt korunur ve aynı yük (aynı `event_id = metrics:<run_id>:<as_of>`) yeniden yayınlanır. Tüketiciler (`limit-engine`, `api`) `event_id`/`as_of` ile tekilleştirir.
- Her satır `as_of`, `ledger_watermark`, `max_entry_id`, `price_snapshot_id` ve `stale_inputs` taşır (NFR-8).

### 4. Okuma yolu

`api` süreci yalnızca okur: son metrikler ve geçmiş `metric_snapshots`'tan (`/metrics/latest`, `/metrics/{kind}?as_of=`), son fiyatlar Redis `px:last`'ten gelir. `/risk/liquidity` ve `/balance-sheet` kayıtlı snapshot yoksa (ör. risk-engine henüz çalışmamışsa) aynı kütüphane fonksiyonlarıyla anlık hesaplar ve yanıtı `source: "on_demand"` olarak işaretler. VaR asla anlık hesaplanmaz (fiyat geçmişi gerektirir).

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **Gecikme bütçesi korunur:** Bank run ve dondurma sinyalleri (LCR, OVERDUE) her epoch'ta güncellenir; pahalı VaR/ES hesabı bu yolu yavaşlatmaz.
- **Deterministik tetikleme:** Her iki sınıf da watermark'a bağlı olduğu için aynı replay aynı saatlerde aynı VaR'ı üretir.
- **Genişletilebilirlik:** Hafta 5–6 metrikleri sağlayıcı olarak eklenir.
- **Denetlenebilirlik:** Her metrik, dayandığı defter ve fiyat kesitine geri izlenebilir.

### Ödünleşimler ve Maliyetler
- **VaR tazeliği en fazla 1 simüle saat geride kalır** (NFR-5'in izin verdiği sınır). Kriz anında hızlı tepki EWMA ağırlıklandırmasıyla ve LCR/OVERDUE gibi epoch metrikleriyle sağlanır.
- **Replay'de geçmiş gereksinimi:** 6 günlük FTX replay'i tek başına 365 günlük günlük getiri sağlamaz. Senaryo öncesi geçmiş yüklenmezse VaR `insufficient_data` döner; replay için `config/market_risk.yaml` içindeki `profiles.replay` (saatlik örnekleme, 30 günlük pencere, √24 ölçekleme) veya `--history-from-pg` ile ön yükleme kullanılır.
- **Epoch başına birden çok satır:** Her epoch'ta 4 (saat başında 5) `metric_snapshots` satırı yazılır; 6 günlük replay için ~43.000 satır, kabul edilebilir. Saklama/budama politikası Hafta 8'de ele alınır.
- **Akış içi sıralama zorunluluğu:** Bir okumada birden fazla epoch geldiğinde her epoch, kendisinden sonraki defter batch'leri uygulanmadan önce hesaplanmalıdır; aksi hâlde eski epoch sonraki bakiyelerle değerlenir ve NFR-3 bozulur. Bu, `ValuationService`'in epoch'ları defter batch'leri arasında değerlemesiyle güvenceye alınır ve regresyon testiyle korunur.
