"""Load and validate a profile (`profile.yaml`), the only place that holds domain knowledge."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Set

import yaml

STAGE_TYPES = ("agent", "command", "manual")
PERMISSIONS = ("edits", "full")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


class ProfileError(ValueError):
    """The profile is missing something or contradicts itself."""


@dataclass
class Stage:
    id: str
    title: str
    type: str
    prompt: str = ""
    skill: str = ""
    model: str = ""
    command: List[str] = field(default_factory=list)
    requires: List[str] = field(default_factory=list)
    outputs: List[str] = field(default_factory=list)
    approval: bool = False
    permissions: str = "edits"
    timeout_min: float = 30


@dataclass
class JobType:
    id: str
    title: str
    watch: str
    unit: str
    extensions: List[str]
    pattern: str
    output: str
    publish: List[str]
    stages: List[Stage]


@dataclass
class Profile:
    name: str
    title: str
    root: Path
    instructions: str
    job_types: List[JobType]

    def job_type(self, type_id: str) -> Optional[JobType]:
        return next((t for t in self.job_types if t.id == type_id), None)

    def skill_text(self, skill: str) -> str:
        return (self.root / "skills" / skill / "SKILL.md").read_text(encoding="utf-8-sig")


def _need(cond: bool, where: str, msg: str) -> None:
    if not cond:
        raise ProfileError(f"{where}: {msg}")


def _known(raw: Dict[str, Any], allowed: Set[str], where: str) -> None:
    extra = sorted(str(k) for k in set(raw) - allowed)
    _need(not extra, where, f"bilinmeyen alan: {', '.join(extra)}")


def _str_list(raw: Any, where: str) -> List[str]:
    if raw is None:
        return []
    _need(isinstance(raw, list), where, "liste olmalı")
    return [str(x) for x in raw]


def _relative(value: str, where: str) -> str:
    path = PurePosixPath(value.replace("\\", "/"))
    _need(bool(value) and not path.is_absolute() and ".." not in path.parts and ":" not in value,
          where, f"çalışma alanı içinde göreli bir yol olmalı: {value!r}")
    return str(path)


def _stage(raw: Any, where: str, root: Path) -> Stage:
    _need(isinstance(raw, dict), where, "aşama bir sözlük olmalı")
    _known(raw, set(Stage.__dataclass_fields__), where)
    sid = str(raw.get("id") or "")
    _need(bool(_ID_RE.match(sid)), where, f"geçersiz aşama id: {sid!r}")
    where = f"{where} ({sid})"
    stype = str(raw.get("type") or "agent")
    _need(stype in STAGE_TYPES, where, f"type şunlardan biri olmalı: {', '.join(STAGE_TYPES)}")
    stage = Stage(
        id=sid,
        title=str(raw.get("title") or sid),
        type=stype,
        prompt=str(raw.get("prompt") or ""),
        skill=str(raw.get("skill") or ""),
        model=str(raw.get("model") or "standard"),
        command=_str_list(raw.get("command"), f"{where}.command"),
        requires=_str_list(raw.get("requires"), f"{where}.requires"),
        outputs=[_relative(x, f"{where}.outputs") for x in _str_list(raw.get("outputs"), f"{where}.outputs")],
        approval=bool(raw.get("approval", False)),
        permissions=str(raw.get("permissions") or "edits"),
        timeout_min=float(raw.get("timeout_min") or 30),
    )
    _need(stage.permissions in PERMISSIONS, where, f"permissions: {' / '.join(PERMISSIONS)}")
    if stype == "agent":
        _need(bool(stage.prompt or stage.skill), where, "agent aşamasında prompt veya skill gerekli")
        _need(bool(stage.outputs), where, "agent aşaması en az bir outputs tanımlamalı (bittiği böyle anlaşılır)")
    if stype == "command":
        _need(bool(stage.command), where, "command aşamasında command listesi gerekli")
    if stype == "manual":
        _need(bool(stage.prompt), where, "manual aşamada kullanıcıya ne yapacağını anlatan prompt gerekli")
    if stage.skill:
        _need(bool(_ID_RE.match(stage.skill)), where, f"geçersiz skill adı: {stage.skill!r}")
        _need((root / "skills" / stage.skill / "SKILL.md").is_file(), where,
              f"skills/{stage.skill}/SKILL.md bulunamadı")
    return stage


def _job_type(raw: Any, index: int, root: Path) -> JobType:
    where = f"job_types[{index}]"
    _need(isinstance(raw, dict), where, "iş türü bir sözlük olmalı")
    _known(raw, set(JobType.__dataclass_fields__), where)
    tid = str(raw.get("id") or "")
    _need(bool(_ID_RE.match(tid)), where, f"geçersiz id: {tid!r}")
    where = f"job_types.{tid}"
    unit = str(raw.get("unit") or "file")
    _need(unit in ("file", "folder"), where, "unit: file veya folder")
    pattern = str(raw.get("pattern") or "")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ProfileError(f"{where}.pattern: {exc}") from exc
    raw_stages = raw.get("stages")
    _need(isinstance(raw_stages, list) and bool(raw_stages), where, "en az bir aşama gerekli")
    stages = [_stage(s, f"{where}.stages[{i}]", root) for i, s in enumerate(raw_stages)]
    _need(len({s.id for s in stages}) == len(stages), where, "aşama id'leri benzersiz olmalı")
    output = _relative(str(raw.get("output") or ""), f"{where}.output")
    _need("{job}" in output, f"{where}.output", "her iş ayrı klasöre gitsin diye {job} içermeli")
    return JobType(
        id=tid,
        title=str(raw.get("title") or tid),
        watch=_relative(str(raw.get("watch") or ""), f"{where}.watch"),
        unit=unit,
        extensions=[x.lower() if x.startswith(".") else f".{x.lower()}"
                    for x in _str_list(raw.get("extensions"), f"{where}.extensions")],
        pattern=pattern,
        output=output,
        publish=_str_list(raw.get("publish"), f"{where}.publish"),
        stages=stages,
    )


def load_profile(root: Path) -> Profile:
    path = root / "profile.yaml"
    if not path.is_file():
        raise ProfileError(f"profile.yaml bulunamadı: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except yaml.YAMLError as exc:
        raise ProfileError(f"{path}: {exc}") from exc
    _need(isinstance(raw, dict), str(path), "boş veya hatalı")
    _known(raw, {"name", "title", "instructions", "job_types"}, "profile.yaml")
    types = raw.get("job_types")
    _need(isinstance(types, list) and bool(types), "job_types", "en az bir iş türü gerekli")
    job_types = [_job_type(t, i, root) for i, t in enumerate(types)]
    _need(len({t.id for t in job_types}) == len(job_types), "job_types", "id'ler benzersiz olmalı")
    name = str(raw.get("name") or root.name)
    return Profile(name, str(raw.get("title") or name), root, str(raw.get("instructions") or ""), job_types)
