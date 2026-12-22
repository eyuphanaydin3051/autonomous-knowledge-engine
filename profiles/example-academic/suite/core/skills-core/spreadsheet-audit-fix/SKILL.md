---
name: spreadsheet-audit-fix
description: Mühendislik ve akademik Excel (.xlsx/.xlsm) çalışma kitaplarındaki formül, referans, birim ve hesaplama hatalarını denetler, şablon yapısını bozmadan düzeltir ve COM ile yeniden hesaplatır.
---

# Hesap Tablosu Denetim ve Düzeltme Becerisi (`spreadsheet-audit-fix`)

Bu beceri, şablon tabanlı `.xlsx` ve `.xlsm` çalışma kitaplarının formül bütünlüğünü, birim tutarlılığını ve hesaplama sonuçlarını doğrulayıp düzeltmek için temel kuralları tanımlar.

## 1. 0-Token Röntgen & Bağımsız Kontrol Protokolü (`excel_xray.py`)
1. **Röntgen (`xray`):** Herhangi bir Excel hücresini değerlendirmeden veya değiştirmeden önce `excel_xray.py xray --file <kitap.xlsx> [--sheet <s>] [--cell <c>] --json` çalıştırarak formülleri (`data_only=False`), önbellek değerlerini (`data_only=True`), öncülleri (*precedents*), bağlı hücreleri (*dependents*) ve hata belirteçlerini (`#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A`, `#NUM!`) JSON olarak çıkar.
2. **Audit-First Doğrulama (`audit`):** Bağımsız Python kontrol hesabı ve komşu satır/sütun formül tutarlılığı ile inceleme yapıp **zorunlu 3 durumdan birini** döndür:
   - `BUG_CONFIRMED`: Formül hatası veya sayısal tutarsızlık kanıtlandı.
   - `NO_BUG_FOUND`: Hesaplamalar tutarlı; **orijinal dosyaya kesinlikle dokunma**, gerekçeli kanıtı döndür.
   - `AMBIGUOUS`: Birden fazla geçerli yorum var; dosyayı değiştirmeden seçenekleri özetleyip kullanıcı kararı iste.

## 2. Denetim Kapsamı
- **Formül ve Hücre Bütünlüğü:** Sabit değer (hardcoded number) yazılmış formül hücrelerini, `#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A` ve döngüsel başvuru hatalarını tara.
- **Şablon Koruması:** Kilitli/korumalı girdi veya çıktı şablon sütunlarının sırasını, sayfa adlarını ve makro (`.xlsm`, `keep_vba=True`) yapılarını bozma.
- **Birim ve Sayısal Tutarlılık:** Hesaplanan özet değerlerin rapor/not dosyalarındaki (`*_Sonuclar.md`) değerlerle birebir eşleştiğini kontrol et.

## 3. Staging Düzeltme, Yeniden Hesaplama ve Onay Kapısı
1. Yalnızca `BUG_CONFIRMED` durumunda çalışma kitabını `.agent/staging/` altına kopyalayıp düzeltme uygula; orijinal dosyayı asla doğrudan üzerine yazma.
2. Hücre değişikliklerinden sonra çalışma kitabını Excel COM (`CalculateFull`) ile yeniden hesaplat (Excel COM yoksa bağımsız Python doğrulaması ve sıfır `#REF!`/`#DIV/0!`/`#VALUE!` kontrolü yap), fark raporunu (`_Excel_Diff_Raporu.md`) oluştur ve kullanıcıya **`[✅ Dosyayı Güncelle]` / `[❌ İptal]`** onayı sun.
3. Onay sonrası çıktı özetini (`.md`) güncel değerlerle eşitle.
