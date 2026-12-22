---
name: system-maintenance
description: Otonom bilgi motorunun (`watcher.ps1`, `project_scheduler.py`, `config-loader.ps1`, `power-manager.ps1`, Windows Görev Zamanlayıcı görevleri, `agy` + Claude Code çift motorlu model zinciri, canlı panel ve Telegram botu) teşhis, bakım ve hata ayıklama becerisi.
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
- **Proje Zamanlayıcı:** `<CORE_ROOT>\core\orchestrator\project_scheduler.py` (`ProjectLoop`, saatlik görev). Durum dosyaları: `<STATE_DIR>\proje-zamanlayici.log`, `<STATE_DIR>\proje-kota-takibi.json`, `<STATE_DIR>\proje-sira.json` (round-robin: bir projede bir faz başlatılınca sıradaki tarama bir sonraki projeden başlar; projeler fazları dönüşümlü işler).
- **Claude Code Motoru:** `claude.exe` (`config.yaml → paths.claude_exe`). Oturum transkriptleri `~\.claude\projects\<proje>\<session_id>.jsonl`; kota bekleme kilidi `<STATE_DIR>\.claude-quota-pause.json`.
- **Terminoloji Motoru:** `<CORE_ROOT>\core\orchestrator\terminology_verifier.py` + `<WORKSPACE_ROOT>\.agent\config\terminology-rules.json` (`skip_paren_words` ve `proper_nouns` profil anahtarları dahil). Değişimler kaynak metnin büyük-küçük harfini izler; çekimli yasaklı biçimler (`gövdeye`, `akışının`) mekanik değiştirilmez, ek doğru konsun diye LLM'e gider.
- **Wi-Fi Yeniden Bağlanma:** `<CORE_ROOT>\core\orchestrator\wifi-reconnect.ps1`.
- **Panel API ve Ajan Devri:** `<CORE_ROOT>\core\dashboard\audit_api.py` (`POST /api/actions/dispatch-agent`), `server.py` (oturum geçmişi: agy `.db` + Claude `.jsonl`).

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
9. **Çift Motor Kota İzolasyonu:** `claude:<model>:<effort>` model önekli roller Claude Code'a, diğer tüm roller `agy`'ye gider. Kotası dolan sağlayıcı gerçek yenilenme saatine kadar bekletilir (kural 30). Aile adının sürümü `core/claude-models.json` içinde sabittir (`opus` → tam model kimliği); yeni Claude sürümünde yalnız bu dosya değişir, bot ve panel yeniden başlatılır.
10. **Gerçek Yüzdeli Proje Kotası:** `ProjectLoop` her çalıştırmadan önce ve sonra `claude -p "/usage"` (0 token) okur. Çıktıda **kullanılan** yüzde yazar (`N% used`), kalan değil. `used` ile `resets` arasında ek alan olabilir (`26% used · 40m of 5h · resets Dec 12, 4:20pm (Europe/Istanbul)`); regex bunu atlamalı. Ham metin `session_reset`/`weekly_reset` (bütçe defteri anahtarı) olarak kalır, `_parse_claude_reset_text` panel için `*_reset_iso` üretir. Git Bash'ten çağrılırsa `MSYS_NO_PATHCONV=1` gerekir.
11. **Faz Durumu Sözleşmesi:** `fazlar[].durum` yalnızca `bekliyor` / `aktif` / `tamamlandi` alır. Zamanlayıcı `aktif` fazı "şu an çalışıyor" sayar ve başlatmaz. Faz bitiren ajan sıradaki fazı `bekliyor` yapmalıdır, `aktif` değil.
15. **İlerleme Bekçisi:** Proje işleri sabit süreyle kesilmez; `_ProjectJobWatchdog` 15. dakikadan itibaren her 10 dakikada kayıt büyümesi, döngü, hata zinciri ve kota farkına bakar, kararsız durumda ucuz bir agy modeline sorar, 3 saatlik mutlak sınır uygular. Kararlar `proje-bekci.log` dosyasındadır.
12. **Bayat Kuyruk Kaydı:** `oncelik-kuyrugu.json` içinde sahibi olan süreç ölmüş bir `AgentDispatch` kaydı varsa zamanlayıcı o projeyi `kuyrukta_zaten_var` diye atlar; kayıt temizlenmelidir.
13. **Panel Yeniden Başlatma Kuralı:** Bir ajan işi (`claude.exe -p`) sürerken panel sunucusu yeniden başlatılırsa işi bekleyen iş parçacığı ölür ve oturum `oturumlar.json`'a yazılmaz. Panel yalnızca çalışan iş yokken yeniden başlatılır.
16. **Gece Denetimi Rapor Modu:** `scheduler.night_report_only` (varsayılan `true`) açıkken `NightPipeline`/`DailyAudit` ve profil proje rapor denetimi dosyalara dokunmaz; revize maddeleri "Önerilen model" satırıyla rapora ve günlük özete yazılır, kayıt defterinde `reported` olarak işaretlenir. Düzeltmeyi kullanıcı ilgili modele devreder. Terminoloji denetimi bu kuralın dışındadır (0-token, kural tabanlı, `verify-apply` ile geri alınabilir).
14. **Profil Verisi Çekirdekte Tutulmaz:** Ders kodları, ders→beceri eşlemeleri (`workspace.json → course_skill_rules`), kurum adları ve yerel yollar `core/` içine yazılmaz; ön-commit gizlilik kapısı (`scripts/privacy-scan.py`) bunları reddeder.
17. **Sağlık Bekçisi:** `health-watchdog.ps1` 5 dakikada bir profilin beklenen görev kaydını (`beklenen-gorevler.json`) gerçek görevlerle karşılaştırır, kritik görevin yeni başarısız çalışmasını bir kez bildirir (`IgnoreNew` görevde önceki çalışma sürerken atlanan tetik `0x800710E0` hata sayılmaz; kod listesi `overlap_results`), ölü Telegram botunu görev üzerinden yeniden başlatır (saatte en fazla 3), sessiz ama yaşayan botu yalnızca raporlar. Kayıt dışı yeni görev eklenirse kayıt da güncellenir.
18. **Zamanlayıcı Kanıtı:** Görev davranışını etkileyen düzeltme, görev `Start-ScheduledTask` ile tetiklenip `LastTaskResult = 0` ve yeni log satırı görülmeden doğrulanmış sayılmaz; elle çalıştırma yalnızca komutu kanıtlar.
19. **Gizli Hata Özeti:** `watcher.ps1` `SilentlyContinue` ile çalıştığı için her turun sonunda `$Error` özetini (konum + mesaj, tekilleştirilmiş) `izleyici-hatalar.log` dosyasına yazar; akışı değiştirmez.
20. **Aşama Zinciri:** Bir beceri işi aşamalara ve aşama başına modele bölüyorsa bu yalnız metinde kalmaz: fazın `asamalar` listesine tam model kimlikleriyle yazılır, `ProjectLoop` her aşamayı ayrı işte o modelle gönderir ve gönderilen modeli aşamaya kaydeder. Takma ad (model ailesi adı) kabul edilmez; tam kimlik `agy models` çıktısından alınır. AI kullanım beyanı bu kayıttan yazılır.
20. **Telegram Gönderim Dayanıklılığı:** `notifier.py` 429'da `retry_after` (≤ 60 sn) kadar, 5xx/ağ hatasında artan bekleme + jitter ile en fazla 3 deneme yapar. Bot log'unda token `bot<REDACTED>` olarak maskelenir (httpx istek URL'leri token içerir).
21. **Sistem Kapsamı (Ders Yok):** `is_system_scope_request` (sistem/otomasyon/bot/izleyici/zamanlayıcı/panel/log/kök neden + düzelt/çöz/değiştir/geliştir/izin veriyorum) ders tespitinden önce çalışır ve `system_task` niyeti üretir; ders numaraları ("310 projesini bitirip 414'e geçiyor") bu durumda konu sayılır, hedef ders değil. "sistem dinamiği / sistem modeli" gibi mühendislik terimleri hariç tutulur. Onay kartı `dp:sys:<token>` ile `_start_dev_session` çağırır.
22. **Sessiz Model Düşüşü Yasak:** `_run_light_model_chain` atlanan modelleri `skipped_models` olarak döndürür; sohbet ve geliştirme yanıtları seçili model çalışmadıysa `⚠️ Seçili model … kullanılamadı (neden) → … ile yanıtlandı` notunu ekler. Claude modelleri yalnız Claude Code (`claude:<model>:<effort>`, claude.exe) ile çalışır; agy'nin Claude/GPT modelleri hiçbir zincirde kullanılmaz (agy yalnız Gemini). Oturum kaydının motorunu (simge, `claude --resume` / `agy --conversation`, panel transkripti) yalnızca `Provider` alanı, yoksa `claude:` öneki belirler; model adının "claude" ile başlaması yeterli değildir (`_session_provider`, `server._session_engine`).
23. **agy Tükenince Claude Code (Kapılı):** Bir agy zincirinin sonundaki `claude:` modeli yedektir; izleyici de Python ile aynı kapıyı (`claude_backup_gate.py check/book`, `models.claude_backup` alt sınırları ve pay defteri `claude-yedek-kota.json`) kullanır. Gece hattında Claude yedeği yoktur.
24. **Log Yazımı Paylaşımlı:** `izleyici.log` / `canli-cikti.log` `Add-SharedText` ile yazılır. `Add-Content` bir okuyucu (`tail -F`, `Get-Content -Wait`) dosyayı açık tuttuğu sürece sessizce başarısız oluyordu (`izleyici-hatalar.log`'da "başka bir işlem tarafından kullanıldığından").
25. **Dinamik Yedek Sınırları ve Sınav Modu:** Claude yedek kapısı, proje talebi varken (yarım faz veya otomatik tetiklenebilir projede açık faz) temel `claude_backup` sınırlarını, talep yokken veya `sinav_modu.ders` işinde `bitis`'e kadar `claude_backup.relaxed` sınırlarını kullanır. Haftalık alt sınır, haftalık yenilenmeye kalan saat / 168 oranında küçülür. Sınav dersi izleyici kuyruğunda acil sayılır; mod `bitis`'te kendiliğinden kapanır.
26. **PS 5.1 Boş Argüman:** Native bir programa `"$bos"` biçiminde boş bir değer geçirilirse PowerShell 5.1 argümanı hiç göndermez; `--anahtar "$deger"` değersiz kalır. Boş olabilen değerleri `"--anahtar=$deger"` biçiminde tek argüman olarak geçir (dersi olmayan terminoloji işlerinde Claude yedek kapısı bu yüzden hep "yanıt okunamadı" veriyordu).
27. **Kota Alarmı Durum Başına Bir Kez:** Zincir tükenince bildirim yalnızca tükenen sağlayıcı kümesi değiştiyse gider (`.kota-alarm-durumu.json`); başarılı bir model çalışması durumu sıfırlar.
28. **Canlı Log Tek Yazar:** `canli-cikti.log` / `canli-hata.log` yalnız izleyici tarafından yazılır; panel başlatıcıları süreç çıktısını `panel-baslatici-*.log`'a yönlendirir. CLI çıktısı UTF-8 okunur (`StandardOutputEncoding`).
29. **Aşama Geçişi Turda veya Elle; Panelde Görünür:** Bir aşama bitince sonraki aşama anında tetiklenmez (limit koruma); saatlik ProjectLoop turunda ya da panelin "Projeler" sekmesindeki "Şimdi başlat" ile başlar. İkisi de `.proje-zamanlayici.lock` tur kilidini alır. `GET /api/projects` faz/aşama tablosunu, sıradaki aşamanın modelini, başlamasını engelleyecek nedenleri (çalışan iş, ders payı, Claude Code 5s/haftalık alt sınırı, agy Gemini havuzu < %5) ve zamanlayıcının son/sıradaki turunu döndürür. agy yalnız Gemini çalıştırır; Claude modelleri her zaman `claude:<model>:<effort>`.
30. **Kota Dolunca Yenilenme Saatine Kadar Bekle:** Kota hatasında `.gemini-quota-pause.json` / `.claude-quota-pause.json` dosyasına gerçek yenilenme saati yazılır (`tgbot/services/quota_wait.py`; izleyici `core/orchestrator/quota_wait.py` ile çağırır). Saat sırasıyla hata metninden, 0 token kota okumasından, ikisi de yoksa kısa varsayılandan (Gemini 30 dk, Claude 20 dk) gelir; `source` alanı hangisi olduğunu gösterir. Yeni bir iş döngüsü eklerken hazırlıktan (staging, durum kaydı) önce `Test-ChainWaiting` çağrılır. Log: `[KOTA_BEKLEME]`, `[KOTA_BEKLENIYOR]`, `[KOTA_BEKLEME_BITTI]`, `[KOTA_ERKEN_ACILDI]`. Bekleme kararı `canli-hata.log` metnine dayandığı için bu dosya her model çağrısında önce boşaltılır.

---

## 4. Belgeleme Kuralı (Zorunlu)

Altyapıyı değiştiren her geliştirmede (yeni modül, mod, görev, API uç noktası, yapılandırma anahtarı) aynı iş içinde şunlar güncellenir:
1. Çekirdek `README.md` (modül tablosu ve ilgili bölüm),
2. Bu beceri (`system-maintenance/SKILL.md`, mimari ve korumalar),
3. Profilin kişisel bakım becerisi (olay kaydı),
4. Değişiklikler mantıklı parçalar halinde commit edilir; gizlilik kapısı atlanmaz (`--no-verify` kullanılmaz).
