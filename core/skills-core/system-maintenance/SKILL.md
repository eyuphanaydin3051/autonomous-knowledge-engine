---
name: system-maintenance
description: Otonom bilgi motorunun (`watcher.ps1`, `config-loader.ps1`, `power-manager.ps1`, Windows Görev Zamanlayıcı görevleri, `agy` CLI model zinciri ve canlı panel sunucusu) teşhis, bakım ve hata ayıklama becerisi.
---

# Sistem Bakım ve Geliştirme Rehberi (`system-maintenance`)

Bu beceri, Autonomous Knowledge Engine (AKE) altyapısının sağlıklı çalışmasını sağlamak, arızaları hızlıca teşhis etmek ve sistemi geliştirmek için kullanılır.

---

## 1. Sistem Mimarisi ve Kritik Dosyalar

- **Konfigürasyon:** `config.yaml` ve `<WORKSPACE_ROOT>\workspace.json` (`config-loader.ps1` ile yüklenir)
- **Ana Motor:** `<CORE_ROOT>\core\orchestrator\watcher.ps1`
- **Güç Yönetimi:** `<CORE_ROOT>\core\orchestrator\power-manager.ps1` (`-Action Sleep|Wake`)
- **Dosya Haritası Üreticisi:** `<CORE_ROOT>\core\orchestrator\map-generator.ps1` (`<WORKSPACE_ROOT>\DOSYA_HARITASI.html` üretir)
- **Sınav Paketi Aracı:** `<CORE_ROOT>\core\orchestrator\exam-pack.py`
- **Canlı İzleyici Paneli (`http://127.0.0.1:8765`):** `<CORE_ROOT>\core\dashboard\server.py` ve `index.html` *(Kritik kural: Sunucu mutlaka görünür kullanıcı masaüstünde başlatılmalıdır; `WinSta0\Default` dışında `--allow-headless` olmadan port bağlamayı reddeder.)*
- **Log ve Durum Dosyaları (`<STATE_DIR>` altında):**
  - `izleyici.log` (ana olay günlüğü, >5 MB olunca `izleyici.log.old` olur)
  - `canli-cikti.log` ve `canli-hata.log` (son `agy` CLI çalıştırmasının stdout/stderr çıktısı)
  - `.running.lock` (aktif PowerShell PID kilidi; `lock_ttl_minutes` veya ölü PID kontrolü ile otomatik temizlenir)
  - `.gemini-quota-pause.json` (ortak kota bekleme kilidi)
  - `oturumlar.json` (üretilen `agy --conversation <id>` oturum kayıtları)
  - `oncelik-kuyrugu.json` (öncelik kuyruğu)
  - `triyaj-kayitlari.json` (AI triyajı tamamlanan dosyalar)
- **Hibrit Yan-Önbellek Dizini:** `<MD_CACHE_DIR>\<Scope>\` (MarkItDown `.md` yan-önbellekleri)

---

## 2. Hızlı Teşhis Protokolü (İlk Kontrol Komutları)

İzleyiciyle ilgili bir sorun bildirildiğinde **ilk adımda** şu kontrolleri yap:

```powershell
# 1) Görev durumları (config.yaml içindeki scheduler.task_prefix ile)
Get-ScheduledTask | Where-Object { $_.TaskName -match '^AKE_' } | ForEach-Object {
    $i = Get-ScheduledTaskInfo -TaskName $_.TaskName
    [PSCustomObject]@{ Task=$_.TaskName; State=$_.State; LastRun=$i.LastRunTime; NextRun=$i.NextRunTime; Result=$i.LastTaskResult }
} | Format-Table -AutoSize

# 2) Kilit ve aktif agy süreçleri
Test-Path "<STATE_DIR>\.running.lock"
Get-Process agy* -ErrorAction SilentlyContinue | Select-Object Id, StartTime

# 3) Son loglar ve canlı hata çıktısı
Get-Content "<STATE_DIR>\izleyici.log" -Tail 25
Get-Content "<STATE_DIR>\canli-hata.log"
```

**Sık Görülen Task Scheduler Sonuç Kodları:**
- `0` → Başarılı tamamlandı.
- `267009` (`0x41301`) → Şu an çalışıyor (`SCHED_S_TASK_RUNNING`).
- `267014` (`0x41306`) → Görev kesildi/sonlandırıldı (`SCHED_S_TASK_TERMINATED`).

---

## 3. Bilinen Mimari Korumalar

1. **Sıresiz Tekrar Tetikleyicisi:** Windows Task Scheduler'da `ScheduleByDay` + sınırlı `Duration` yerine süresiz `MSFT_TaskTimeTrigger` + gecikmeli `AtLogOn` tercih edilir.
2. **Ağ Bekleme Döngüsü:** Uykudan uyanma sonrasında Wi-Fi bağlanana kadar `Wait-ForInternet 8 5` (40 sn) beklenir.
3. **Geçici CLI Hatası Yeniden Deneme:** `canli-hata.log` içinde `empty conversation id` veya `failed to start conversation` görülürse `$resumeId` sıfırlanıp 8 sn beklenerek tekrar denenir.
4. **Çözüm Anahtarı Koruması:** `$SolutionPattern` eşleşen dosyalar çözülmek yerine doğrudan `Islenenler\` klasörüne alınır.
5. **SHA-256 Kopya İçerik Koruması:** Farklı adla gelen birebir aynı ham dosyalar `Islenenler\` içindeki dosyalarla SHA-256 üzerinden karşılaştırılarak atlanır.
6. **MarkItDown Yan-Önbellek Güvenliği:** `.xlsx/.xlsm > 2 MB` dosyalar atlanır, zaman aşımı/boş PDF'ler sentinel dosyasıyla işaretlenir ve çıktılar çalışma ders klasörleri dışında `<MD_CACHE_DIR>` altında tutulur.
7. **Sınav Paketi Hariç Tutma:** `Sinav_Paketleri` yolları, `*_Paket.tex` dosyaları ve `% [OTOMATIK_SINAV_PAKETI]` işaretli derleme çıktıları günlük denetim ve eksik markdown taramalarından hariç tutulur.
8. **Görünür Masaüstü Doğrulaması:** Canlı panel sunucusu `GetThreadDesktop` / `GetUserObjectInformationW` ile `Default` masaüstünde çalışıp çalışmadığını doğrular; izole sandbox masaüstünde harici uygulama başlatmayı engeller.
