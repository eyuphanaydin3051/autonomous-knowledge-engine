# Profil rehberi

Profil, bir alanın bütün bilgisini tutar: hangi klasör izlenir, gelen dosya ne işidir, hangi aşamalardan geçer.

```text
profiles/<ad>/
├── profile.yaml
├── skills/<skill>/SKILL.md    uzun yöntem anlatımları (isteğe bağlı)
└── tools/                     komut aşamalarının betikleri (isteğe bağlı)
```

Profil, repodaki `profiles/` altında ya da çalışma alanındaki `profiles/` altında durabilir. Aynı ad ikisinde de varsa
çalışma alanındaki kullanılır. Git'e girmesini istemediğin profili çalışma alanına koy.

## Üst düzey alanlar

| Alan | Anlamı |
| :-- | :-- |
| `name`, `title` | Kısa ad ve panelde görünen ad |
| `instructions` | Her model aşamasına eklenen genel kurallar (dil, üslup, yasaklar) |
| `job_types` | İş türleri listesi |

## İş türü

| Alan | Anlamı |
| :-- | :-- |
| `id` | Küçük harf, rakam, `-`, `_`. İş başladıktan sonra değiştirme |
| `title` | Panelde görünen ad |
| `watch` | İzlenen klasör, çalışma alanına göre |
| `unit` | `file` (varsayılan): her dosya bir iş. `folder`: her alt klasör bir iş |
| `extensions` | Kabul edilen uzantılar. Boşsa hepsi |
| `pattern` | Dosya adında aranacak düzenli ifade (isteğe bağlı) |
| `output` | Sonuç klasörü. `{job}` zorunlu, `{date}` isteğe bağlı |
| `publish` | Sonuca kopyalanacak dosyalar. Boşsa üretilen her şey |
| `stages` | Sırayla çalışan aşamalar |

Birden çok tür aynı klasörü izleyebilir; **ilk uyan** seçilir, bu yüzden özel olanı üste yaz. Hiçbirine uymayan dosya
panelde "Tür seçilmeli" olarak bekler.

`unit: folder` kullanırken klasörü başka yerde hazırlayıp tamamlanınca taşı. Sonradan içine dosya eklersen yeni iş açılır.

## Aşama

| Alan | Anlamı |
| :-- | :-- |
| `id`, `title` | Kısa ad ve görünen ad |
| `type` | `agent` (varsayılan), `command` veya `manual` |
| `outputs` | Aşama bitince var olması gereken dosyalar (`*` kullanılabilir). Eksikse aşama başarısız sayılır |
| `approval` | `true` ise sen onaylayana kadar durur |
| `timeout_min` | Süre sınırı, varsayılan 30 |
| `requires` | Kurulu olması gereken programlar, ör. `[ffmpeg]` |

**`agent`:** bir model çalışır. `prompt` ve/veya `skill` gerekir. `model`, `config.yaml` içindeki zincirin adıdır
(`strong`, `standard`, `light` ya da senin eklediğin). Model iş klasöründe çalışır; ham materyal `input/` içindedir,
önceki aşamaların dosyaları yanındadır. `permissions: full` komut çalıştırma yetkisi ister.

**`command`:** `command` bir listedir ve kabuk olmadan çalışır. Yer tutucular: `{python}`, `{profile}`, `{work}`,
`{input}`, `{job}`. Çıkış kodu 0 değilse aşama başarısızdır.

**`manual`:** `prompt` sana ne yapacağını anlatır. Dosyaları iş klasörüne koyup onaylarsın; `outputs` eksikse onay
kabul edilmez.

## İyi çalışan bir profil için

- Pahalı veya geri dönüşü zor adımdan hemen önceki aşamaya `approval: true` koy.
- Her aşama tek bir şey üretsin. Reddettiğinde yalnız o parça yeniden yapılır.
- Kesin kuralı olan işi (birleştirme, dönüştürme, sayma) modele değil `command` aşamasına ver.
- `python ake.py --config <config.yaml> check` yanlış yazılmış alanları ve eksik araçları söyler.
