# Mimari Karar Kayıtları (ADR İndeksi)

Bu dizin, DemoBorsa Gerçek Zamanlı Finansal Risk Platformu'nun temel mimari ve finansal tasarım kararlarını belgeleyen **Architecture Decision Record (ADR)** dosyalarını içerir. Kararlar `0001`–`0008` arasında numaralandırılmış olup [PLAN.md](../../PLAN.md) §4'teki 8 tasarım kararına birebir karşılık gelir. Her ADR, ilgili alt sistemin tasarlanıp uygulandığı haftada kaleme alındığı için, Hafta 1 çekirdeğini oluşturan çift taraflı defter ve değerleme ayrımı (`ADR-0003`) ilk karar olarak yazılmıştır.

| ADR | Başlık | Hedef Hafta | Durum |
|---|---|---|---|
| `ADR-0001` | [Çoklu Borsa Medyan Fiyat ve Manipülasyon Koruması](0001-fiyat-kaynagi-ve-manipulasyon-korumasi.md) | Hafta 2 | Kabul Edildi |
| `ADR-0002` | [Gerçek Zamanlı (Streaming) ve Periyodik Metriklerin Ayrımı](0002-streaming-ve-periyodik-metrikler.md) | Hafta 4 | Kabul Edildi |
| `ADR-0003` | [Ledger Tutarlılığı ve Çoklu Varlık Değerlemesi](0003-ledger-tutarlilik-ve-degerleme.md) | Hafta 1 | Kabul Edildi |
| `ADR-0004` | [Limit Aşımında Otomatik Aksiyon ve İnsan Onayı Sınırı](0004-otomatik-aksiyon-ve-insan-onayi.md) | Hafta 5 | Kabul Edildi |
| `ADR-0005` | [VaR Yöntemi Seçimi (Tarihsel / Parametrik / EWMA) ve Kripto Kalibrasyonu](0005-var-yontemi-ve-kripto-kalibrasyonu.md) | Hafta 4 | Kabul Edildi |
| `ADR-0006` | [Stres Altında Korelasyon Varsayımı (`ρ → 1`) ve Stres Motoru Tasarımı](0006-stres-altinda-korelasyon.md) | Hafta 6 | Kabul Edildi |
| `ADR-0007` | [AI Risk Agent Yetki Sınırı (Salt-Okunur Öneri vs. İcra)](0007-ai-agent-yetki-siniri.md) | Hafta 7 | Kabul Edildi |
| `ADR-0008` | [Geçmiş Emir Defteri Olmadan Sentetik Likidite ve Slippage Modellemesi](0008-sentetik-likidite-ve-slippage.md) | Hafta 4 & 6 | Kabul Edildi (Hafta 6 kalibrasyonu) |

İlgili ana mimari doküman için bkz. [RFC-0001](../RFC.md).
