# Backtest (Hafta 6) — Durum Notu: TAMAMLANMADI

> Bu paket yarım bırakıldı (kullanıcı kararıyla ertelendi). `backtest/results.md` ve grafikler henüz üretilmedi; PLAN.md Hafta 6'daki "Kriz replay", "Ölç" ve "VaR backtest" maddeleri bu yüzden işaretsiz.

## Hazır olanlar
- Paket kodu: `replay.py` (simulator → ledger-writer → risk-engine → limit-engine uçtan uca, süreç içi), `archive_data.py` (data.binance.vision arşivi), `history.py` (VaR için senaryo öncesi geçmiş), `measures.py` (ilk alarm, çöküşten önceki saat, yanlış alarm, en kötü an), `var_backtest.py` (Kupiec POF, Basel trafik ışığı), `report.py` + `charts.py`, `config.yaml` (senaryo başına `collapse_time`), CLI `python -m backtest`.
- `tests/test_backtest.py`: 15 test geçiyor.
- Gerçek fiyat arşivi `data/cache/` altına indirildi (FTX, LUNA, USDC, normal, normal_week ve VaR geçmişi; ~31 MB, git'e girmez). Bu indirme `data.binance.vision`'a izin veren `risk-simulator-for-crypto-exchanges` ortamında yapılabildi.

## Yarıda kalanlar
- Durdurulduğunda tamamlanmış ham koşular: `ftx`, `usdc`, `normal` (`backtest/.work/runs/*.json`, git'e girmez). `luna`, `normal_week` ve karşı-olgu `ftx_market_only` (senaryodaki `offshore_ftx` dondurması çıkarılmış FTX; alarmın piyasa verisinden mi geldiğini test eder) koşuları yarıda kesildi.
- `results.md` ve `charts/*.png` üretilmedi; sonuçlar yorumlanmadı ve başarı ölçütü (FTX'te çöküşten ≥ 24 saat önce SARI) henüz değerlendirilmedi.

## Ham FTX koşusundan ilk gözlem (yorumlanmadı)
- `market_risk.nop_gross_to_equity` limiti 2022-11-06 sabahından itibaren SARI/YEŞİL arasında gidip geliyor (eşik 1,0 civarında). Simülatörün house işlemleri brüt pozisyonu eşiğin etrafında tutuyor olabilir; bu bir yanlış alarm / eşik kalibrasyonu konusu olarak raporda ele alınmalı. Eşikler sessizce değiştirilmemeli; öneri olarak yazılmalı.

## Devam etmek için
```bash
uv pip install --python .venv/bin/python -e ".[dev,backtest]"
.venv/bin/python -m backtest --scenarios ftx,luna,usdc,normal,normal_week,ftx_market_only
```
Ardından `backtest/results.md`'yi gözden geçirip PLAN.md Hafta 6 kalan maddelerini işaretle.
