---
name: latex-formatter
description: Tamamlanmış konu anlatımı veya soru çözümlerini pdflatex uyumlu tam belge (.tex) haline getirir ve yerel derleyici ile PDF üretir.
---

# LaTeX Biçimlendirici & Yerel Derleme Kuralları (`latex-formatter`)

1. **Ön Koşul Kilidi:** İlgili `.md` dosyasının sonunda `<!-- TAMAMLANDI -->` etiketi yoksa **KESİNLİKLE `.tex` dosyası oluşturma ve derleme başlatma**.
2. **pdflatex Uyumluluğu ve Tam Sans-Serif Zorunluluğu:** Tüm `.tex` dosyalarını **pdflatex** motoruna tam uyumlu yaz: `\usepackage[utf8]{inputenc}`, `\usepackage[T1]{fontenc}`, `\usepackage[turkish,shorthands=off]{babel}`, `\usepackage{lmodern}`, `amsmath`, `amssymb`, `booktabs`, `geometry`, `hyperref`. (`\usepackage{lmodern}` eklemek, Type 3 bitmap fontlara düşmeyi önler; `\usepackage{hyperref}` ise tıklanabilir içindekiler ve PDF yer imleri için zorunludur ve diğer paketlerden sonra yüklenmelidir.)
   - **Tam Sans-Serif (`\sfdefault` + `\sffamily`) Zorunluluğu:** Yalnızca `\begin{document}` sonrasında `\sffamily` yazmak tek başına yeterli değildir; başlıkların, tablo/şekil `caption`larının ve TikZ etiketlerinin de sans-serif olması için preambüle **mutlaka `\renewcommand{\familydefault}{\sfdefault}`** ekle ve `\begin{document}` sonrasında da `\sffamily` kullan.
3. **Kaçış Karakterleri:** Türkçe karakterleri ve özel sembolleri (`%`, `_`, `&`, `#`) doğru kaçır (`\%`, `\_`, `\&`, `\#`).
4. **Tam Belge Üretimi, İçindekiler ve Sayfa Numarası Kuralı:**
   - Tamamlanmış `.md` dosyasındaki tüm anlatımı veya çözümleri hiçbir adımı özetlemeden eksiksiz **Tam Belge (`\documentclass{article}` ... `\end{document}`)** olarak ilgili dersin `03_LaTeX_Kaynaklari/<DOSYA_ADI>.tex` yoluna kaydet.
   - `.md` dosyasındaki `Ana Başlık Haritası` listesini `.tex` gövdesine ikinci kez bölüm olarak yazma; bunun yerine `\maketitle` sonrasında yalnızca `\tableofcontents` ve `\newpage` kullan.
   - **Ödev Çözümlerinde Sayfa Numarasız Düzen (Kopyala-Yapıştır Uyumlu):** Ödev çözümlerinde (`02_Odev_Cozumleri` kaynaklı belgelerde) `\maketitle` sayfasında `\thispagestyle{empty}`, `\tableofcontents` sayfasında `\thispagestyle{empty}` ve devamında belge boyunca **`\pagestyle{empty}`** kullan. Böylece çok sayfalı kodlar PDF'ten kopyalandığında araya sayfa numarası karışmaz.
   - Düzyazıdaki normal teknik terimleri `\texttt{...}` içine alarak daktilo fontuna boğma; `\texttt{...}` yalnızca gerçek kod/fonksiyon/dosya adları için kullanılmalıdır.
5. **Yerel Derleme ve Hata Ayıklama:** `\tableofcontents` ve çapraz referansların (`\ref`) tam oturması için `pdflatex` komutunu **art arda 2 kez** çalıştır:
   `pdflatex -interaction=nonstopmode -output-directory="<DERS_KLASORU>/03_LaTeX_Kaynaklari" "<DERS_KLASORU>/03_LaTeX_Kaynaklari/<DOSYA_ADI>.tex"` (2 kez).
6. Derleme hatası oluşursa `.log` dosyasını oku, `.tex` kodunu düzelt ve hatasız `.pdf` oluşana kadar yeniden derle. Başarılı derleme sonrası `.aux`, `.log`, `.out`, `.toc` geçici dosyalarını sil.
7. **Diyagram Üretimi, FIG-ID Etiketi ve Çakışma Kontrolü (Zorunlu):** Kaynakta veya `.md` dosyasında şekil, blok diyagramı, serbest cisim diyagramı, devre/sistem şeması, çevrim veya `[DİYAGRAM: ...]` geçen **her yeri** mutlaka `tikz` / `pgfplots` ile görsel olarak çiz — asla yalnızca `*(Şekil X: ... gösterir)*` metniyle bırakma. Her `figure` / `figure*` veya `\begin{tikzpicture}` bloğunun hemen üstüne hedefli görsel onarım motorunun 0-tokenla eşleyebilmesi için mutlaka **`% [FIG-ID: <benzersiz_kisa_kimlik> | BASLIK: <kisa_aciklama>]`** yorum işaretini ekle (ör. `% [FIG-ID: fig_blok_1 | BASLIK: Kapali Cevrim Kontrol Semasi]`). Yazı ve okların üst üste binmesini önlemek için düğüm mesafelerini geniş tut (`node distance >= 2.2cm`), etiket konumlarını açıkça ayır (`above`, `below`, `left`, `right`) ve geniş şekilleri `\resizebox{\linewidth}{!}{...}` ile sayfa genişliğine sığdır. Derleme sonrası `.log` dosyasında `Overfull \hbox` / taşma uyarısı varsa koordinatları düzeltip yeniden derle.
8. **Doğrulama ve Düzeltme Notlarının PDF'e Aktarımı (Yalnızca Konu Anlatımları):** `01_Konu_Anlatimlari` kaynaklı el yazısı/öğrenci ders notu belgelerindeki tüm `Doğrulama Notu` ve düzeltmeler `.tex`/`.pdf` belgesinde de korunmalı ve ilgili yerde belirgin bir çerçeveli kutu (`\begin{center}\fbox{\begin{minipage}{0.94\linewidth}\textbf{Doğrulama / Düzeltme Notu:} ...\end{minipage}}\end{center}`) içinde gösterilmelidir; ayrıca belgenin sonunda kısa bir **Doğrulama ve Düzeltme Özeti** maddesi yer almalıdır. **Ödev çözümlerinde (`02_Odev_Cozumleri`) bu kutu ve meta-uyarı blokları kesinlikle kullanılmaz.**
9. **MATLAB / Harici Figürler ve Kod Blok Standardı (Zorunlu):**
   - `.md` dosyasında veya ilgili `02_Odev_Cozumleri/<DOSYA_ADI>/grafikler/` klasöründe sayısal araçlarla üretilmiş `.png`/`.pdf` figürleri varsa bunları **TikZ ile baştan çizmeye çalışma**. `\usepackage{graphicx}` ve `\usepackage{float}` paketlerini ekleyip her figürü `\begin{figure}[H]\centering\includegraphics[width=0.95\linewidth]{<WORKSPACE_ROOT>/<DERS>/02_Odev_Cozumleri/<DOSYA_ADI>/grafikler/<dosya>.png}\caption{...}\label{fig:...}\end{figure}` biçiminde (ileri eğik çizgi `/` ile tam yol vererek) PDF'e eksiksiz göm.
   - `.md` dosyasında tam MATLAB kodu veya `matlab/*.m` dosyaları varsa şu paket ve `\lstset` ayarlarını kullan:
     ```latex
     \usepackage{xcolor}
     \usepackage{listings}
     \usepackage{matlab-prettifier}
     \usepackage{upquote}
     \lstset{
         style=Matlab-editor,
         basicstyle=\ttfamily\footnotesize,
         upquote=true,
         columns=fullflexible,
         numbers=none,
         frame=none,
         keepspaces=true,
         showstringspaces=false,
         breaklines=true
     }
     ```
   - **Yasaklar:** Kod bloklarında `frame=single` çerçeve kutusu ve `numbers=left` satır numarası **kesinlikle kullanma**; ödev çözümlerinde sayfa numarası (`\pagestyle{empty}`) **olmamalıdır**.
   - Tüm kodu **kısaltmadan** ve saf ASCII yorumlarla ekle.
10. **Şekil/Tablo Yerleşimi ve Cümle Bütünlüğü Kuralı:**
    - Tek sütunlu `figure` ve `table` bloklarında `\usepackage{float}` ile **`[H]`** kullan ve float bloğunu **yalnızca tam paragraf aralarına** yerleştir; `[h]` veya `[htbp]` kullanma.
    - İki sütunlu tam genişlikteki `figure*` ve `table*` bloklarında yalnızca **`[t]` veya `[b]`** kullan; yarım cümle veya yetim alt başlık kalmaması için gerekirse `\newpage` ekle.
    - Derleme sonrası PDF'in sayfalarını görsel olarak kontrol ederek cümlelerin şekil/tablolarla bölünmediğini doğrula.
