"""Phase 3 API module for Autonomous Knowledge Engine (AKE) Dashboard.

Provides pure-stdlib backend handlers for:
- Staging queue inspection, approval/rejection, and atomic delivery + git auto-commit
- Git commit history, diff inspection, and safe commit rollback
- Quarantine inspection (including non-extracting ZIP Zip Slip analysis) and actions
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_STATE_LOCK = threading.Lock()
_HASH_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,128}$")
_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_ZIP_ENTRY_CAP = 100
_MIN_STAGED_BYTES = 50


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text_safe(path: Path) -> str:
    if not path.is_file():
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ""


def _read_json_safe(path: Path, default: Any) -> Any:
    raw = _read_text_safe(path).strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp_path), str(path))


def _is_inside(parent: Path, child: Path, allow_equal: bool = False) -> bool:
    try:
        p_res = parent.resolve()
        c_res = child.resolve()
        p_str = str(p_res)
        c_str = str(c_res)
        if os.name == "nt":
            p_str = p_str.lower()
            c_str = c_str.lower()
        if not allow_equal and p_str == c_str:
            return False
        return os.path.commonpath([p_str, c_str]) == p_str
    except Exception:
        return False


def _parse_iso_timestamp(value: Any, fallback_mtime: float = 0.0) -> float:
    if isinstance(value, str):
        s = value.strip()
        if s:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                pass
            try:
                dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                pass
    return fallback_mtime


def _run_git(root_dir: Path, args: List[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cmd = ["git", "-c", "core.quotepath=false", "-C", str(root_dir)] + args
    return subprocess.run(cmd, **kwargs)


def _has_zip_slip_risk(entry_name: str) -> bool:
    if not entry_name:
        return False
    if "\x00" in entry_name:
        return True
    if entry_name.startswith(("/", "\\")):
        return True
    if ":" in entry_name:
        return True
    parts = [p for p in re.split(r"[/\\]+", entry_name) if p]
    return any(part == ".." for part in parts)


def _inspect_zip_safe(zip_path: Path) -> Tuple[List[Dict[str, Any]], bool, int, Optional[str]]:
    """Inspect a ZIP archive's central directory without extracting any bytes."""
    entries: List[Dict[str, Any]] = []
    has_risk = False
    total_count = 0
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infolist = zf.infolist()
            total_count = len(infolist)
            for idx, info in enumerate(infolist):
                risk = _has_zip_slip_risk(info.filename)
                if risk:
                    has_risk = True
                if idx < _ZIP_ENTRY_CAP:
                    entries.append(
                        {
                            "name": info.filename,
                            "size": info.file_size,
                            "compressedSize": info.compress_size,
                            "traversalRisk": risk,
                        }
                    )
        return entries, has_risk, total_count, None
    except (zipfile.BadZipFile, OSError) as exc:
        return [], False, 0, str(exc)


# ---------------------------------------------------------------------------
# 1. Staging API
# ---------------------------------------------------------------------------


def _read_staging_require_approval(state_dir: Path) -> bool:
    cfg_path = state_dir / "staging-ayarlar.json"
    with _STATE_LOCK:
        data = _read_json_safe(cfg_path, {})
    if not isinstance(data, dict):
        return False
    return bool(data.get("require_approval", data.get("requireApproval", False)))


def _find_staging_manifest(staging_dir: Path, job_id: str) -> Optional[Tuple[Path, Path, Dict[str, Any]]]:
    if not staging_dir.is_dir() or not job_id:
        return None
    if _SAFE_ID_RE.fullmatch(job_id) and job_id not in (".", ".."):
        direct_dir = staging_dir / job_id
        direct_manifest = direct_dir / "manifest.json"
        if _is_inside(staging_dir, direct_manifest) and direct_manifest.is_file():
            loaded = _read_json_safe(direct_manifest, None)
            if isinstance(loaded, dict):
                return direct_dir, direct_manifest, loaded

    for entry in staging_dir.iterdir():
        if not entry.is_dir():
            continue
        m_path = entry / "manifest.json"
        if not m_path.is_file():
            continue
        loaded = _read_json_safe(m_path, None)
        if not isinstance(loaded, dict):
            continue
        cand_id = str(loaded.get("jobId") or loaded.get("job_id") or entry.name).strip()
        if cand_id == job_id or entry.name == job_id:
            return entry, m_path, loaded
    return None


def _resolve_staging_paths(
    root_dir: Path, staging_dir: Path, job_dir: Path, entry: Dict[str, Any]
) -> Tuple[Optional[Path], Optional[Path], Optional[str]]:
    raw_staged = str(entry.get("staged_path") or entry.get("stagedPath") or "").strip()
    raw_final = str(entry.get("final_path") or entry.get("finalPath") or "").strip()
    if not raw_staged or not raw_final:
        return None, None, "Staging çıktısında staged_path veya final_path eksik."

    p_staged = Path(raw_staged)
    if p_staged.is_absolute():
        staged_resolved = p_staged.resolve()
    else:
        cand_job = (job_dir / p_staged).resolve()
        cand_root = (root_dir / p_staged).resolve()
        staged_resolved = cand_job if cand_job.exists() else cand_root

    p_final = Path(raw_final)
    final_resolved = p_final.resolve() if p_final.is_absolute() else (root_dir / p_final).resolve()

    if not _is_inside(staging_dir, staged_resolved):
        return None, None, f"Geçersiz staged_path (staging dizini dışında): {raw_staged}"
    if not _is_inside(root_dir, final_resolved):
        return None, None, f"Geçersiz final_path (çalışma alanı dışında): {raw_final}"

    return staged_resolved, final_resolved, None


def list_staging(root_dir: Path, state_dir: Path) -> Dict[str, Any]:
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    require_approval = _read_staging_require_approval(state_dir)

    staging_dir = root_dir / ".agent" / "staging"
    sortable: List[Tuple[float, str, Dict[str, Any]]] = []
    if staging_dir.is_dir():
        for job_dir in staging_dir.iterdir():
            if not job_dir.is_dir():
                continue
            manifest_path = job_dir / "manifest.json"
            if not manifest_path.is_file():
                continue
            data = _read_json_safe(manifest_path, None)
            if not isinstance(data, dict):
                continue
            item = dict(data)
            item.setdefault("jobId", str(item.get("job_id") or job_dir.name))
            item.setdefault("status", "pending")
            try:
                mtime = manifest_path.stat().st_mtime
            except OSError:
                mtime = 0.0
            sort_ts = _parse_iso_timestamp(item.get("created_at") or item.get("createdAt"), mtime)
            sortable.append((sort_ts, job_dir.name, item))

    sortable.sort(key=lambda row: (row[0], row[1]), reverse=True)
    items = [row[2] for row in sortable]
    return {"ok": True, "requireApproval": require_approval, "items": items}


def commit_or_update_staging(
    root_dir: Path, state_dir: Path, body: Dict[str, Any]
) -> Tuple[int, Dict[str, Any]]:
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    action = str(body.get("action", "")).strip()
    if action == "set_mode":
        req_val = bool(body.get("requireApproval", body.get("require_approval", False)))
        cfg_path = state_dir / "staging-ayarlar.json"
        with _STATE_LOCK:
            _write_json_atomic(cfg_path, {"require_approval": req_val})
        return 200, {
            "ok": True,
            "requireApproval": req_val,
            "message": f"Onay modu {'açıldı' if req_val else 'kapatıldı'}.",
        }

    if action not in ("approve", "reject"):
        return 400, {"ok": False, "message": f"Bilinmeyen staging işlemi: {action}"}

    job_id = str(body.get("jobId") or body.get("job_id") or "").strip()
    if not job_id:
        return 400, {"ok": False, "message": "jobId belirtilmedi."}

    staging_dir = root_dir / ".agent" / "staging"
    found = _find_staging_manifest(staging_dir, job_id)
    if found is None:
        return 404, {"ok": False, "message": f"Staging işi bulunamadı: {job_id}"}

    job_dir, manifest_path, manifest = found

    if action == "reject":
        manifest["status"] = "rejected"
        manifest["rejected_at"] = _utc_now_iso()
        if bool(body.get("cleanup", False)):
            outputs = manifest.get("outputs")
            if isinstance(outputs, list):
                for entry in outputs:
                    if not isinstance(entry, dict):
                        continue
                    staged_p, _final_p, err = _resolve_staging_paths(root_dir, staging_dir, job_dir, entry)
                    if not err and staged_p is not None and staged_p.is_file():
                        try:
                            staged_p.unlink()
                        except OSError:
                            pass
        with _STATE_LOCK:
            _write_json_atomic(manifest_path, manifest)
        return 200, {
            "ok": True,
            "message": f"Staging işi reddedildi: {job_id}",
            "job": manifest,
        }

    # action == "approve"
    if str(manifest.get("status", "")).lower() == "committed":
        return 409, {"ok": False, "message": f"Staging işi zaten onaylanmış: {job_id}"}

    outputs = manifest.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return 400, {"ok": False, "message": "Staging manifest içinde doğrulanacak çıktı yok."}

    validated_moves: List[Tuple[Path, Path]] = []
    for entry in outputs:
        if not isinstance(entry, dict):
            return 400, {"ok": False, "message": "Geçersiz staging çıktı kaydı."}
        staged_p, final_p, err = _resolve_staging_paths(root_dir, staging_dir, job_dir, entry)
        if err or staged_p is None or final_p is None:
            return 400, {"ok": False, "message": err or "Geçersiz çıktı yolu."}
        if not staged_p.exists() or not staged_p.is_file():
            return 400, {"ok": False, "message": f"Staging dosyası bulunamadı: {staged_p.name}"}
        try:
            size_bytes = staged_p.stat().st_size
        except OSError as exc:
            return 400, {"ok": False, "message": f"Dosya boyutu okunamadı ({staged_p.name}): {exc}"}
        if size_bytes <= _MIN_STAGED_BYTES:
            return 400, {
                "ok": False,
                "message": f"Staging çıktısı çok küçük ({size_bytes} <= {_MIN_STAGED_BYTES} bayt): {staged_p.name}",
            }
        ext = staged_p.suffix.lower()
        if ext == ".md":
            content = _read_text_safe(staged_p)
            if "TAMAMLANDI" not in content:
                return 400, {
                    "ok": False,
                    "message": f"Markdown çıktısı 'TAMAMLANDI' işaretçisi içermiyor: {staged_p.name}",
                }
        elif ext == ".tex":
            content = _read_text_safe(staged_p)
            if r"\end{document}" not in content:
                return 400, {
                    "ok": False,
                    "message": f"LaTeX çıktısı '\\end{{document}}' içermiyor: {staged_p.name}",
                }
        validated_moves.append((staged_p, final_p))

    for staged_p, final_p in validated_moves:
        final_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staged_p), str(final_p))

    manifest["status"] = "committed"
    manifest["committed_at"] = _utc_now_iso()
    with _STATE_LOCK:
        _write_json_atomic(manifest_path, manifest)

    git_committed = False
    git_warning: Optional[str] = None
    if (root_dir / ".git").exists():
        add_proc = _run_git(root_dir, ["add", "-A"])
        if add_proc.returncode != 0:
            git_warning = (add_proc.stderr or add_proc.stdout).strip()
        else:
            diff_proc = _run_git(root_dir, ["diff", "--cached", "--quiet"])
            if diff_proc.returncode != 0:
                course = str(manifest.get("course") or "general").strip()
                target_name = str(
                    manifest.get("target_name")
                    or manifest.get("targetName")
                    or manifest.get("target")
                    or job_id
                ).strip()
                commit_msg = f"auto: {course}/{target_name}"
                commit_proc = _run_git(root_dir, ["commit", "-m", commit_msg])
                if commit_proc.returncode == 0:
                    git_committed = True
                else:
                    git_warning = (commit_proc.stderr or commit_proc.stdout).strip()

    resp: Dict[str, Any] = {
        "ok": True,
        "message": f"Staging onaylandı ve hedefe aktarıldı: {job_id}",
        "job": manifest,
        "gitCommitted": git_committed,
    }
    if git_warning:
        resp["gitWarning"] = git_warning
    return 200, resp


# ---------------------------------------------------------------------------
# 2. Git Log & Rollback API
# ---------------------------------------------------------------------------


def get_git_log(
    root_dir: Path, limit: int = 20, commit_hash: Optional[str] = None
) -> Tuple[int, Dict[str, Any]]:
    root_dir = Path(root_dir).resolve()
    if not (root_dir / ".git").exists():
        return 200, {"ok": True, "initialized": False, "commits": [], "diff": ""}

    if commit_hash is not None and str(commit_hash).strip():
        ch = str(commit_hash).strip()
        if not _HASH_RE.fullmatch(ch):
            return 400, {"ok": False, "message": "Geçersiz commit hash biçimi."}
        proc = _run_git(root_dir, ["show", "--stat", "--patch", "--unified=3", ch])
        if proc.returncode != 0:
            return 404, {"ok": False, "message": f"Commit bulunamadı: {ch}"}
        return 200, {"ok": True, "initialized": True, "commit": ch, "diff": proc.stdout}

    try:
        safe_limit = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        safe_limit = 20

    proc = _run_git(
        root_dir,
        [
            "log",
            "-n",
            str(safe_limit),
            "--pretty=format:%H%x1f%h%x1f%ai%x1f%s",
            "--shortstat",
        ],
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).lower()
        if "does not have any commits yet" in err or "bad default revision" in err:
            return 200, {"ok": True, "initialized": True, "commits": []}
        return 500, {"ok": False, "message": f"Git log okunamadı: {(proc.stderr or proc.stdout).strip()}"}

    commits: List[Dict[str, str]] = []
    current: Optional[Dict[str, str]] = None
    for line in proc.stdout.splitlines():
        if "\x1f" in line:
            parts = line.split("\x1f", 3)
            if len(parts) == 4:
                current = {
                    "hash": parts[0].strip(),
                    "shortHash": parts[1].strip(),
                    "date": parts[2].strip(),
                    "subject": parts[3].strip(),
                    "stat": "",
                }
                commits.append(current)
        elif current is not None and line.strip():
            stat_line = line.strip()
            current["stat"] = f"{current['stat']} {stat_line}".strip() if current["stat"] else stat_line

    return 200, {"ok": True, "initialized": True, "commits": commits}


def revert_git_commit(root_dir: Path, commit_hash: str) -> Tuple[int, Dict[str, Any]]:
    root_dir = Path(root_dir).resolve()
    if not (root_dir / ".git").exists():
        return 400, {"ok": False, "message": "Git deposu başlatılmamış."}

    ch = str(commit_hash or "").strip()
    if not _HASH_RE.fullmatch(ch):
        return 400, {"ok": False, "message": "Geçersiz commit hash biçimi."}

    verify_proc = _run_git(root_dir, ["cat-file", "-e", f"{ch}^{{commit}}"])
    if verify_proc.returncode != 0:
        return 404, {"ok": False, "message": f"Commit bulunamadı: {ch}"}

    status_proc = _run_git(root_dir, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        return 500, {"ok": False, "message": f"Git durum kontrolü başarısız: {status_proc.stderr.strip()}"}

    if status_proc.stdout.strip():
        add_proc = _run_git(root_dir, ["add", "-A"])
        if add_proc.returncode != 0:
            return 409, {
                "ok": False,
                "message": f"Çalışma dizini temizlenemedi: {(add_proc.stderr or add_proc.stdout).strip()}",
            }
        diff_proc = _run_git(root_dir, ["diff", "--cached", "--quiet"])
        if diff_proc.returncode != 0:
            snap_proc = _run_git(root_dir, ["commit", "-m", "auto: pre-revert snapshot"])
            if snap_proc.returncode != 0:
                return 409, {
                    "ok": False,
                    "message": f"Ön kayıt (snapshot) başarısız: {(snap_proc.stderr or snap_proc.stdout).strip()}",
                }

    revert_proc = _run_git(root_dir, ["revert", "--no-edit", ch])
    if revert_proc.returncode != 0:
        _run_git(root_dir, ["revert", "--abort"])
        err_msg = (revert_proc.stderr or revert_proc.stdout).strip()
        return 409, {
            "ok": False,
            "message": f"Geri alma çakışması nedeniyle iptal edildi: {err_msg}",
        }

    return 200, {"ok": True, "message": f"Oturum geri alındı: {ch[:8]}"}


# ---------------------------------------------------------------------------
# 3. Quarantine API
# ---------------------------------------------------------------------------


def _load_quarantine_records(records_path: Path) -> List[Dict[str, Any]]:
    raw = _read_json_safe(records_path, [])
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, dict)]
    if isinstance(raw, dict):
        if isinstance(raw.get("items"), list):
            return [dict(item) for item in raw["items"] if isinstance(item, dict)]
        records: List[Dict[str, Any]] = []
        for k, v in raw.items():
            if isinstance(v, dict):
                rec = dict(v)
                rec.setdefault("filename", str(k))
                records.append(rec)
        return records
    return []


def _record_key_candidates(root_dir: Path, quarantine_dir: Path, rec: Dict[str, Any]) -> List[str]:
    keys: List[str] = []
    for field in ("quarantine_path", "quarantinedPath", "path", "relPath", "quarantineRelPath"):
        val = str(rec.get(field) or "").strip()
        if not val:
            continue
        p = Path(val)
        if not p.is_absolute():
            cand = (root_dir / p) if (p.parts and p.parts[0] == "_Karantina") else (quarantine_dir / p)
        else:
            cand = p
        try:
            norm = str(cand.resolve())
            keys.append(norm.lower() if os.name == "nt" else norm)
        except Exception:
            pass
    return keys


def list_quarantine(root_dir: Path, state_dir: Path) -> Dict[str, Any]:
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    quarantine_dir = (root_dir / "_Karantina").resolve()
    records_path = state_dir / "karantina-kayitlari.json"

    with _STATE_LOCK:
        records = _load_quarantine_records(records_path)

    by_path: Dict[str, Dict[str, Any]] = {}
    by_name: Dict[str, Dict[str, Any]] = {}
    unmatched_records: List[Dict[str, Any]] = []
    for rec in records:
        matched_any_key = False
        for k in _record_key_candidates(root_dir, quarantine_dir, rec):
            by_path[k] = rec
            matched_any_key = True
        fname = str(rec.get("filename") or "").strip()
        if fname:
            by_name[fname.lower() if os.name == "nt" else fname] = rec
        if not matched_any_key and not fname:
            unmatched_records.append(rec)

    matched_record_ids = set()
    items: List[Tuple[float, Dict[str, Any]]] = []

    if quarantine_dir.is_dir():
        for file_path in quarantine_dir.rglob("*"):
            if not file_path.is_file():
                continue
            resolved = file_path.resolve()
            path_key = str(resolved).lower() if os.name == "nt" else str(resolved)
            name_key = resolved.name.lower() if os.name == "nt" else resolved.name

            rec = by_path.get(path_key) or by_name.get(name_key)
            if rec is not None:
                matched_record_ids.add(id(rec))
                item = dict(rec)
            else:
                item = {
                    "reason": "manual_or_untracked",
                    "course": "",
                    "status": "quarantined",
                }

            try:
                st = resolved.stat()
                size_bytes = st.st_size
                mtime = st.st_mtime
            except OSError:
                size_bytes = 0
                mtime = 0.0

            item["filename"] = resolved.name
            item["path"] = str(resolved)
            item["relPath"] = resolved.relative_to(root_dir).as_posix()
            item["quarantineRelPath"] = resolved.relative_to(quarantine_dir).as_posix()
            item["sizeBytes"] = size_bytes
            item["sizeKB"] = round(size_bytes / 1024.0, 1)
            item["existsOnDisk"] = True
            if str(item.get("status") or "").lower() in ("", "deleted", "released"):
                item["status"] = "quarantined"

            is_zip = resolved.suffix.lower() == ".zip"
            item["isZip"] = is_zip
            if is_zip:
                existing_entries = item.get("zipEntries")
                if not isinstance(existing_entries, list) or not existing_entries:
                    entries, has_risk, total_count, zip_err = _inspect_zip_safe(resolved)
                    item["zipEntries"] = entries
                    item["zipEntryCount"] = total_count
                    item["hasTraversalRisk"] = has_risk
                    if zip_err:
                        item["zipError"] = zip_err
                else:
                    item["hasTraversalRisk"] = bool(
                        item.get("hasTraversalRisk")
                        or any(isinstance(e, dict) and e.get("traversalRisk") for e in existing_entries)
                    )
                    item.setdefault("zipEntryCount", len(existing_entries))

            ts = _parse_iso_timestamp(
                item.get("detected_at") or item.get("created_at") or item.get("updated_at"),
                mtime,
            )
            items.append((ts, item))

    for rec in records:
        if id(rec) in matched_record_ids:
            continue
        item = dict(rec)
        item["existsOnDisk"] = False
        ts = _parse_iso_timestamp(
            item.get("updated_at") or item.get("detected_at") or item.get("created_at"),
            0.0,
        )
        items.append((ts, item))

    items.sort(key=lambda pair: (pair[0], str(pair[1].get("filename", ""))), reverse=True)
    return {"ok": True, "items": [pair[1] for pair in items]}


def _resolve_quarantine_target(
    root_dir: Path, quarantine_dir: Path, body: Dict[str, Any]
) -> Tuple[Optional[Path], Optional[str]]:
    raw = str(
        body.get("path")
        or body.get("quarantine_path")
        or body.get("quarantinedPath")
        or body.get("relPath")
        or body.get("quarantineRelPath")
        or body.get("filename")
        or ""
    ).strip()
    if not raw:
        return None, "Karantina dosya yolu belirtilmedi."

    p = Path(raw)
    if p.is_absolute():
        target = p.resolve()
    elif p.parts and p.parts[0] == "_Karantina":
        target = (root_dir / p).resolve()
    else:
        target = (quarantine_dir / p).resolve()

    if not _is_inside(quarantine_dir, target, allow_equal=False):
        return None, "Geçersiz karantina yolu: dosya _Karantina dizini içinde olmalıdır."
    return target, None


def _update_quarantine_record(
    records_path: Path,
    root_dir: Path,
    quarantine_dir: Path,
    target: Path,
    updates: Dict[str, Any],
) -> Dict[str, Any]:
    target_key = str(target.resolve()).lower() if os.name == "nt" else str(target.resolve())
    name_key = target.name.lower() if os.name == "nt" else target.name

    with _STATE_LOCK:
        records = _load_quarantine_records(records_path)
        matched: Optional[Dict[str, Any]] = None
        for rec in records:
            if target_key in _record_key_candidates(root_dir, quarantine_dir, rec):
                matched = rec
                break
            rec_name = str(rec.get("filename") or "").strip()
            if rec_name and (rec_name.lower() if os.name == "nt" else rec_name) == name_key:
                matched = rec
                break

        if matched is None:
            matched = {
                "filename": target.name,
                "path": str(target),
                "relPath": target.relative_to(root_dir).as_posix(),
            }
            records.append(matched)

        matched.update(updates)
        matched["updated_at"] = _utc_now_iso()
        _write_json_atomic(records_path, records)
        return dict(matched)


def act_quarantine(
    root_dir: Path, state_dir: Path, body: Dict[str, Any]
) -> Tuple[int, Dict[str, Any]]:
    root_dir = Path(root_dir).resolve()
    state_dir = Path(state_dir).resolve()
    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    quarantine_dir = (root_dir / "_Karantina").resolve()
    records_path = state_dir / "karantina-kayitlari.json"

    target, err = _resolve_quarantine_target(root_dir, quarantine_dir, body)
    if err or target is None:
        return 400, {"ok": False, "message": err or "Geçersiz karantina yolu."}

    if not target.exists() or not target.is_file():
        return 404, {"ok": False, "message": f"Karantina dosyası bulunamadı: {target.name}"}

    action = str(body.get("action", "")).strip()
    if action == "delete":
        target.unlink()
        rec = _update_quarantine_record(
            records_path,
            root_dir,
            quarantine_dir,
            target,
            {"status": "deleted"},
        )
        return 200, {
            "ok": True,
            "message": f"Karantina dosyası silindi: {target.name}",
            "record": rec,
        }

    if action == "mark_safe":
        force = bool(body.get("force", False))
        if target.suffix.lower() == ".zip":
            _entries, has_risk, _total, zip_err = _inspect_zip_safe(target)
            if zip_err and not force:
                return 400, {
                    "ok": False,
                    "message": f"ZIP arşivi doğrulanamadı: {zip_err}",
                }
            if has_risk and not force:
                return 400, {
                    "ok": False,
                    "message": "Zip Slip yol kaçışı tespit edildi; güvenli işaretlenemez.",
                }

        with _STATE_LOCK:
            existing_records = _load_quarantine_records(records_path)
        rec_course = ""
        target_key = str(target.resolve()).lower() if os.name == "nt" else str(target.resolve())
        name_key = target.name.lower() if os.name == "nt" else target.name
        for rec in existing_records:
            if target_key in _record_key_candidates(root_dir, quarantine_dir, rec) or (
                str(rec.get("filename") or "").strip().lower() == name_key
            ):
                rec_course = str(rec.get("course") or "").strip()
                break

        raw_course = str(body.get("course") or rec_course).strip()
        course = (
            raw_course
            if _SAFE_COURSE_RE.fullmatch(raw_course) and raw_course not in (".", "..")
            else ""
        )

        if course:
            dest_dir = (root_dir / course / "00_Ham_Materyaller" / "Islenmeyi_Bekleyenler").resolve()
        else:
            dest_dir = (root_dir / "_Inceleme_Gerekli").resolve()

        if not _is_inside(root_dir, dest_dir):
            return 400, {"ok": False, "message": "Geçersiz hedef dizin."}

        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / target.name
        if dest_path.exists():
            counter = 1
            while True:
                cand = dest_dir / f"{target.stem}_{counter}{target.suffix}"
                if not cand.exists():
                    dest_path = cand
                    break
                counter += 1

        shutil.move(str(target), str(dest_path))
        rec = _update_quarantine_record(
            records_path,
            root_dir,
            quarantine_dir,
            target,
            {
                "status": "released",
                "course": course,
                "released_path": str(dest_path),
            },
        )
        return 200, {
            "ok": True,
            "message": f"Dosya güvenli işaretlendi ve taşındı: {dest_path.name}",
            "destPath": str(dest_path),
            "record": rec,
        }

    return 400, {"ok": False, "message": f"Bilinmeyen karantina işlemi: {action}"}
