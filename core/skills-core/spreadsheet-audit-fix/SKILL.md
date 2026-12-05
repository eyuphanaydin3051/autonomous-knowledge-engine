---
name: spreadsheet-audit-fix
description: Mühendislik ve akademik Excel (.xlsx/.xlsm) çalışma kitaplarındaki formül, referans, birim ve hesaplama hatalarını denetler, şablon yapısını bozmadan düzeltir ve COM ile yeniden hesaplatır.
---

# Hesap Tablosu Denetim ve Düzeltme Becerisi (`spreadsheet-audit-fix`)

Bu beceri, şablon tabanlı `.xlsx` ve `.xlsm` çalışma kitaplarının formül bütünlüğünü, birim tutarlılığını ve hesaplama sonuçlarını doğrulayıp düzeltmek için temel kuralları tanımlar.

## 1. Denetim Kapsamı
- **Formül ve Hücre Bütünlüğü:** Sabit değer (hardcoded number) yazılmış formül hücrelerini, `#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A` ve döngüsel başvuru hatalarını tara.
- **Şablon Koruması:** Kilitli/korumalı girdi veya çıktı şablon sütunlarının sırasını, sayfa adlarını ve makro (`.xlsm`) yapılarını bozma.
- **Birim ve Sayısal Tutarlılık:** Hesaplanan özet değerlerin rapor/not dosyalarındaki (`*_Sonuclar.md`) değerlerle birebir eşleştiğini kontrol et.

## 2. Düzeltme ve Yeniden Hesaplama Kuralları
1. `.xlsm` (makrolu) dosyalarda VBA projelerini korumaya dikkat et; yalnızca izin verilen girdi/hesap hücrelerini güncelle.
2. Hücre değişikliklerinden sonra çalışma kitabını Excel COM (veya ilgili hesaplama aracı) üzerinden açıp tam yeniden hesaplama (`CalculateFull`) yaptırarak güncel önbellek değerlerinin kaydedilmesini sağla.
3. Hesaplama sonrası çıktı özetini (`.md`) güncel değerlerle eşitle.
