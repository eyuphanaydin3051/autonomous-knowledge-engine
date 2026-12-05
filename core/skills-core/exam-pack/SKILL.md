---
name: exam-pack
description: Mevcut LaTeX konu anlatımlarından sınav çalışma paketi (.tex ve PDF) planlama, kapsam işaretleme ([x]/[ ]), exam-pack.py ile 0-token mekanik birleştirme ve derleme sonrası salt-okunur kapsam denetimi işlemlerini yönetir.
---

# Sınav Paketi Becerisi (`exam-pack`)

Bu beceri, mevcut `.tex` konu anlatımı kaynaklarını bozmadan sınav kapsamına özel birleşik çalışma paketi (`.tex` + `.pdf`) üretmek için **sıfır-token mekanik betik** ile **salt-okunur / plan-odaklı AI adımlarını** kesin sınırlarla ayırır.

---

## 1. 4 Katmanlı Sorumluluk Ayrımı

1. **Katman 1 — Envanter Tarama (`scan`, 0 Token):**
   - `exam-pack.py scan --ders <DERS> --cikti <PLAN_MD> --kok "<WORKSPACE_ROOT>"` komutu dersin mevcut `.tex` kaynaklarını tarar ve tüm `\section` / `\subsection` başlık ağacını `[ ]` işaretli bir `<PLAN_MD>` taslağı olarak üretir.
2. **Katman 2 — Kapsam İşaretleme (Mod A, AI veya Kullanıcı):**
   - `<PLAN_MD>` dosyasındaki `[ ]` kutucukları sınav kapsamına göre `[x]` / `[ ]` olarak işaretlenir, bölüm sırası düzenlenir, bölünemeyen karma başlıkların satır sonuna `<!-- UYARI: ... -->` eklenir ve kaynaklarda bulunmayan konular `## Eksik Konular` başlığı altına yazılır.
3. **Katman 3 — Mekanik Birleştirme (`build`, 0 Token):**
   - `exam-pack.py build --plan <PLAN_MD> --kok "<WORKSPACE_ROOT>"` komutu `<PLAN_MD>` içindeki `[x]` işaretli blokları kaynak `.tex` dosyalarından **karakteri karakterine** keser, preambülü birleştirir, etiket çakışmalarını önlemek için `D1_`, `D2_`, ... (`D<k>_`) öneki ekler, `pdflatex` ile art arda **2 kez** derler ve dosya haritasını günceller.
4. **Katman 4 — Salt-Okunur Denetim (Mod B, AI):**
   - Üretilen `<PAKET>.tex` dosyasının başlık ağacı ve `<PLAN_MD>` dosyası sınav kapsamı belgesiyle karşılaştırılarak denetim raporu üretilir; **hiçbir `.tex` dosyasının metnine veya formülüne dokunulmaz**.

---

## 2. Mod A: Kapsam İşaretleme Kuralları

**Girdiler:** Envanter plan dosyası (`<PLAN_MD>`), sınav kapsam duyurusu / çalışma planı.

1. **Bölüm Sıralama Kuralı:** `## 1. <dosya.tex>`, `## 2. <dosya.tex>`, ... sırası üretilecek PDF'teki `\chapter` sırasını doğrudan belirler.
2. **Kısmi Seçim Kuralı:** Yalnızca kapsamdaki alt başlıklar `[x]` yapılır; kapsam dışı olanlar `[ ]` bırakılır.
3. **Bölünemeyen Karma Başlık Kuralı:** Aynı blok içinde hem kapsam içi hem kapsam dışı alt içerik varsa `[x]` bırakılır ve satır sonuna `<!-- UYARI: ... -->` eklenir.
4. **`## Eksik Konular` Kuralı:** Mevcut `.tex` kaynaklarında bulunmayan konular `## Eksik Konular` altına madde madde yazılır.

> **KESİN YASAK (Mod A):** Mod A sırasında yalnızca `<PLAN_MD>` düzenlenir; kaynak `.tex` dosyalarına dokunmak yasaktır.

---

## 3. Mod B: Derleme Sonrası Salt-Okunur Denetim Kuralları

**Zorunlu Kontrol Listesi:**
1. **Hiyerarşi ve Sıra Eşleşmesi:** `\chapter`, `\section`, `\subsection` sırası `<PLAN_MD>` ile birebir eşleşiyor mu?
2. **Sızıntı Testi:** `[ ]` bırakılan başlıklar `<PAKET>.tex` içine sızmış mı?
3. **Karma Başlık Uyarı Kutuları:** `<!-- UYARI: ... -->` için `tcolorbox` kutuları basılmış mı?
4. **Çapraz Referans Bütünlüğü:** `D<k>_` öneki sonrası kopuk `\ref` / `\eqref` kalmış mı?
5. **Eksik Konuların Vurgulanması:** `## Eksik Konular` maddeleri denetim raporunda açıkça vurgulanmış mı?

---

## 4. Komut Referansı

```powershell
# Adım 1 — Envanter Tarama (0 Token)
python "<CORE_ROOT>\core\orchestrator\exam-pack.py" scan --ders "<DERS>" --cikti "<PLAN_MD>" --kok "<WORKSPACE_ROOT>"

# Adım 3 — Mekanik Birleştirme ve Derleme (0 Token)
python "<CORE_ROOT>\core\orchestrator\exam-pack.py" build --plan "<PLAN_MD>" --kok "<WORKSPACE_ROOT>" --config "<CONFIG_YAML>"
```
