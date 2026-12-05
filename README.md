# Autonomous Knowledge Engine (AKE)

An autonomous, profile-driven academic and technical knowledge pipeline that watches local course materials, converts raw documents into structured Markdown notes, generates step-by-step solutions and LaTeX PDFs, builds exam study packages, and surfaces live progress via a local web dashboard and optional Telegram/webhook notifications.

> **TR Özet:** Ders materyallerini (PDF, slayt, ödev, proje) otonom olarak tarayan, Markdown konu anlatımı ve LaTeX PDF üreten, sınav çalışma paketleri derleyen ve yerel web panosu ile Telegram bildirimleri sunan profil tabanlı açık kaynaklı bilgi motoru.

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

- **Orchestrator (`core/orchestrator/`)**: Monitors the configured workspace, triages new or modified files using `workspace.json` patterns, executes AI skill pipelines with configurable primary/fallback model chains, and tracks queue/lock state.
- **Skills & Exam Packager (`core/skills-core/`, `exam-pack.py`)**: Houses portable academic skills (lecture summarization, problem solving, LaTeX compilation) and `exam-pack.py`, which mechanically assembles checked study units into a single LaTeX exam study package PDF.
- **Profiles (`profiles/`)**: Decouples institutional/domain conventions from `core/`. Start from `profiles/example-academic/` or place private customizations in `profiles/local-custom/` (git-ignored).
- **Dashboard (`core/dashboard/`)**: Serves a local status UI (`dashboard.host:port` in `config.yaml`) showing active queues, triage history, deadlines, and session logs.
- **Integrations (`core/integrations/telegram/`)**: Optional Telegram bot control and quiet-hours-aware notifications via `.env`.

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
