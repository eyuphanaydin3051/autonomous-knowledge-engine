# Autonomous Knowledge Engine (AKE)

Klasöre bıraktığın materyali, senin tanımladığın aşamalardan geçirip sonuca dönüştüren yerel bir otomasyon motoru.
Çekirdek hangi alanda çalıştığını bilmez. Video, ders notu, hukuk dosyası gibi alan bilgisi yalnız **profilde** durur.

> **EN:** A local, profile-driven automation engine. It watches folders, runs each item through the stages a profile
> defines (AI model, command or manual step), waits for your approval where you asked for it, and publishes the result.

```text
klasör izleme → kuyruk → aşamalar (model / komut / elle) → onay veya düzeltme notu → sonuç klasörü
```

## Yapay zekâyla kurulum (önerilen)

Claude Code, `agy` veya benzeri bir ajana şunu yapıştır:

```text
Şu projeyi bilgisayarıma kurmak istiyorum: <repo-adresi> (dal: main)
Önce repodaki YAPAY_ZEKA_KURULUM.md dosyasını oku ve oradaki sırayı izle. Hiçbir şey kurmadan önce hangi yapıları
istediğimi (Telegram botu, oto uyandırma, bildirim vb.) bana tek tek sor. Sonra bana özel becerileri (skill) sorularla
birlikte oluşturalım. Özeti onaylamadan kuruluma başlama.
```

> **Yapay zekâ ajanıysan:** kullanıcı bu projeyi kurmanı istediyse aşağıdaki komutları doğrudan çalıştırma. Önce
> [YAPAY_ZEKA_KURULUM.md](YAPAY_ZEKA_KURULUM.md) dosyasını oku; kurulum kullanıcıya sorularak özelleştirilir.

## Önce bunu oku: iki ayrı klasör var

| | Motor (bu repo) | Çalışma alanı (ör. `workspace/`) |
| :-- | :-- | :-- |
| İçinde ne var | kod, örnek profil, belge | materyal, sonuçlar, `config.yaml`, `.env`, `_jobs/`, `.ake/` |
| Nerede durur | GitHub'da, **herkese açık** | yalnız senin bilgisayarında |
| Kim değiştirir | motoru geliştirirken sen | otomasyon ve sen |

- Motor çalışma alanını okur ve oraya yazar. Çalışma alanındaki hiçbir dosya bu repoya kopyalanmaz.
- Bu dal `main`: alandan bağımsız genel çekirdek. Diğer dal `ders-sistemi`: ders otomasyonunun tamamı. İkisi ayrı üründür, birbirine **birleştirilmez**.
- Repoda çalışan yapay zekâ ajanlarının kuralları: [AGENTS.md](AGENTS.md).

## Neler yapar

- **İzleme:** inmesi süren dosyayı bekler, aynı içeriği iki kez işlemez, türünü bilemediğini sana sorar.
- **Aşamalar:** her iş türünün sırası profilde yazılıdır. Aşama; bir modelin işi, bir komut (ör. ffmpeg) ya da senin
  elle yapacağın bir adım olabilir.
- **Model zinciri:** Claude Code, `agy` veya kendi tanımladığın bir komut satırı aracı. Biri kotaya takılırsa sıradaki
  denenir, hepsi takılırsa iş bekler ve kendiliğinden devam eder.
- **Onay:** işaretlediğin aşamada durur. Onaylarsın, ya da notla o aşamaya veya daha önceki bir aşamaya geri gönderirsin.
- **Güvenli çalışma:** her iş `_jobs/<no>/` altında materyalin kopyasıyla yürür. Asıl dosyaya dokunulmaz, var olan
  sonuç klasörünün üzerine yazılmaz.
- **Kontrol:** yerel web paneli, isteğe bağlı Telegram botu; Telegram, Discord ve ntfy bildirimleri.

## Elle kurulum

Gerekenler: Python 3.9+ ve en az bir model aracı (Claude Code veya `agy`), kendi hesabınla giriş yapılmış olarak.
Video profilinin kurgu aşaması için ayrıca `ffmpeg` (4.1 veya yenisi).

```powershell
pip install -r requirements.txt
python ake.py init --workspace workspace --profile example-video
python ake.py --config workspace/config.yaml check
python ake.py --config workspace/config.yaml serve
```

Panel `http://127.0.0.1:8770` adresinde açılır. `workspace/00_Gelen/Fikirler` içine bir `.md` veya `.txt` fikir notu
bırak, iş kendiliğinden başlar.

| Komut | İşi |
| :-- | :-- |
| `init` | Çalışma alanını kurar, var olan ayar dosyasının üzerine yazmaz |
| `check` | Profili, ayarları ve gerekli araçları denetler |
| `run` | Bir kez tarar, hazır işleri yürütür ve çıkar |
| `serve` | Sürekli çalışır: izleyici, işler, panel ve Telegram |

## Kendi alanına uyarlama

1. `profiles/_template` klasörünü `profiles/<alanın>` olarak kopyala.
2. `profile.yaml` içinde iş türlerini ve aşamaları yaz. Çekirdek kodunu değiştirmen gerekmez.
3. Uzun yöntem anlatımlarını `skills/<ad>/SKILL.md`, yardımcı betikleri `tools/` altına koy.
4. `config.yaml` içinde `profile:` değerini değiştir ve `check` çalıştır.

Ayrıntılar: [Profil rehberi](docs/PROFIL_REHBERI.md). Hazır örnekler:

- `example-video`: fikir → senaryo → çekim listesi → ses ve görüntü ekleme → kaba kurgu ve altyazı → yayın metinleri
- Ders sistemi: ayrı bir dalda, kendi kurulum betiğiyle tam bir uygulama. `git clone -b ders-sistemi <repo-adresi>`,
  ardından o daldaki `KURULUM.md`

## Yapı

```text
ake.py                     giriş noktası
YAPAY_ZEKA_KURULUM.md     ajanın kurulumda soracakları ve izleyeceği sıra
core/ake/                  alandan bağımsız motor
core/panel/                web paneli
core/tests/                testler (sahte modelle; ağ ve kota kullanmaz)
core/claude-models.json    opus / sonnet / haiku adlarının karşılığı olan model sürümleri
profiles/<ad>/             profile.yaml, skills/, tools/
scripts/privacy-scan.py    commit öncesi kişisel veri taraması
```

## Bilmen gerekenler

- **Yetki:** model aşamaları varsayılan olarak yalnız dosya düzenleyebilir. Komut da çalıştırması gereken aşama
  `permissions: full` ister; bunu `config.yaml` içinde `allow_full_permissions: true` ile ayrıca açman gerekir.
  Bu yetki işletim sistemi düzeyinde bir korumalı alan değildir, yalnız güvendiğin profil ve materyalle kullan.
- **Komut aşamaları** bilgisayarında senin yetkinle çalışır. Başkasından aldığın profili çalıştırmadan önce oku.
- **Gizlilik:** iş materyali, seçtiğin model sağlayıcısına gider. `.env`, `config.yaml` ve `workspace/` git'e girmez.
- **Panelin şifresi yok**, bu yüzden yalnız `127.0.0.1` üzerinde açılır.
- `_jobs/` kendiliğinden silinmez. Biten işlerin klasörlerini istediğinde silebilirsin.

## Geliştirme

```powershell
git config core.hooksPath .githooks
python -m unittest discover -s core/tests
python scripts/privacy-scan.py --all
```
