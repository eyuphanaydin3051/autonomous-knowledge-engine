"""Rough cut: join the clips in name order under one voice recording and add a subtitle track.

    python kurgu.py <work dir>      reads klipler/, ses/, seslendirme.txt; writes video.mp4, altyazi.srt

Clips fill the length of the voice: images share the time the videos leave over, and the last frame is
held when footage is short. Subtitle times are estimated from line length, not from the sound.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import List

SIZE, FPS = (1920, 1080), 30
IMAGES = {".png", ".jpg", ".jpeg"}
VIDEOS = {".mp4", ".mov", ".mkv", ".webm", ".avi"}
SOUNDS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}


def run(cmd: List[str]) -> str:
    proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode:
        sys.exit(f"{cmd[0]} hatası:\n{proc.stderr[-1500:]}")
    return proc.stdout


def duration(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).strip()
    try:
        return float(out)
    except ValueError:
        sys.exit(f"Süresi okunamadı: {path.name}")


def stamp(seconds: float) -> str:
    ms = round(seconds * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def subtitles(lines: List[str], total: float) -> str:
    chars = sum(map(len, lines))
    out, at = [], 0.0
    for number, line in enumerate(lines, 1):
        end = at + total * len(line) / chars
        out.append(f"{number}\n{stamp(at)} --> {stamp(end)}\n{line}\n")
        at = end
    return "\n".join(out)


def main() -> None:
    work = Path(sys.argv[1])
    clips = sorted(p for p in (work / "klipler").iterdir() if p.suffix.lower() in IMAGES | VIDEOS)
    sounds = sorted(p for p in (work / "ses").iterdir() if p.suffix.lower() in SOUNDS)
    lines = [x.strip() for x in (work / "seslendirme.txt").read_text(encoding="utf-8-sig").splitlines() if x.strip()]
    if not clips:
        sys.exit("klipler/ içinde video veya görsel yok")
    if len(sounds) != 1:
        sys.exit(f"ses/ içinde tek bir ses kaydı olmalı, {len(sounds)} tane var")
    if not lines:
        sys.exit("seslendirme.txt boş")

    total = duration(sounds[0])
    lengths = {p: duration(p) for p in clips if p.suffix.lower() in VIDEOS}
    images = len(clips) - len(lengths)
    still = max((total - sum(lengths.values())) / images, 2.0) if images else 0.0

    cmd = ["ffmpeg", "-y", "-v", "error"]
    for path in clips:
        if path not in lengths:
            cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{still:.3f}"]
        cmd += ["-i", str(path)]
    srt = work / "altyazi.srt"
    srt.write_text(subtitles(lines, total), encoding="utf-8")
    cmd += ["-i", str(sounds[0]), "-i", str(srt)]

    width, height = SIZE
    chains = [f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
              f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS},format=yuv420p[v{i}]"
              for i in range(len(clips))]
    joined = "".join(f"[v{i}]" for i in range(len(clips)))
    chains.append(f"{joined}concat=n={len(clips)}:v=1:a=0,tpad=stop_mode=clone:stop_duration={total:.3f}[video]")
    n = len(clips)
    cmd += ["-filter_complex", ";".join(chains), "-map", "[video]", "-map", f"{n}:a:0", "-map", f"{n + 1}:s:0",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-c:a", "aac", "-b:a", "192k",
            "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "48000", "-c:s", "mov_text",
            "-metadata:s:s:0", "language=tur", "-t", f"{total:.3f}", "-movflags", "+faststart",
            str(work / "video.mp4")]
    run(cmd)
    print(f"{len(clips)} klip, {total:.1f} sn")


if __name__ == "__main__":
    main()
