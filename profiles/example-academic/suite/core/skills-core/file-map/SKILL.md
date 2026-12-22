---
name: file-map
description: Çalışma alanı için tıklamaya göre dinamik derinleşen vis-network tabanlı görsel dosya/klasör haritasını (DOSYA_HARITASI.html) üretir, bakımını yapar ve otomasyona bağlı tutar.
---

# Dosya Haritası Becerisi (`file-map`)

Bu beceri, ders notu içeriklerini modelleyen `graphify-out/` bilgi grafiklerinden ayrı olarak, **hangi genel dosyanın/projenin hangi klasörde olduğunu** gösteren etkileşimli görsel haritayı (`DOSYA_HARITASI.html`) yönetir.

---

## 1. Kritik Dosyalar ve Entegrasyon

- **Üretici Betik:** `<CORE_ROOT>\core\orchestrator\map-generator.ps1` (`-ConfigPath <CONFIG_YAML>`)
- **Görsel Harita Çıktısı:** `<WORKSPACE_ROOT>\DOSYA_HARITASI.html`
- **Otomasyon Bağlantısı:** `<CORE_ROOT>\core\orchestrator\watcher.ps1` içindeki `finally` bloğu, her çalışma sonunda (`NewFileWatch`, `DailyAudit`, `Organize`) `map-generator.ps1` betiğini otomatik çalıştırır.
- **Konfigürasyon Kaynakları:** `workspace.json` içindeki `workspace_name`, `descriptions`, `community_map`, `group_names` ve `skip_names` alanları dinamik olarak okunur.

---

## 2. Etkileşim ve Tasarım Kuralları

1. **Aşamalı Derinleşme (Drill-Down):**
   - İlk açılışta yalnızca çalışma alanı kökü, ana ders/kategori klasörleri ve **1 seviye alt klasörleri** gösterilir.
   - Bir ders veya alt klasör düğümüne tıklandığında grafik dinamik olarak yeniden çizilir; seçilen klasör merkeze gelir ve etrafında alt klasörleri ile tüm dosyaları (türlerine göre renklendirilmiş olarak) görünür.
   - Üstteki **Breadcrumb çubuğu** (`⬅ Üst Klasör` ve yol adımları) ile geri dönülür.
2. **Temiz Görünüm (Arka Plan Çokgeni Yok):**
   - Yarı saydam `convexHull` çokgenleri grafiği kararttığı için kullanılmaz; yalnızca temiz düğümler, eğrisel kenarlar ve sağ panelde küme filtresi kullanılır.
3. **Klasör vs. Dosya Davranışı:**
   - **Klasör düğümü:** Tıklanınca grafiği o klasöre odaklar; tarayıcının ham `file:///` dizin listeleme sayfasını açmaz. Sağ panelde **Yolu Kopyala** ve varsa **Graphify Ders Grafiği** düğmelerini sunar.
   - **Dosya düğümü:** Tıklanınca sağ panelde boyut, tarih, yol ve **Dosyayı Aç** düğmesini gösterir; çift tıklanınca dosyayı açar.

---

## 3. Teknik Tuzaklar ve Doğrulama

- **PowerShell Here-String:** HTML/JS şablonu mutlaka **tek tırnaklı** `@' ... '@` bloğunda tutulmalı ve veriler `.Replace("__PLACEHOLDER__", $json)` ile yerleştirilmelidir. Çift tırnaklı `@" ... "@` bloğu JS içindeki `` ` `` karakterlerini bozabilir.
- **PowerShell Sözlük Anahtarları:** Büyük/küçük harfe duyarsızdır; `StringComparer.OrdinalIgnoreCase` sözlüğü ile güvenli bir şekilde doldurulmalıdır.
- **Canvas Boyutlandırma:** `#stage` için `height: 100vh; min-height: 0;` ve `#graph` için `width: 100%; height: 100%;` verilmelidir.
- **Dinamik Yeniden Çizim:** `nodesDS.clear()` + `nodesDS.add(...)` sonrası `network.stabilize(120)` ardından kısa gecikmeyle `network.fit()` çağrılmalıdır.

### Değişiklik Sonrası Doğrulama
```powershell
powershell -ExecutionPolicy Bypass -File "<CORE_ROOT>\core\orchestrator\map-generator.ps1" -ConfigPath "<CONFIG_YAML>"
```
