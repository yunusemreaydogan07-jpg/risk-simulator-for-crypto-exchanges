# ADR 0001: Çoklu Borsa Medyan Fiyat, Manipülasyon Koruması ve MTM Fiyatlama Zinciri

| Alan | Değer |
|---|---|
| **ADR Numarası** | 0001 |
| **Durum** | Kabul Edildi |
| **Kapsam** | `ingest/` (Piyasa Verisi Çekme & Medyan Agregasyon) ve `valuation/` (MTM TL Değerleme Katmanı, Hafta 2) |
| **İlişkili Dokümanlar** | [RFC-0001](../RFC.md), [SYSTEM_DESIGN §2.2, §2.5, §2.6](../SYSTEM_DESIGN.md), [ADR-0003](0003-ledger-tutarlilik-ve-degerleme.md), [config/pricing.yaml](../../config/pricing.yaml) |

---

## Durum

**Kabul Edildi.** Bu karar, DemoBorsa risk platformunun canlı ve tarihsel fiyat besleme hattı (`ingest/`) ile `Mark-to-Market` değerleme katmanı (`valuation/`) için bağlayıcı mimari kural olarak uygulanacaktır.

---

## Bağlam

[ADR-0003](0003-ledger-tutarlilik-ve-degerleme.md) uyarınca DemoBorsa defteri (`ledger/`) tüm bakiyeleri orijinal varlık biriminde tutar; anlık TL değerlemesi ve risk metrikleri ise piyasa fiyatlarına bağımlı ayrı bir değerleme katmanında yürütülür. Bu ayrım defter tutarlılığını korusa da değerleme ve risk motorunu doğrudan **piyasa verisi kalitesine** bağımlı kılar.

Tasarım aşamasında fiyat besleme hattında dört temel finansal ve operasyonel risk tespit edilmiştir:

1. **Tek Borsa Manipülasyonu ve Anlık İğne (Flash Wick) Riski:** Yalnızca tek bir borsanın spot API'sine güvenildiğinde, o borsadaki sığ likidite kaynaklı anlık fiyat iğnesi, API hatası veya manipülatif işlem tüm DemoBorsa özsermaye hesabını (`house_equity_try`) bozar ve sahte kırmızı/sarı limit alarmları tetikler (NFR-10 ihlali).
2. **`USDT/TRY` ve Stabil Kripto (`USDC`) Sabitleme Körlüğü:** Çoğu küresel borsada (`OKX` gibi) doğrudan `USDT/TRY` paritesi bulunmazken, kriz anlarında stabil paralar da değer kaybedebilir (Mart 2023 SVB/USDC krizinde `USDC = 0,87 USDT`). `USDC`'nin `1 USDT` varsayılması veya `ingest/` içinde erken TL dönüşümü yapılması depeg riskini tamamen gizler ve veri kaynaklarını birbirine karıştırır.
3. **Delist Edilmiş Tarihsel Pariteler ve Arşiv Eksikliği:** Kriz replay'lerinde (`FTX` / `LUNA`) kritik rol oynayan `FTTUSDT`, `LUNAUSDT` gibi pariteler canlı API'lerden kaldırılmıştır. Ayrıca tarihsel arşivlerde (`data.binance.vision`) veya `USDT/TRY` serilerinde zaman zaman boşluklar oluşabilir.
4. **Sessizce Bayatlayan Fiyatlar ve Saat Kayması:** Bir veri kaynağı durduğunda son bilinen fiyatın süresiz geçerli sayılması, risk ekibine yanlış bir "her şey yolunda" hissi verir. Üstelik `1 gün = 1 dk` hızında çalışan replay modunda bayatlık denetiminin duvar saatine (`now()`) göre değil, olayın kendi `event_time` damgasına ve çift saatli bariyer modeline göre deterministik çalışması şarttır.

---

## Karar

Yukarıdaki riskleri ortadan kaldırmak için aşağıdaki dört mimari kural zorunlu tutulmuştur:

### 1. Çoklu Borsa Medyanı ve Sapan Kaynak (Outlier) Filtresi (`ingest/aggregator.py`)
- Tüm fiyat ve emir defteri hesaplamalarında **`decimal.Decimal`** kullanılır (`float` kesinlikle yasaktır). JSON yanıtlarındaki fiyat alanları doğrudan `Decimal`'e ayrıştırılır.
- Aynı `(asset, quote_asset)` çifti için birden fazla kaynaktan (`Binance`, `OKX` vb.) gelen teklifler kaynak sayısına göre üç kurala tabi tutulur (`config/pricing.yaml`):
  - **`>= 3` kaynak:** Kesin `Decimal` medyanı hesaplanır (çift sayıda ortadaki iki değerin ortalaması). Medyandan göreli sapması `|p - medyan| / medyan > outlier_deviation_pct` (varsayılan **`0.02` = %2**) olan kaynaklar **`rejected_sources`** listesine alınarak elenir; kalan kabul edilmiş kaynakların medyanı nihai fiyat olur.
  - **`2` kaynak:** Göreli makas `|p1 - p2| / min(p1, p2)` hesaplanır. Makas `<= two_source_max_spread_pct` (varsayılan **`0.01` = %1**) ise iki fiyatın `Decimal` orta noktası alınır. Makas eşiği aşılırsa `spread_warning = True` işaretlenir ve biliniyorsa son güvenilir fiyata (`last_trusted_price`) en yakın kaynak seçilir.
  - **`1` kaynak:** Fiyat kabul edilir ancak **`single_source = True`** ile işaretlenir.
- **`ingest` hiçbir zaman `TRY` fiyatı hesaplamaz (`SYSTEM_DESIGN.md §2.2`).** Kripto/`USDT` ve `USDT/TRY` birbirinden bağımsız `price_tick` olayları olarak yayınlanır.

### 2. `Varlık → USDT → TRY` Fiyatlama Zinciri ve `USDC` Piyasa Kuralı (`valuation/mtm.py`)
- Her varlığın TL değerlemesi değerleme katmanında (`MarkToMarketEngine`) üç adımlı zincirle çözülür:
  - $p_{\text{TRY}}(A) = p_{\text{USDT}}(A) \times p_{\text{TRY}}(\text{USDT})$
  - $p_{\text{TRY}}(\text{TRY}) = 1$
  - $p_{\text{TRY}}(\text{USDT}) = \text{USDT/TRY}$
- **`USDC` kesinlikle `1 USDT` sabitlenmez;** her zaman canlı veya tarihsel `USDC/USDT` piyasa fiyatından değerlenir. Böylece SVB depeg senaryosundaki (`0,87 USDT`) özsermaye ve bilanço etkisi anında görünür.
- **`USDT/TRY` deterministik yedek yolu:** Birincil `USDT/TRY` tiki `as_of` anında yoksa (veya arşiv boşluğunda bayatlamış ve daha güncel çapraz kur varsa), `USD/TRY × USDT/USD` çarpımından türetilir ve **`is_derived = True`**, `source = "derived"` olarak işaretlenir. Seçim yalnızca `event_time` verisinin varlığına bağlı olduğu için replay'de deterministiktir.

### 3. Çift Yazım Sırası (`price_ticks` → `prices`), `px:last` ve Tarihsel Delist Arşivleri
- **Önce PostgreSQL, sonra Redis (`SYSTEM_DESIGN.md §2.1`):** `IngestService`, agregasyon sonucunu önce PostgreSQL `price_ticks` tablosuna **`INSERT ... ON CONFLICT (source, asset, quote_asset, event_time) DO NOTHING`** ile idempotent biçimde yazar, ardından Redis `prices` akışına `EventEnvelope` olarak basar.
- **Redis `px:last` önbelleği:** `ValuationService`, `prices` ve `ledger_committed` akışlarını `cg:risk` tüketici grubuyla tüketirken son fiyatları hem canlı modda (`px:last`) hem replay modunda (`{run_id}:px:last`) Redis hash önbelleğine yazar. `api` süreci `prices` akışını okumaz, son fiyatları bu hash'ten okur; Redis kaybında ise `price_ticks` tablosundan kurtarma yapılır.
- **Delist edilmiş pariteler (FR-2.3):** `FTTUSDT`, `LUNAUSDT` gibi pariteler için `data.binance.vision` kline/trade CSV dosyalarını doğrudan `Decimal` ile okuyup `price_tick` `EventEnvelope` listesi üreten `load_cached_prices_csv` yardımcısı kullanılır.

### 4. Event-Time Bayatlık, Yayılım ve Çift Saatli Bariyer Kapısı
- **Bayatlık tanımı (event-time'a göre):** `stale ⇔ (as_of − last_tick.event_time) > eşik[varlık]`. Varsayılan eşikler `config/pricing.yaml` içindedir (`default: 60s`, `USDT/TRY: 120s`, `FTT: 300s`).
- **Bayatlık yayılımı (`stale_inputs`):** Her `ValuationSnapshot` ve `AssetValuation`, bayat girdilerin birleşimini taşır. **`USDT/TRY` bayatlarsa `TRY` dışındaki tüm varlıkların TL değerlemeleri bayat işaretlenir** ve `"USDT/TRY"` `stale_inputs` setine yayılır. Yalnızca tek bir coin (ör. `FTT`) bayatladığında sadece `"FTT"` bayat işaretlenir.
- **Çift saatli bekletme (Dual-Clock Gating, `SYSTEM_DESIGN.md §2.5`):** `MarkToMarketEngine` gelen `price_tick` olaylarını `(event_time, seq)` sırasıyla tamponlar; `E` epoch'u için TL değerlemesini ancak **`price_barrier >= E` VE `ledger_watermark >= E`** koşulu sağlandığında ve `event_time <= E` koşulunu sağlayan en son tik (eşitlikte en yüksek `seq`) ile üretir.

---

## Sonuçlar ve Ödünleşimler (Trade-offs)

### Olumlu Sonuçlar
- **Manipülasyon ve Flash Wick Dayanıklılığı:** Tek bir borsadaki hatalı veya manipüle edilmiş %2 üzeri sapmalar `rejected_sources` ile elenerek özsermaye ve limit motoru korunur.
- **Kriz Gerçekçiliği (`USDC` ve `FTT`):** `USDC`'nin piyasa tikinden değerlenmesi SVB depeg kayıplarını gizlemez; CSV arşiv yükleyicisi ve `derived` `USDT/TRY` yedek yolu tarihsel replay'leri kesintisiz kılar.
- **Canlı ve Replay Tam Eşdeğerliği:** `ingest` yalnızca ham parite tiki basıp TL hesabını `valuation` katmanına bıraktığı ve değerleme yalnızca `event_time` ile çift saatli bariyere dayandığı için canlı mod ile `1 gün = 1 dk` replay birebir aynı kodu çalıştırır.
- **Kurtarılabilirlik (NFR-7):** PG `price_ticks`, `ledger_watermarks` + `deltas` senkronizasyonu ve periyodik mutabakat (`reconcile_with_ledger`) sayesinde Redis kaybında veya mesaj sıçramasında bellek durumu kayıpsız yeniden kurulur.

### Ödünleşimler ve Maliyetler
- **İki Kaynakta Belirsizlik Durumu:** Yalnızca 2 kaynak varken %1 üzeri makas oluştuğunda medyan ile otomatik suçlu tespiti yapılamaz; sistem `last_trusted_price` sezgisel seçimine veya `spread_warning = True` uyarısına başvurur. Üçüncü güvenilir kaynak eklendiğinde bu belirsizlik ortadan kalkar.
- **Katı `USDT/TRY` Yayılımı:** `USDT/TRY` kurunun bayatlaması tüm kripto varlık değerlemelerini bayat işaretler. Kuru geçici olarak önbellekte temiz göstermek yerine risk motorunu uyarmak (`limit-engine`'in bayat veriyle durumu iyileştirmemesi) bilinçli olarak tercih edilmiştir.
- **Çift Saatli Gecikme Bütçesi:** Değerlemenin `price_barrier` ve `ledger_watermark` ikilisini beklemesi canlı modda heartbeat aralığı (~250–500 ms) kadar ek gecikme ekler; ancak `< 2 sn` uçtan uca hedefi (NFR-4) içinde kalırken replay determinizmini garanti eder.
