"""Autonomous Claude Code Project Scheduler (ProjectLoop — INC-020, stage chain INC-036).

0-token hourly guard that scans `*/04_Proje/proje_kisitlari.json` (schema v2.0),
checks live Claude Code `/usage` percentages (`Current session: N% used` and
`Current week (all models): N% used`), verifies no `claude.exe -p` job or
duplicate queue item is active, enforces strict phase prerequisite ordering
(all prior phases must be `tamamlandi`), tracks per-project weekly % deltas
with rounding tolerance, and dispatches ready phases via the Dashboard FastLane
API (or local `audit_api.dispatch_agent_job` fallback). Projects are served
round-robin: after one phase is dispatched for a project, the next scan starts
with the following project (state: `proje-sira.json`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
TG_DIR = CORE_ROOT / "core" / "integrations" / "telegram"
DASH_DIR = CORE_ROOT / "core" / "dashboard"
ORCH_DIR = CORE_ROOT / "core" / "orchestrator"

for _p in (str(TG_DIR), str(DASH_DIR), str(ORCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import action_router  # type: ignore
import audit_api  # type: ignore
import notifier  # type: ignore

MIN_SESSION_REMAINING_PCT = 20
MIN_WEEKLY_REMAINING_PCT = 15
ROUNDING_TOLERANCE_PCT = 2


def _read_json(path: Path, default: Any) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    # Drive sync / readers can hold the target briefly on Windows: retry instead of crashing
    # after a job was already dispatched (INC-036).
    for attempt in range(8):
        try:
            os.replace(str(tmp), str(path))
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.5)


ROTATION_FILE_NAME = "proje-sira.json"


def _rotate_project_files(state_dir: Path, proj_files: List[Path]) -> List[Path]:
    """Round-robin order: one phase per project, then move on to the next project.

    The course that received the most recent dispatch is moved to the end of the
    scan order, so a project that just ran a phase yields to the others first.
    """
    rot = _read_json(state_dir / ROTATION_FILE_NAME, {})
    last = str(rot.get("son_baslatilan_ders") or "").strip() if isinstance(rot, dict) else ""
    if not last:
        return proj_files
    names = [pf.parent.parent.name for pf in proj_files]
    if last not in names:
        return proj_files
    i = names.index(last)
    return proj_files[i + 1:] + proj_files[: i + 1]


def _record_rotation(state_dir: Path, course: str, faz_no: Any) -> None:
    _write_json(
        state_dir / ROTATION_FILE_NAME,
        {
            "son_baslatilan_ders": course,
            "son_faz_no": faz_no,
            "zaman": datetime.now().isoformat(),
            "aciklama": "ProjectLoop round-robin: bir projede bir faz baslatildiktan sonra siradaki projeye gecilir.",
        },
    )


def _log_line(state_dir: Path, msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [ProjectLoop] {msg}"
    print(line)
    try:
        with (state_dir / "proje-zamanlayici.log").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _find_active_claude_print_processes() -> Optional[List[Dict[str, Any]]]:
    """Detect any running `claude.exe -p ...` worker (excludes desktop GUI / chrome-native-host / `/usage`).

    Fail-closed: returns None when the process query fails or times out (e.g. CPU
    throttled on battery). Callers must treat None as "unknown" and not dispatch,
    otherwise a live job's queue entry is pruned and the phase is started twice.
    """
    if os.name != "nt":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process | Where-Object { "
        "$_.Name -match '^claude' -and $_.CommandLine -match '(?i)\\s-p\\s' -and $_.CommandLine -notmatch '\"/usage\"|/usage' "
        "} | Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return None
        raw = (proc.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except Exception:
        return None
    return None


def _get_live_claude_usage(state_dir: Path, claude_exe_cfg: str = "auto") -> Dict[str, Any]:
    """Ensure MSYS_NO_PATHCONV=1 so `/usage` is never path-mangled even under Git Bash."""
    prev_msys = os.environ.get("MSYS_NO_PATHCONV")
    os.environ["MSYS_NO_PATHCONV"] = "1"
    try:
        return action_router.fetch_claude_usage_status(
            claude_exe_cfg=claude_exe_cfg,
            state_dir=state_dir,
            timeout=40,
        )
    finally:
        if prev_msys is None:
            os.environ.pop("MSYS_NO_PATHCONV", None)
        else:
            os.environ["MSYS_NO_PATHCONV"] = prev_msys


def _load_or_roll_budget_tracker(tracker_path: Path, weekly_reset: str, current_weekly_used: Optional[int]) -> Dict[str, Any]:
    tracker = _read_json(tracker_path, {})
    if not isinstance(tracker, dict):
        tracker = {}
    prev_reset = str(tracker.get("weekly_reset") or "").strip()
    if weekly_reset and prev_reset and prev_reset != weekly_reset:
        tracker = {
            "weekly_reset": weekly_reset,
            "projects": {},
            "pending_run": None,
            "updated_at": datetime.now().isoformat(),
        }
    if weekly_reset:
        tracker["weekly_reset"] = weekly_reset
    if not isinstance(tracker.get("projects"), dict):
        tracker["projects"] = {}

    # Settle any previously dispatched run once no active claude -p process is running
    pending = tracker.get("pending_run")
    if isinstance(pending, dict) and current_weekly_used is not None:
        course = str(pending.get("course") or "").strip()
        pre_used = pending.get("pre_weekly_used_pct")
        if course and isinstance(pre_used, (int, float)):
            delta = max(0, int(current_weekly_used) - int(pre_used))
            proj_entry = tracker["projects"].get(course)
            if not isinstance(proj_entry, dict):
                proj_entry = {"weekly_used_pct": 0, "runs": 0}
            proj_entry["weekly_used_pct"] = int(proj_entry.get("weekly_used_pct") or 0) + delta
            proj_entry["runs"] = int(proj_entry.get("runs") or 0) + 1
            proj_entry["last_delta_pct"] = delta
            proj_entry["last_settled_at"] = datetime.now().isoformat()
            tracker["projects"][course] = proj_entry
        tracker["pending_run"] = None
    tracker["updated_at"] = datetime.now().isoformat()
    return tracker


def _extract_primary_model(atanan_model: str, default_model: str) -> str:
    raw = str(atanan_model or "").strip()
    m = re.search(r"\b(claude:[a-z0-9._-]+(?::[a-z]+)?)\b", raw, re.IGNORECASE)
    if m:
        return m.group(1).lower()
    m_agy = re.search(r"\b((?:agy:)?gemini-[a-z0-9._-]+)\b", raw, re.IGNORECASE)
    if m_agy:
        return m_agy.group(1).lower()
    return default_model


# --- Stage chain (INC-036) -------------------------------------------------
# A phase may declare `asamalar`: an ordered list of stages, each with its own
# exact `model`. The loop then dispatches ONE stage per job with that stage's
# model (noFallback), records the dispatched model in the stage itself, and
# closes the phase only after every stage is `tamamlandi`. Without `asamalar`
# the old single-job behaviour is unchanged.

def _status(obj: Dict[str, Any]) -> str:
    return str(obj.get("durum") or "").strip().lower()


def _phase_stages(phase: Dict[str, Any]) -> List[Dict[str, Any]]:
    st = phase.get("asamalar")
    if not isinstance(st, list):
        return []
    stages = [s for s in st if isinstance(s, dict)]
    return sorted(stages, key=lambda s: int(s.get("no") or 0))


def _next_stage(phase: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for s in _phase_stages(phase):
        if _status(s) != "tamamlandi":
            return s
    return None


def _effective_phase_status(phase: Dict[str, Any]) -> str:
    """A staged phase is only complete when all its stages are; an agent that marks
    the phase `tamamlandi` early does not skip the remaining stages."""
    durum = _status(phase)
    if durum == "tamamlandi" and _phase_stages(phase) and _next_stage(phase) is not None:
        return "aktif"
    return durum


def _stage_model(stage: Dict[str, Any]) -> str:
    """Exact model of a stage, or "" (caller fails closed: no silent default).

    Only a full model id is accepted (`agy:<cli-model>`, `claude:<model>[:<effort>]`
    or a bare `gemini-...` id); a nickname such as "Argon" is rejected."""
    raw = str(stage.get("model") or "").strip().lower()
    if re.fullmatch(r"agy:[a-z0-9._-]+|claude:[a-z0-9._-]+(?::[a-z]+)?|gemini-[a-z0-9._-]+", raw):
        return raw
    return ""


AGY_MIN_REMAINING_FRACTION = 0.05


def _agy_quota_block(model: str, agy_usage: Optional[Dict[str, Any]]) -> str:
    """Non-empty reason when agy's Gemini pool (weekly or 5h) is spent (INC-038).

    A stage pinned to one model with noFallback would only fail and retry every hour,
    so it is held until that pool resets. Unknown usage -> not blocked (logged by caller)."""
    if not model.lower().startswith("agy:") and not model.lower().startswith("gemini-"):
        return ""
    if not isinstance(agy_usage, dict) or not agy_usage.get("ok"):
        return ""
    group = "Gemini Models"
    for g in agy_usage.get("groups") or []:
        if not isinstance(g, dict) or str(g.get("name") or "") != group:
            continue
        for b in g.get("buckets") or []:
            if not isinstance(b, dict) or b.get("disabled"):
                continue
            try:
                rem = float(b.get("remaining_fraction"))
            except (TypeError, ValueError):
                continue
            if rem < AGY_MIN_REMAINING_FRACTION:
                return f"agy_kota_bitti:{group}/{b.get('window')} kalan %{round(rem * 100)} (reset {b.get('reset_time') or '?'})"
    return ""


def _parse_iso_date(val: Any) -> Optional[date]:
    s = str(val or "").strip()
    if not s:
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _select_candidate_phase(
    proj_data: Dict[str, Any],
    today: date,
    proj_used_week: int = 0,
    cap_pct: int = 50,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Return (candidate_info, skip_reason).

    Enforces strict prerequisite ordering (all prior phases must be `tamamlandi`).
    Planned start dates never block: a future `planlanan_baslangic` only labels the
    run `start_early`. The only limits are the project's weekly share (caller) and
    the global 5h/weekly floors.
    """
    kisitlar = proj_data.get("kisitlar") if isinstance(proj_data.get("kisitlar"), dict) else {}
    if not bool(kisitlar.get("otomatik_tetikleme_uygun", False)):
        return None, "otomatik_tetikleme_kapali"

    fazlar = proj_data.get("fazlar")
    if not isinstance(fazlar, list) or not fazlar:
        return None, "faz_listesi_yok"

    fazlar_sorted = sorted(
        [f for f in fazlar if isinstance(f, dict)],
        key=lambda x: int(x.get("faz_no") or 0),
    )

    # 1. Check interrupted phase (`kaldigi_yer.aktif == True`)
    kaldigi = proj_data.get("kaldigi_yer") if isinstance(proj_data.get("kaldigi_yer"), dict) else {}
    if bool(kaldigi.get("aktif")) and kaldigi.get("faz_no") is not None:
        target_no = int(kaldigi.get("faz_no"))
        for f in fazlar_sorted:
            if int(f.get("faz_no") or 0) == target_no and _effective_phase_status(f) != "tamamlandi":
                return {
                    "mode": "resume",
                    "phase": f,
                    "session_id": str(kaldigi.get("claude_session_id") or "").strip() or None,
                    "resume_note": str(kaldigi.get("siradaki_alt_gorev") or "").strip(),
                }, ""

    # 2. Find first non-completed phase and verify prerequisites + budget/early-start
    for idx, f in enumerate(fazlar_sorted):
        durum = _effective_phase_status(f)
        if durum == "tamamlandi":
            continue
        prior_incomplete = [
            int(pf.get("faz_no") or 0)
            for pf in fazlar_sorted[:idx]
            if _effective_phase_status(pf) != "tamamlandi"
        ]
        if prior_incomplete:
            return None, f"onceki_faz_bitmedi:{prior_incomplete}"
        if durum in ("devam_ediyor", "yarida_kaldi", "yarim"):
            # Interrupted phase left without `kaldigi_yer.aktif` (Gate 1 already confirmed no
            # live claude job): continue it from the recorded note instead of stalling forever.
            same_phase = kaldigi.get("faz_no") is not None and int(kaldigi.get("faz_no")) == int(f.get("faz_no") or 0)
            return {
                "mode": "resume",
                "phase": f,
                "session_id": (str(kaldigi.get("claude_session_id") or "").strip() or None) if same_phase else None,
                "resume_note": str(kaldigi.get("siradaki_alt_gorev") or "").strip() if same_phase else "",
            }, ""
        if durum not in ("bekliyor", "aktif"):
            return None, f"faz_{f.get('faz_no')}_durum_{durum}"

        # Planned dates are deadlines, not start locks: a phase starts as soon as the previous
        # one is done, as long as the project's weekly share is not used up (checked by caller).
        # `erken_baslatma_engeli` and the per-phase estimate are intentionally ignored.
        start_d = _parse_iso_date(f.get("planlanan_baslangic"))
        mode = "start_early" if (start_d is not None and today < start_d) else "start"

        return {
            "mode": mode,
            "phase": f,
            "session_id": None,
            "resume_note": "",
        }, ""

    return None, "tum_fazlar_tamamlandi"


def _prune_stale_project_queue_entries(state_dir: Path, dry_run: bool = False) -> List[str]:
    """Called ONLY after Gate 1 confirms zero `claude.exe -p` processes are running.

    Removes orphaned `proje_kisitlari.json` / `AgentDispatch` entries from
    `oncelik-kuyrugu.json` (e.g., left behind if the panel restarted mid-run).
    """
    q_path = state_dir / "oncelik-kuyrugu.json"
    q = _read_json(q_path, [])
    if isinstance(q, dict):
        q = [q]
    if not isinstance(q, list) or not q:
        return []
    kept: List[Any] = []
    removed: List[str] = []
    for item in q:
        if not isinstance(item, dict):
            kept.append(item)
            continue
        ifn = str(item.get("FileName") or item.get("fileName") or "").strip().lower()
        cat = str(item.get("Category") or item.get("JobType") or "").strip().lower()
        mod = str(item.get("Model") or "").strip().lower()
        if ifn == "proje_kisitlari.json" or (cat == "agentdispatch" and mod.startswith("claude:")):
            removed.append(f"{item.get('Course')}|{item.get('FileName')}")
            continue
        kept.append(item)
    if removed and not dry_run:
        _write_json(q_path, kept)
        _log_line(state_dir, f"[BAYAT_KUYRUK_TEMIZLENDI] Calisan claude.exe yok; bayat proje kuyruk kayitlari silindi: {removed}")
    return removed


RUNNING_MARKER_PREFIX = ".calisan-proje-"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def _running_project_job(state_dir: Path, course: str) -> Optional[Dict[str, Any]]:
    """The project job the dashboard is running for this course, or None.

    The dispatch worker writes `.calisan-proje-<course>.json` (jobId, pid of the dashboard).
    The queue alone is not proof: the watcher clears AgentDispatch queue items while the
    job still runs. The marker is stale once the job's report exists or the pid is gone."""
    mf = state_dir / f"{RUNNING_MARKER_PREFIX}{course}.json"
    m = _read_json(mf, None)
    if not isinstance(m, dict):
        return None
    job_id = str(m.get("jobId") or "")
    try:
        pid = int(m.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if (job_id and (state_dir / f"agent-dispatch-{job_id}.md").is_file()) or not _pid_alive(pid):
        try:
            mf.unlink()
        except OSError:
            pass
        return None
    return m


def _is_course_in_queue(state_dir: Path, course: str) -> bool:
    q = _read_json(state_dir / "oncelik-kuyrugu.json", [])
    if isinstance(q, dict):
        q = [q]
    if not isinstance(q, list):
        return False
    c_low = course.lower()
    for item in q:
        if not isinstance(item, dict):
            continue
        ic = str(item.get("Course") or item.get("course") or "").strip().lower()
        ifn = str(item.get("FileName") or item.get("fileName") or "").strip().lower()
        cat = str(item.get("Category") or item.get("JobType") or "").strip().lower()
        if ic == c_low and (ifn == "proje_kisitlari.json" or cat == "agentdispatch"):
            return True
    return False


def _dispatch_phase(
    *,
    root_dir: Path,
    state_dir: Path,
    config_path: Optional[Path],
    dashboard_url: str,
    course: str,
    proj_file: Path,
    model: str,
    phase: Dict[str, Any],
    mode: str,
    resume_note: str,
    session_id: Optional[str] = None,
    stage: Optional[Dict[str, Any]] = None,
    skill_path: str = "",
) -> Tuple[bool, str]:
    faz_no = phase.get("faz_no")
    baslik = str(phase.get("baslik") or f"Faz {faz_no}")
    ciktilar = phase.get("hedef_ciktilar") or []
    if stage is not None and isinstance(stage.get("ciktilar"), list):
        ciktilar = stage.get("ciktilar")
    ciktilar_txt = "\n".join(f"- {c}" for c in ciktilar) if isinstance(ciktilar, list) else ""
    rel_proj = str(proj_file.relative_to(root_dir)).replace("\\", "/")

    action_word = "KALDIGI YERDEN DEVAM ET" if mode == "resume" else "BASLAT VE TAMAMLA"
    skill_line = f"1b. Zorunlu beceri: {skill_path} dosyasini oku.\n" if skill_path else ""
    if stage is None:
        prompt = (
            f"{course} Projesi — Faz {faz_no} ({baslik}) gorevini {action_word}.\n\n"
            f"1. Once {proj_file} ve ayni klasordeki README.md / onceki faz dokumanlarini oku.\n"
            + skill_line
            + f"2. `proje_kisitlari.json` icindeki tum ders materyali sadakati ve kota/sinir kurallarina %100 uy.\n"
            + (f"3. Kaldigi yer notu: {resume_note}\n" if resume_note else "")
            + (f"Hedef Ciktilar:\n{ciktilar_txt}\n\n" if ciktilar_txt else "\n")
            + "Bitirdiginde `proje_kisitlari.json` icinde ilgili fazin `durum` alanini `tamamlandi` (yarida kaldiysa `kaldigi_yer.aktif=true` + ozet) olarak guncelle."
        )
    else:
        stages = _phase_stages(phase)
        s_no = int(stage.get("no") or 0)
        s_ad = str(stage.get("ad") or f"Asama {s_no}")
        onceki = [
            f"- Asama {int(s.get('no') or 0)} ({s.get('ad')}): {s.get('baslatilan_model') or s.get('model')}"
            f" ({str(s.get('baslatma_zamani') or '')[:10]})"
            for s in stages
            if int(s.get("no") or 0) < s_no
        ]
        prompt = (
            f"{course} Projesi — Faz {faz_no} ({baslik}) — ASAMA {s_no}/{len(stages)}: {s_ad}. {action_word}.\n"
            f"Bu isi calistiran model: {model}.\n\n"
            "Bu iste YALNIZCA bu asamayi yap. Sonraki asamalara GECME: her asama ayri bir iste, "
            "kendi atanmis modeliyle calisir (zamanlayici bunu mekanik olarak yonetir).\n\n"
            f"1. Once {proj_file}, ayni klasordeki README.md ve onceki asama/faz ciktilarini oku.\n"
            + skill_line.replace("dosyasini oku.", f"dosyasini oku ve yalniz 'ASAMA {s_no}' bolumunu uygula.")
            + "2. `proje_kisitlari.json` icindeki tum ders materyali sadakati ve kota/sinir kurallarina %100 uy.\n"
            + (f"3. Asama gorevi: {stage.get('gorev')}\n" if stage.get("gorev") else "")
            + (f"4. Kaldigi yer notu: {resume_note}\n" if resume_note else "")
            + (f"\nBu asamanin ciktilari:\n{ciktilar_txt}\n" if ciktilar_txt else "")
            + (
                "\nOnceki asamalarda kullanilan modeller (raporda AI kullanim beyani yaziliyorsa bunlari "
                f"ve bu asamanin modelini ({model}) tam surum adlariyla, uydurmadan yaz):\n" + "\n".join(onceki) + "\n"
                if onceki else ""
            )
            + f"\nBitirdiginde `proje_kisitlari.json` icinde faz {faz_no} -> `asamalar` listesinde no={s_no} olan "
            "asamanin `durum` alanini `tamamlandi` yap ve `ozet` alanina 1-2 cumlelik sonuc yaz. "
            "Fazin kendi `durum` alanina DOKUNMA (son asamadan sonra zamanlayici kapatir). "
            f"Yarida kaldiysa `kaldigi_yer.aktif=true`, `kaldigi_yer.faz_no={faz_no}`, `kaldigi_yer.asama_no={s_no}` + ozet yaz."
        )

    payload: Dict[str, Any] = {
        "course": course,
        "model": model,
        "skill": f"{course.lower()}-proje-faz{faz_no}" + (f"-asama{int(stage.get('no') or 0)}" if stage is not None else ""),
        "notifyTelegram": True,
        "noFallback": True,
        "targetFiles": [rel_proj],
        "prompt": prompt,
    }
    if mode == "resume" and session_id:
        payload["conversationId"] = session_id

    # Prefer live Dashboard API; fall back to local audit_api if Dashboard is offline
    url = dashboard_url.rstrip("/") + "/api/actions/dispatch-agent"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if body.get("ok"):
                return True, f"Dashboard FastLane jobId={body.get('jobId')} model={model}"
            return False, str(body.get("message") or "Dashboard dispatch rejected")
    except Exception:
        code, data = audit_api.dispatch_agent_job(
            root_dir,
            state_dir,
            config_path,
            [course],
            payload,
        )
        if 200 <= code < 300 and data.get("ok"):
            return True, f"Local FastLane jobId={data.get('jobId')} model={model}"
        return False, str(data.get("message") or f"Local dispatch failed (HTTP {code})")


def run_project_loop(
    *,
    workspace_root: Path,
    config_path: Optional[Path] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    root_dir = workspace_root.resolve()
    cfg_p = config_path or (root_dir / ".agent" / "config" / "config.yaml")
    cfg = action_router.load_yaml_file(cfg_p) if cfg_p.is_file() else {}
    state_rel = str(cfg.get("state_dir") or ".agent/scripts")
    state_dir = (root_dir / state_rel).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)

    paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    dash_cfg = cfg.get("dashboard") if isinstance(cfg.get("dashboard"), dict) else {}
    dashboard_url = f"http://{dash_cfg.get('host') or '127.0.0.1'}:{dash_cfg.get('port') or 8765}"
    claude_exe_cfg = str(paths_cfg.get("claude_exe") or "auto")
    default_proj_model = str(models_cfg.get("project_primary") or "claude:opus:medium").strip()

    # Gate 1: Any active `claude.exe -p` process?
    active_procs = _find_active_claude_print_processes()
    if active_procs is None:
        _log_line(state_dir, "[SUREC_TESPITI_BASARISIZ] claude.exe sureci sorgulanamadi (zaman asimi/hata); guvenli tarafta kalinip yeni proje baslatilmadi, kuyruk temizlenmedi.")
        return {"ok": True, "action": "skipped_unknown_procs"}
    if active_procs:
        pids = [p.get("ProcessId") for p in active_procs]
        _log_line(state_dir, f"[MESGUL] Aktif claude.exe -p sureci calisiyor (PID={pids}); yeni proje baslatilmadi.")
        return {"ok": True, "action": "skipped_busy", "active_pids": pids}

    # Gate 1b: No `claude.exe -p` is running -> prune any orphaned project queue entries
    pruned_stale = _prune_stale_project_queue_entries(state_dir, dry_run=dry_run)

    # Gate 2: Live 0-token Claude `/usage` check (only blocks claude:* stages; agy:* stages use agy quota)
    usage = _get_live_claude_usage(state_dir, claude_exe_cfg=claude_exe_cfg)
    claude_block_reason: Optional[str] = None
    sess_rem = usage.get("session_remaining_pct")
    week_rem = usage.get("weekly_remaining_pct")
    week_used = usage.get("weekly_used_pct")
    week_reset = str(usage.get("weekly_reset") or "").strip()

    tracker_path = state_dir / "proje-kota-takibi.json"
    if not usage.get("installed") or not usage.get("logged_in"):
        _log_line(state_dir, "[CLAUDE_OTURUM_YOK] Claude Code oturumu kapali veya kurulu degil (yalniz claude:* asamalari atlanir).")
        claude_block_reason = "skipped_no_auth"
        tracker = _read_json(tracker_path, {"projects": {}})
    elif usage.get("paused"):
        _log_line(state_dir, f"[CLAUDE_BEKLEME] Rate-limit bekleme aktif (↻ {usage.get('pause_until')}); yalniz claude:* asamalari atlanir.")
        claude_block_reason = "skipped_rate_limit"
        tracker = _read_json(tracker_path, {"projects": {}})
    elif sess_rem is None or week_rem is None or week_used is None:
        _log_line(state_dir, "[KOTA_OKUNAMADI] Claude /usage degerleri okunamadi (yalniz claude:* asamalari atlanir).")
        claude_block_reason = "skipped_usage_unknown"
        tracker = _read_json(tracker_path, {"projects": {}})
    else:
        tracker = _load_or_roll_budget_tracker(tracker_path, week_reset, week_used)
        if not dry_run:
            _write_json(tracker_path, tracker)
        _log_line(
            state_dir,
            f"[KOTA] Claude /usage -> 5s kalan: %{sess_rem} | Haftalik kalan: %{week_rem} (kullanilan %{week_used}, reset: {week_reset or '?'})",
        )
        if int(sess_rem) < MIN_SESSION_REMAINING_PCT:
            _log_line(state_dir, f"[KOTA_DUSUK_5S] 5 saatlik kalan (%{sess_rem}) < %{MIN_SESSION_REMAINING_PCT}; yalniz claude:* asamalari atlanir.")
            claude_block_reason = f"claude_5s_dusuk:{sess_rem}%<{MIN_SESSION_REMAINING_PCT}%"
        elif int(week_rem) < MIN_WEEKLY_REMAINING_PCT:
            _log_line(state_dir, f"[KOTA_DUSUK_HAFTALIK] Haftalik kalan (%{week_rem}) < %{MIN_WEEKLY_REMAINING_PCT}; yalniz claude:* asamalari atlanir.")
            claude_block_reason = f"claude_haftalik_dusuk:{week_rem}%<{MIN_WEEKLY_REMAINING_PCT}%"

    # Gate 3: Scan all `*/04_Proje/proje_kisitlari.json`
    today = date.today()
    proj_files = _rotate_project_files(state_dir, sorted(root_dir.glob("*/04_Proje/proje_kisitlari.json")))
    decisions: List[Dict[str, Any]] = []
    agy_usage_cache: Dict[str, Any] = {"data": None, "tried": False}

    for pf in proj_files:
        pdata = _read_json(pf, None)
        if not isinstance(pdata, dict):
            continue
        course = str(pdata.get("ders") or pf.parent.parent.name).strip()
        if (not dry_run) and _is_course_in_queue(state_dir, course):
            decisions.append({"course": course, "status": "skipped", "reason": "kuyrukta_zaten_var"})
            continue
        running_job = _running_project_job(state_dir, course)
        if running_job is not None:
            decisions.append({
                "course": course,
                "status": "skipped",
                "reason": f"calisan_is_var:{running_job.get('jobId')}",
            })
            continue

        kisitlar = pdata.get("kisitlar") if isinstance(pdata.get("kisitlar"), dict) else {}
        cap_pct = int(kisitlar.get("claude_proje_butce_esigi_yuzde") or 50)
        proj_tracked = (tracker.get("projects") or {}).get(course, {}) if isinstance(tracker, dict) else {}
        proj_used_week = int(proj_tracked.get("weekly_used_pct") or 0)

        cand, skip_reason = _select_candidate_phase(pdata, today, proj_used_week=proj_used_week, cap_pct=cap_pct)
        if not cand:
            decisions.append({"course": course, "status": "skipped", "reason": skip_reason})
            continue

        phase = cand["phase"]
        stage: Optional[Dict[str, Any]] = None
        if _phase_stages(phase):
            stage = _next_stage(phase)
            if stage is None:
                # Every stage done: close the phase mechanically (agents never close a staged phase).
                if not dry_run:
                    phase["durum"] = "tamamlandi"
                    phase.setdefault("tamamlanma_tarihi", today.isoformat())
                    kal = pdata.get("kaldigi_yer") if isinstance(pdata.get("kaldigi_yer"), dict) else None
                    if kal is not None and kal.get("faz_no") is not None and int(kal.get("faz_no")) == int(phase.get("faz_no") or 0):
                        kal["aktif"] = False
                    _write_json(pf, pdata)
                    _log_line(state_dir, f"[FAZ_KAPATILDI] {course} Faz {phase.get('faz_no')}: tum asamalar tamamlandi.")
                decisions.append({"course": course, "status": "skipped", "reason": f"faz_{phase.get('faz_no')}_asamalar_bitti_kapatildi"})
                continue
            model = _stage_model(stage)
            if not model:
                decisions.append({
                    "course": course,
                    "status": "error",
                    "reason": f"faz_{phase.get('faz_no')}_asama_{stage.get('no')}_modeli_tanimsiz:{stage.get('model')!r}",
                })
                continue
            kal = pdata.get("kaldigi_yer") if isinstance(pdata.get("kaldigi_yer"), dict) else {}
            same_stage = (
                cand["mode"] == "resume"
                and kal.get("asama_no") is not None
                and int(kal.get("asama_no")) == int(stage.get("no") or 0)
            )
            if not same_stage:
                # A session belongs to one stage/model; never carry it into another stage.
                cand["session_id"] = None
                if cand["mode"] == "resume":
                    cand["resume_note"] = ""
        else:
            model = _extract_primary_model(str(phase.get("atanan_model") or ""), default_proj_model)

        if model.lower().startswith(("agy:", "gemini-")):
            if agy_usage_cache.get("data") is None and not agy_usage_cache.get("tried"):
                agy_usage_cache["tried"] = True
                try:
                    agy_usage_cache["data"] = action_router.fetch_agy_usage(agy_exe_cfg="auto", timeout=15)
                except Exception as exc:
                    agy_usage_cache["data"] = {"ok": False, "error": str(exc)}
                if not (agy_usage_cache["data"] or {}).get("ok"):
                    _log_line(state_dir, f"[AGY_KOTA_OKUNAMADI] agy usage okunamadi; kota kapisi uygulanmadan devam: {(agy_usage_cache['data'] or {}).get('error')}")
            block = _agy_quota_block(model, agy_usage_cache.get("data"))
            if block:
                decisions.append({
                    "course": course,
                    "status": "skipped",
                    "reason": block,
                    "faz_no": phase.get("faz_no"),
                    "asama_no": stage.get("no") if stage is not None else None,
                    "model": model,
                })
                continue
        else:
            if claude_block_reason:
                decisions.append({
                    "course": course,
                    "status": "skipped",
                    "reason": claude_block_reason,
                    "faz_no": phase.get("faz_no"),
                    "asama_no": stage.get("no") if stage is not None else None,
                    "model": model,
                })
                continue
            if proj_used_week >= (cap_pct + ROUNDING_TOLERANCE_PCT):
                decisions.append({
                    "course": course,
                    "status": "skipped",
                    "reason": f"proje_haftalik_butce_doldu:{proj_used_week}%/{cap_pct}%",
                    "faz_no": phase.get("faz_no"),
                    "asama_no": stage.get("no") if stage is not None else None,
                    "model": model,
                })
                continue
        if dry_run:
            decisions.append({
                "course": course,
                "status": "would_dispatch",
                "faz_no": phase.get("faz_no"),
                "asama_no": stage.get("no") if stage is not None else None,
                "mode": cand["mode"],
                "model": model,
                "proj_used_week": proj_used_week,
                "cap_pct": cap_pct,
            })
            continue

        ok, detail = _dispatch_phase(
            root_dir=root_dir,
            state_dir=state_dir,
            config_path=cfg_p if cfg_p.is_file() else None,
            dashboard_url=dashboard_url,
            course=course,
            proj_file=pf,
            model=model,
            phase=phase,
            mode=cand["mode"],
            resume_note=cand["resume_note"],
            session_id=cand.get("session_id"),
            stage=stage,
            skill_path=str(kisitlar.get("zorunlu_beceri") or ""),
        )
        if ok:
            stage_tag = f" Asama {stage.get('no')} ({stage.get('ad')})" if stage is not None else ""
            _log_line(state_dir, f"[BASLATILDI] {course} Faz {phase.get('faz_no')}{stage_tag} ({cand['mode']}) -> {detail}")
        if ok and stage is not None:
            # Record what was actually dispatched (noFallback: this is the model that runs).
            # This, not the agent's own claim, is the source for the AI-use statement.
            try:
                fresh = _read_json(pf, None)
                if isinstance(fresh, dict):
                    for fz in fresh.get("fazlar") or []:
                        if isinstance(fz, dict) and int(fz.get("faz_no") or 0) == int(phase.get("faz_no") or 0):
                            if _status(fz) in ("bekliyor", ""):
                                fz["durum"] = "aktif"
                            for st in _phase_stages(fz):
                                if int(st.get("no") or 0) == int(stage.get("no") or 0):
                                    st["durum"] = "devam_ediyor"
                                    st["baslatilan_model"] = model
                                    st["baslatma_zamani"] = datetime.now().isoformat(timespec="seconds")
                                    st["is_kimligi"] = detail
                    # The job's checkpoint writer only stores the session id; point the
                    # resume record at the stage that is running so a resume continues it.
                    kal = fresh.get("kaldigi_yer")
                    if isinstance(kal, dict):
                        kal["faz_no"] = phase.get("faz_no")
                        kal["asama_no"] = stage.get("no")
                    _write_json(pf, fresh)
            except Exception as exc:
                _log_line(state_dir, f"[KAYIT_HATASI] {course} asama kaydi yazilamadi: {exc!r}")
        if ok:
            # Mark phase active & record pre-run weekly % for accurate delta settlement
            try:
                tracker["pending_run"] = {
                    "course": course,
                    "faz_no": phase.get("faz_no"),
                    "model": model,
                    "pre_weekly_used_pct": week_used,
                    "started_at": datetime.now().isoformat(),
                }
                _write_json(tracker_path, tracker)
                _record_rotation(state_dir, pf.parent.parent.name, phase.get("faz_no"))
            except Exception as exc:
                _log_line(state_dir, f"[KAYIT_HATASI] {course} kota/sira kaydi yazilamadi: {exc!r}")
            try:
                notifier.dispatch_notification(
                    config_path=str(cfg_p) if cfg_p.is_file() else None,
                    state_dir_override=str(state_dir),
                    event="project_loop_started",
                    title=f"🚀 Otomatik Proje Başlatıldı ({course} Faz {phase.get('faz_no')}{stage_tag})",
                    message=(
                        f"{phase.get('baslik')}\n"
                        f"Model: {model} | Claude 5s kalan: %{sess_rem} · Haftalık kalan: %{week_rem}\n"
                        f"{course} haftalık payı: %{proj_used_week} / %{cap_pct}"
                    ),
                    force=False,
                )
            except Exception:
                pass
            return {
                "ok": True,
                "action": "dispatched",
                "course": course,
                "faz_no": phase.get("faz_no"),
                "model": model,
                "detail": detail,
            }
        else:
            _log_line(state_dir, f"[HATA] {course} Faz {phase.get('faz_no')} baslatilamadi: {detail}")
            decisions.append({"course": course, "status": "error", "reason": detail})

    _log_line(state_dir, f"[TAMAM] Tetiklenecek uygun faz yok -> {json.dumps(decisions, ensure_ascii=False)}")
    return {"ok": True, "action": "dry_run" if dry_run else "idle", "decisions": decisions, "usage": usage}


LOOP_LOCK_NAME = ".proje-zamanlayici.lock"
LOOP_LOCK_STALE_SEC = 600


def _acquire_loop_lock(workspace_root: Path, config_path: Optional[Path]) -> Optional[Path]:
    root_dir = workspace_root.resolve()
    cfg_p = config_path or (root_dir / ".agent" / "config" / "config.yaml")
    cfg = action_router.load_yaml_file(cfg_p) if cfg_p.is_file() else {}
    state_dir = (root_dir / str(cfg.get("state_dir") or ".agent/scripts")).resolve()
    state_dir.mkdir(parents=True, exist_ok=True)
    lock = state_dir / LOOP_LOCK_NAME
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {datetime.now().isoformat()}".encode("utf-8"))
            os.close(fd)
            return lock
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > LOOP_LOCK_STALE_SEC:
                    lock.unlink()
                    continue
            except OSError:
                continue
            _log_line(state_dir, "[ZATEN_CALISIYOR] Baska bir ProjectLoop turu suruyor; bu tetik atlandi.")
            return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Autonomous Claude Code Project Scheduler (ProjectLoop)")
    parser.add_argument("--workspace", required=True, help="Workspace root directory")
    parser.add_argument("--config", default=None, help="Optional config.yaml path")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate gates and print decisions without dispatching")
    args = parser.parse_args()

    if args.dry_run:
        res = run_project_loop(
            workspace_root=Path(args.workspace),
            config_path=Path(args.config) if args.config else None,
            dry_run=True,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    # Hourly task and a manual panel/Telegram start may coincide: one loop at a time (INC-038).
    lock = _acquire_loop_lock(Path(args.workspace), Path(args.config) if args.config else None)
    if lock is None:
        print(json.dumps({"ok": True, "action": "skipped_loop_running"}))
        return 0
    try:
        res = run_project_loop(
            workspace_root=Path(args.workspace),
            config_path=Path(args.config) if args.config else None,
            dry_run=False,
        )
    finally:
        try:
            lock.unlink()
        except OSError:
            pass
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
