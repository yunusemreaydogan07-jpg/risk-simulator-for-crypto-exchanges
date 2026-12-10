# ADR 0008: Geçmiş Emir Defteri Olmadan Sentetik Likidite, Slippage ve Kripto LCR Erişim Kuralları

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0008 |
| **Durum** | Kabul Edildi (Hafta 6 kriz kalibrasyonu parametreleri güncelleyebilir) |
| **Kapsam** | `risk/liquidity.py`, `risk/liquidity_models.py`, `config/liquidity.yaml` (Likidite riski, Hafta 4) |
| **İlişkili Dokümanlar** | [RFC-0001](../RFC.md), [SYSTEM_DESIGN FR-1.4, FR-5.2, Akış B/C, §2.4, §2.6](../SYSTEM_DESIGN.md), [ADR-0001](0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md), [ADR-0003](0003-ledger-tutarlilik-ve-degerleme.md), [config/liquidity.yaml](../../config/liquidity.yaml), [config/locations.yaml](../../config/locations.yaml) |

---

## Durum

**Kabul Edildi.** Bu karar, DemoBorsa likidite riski metriklerinin (kripto LCR, gecikmiş çekim / `OVERDUE` türetimi, emir defteri slippage'ı) hesaplanma kurallarını ve tarihsel L2 verisi bulunmayan kriz replay'lerinde kullanılacak sentetik derinlik modelini bağlayıcı hâle getirir. Parametre değerleri (α, haircut'lar, derinlik parametreleri) Hafta 4 varsayımlarıdır; Hafta 6 kriz replay kalibrasyonunda güncellenebilir, ancak kuralların yapısı bu ADR'ye bağlıdır.

---

## Bağlam

Likidite riski iki soruya cevap verir: (1) "Stres altında 24 saat içinde müşterilere ödeyebileceğimiz para var mı?" (kripto LCR) ve (2) "X TL'lik varlığı satarsam fiyat ne kadar kayar?" (slippage). Tasarım aşamasında dört sorun tespit edilmiştir:

1. **Tarihsel emir defteri yok:** 2022 FTX / LUNA ve 2023 USDC krizlerinin L2 emir defteri verisi yalnızca ücretli kaynaklarda (ör. Tardis.dev) bulunur. Proje bütçesi buna izin vermez; `data.binance.vision` yalnızca kline/trade verir. Canlı modda `ingest/clients.py` (`fetch_orderbook`) gerçek L2 derinliği sağlayabilir, ancak replay'de aynı kod yolunun çalışması (NFR determinizm) için derinliğin **deterministik** bir modelden gelmesi gerekir.
2. **Erişilebilirlik zamana bağlıdır:** Aynı bakiye cumartesi gecesi ile çarşamba öğlen farklı likiditedir. TL banka hesapları yalnızca TR mesai penceresinde (Europe/Istanbul, `config/locations.yaml`) hareket eder; saklama kuruluşu T+1 iş günüyle öder. Bu kararın duvar saatine değil `as_of` (`event_time`) değerine bağlı olması replay determinizmi için şarttır (§2.5).
3. **Yoldaki para ve sessiz donma (FR-1.4, Akış C):** FTX krizinde bakiyeler çöküşe kadar doğru göründü; ilk belirti paranın gelmemesiydi. `in_transit` bakiyesinin LCR payına girmesi ve süresi geçen transferin karşı tarafının likit sayılmaya devam etmesi sahte güven üretir.
4. **Fiyat riski ve likidasyon indirimi:** FTT gibi düşük likiditeli bir varlık ile USDT aynı TL değerinde aynı likiditeyi temsil etmez.

---

## Karar

### 1. Kripto LCR Tanımı (`compute_lcr`)
- $\text{LCR} = \dfrac{H}{\alpha \cdot L}$. `H`: `as_of`'tan itibaren **24 saatlik ufukta** erişilebilen, haircut uygulanmış likit varlıkların TL değeri; `L`: `liabilities:customer_pool` TL değeri (haircut'sız); `α`: stres çekim oranı.
- **`α = 0,20` (24 saat).** Gerekçe: FTX'te 72 saatte müşteri varlıklarının kabaca üçte biri çekildi (~%10–15/gün); 2022 Aralık Binance dalgasında oran daha düşüktü. %20, gözlenen günlük zirvenin üzerinde muhafazakâr bir stres varsayımıdır.
- `H` katkısı: `miktar × p_TRY × (1 − asset_haircut) × (1 − tier_haircut)`; negatif varlık bakiyesi haircut'sız (muhafazakâr) girer.
- **Varlık haircut'ları:** `TRY 0`, `USDT/USDC %2`, `BTC %5`, `ETH %7`, `SOL %15`, `FTT %50`, tanımsız varlık `%20`. Fiyat eksikse katkı `0` olur ve varlık `stale_inputs`'a eklenir (iyimser değer asla üretilmez).
- **Bayatlık:** Sonuç, kullanılan varlıkların `AssetValuation.stale_inputs` birleşimini taşır (`USDT/TRY` dahil) ve `partial` bayrağını değerleme snapshot'ından devralır (§2.5 yayılım kuralı).
- **Referans bantlar (bilgi amaçlı, limit motoru Hafta 5):** `LCR < 1,0` kırmızı, `1,0 ≤ LCR < 1,5` sarı, aksi yeşil. `α·L = 0` ise LCR `None` (yeşil).

### 2. Erişim Katmanı Kuralları (`assess_access`, `as_of`'a göre)

| `access_tier` | Kural (mod) | Varsayılan sonuç |
|---|---|---|
| `instant` | `latency`: rota SLA'sı (`route_slas_minutes`) ≤ ufuk ise erişilebilir | %100 |
| `hours_6` | `latency` (soğuk cüzdan SLA 360 dk ≤ 24 saat) | %100 (tier haircut 0, yapılandırılabilir) |
| `tr_business_hours` | `business_window`: `[as_of, as_of+24s]` içinde TR mesai penceresinin toplam açık süresi ≥ `min_open_minutes` (varsayılan: hesabın rota SLA'sı, 30 dk) ise erişilebilir. Şu an açıksa `reachable` (`haircut`), kapalı ama ufukta açılıyorsa `deferred` (`deferred_haircut`, varsayılan 0) | Hafta içi gündüz / hafta içi gece: %100; **Cuma 16:30 sonrası, Cumartesi, Pazar sabah 09:30 öncesi (ufukta pencere yok): %0** |
| `t_plus_1` | `settlement_days`: işlem günü = bugün (iş günü ve kapanıştan önce ise) yoksa sonraki iş günü; valör = işlem günü + 1 iş günü, saat 09:30 (`next_business_day_settle_*`). Valör ≤ `as_of + 24s` ise erişilebilir | Pzt–Per mesai içinde (09:30 sonrası) %100; akşam, Cuma, hafta sonu %0 |
| `variable` (market maker) | `latency` + tier haircut | %75 (haircut %25: tahsisatın bir kısmı açık emirlerde) |
| `instant_or_frozen` (offshore_ftx) | `latency`; karşı taraf dondurulmuşsa 0 | Normalde %100, donmuşsa %0 |
| `in_transit` | **Yapılandırılamaz** (FR-1.4) | **Her zaman %0** |
| tanımsız katman | Muhafazakâr | %0 (`unknown_tier`) |

- **Donmuş karşı taraf kuralı katmandan bağımsızdır:** Açıkça işaretlenen (`frozen_counterparties`, ör. senaryo/operasyon) veya `OVERDUE` transferden türetilen karşı tarafın **tüm** konum bakiyesi `H`'de 0 sayılır. Karşı taraf anahtarı `assets:<ad>` biçimindedir; çıplak ad (`offshore_ftx`) normalize edilir.
- Takvim `config/locations.yaml` `tr_business_hours` bloğundan okunur (`ledger.mapper.LocationsConfig` yeniden kullanılır); tatiller `holidays` listesine eklendiğinde otomatik uygulanır. Yeni anahtarlar `locations.yaml`'a değil `config/liquidity.yaml`'a eklenir.

### 3. `OVERDUE` Türetimi ve "Beklenen Varışlar" (`detect_overdue`)
- `OVERDUE ⇔ as_of > expected_by + grace` (katı eşitsizlik; `grace` varsayılan 0). Durum **tabloya yazılmaz**, yevmiyesi yoktur; her epoch'ta açık transferlerden yeniden türetilir (§2.4).
- `as_of`'ta açık transfer: `initiated_at ≤ as_of` ve (`status = 'INITIATED'` veya `settled_at > as_of`). Böylece geçmiş bir `as_of` için yapılan replay sorgusu da deterministiktir (`fetch_open_transfers`).
- `OVERDUE` kalemin risk sahibi (`internal_transfers.counterparty_ref`) **donmuş şüphelisi** sayılır ve kalan bakiyesi LCR payından düşer (Akış C). `self` transferleri (`counterparty_ref = NULL`) kimseyi dondurmaz.
- Gecikmemiş açık transferler `expected_by` sırasıyla **"beklenen varışlar"** listesinde TL değeriyle döner; orana girmez, yalnızca bağlamdır. Kalem `OVERDUE` olduğunda listeden çıkar.

### 4. Emir Defteri Slippage'ı (`walk_order_book`, `estimate_slippage_try`)
- Satışta alış kademeleri en iyi fiyattan aşağı, alımda satış kademeleri yukarı doğru yürünür. Çıktı: VWAP (18 ondalık, `ROUND_HALF_EVEN`), mid'e göre slippage (bps, pozitif = maliyet), doldurulan/doldurulamayan miktar, `insufficient_depth` bayrağı, kotasyon ve TL cinsinden maliyet.
- "X TL'lik A satarsam?" sorusu: miktar = `X / p_TRY(A)` (MTM fiyatı, 1e-8'e aşağı yuvarlanır), maliyet `USDT/TRY` ile TL'ye çevrilir.

### 5. Sentetik Derinlik Modeli (`synthetic_order_book`)
- Mid etrafında simetrik, deterministik L2 defter. Kademe `i` (0'dan başlar):
  - fiyat: $\text{mid} \times \left(1 \mp \dfrac{(\text{half\_spread\_bps} + i \cdot \text{tick\_bps}) \cdot s}{10000}\right)$
  - kotasyon tutarı: $\text{base\_depth\_quote} \times \text{decay}^i \times m$
- `m` = `liquidity_multiplier` (krizde < 1), `s` = `spread_multiplier` (varsayılan `1/m`; senaryodaki `liquidity_spread_multiplier` doğrudan verilebilir). Alış fiyatı aşağı, satış fiyatı yukarı, miktar aşağı yuvarlanır (muhafazakâr), hepsi 1e-8.
- **Kalibrasyon varsayımları (Hafta 4, USDT kotasyonlu):** BTC: 1,5 mn USDT/kademe, %0,90 azalma, 0,5 bps yarı makas, 2 bps adım; ETH: 0,8 mn; SOL: 0,2 mn; FTT: 50 bin USDT, %0,80 azalma, 15 bps adım; USDC: 2 mn, 1 bps adım. Değerler 2022 sonu Binance spot ±%1 derinliğinin kamuya açık özet gözlemlerinden (Kaiko/CCData raporları) kaba mertebe olarak seçilmiştir. Hafta 6'da kriz günleri kline hacmi ve fiyat etki ölçümleriyle (ör. 1 dk getiri / işlem hacmi oranı) yeniden kalibre edilecektir.
- Canlı modda gerçek L2 (`OrderBookDepth`) varsa o kullanılır; replay'de sentetik defter kullanılır. Her iki yol aynı `walk_order_book` fonksiyonundan geçer.

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **Deterministik ve saat-bağımsız:** Erişilebilirlik, `OVERDUE` ve sentetik derinlik yalnızca `as_of`, defter bakiyesi, açık transferler ve config'e bağlıdır; aynı seed ile replay aynı LCR'yi ve aynı alarm zamanlarını üretir.
- **FTX sinyali görünür:** Transfer başladığında 105 mn TL `in_transit`'e geçer ve LCR'den düşer; `expected_by` aşıldığında `offshore_ftx`'in kalan bakiyesi de 0 sayılır. Bakiye "doğru" görünse bile LCR düşer.
- **Zaman duyarlılığı:** Cumartesi gecesi banka ve saklama bakiyeleri (seed'de ~492 mn TL likit) 0 sayılır; hafta sonu bank run'ı hafta içinden daha erken alarm üretir.
- **Ücretsiz veriyle slippage:** Ücretli L2 arşivi olmadan kriz replay'inde "X satarsam ne olur?" sorusu cevaplanabilir; kriz çarpanı derinliği daraltıp makası açar.

### Ödünleşimler ve Maliyetler
- **Haircut ile çekim yönü:** SYSTEM_DESIGN Akış B türetimi `ΔH = ΔW` varsayar (LCR, `H < L` iken her çekimde düşer). Haircut'lu modelde `h` haircut'lı varlıkla ödenen çekim `H`'yi `(1−h)·ΔW` kadar düşürür; LCR ancak `H/L < 1−h` iken düşer. Neredeyse tam rezervli seed bilançosunda `H/L ≈ 0,973` olduğundan **BTC (%5) çekimi LCR'yi çok az yükseltir**, USDT/TRY çekimi düşürür. Bu, tek varlıklı rezervde oranın sabit kalmasının matematiksel sonucudur; Akış B metninin bu koşulla nitelendirilmesi önerilir. Bank run ilerledikçe sıcak cüzdanın soğuk cüzdandan beslenmesi (`in_transit`) ve TL çekimleri oranı yine düşürür.
- **Tek tip α:** Tüm varlıklar için aynı çekim oranı kullanılır; varlık bazında (ör. stablecoin'de daha yüksek) çekim oranı ve varlık uyumsuzluğu (BTC rezerviyle TL çekimi karşılanamaz) ilk sürümde modellenmemiştir.
- **Sentetik derinlik bir varsayımdır:** Gerçek kriz defterlerinde tek taraflı çekilme (alış tarafının boşalması) ve kademeler arası boşluklar görülür; simetrik geometrik model bunları yakalamaz. Slippage sonuçları mertebe göstergesi olarak okunmalıdır.
- **Agresif dondurma:** Herhangi bir `OVERDUE` transfer, karşı tarafın tüm bakiyesini 0 sayar (banka EFT gecikmesi dahil). Yanlış alarm riski `grace_minutes` ve `freeze_counterparty` parametreleriyle yönetilir; varsayılan bilinçli olarak muhafazakârdır.
- **Mesai kuralı ikilidir:** Bankanın ufukta açılması yeterlidir; sabah EFT kuyruğu yoğunluğu `deferred_haircut` ile ayrıca fiyatlanabilir (varsayılan 0).
