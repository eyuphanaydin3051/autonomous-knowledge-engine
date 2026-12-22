# Example Academic Profile (`example-academic`)

This profile demonstrates how to extend **Autonomous Knowledge Engine (AKE)** with optional course-specific hooks and skill overrides without modifying `core/`.

## Directory Structure

```text
profiles/example-academic/
├── README.md        # Profile documentation
├── hooks.ps1        # Optional PowerShell hook implementations loaded by watcher.ps1
└── skills/          # Optional SKILL.md overrides (highest precedence over core/skills-core/)
    └── <skill-name>/SKILL.md
```

## Hook Resolution Order

`core/orchestrator/config-loader.ps1` checks for `hooks.ps1` in:
1. `<workspace_root>/profiles/<profile>/hooks.ps1`
2. `<core_root>/profiles/<profile>/hooks.ps1`

Skills are resolved via `Resolve-AkeSkillPath` in strict precedence order:
1. `<workspace_root>/profiles/<profile>/skills/<SkillName>/SKILL.md`
2. `<core_root>/profiles/<profile>/skills/<SkillName>/SKILL.md`
3. `<workspace_root>/.agent/skills/<LegacyAlias>/SKILL.md` (if `LegacyAlias` is given)
4. `<core_root>/core/skills-core/<SkillName>/SKILL.md`

## Available Watcher Hooks

Implement any subset of these functions in `hooks.ps1`. Leave any unused hook undefined; `watcher.ps1` safely checks `Get-Command` before invoking them.

- `Invoke-ProfileIsRawProcessed -Course <string> -FileInfo <FileInfo> -Config <PSCustomObject> -> [bool]`
- `Invoke-ProfileSyncCourseExtras -Course <string> -Config <PSCustomObject> -> [void]`
- `Invoke-ProfileFastSteps -Config <PSCustomObject> [-Course <string>] [-NewFiles <FileInfo[]>] [-Limit <int>] -> [int]`
- `Invoke-ProfileHeavySteps -Config <PSCustomObject> [-Course <string>] [-Limit <int>] -> [int]`
- `Invoke-ProfileReportAudit -Config <PSCustomObject> -RecentFiles <string[]> -DateTag <string> -ScriptDir <string> -> [PSCustomObject]`
