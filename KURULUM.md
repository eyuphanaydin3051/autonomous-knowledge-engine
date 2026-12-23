# Ders sistemini kendi Windows'una kur

Bu dal, bir öğrencinin günlük kullandığı ders otomasyonunun tamamıdır: ders klasörüne bırakılan slayttan konu
anlatımı, ödevden çözüm üretir, sonucu LaTeX PDF'e çevirir. Kendi derslerini vermen yeterli, kod değiştirmen gerekmez.

Dersle ilgisi olmayan bir alan için (video, içerik vb.) `main` dalındaki genel çekirdeği kullan.

> **Yapay zekâya kurduracaksan** ya da yapay zekâ ajanıysan önce [YAPAY_ZEKA_KURULUM.md](YAPAY_ZEKA_KURULUM.md):
> hangi yapıların ve becerilerin kurulacağı tek tek sorulur. Aşağısı elle kurulum içindir.

## 1. Gerekenler

| Araç | Ne için | Zorunlu mu |
| :-- | :-- | :-- |
| Python 3.9+ | motor ve panel | evet |
| [Claude Code](https://code.claude.com/docs) | işleri yapan model (giriş yapılmış olmalı) | evet; `agy` kullanıyorsan ikisi birlikte de çalışır |
| [MiKTeX](https://miktex.org/download) | PDF üretimi | PDF istiyorsan |
| 7-Zip | `.rar` / `.7z` arşivleri | hayır |

```powershell
python -m pip install pyyaml pint sympy "markitdown[all]" pymupdf pillow openpyxl python-telegram-bot
```

## 2. Kur

Repoyu kalıcı bir klasöre indir; görevler buradaki dosyaları çalıştırır, sonradan taşırsan 2. ve 4. adımı yinele.

```powershell
git clone -b ders-sistemi <repo-adresi> ders-sistemi
cd ders-sistemi
powershell -ExecutionPolicy Bypass -Command ".\scripts\kur.ps1 -CalismaAlani 'D:\Dersler' -Dersler FIZ_101,MAT_102 -YalnizClaude"
```

- Ders kodlarında yalnız İngilizce harf, rakam ve alt çizgi kullan.
- `agy` da kuruluysa `-YalnizClaude` yazma; varsayılan model listesi ikisini birlikte kullanır.
- Yeni ders eklemek için aynı komutu yeni kodla yeniden çalıştır. Var olan ayarların ve dosyaların üzerine yazılmaz.

## 3. Elle dene

Bir ödev veya slaytı `D:\Dersler\FIZ_101\00_Ham_Materyaller\Islenmeyi_Bekleyenler` içine koy.

Önce ne yapacağına bak (model çağırmaz, dosya değiştirmez):

```powershell
powershell -ExecutionPolicy Bypass -File .\core\orchestrator\watcher.ps1 -ConfigPath "D:\Dersler\config.yaml" -DryRun
```

Sonra `-DryRun` olmadan çalıştır. Paneli `D:\Dersler\Akademik_Izleyici_Paneli\PANELI_AC.bat` açar.

## 4. Otomatik çalıştır

Elle deneme düzgün bittiyse zamanlanmış görevleri kur:

```powershell
powershell -ExecutionPolicy Bypass -Command ".\scripts\kur.ps1 -CalismaAlani 'D:\Dersler' -Gorevler"
```

| Görev | Ne yapar |
| :-- | :-- |
| `AKE_YeniDosya` | 15 dakikada bir yeni materyali işler |
| `AKE_Gece_Denetim` | her gece 00:00'da denetim raporu yazar |
| `AKE_Saglik_Bekcisi` | 5 dakikada bir görevlerin çalıştığını denetler |
| `AKE_Proje_Zamanlayici` | `-ProjeZamanlayici` eklersen: dönem projesini saatlik ilerletir ([README](README.md)) |
| `AKE_Telegram_Bot` | `-TelegramBotu` eklersen: önce `.env` ve `config.yaml` içindeki `telegram` bölümünü doldur |
| `AKE_Uyut`, `AKE_Uyandir` | `-UyutUyandir` eklersen: gece işler bitince bilgisayarı hazırda bekletir, sabah uyandırıp yeni materyali işler |

Uyutma ve uyandırma saatleri `config.yaml → scheduler` içindeki `sleep_window_*` ve `wake_window_*` değerlerinden gelir
(varsayılan 01:00 ve 09:00). Windows'ta hazırda bekletme ve uyandırma zamanlayıcıları açık olmalı. Uyandırma görevi,
bilgisayar prizdeyken kendiliğinden uyumayı kalıcı olarak kapatır; geri almak için Windows güç ayarlarını kullan.

Görevler model kotanı kendiliğinden harcar. Kaldırmak için `-Gorevler` yerine `-GorevleriKaldir` yaz.

## 5. Kendine göre düzenle

Hepsi çalışma alanında, git'e girmez:

| Dosya | Ne değişir |
| :-- | :-- |
| `workspace.json` | ders adları, dosya adından dersi tanıyan desenler, klasör açıklamaları |
| `config.yaml` | modeller, panel portu, görev öneki, bildirimler |
| `.agent\skills\konu-anlatimi\SKILL.md` | konu anlatımının biçimi ve dili |
| `.agent\skills\soru-cozucu\SKILL.md` | ödev çözme kuralları |
| `.agent\skills\latex-asistan-v2\SKILL.md` | PDF şablonu |
| `.agent\config\terminology-rules.json` | isteğe bağlı terim kuralları; yoksa bu adım atlanır |

## Bilmen gerekenler

- Ders materyali, seçtiğin model sağlayıcısına gönderilir.
- Modeller çalışma alanında dosya yazma ve komut çalıştırma yetkisiyle çalışır. Güvenmediğin dosyayı bırakma.
- Çözümler hatalı olabilir; kullanmadan önce kontrol et ve dersinin yapay zekâ kurallarına uy.
- Günlük: `.agent\scripts\izleyici.log`
