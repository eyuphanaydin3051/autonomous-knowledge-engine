#!/usr/bin/env python3
"""Course Deadline Manager and Pure-Stdlib ICS VEVENT Parser for AKE.

Reads `<workspace>/deadlines.json` and scans `<workspace>/*.ics` and
`<state_dir>/*.ics` for calendar deadlines, supporting `list`, `add`, and `import-ics`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

_GENERIC_COURSE_RE = re.compile(r"\b([A-Za-z]{2,6})[\s_\-]?(\d{3})\b")


def _read_text_safe(path: Path) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ""


def _read_json_array(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    raw = _read_text_safe(path).strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    except Exception:
        pass
    return []


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp_path), str(path))


def _read_workspace_config(workspace: Path) -> Dict[str, Any]:
    for ws_file in (workspace / ".agent" / "config" / "workspace.json", workspace / "workspace.json"):
        if ws_file.is_file():
            try:
                data = json.loads(_read_text_safe(ws_file))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
    return {}


def _local_tz():
    return datetime.now().astimezone().tzinfo or timezone.utc


def _resolve_tzid(tzid: Optional[str]):
    if not tzid:
        return _local_tz()
    if tzid.upper() in ("UTC", "Z", "GMT"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+

        return ZoneInfo(tzid)
    except Exception:
        return _local_tz()


def parse_datetime_value(raw: str, tzid: Optional[str] = None) -> datetime:
    """Parse ISO-8601 or ICS datetime/date string into a timezone-aware datetime."""
    s = (raw or "").strip()
    if not s:
        raise ValueError("Empty date/time value")

    # ICS basic formats: YYYYMMDDTHHMMSSZ, YYYYMMDDTHHMMSS, YYYYMMDD
    m_ics_dt = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z)?", s)
    if m_ics_dt:
        y, mo, d, hh, mm, ss, zulu = m_ics_dt.groups()
        tz = timezone.utc if zulu else _resolve_tzid(tzid)
        return datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), tzinfo=tz)

    m_ics_date = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if m_ics_date:
        y, mo, d = m_ics_date.groups()
        return datetime(int(y), int(mo), int(d), 23, 59, 59, tzinfo=_resolve_tzid(tzid))

    # ISO-8601 date-only: YYYY-MM-DD
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        y, mo, d = (int(part) for part in s.split("-"))
        return datetime(y, mo, d, 23, 59, 59, tzinfo=_local_tz())

    # ISO-8601 datetime
    iso_s = s[:-1] + "+00:00" if s.endswith("Z") else s
    try:
        dt = datetime.fromisoformat(iso_s)
    except ValueError:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_resolve_tzid(tzid))
    return dt


def _format_iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def detect_course(text: str, ws_cfg: Dict[str, Any]) -> str:
    """Detect course code using `workspace.json` `course_aliases` or regex fallback."""
    aliases = ws_cfg.get("course_aliases")
    if isinstance(aliases, dict):
        for course_name, pattern in aliases.items():
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                if re.search(pattern, text):
                    return str(course_name)
            except re.error:
                continue

    courses = ws_cfg.get("courses")
    if isinstance(courses, list):
        for c in courses:
            cs = str(c).strip()
            if not cs:
                continue
            pattern = re.escape(cs).replace("_", r"[\s_\-]?")
            if re.search(rf"(?i)\b{pattern}\b", text):
                return cs

    m = _GENERIC_COURSE_RE.search(text)
    if m:
        return f"{m.group(1).upper()}_{m.group(2)}"

    return "General"


def _unescape_ics_text(val: str) -> str:
    val = val.replace("\\n", " ").replace("\\N", " ")
    val = val.replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    return re.sub(r"\s+", " ", val).strip()


def _unfold_ics_lines(raw_text: str) -> List[str]:
    unfolded = re.sub(r"\r?\n[ \t]", "", raw_text)
    return unfolded.splitlines()


def parse_ics_vevents(ics_path: Path, ws_cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Pure-stdlib parser for VEVENT blocks inside an `.ics` file."""
    raw = _read_text_safe(ics_path)
    if not raw:
        return []

    events: List[Dict[str, Any]] = []
    in_event = False
    props: Dict[str, Tuple[Dict[str, str], str]] = {}

    for line in _unfold_ics_lines(raw):
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VEVENT":
            in_event = True
            props = {}
            continue
        if upper == "END:VEVENT":
            if in_event:
                ev = _vevent_to_deadline(props, ics_path, ws_cfg)
                if ev is not None:
                    events.append(ev)
            in_event = False
            props = {}
            continue
        if not in_event or ":" not in stripped:
            continue

        key_part, val_part = stripped.split(":", 1)
        segments = key_part.split(";")
        prop_name = segments[0].strip().upper()
        params: Dict[str, str] = {}
        for seg in segments[1:]:
            if "=" in seg:
                pk, pv = seg.split("=", 1)
                params[pk.strip().upper()] = pv.strip().strip('"')
        props[prop_name] = (params, val_part.strip())

    return events


def _vevent_to_deadline(
    props: Dict[str, Tuple[Dict[str, str], str]],
    ics_path: Path,
    ws_cfg: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    summary = _unescape_ics_text(props["SUMMARY"][1]) if "SUMMARY" in props else ""
    if not summary:
        summary = ics_path.stem

    due_prop: Optional[Tuple[Dict[str, str], str]] = None
    for field_name in ("DUE", "DTSTART", "DTEND"):
        if field_name in props and props[field_name][1]:
            due_prop = props[field_name]
            break
    if due_prop is None:
        return None

    params, raw_dt = due_prop
    try:
        dt = parse_datetime_value(raw_dt, tzid=params.get("TZID"))
    except ValueError:
        return None

    desc = _unescape_ics_text(props["DESCRIPTION"][1]) if "DESCRIPTION" in props else ""
    categories = _unescape_ics_text(props["CATEGORIES"][1]) if "CATEGORIES" in props else ""
    uid = props["UID"][1].strip() if "UID" in props else ""

    course_hint = " ".join(part for part in (summary, desc, categories, ics_path.stem) if part)
    course = detect_course(course_hint, ws_cfg)
    due_iso = _format_iso(dt)

    if uid:
        item_id = f"ics_{hashlib.sha1(uid.encode('utf-8')).hexdigest()[:12]}"
    else:
        sig = f"{course}|{summary}|{due_iso}"
        item_id = f"ics_{hashlib.sha1(sig.encode('utf-8')).hexdigest()[:12]}"

    return {
        "id": item_id,
        "course": course,
        "title": summary,
        "due_iso": due_iso,
        "notes": desc,
        "source": ics_path.name,
    }


def _deadlines_json_path(workspace: Path) -> Path:
    cfg_dir = workspace / ".agent" / "config"
    cfg_cand = cfg_dir / "deadlines.json"
    root_cand = workspace / "deadlines.json"
    if cfg_cand.is_file() or (cfg_dir.is_dir() and not root_cand.is_file()):
        return cfg_cand
    return root_cand


def _make_deadline_id(course: str, title: str, due_iso: str) -> str:
    seed = f"{course}|{title}|{due_iso}|{datetime.now(timezone.utc).timestamp()}"
    return "dl_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def add_deadline(
    workspace: Path,
    course: str,
    title: str,
    due_raw: str,
    notes: str = "",
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Add a deadline entry to `<workspace>/deadlines.json`."""
    _ = state_dir
    ws = workspace.resolve()
    dt = parse_datetime_value(due_raw)
    due_iso = _format_iso(dt)
    json_path = _deadlines_json_path(ws)
    items = _read_json_array(json_path)

    entry = {
        "id": _make_deadline_id(course, title, due_iso),
        "course": course.strip() or "General",
        "title": title.strip(),
        "due_iso": due_iso,
        "notes": notes.strip(),
    }
    items.append(entry)
    _write_json_atomic(json_path, items)
    return {"ok": True, "added": entry, "total": len(items)}


def delete_deadline(
    workspace: Path,
    deadline_id: str,
    state_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Delete a deadline entry by id from `<workspace>/deadlines.json`."""
    _ = state_dir
    ws = workspace.resolve()
    json_path = _deadlines_json_path(ws)
    items = _read_json_array(json_path)
    target_id = str(deadline_id or "").strip()
    remaining = [it for it in items if str(it.get("id", "")).strip() != target_id]
    removed = len(remaining) < len(items)
    if removed:
        _write_json_atomic(json_path, remaining)
    return {
        "ok": removed,
        "deleted": target_id,
        "total": len(remaining),
        "message": f"Teslim tarihi silindi: {target_id}" if removed else f"Teslim tarihi bulunamadı: {target_id}",
    }


def import_ics_file(workspace: Path, ics_path: Path) -> Dict[str, Any]:
    """Import VEVENT entries from an `.ics` file into `<workspace>/deadlines.json`."""
    ws = workspace.resolve()
    ics = ics_path.resolve()
    if not ics.is_file():
        return {"ok": False, "error": f"ICS file not found: {ics}", "imported": 0, "skipped_duplicates": 0, "total": 0}

    ws_cfg = _read_workspace_config(ws)
    parsed = parse_ics_vevents(ics, ws_cfg)
    json_path = _deadlines_json_path(ws)
    items = _read_json_array(json_path)

    existing_ids = {str(it.get("id", "")) for it in items}
    existing_sigs = {
        (
            str(it.get("title", "")).strip().lower(),
            str(it.get("due_iso", "")).strip(),
        )
        for it in items
    }

    imported = 0
    skipped = 0
    for ev in parsed:
        sig = (ev["title"].strip().lower(), ev["due_iso"].strip())
        if ev["id"] in existing_ids or sig in existing_sigs:
            skipped += 1
            continue
        entry = {
            "id": ev["id"],
            "course": ev["course"],
            "title": ev["title"],
            "due_iso": ev["due_iso"],
            "notes": ev.get("notes", ""),
        }
        items.append(entry)
        existing_ids.add(ev["id"])
        existing_sigs.add(sig)
        imported += 1

    _write_json_atomic(json_path, items)
    return {
        "ok": True,
        "imported": imported,
        "skipped_duplicates": skipped,
        "total": len(items),
    }


def list_deadlines(
    workspace: Path,
    state_dir: Optional[Path] = None,
    urgent_hours: float = 72.0,
) -> Dict[str, Any]:
    """Aggregate and rank deadlines from `deadlines.json` and `.ics` files."""
    ws = workspace.resolve()
    ws_cfg = _read_workspace_config(ws)

    raw_items: List[Dict[str, Any]] = []
    for item in _read_json_array(_deadlines_json_path(ws)):
        copy = dict(item)
        copy.setdefault("source", "deadlines.json")
        raw_items.append(copy)

    # Scan <workspace>/*.ics and <state_dir>/*.ics
    ics_dirs: List[Path] = [ws]
    if state_dir is not None:
        ics_dirs.append(state_dir.resolve())
    else:
        default_state = ws / ".agent" / "scripts"
        if default_state.is_dir():
            ics_dirs.append(default_state.resolve())

    seen_ics_paths = set()
    for d in ics_dirs:
        if not d.is_dir():
            continue
        for ics_file in sorted(d.glob("*.ics")):
            resolved_ics = str(ics_file.resolve())
            if resolved_ics in seen_ics_paths:
                continue
            seen_ics_paths.add(resolved_ics)
            raw_items.extend(parse_ics_vevents(ics_file, ws_cfg))

    now_utc = datetime.now(timezone.utc)
    dedup_seen = set()
    results: List[Dict[str, Any]] = []

    for item in raw_items:
        due_raw = str(item.get("due_iso", "")).strip()
        if not due_raw:
            continue
        try:
            due_dt = parse_datetime_value(due_raw)
        except ValueError:
            continue

        due_iso = _format_iso(due_dt)
        title = str(item.get("title", "")).strip()
        course = str(item.get("course", "")).strip() or "General"
        item_id = str(item.get("id", "")).strip()

        sig = (title.lower(), due_iso)
        if (item_id and ("id", item_id) in dedup_seen) or ("sig", sig) in dedup_seen:
            continue
        if item_id:
            dedup_seen.add(("id", item_id))
        dedup_seen.add(("sig", sig))

        hours_remaining = round((due_dt.astimezone(timezone.utc) - now_utc).total_seconds() / 3600.0, 2)
        overdue = hours_remaining < 0
        urgent = -12.0 <= hours_remaining <= float(urgent_hours)

        results.append(
            {
                "id": item_id or _make_deadline_id(course, title, due_iso),
                "course": course,
                "title": title,
                "due_iso": due_iso,
                "notes": str(item.get("notes", "")).strip(),
                "source": str(item.get("source", "deadlines.json")),
                "hours_remaining": hours_remaining,
                "urgent": urgent,
                "overdue": overdue,
            }
        )

    results.sort(key=lambda r: r["hours_remaining"])
    urgent_count = sum(1 for r in results if r["urgent"])
    overdue_count = sum(1 for r in results if r["overdue"])

    return {
        "ok": True,
        "count": len(results),
        "urgent_count": urgent_count,
        "overdue_count": overdue_count,
        "deadlines": results,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Course Deadline Manager and ICS Calendar Importer."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List and evaluate upcoming/overdue deadlines.")
    p_list.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_list.add_argument("--state-dir", default=None, help="Optional state directory for .ics files.")
    p_list.add_argument(
        "--urgent-hours", type=float, default=72.0, help="Urgent threshold in hours."
    )
    p_list.add_argument("--json", action="store_true", help="Output JSON.")

    p_add = sub.add_parser("add", help="Add a deadline to deadlines.json.")
    p_add.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_add.add_argument("--state-dir", default=None, help="Optional state directory.")
    p_add.add_argument("--course", required=True, help="Course code.")
    p_add.add_argument("--title", required=True, help="Deadline title.")
    p_add.add_argument("--due", "--due-iso", dest="due", required=True, help="Due date/time in ISO-8601 format.")
    p_add.add_argument("--notes", default="", help="Optional notes.")
    p_add.add_argument("--json", action="store_true", help="Output JSON.")

    p_del = sub.add_parser("delete", help="Delete a deadline by id.")
    p_del.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_del.add_argument("--state-dir", default=None, help="Optional state directory.")
    p_del.add_argument("--id", required=True, help="Deadline entry ID.")
    p_del.add_argument("--json", action="store_true", help="Output JSON.")

    p_imp = sub.add_parser("import-ics", help="Import VEVENTs from an .ics file.")
    p_imp.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_imp.add_argument("--ics", required=True, help="Path to .ics calendar file.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    workspace = Path(args.workspace)

    if args.command == "list":
        sd = Path(args.state_dir) if args.state_dir else None
        res = list_deadlines(workspace, state_dir=sd, urgent_hours=args.urgent_hours)
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            if not res["deadlines"]:
                print("No deadlines found.")
            for d in res["deadlines"]:
                flag = "OVERDUE" if d["overdue"] else ("URGENT" if d["urgent"] else "OK")
                print(
                    f"[{flag}] {d['course']} | {d['title']} | due={d['due_iso']} "
                    f"({d['hours_remaining']}h)"
                )
        return 0

    if args.command == "add":
        sd = Path(args.state_dir) if args.state_dir else None
        res = add_deadline(workspace, args.course, args.title, args.due, notes=args.notes, state_dir=sd)
        print(json.dumps(res, ensure_ascii=False))
        return 0

    if args.command == "delete":
        sd = Path(args.state_dir) if args.state_dir else None
        res = delete_deadline(workspace, args.id, state_dir=sd)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.command == "import-ics":
        res = import_ics_file(workspace, Path(args.ics))
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
