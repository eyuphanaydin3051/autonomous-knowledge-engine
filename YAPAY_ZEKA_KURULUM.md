# Yapay zekâ için kurulum rehberi (ders sistemi)

Bu dosya, kullanıcının "bunu bana kur" dediği yapay zekâ ajanı içindir (Claude Code, `agy`, Codex vb.).
Amaç varsayılanları kopyalamak değil, **kullanıcının kendi derslerine ve tarzına göre** bir kurulum çıkarmaktır.
Komutların ayrıntısı [KURULUM.md](KURULUM.md) içindedir.

## Kurallar

- Önce sor, sonra kur. 1-4. adımlar bitip kullanıcı özeti onaylamadan dosya oluşturma, paket kurma, görev ekleme.
  Bilgisayarda kurulu araçlara salt okunur bakabilirsin.
- **Her mesajda tek konu sor** ve cevabı bekle. Soru aracın varsa onu kullan. Her seçeneği bir cümleyle anlat, önerini söyle.
- Kullanıcının zaten söylediğini yeniden sorma. "Sen karar ver" derse en sade seçeneği al ve özette belirt.
- Burada yazmayan bir özelliği varmış gibi sunma.
- Token ve şifreleri sohbette isteme. Kullanıcı bunları `.env` dosyasına kendisi yazar.
- Kişisel beceri ve ayarlar **çalışma alanına** yazılır; bu repoya yazma, commit veya push yapma.
- Bilgisayara komut çalıştıramıyorsan (yalnız sohbet ortamı) soruları yine sor, sonunda komutları ve dosya içeriklerini ver.

## 1. Temel bilgiler

Bu sistem yalnız Windows'ta çalışır. Kullanım dersle ilgili değilse `main` dalındaki `YAPAY_ZEKA_KURULUM.md` dosyasına geç.
Sırayla sor:

1. Çalışma alanı hangi klasörde olsun? (ör. `D:\Dersler`; reponun dışında olmalı)
2. Hangi dersler var? Kodlarda yalnız İngilizce harf, rakam ve alt çizgi olur (ör. `FIZ_101`).
3. Hangi model aracı var: yalnız Claude Code mu, `agy` de var mı?

## 2. Hangi çıktıları istiyor?

Konu anlatımı, ödev çözümü, LaTeX PDF, sınav paketi, sunum: hangilerini kullanacak? PDF istiyorsa MiKTeX, MATLAB'lı
ödevleri varsa MATLAB gerekir.

## 3. Hangi yapılar kurulsun?

Elle çalıştırma ve web paneli hep gelir. Önce "Sistem kendiliğinden çalışsın mı, yoksa sen mi başlatacaksın?" diye sor.
Kendiliğinden çalışacaksa temel görevler birlikte kurulur (`-Gorevler`): 15 dakikada bir yeni dosya, gece denetimi, sağlık
bekçisi. Bunların model kotası harcadığını söyle. Sonra diğerlerini **tek tek** sor:

| Yapı | Kullanıcıya anlat | Karşılığı |
| :-- | :-- | :-- |
| Oto uyutma ve uyandırma | Gece işler bitince bilgisayar hazırda beklemeye geçer, sabah uyanıp yeni dosyaları işler | `-UyutUyandir` |
| Telegram botu | Telefondan durum, onay, dosya gönderme, soru sorma | `-TelegramBotu` + `.env` |
| Proje zamanlayıcı | Dönem projesini aşama aşama, saatlik turlarla ilerletir | `-ProjeZamanlayici` |
| Bildirim | İş bitince haber: Telegram, Discord veya ntfy; sessiz saatler | `config.yaml → notifications` + `.env` |

Uyutma ve uyandırma seçilirse saatleri de sor (varsayılan 01:00 ve 09:00) ve şunu söyle: uyandırma görevi, bilgisayar
prizdeyken kendiliğinden uyumayı **kalıcı olarak kapatır**. İstemiyorsa bu yapıyı kurma.

## 4. Beceriler (skill)

Beceri, modelin o işi **kullanıcının istediği gibi** yapmasını sağlayan yöntem dosyasıdır. Kurulum varsayılan becerileri
kopyalar; bunlar başlangıç noktasıdır. 2. adımda seçilen her çıktı için ayrı ayrı sor:

- Beğendiği bir örnek (kendi notu, eski ödevi) var mı? Varsa incele, biçimini ve üslubunu çıkar.
- Anlatım dili ne olsun, teknik terimler İngilizce mi kalsın?
- Ne kadar ayrıntılı olsun, hangi başlıklar bulunsun?
- Mutlaka yapılacak ve asla yapılmayacak şeyler neler? Dersin yapay zekâ kuralı var mı?

| Çıktı | Düzenlenecek beceri (`<calisma-alani>\.agent\skills\`) |
| :-- | :-- |
| Konu anlatımı | `konu-anlatimi` |
| Ödev çözümü | `soru-cozucu` |
| PDF görünümü | `latex-asistan-v2` |
| Sınav paketi | `sinav-paketi` |
| Sunum | `pptx-sunum-asistani` |

Sonra "Bunların dışında, derslerine özel bir becerin olsun mu?" diye sor (ör. laboratuvar raporu). Yeni beceri
`.agent\skills\<ad>\SKILL.md` olur. Otomatik izleyici yalnız tablodaki adları kendiliğinden kullanır; yeni beceri adıyla
istendiğinde veya `workspace.json → course_skill_rules` kuralıyla Telegram'dan çalışır. Bunu kullanıcıya söyle.

**Şimdi özetle:** klasör, dersler, model aracı, seçilen ve seçilmeyen yapılar, becerilerdeki değişiklikler. "Bu şekilde
kurayım mı?" diye sor ve onayı bekle.

## 5. Kur

1. [KURULUM.md](KURULUM.md) 1. ve 2. adımı uygula, `-Gorevler` **olmadan**. Yalnız Claude Code varsa `-YalnizClaude` ekle.
2. Becerileri düzenle: dosyanın başındaki `name:` satırını, çıktı yollarını ve sondaki `<!-- TAMAMLANDI -->` kuralını
   koru, motor bunlara bakar. Değişikliği kullanıcıya göster.
3. `config.yaml` içine seçimleri işle. Uyutma/uyandırma saatleri `scheduler` altındaki `sleep_window_*` ve
   `wake_window_*` değerleridir (gece yarısından itibaren dakika).
4. Telegram seçildiyse: kullanıcı botu `@BotFather` ile açar, `TELEGRAM_BOT_TOKEN` ve `TELEGRAM_ALLOWED_USER_ID`
   değerlerini `.env` içine kendisi yazar. `config.yaml` içinde `telegram.enabled: true` yap.
5. KURULUM.md 3. adımdaki gibi önce `-DryRun`, sonra tek bir gerçek dosyayla dene. Gerçek deneme kota harcar, önce söyle.
   Sonucu birlikte değerlendir, gerekirse beceriyi düzelt.
6. Otomatik çalışma seçildiyse görevleri **tek komutta**, seçilen bütün anahtarlarla kur; yalnız seçilenleri yaz:

```powershell
powershell -ExecutionPolicy Bypass -Command ".\scripts\kur.ps1 -CalismaAlani 'D:\Dersler' -Gorevler -UyutUyandir -TelegramBotu -ProjeZamanlayici"
```

## 6. Teslim et

Kısaca söyle: materyal hangi klasöre bırakılacak, panel nasıl açılır, kurulan ve kurulmayan yapılar, becerilerin yeri ve
nasıl değiştirileceği, görevlerin nasıl kaldırılacağı (`-GorevleriKaldir`). Denenmemiş bir şey kaldıysa açıkça belirt.
