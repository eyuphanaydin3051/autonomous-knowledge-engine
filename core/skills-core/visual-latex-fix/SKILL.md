---
name: visual-latex-fix
description: Derlenmiş PDF sayfalarını ve LaTeX kaynaklarını görsel ve yapısal açıdan denetleyerek taşma (Overfull \hbox), çakışan TikZ etiketleri, kırpılmış figürler ve mizanpaj hatalarını cerrahi olarak düzeltir.
---

# Görsel LaTeX Denetim ve Düzeltme Becerisi (`visual-latex-fix`)

Bu beceri, derlenmiş PDF çıktılarındaki görsel mizanpaj sorunlarını ve `.tex` kaynaklarındaki yapısal hataları tespit edip gidermek için temel kontrol kurallarını tanımlar.

## 1. İnceleme Kapsamı
- **Derleme Logu Kontrolü:** `Overfull \hbox`, `Underfull \vbox`, tanımsız referans (`undefined references`) ve eksik font/paket uyarılarını kontrol et.
- **PDF Sayfa Görsel Kontrolü:** Sayfa kenar taşmaları, iki sütunlu düzende sütun dengesizliği, yetim başlıklar, şekil/tablo tarafından bölünen cümleler ve üst üste binen TikZ/PGFPlots düğüm etiketlerini kontrol et.
- **Figür ve Grafik Kontrolü:** `\includegraphics` ile gömülen görsellerin çözünürlüğünü, en-boy oranını (`keepaspectratio`), okunabilirliğini ve `\resizebox{\linewidth}{!}{...}` gereksinimini doğrula.

## 2. 4 Kademeli Hedefli TikZ / Görsel Onarım Akışı (`figure_locator.py`)
1. **Kademe 1 (0-Token `.tex` Eşleme):** `figure_locator.py locate --tex <dosya.tex> [--query "<etiket>"]` ile `% [FIG-ID: ...]`, `\caption`, `\section` ve `\node` satır aralıklarını bul.
2. **Kademe 2 (0-Token PyMuPDF Çakışma & Taşma Taraması):** `--pdf <derlenmis.pdf>` verildiğinde `fitz` metin/çizim kutularındaki (`bbox`) kesişimleri (üst üste binen düğüm etiketleri) ve sayfa kenar taşmalarını otomatik tespit et.
3. **Kademe 3 (Numaralı Kırpılmış Kolaj + Hafif Model Ön Seçimi):** `--collage-out <kolaj.png>` ile aday bölgeleri `#1`, `#2`, ... olarak kırpılmış PNG kolajda birleştir; gerekirse hafif modelle (`hydrogen-medium`) aday seçimi yap.
4. **Kademe 4 (Belirsizlikte Onay & Önce/Sonra Kanıtı):** Birden fazla belirsiz aday varsa Telegram/Panel butonlarıyla seçim veya ekran görüntüsündeki `\node` metniyle eşleme yap.

## 3. Düzeltme ve Kanıt Kuralları
1. Yalnızca hatalı bloğa odaklanan **cerrahi düzeltme** yap; çalışan bölümlerin içeriğini değiştirme ve düzenlemeyi `.agent/staging/` kopyası üzerinde izole uygula.
2. TikZ çakışmalarında düğüm mesafelerini (`node distance`) artır, etiket yönlerini (`above`, `below`, `left`, `right`) ayır veya geniş çizimleri `\resizebox` ile ölçekle.
3. Float yerleşimlerinde tek sütunlu bloklarda `[H]` (tam paragraf arasında), iki sütunlu tam genişlikteki `figure*`/`table*` bloklarında `[t]`/`[b]` kullan.
4. Düzeltme sonrası staging'de `pdflatex` ile art arda 2 kez derle (`Compile-LatexZeroToken`), geçici dosyaları (`.aux`, `.log`, `.out`, `.toc`) temizle ve `figure_locator.py compare --before-pdf ... --after-pdf ... --page <N> --out <kanit.png>` ile **ÖNCE / SONRA** PNG kanıtını üret. Reply mesajıyla düzeltmeye devam edilecekse `agy --conversation <ID>` oturumunu sürdür.
