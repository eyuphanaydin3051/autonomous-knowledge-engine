---
name: presentation-helper
description: Akademik ve teknik ders sunumlarını mevcut PowerPoint şablonlarını (.pptx) koruyarak python-pptx ile üretir, yerinde (in-place) günceller, görsel/kaynakça kurallarına göre denetler ve PowerPoint COM ile PNG'ye aktararak görsel doğrulama yapar.
---

# PowerPoint Sunum Üretim ve Düzenleme Becerisi (`presentation-helper`)

> **Temel İlke (Token & Kalite Dengesi):** Doğrudan ham XML düzenlemek yerine Python (`python-pptx`) ile üretim ve **yerinde (in-place) güncelleme** yapılır. Sıfırdan kutu çizmek yerine kullanıcının verdiği kurumsal/ders `.pptx` şablonunun **üst/alt çubukları (Slide Master)** korunup orta alan KISS (*Keep It Simple, Stupid*) prensibiyle temizlenir ve doldurulur.

---

## 1. Adım 0: Yönerge, Rubrik ve Şablon Analizi

1. Klasördeki yönerge (`.docx`/`.pdf`), rubrik, örnek sunum ve referans kılavuzlarını incele:
   - Süre sınırı (ör. `4 dakika` -> slayt başına saniye bütçesi), sözlü referans sayısı, KISS kısıtları ve biçim kurallarını çıkar.
2. **Şablon `.pptx` Kullanımı:**
   - Dosya PowerPoint'te açık olabilir (`~$*.pptx` kilit dosyası kontrolü yap). İnceleme ve kopyalama için geçici bir kopya (`shutil.copy2`) üzerinden çalış.
   - `slide_masters` ve `slide_layouts` yapısını incele. Şablonu elle boşaltmaya gerek yoktur; örnek slaytlar temizlenip master'lar korunur. Otomatik slayt numarası (`<a:fld type="slidenum">`) gibi XML alanlarını bozmadan üst/alt çubukları güncelle.

---

## 2. Adım 1: Planlama ve Görsel Seçimi (Zorlama İçerik Üretme)

1. **Önce Plan, Sonra Slayt:** Kullanıcı aksi istemedikçe önce slayt-slayt zaman bütçeli planı (başlık, görsel fikri, sözlü referans noktaları) sunup onay al.
2. **Görsel & Veri Disiplini:**
   - Sadece *"grafik kuralı var"* diye zorlama `matplotlib` grafiği üretme; gerçek hayat fotoğrafları veya sade kavram kartları konuşmayı daha doğal destekliyorsa onları tercih et.
   - Kullanılacak her fotoğrafın açık lisans bilgilerini (`Yazar/Kullanıcı adı`, `Tam Tarih`, `Başlık`, `URL`) doğrula; görselleri en-boy oranını bozmadan kırp.
3. **Konuşma Akışı Uyumu:**
   - `Overview` slaytına `Conclusion` yazma; yalnızca ana gövde başlıklarını listele.
   - Tanım slaytlarında konuşma sırasına uygun **Ne (What) → Ne Zaman (When) → Neden (Why)** akışını tercih et.
   - Dersin kendi atıf ve kaynakça stiline (ör. APA 7 veya teknik slayt içi `[1]` atıfı) kesinlikle uy.

---

## 3. Adım 2: `python-pptx` ile Üretim veya Yerinde Güncelleme

1. **İlk Üretim:** Şablonun master ve layout yapısını koruyarak temiz bir `.py` üretim betiği yaz ve çalıştır.
2. **Sonraki Revizyonlar (KRİTİK):** Kullanıcı sunum üzerinde kendi manuel düzenlemelerini yaptıktan sonra sadece belirli slaytların metnini/notlarını değiştirmeni isterse, **tüm sunumu sıfırdan üretme!** Kullanıcının emeğini korumak için sadece hedef şekillerin metnini (stil koruyarak) ve `notes_slide` konuşma notlarını **yerinde (in-place)** güncelle.
3. **Yönerge Kontrolü:** Kapak slaytı alanları, görsel alt yazıları, atıf tutarlılığı ve kapanış slaytı gereksinimlerini rubrik üzerinden doğrula.

---

## 4. Adım 3: PowerPoint COM ile Görsel Kalite Kontrolü (QA)

1. Betiği çalıştırdıktan hemen sonra PowerPoint COM arayüzü üzerinden slaytları PNG'ye (`1600x900`) aktar:
   ```powershell
   $app = New-Object -ComObject PowerPoint.Application
   $pres = $app.Presentations.Open("<tam_yol.pptx>", -1, 0, 0)
   for ($i = 1; $i -le $pres.Slides.Count; $i++) { $pres.Slides.Item($i).Export("$outDir\slide_$i.png", "PNG", 1600, 900) }
   $pres.Close()
   ```
   *(Not: Windows PowerShell 5.1'de komut birleştirmek için `&&` değil `;` kullan.)*
2. Çıktı PNG'lerini `read_file` ile görsel olarak incele: taşma, metin kırpılması, üst/alt çubuk çakışması, eğri hizalama veya kaynakça taşması varsa düzeltip yeniden kontrol et.

---

## 5. Adım 4: Konuşma Notları ve Animasyon Rehberi

1. Her slayda saniye bütçeli, doğal konuşma dilinde (*spoken discourse*, ezber metin değil) **Speaker Notes** ekle.
2. Animasyon istendiğinde sadece **`On Click` + `Fade`/`Appear` (`0.25–0.35 s`)** öner; kartları **`Ctrl + G`** ile gruplamayı hatırlat.
