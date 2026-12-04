# Proje Özeti: Kripto Borsası için Gerçek Zamanlı Finansal Risk Platformu

Bu doküman projeyi baştan sona, örneklerle anlatıyor. Okuduktan sonra şu üç soruya rahatça cevap verebilmelisin:
1. Ne kuruyorum?
2. Neden böyle bir şeye ihtiyaç var?
3. Bitince elimde ne olacak, bunu kime nasıl göstereceğim?

---

## 1. Tek cümleyle

"DemoBorsa" adında hayali bir kripto borsası düşünüyorsun ve bu borsanın **risk ekibinin kullanacağı yazılımı** yapıyorsun. Bu yazılım, borsanın parasının nerede durduğunu anlık izliyor, risklerini hesaplıyor, bir şey ters gidince alarm verip aksiyon öneriyor ve olanları yönetime açıklıyor.

Dikkat: Bu sistem **müşterileri** izlemiyor (o fraud olurdu). **Borsanın kendisini**, yani şirketin kendi finansal sağlığını izliyor.

---

## 2. Önce temel fikir: Borsanın bilançosu

Bir kripto borsasında müşteri 1 BTC yatırdığında o BTC borsanın malı olmaz. Borsa o BTC'yi müşteriye **borçludur**. Bu yüzden:

- **Yükümlülükler (borçlar):** müşterilerin bakiyeleri. "Ali'ye 1 BTC, Ayşe'ye 50.000 TL borçluyuz."
- **Varlıklar:** bu borçları karşılamak için borsanın elinde tuttuğu şeyler. Ama hepsi tek bir yerde durmaz.

### DemoBorsa'nın bilançosu (örnek, rakamlar uydurma)

**Müşterilere borcumuz (yükümlülükler)**

| Varlık | Miktar | TL karşılığı |
|---|---|---|
| BTC | 300 BTC | ~1,1 milyar TL |
| USDT | 10 milyon USDT | ~400 milyon TL |
| TL | | 300 milyon TL |
| Diğer coinler | | ~200 milyon TL |
| **Toplam** | | **~2 milyar TL** |

**Bu borcu karşılayan varlıklar nerede duruyor?**

| Yer | Ne var | Ne kadar hızlı ulaşılır? |
|---|---|---|
| Soğuk cüzdan | BTC'nin büyük kısmı | Yavaş (saatler, güvenlik prosedürü) |
| Sıcak cüzdan | Günlük çekimler için kripto | Anında |
| Banka A | TL | Mesai saatinde |
| Banka B | TL | Mesai saatinde |
| Saklama kuruluşu | Bir kısım kripto | 1 gün |
| Market maker 1 ve 2 | Alım-satım için verilmiş coin ve USDT | Değişken |
| Yurt dışı borsa hesabı | Likidite için tutulan USDT | Normalde hızlı, kriz anında belki hiç |

Risk ekibinin işi şu: **Bu tablolardaki her rakam her an doğru mu, ve bir şey olursa borçlarımızı hâlâ ödeyebilir miyiz?**

---

## 3. Bu neden önemli? FTX örneği

Kasım 2022'de FTX çöktü. Kabaca olan şuydu: müşterilerin parası, FTX'e bağlı başka bir şirkete (Alameda) gitmişti ve o şirketin elindeki varlıklar büyük ölçüde FTX'in kendi çıkardığı FTT token'ıydı. FTT'nin fiyatı düşünce, müşteriler aynı anda paralarını çekmek istedi ve para yoktu.

Bir risk sistemi bunu şöyle görürdü:
- **Yoğunlaşma riski:** "Varlıklarımızın çok büyük kısmı tek bir karşı tarafta duruyor."
- **Kalite riski:** "O karşı tarafın teminatı bizim kendi token'ımız."
- **Likidite riski:** "Müşterilerin %20'si aynı gün çekim isterse ödeyemiyoruz."

Senin projen bu soruları sürekli soran bir sistem. Ve FTX'i "yeniden oynatarak" sistemin ne zaman alarm vereceğini test ediyorsun.

Diğer iki örnek kriz:
- **LUNA/UST (Mayıs 2022):** "Sabit" olması gereken UST, 1 dolardan neredeyse sıfıra indi.
- **USDC depeg (Mart 2023):** USDC'nin rezervlerinin bir kısmı batan SVB bankasında olduğu için USDC kısa süreliğine 0,87 dolara düştü.

---

## 4. Sistemin parçaları (Whiteboard'daki akış, adım adım)

### 4.1 Veri kaynakları
Sisteme bilgi gelen yerler:
- **Fiyatlar ve emir defterleri:** Binance gibi borsaların açık API'lerinden. "BTC şu an kaç dolar, 10 BTC satmak istesem alıcı var mı?"
- **Bakiyeler ve para hareketleri:** Gerçek borsa olmadığı için bunları **simülatör** üretir: "Ali 0,5 BTC çekti", "Banka A'ya 10 milyon TL geldi".
- **Kriz simülatörü:** FTX, LUNA, USDC dönemlerinin gerçek fiyatlarını yeniden oynatır ve üstüne davranış ekler ("çekim talepleri 5 katına çıktı", "yurt dışı borsa hesabı donduruldu").

### 4.2 Olay akışı (event stream)
Her değişiklik küçük bir mesaj ("event") olarak bir kuyruğa düşer:
- `BTC fiyatı 37.000 → 35.500 dolar`
- `Ali 0,5 BTC çekti`
- `Market maker 1'e 1 milyon USDT gönderildi`

Bu sayede sistemin diğer parçaları bu mesajları dinleyip kendilerini anında günceller. Bir günlük Excel güncellemesi yerine, her şey saniyeler içinde yansır.

### 4.3 Maruziyet defteri (exposure ledger): sistemin kalbi
Borsanın tüm varlık ve borçlarını tutan defter. **Çift taraflı kayıt** mantığıyla çalışır, yani muhasebedeki borç/alacak mantığı:

> Müşteri 0,5 BTC çekti →
> - `assets:hot_wallet` (Sıcak cüzdan): −0,5 BTC (varlık azaldı)
> - `liabilities:customer_pool` (Müşteri borç havuzu): +0,5 BTC (borç hesapları negatif bakiye taşıdığı için +0,5 kaydı toplam müşteri borcumuzu 0,5 BTC azaltır)
> - Kayıt toplamı: −0,5 + 0,5 = 0 BTC (defter her zaman sıfıra dengede).

Bu defter sayesinde her an şunu sorabilirsin: "Şu an hangi karşı tarafta ne kadar paramız var, TL karşılığı ne, kime ne borçluyuz?"

Neden önemli? Çünkü bütün risk hesapları bu defterden okur. Defter yanlışsa, bütün sistem yanlıştır. FTX'in en büyük sorunlarından biri de buydu.

Teknik ayrım: Defterdeki kayıtlar her zaman orijinal varlık biriminde (`BTC`, `USDT`, `TRY` vb.) tutulur ve her işlem kendi varlık cinsinden sıfıra dengelenir. Fiyatlar değiştikçe muhasebe kayıtları değiştirilmez; ayrı bir **değerleme (mark-to-market) katmanı** anlık fiyatlar ve `USDT/TRY` kuru üzerinden TL karşılıklarını hesaplar.

### 4.4 Risk modülleri
Defterden okuyup sürekli hesap yapan beş parça:

**a) Piyasa riski**
"Fiyatlar değişirse ne kadar kaybederiz?"
Müşteri bakiyeleri borsayı etkilemez (müşterinin BTC'si düşerse müşteri kaybeder). Ama borsa kendi hesabına coin tutuyorsa, o **net açık pozisyon** risktir.
- Örnek: Market making'den borsanın elinde fazladan 20 BTC kaldı. VaR hesabı: "%99 güvenle bir günde en fazla 4 milyon TL kaybederiz." ES: "O kötü günlerde ortalama kayıp 6 milyon TL."

**b) Likidite riski**
"Herkes parasını isterse verebilir miyiz?"
- Örnek: Bugün kullanıcıların %20'si çekim isterse 400 milyon TL lazım. Sıcak cüzdan + bankalar (mesai saatindeyse) = 350 milyon TL. Soğuk cüzdandan çekmek 6 saat sürer. → Sarı alarm.
- **Kripto LCR:** Bankacılıktaki likidite karşılama oranından esinlenme: "24 saat içinde ulaşabileceğimiz para / stres altında beklenen çekim". 1'in altındaysa sorun var.
- **Slippage:** "100 BTC'yi hemen satarsak fiyat ne kadar kayar?" Bunu emir defterinden hesaplarsın.

**c) Karşı taraf riski**
"Paramızı tuttuğumuz biri batarsa ne kaybederiz?"
- Örnek: Yurt dışı borsada 5 milyon USDT var. O borsa batarsa hepsi gider. Market maker 1'de 300 milyon TL'lik coin var, o şirket batarsa?

**d) Yoğunlaşma riski**
"Paramızın çok büyük kısmı tek bir yerde mi?"
- Örnek: "Varlıkların %40'ı Banka A'da." Tek başına sorun olmayabilir, ama Banka A'da bir sorun çıkarsa bu çok büyük etki demek.
- HHI endeksi: dağılımın ne kadar yoğun olduğunu tek bir sayıyla ölçer.

**e) Stres motoru**
"Şu kriz olsa ne olur?" sorusunu her saat, **o anki bilanço üzerinde** yeniden çalıştırır.
- Senaryo örnekleri: "BTC bir günde %30 düşer", "USDT 0,90'a iner", "Yurt dışı borsa çekimleri durdurur", "Türk bankaları 3 gün transfer yapamaz (uzun tatil)".
- Çıktı: "Bu senaryoda X milyon TL kaybederiz, likiditemiz şu saatte biter."
- **Yeni ürün / listeleme simülasyonu (what-if):** Borsaya yeni bir coin veya karşı taraf eklenmeden önce, mevcut bilanço ve likidite (LCR) üzerinde yaratacağı ek riski simüle eder.

### 4.5 Limit ve aksiyon motoru
Her metrik için eşikler tanımlarsın:

| Metrik | Yeşil | Sarı | Kırmızı | Aksiyon |
|---|---|---|---|---|
| Tek karşı tarafın payı | < %25 | %25-35 | > %35 | Sarı: uyarı · Kırmızı: para taşıma önerisi |
| Kripto LCR | > 1,5 | 1,0-1,5 | < 1,0 | Kırmızı: büyük çekimler insan onayına |
| Net BTC pozisyonu VaR | < 5 mn TL | 5-10 mn | > 10 mn | Hedge önerisi |
| USDT fiyatı | > 0,995 | 0,98-0,995 | < 0,98 | Kırmızı: USDT çekimleri yavaşlat |

Önemli tasarım sorusu: **Sistem kendi başına çekimleri durdurabilir mi?** Yanlış alarmla durdurursa müşteriler panikler; geç kalırsa para gider. Bu kararı sen verip gerekçesini yazacaksın.

### 4.6 Çıktılar

**Risk dashboard'u:** Canlı ekran. Bilanço, metrikler, hangi limit hangi renkte, son alarmlar.

**AI risk agent'ı:** Bir limit kırmızıya döndüğünde devreye girer. Sistemden rakamları çeker, son fiyat hareketlerine ve haberlere bakar, risk komitesine şöyle bir not yazar:

> **Alarm:** Yurt dışı borsa karşı taraf stres riski kırmızı (toplam varlığın %9,08'i, ancak borsa özsermayesinin **2,48 katı**).
> **Neden:** Son 6 saatte o borsadan çekim yapılamıyor, FTT fiyatı %60 düştü, haberlerde iflas söylentisi var.
> **Etki:** `5 milyon USDT + 25.000 FTT` (`192,50 mn TL`) risk altında; kaybedilirse borsa özsermayesi `+77,75 mn TL`'den `−114,75 mn TL` açığa, mesai dışı LCR ise `1,85`'ten `0,60` seviyesine düşer.
> **Öneri:** O borsaya yeni transferler durdurulmalı, mevcut bakiyenin çekilmesi denenmeli, likidite için soğuk cüzdandan sıcağa BTC çekilmeli.

Önemli: Agent **sadece öneri yazar, aksiyon almaz.** Rakamlar sistemden gelir, yorum agent'tan.

**Yönetim kurulu raporu:** Haftada bir, tek sayfa. "Bu hafta en büyük riskimiz neydi, hangi limitler aşıldı, ne yaptık?" Rakamlar sistemden, yazı AI'dan.

**Otomatik aksiyonlar:** Limit motorunun kararıyla uyarı, hedge önerisi veya çekim yavaşlatma.

---

## 5. Demoda ne olacak? (FTX replay hikâyesi)

Mülakatta veya LinkedIn videosunda göstereceğin akış:

1. **6 Kasım 2022, normal gün.** Dashboard yeşil. DemoBorsa'nın varlıklarının **%9,08'i (`192,50 mn TL`: `5 milyon USDT + 25.000 FTT` — toplam varlık içinde küçük görünse de `77,75 mn TL`'lik borsa özsermayesinin `2,48 katı`)** "FTX benzeri" yurt dışı borsada.
2. **7 Kasım.** O borsanın token'ı (`FTT`) düşmeye başlıyor. Toplam varlık bazlı ham yoğunlaşma eşiği (`%25`) tetiklenmiyor ama stres motorundaki `Stres Kaybı / Özsermaye` metriğinin sonucu kötüleşiyor. **Sarı alarm.** Agent ilk notunu yazıyor.
3. **8 Kasım.** O borsada çekimler yavaşlıyor ve `5 milyon USDT + 25.000 FTT` (`192,50 mn TL`) maruziyetinin erişilebilirliği bozuluyor. Sistem bunu likidite (`LCR`) ve stres hesabına yansıtıyor. **Kırmızı alarm.** Limit motoru "yeni transferleri durdur" öneriyor. Agent komiteye aciliyet notu yazıyor.
4. **11 Kasım.** O borsa iflas ediyor. Sen gösteriyorsun: "Sistemim 4 gün önce uyarmıştı. Eğer 7 Kasım'da önerilen aksiyon alınsaydı kayıp `192,50 mn TL` (`5 milyon USDT + 25.000 FTT`) yerine çok küçük bir kısmıyla sınırlandırılabilirdi."

Aynı şeyi USDC depeg'i ve LUNA için de yaparsın.

---

## 6. Bitince elinde ne olacak?

1. **GitHub reposu:** Tek komutla (`docker compose up`) çalışan sistem.
2. **RFC (tasarım dokümanı):** Mimari, kararlar, reddettiğin alternatifler. Stripe veya bankaların teknoloji ekiplerinin yazdığı türden bir doküman. **Bu projenin en değerli çıktısı bu.**
3. **Backtest sonuçları:** "Üç krizde sistem ne zaman alarm verdi, kaç yanlış alarm oldu" tablosu ve grafikleri.
4. **3-4 dakikalık demo videosu:** FTX replay.

---

## 7. Seni ayırt edecek şey: Tasarım kararları

Kodu Claude Code ile yazabilirsin. Mülakatta seni öne çıkaracak olan, şu sorulara **senin** verdiğin gerekçeli cevaplar:

| Soru | Neden önemli |
|---|---|
| Fiyatı nereden alıyorum? | Tek borsanın fiyatı manipüle edilebilir. Yanlış fiyat = yanlış risk. |
| Hangi metrik saniyede bir, hangisi saatte bir? | Her şeyi anlık hesaplamak pahalı; bazı şeyler (stres testi) saatte bir yeter. |
| Sistem çekimleri kendi kendine durdurmalı mı? | Yanlış alarm müşteri kaybı, geç kalma para kaybı. Risk iştahı kararı. |
| Kriz anında VaR neden yanıltır? | Normal günde bağımsız görünen varlıklar krizde birlikte düşer (korelasyon 1'e gider). |
| Agent'a ne kadar yetki veriyorum? | AI hata yapabilir; para hareketi insan kararı olmalı. |
| Geçmiş emir defteri verim yoksa likiditeyi nasıl modelliyorum? | Varsayımlarını dürüstçe yazmak güven verir. |

---

## 8. Bu proje sana ne öğretecek?

- **Risk:** piyasa, likidite, karşı taraf, yoğunlaşma riski; VaR, ES, stres testi, backtest. Paribu ilanındaki maddelerin çoğu.
- **Bankacılık bağlantısı:** LCR, karşı taraf limitleri, yoğunlaşma limitleri bankacılığın da temel kavramları. Banka CEO'su hedefiyle doğrudan ilgili.
- **Teknik:** SQL, Python, çift taraflı kayıt mantığı, event-driven sistem, API, Docker.
- **AI:** Agent'ı gerçek bir iş sürecine, sınırları belirlenmiş şekilde yerleştirmek.

---

## 9. Kısa sözlük

| Terim | Anlamı |
|---|---|
| Maruziyet (exposure) | Bir şey ters giderse kaybedebileceğin tutar |
| Karşı taraf | Paranı tuttuğun veya iş yaptığın diğer şirket (banka, market maker, saklama kuruluşu) |
| Market maker | Borsada sürekli alım-satım emri vererek likidite sağlayan şirket |
| Saklama kuruluşu (custody) | Kripto varlıkları güvenli şekilde saklayan kurum |
| Sıcak / soğuk cüzdan | İnternete bağlı, hızlı erişilen / çevrimdışı, güvenli ama yavaş cüzdan |
| Depeg | Sabit olması gereken bir coin'in (USDT, USDC) 1 dolardan sapması |
| VaR | Belirli bir güvenle, belirli sürede en fazla ne kadar kaybedebileceğin |
| ES (Expected Shortfall) | VaR'ı aşan kötü günlerde ortalama kayıp |
| LCR | Kısa vadede ulaşılabilir likit varlık / beklenen nakit çıkışı |
| Slippage | Büyük bir emirde fiyatın senin aleyhine kayması |
| HHI | Dağılımın ne kadar yoğunlaştığını gösteren endeks |
| Event stream | Sistemdeki değişikliklerin mesaj olarak aktığı kuyruk |
| Ledger | Tüm kayıtların tutulduğu defter |
| Backtest | Sistemi geçmiş veride çalıştırıp "o zaman ne yapardı?" diye test etmek |
| RFC | Bir sistemi kurmadan önce yazılan tasarım dokümanı |

---

## 10. Mülakatta 30 saniyelik anlatım

"Bir kripto borsasının kendi finansal riskini izleyen bir platform tasarladım. Borsanın tüm varlık ve borçlarını anlık tutan bir defter kurdum; bunun üzerinden piyasa, likidite, karşı taraf ve yoğunlaşma riskini sürekli hesaplıyor, limit aşılınca aksiyon öneriyor. FTX, LUNA ve USDC krizlerini yeniden oynatarak sistemin ne zaman alarm verdiğini test ettim; FTX'te çöküşten X gün önce uyardı. Üstüne, limit aşımlarını araştırıp risk komitesine açıklayan bir AI katmanı ekledim, ama bilinçli olarak ona aksiyon yetkisi vermedim."
