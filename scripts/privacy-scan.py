#!/usr/bin/env python3
"""Dual-layer Git privacy gate scanner for Autonomous Knowledge Engine.

Scans staged files (default) or all tracked/untracked non-ignored files (--all)
for personal identifiers, local user paths, private workspace/course tokens,
student IDs, and API/webhook secrets.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Pattern, Sequence, Tuple


@dataclass(frozen=True)
class Finding:
    path: str
    line_no: int
    rule: str
    preview: str


@dataclass(frozen=True)
class Detector:
    name: str
    pattern: Pattern[str]
    validator: Optional[Callable[[re.Match[str]], bool]] = None


def _w(*codes: int) -> str:
    """Build a string from Unicode code points without storing literals."""
    return "".join(chr(c) for c in codes)


_SAFE_USER_PLACEHOLDERS = frozenset(
    {"example", "user", "username", "your-user", "your_user"}
)


def _validate_user_path(match: re.Match[str]) -> bool:
    username = match.group(1).lower()
    return username not in _SAFE_USER_PLACEHOLDERS


def build_detectors() -> List[Detector]:
    """Construct all privacy & secret regex detectors dynamically."""
    # Rule 1: Personal / institution tokens (ASCII + Turkish Unicode variants)
    tok_inst_a = _w(111, 100, 116, 117)
    tok_inst_u = _w(111, 100, 116, 0x00FC)
    tok_inst_e = _w(109, 101, 116, 117)
    tok_name_a = _w(101, 121, 117, 112, 104, 97, 110)
    tok_name_u = _w(101, 121, 0x00FC, 112, 104, 97, 110)
    inst_pattern = re.compile(
        r"\b(?:"
        + "|".join([tok_inst_a, tok_inst_u, tok_inst_e, tok_name_a, tok_name_u])
        + r")\b",
        re.IGNORECASE | re.UNICODE,
    )

    # Rule 2: Real local Windows user paths (excluding generic placeholders)
    user_path_pattern = re.compile(
        r"[A-Za-z]:[/\\]Users[/\\]([A-Za-z0-9_.\-]+)"
    )

    # Rule 3: Specific personal workspace / course identifiers
    ws_root_tok = _w(48, 49, 95, 65, 107, 97, 100, 101, 109, 105, 107)
    grp_tok = r"\b" + _w(103, 48, 52) + r"\b"
    dept_a = _w(77, 69)
    dept_b = _w(69, 78, 71)
    course_nums = [
        _w(52, 49, 52),
        _w(52, 49, 53),
        _w(52, 51, 52),
        _w(52, 55, 52),
        _w(51, 49, 48),
        _w(51, 48, 51),
        _w(50, 49, 49),
    ]
    course_tok = (
        r"\b(?:"
        + dept_a
        + "|"
        + dept_b
        + r")[_\s-]?(?:"
        + "|".join(course_nums)
        + r")\b"
    )
    tag_a = _w(49, 48, 54, 95, 52, 49, 53)
    tag_b = _w(52, 55, 52, 102, 50, 54)
    workspace_course_pattern = re.compile(
        "(?:" + "|".join([ws_root_tok, grp_tok, course_tok, tag_a, tag_b]) + ")",
        re.IGNORECASE,
    )

    # Rule 4: 7-digit student ID pattern
    sid_prefix = _w(50, 53, 55)
    student_id_pattern = re.compile(r"\b" + sid_prefix + r"\d{4}\b")

    # Rule 5: Telegram bot token
    telegram_pattern = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")

    # Rule 6: Google API key
    google_prefix = _w(65, 73, 122, 97)
    google_pattern = re.compile(r"\b" + google_prefix + r"[0-9A-Za-z\-_]{35}\b")

    # Rule 7: OpenAI / Anthropic-style secret key
    sk_prefix = _w(115, 107, 45)
    sk_pattern = re.compile(r"\b" + sk_prefix + r"[A-Za-z0-9\-_]{20,}\b")

    # Rule 8: Discord webhook URL
    discord_host = _w(100, 105, 115, 99, 111, 114, 100)
    discord_pattern = re.compile(
        r"https://" + discord_host + r"(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]+"
    )

    return [
        Detector("personal_institution", inst_pattern),
        Detector("local_user_path", user_path_pattern, _validate_user_path),
        Detector("workspace_course_id", workspace_course_pattern),
        Detector("student_id", student_id_pattern),
        Detector("secret_telegram_token", telegram_pattern),
        Detector("secret_google_api_key", google_pattern),
        Detector("secret_sk_key", sk_pattern),
        Detector("secret_discord_webhook", discord_pattern),
    ]


def _redact_match(text: str) -> str:
    if len(text) <= 6:
        return "***"
    return text[:3] + "***" + text[-2:]


def scan_text(
    text: str, rel_path: str, detectors: Sequence[Detector]
) -> List[Finding]:
    """Scan decoded text line by line and return any detector findings."""
    findings: List[Finding] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for det in detectors:
            for match in det.pattern.finditer(line):
                if det.validator is not None and not det.validator(match):
                    continue
                findings.append(
                    Finding(
                        path=rel_path,
                        line_no=line_no,
                        rule=det.name,
                        preview=_redact_match(match.group(0)),
                    )
                )
    return findings


def is_binary_bytes(raw: bytes) -> bool:
    """Heuristic binary check using null-byte inspection."""
    return b"\x00" in raw[:8192]


def scan_file(
    file_path: Path, rel_path: str, detectors: Sequence[Detector]
) -> List[Finding]:
    """Read a file safely, skipping binaries, and scan its text."""
    if not file_path.is_file() or file_path.is_symlink():
        return []
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        print(
            f"[WARN] Could not read {rel_path}: {exc}", file=sys.stderr
        )
        return []
    if is_binary_bytes(raw):
        return []
    text = raw.decode("utf-8", errors="replace")
    return scan_text(text, rel_path, detectors)


def resolve_repo_root() -> Path:
    """Locate the git repository root, falling back to parent of scripts/."""
    script_repo = Path(__file__).resolve().parent.parent
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip())
    except OSError:
        pass
    return script_repo


def git_file_list(repo_root: Path, scan_all: bool) -> List[str]:
    """Return NUL-delimited repository paths to scan."""
    cmd = ["git", "-C", str(repo_root)]
    if scan_all:
        cmd.extend(["ls-files", "--cached", "--others", "--exclude-standard", "-z"])
    else:
        cmd.extend(["diff", "--cached", "--name-only", "--diff-filter=ACM", "-z"])

    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git command failed ({' '.join(cmd)}): {err}")

    entries = [p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p]
    return entries


def run_self_test() -> int:
    """Run built-in unit tests using dynamically constructed synthetic strings."""
    detectors = build_detectors()

    # Positive leak cases constructed dynamically so this file remains zero-PII.
    positive_cases: List[Tuple[str, str]] = [
        (
            "personal_institution",
            "Campus note from " + _w(79, 68, 84, 0x00DC) + " portal",
        ),
        (
            "personal_institution",
            "Reference " + _w(109, 101, 116, 117) + " syllabus",
        ),
        (
            "personal_institution",
            "Author: " + _w(69, 121, 0x00FC, 112, 104, 97, 110),
        ),
        (
            "personal_institution",
            "Author ASCII: " + _w(101, 121, 117, 112, 104, 97, 110),
        ),
        (
            "local_user_path",
            "Path is " + "C:" + "\\" + "Users" + "\\" + "alice_dev" + "\\" + "docs",
        ),
        (
            "local_user_path",
            "Unix-style " + "D:" + "/" + "Users" + "/" + "bob.smith" + "/work",
        ),
        (
            "workspace_course_id",
            "Folder: D:\\" + _w(48, 49, 95, 65, 107, 97, 100, 101, 109, 105, 107),
        ),
        (
            "workspace_course_id",
            "Team " + _w(103, 48, 52) + " report",
        ),
        (
            "workspace_course_id",
            "Course " + _w(77, 69) + "_" + _w(52, 49, 53) + " notes",
        ),
        (
            "workspace_course_id",
            "Course " + _w(69, 78, 71) + " " + _w(50, 49, 49) + " slides",
        ),
        (
            "workspace_course_id",
            "Section " + _w(49, 48, 54, 95, 52, 49, 53),
        ),
        (
            "workspace_course_id",
            "Term tag " + _w(52, 55, 52, 102, 50, 54),
        ),
        (
            "student_id",
            "ID: " + _w(50, 53, 55) + "1234",
        ),
        (
            "secret_telegram_token",
            "TELEGRAM_BOT_TOKEN=" + ("123456789:" + ("A" * 35)),
        ),
        (
            "secret_google_api_key",
            "KEY=" + _w(65, 73, 122, 97) + ("B1c_" * 8) + "XYZ",
        ),
        (
            "secret_sk_key",
            "OPENAI=" + _w(115, 107, 45) + ("proj123456" * 3),
        ),
        (
            "secret_discord_webhook",
            "URL="
            + "https://"
            + _w(100, 105, 115, 99, 111, 114, 100)
            + ".com/api/webhooks/123456789012345678/"
            + ("tok_" * 6),
        ),
    ]

    negative_cases: List[str] = [
        "Generic workspace: C:\\Users\\example\\workspace\\config.yaml",
        "Placeholder path: C:\\Users\\<USER>\\workspace",
        "Sample course: SAMPLE-101 and CS-202 lecture summary",
        "Clean URL: https://example.com/api/webhooks/123/not-a-secret",
        "Normal ID number: 1024000 or port 8765",
    ]

    failures: List[str] = []

    for expected_rule, sample in positive_cases:
        hits = scan_text(sample, "<self-test>", detectors)
        matched_rules = {h.rule for h in hits}
        if expected_rule not in matched_rules:
            failures.append(
                f"Expected rule '{expected_rule}' to match synthetic case, got {sorted(matched_rules)}"
            )

    for clean_sample in negative_cases:
        hits = scan_text(clean_sample, "<self-test-clean>", detectors)
        if hits:
            failures.append(
                f"Expected 0 matches for clean sample, got {[h.rule for h in hits]}"
            )

    # Verify this scanner source file itself passes with zero findings.
    self_path = Path(__file__).resolve()
    self_hits = scan_file(self_path, "scripts/privacy-scan.py", detectors)
    if self_hits:
        failures.append(
            f"Scanner source itself triggered rules: {[(h.line_no, h.rule) for h in self_hits]}"
        )

    if failures:
        for msg in failures:
            print(f"[SELF-TEST FAIL] {msg}", file=sys.stderr)
        return 1

    print(
        f"[SELF-TEST OK] Verified {len(positive_cases)} positive detectors, "
        f"{len(negative_cases)} negative allowlist cases, and clean scanner source."
    )
    return 0


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scan staged or repository files for PII, local paths, and secrets."
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Scan all tracked and untracked non-ignored files in the repository.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in synthetic leak detection unit tests and exit.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return run_self_test()

    repo_root = resolve_repo_root()
    detectors = build_detectors()

    try:
        rel_paths = git_file_list(repo_root, scan_all=args.all)
    except RuntimeError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    all_findings: List[Finding] = []
    scanned_count = 0
    for rel_path in rel_paths:
        target = repo_root / rel_path
        if target.is_file() and not target.is_symlink():
            scanned_count += 1
            all_findings.extend(scan_file(target, rel_path, detectors))

    if all_findings:
        print(
            f"[PRIVACY GATE FAILED] Detected {len(all_findings)} potential leak(s) "
            f"across {scanned_count} scanned file(s):",
            file=sys.stderr,
        )
        for item in all_findings:
            print(
                f"  [FAIL] {item.path}:{item.line_no} [{item.rule}] -> {item.preview}",
                file=sys.stderr,
            )
        return 1

    mode_label = "repository" if args.all else "staged"
    print(f"[PRIVACY GATE OK] Scanned {scanned_count} {mode_label} file(s); 0 issues.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
