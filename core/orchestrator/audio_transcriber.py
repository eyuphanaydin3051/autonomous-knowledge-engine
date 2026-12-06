#!/usr/bin/env python3
"""Optional Local Audio/Video Transcriber using faster-whisper for AKE.

Safely degrades with exit code 0 and a structured JSON skip payload if
`faster_whisper` is not installed in the Python environment.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

SUPPORTED_EXTENSIONS = {".m4a", ".mp3", ".mp4", ".wav"}


def _read_workspace_config(workspace: Path) -> Dict[str, Any]:
    for ws_file in (workspace / ".agent" / "config" / "workspace.json", workspace / "workspace.json"):
        if ws_file.is_file():
            try:
                data = json.loads(ws_file.read_text(encoding="utf-8-sig"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}
    return {}


def _detect_course(audio_path: Path, workspace: Path) -> str:
    ws_cfg = _read_workspace_config(workspace)
    try:
        rel_parts = audio_path.resolve().relative_to(workspace.resolve()).parts
        if len(rel_parts) >= 2 and not rel_parts[0].startswith("."):
            return rel_parts[0]
    except Exception:
        pass

    aliases = ws_cfg.get("course_aliases")
    if isinstance(aliases, dict):
        for course_name, pattern in aliases.items():
            if not isinstance(pattern, str) or not pattern:
                continue
            try:
                if re.search(pattern, audio_path.name):
                    return str(course_name)
            except re.error:
                continue

    return "General"


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def transcribe_audio(
    audio_path: Path,
    workspace: Path,
    course: Optional[str] = None,
    model_size: str = "base",
) -> Tuple[int, Dict[str, Any]]:
    """Transcribe an audio/video file if `faster_whisper` is available."""
    if importlib.util.find_spec("faster_whisper") is None:
        return 0, {
            "ok": False,
            "skipped": True,
            "reason": "faster_whisper_not_installed",
        }

    src = audio_path.resolve()
    ws = workspace.resolve()
    if not src.is_file():
        return 1, {"ok": False, "error": f"Audio file not found: {src}"}

    if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        return 1, {
            "ok": False,
            "error": f"Unsupported extension '{src.suffix}'. Supported: {sorted(SUPPORTED_EXTENSIONS)}",
        }

    target_course = (course or "").strip() or _detect_course(src, ws)
    out_path = ws / ".agent" / "md-cache" / target_course / f"{src.stem}_audio.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    from faster_whisper import WhisperModel  # type: ignore

    try:
        model = WhisperModel(model_size, device="auto", compute_type="default")
    except Exception:
        model = WhisperModel(model_size, device="cpu", compute_type="int8")

    segments_iter, info = model.transcribe(str(src), beam_size=5)
    lines = [
        f"# Audio Transcript: {src.name}",
        "",
        f"- **Course:** {target_course}",
        f"- **Model:** {model_size}",
        f"- **Language:** {getattr(info, 'language', 'unknown')}",
        "",
    ]

    seg_count = 0
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        ts = _format_timestamp(float(seg.start))
        lines.append(f"- **[{ts}]** {text}")
        seg_count += 1

    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")

    return 0, {
        "ok": True,
        "out_path": str(out_path),
        "course": target_course,
        "segments": seg_count,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Optional faster-whisper audio transcriber for AKE."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_tr = sub.add_parser("transcribe", help="Transcribe an audio/video file.")
    p_tr.add_argument("--file", required=True, help="Path to audio/video file.")
    p_tr.add_argument("--workspace", required=True, help="Workspace root directory.")
    p_tr.add_argument("--course", default=None, help="Optional course name.")
    p_tr.add_argument("--model", default="base", help="Whisper model size (default: base).")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "transcribe":
        code, payload = transcribe_audio(
            Path(args.file),
            Path(args.workspace),
            course=args.course,
            model_size=args.model,
        )
        print(json.dumps(payload, ensure_ascii=False))
        return code

    return 1


if __name__ == "__main__":
    sys.exit(main())
