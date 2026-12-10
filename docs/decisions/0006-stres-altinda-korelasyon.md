# ADR 0006: Stres Altında Korelasyon Varsayımı (`ρ → 1`) ve Stres Motoru Tasarımı

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0006 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `risk/stress.py`, `risk/stress_models.py`, `risk/providers_stress.py`, `config/stress_scenarios.yaml` (Hafta 6) |
| **İlişkili Dokümanlar** | [RFC-0001 §1 tasarım notu, §7](../RFC.md), [SYSTEM_DESIGN FR-5.4, FR-5.5, NFR-3, NFR-5, NFR-13, Akış C, §2.6](../SYSTEM_DESIGN.md), [ADR-0002](0002-streaming-ve-periyodik-metrikler.md), [ADR-0005](0005-var-yontemi-ve-kripto-kalibrasyonu.md), [ADR-0008](0008-sentetik-likidite-ve-slippage.md) |

---

## Durum

**Kabul Edildi.** Bu karar; stres senaryolarının biçimini, kripto fiyat şoklarının hangi korelasyon varsayımıyla birleştirileceğini, karşı taraf temerrüdünün özsermayeye etkisinin nasıl hesaplanacağını ve **stres kaybı / özsermaye** oranının erken uyarıyı nasıl beslediğini bağlar. ADR-0005'in (VaR/ES) tamamlayıcısıdır.

---

## Bağlam

1. **VaR/ES geçmişe bakar.** ADR-0005'teki tarihsel VaR, penceredeki en kötü günden daha kötüsünü öngöremez; parametrik VaR ise normal dönemlerde tahmin edilen kovaryans matrisine dayanır. Kripto piyasalarında normal günlerde 0,5–0,7 olan BTC/ETH/SOL korelasyonu LUNA (Mayıs 2022) ve FTX (Kasım 2022) haftalarında 0,9'un üzerine çıkmıştır. Kriz anında "çeşitlendirme faydası" tam ihtiyaç duyulduğu anda kaybolur.
2. **Asıl risk piyasa riski değil.** DemoBorsa'nın net açık pozisyonu küçüktür (seed: 10 BTC, 50 ETH, 10.000 FTT, ~77,75 mn TL özsermaye). Müşteri yükümlülükleri **aynen (in-kind)** borçlanılmıştır: BTC fiyatı düşünce hem BTC varlıkları hem BTC yükümlülükleri düşer, özsermaye yalnızca net pozisyon kadar etkilenir. Buna karşılık `offshore_ftx` maruziyeti (192,5 mn TL) toplam varlığın yalnızca %9,08'i, ama özsermayenin **2,48 katıdır** (RFC §1 tasarım notu). Bu risk ne VaR'da ne de ham yoğunlaşma payında görünür.
3. **Erken uyarı hedefi.** FTX çöküşünden ≥ 24 saat önce `YELLOW` (RFC §2 başarı ölçütü). Sürekli "2,48× → kırmızı" diyen bir metrik normal günlerde yanlış alarm üretir; hiç uyarmayan bir metrik ise işe yaramaz. Metrik, karşı taraf stres sinyalleriyle (FTT düşüşü, dondurma, `OVERDUE`) **dinamik** yükselmelidir (SYSTEM_DESIGN Akış C adım 3).
4. **Determinizm ve genişletilebilirlik.** Stres sonuçları replay'de bayt düzeyinde tekrarlanabilir olmalı (NFR-3) ve yeni bir senaryo yalnızca YAML ile eklenebilmelidir (NFR-13).

---

## Karar

### 1. Korelasyon: varsayılan `ρ = 1` ("stressed"), karşılaştırma için `ρ = 0` ("independent")

Her senaryoda kripto fiyat şoku bacakları `L_a = NOP_a · (p_a − p'_a)` şu formülle birleştirilir:

$$L_{kripto} = \sqrt{\sum_a L_a^2 + \rho\Big(\big(\sum_a L_a\big)^2 - \sum_a L_a^2\Big)}$$

- **`ρ = 1` (varsayılan):** formül düz toplama (`Σ L_a`) indirgenir; yani tüm şoklar **aynı anda ve stres büyüklüğünde** uygulanır ve bilanço tam yeniden değerlenir. Kriz korelasyonu varsayımı budur ve limit motoruna giden sayı bununla üretilir.
- **`ρ = 0` (`independent`) / ara değerler:** yalnızca karşılaştırma ve duyarlılık için. Her senaryo sonucu her iki değeri de taşır (`market_loss_comonotonic_try`, `market_loss_independent_try`); `rho_override` ile tüm senaryolar tek bir `ρ` ile koşturulabilir. Seed'de `crypto_crash_30` için: `ρ = 1` → **15,84 mn TL**, `ρ = 0` → **11,22 mn TL**; aradaki 4,6 mn TL "kriz anında kaybolan çeşitlendirme faydası"dır.
- **Kazançlar çeşitlendirilmez:** bacakların toplamı net kazanç ise (ör. short pozisyon + rali) düz toplam raporlanır; karekök formülü bir kazancı kayba çeviremez.
- **Korelasyon yalnızca kripto bacaklarına uygulanır.** Stablecoin depeg'i, `USDT/TRY` şoku ve karşı taraf temerrüdü **her zaman doğrusal toplanır**: bunlar ayrı risk kaynaklarıdır ve krizde birlikte gelir (FTX: FTT çöküşü + temerrüt + bank run aynı hafta).

### 2. Kayıp tanımı: tam yeniden değerleme, in-kind yükümlülük

Senaryo, **o anki** bilanço (bellekteki defter bakiyeleri + `ValuationSnapshot` fiyatları) üzerinde koşar:

```
kayıp = Σ_a NOP_a · (p_a − p'_a)                                  (piyasa: kripto, depeg, FX)
      + Σ_{temerrüt eden cp} (1 − geri_kazanım_cp) · Σ_a q_{cp,a} · p'_a   (karşı taraf)
      [+ ev net pozisyonunun stres derinliğinde tasfiye maliyeti, senaryo isterse]
```

- Stresli fiyat `p'_a = p_a · (1 + şok_a) · (1 + usdt_try_şoku)`; depeg eden stablecoin için `p'_a = depeg_a · USDT/TRY · (1 + usdt_try_şoku)` (SYSTEM_DESIGN §2.6: TL fiyatı daima `ASSET/USDT × USDT/TRY`; USDC asla 1 USDT varsayılmaz).
- Karşı taraf maruziyeti §2.4 atıf kuralını izler: `in_transit:offshore_ftx` gibi yoldaki hesaplar risk sahibine yazılır. Temerrüt kaybı **stresli fiyatla** hesaplanır; böylece `combined_ftx_crisis`'te FTT düşüşü ve temerrüt çift sayılmaz (önce ev pozisyonu yeniden değerlenir, sonra kalan bakiye kaybedilir).
- Çıktılar: kayıp, kayıp/özsermaye, stres sonrası özsermaye, **müşteri varlık açığı** (`max(0, −stres sonrası özsermaye)`) ve varlık bazında in-kind karşılama açığı (ör. FTX temerrüdünde 4,8 mn USDT ve 15.000 FTT eksik), varlık ve karşı taraf bazında kırılım.
- **Stres sonrası LCR** `risk.liquidity.compute_lcr` ile yeniden hesaplanır: stresli fiyatlar, `α × çekim çarpanı` (en fazla 1), banka katmanının (`tr_business_hours`) ufuk boyunca erişilemez sayılması ve temerrüt eden karşı tarafın dondurulması. Banka tatili/transfer durması **yalnızca likiditeyi** etkiler, ödeme gücünü değil.
- **Tasfiye maliyeti** ADR-0008'in sentetik derinliğiyle (`synthetic_order_book`, senaryonun `liquidity_multiplier`'ı) ev net pozisyonunun kapatılması için hesaplanır; her zaman raporlanır, kayba yalnızca `include_liquidation_cost: true` olan senaryolarda eklenir.

### 3. Senaryo seti ve biçimi (`config/stress_scenarios.yaml`)

Alanlar: `price_shocks` (göreli `ASSET/USDT`), `default_crypto_shock`, `depegs` (mutlak `ASSET/USDT`), `usdt_try_shock`, `counterparty_defaults` (geri kazanım oranı), `unreachable_tiers`, `withdrawal_multiplier`, `liquidity_multiplier`, `spread_multiplier`, `correlation`/`rho`, `weight`, `include_liquidation_cost`. Yeni senaryo = yeni YAML anahtarı (NFR-13).

**Seed sonuçları** (referans fiyatlar, `USDT/TRY = 35`, özsermaye 77,75 mn TL, Çarşamba 11:00 İstanbul; baz LCR = 4,86):

| Senaryo | İçerik | Kayıp (TL) | Kayıp / Özsermaye | Ağırlık | Stres sonrası LCR | Ödeme gücü |
|---|---|---:|---:|---:|---:|---|
| `crypto_crash_30` | BTC −30, ETH −35, SOL −45, FTT −50 %, 2× çekim, likidite ×0,5 | 15,90 mn | 0,205 | 1,0 | 2,44 | Sağlam |
| `ftx_counterparty_default` | `offshore_ftx` %0 geri kazanım | **192,50 mn** | **2,476** | 0,10 | 4,42 | **İflas** |
| `usdc_depeg_svb` | USDC → 0,87, banka durması, 3,5× çekim | 0,455 mn | 0,006 | 1,0 | 1,16 | Sağlam |
| `luna_style_contagion` | Kripto −25…−50 %, USDT/TRY −5 %, 5× çekim | 15,55 mn | 0,200 | 1,0 | 0,98 | Sağlam |
| `tr_bank_holiday` | Banka katmanı erişilemez, 1,5× çekim | 0 | 0 | 1,0 | 2,72 | Sağlam |
| `combined_ftx_crisis` | FTT −80 %, `offshore_ftx` temerrüdü, 5× çekim, likidite ×0,25 | 184,27 mn | 2,370 | 0,10 | 0,89 | **İflas** |

Gözlem: saf piyasa senaryoları özsermayenin ~%20'sini yer, çünkü müşteri yükümlülükleri in-kind'dır; DemoBorsa'yı batıran tek şey karşı taraf yoğunlaşmasıdır. Bu, RFC §1 tasarım notunun sayısal doğrulamasıdır.

### 4. Erken uyarı: sinyal ağırlıklı stres kaybı / özsermaye

- Her senaryonun bir **`weight`** (makullük, [0, 1]) değeri vardır. Piyasa/depeg/banka senaryoları `1,0`; uyarısız ani bir karşı taraf temerrüdü `0,10`. Limit motoruna giden metrik **`worst_loss_to_equity = max_s (weight_s × kayıp_s) / özsermaye`**'dir (`worst_loss_try`, `worst_scenario` ile). Ağırlıksız en kötü durum ayrıca `worst_full_*` ve `insolvent_scenarios` olarak raporlanır (bilgi amaçlı; alarm tetiklemez).
- **Karşı taraf stres sinyalleri** (`counterparty_signals`) her saat o anki snapshot üzerinde deterministik değerlendirilir ve ilgili senaryoların ağırlığını `max(ağırlık, kural.ağırlık)` yapar (istenirse geri kazanımı `min(...)` ile düşürür):

| Sinyal (`offshore_ftx`) | Koşul | Ağırlık | Seed'de `worst_loss_to_equity` |
|---|---|---:|---:|
| Yok | — | 0,10 | **0,248** (19,25 mn) |
| `token_drop` | FTT/USDT referansın (20) %30'undan fazla altında | 0,50 | FTT −%50 iken **1,24** (91,9 mn; özsermaye de 3,5 mn düşmüş) |
| `token_drop` | %60'tan fazla altında | 0,80 | — |
| `frozen` | Karşı taraf statik dondurulmuş, `lcr` yükünde dondurulmuş ya da `OVERDUE` transferin sahibi | 1,00 | **2,476** (192,5 mn) |

- Böylece FTX replay'inde FTT'nin çöküşü (7–8 Kasım), çekim dondurulmasından (`OVERDUE`) önce metriği sarı/kırmızı bölgeye iter; dondurma ise onu tam şiddete çıkarır. Eşik değerleri (`YELLOW`/`RED`) bu ADR'nin değil limit tanımlarının (Hafta 5, ADR-0004) konusudur; FTX replay'inde kalibre edilir.

### 5. Zamanlama ve sağlayıcı

`StressProvider` (`kind = "stress"`, `schedule = "hourly"`) ADR-0002'deki `MetricProvider` arayüzünü uygular ve watermark'ın saat sınırını geçtiği epoch'ta çalışır (NFR-5: stres en fazla 1 saat eski). Açık transferleri LCR sağlayıcısıyla aynı yoldan okur (salt-okunur PG / callable / yok). Yük `StressReport.to_dict()`'tir; tüm para `Decimal` (0,01 TL), oranlar 8 ondalık dizgedir; bayat fiyat (`stale_inputs`) ve eksik fiyat (`partial`) yayılır.

### 6. What-if listeleme (FR-5.5)

`what_if_listing` yeni bir varlığı (fiyat, beklenen müşteri mevduatı, ev envanteri, tutulduğu yer/karşı taraf, haircut, günlük volatilite) bilançoya ekler ve önce/sonra karşılaştırır: bilanço, karşı taraf maruziyetleri ve **HHI**, en büyük karşı taraf payı, LCR ve tüm senaryolarda en kötü stres kaybı. Varlığın senaryo şoku `default_crypto_shock × (vol / referans_vol)` (alt sınır −%95) ya da açıkça verilen şoktur; hiçbir senaryonun temerrüde sokmadığı bir karşı tarafta tutuluyorsa `whatif_default_<cp>` senaryosu (ağırlık 0,10, %0 geri kazanım) otomatik eklenir. Not: küçük ve yeni bir karşı taraf HHI'yi **düşürebilir** (dağılım artar) ama yeni bir tekil temerrüt senaryosu yaratır; bu yüzden HHI tek başına yeterli değildir.

---

## Değerlendirilen Alternatifler

| Alternatif | Neden reddedildi |
|---|---|
| **Tarihsel/EWMA korelasyon matrisiyle stres** | Kriz korelasyonu normal dönem tahmininden yüksektir; stresin amacı tam olarak bu tahmine güvenmemektir. VaR/ES zaten bu matrisi kullanır (ADR-0005). |
| **Yalnızca bağımsız (`ρ = 0`) birleştirme** | Kriz anında olmayan bir çeşitlendirme faydasını sayar; seed'de kaybı ~%30 eksik gösterir. Yalnızca karşılaştırma için tutulur. |
| **Ağırlıksız en kötü kayıp ile alarm** | FTX temerrüt senaryosu her zaman 2,48× özsermaye üretir; metrik normal günlerde sürekli kırmızı olur ve yanlış alarm hedefi (PLAN §5) ihlal edilir. |
| **Olasılıkla çarpılmış beklenen kayıp (PD × LGD × EAD)** | PD tahmini için veri yok; sahte hassasiyet üretir. `weight` açıkça "makullük" olarak adlandırılmış, yapılandırılabilir ve sinyallerle merdiven şeklinde artan, denetlenebilir bir parametredir. |
| **Temerrüt kaybını referans (stressiz) fiyatla hesaplamak** | Birleşik senaryolarda token düşüşü ile temerrüdü çift sayar. |

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **FTX tipi riski görünür kılar:** %9'luk bir varlık payının özsermayenin 2,48 katı olduğunu tek bir sayıyla gösterir; erken uyarı ham yoğunlaşmaya değil özsermayeye oranlı kayba dayanır (RFC §1).
- **Yanlış alarm kontrolü:** Normalde 0,25 civarında kalan metrik, yalnızca gözlenebilir karşı taraf sinyalleriyle (FTT düşüşü, dondurma, `OVERDUE`) yükselir.
- **Tamamlayıcılık:** VaR/ES "normal kötü gün", stres "olmamış ama makul kriz"; ikisi birlikte limit motoruna girer.
- **Determinizm ve genişletilebilirlik:** Saf `Decimal` fonksiyonlar, sabit sıralama; yeni senaryo/sinyal yalnızca YAML.

### Ödünleşimler ve Maliyetler
- **`ρ = 1` muhafazakârdır:** Bazı krizlerde (ör. USDC/SVB) kripto varlıkları birlikte düşmedi, hatta yükseldi. Ters yönlü (hedge) pozisyonlarda `ρ = 1` bacakları netleştirir; bu yüzden senaryo şoklarının yönleri gerçekçi seçilmelidir.
- **Ağırlıklar yargısaldır:** `0,10 / 0,50 / 0,80 / 1,00` merdiveni ve FTT eşikleri (%30, %60) Hafta 6 FTX replay'inde ölçülerek kalibre edilecektir; ilk alarm zamanı ve yanlış alarm sayısı `backtest/results.md`'de raporlanır.
- **Referans fiyat sabittir:** FTT için `reference_price_usdt: 20` seed fiyatıdır; uzun canlı çalışmada kayan bir zirve (rolling max) referansı gerekebilir.
- **Tasfiye maliyeti sentetik derinliğe dayanır** (ADR-0008 varsayımları geçerlidir) ve yalnızca ev net pozisyonunu kapsar; müşteri çekimlerini karşılamak için yapılacak zorunlu satışlar LCR tarafında izlenir.
- **İkinci tur etkiler modellenmez:** Temerrüdün başka karşı taraflara bulaşması, fiyat-likidite sarmalı ve çekimlerin fiyatı etkilemesi senaryo tasarımına (birleşik senaryolar) bırakılmıştır.
