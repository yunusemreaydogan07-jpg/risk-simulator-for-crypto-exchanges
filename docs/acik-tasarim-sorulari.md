# Açık Tasarım Soruları (Çalışma Notu)

> Hafta 2 koduna başlamadan önce system design dokümanında cevaplanacak sorular.
> Cevaplanan her soru System Design dokümanına ve gerekiyorsa bir ADR'ye taşınır, buradan silinir.
>
> Taslak mimari ve önerilen cevaplar: [SYSTEM_DESIGN §2](SYSTEM_DESIGN.md#2-taslak-mimari) · özet tablo [§2.8](SYSTEM_DESIGN.md#28-açık-sorular-ve-önerilen-cevaplar). Soru 1–2 taslak mimaride önerilen biçimde cevaplandı (§2.2, §2.4), kesinleşmesi bekleniyor.

## Veri akışı ve sözleşmeler

1. **Süreç topolojisi:** Tek kod tabanı + birkaç süreç (ingest, ledger consumer, risk worker, api) mi, yoksa başka bir ayrım mı?
2. **Olay zarfı (event envelope):** `event_id`, `event_type`, `event_time`, `source`, `payload` ortak alanları; `idempotency_key` bunlardan nasıl türetilecek?
3. **Olay → yevmiye eşlemesi:** Yatırma/çekme, iç transfer, house'a karşı alım-satım nasıl kaydedilecek? Havuz modelinde müşteriler arası işlemler bilançoyu değiştirmediğine göre `trades` akışında ne taşınacak?
4. **Replay'de sıralama ve determinizm:** `prices` ve `transfers` ayrı akışlarda gelirken aynı replay her seferinde aynı alarm zamanını nasıl üretecek? Seçenekler: (a) replay'de tek sıralı akış, (b) zaman kesiti (`as_of`) bazlı hesaplama.
5. **MTM durumu:** Son fiyatlar nerede tutulacak (bellek / Redis)? `USDT/TRY` kuru hangi kaynaktan, 2022 arşivinde güvenilir mi?

## Payment-system bakışıyla eklenenler

6. ~~**Mutabakat (reconciliation)**~~ → Karar: sonraki faza ertelendi, gerekçe [SYSTEM_DESIGN §1.4](SYSTEM_DESIGN.md). Yerine gecikmiş çekim sinyali (FR-1.4) kullanılacak.
7. **Yoldaki para (in-transit):** Soğuktan sıcağa ~6 saat süren transfer veya mesai dışı bekleyen EFT sırasında varlık hangi hesapta duruyor? (`assets:in_transit` / clearing hesabı?) Transfer talep → gönderildi → tamamlandı / gecikti / başarısız zinciri bir durum makinesi mi olacak? Lokasyon başına beklenen süreler nerede tanımlanacak (`seed.yaml` mı, ayrı config mi)?
8. **Replay yazma hızı:** 1 gün = 1 dk sıkıştırmada kriz günü transferleri saniyede binlerce Postgres commit'i demek olabilir. Simülatör tekil işlem mi, toplulaştırılmış (ör. dakikalık net akış) olay mı üretecek?
9. **Hata senaryoları:** Consumer çökerse, Redis verisi kaybolursa, fiyat kaynağı durursa veya bayat fiyat gelirse sistem ne yapar?
