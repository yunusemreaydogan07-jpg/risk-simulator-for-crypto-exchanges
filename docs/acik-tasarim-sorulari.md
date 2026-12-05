# Tasarım Soruları (Çalışma Notu): Tümü Karara Bağlandı

> Hafta 2 koduna başlamadan önce cevaplanması gereken mimari ve veri akışı sorularının **tamamı kapatıldı**. Kararların tam metni [SYSTEM_DESIGN §2](SYSTEM_DESIGN.md#2-mimari-ve-veri-akışı) içindedir; özet tablo [§2.8](SYSTEM_DESIGN.md#28-karara-bağlanan-tasarım-soruları), şema genişlemesi [§2.9](SYSTEM_DESIGN.md#29-hafta-2-7-uygulama-sözleşmesi-şema-genişlemesi).
>
> Bu dosya kararların kısa bir dizini olarak kalır. Sayısal parametrelerin (eşikler, `α`, SLA süreleri, batch boyutu, `max_tranche`, epoch süresi) kalibrasyonu Hafta 2–8 boyunca planlı ADR'lerde (ADR-0001, 0002, 0004–0008) ölçüme göre yapılır; bu kalibrasyonlar buradaki yapısal kararları değiştirmez. Yeni bir mimari soru doğarsa bu dosyaya "açık" statüsüyle eklenir.

## Veri akışı ve sözleşmeler

1. **Süreç topolojisi:** Tek kod tabanı + birkaç süreç mi, yoksa başka bir ayrım mı?
   **Karara Bağlandı.** 8 süreç (`ingest`, `simulator`, `ledger-writer`, `risk-engine`, `limit-engine`, `agent-runner`, `api`, `dashboard`) ve 8 Redis akışı (`prices`, `transfers`, `trades`, `ledger_committed`, `metrics`, `breaches`, `approvals`, `dlq`); her PG tablosunun tek yazıcısı vardır ve agent'ın veritabanı erişimi yoktur. → [§2.1](SYSTEM_DESIGN.md#21-genel-bakış), [§2.2](SYSTEM_DESIGN.md#22-süreçler-redis-streams-ve-postgresql-sahipliği)

2. **Olay zarfı (event envelope):** Ortak alanlar neler, `idempotency_key` nasıl türetilecek?
   **Karara Bağlandı.** 10 alanlı ortak zarf (`event_id`, `event_type`, `event_time`, `source`, `schema_version`, `seq`, `correlation_id`, `run_id`, `emitted_at`, `payload`); `idempotency_key = source:event_id`. Her replay çalıştırması ayrı DB/şemada koşar. → [§2.4](SYSTEM_DESIGN.md#24-ortak-olay-zarfı-idempotency_key-ve-yevmiye-eşleme-sözleşmesi)

3. **Olay → yevmiye eşlemesi:** Yatırma/çekme, iç transfer, house'a karşı alım-satım nasıl kaydedilecek? `trades` akışında ne taşınacak?
   **Karara Bağlandı.** `genesis`, `deposit`, `withdrawal`, `transfer_initiated`, `transfer_settled` (ücretli varyant dahil), `transfer_failed_reversal` ve iç/dış venue `house_trade` için ADR-0003 işaret kuralına uyan bacak tablosu tanımlandı. `trades` yalnızca house'a karşı işlemleri taşır; müşteriler arası işlemler havuz modelinde bilançoyu değiştirmez. → [§2.4](SYSTEM_DESIGN.md#24-ortak-olay-zarfı-idempotency_key-ve-yevmiye-eşleme-sözleşmesi)

4. **Replay'de sıralama ve determinizm:** `prices` ve `transfers` ayrı akışlarda gelirken aynı replay her seferinde aynı alarm zamanını nasıl üretecek?
   **Karara Bağlandı.** Zaman kesiti yaklaşımı, eksiksizlik kanıtıyla: epoch = 1 simüle dakika; `simulator` her akışa `epoch_end` bariyeri yazar; `ledger-writer` `ledger_committed` ile watermark yayınlar; `risk-engine` E'yi ancak fiyat ve defter watermark'ı ikisi de E'ye ulaşınca hesaplar. Alarm zamanı `as_of = E`'dir. Tek sıralı akış seçeneği reddedildi. → [§2.5](SYSTEM_DESIGN.md#25-zaman-modeli-replay-determinizmi-ve-gruplu-commit)

5. **MTM durumu:** Son fiyatlar nerede tutulacak? `USDT/TRY` kuru hangi kaynaktan?
   **Karara Bağlandı.** Asıl kaynak `risk-engine` belleği; `risk-engine`'in yazdığı Redis `px:last` hash'i api'nin son fiyat kaynağıdır ve hızlı açılış sağlar; PG `price_ticks`/`price_snapshots` kurtarma ve denetim içindir. Zincir `Varlık → USDT → TRY`; `USDC` her zaman `USDCUSDT` piyasa fiyatından; `USDT/TRY` Binance `USDTTRY`'den, eksik aralıkta `derived` işaretli yedek yol. Bayatlık event-time'a göre tanımlanır ve downstream'e yayılır. → [§2.6](SYSTEM_DESIGN.md#26-mtm-değerleme-usdttry-zinciri-bayat-fiyat-ve-hesaplama-sıklığı)

## Payment-system bakışıyla eklenenler

6. **Mutabakat (reconciliation)**
   **Karara Bağlandı (ertelendi).** Sonraki faza bırakıldı; yerine gecikmiş çekim sinyali (FR-1.4) kullanılır. → [SYSTEM_DESIGN §1.4](SYSTEM_DESIGN.md#14-sonraki-fazlar-şimdilik-kapsamda-değil)

7. **Yoldaki para (in-transit):** Varlık hangi hesapta duruyor, durum makinesi olacak mı, beklenen süreler nerede?
   **Karara Bağlandı.** Varlık `assets:in_transit:<ref>` hesabında durur; maruziyet risk sahibine atfedilir (karşı taraftan çıkışta kaynak, karşı tarafa girişte hedef, kendi içinde `self`). FR-1.4 gereği LCR payında 0; NFR-10 için rota başına `max_tranche` ve bilgi amaçlı "beklenen varışlar" listesi. `internal_transfers` durum makinesi `INITIATED → SETTLED | FAILED_REVERSED`, `OVERDUE` watermark'tan türetilir. SLA'lar ve takvim `config/locations.yaml`'da. → [§2.4](SYSTEM_DESIGN.md#24-ortak-olay-zarfı-idempotency_key-ve-yevmiye-eşleme-sözleşmesi)

8. **Replay yazma hızı:** Simülatör tekil işlem mi, toplulaştırılmış olay mı üretecek?
   **Karara Bağlandı.** Tekil olay üretilir (toplulaştırma yok). `ledger-writer` canlıda 500 olay / 200 ms, replay'de bariyer geldiğinde yazar: bağlantı havuzu, ön doğrulama, `ON CONFLICT DO NOTHING` + `payload_hash`, beklenmedik hatada ikili bölme. `SAVEPOINT` kullanılmaz. → [§2.5](SYSTEM_DESIGN.md#25-zaman-modeli-replay-determinizmi-ve-gruplu-commit)

9. **Hata senaryoları:** Consumer çökerse, Redis verisi kaybolursa, fiyat kaynağı durursa veya bayat fiyat gelirse sistem ne yapar?
   **Karara Bağlandı.** `dlq` sınıfları (`validation`, `conflict`, `poison`, `late`), `XAUTOCLAIM` ile devralma, `XTRIM MINID` ile güvenli kırpma, `ledger_watermarks` + `price_ticks` + `get_balances(as_of=W)` ile Postgres'ten tam kurtarma; bayat metrik durumu ağırlaştırabilir ama iyileştiremez. → [§2.6](SYSTEM_DESIGN.md#26-mtm-değerleme-usdttry-zinciri-bayat-fiyat-ve-hesaplama-sıklığı), [§2.7](SYSTEM_DESIGN.md#27-hata-durumları-ve-toparlanma)
