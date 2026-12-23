# Ajan kuralları

Bu dosya, repoda çalışan her yapay zekâ ajanı içindir (Claude Code, `agy`, Codex, Telegram botunun açtığı oturumlar).

## Neredesin

- Burası **herkese açık motor reposu**, dal: `ders-sistemi` (ders otomasyonunun tamamı).
- Kullanıcının dosyaları başka bir klasördedir: `config.yaml` içindeki `workspace_root`. O klasör bu reponun parçası
  değildir ve GitHub'a gitmez.

## Görev hangisine ait

| İstek | Çalışacağın yer |
| :-- | :-- |
| Bu sistemi kullanıcının bilgisayarına kurma | önce [YAPAY_ZEKA_KURULUM.md](YAPAY_ZEKA_KURULUM.md) dosyasını oku; sormadan kurma |
| Ödev çöz, not yaz, PDF üret, ders dosyası düzenle | çalışma alanı; bu repoda hiçbir dosyayı değiştirme |
| Kişisel ayar, model, ders listesi, beceri uyarlaması | çalışma alanındaki `config.yaml`, `workspace.json`, `.agent/skills/` |
| Motorun kendisinde hata veya yeni özellik | bu repo |

Emin değilsen değiştirmeden önce sor.

## Yapma

- Çalışma alanından dosya, metin, isim, kurum, ders kodu veya yerel yol kopyalama. Örnek gerekiyorsa uydur.
- Kullanıcı açıkça istemeden `git commit`, `git push`, dal değiştirme veya birleştirme yapma. Push herkese yayımlamaktır.
- `main` ile `ders-sistemi` dallarını birleştirme.
- `git add -f`, `--no-verify` veya `.gitignore` / gizlilik taraması kuralını gevşetme yoluna gitme.
- İstenmeyen dosya bırakma: plan, özet, rapor, yedek (`*_old`, `*_v2`), geçici betik. Bunlar repoya girmez.
- İstenen değişikliğin dışına çıkma; ilgisiz dosyaları yeniden biçimlendirme, yeniden adlandırma veya taşıma.
- Canlı çalışan kopyada dal değiştirme ve test çalıştırma: zamanlanmış görevler bu klasördeki dosyaları kullanır. Ayrı bir klon veya `git worktree` aç.

## Bitirmeden önce

1. `python -m unittest discover -s core/integrations/telegram/tests`
2. `python scripts/privacy-scan.py --all`
3. `git status --short`: yalnız istenen dosyalar değişmiş olmalı.
