#!/usr/bin/env python3
"""Human-Review Router and Image Pre-Screener (`PIL` + stdlib).

Pre-screens incoming image files (`.png`, `.jpg`, `.jpeg`, `.webp`) for low
resolution, tiny/corrupt payloads, or near-blank/low-contrast content, and
evaluates AI triage confidence and predicted course. Files requiring human
review can be moved to `<workspace>/_Inceleme_Gerekli/` and logged into
`<state-dir>/triyaj-kayitlari.json`.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image, ImageStat

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MIN_IMAGE_BYTES = 8192
MIN_IMAGE_DIM = 250
MIN_GRAY_STDDEV = 8.0
MIN_CONFIDENCE = 0.75
UNKNOWN_COURSES = {"", "belirsiz", "unknown"}
REVIEW_DIR_NAME = "_Inceleme_Gerekli"


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _unique_dest_path(target_dir: Path, file_name: str) -> Path:
    candidate = target_dir / file_name
    if not candidate.exists():
        return candidate
    stem = Path(file_name).stem
    suffix = Path(file_name).suffix
    idx = 1
    while True:
        candidate = target_dir / f"{stem}_{idx}{suffix}"
        if not candidate.exists():
            return candidate
        idx += 1


def _prescreen_image(file_path: Path, file_size: int) -> List[str]:
    reasons: List[str] = []
    if file_size < MIN_IMAGE_BYTES:
        reasons.append("tiny_or_corrupt_image")

    try:
        with Image.open(file_path) as img:
            width, height = img.size
            if width < MIN_IMAGE_DIM or height < MIN_IMAGE_DIM:
                reasons.append("low_resolution")
            gray = img.convert("L")
            stddev = ImageStat.Stat(gray).stddev[0]
            if stddev < MIN_GRAY_STDDEV:
                reasons.append("blank_or_low_contrast")
    except Exception:
        if "tiny_or_corrupt_image" not in reasons:
            reasons.append("tiny_or_corrupt_image")

    return reasons


def _update_triage_log(
    state_dir: Path,
    entry: Dict[str, Any],
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_file = state_dir / "triyaj-kayitlari.json"

    records: List[Dict[str, Any]] = []
    if log_file.is_file():
        try:
            raw = log_file.read_text(encoding="utf-8-sig").strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    records = [r for r in parsed if isinstance(r, dict)]
                elif isinstance(parsed, dict):
                    records = [parsed]
        except Exception:
            records = []

    sig = entry["Signature"]
    records = [r for r in records if r.get("Signature") != sig]
    records.append(entry)
    records = records[-300:]

    log_file.write_text(
        json.dumps(records, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def cmd_check(args: argparse.Namespace) -> int:
    file_path = Path(args.file).resolve()
    if not file_path.is_file():
        err = {
            "error": f"File not found: {file_path}",
            "needs_review": True,
            "reasons": ["file_not_found"],
            "review_path": None,
        }
        print(json.dumps(err, ensure_ascii=False, indent=2))
        return 1

    file_size = file_path.stat().st_size
    reasons: List[str] = []

    if file_path.suffix.lower() in IMAGE_EXTENSIONS:
        reasons.extend(_prescreen_image(file_path, file_size))

    if float(args.confidence) < MIN_CONFIDENCE:
        reasons.append("low_confidence")

    course_clean = (args.course or "").strip()
    if course_clean.lower() in UNKNOWN_COURSES:
        reasons.append("unknown_course")

    # Preserve order while deduplicating
    seen = set()
    unique_reasons: List[str] = []
    for r in reasons:
        if r not in seen:
            seen.add(r)
            unique_reasons.append(r)

    needs_review = len(unique_reasons) > 0
    review_path: Optional[str] = None

    if needs_review and args.move and args.workspace:
        workspace_root = Path(args.workspace).resolve()
        review_dir = workspace_root / REVIEW_DIR_NAME
        review_dir.mkdir(parents=True, exist_ok=True)
        if file_path.parent.resolve() == review_dir.resolve():
            review_path = str(file_path)
        else:
            dest_path = _unique_dest_path(review_dir, file_path.name)
            shutil.move(str(file_path), str(dest_path))
            review_path = str(dest_path.resolve())

    signature = f"{file_path.name}|{file_size}"

    if needs_review and args.state_dir:
        extra_reason = (args.reason or "").strip()
        combined_reason = "; ".join(unique_reasons)
        if extra_reason:
            combined_reason = f"{combined_reason} | {extra_reason}" if combined_reason else extra_reason

        record = {
            "Timestamp": _now_str(),
            "Signature": signature,
            "fileName": file_path.name,
            "FileName": file_path.name,
            "predictedCourse": course_clean,
            "Course": course_clean,
            "confidence": float(args.confidence),
            "needs_review": True,
            "reason": combined_reason,
            "reasons": unique_reasons,
            "reviewPath": review_path,
            "Status": "needs_review",
        }
        _update_triage_log(Path(args.state_dir).resolve(), record)

    output = {
        "needs_review": needs_review,
        "reasons": unique_reasons,
        "review_path": review_path,
        "file_name": file_path.name,
        "signature": signature,
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pre-screen images and route low-confidence triage items to human review."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_check = subparsers.add_parser(
        "check",
        help="Check image quality and AI triage confidence; optionally move to _Inceleme_Gerekli.",
    )
    p_check.add_argument("--file", required=True, help="Path to target file.")
    p_check.add_argument("--workspace", default="", help="Workspace root directory.")
    p_check.add_argument("--state-dir", default="", help="Directory containing triyaj-kayitlari.json.")
    p_check.add_argument("--confidence", type=float, default=1.0, help="AI triage confidence [0.0, 1.0].")
    p_check.add_argument("--course", default="", help="Predicted course code/folder.")
    p_check.add_argument("--reason", default="", help="Optional triage explanation.")
    p_check.add_argument(
        "--move",
        action="store_true",
        help="Move file into <workspace>/_Inceleme_Gerekli/ if needs_review is True.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "check":
        return cmd_check(args)

    parser.error(f"Unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
