# Contributing to Autonomous Knowledge Engine

Thank you for contributing! Please follow these guidelines to keep the engine clean, modular, and free of personal data.

## 1. Zero-PII & Privacy Policy (Mandatory)

This repository separates the **public engine** (`core/`, `profiles/example-academic/`, `scripts/`) from **private user workspaces** (`workspace/`, `profiles/local-custom/`, `.env`, `config.yaml`, `workspace.json`).

Never commit:
- Personal names, student IDs, university names, or real course identifiers
- Absolute local user paths (use `./workspace` or `C:\Users\<USER>\workspace` in examples)
- API keys, Telegram bot tokens, or Discord/webhook URLs
- Runtime state files (`oturumlar.json`, `metrics.jsonl`, `*.pdf`, `*.log`)

### Pre-Commit Privacy Gate

Every commit is checked automatically via `.githooks/pre-commit`, which runs `scripts/privacy-scan.py`.

Enable the hook locally (also done automatically by `scripts/setup.ps1`):

```sh
git config core.hooksPath .githooks
```

Run a full repository scan and self-test before opening a pull request:

```sh
python scripts/privacy-scan.py --self-test
python scripts/privacy-scan.py --all
```

## 2. Repository Boundaries

- `core/` — Profile-agnostic orchestration, skills core, dashboard, and integrations. Do not hardcode course names or local paths here.
- `profiles/` — Reusable domain/institution rule packs (`profiles/example-academic/`). Keep personal overrides in `profiles/local-custom/` (git-ignored).
- `scripts/` — Setup wizard (`setup.ps1`) and repository tooling (`privacy-scan.py`).

## 3. Code & Documentation Standards

- **Python**: Target Python 3.9+, keep functions small and single-purpose, and add concise docstrings for modules and public functions.
- **PowerShell**: Maintain Windows PowerShell 5.1 compatibility (avoid PowerShell 7-only operators such as `??` or ternary `?:`).
- **Verification**: Verify syntax (`python -m py_compile ...`), run `python scripts/privacy-scan.py --self-test`, and run `python scripts/privacy-scan.py --all` before submitting changes.
