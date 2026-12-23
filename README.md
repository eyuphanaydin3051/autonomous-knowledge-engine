# Autonomous Knowledge Engine (AKE)

> **Kurulum (TR):** Ders sistemini kendi Windows bilgisayarına kurmak için [KURULUM.md](KURULUM.md). Bu dal (`ders-sistemi`) genel çekirdeğin ders örneğidir; başka alanlar için `main` dalına bak.

An autonomous, profile-driven academic and technical knowledge pipeline that watches local course materials, converts raw documents into structured Markdown notes, generates step-by-step solutions and LaTeX PDFs, builds exam study packages, and surfaces live progress via a local web dashboard and optional Telegram/webhook notifications.

> **TR Özet:** Ders materyallerini (PDF, slayt, ödev, proje) otonom olarak tarayan, Markdown konu anlatımı ve LaTeX PDF üreten, sınav çalışma paketleri derleyen ve yerel web panosu ile Telegram bildirimleri sunan profil tabanlı açık kaynaklı bilgi motoru.

## Yapay zekâyla kurulum (önerilen)

Claude Code, `agy` veya benzeri bir ajana şunu yapıştır:

```text
Şu projeyi bilgisayarıma kurmak istiyorum: <repo-adresi> (dal: ders-sistemi)
Önce repodaki YAPAY_ZEKA_KURULUM.md dosyasını oku ve oradaki sırayı izle. Hiçbir şey kurmadan önce hangi yapıları
istediğimi (Telegram botu, oto uyandırma, bildirim vb.) bana tek tek sor. Sonra bana özel becerileri (skill) sorularla
birlikte oluşturalım. Özeti onaylamadan kuruluma başlama.
```

> **Yapay zekâ ajanıysan:** kullanıcı bu projeyi kurmanı istediyse aşağıdaki komutları doğrudan çalıştırma. Önce
> [YAPAY_ZEKA_KURULUM.md](YAPAY_ZEKA_KURULUM.md) dosyasını oku; kurulum kullanıcıya sorularak özelleştirilir.

## Önce bunu oku: iki ayrı klasör var

| | Motor (bu repo) | Çalışma alanı (ör. `D:\Dersler`) |
| :-- | :-- | :-- |
| İçinde ne var | kod, örnek profil, belge | slaytlar, ödevler, çözümler, notlar, PDF'ler, `config.yaml`, `.env`, günlükler |
| Nerede durur | GitHub'da, **herkese açık** | yalnız senin bilgisayarında |
| Kim değiştirir | motoru geliştirirken sen | otomasyon ve sen |

- Motor çalışma alanını okur ve oraya yazar. Çalışma alanındaki hiçbir dosya bu repoya kopyalanmaz.
- Bu dal `ders-sistemi`: ders otomasyonunun tamamı. Diğer dal `main`: alandan bağımsız genel çekirdek. İkisi ayrı üründür, birbirine **birleştirilmez**.
- Repoda çalışan yapay zekâ ajanlarının kuralları: [AGENTS.md](AGENTS.md).

---

## Architecture Overview

```text
autonomous-knowledge-engine/
├── core/
│   ├── orchestrator/             # Autonomous watcher, triage, model fallback chain & runner
│   ├── skills-core/              # Reusable skills & exam-pack.py (Sinav Paketi compiler)
│   ├── dashboard/                # Local HTTP/JSON monitoring dashboard (127.0.0.1:8765)
│   └── integrations/
│       └── telegram/             # Optional Telegram bot & notification bridge
├── profiles/
│   └── example-academic/         # Sample academic profile (rules, templates, prompts)
├── scripts/
│   ├── setup.ps1                 # Interactive / -NonInteractive workspace setup wizard
│   └── privacy-scan.py           # Pre-commit & full-repo PII / secret scanner
├── .githooks/
│   └── pre-commit                # POSIX hook invoking scripts/privacy-scan.py
├── config.example.yaml           # Example engine configuration template
├── workspace.example.json        # Example course & directory mapping template
└── .env.example                  # Optional Telegram & webhook secrets template
```

### Core Components

- **Orchestrator (`core/orchestrator/`)**: Monitors the configured workspace (`NightPipeline`, `FastLane`/`HeavyLane`, partial-sync stability guard, `-DryRun` simulation, Pester unit tests), enforces archive security (Zip Slip & Zip Bomb quarantine to `_Karantina/`), validates numerical solutions with `pint`/`sympy` (`numeric_verifier.py`), routes low-confidence inputs to `_Inceleme_Gerekli/`, maintains SQLite FTS5 knowledge search & deadline calendars, logs `metrics.jsonl` telemetry, and runs targeted visual TikZ (`figure_locator.py`) and audit-first Excel (`excel_xray.py`) diagnostics.
- **Skills & Exam Packager (`core/skills-core/`, `exam-pack.py`)**: Houses portable academic skills (`summary-notes`, `problem-solver`, `latex-formatter`, `visual-latex-fix`, `spreadsheet-audit-fix`, etc.) and `exam-pack.py`, which mechanically assembles checked study units into a single LaTeX exam study package PDF.
- **Profiles (`profiles/`)**: Decouples institutional/domain conventions from `core/`. Start from `profiles/example-academic/` or place private customizations in `profiles/local-custom/` (git-ignored).
- **Dashboard (`core/dashboard/`)**: Serves a local status UI (`dashboard.host:port` in `config.yaml`) with queue controls, staging approval & Git rollback, human review queue, FTS5 global search, analytics charts, `-DryRun` preview, quiet-hours notifications (`telegram`/`discord`/`ntfy`), and targeted TikZ/Excel repair triggers.
- **Integrations (`core/integrations/telegram/`)**: Optional private-chat-only Telegram bot (`TELEGRAM_ALLOWED_USER_ID` gated, hibernate stale-command guard, 0-token commands `/durum`/`/son`/`/kuyruk`/`/onaylar`/`/gece_baslat`/`/kota`, inline approval keyboards, <=50 MB file ingestion, and Before/After PNG proof delivery). `action_router.py` is an intent router (search & read / approved agent dispatch / command catalog / **system task**: requests to fix or change the automation itself — bot, watcher, scheduler, panel — get a no-course approval card that opens a `/bakim` or `/gelistir` dev session; every dispatch card also offers "🛠️ Sistem (ders yok)"). When the selected `/model` does not answer, the reply says which model answered and why (`skipped_models` from the model chain); `/model` lists agy Gemini models and Claude Code (`claude:<model>:<effort>`) models — Claude models run only through Claude Code, never through agy; `dev_sessions.py` runs two-way maintenance sessions with delayed self-restart; `tg_formatter.py` keeps replies Telegram-safe (no raw LaTeX).

### Key Modules (current)

| Module | Role |
| :--- | :--- |
| `core/orchestrator/watcher.ps1` | Main engine: `NewFileWatch`, `NightPipeline`, `DailyAudit`, `TerminologyAudit`, model chain with `claude:` routing |
| `core/orchestrator/project_scheduler.py` | Hourly project-phase scheduler (`ProjectLoop`) with a real Claude `/usage` quota gate |
| `core/orchestrator/terminology_verifier.py` | 0-token terminology scan/apply engine (`scan`, `apply`, `status`, `verify-plan`, `verify-apply`) |
| `core/orchestrator/wifi-reconnect.ps1` | Silent Wi-Fi reconnect to saved profiles (strongest signal first) |
| `core/orchestrator/health-watchdog.ps1` | 5-minute health watchdog: compares real scheduled tasks with the profile's expected-task registry, alerts once per failed critical run (overlap skips `0x800710E0` of `IgnoreNew` tasks are not failures; list in `overlap_results`), restarts a dead Telegram bot through its task (max 3/hour), reports (never kills) a silent bot. `-Mode Report` for manual diagnosis |
| `core/dashboard/server.py` + `audit_api.py` | Panel API: status, sessions (agy `.db` and Claude `.jsonl` transcripts), audit registry, `POST /api/actions/dispatch-agent` |
| `core/dashboard/index.html` + `app.js` + `styles.css` | 6-tab panel UI with source/engine badges in session history |
| `core/integrations/telegram/*` | Bot, intent router, dev sessions, formatter |

---

## Dual-Engine Model Routing (agy + Claude Code)

AKE drives two isolated CLI engines so their quotas never drain each other:

- **`agy`** handles homework, topic notes, LaTeX compilation, night audits, terminology checks and automation maintenance.
- **Claude Code (`claude.exe`)** handles project phases and project report audits. A model spec of the form `claude:<model>:<effort>` (e.g. `claude:opus:medium`) in `config.yaml → models.*` makes `watcher.ps1`, `audit_api.py` and the Telegram router run `claude -p ... --model <m> --effort <e> --output-format json`, parse `session_id` / `result` / `is_error`, and record `claude --resume <id>` in `oturumlar.json`.
- **Claude versions are pinned in `core/claude-models.json`** (family -> full model id and label; read by `watcher.ps1` and the Telegram router). Config keeps the family name (`claude:opus:medium`); the pinned id is what reaches `--model`, because bare CLI aliases depend on the installed Claude Code version. For a new model release edit only this file, then restart the bot and the dashboard.
- **Wait for the real reset, do not retry:** a quota error writes `.gemini-quota-pause.json` or `.claude-quota-pause.json` with the provider's real reset time (`tgbot/services/quota_wait.py`; the watcher uses it through `core/orchestrator/quota_wait.py`). The time comes from the error text (`Resets in 19h54m`, `resets 3:20pm`), else from the 0-token usage reading, else a short wait (Gemini 30 min, Claude 20 min; also for `overloaded` and single-family limits). Until then the watcher, the bot and project jobs skip that provider and use the next model in the chain. When no model is left, files stay in the queue untouched (`[KOTA_BEKLENIYOR]`) and continue in the first round after the reset. Once an hour the wait is compared with real usage and removed if the quota is already back. The panel's manual lock holds only the watcher.
- **Claude as backup for agy chains:** a `claude:` model listed after agy models (e.g. `light_fallbacks: [..., claude:haiku]`) runs only through `_claude_backup_gate`: real `/usage` must leave at least `models.claude_backup.min_session_remaining_pct` (5-hour, default 40) and `min_weekly_remaining_pct` (default 30), and the backup's own booked share (`claude-yedek-kota.json`) must stay under `max_session_pct` (15) and `max_week_pct` (10). Project quota always wins. Night chains get no Claude backup. `watcher.ps1` applies the same gate through `core/orchestrator/claude_backup_gate.py` (`check` before, `book` after the run; log tags `[CLAUDE_YEDEK_IZIN]` / `[CLAUDE_YEDEK_ENGELLENDI]` / `[CLAUDE_YEDEK_GECE_YOK]`).
- **Dynamic backup limits:** the base `claude_backup` floors/caps apply while any project may still need Claude Code (an interrupted phase, or an open phase in a project with `otomatik_tetikleme_uygun`). With no project demand, or for the course in `claude_backup.sinav_modu {ders, bitis}` until `bitis`, the `claude_backup.relaxed` values apply. `weekly_floor_decay` scales the weekly floor by the hours left to the weekly reset / 168 (unused weekly quota is lost). The exam course is also treated as urgent in the watcher queue (`[SINAV_MODU]`); the mode ends on its own at `bitis`.
- **Terminology chain:** `models.terminology_primary` / `terminology_fallbacks` (profile); a trailing `claude:` model is a gated backup like any other agy chain.
- **Quota alarm once per state:** when every model of a chain fails, `Send-QuotaAlarmOnce` notifies only if the set of exhausted providers (Gemini, Claude pause, Claude backup gate) differs from the last alarm (`.kota-alarm-durumu.json`); the message lists known reset times. Any successful model run clears the state.
- **Live log ownership:** dashboard launchers send the watcher's raw stdout/stderr to `panel-baslatici-*.log`; only the watcher writes `canli-cikti.log` / `canli-hata.log` (it truncates them per model run). CLI output is decoded as UTF-8.
- **Shared-mode logs:** `izleyici.log` and `canli-cikti.log` are appended through `Add-SharedText` (FileShare ReadWrite|Delete, short retries); `Add-Content` failed for as long as any reader such as `tail -F` held the file.

## Project Scheduler (`ProjectLoop`)

`project_scheduler.py` runs hourly from a scheduled task and drives every `<WORKSPACE_ROOT>/*/04_Proje/proje_kisitlari.json`:

1. **Single-job lock:** skips if a headless `claude.exe -p` project job is already running.
2. **Real quota gate (0 tokens):** reads `claude -p "/usage"` (`Current session: N% used`, `Current week (all models): N% used`, reset times; extra fields such as `40m of 5h` may sit between `used` and `resets`). Reset texts are also parsed to `session_reset_iso` / `weekly_reset_iso`, which the dashboard usage card shows as reset time + time left for every 5-hour and weekly limit (agy buckets use their own `reset_time`). Stops below the 5-hour / weekly safety floors. When called from Git Bash, set `MSYS_NO_PATHCONV=1` so `/usage` is not rewritten into a path.
3. **Per-project weekly budget:** the before/after weekly-% delta of each run is booked in `proje-kota-takibi.json` and compared with `kisitlar.claude_proje_butce_esigi_yuzde`; the ledger resets when the weekly reset time changes. Deltas include any other Claude usage in the same window, so a +2% rounding tolerance is applied.
4. **Strict phase order:** a phase starts only when every earlier phase is `tamamlandi`. Planned dates are deadlines, not locks: a phase whose `planlanan_baslangic` is in the future still starts right away (`start_early`); the only limits are the project's weekly share (`claude_proje_butce_esigi_yuzde`) and the global 5h/weekly floors. `erken_baslatma_engeli` is ignored, and the progress watchdog stops a run only when the project's remaining weekly share is spent (not the per-phase `claude_butce_payi_yuzde` estimate). `kaldigi_yer.aktif: true` resumes the interrupted phase with `claude --resume`.
5. **Round-robin across projects:** one phase per project per turn. After a phase is dispatched for a project, the next scan starts with the following project, so phases alternate (project A phase, project B phase, A, B, ...) instead of finishing one project before touching the next. The last dispatched project is kept in `<STATE_DIR>/proje-sira.json` (`son_baslatilan_ders`).
6. **Dispatch:** project jobs run under a progress watchdog (`_ProjectJobWatchdog`): first check after 15 min, then every 10 min (`scheduler.project_watch_first_check_sec` / `project_watch_interval_sec`), stopping on idle transcript, repeated tool calls, tool-error streaks, phase-budget overrun or a full 5-hour window; inconclusive cases are judged by a cheap agy model (`project_watch_judge_models`, default Helium); absolute ceiling `project_job_hard_cap_sec` (default 3 h), decisions in `proje-bekci.log`. Homework jobs keep a fixed 900 s. On timeout the Claude session id is recovered from the live `.jsonl` transcript and saved in `kaldigi_yer` with the running phase, so the next run resumes with `claude --resume`. Phases are sent to `POST /api/actions/dispatch-agent` (falls back to the local `audit_api` if the panel is offline) with Telegram notifications on start, skip and completion.
7. **Stage chain:** a phase may list `asamalar` (`no`, `ad`, `model`, `durum`, optional `gorev` / `ciktilar`). Each turn dispatches only the first unfinished stage, as its own job with that stage's exact model (`noFallback`); the prompt limits the job to that stage and lists the models earlier stages really ran. `model` must be a full id (`agy:<cli-model>` or `claude:<model>:<effort>`); a nickname such as a model-family name is rejected and the stage is not started. The dispatched model, time and job id are written into the stage (`baslatilan_model`, `baslatma_zamani`, `is_kimligi`), which is the source for any AI-use statement. A staged phase counts as done only when every stage is `tamamlandi`; the scheduler then closes the phase itself. Phases without `asamalar` run as one job, as before.
8. **No instant hand-off; panel control:** finishing a stage does not start the next one (quota protection). The next stage starts on the hourly ProjectLoop run or from the dashboard **Projects** tab ("Start now"); both take the `.proje-zamanlayici.lock` run lock. `GET /api/projects` returns phases and stages (dispatched model, start time, job report), the next stage with its model and the reasons it would be held (running job, course weekly share, Claude Code 5-hour/weekly floors, agy Gemini pool under 5%), and the scheduler's last/next run. agy runs only Gemini models; Claude models always use `claude:<model>:<effort>`.

`proje_kisitlari.json` (schema 2.0) essentials:

```json
{
  "ders": "XX_101",
  "kisitlar": { "otomatik_tetikleme_uygun": true, "claude_proje_butce_esigi_yuzde": 25 },
  "kaldigi_yer": { "aktif": false, "faz_no": 2, "claude_session_id": null, "siradaki_alt_gorev": "..." },
  "fazlar": [
    { "faz_no": 1, "durum": "tamamlandi", "planlanan_baslangic": "2026-01-01", "claude_butce_payi_yuzde": 4, "atanan_model": "claude:opus:medium" },
    { "faz_no": 2, "durum": "bekliyor", "planlanan_baslangic": "2026-01-08", "claude_butce_payi_yuzde": 6,
      "asamalar": [
        { "no": 1, "ad": "plan", "model": "agy:<analysis-model>", "durum": "bekliyor" },
        { "no": 2, "ad": "spreadsheet", "model": "agy:<spreadsheet-model>", "durum": "bekliyor" },
        { "no": 3, "ad": "report", "model": "agy:<report-model>", "durum": "bekliyor" }
      ] }
  ]
}
```

> **Phase status contract:** `durum` takes only `bekliyor`, `aktif` or `tamamlandi`. The scheduler treats `aktif` as "a job is running now" and will not start that phase. An agent that finishes a phase must set the **next** phase to `bekliyor`, never `aktif`.

## Profile Data (kept out of core)

Course IDs, course-specific skill routing and institution words live in the private profile, never in `core/` (the privacy gate rejects them):

| Profile file / key | Used by |
| :--- | :--- |
| `workspace.json → courses` | Dashboard course list, Telegram course pickers (`_profile_courses()`) |
| `workspace.json → course_skill_rules` | Telegram skill routing: `[{ "course": "XX_101", "skill": "...", "keywords": ["rapor"], "match_digits": false }]` (first match wins) |
| `terminology-rules.json → skip_paren_words` | Extra parenthetical words ignored by `terminology_verifier.py` |
| `terminology-rules.json → proper_nouns` | Extra proper names that keep their capital letter mid-sentence (replacements otherwise follow the case of the replaced text) |
| `AKE_CONFIG`, `AKE_WORKSPACE_ROOT` env | Set by `bot.py` from `--config`; used for workspace paths in prompts and restart scripts |

---

## Quickstart

### 1. Run the Setup Wizard

From PowerShell in the repository root:

```powershell
# Interactive setup
.\scripts\setup.ps1

# Non-interactive setup
.\scripts\setup.ps1 -NonInteractive -WorkspaceRoot ".\workspace" -Profile "example-academic"
```

`setup.ps1` safely performs the following:
1. Copies `config.example.yaml` -> `<WorkspaceRoot>\config.yaml` (patching `workspace_root` and `profile`), `workspace.example.json` -> `<WorkspaceRoot>\workspace.json`, and `.env.example` -> `<WorkspaceRoot>\.env` without overwriting existing files unless `-Force` is passed.
2. Creates standard workspace directories (`.agent/`, `Daily_Summaries/`, `Sinav_Paketleri/`, and per-course folders).
3. Verifies Python 3.9+, optional Python dependencies (`pyyaml`, `pint`, `sympy`, `python-telegram-bot`), and external CLIs (`pdflatex`, `agy`).
4. Activates the Git privacy hook (`git config core.hooksPath .githooks`).

### 2. Customize Your Workspace

1. Edit `<WorkspaceRoot>\workspace.json` to define your own courses, aliases, and folder descriptions.
2. Adjust `<WorkspaceRoot>\config.yaml` for model chains, scheduler windows, and dashboard port.
3. (Optional) Fill in `<WorkspaceRoot>\.env` if using Telegram or Discord/ntfy notifications.

---

## Dual-Layer Git Privacy Model

AKE enforces a two-layer defense so personal files, local paths, and API tokens never enter Git history:

1. **Layer 1 — `.gitignore`**: Automatically excludes `.env`, `.env.*` (except `.env.example`), `config.yaml`, `workspace.json`, `profiles/local-custom/`, compiled `*.pdf` / LaTeX artifacts, `.agent/md-cache/`, `.agent/staging/`, runtime JSON/JSONL logs, and lock files.
2. **Layer 2 — Pre-Commit Gate (`.githooks/pre-commit` + `scripts/privacy-scan.py`)**: Scans every staged file before commit (`git diff --cached`) for local user paths, personal/institution identifiers, student IDs, and API/webhook tokens, aborting the commit (`exit 1`) on any match.

Manual verification commands:

```sh
python scripts/privacy-scan.py --self-test
python scripts/privacy-scan.py --all
```

---

## License

Released under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md) for contribution and privacy-check rules.
