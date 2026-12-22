---
name: summary-notes
description: Ders notu, slayt veya teorik dokümanlardan kaynağa sadık kalarak ana başlık haritası ve 4 katmanlı adım adım konu anlatımı üretir.
---

# Konu Anlatımı Kuralları (`summary-notes`)

0. **İçerik Türü Doğrulama ve Görev Devri (Zorunlu İlk Kontrol):** Belgeyi okumaya başladığında dosyanın aslında bir **ödev, soru seti, problem seti, quiz, sınav veya proje tanımı** olduğunu fark edersen **KESİNLİKLE konu anlatımı / `.tex` / `.pdf` üretme**. Bunun yerine `00_Ham_Materyaller\Islenmeyi_Bekleyenler\` içindeki o ham dosyanın adının sonuna `_Odev` (proje tanımıysa `_ProbDefn`) ekleyerek yeniden adlandır; izleyici bir sonraki turda bu dosyayı otomatik olarak ödev/proje akışına devredecektir.
1. Verilen PDF, slayt veya ders notu kaynağındaki hiçbir formülü, tanımı, varsayımı veya alt başlığı atlama; dışarıdan kaynağa aykırı bilgi ekleme.
2. **Öğrenci Ders Notlarında Çapraz Kaynak Doğrulaması (`ders 1`, `notes`, `not` vb.):** Dosya adında veya içeriğinde kişisel ders tutanağı / el yazısı notu olduğu anlaşılıyorsa ve bir formülde, katsayıda, işaretlerde (`+`/`-`), birimde veya terimde **yazım hatası / çelişki şüphesi** varsa yanlış ifadeyi körlemesine tekrar etme. Aynı dersin `01_Konu_Anlatimlari/` ve `00_Ham_Materyaller/` (`Islenenler/` ve `Islenmeyi_Bekleyenler/`) altındaki resmi kitap/slayt kaynaklarına bakarak doğrula; çelişki bulursan doğru bağıntıyı yazıp altına kısa bir `> **Doğrulama Notu:**` (notlardaki ifade vs. resmi kaynak) ekle.
3. İlk bölümde belgenin tümünü kapsayan **Ana Başlık Haritası** çıkar.
4. **Zorunlu 4 Katmanlı Konu Şablonu & Teknik Terim Dili:** Her ana konuyu/bölümü düz paragraf halinde değil, mutlaka şu **4 sabit alt başlıkla** kurgula:
   - **`1. Konunun Özü`:** Konunun temel amacını ve fiziksel/teorik mantığını 2–3 cümlede net özetle.
   - **`2. Kavramlar ve Terimler`:** Bölümdeki tüm kavramları madde madde tanımla. **Teknik Terim Dili (Zorunlu):** Açıklama dili Türkçe olsa bile tüm mühendislik/teknik terimleri **İngilizce orijinal adıyla** yaz (`through variable`, `across variable`, `steady-state`, `state-space`, `eigenvalue` vb.). Yalnızca ilk geçtiğinde gerekirse parantez içinde kısa Türkçe karşılık verebilirsin ve **belgenin devamında her zaman yalnızca İngilizce terimle devam et**.
   - **`3. Detaylı Anlatım`:** Kavramların anlamını, fiziksel sezgilerini ve çalışma mantığını adım adım, sade ve analojilerle açıkla.
   - **`4. Formüller ve Modeller`:** Tüm denklemleri ve sayısal/analitik örnekleri ver. Her formül bloğunun hemen altında mutlaka şu iki alt parçayı yaz:
     - **`Değişkenler:`** Formüldeki her sembolün tanımı ve **birimi** (`N`, `m`, `Pa/s`, `W/m^2` vb.).
     - **`Fiziksel Sezgi:`** Denklemin fiziksel anlamı, terimlerin işareti/yönü ve sınır durumları.
5. **Diyagram Zorunluluğu:** Kaynakta şekil, blok diyagramı, devre/sistem şeması veya grafik geçen hiçbir yeri yalnızca `*(Şekil X: ... gösterir)*` metniyle geçiştirme. `latex-formatter` tarafından doğrudan `tikz`/`pgfplots` ile çizilebilmesi için tüm düğüm adlarını, ok yönlerini, etiketleri ve eksenleri açıkça `[DİYAGRAM: ...]` bloğuyla tanımla.
6. Uzun belgelerde içeriği özetleyip sıkıştırma; her ana başlığı yukarıdaki 4 katmanlı şablonla eksiksiz tamamla.
7. Çıktıyı ilgili dersin altındaki `01_Konu_Anlatimlari/<DOSYA_ADI>.md` dosyasına yaz.
8. Tüm başlıklar tamamen bittiğinde dosyanın en son satırına `<!-- TAMAMLANDI -->` etiketini ekle.
