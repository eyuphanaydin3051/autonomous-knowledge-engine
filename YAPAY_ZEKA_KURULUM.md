# Yapay zekâ için kurulum rehberi

Bu dosya, kullanıcının "bunu bana kur" dediği yapay zekâ ajanı içindir (Claude Code, `agy`, Codex vb.).
Amaç hazır örneği kopyalamak değil, **kullanıcının kendi işine göre** bir kurulum çıkarmaktır.

## Kurallar

- Önce sor, sonra kur. 1-4. adımlar bitip kullanıcı özeti onaylamadan dosya oluşturma, paket kurma, görev ekleme.
  Bilgisayarda kurulu araçlara salt okunur bakabilirsin.
- **Her mesajda tek konu sor** ve cevabı bekle. Soru aracın varsa onu kullan. Her seçeneği bir cümleyle anlat, önerini söyle.
- Kullanıcının zaten söylediğini yeniden sorma. "Sen karar ver" derse en sade seçeneği al ve özette belirt.
- Burada yazmayan bir özelliği varmış gibi sunma.
- Token ve şifreleri sohbette isteme. Kullanıcı bunları `.env` dosyasına kendisi yazar.
- Kişisel profil, beceri ve ayarlar **çalışma alanına** yazılır; bu repoya yazma, commit veya push yapma.
- Bilgisayara komut çalıştıramıyorsan (yalnız sohbet ortamı) soruları yine sor, sonunda komutları ve dosya içeriklerini ver.

## 1. Ne için kullanacak?

"Bu sistemi hangi iş için kullanmak istiyorsun?" diye sor.

- **Üniversite dersi** (slayttan not, ödev çözümü, PDF): bunun hazır sistemi ayrı daldadır. Şunu çalıştırmayı öner ve
  buradan sonra **o klasördeki** `YAPAY_ZEKA_KURULUM.md` dosyasını izle:
  `git clone -b ders-sistemi <repo-adresi> ders-sistemi`
- **Başka bir iş** (video, içerik, belge, araştırma...): devam et.

## 2. İş akışı

Sırayla öğren:

1. Klasöre ne bırakacak? (dosya türü, tek dosya mı klasör mü)
2. Sonunda eline ne geçsin? (dosya adları ve biçimleri)
3. Arada hangi adımlar var? Hangisini model, hangisini bir program, hangisini kendisi yapacak?
4. Hangi adımdan sonra durup onayını beklesin?

Akışı kısa bir liste olarak geri göster ve düzelttir.

## 3. Hangi yapılar kurulsun?

İzleyici, iş kuyruğu ve web paneli çekirdektir, hep gelir. Aşağıdakileri **tek tek** sor:

| Yapı | Kullanıcıya anlat | Karşılığı |
| :-- | :-- | :-- |
| Model aracı | İşleri Claude Code mu, `agy` mi, başka bir komut satırı aracı mı yapsın? | `models.chains`, `models.providers` |
| Kota payı | Claude kotasının bir kısmı sana ayrılsın mı? | `quota.claude_min_*_remaining_pct` |
| Telegram botu | Telefondan durum görme, onaylama, dosya gönderme | `telegram.enabled` + `.env` |
| Bildirim | İş bitince veya onay beklerken haber: Telegram, Discord, ntfy; sessiz saatler | `notifications` + `.env` |
| Oto başlatma | Windows oturumu açılınca motor kendiliğinden başlar | 5. adım, görev A |
| Oto uyandırma | Bilgisayar her gün seçilen saatte uyanıp bekleyen işleri yapar | 5. adım, görev B |
| Komut yetkisi | Yalnız bir aşama gerektiriyorsa sor; model bilgisayarda komut çalıştırabilir, riskini söyle | `allow_full_permissions` |

## 4. Beceriler (skill)

Beceri, modelin o işi **kullanıcının istediği gibi** yapmasını sağlayan yöntem dosyasıdır. `example-video` içindekiler
örnektir, kullanıcının becerisi yerine geçmez.

1. 2. adımdaki akışa bakıp hangi model aşamalarının beceriye ihtiyacı olduğunu öner. Tek cümlelik iş için `prompt` yeter.
2. Listeyi onaylat: eklemek veya çıkarmak istediği var mı?
3. Her beceri için ayrı ayrı sor:
   - Beğendiği bir örnek çıktı var mı? Varsa incele, biçimini ve üslubunu çıkar.
   - Dil, uzunluk, biçim nasıl olsun?
   - Mutlaka yapılacak ve asla yapılmayacak şeyler neler?
   - Sonucun iyi olduğunu nasıl anlarız?
4. Her birinin taslağını göster, düzeltmelerini al.

**Şimdi özetle:** çalışma alanının yeri, iş akışı, seçilen ve seçilmeyen yapılar, beceriler. "Bu şekilde kurayım mı?"
diye sor ve onayı bekle.

## 5. Kur

```powershell
pip install -r requirements.txt
python ake.py init --workspace <calisma-alani> --profile _template
```

1. `<calisma-alani>/profiles/<ad>/profile.yaml` dosyasını 2. adıma göre yaz ([profil rehberi](docs/PROFIL_REHBERI.md)).
   Çalışma alanı reponun dışındaysa kullanıcının profili güncellemelerden de etkilenmez.
2. Becerileri `<calisma-alani>/profiles/<ad>/skills/<beceri>/SKILL.md` olarak yaz, aşamada `skill: <beceri>` ile bağla.
3. `<calisma-alani>/config.yaml` içinde `profile: "<ad>"` yap ve 3. adımdaki seçimleri işle. Seçilmeyeni kapalı bırak.
4. Telegram seçildiyse: kullanıcı botu `@BotFather` ile açar, `TELEGRAM_BOT_TOKEN` ve `TELEGRAM_ALLOWED_USER_ID`
   değerlerini `<calisma-alani>/.env` içine kendisi yazar.
5. Denetle, eksik kalmayana kadar düzelt:

```powershell
python ake.py --config <calisma-alani>/config.yaml check
```

6. `serve` ile başlat, küçük bir örnek dosyayla dene. Deneme kota harcar, önce söyle. Sonucu birlikte değerlendir ve
   gerekirse beceriyi düzelt.

### Yalnız seçildiyse: zamanlanmış görevler (Windows)

Deneme başarılı olduktan sonra kur. Reponun kök klasöründe çalıştır, yolu ve saati değiştir:

```powershell
$repo   = (Get-Location).Path
$config = (Resolve-Path "<calisma-alani>\config.yaml").Path
$python = (Get-Command python).Source
$base   = "`"$repo\ake.py`" --config `"$config`""

# A) Oto başlatma: açılan pencere kapatılırsa motor durur
$a = New-ScheduledTaskAction -Execute $python -Argument "$base serve" -WorkingDirectory $repo
$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0
Register-ScheduledTask -TaskName "AKE_Genel_Baslat" -Action $a -Trigger $t -Settings $s

# B) Oto uyandırma: motor zaten açıksa bu görev iş yapmadan çıkar, işleri açık olan motor yürütür
$a = New-ScheduledTaskAction -Execute $python -Argument "$base run" -WorkingDirectory $repo
$t = New-ScheduledTaskTrigger -Daily -At "09:00"
$s = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "AKE_Genel_Uyandir" -Action $a -Trigger $t -Settings $s
```

"Erişim engellendi" hatası çıkarsa kullanıcı komutu yönetici PowerShell'inde kendisi çalıştırsın.

Uyandırma için kullanıcıya söyle: bilgisayar uykuda veya hazırda beklemede olmalı (kapalıyken çalışmaz), oturumu açık
kalmalı ve Windows güç ayarlarında uyandırma zamanlayıcılarına izin verilmeli. Windows, uyandırdığı bilgisayarı kısa süre
sonra yeniden uyutabilir; uzun işler için bir kez gerçek denemeyle kontrol edin. Kaldırmak için:
`Unregister-ScheduledTask -TaskName <ad>`. macOS ve Linux'ta sistemin kendi zamanlayıcısını kullan; bu komutlar çalışmaz.

## 6. Teslim et

Kısaca söyle: materyal hangi klasöre bırakılacak, panel adresi, kurulan ve kurulmayan yapılar, becerilerin yeri ve nasıl
değiştirileceği, varsa görevlerin nasıl kaldırılacağı. Denenmemiş bir şey kaldıysa açıkça belirt.
