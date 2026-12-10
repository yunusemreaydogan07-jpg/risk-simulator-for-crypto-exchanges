# ADR 0005: VaR Yöntemi Seçimi (Tarihsel / Parametrik / EWMA) ve Kripto Kalibrasyonu

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0005 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `risk/market.py`, `risk/market_models.py` (Piyasa Riski, FR-5.1, Hafta 4) ve `config/market_risk.yaml` |
| **İlişkili Dokümanlar** | [RFC-0001](../RFC.md), [SYSTEM_DESIGN §1.1 FR-5.1, NFR-3, NFR-5, §2.5 madde 10, §2.6](../SYSTEM_DESIGN.md), [ADR-0001](0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md), [ADR-0003](0003-ledger-tutarlilik-ve-degerleme.md), [config/market_risk.yaml](../../config/market_risk.yaml) |

---

## Durum

**Kabul Edildi.** Bu karar, DemoBorsa'nın `equity:house_inventory` hesabındaki net açık pozisyonu üzerinde hesaplanan %99 1 günlük VaR, Expected Shortfall (ES) ve EWMA volatilite metrikleri için bağlayıcı yöntem ve kalibrasyon kuralıdır. ADR-0006 (stres altında `ρ → 1`) bu kararın tamamlayıcısıdır.

---

## Bağlam

FR-5.1, borsanın kendi envanteri üzerindeki piyasa riskinin varlık bazında net açık pozisyon, %99 1 günlük tarihsel ve parametrik VaR, ES ve EWMA volatilite ile izlenmesini ister. Seed bilançosunda (`2022-11-06`) DemoBorsa'nın kripto envanteri **57,75 mn TL**'dir (`10 BTC`, `50 ETH`, `200.000 USDT`, `100.000 USDC`, `10.000 FTT`); `20 mn TL` nakit TRY ise TL bazında piyasa riski taşımaz. Bu, toplam `77,75 mn TL` özsermayenin %74'üdür; dolayısıyla piyasa riski özsermaye yeterliliğinin doğrudan belirleyicisidir.

Yöntem seçimini zorlaştıran beş kripto/platform özelliği tespit edilmiştir:

1. **Kalın Kuyruklar (Fat Tails) ve Sıçramalar:** Kripto günlük getirilerinin basıklığı normal dağılımın çok üzerindedir. FTX haftasında `FTT` bir günde ~%-75, LUNA tamamen sıfırlanmış, USDC SVB hafta sonunda `0,87 USDT`'ye düşmüştür. Normal dağılım varsayan bir modelde bu hareketler "on binlerce yılda bir" olaylar gibi görünür; %99 VaR kuyruğu sistematik olarak düşük tahmin edilir.
2. **VaR'ın Kuyruk Körlüğü:** VaR yalnızca bir eşiği söyler, eşiğin ötesindeki kaybın büyüklüğünü söylemez ve alt-toplamsal (subadditive) değildir. `FTT` gibi "çoğu gün sakin, bazen çöken" varlıklarda %99 VaR, kuyruk felaketini tamamen gizleyebilir.
3. **Rejim Değişimi ve Tepki Hızı:** Kriz anında oynaklık birkaç gün içinde katlanır. 365 günlük eşit ağırlıklı pencere yeni rejime haftalar sonra uyum sağlar; erken uyarı (`>= 24 saat`) hedefi için bu çok yavaştır.
4. **`USDT/TRY` Ortak Faktörü:** Tüm kripto varlıkların TL fiyatı `p_USDT(A) × USDT/TRY` zincirinden gelir (ADR-0001). TL bazında getiriler bu ortak kur faktörünü içerir; `TRY`'nin fiyatı sabit `1`'dir.
5. **Replay Determinizmi (NFR-3):** Aynı senaryo iki kez koşulduğunda aynı VaR üretilmelidir (risk katmanında `1e-9` tolerans). `float` toplama sırası ve çok iş parçacıklı BLAS bu garantiyi bozabilir (SYSTEM_DESIGN §2.5 madde 10).

---

## Karar

### 1. Üç Yöntem Birlikte Hesaplanır, Birincil Limit Metriği Tarihsel ES'dir
`compute_market_risk()` saatlik batch'te (SYSTEM_DESIGN §2.6) üç yöntemi aynı girdiler üzerinde yan yana üretir (`config/market_risk.yaml → methods`):

| Yöntem | Model | Rolü |
|---|---|---|
| `historical` | Tarihsel senaryolar üzerinde **tam yeniden değerleme**: `ΔV_s = Σ_a V_a · (exp(k·r_{a,s}) − 1)` | **Birincil.** Kalın kuyruğu ve gerçekleşmiş korelasyonu dağılım varsayımı olmadan taşır; limit motoru `historical` ES'ye bağlanır |
| `parametric` | Delta-normal varyans–kovaryans: `σ_P = k·√(Vᵀ Σ V)`, eşit ağırlıklı örneklem kovaryansı (`N−1`) | Kıyas/backtest çapası; düzgün, kolay açıklanır; normal varsayımı nedeniyle kuyruğu düşük tahmin ettiği bilinerek raporlanır |
| `parametric_ewma` | Aynı formül, RiskMetrics EWMA kovaryansı | **Erken uyarı göstergesi.** Rejim değişimine günler içinde tepki verir |

- Parametrik yöntemlerde `VaR = z_α · σ_P`, `ES = σ_P · φ(z_α) / (1 − α)` (sıfır ortalama; 1 günlük beklenen getiri ihmal edilir, ihtiyatlıdır).
- **Tarihsel VaR/ES tanımı:** Kayıplar pozitif işaretlidir. `N` senaryo için `k = ⌈N·α⌉` (`Decimal` ile tam hesaplanır), `VaR = L_(k)` (artan sırada), `ES = ortalama(L_(k) … L_(N))`. Böylece `ES ≥ VaR` her zaman sağlanır. Örnek: `N = 100` → VaR ikinci en büyük kayıp, ES en büyük iki kaybın ortalaması.
- **Neden ES birincil?** ES alt-toplamsaldır (tutarlı risk ölçüsü) ve VaR eşiğinin ötesindeki kayıp büyüklüğünü görür. Basel FRTB de %97,5 ES'ye geçmiştir; DemoBorsa, kripto kuyruğu daha kalın olduğu için %99 ES'yi kullanır.

### 2. Getiri Tanımı: Log Getiri, Günlük UTC Kapanış, Tam Yeniden Değerleme
- **Log getiri** `r = ln(P_t / P_{t−1})` seçilmiştir: zaman-toplamsaldır (gün içi veriden `√t` ölçeklemesi ve toplulaştırma tutarlıdır) ve tam yeniden değerlemede `exp(r) − 1 > −1` olduğu için fiyat hiçbir senaryoda negatife düşmez. Basit getiri ile `−%90` hareketlerin `√t` ölçeklemesi `−%100`'ün altına taşabilirdi.
- Getiriler **TL fiyatları** üzerinden hesaplanır; `USDT` pozisyonunun risk faktörü `USDT/TRY` serisidir, diğer varlıklar `compose_try_prices()` ile `ASSET/USDT × USDT/TRY` zincirinden kurulur. `TRY` sabit `1` olduğundan risk hesabından çıkarılır ve `base_currency_try` olarak ayrıca raporlanır.
- **Yeniden örnekleme:** Fiyatlar sağdan kapalı, UTC hizalı kovalara (`(son − Δ, son]`) bölünür; kova kapanışı kovadaki son gözlemdir. Yalnızca `son ≤ as_of` olan tamamlanmış kovalar kullanılır → replay'de **ileriye bakma (look-ahead) yoktur**. Getiri yalnızca tüm pozisyonlu varlıklar için mevcut olan **ardışık** kovalar arasında üretilir; boşluk iki günlük getiriye dönüştürülmez.
- Varsayılan örnekleme `1440` dk (günlük). Gün içi örnekleme (`sample_period_minutes: 60` gibi) desteklenir; VaR ve volatilite `k = √(ufuk / örnekleme periyodu)` ile ufka ölçeklenir ve sonuçta `time_scaling_factor` olarak raporlanır. Bu, getirilerin bağımsız olduğu varsayımına dayanır ve kriz kümelenmesinde riski düşük tahmin edebilir; bu nedenle varsayılan günlük veridir.

### 3. EWMA Kalibrasyonu: `λ = 0,94`
- Varyans özyinelemesi (sıfır ortalama, RiskMetrics): `v_1 = r_1²`, `v_t = λ·v_{t−1} + (1 − λ)·r_t²`; kovaryans aynı özyinelemeyle `r_a·r_b` üzerinden hesaplanır ve her zaman pozitif yarı-tanımlıdır.
- **`λ = 0,94`** (günlük veri için RiskMetrics standardı) seçilmiştir: etkin hafıza ≈ `1/(1−λ) ≈ 17` gün, yarı ömür ≈ 11 gündür. En son günün karesel getirisi varyans tahmininde `%6` ağırlık alır; 365 günlük eşit ağırlıklı pencerede bu ağırlık `1/365 ≈ %0,27`'dir. Böylece tek bir `−%25` şok günü EWMA volatilitesini bir günde katlarken eşit ağırlıklı tahmini ancak sınırlı yükseltir. `0,97` (aylık RiskMetrics) kriz için fazla yavaş, `0,90` ise sakin dönemde gürültülü ve yanlış alarm üretmeye yatkın bulunmuştur.
- Başlangıç değeri `r_1²`'nin ağırlığı `λ^{N−1}`'dir; `N = 365`'te ihmal edilebilir (`~10^{-10}`). `λ` config üzerinden değiştirilebilir ve FR-9.2 VaR backtest'i (Hafta 6) ile yeniden kalibre edilecektir.
- Yıllıklandırma kripto piyasası 7/24 açık olduğu için `√365` ile yapılır (`annualization_days: 365`).

### 4. Pencere, Minimum Gözlem ve Veri Kalitesi Bayrakları
- `lookback_days: 365`, `min_observations: 30`. Hizalanmış getiri sayısı `min_observations` altında ise veya pozisyonlu bir varlığın hiç fiyat geçmişi yoksa sonuç **çökmeden** `insufficient_data = True`, `var_try = None` (ve `missing_history`) olarak döner. %99'da `N < 100` iken VaR en kötü senaryoya çöker (`VaR = ES = max kayıp`); bu davranış bilinçli olarak kabul edilmiş ve `details.tail_rank / tail_size` ile görünür kılınmıştır. Düzenleyici düzeyde güvenilirlik için `N ≥ 250` önerilir.
- **Sıfır pozisyon:** Hiç kripto maruziyeti yoksa VaR = ES = `0,00` ve `zero_position = True`; fiyat geçmişi gerekmez.
- **Bayatlık yayılımı (SYSTEM_DESIGN §2.6):** Sonucun `stale_inputs` alanı, sıfırdan farklı maruziyeti olan varlıkların snapshot bayat girdilerinin birleşimidir (`USDT/TRY` bayatlarsa tüm kripto VaR'ı bayattır). Ek olarak son fiyat gözlemi `as_of`'tan `history_max_age_minutes` (varsayılan 2 gün) daha eski olan varlık için `history:<VARLIK>` eklenir. Snapshot'ın `partial` bayrağı da taşınır. `limit-engine` bayat VaR ile durumu iyileştiremez.

### 5. Sayısal Determinizm ve `Decimal` Sınırı
- Pozisyon, fiyat ve sonuç tutarları modül sınırında `Decimal`'dir (ADR-0003); `to_dict()` hepsini string olarak serileştirir. İstatistik içinde yalnızca `risk/` katmanında izin verilen `Decimal → float64` dönüşümü yapılır.
- Tüm toplamlar `math.fsum` ile (doğru yuvarlanmış, dolayısıyla sıradan bağımsız) ve sıralı varlık/zaman düzeninde alınır; çıktılar `ROUND_HALF_EVEN` ile `0,01 TL` (oranlar `1e-12`) kuantumuna yuvarlanır.
- **`numpy` bağımlılığı eklenmemiştir.** 6 varlık × 365 gözlemlik matrisler saf Python/stdlib (`math`, `statistics.NormalDist`) ile milisaniyeler içinde hesaplanır; böylece BLAS iş parçacığı kaynaklı belirsizlik riski tamamen ortadan kalkar. İleride `numpy` gerekirse `OMP_NUM_THREADS=1` ve eşdeğerleri zorunludur (SYSTEM_DESIGN §2.5 madde 10).

### 6. Hesaplama Sıklığı
- **Net açık pozisyon** (`net_open_positions(snapshot)`) her epoch'ta, MTM snapshot'ı ile birlikte hesaplanır (ucuz, `< 2 sn`).
- **VaR/ES** saatte bir (simüle saat, watermark koşuluyla) ve talep üzerine; **EWMA volatilite** günlük örneklemede her yeni kova kapanışında değişir, gün içi örneklemede dakikalık güncellenebilir. Kesin sınır ADR-0002'de belirlenir.

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **Kuyruk Görünürlüğü:** Tarihsel tam yeniden değerleme ve ES, `FTT`/`USDC` tipi sıçramaları dağılım varsayımı olmadan yakalar; normal parametrik VaR ile aradaki fark modelin kuyruk riski hakkında doğrudan bir gösterge sunar.
- **Erken Uyarı:** EWMA kovaryanslı parametrik VaR, kriz başlangıcında eşit ağırlıklı yöntemlere göre belirgin şekilde hızlı yükselir (testte tek bir `−%25` şokla doğrulanmıştır).
- **Determinizm ve Denetlenebilirlik:** Saf Python, `fsum` ve `Decimal` sınırı sayesinde aynı girdiler bayt düzeyinde aynı JSON'u üretir; her sonuç `as_of`, pencere başlangıç/bitişi, gözlem sayısı, ölçekleme faktörü ve bayat girdileri taşır (NFR-5, NFR-8).
- **Dayanıklılık:** Yetersiz veri, eksik varlık geçmişi, sıfır pozisyon ve bayat fiyat durumları istisna fırlatmak yerine işaretli sonuç üretir; risk motoru döngüsü kesilmez.

### Ödünleşimler ve Maliyetler
- **Tarihsel Yöntem Geçmişle Sınırlıdır:** Penceredeki en kötü günden daha kötüsünü öngöremez ve yeni listelenen bir coin için anlamlı sonuç üretmek uzun süre alır (`insufficient_data`). Bu boşluk Hafta 6 stres senaryoları ve ADR-0006'daki `ρ → 1` varsayımıyla kapatılır.
- **Parametrik Yöntem Delta-Normaldir:** Pozisyon log getiride doğrusal varsayılır ve normal kuyruk kullanılır; büyük hareketlerde kaybı düşük tahmin eder. Bu bilinçli olarak yalnızca kıyas/erken uyarı rolüyle sınırlandırılmıştır.
- **`√t` Ölçeklemesi:** Gün içi veriden 1 günlük ufka geçiş, otokorelasyon ve oynaklık kümelenmesini yok sayar. Varsayılan günlük örnekleme bu hatayı önler ancak kısa replay'lerde (FTX: 6 gün) yeterli gözlem için senaryo öncesi geçmiş fiyat penceresinin (`lookback_days`) arşivden sağlanması gerekir.
- **Tek `λ` Tüm Varlıklar İçin:** RiskMetrics yaklaşımı varlık bazında farklı kalıcılığı göz ardı eder; GARCH gibi daha zengin modeller kalibrasyon ve determinizm maliyeti nedeniyle kapsam dışı bırakılmıştır.
- **Küçük Örneklemde Kaba Kuyruk:** `N < 100` iken %99 VaR en kötü senaryoya eşittir; değer ayrık sıçramalar gösterebilir. Bu durum `tail_rank`/`tail_size` ile raporlanır ve backtest'te (FR-9.2) izlenir.
