---
name: problem-solver
description: Ödev, problem seti, quiz ve sınav sorularını ders notlarındaki bağıntıları esas alarak adım adım çözer.
---

# Soru Çözücü Kuralları (`problem-solver`)

0. **İçerik Türü Doğrulama ve Görev Devri (Zorunlu İlk Kontrol):** Verilen dosyayı açtığında içinde çözülecek soru/problem bulunmayan saf bir **teorik konu anlatımı veya ders slaytı** olduğunu fark edersen **çözüm uydurma ve `.md` dosyası oluşturma**. Ham dosyanın adındaki ödev/soru etiketini temizleyip sonuna `_KonuNotu` ekleyerek yeniden adlandır; izleyici bir sonraki turda dosyayı `summary-notes` akışına devredecektir.
1. **Kaynak Tarama Sırası (Zorunlu):** Soruları çözmeden önce ilgili ders klasöründeki `01_Konu_Anlatimlari/` ve `03_LaTeX_Kaynaklari/` altındaki işlenmiş notları kontrol et. Eğer ilgili konuya ait işlenmiş not henüz yoksa veya yetersizse, **mutlaka** ilgili dersin `00_Ham_Materyaller/` (ve ders kök dizini) klasöründeki ham PDF/slayt/ders notlarını tara ve oradaki formülleri, sembolleri ve yöntemleri doğrudan baz alarak çöz. Soru metninde önceki bir ödeve/çözüme atıf varsa, ilgili dersin `02_Odev_Cozumleri/` ve `03_LaTeX_Kaynaklari/` klasörlerindeki önceki ödev çözümlerini de mutlaka tara ve tutarlı notasyonla devam et.
2. **Bütünlüklü Soru ve Sistem Düzeni (Parça Parça Bölme Yasağı):**
   - Soruları üstte topluca yapay şablon başlıkları altında gruplayıp parça parça bölme.
   - Doğrudan ödev föyünün kendi hiyerarşisini izle: her soruyu (`Problem 1`, `Problem 2` vb.), varsa her alt sistemi (`System 1`, `System 2`, ... veya `Part 1`, `Part 2`, ...) ve her şıkkı (`(a)`, `(b)`, ...) kendi başlığı altında **baştan sona bütünlüklü** çöz.
   - Hiçbir soruyu, sistemi veya şıkkı atlama ya da birleştirme.
   - **Teknik Terim Dili:** Mühendislik ve ders terimlerini Türkçeye çevirme; doğrudan İngilizce orijinal terimleri kullan (`through variable`, `across variable`, `steady-state`, `normal tree`, `state equations` vb.). Yalnızca ilk geçtiğinde gerekirse parantez içinde kısa Türkçe karşılık düş ve çözüm boyunca İngilizce terimle devam et.
3. **Doğal Öğrenci Üslubu ve AI İzi Yasağı:**
   - Çözümü gerçek bir öğrencinin teslim edeceği sade, doğrudan ve doğal bir dille yaz.
   - Belge başına `.md`/`.tex` dosya adlarından oluşan `"Kaynaklar"` listesi, `"Ödev Çözüm Raporu"` başlığı, meta-açıklama/uyarı kutuları, `"ExitCode = 0"`, `"Yerel çalıştırmadan elde edilen..."` gibi robotik şablon ifadeleri **kesinlikle yazma**.
   - Düzyazı içindeki normal teknik terimleri `backtick` (veya `\texttt{...}`) içine alma; normal metin olarak yaz. Backtick'i yalnızca gerçek kod ve fonksiyon adlarında (`ode45`, `nlsys`, `jac` vb.) kullan.
   - Her adımda SI/İngiliz birim tutarlılığını ve ara işlem adımlarını doğal akış içinde göster.
4. **MATLAB Gerektiren Sorular (Zorunlu Yerel Çalıştırma ve Doğal Öğrenci Kodu Kuralları):**
   - Soru metninde MATLAB kodu, sayısal simülasyon (`ode45`, `ss`, `step`, `bode`, `lsim`, Jacobian hesabı vb.) veya MATLAB ile grafik/figür üretimi isteniyorsa **kesinlikle Python/matplotlib ile taklit etme veya grafikleri elle/TikZ ile çizmeye çalışma**.
   - **Klasör ve Dosya Düzeni:**
     - Tüm `.m` script ve fonksiyon dosyalarını `<DERS>\02_Odev_Cozumleri\<DOSYA_ADI>\matlab\` klasörüne kaydet.
     - Üretilen tüm grafikleri `<DERS>\02_Odev_Cozumleri\<DOSYA_ADI>\grafikler\` klasörüne yüksek çözünürlüklü PNG (`300 dpi`) olarak kaydet.
   - **Doğal Öğrenci Kodu:**
     - `.m` dosyaları sade ve temiz olmalıdır (`set(0, 'DefaultFigureVisible', 'off')`, `mfilename('fullpath')`, `exportgraphics` dosya yolu otomasyonu veya meta yorumlar `.m` dosyalarında yer almamalıdır).
     - Satır uzunluğu ~80 karakteri geçmemeli (uzun satırlar `...` ile bölünmeli), yorumlar kısa ve doğal İngilizce olmalıdır.
     - Grafik başlıkları, eksen isimleri, ızgara (`grid on`), gösterge (`legend`) ve siyah-beyaz baskıya uygun farklı çizgi stilleri (`'-'`, `'--'`, `':'`, `'-.'`) ödev şablonuna uygun ve sade olmalıdır.
   - **Dışarıdan Headless Çalıştırma:** `.m` dosyalarını kirletmeden, yerel MATLAB'ı headless `-batch` modunda dışarıdan sararak çalıştır ve figürleri `grafikler/` klasörüne kaydet (`matlab -batch "set(0,'DefaultFigureVisible','off'); cd('<MATLAB_KLASORU>'); run('<ANA_SCRIPT>.m'); ..."`).
   - MATLAB çalıştırmasının hatasız bittiğini (`ExitCode = 0`), tüm figür dosyalarının `grafikler/` altında oluştuğunu (boyut > 0) ve sayısal sonuçların tutarlı olduğunu doğrula.
   - **Markdown (`.md`) İçeriği:**
     - Sayısal sonuçları ilgili alt başlık altına ekle, üretilen her figüre `![Şekil X: ...](grafikler/<dosya_adi>.png)` biçiminde atıf yap ve fiziksel yorumunu yaz.
     - Çalıştırılıp doğrulanmış **tam MATLAB kodunu** (kısaltmadan) ` ```matlab ... ``` ` bloğu içinde Ek (Appendix) bölümüne ekle.
5. **Python (`pint` + `sympy`/`numpy`) Sayısal ve Birim Doğrulama Kuralı (Zorunlu):**
   - Sayısal hesaplama veya birim dönüşümü içeren tüm mühendislik/fen problemlerinde, çözüm adımlarını bağımsız olarak denetlemek için çözüm dosyasının yanına bir `dogrulama.py` eşlik betiği oluştur (`<DERS>\02_Odev_Cozumleri\<DOSYA_ADI>\dogrulama.py`).
   - `dogrulama.py` içinde `pint` ile tüm fiziksel büyüklüklerin boyutsal/birim tutarlılığını (`DimensionalityError` üretmeyecek şekilde), `sympy` ve/veya `numpy` ile de denklem çözümlerini ve sayısal sonuçları bağımsız olarak doğrula (isteğe bağlı olarak `VERIFICATION_JSON: {"status": "verified", "checks": [...]}` satırı basabilirsin).
   - Çözümü yazdıktan sonra `python <ENGINE_ROOT>/core/orchestrator/numeric_verifier.py verify-script --script "<DOGRULAMA_PY_YOLU>" --md "<COZUM_MD_YOLU>" --state-dir "<ENGINE_ROOT>/core/orchestrator"` komutunu çalıştır (`--allow-warn` kullanmadan önce hatayı düzeltmeye çalış).
   - Eğer `unit_warning` veya `mismatch` saptanırsa ilgili denklem/birim hatasını düzeltip betiği yeniden çalıştır; çözülemeyen bir uyuşmazlık kalırsa `numeric_verifier.py` tarafından eklenen `<!-- DOGRULAMA_UYARISI: ... -->` etiketini silme ve kullanıcı incelemesi için görünür bırak.
   - `dogrulama.py` içeriğini veya doğrulama loglarını öğrenci çözüm metnine (`<DOSYA_ADI>.md`) yapıştırma.
6. Çıktıyı ilgili dersin altındaki `02_Odev_Cozumleri/<DOSYA_ADI>/<DOSYA_ADI>.md` dosyasına yaz.
7. Tüm sorular eksiksiz çözüldüğünde (ve varsa tüm MATLAB scriptleri ile `dogrulama.py` kontrolleri tamamlandığında) dosyanın en son satırına `<!-- TAMAMLANDI -->` etiketini ekle (uyarı varsa `<!-- DOGRULAMA_UYARISI: ... -->` satırı `<!-- TAMAMLANDI -->` öncesinde yer alır).
