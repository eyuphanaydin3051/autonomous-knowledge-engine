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

## 2. Düzeltme Kuralları
1. Yalnızca hatalı bloğa odaklanan **cerrahi düzeltme** yap; çalışan bölümlerin içeriğini değiştirme.
2. TikZ çakışmalarında düğüm mesafelerini (`node distance`) artır, etiket yönlerini (`above`, `below`, `left`, `right`) ayır veya geniş çizimleri `\resizebox` ile ölçekle.
3. Float yerleşimlerinde tek sütunlu bloklarda `[H]` (tam paragraf arasında), iki sütunlu tam genişlikteki `figure*`/`table*` bloklarında `[t]`/`[b]` kullan.
4. Düzeltme sonrası `pdflatex` ile art arda 2 kez derle, geçici dosyaları (`.aux`, `.log`, `.out`, `.toc`) temizle ve güncellenen sayfaları yeniden görsel olarak doğrula.
