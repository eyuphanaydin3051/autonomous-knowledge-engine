<#
.SYNOPSIS
    Configuration, workspace schema, .env, tool-path, skill, and profile-hook loader for Autonomous Knowledge Engine.
#>

function Resolve-AkeToolExecutable {
    param(
        [string]$ConfiguredValue,
        [string[]]$CommandNames = @(),
        [string[]]$CandidatePaths = @()
    )

    if (-not [string]::IsNullOrWhiteSpace($ConfiguredValue) -and ($ConfiguredValue.Trim().ToLowerInvariant() -ne "auto")) {
        $expanded = [Environment]::ExpandEnvironmentVariables($ConfiguredValue.Trim())
        if (Test-Path -LiteralPath $expanded) {
            return $expanded
        }
        $cmdExplicit = Get-Command $expanded -ErrorAction SilentlyContinue
        if ($cmdExplicit) { return $cmdExplicit.Source }
        return $expanded
    }

    foreach ($cmdName in $CommandNames) {
        if ([string]::IsNullOrWhiteSpace($cmdName)) { continue }
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            return $cmd.Source
        }
    }

    foreach ($cand in $CandidatePaths) {
        if ([string]::IsNullOrWhiteSpace($cand)) { continue }
        $expanded = [Environment]::ExpandEnvironmentVariables($cand)
        if ($expanded -match "\*") {
            $matched = Get-ChildItem -Path $expanded -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
            if ($matched) { return $matched.FullName }
        } elseif (Test-Path -LiteralPath $expanded) {
            return $expanded
        }
    }

    return ""
}

function Resolve-AkePythonExecutable {
    foreach ($cmdName in @("python", "python3")) {
        $cmds = @(Get-Command $cmdName -All -ErrorAction SilentlyContinue)
        foreach ($c in $cmds) {
            if (-not $c -or -not $c.Source) { continue }
            if ($c.Source -match "\\Microsoft\\WindowsApps\\python[^\\]*\.exe$") { continue }
            if (Test-Path -LiteralPath $c.Source) {
                return $c.Source
            }
        }
    }

    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        try {
            $detected = & $pyLauncher.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($detected)) {
                $detPath = ($detected | Select-Object -First 1).Trim()
                if (Test-Path -LiteralPath $detPath) {
                    return $detPath
                }
            }
        } catch { }
    }

    $candidateGlobs = @(
        "$env:LOCALAPPDATA\Programs\Python\Python*\python.exe",
        "C:\Program Files\Python*\python.exe",
        "C:\Python*\python.exe"
    )
    foreach ($glob in $candidateGlobs) {
        $matched = Get-ChildItem -Path $glob -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | Select-Object -First 1
        if ($matched -and (Test-Path -LiteralPath $matched.FullName)) {
            return $matched.FullName
        }
    }

    return ""
}

function Get-AkeConfig {
    param(
        [string]$ConfigPath = ""
    )

    $coreRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

    $resolvedCfgPath = ""
    if (-not [string]::IsNullOrWhiteSpace($ConfigPath)) {
        if ([System.IO.Path]::IsPathRooted($ConfigPath)) {
            $resolvedCfgPath = $ConfigPath
        } else {
            $candCwd = Join-Path (Get-Location).Path $ConfigPath
            $candCore = Join-Path $coreRoot $ConfigPath
            $resolvedCfgPath = if (Test-Path -LiteralPath $candCwd) { $candCwd } else { $candCore }
        }
    } elseif (-not [string]::IsNullOrWhiteSpace($env:AKE_CONFIG)) {
        $resolvedCfgPath = $env:AKE_CONFIG
    } else {
        $defaultYaml = Join-Path $coreRoot "config.yaml"
        $exampleYaml = Join-Path $coreRoot "config.example.yaml"
        $resolvedCfgPath = if (Test-Path -LiteralPath $defaultYaml) { $defaultYaml } else { $exampleYaml }
    }

    if (-not (Test-Path -LiteralPath $resolvedCfgPath)) {
        throw "AKE config file not found: $resolvedCfgPath"
    }
    $resolvedCfgPath = (Resolve-Path -LiteralPath $resolvedCfgPath).Path
    $configDir = Split-Path -Path $resolvedCfgPath -Parent

    $pyScript = @'
import json
import os
import pathlib
import sys

cfg_path = pathlib.Path(sys.argv[1]).resolve()
core_root = pathlib.Path(sys.argv[2]).resolve()
cfg_dir = cfg_path.parent

def parse_simple_yaml(text):
    root = {}
    stack = [(-1, root)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        idx += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if stripped.startswith("- "):
            val = stripped[2:].strip().strip('"').strip("'")
            if isinstance(parent, list):
                parent.append(val)
            continue
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v == "":
            # Look ahead to decide list vs dict
            next_is_list = False
            for j in range(idx, len(lines)):
                nxt = lines[j].strip()
                if not nxt or nxt.startswith("#"):
                    continue
                next_is_list = nxt.startswith("- ")
                break
            container = [] if next_is_list else {}
            if isinstance(parent, dict):
                parent[k] = container
            stack.append((indent, container))
        else:
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                parsed_val = [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()] if inner else []
            elif v.lower() == "true":
                parsed_val = True
            elif v.lower() == "false":
                parsed_val = False
            elif v.isdigit():
                parsed_val = int(v)
            else:
                parsed_val = v.strip('"').strip("'")
            if isinstance(parent, dict):
                parent[k] = parsed_val
    return root

raw_text = cfg_path.read_text(encoding="utf-8-sig")
try:
    import yaml
    cfg = yaml.safe_load(raw_text) or {}
except ImportError:
    cfg = parse_simple_yaml(raw_text)

ws_root_raw = str(cfg.get("workspace_root", "./workspace"))
ws_root = pathlib.Path(os.path.expandvars(ws_root_raw))
if not ws_root.is_absolute():
    ws_root = (cfg_dir / ws_root).resolve()
else:
    ws_root = ws_root.resolve()

state_raw = str(cfg.get("state_dir", ".agent/scripts"))
state_dir = pathlib.Path(os.path.expandvars(state_raw))
if not state_dir.is_absolute():
    state_dir = (ws_root / state_dir).resolve()

md_cache_raw = str(cfg.get("md_cache_dir", ".agent/md-cache"))
md_cache_dir = pathlib.Path(os.path.expandvars(md_cache_raw))
if not md_cache_dir.is_absolute():
    md_cache_dir = (ws_root / md_cache_dir).resolve()

ws_file_raw = cfg.get("workspace_file")
if ws_file_raw:
    ws_file = pathlib.Path(os.path.expandvars(str(ws_file_raw)))
    if not ws_file.is_absolute():
        ws_file = (cfg_dir / ws_file).resolve()
else:
    ws_file = core_root / "workspace.example.json"
    for cand_ws in (
        cfg_dir / "workspace.json",
        ws_root / ".agent" / "config" / "workspace.json",
        ws_root / "workspace.json",
    ):
        if cand_ws.is_file():
            ws_file = cand_ws
            break

ws_data = {}
if ws_file.is_file():
    ws_data = json.loads(ws_file.read_text(encoding="utf-8-sig"))

env_map = {}
for env_cand in (core_root / ".env", cfg_dir / ".env", ws_root / ".env"):
    if env_cand.is_file():
        for line in env_cand.read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            ek, ev = s.split("=", 1)
            ek = ek.strip()
            ev = ev.strip()
            if len(ev) >= 2 and ((ev[0] == '"' and ev[-1] == '"') or (ev[0] == "'" and ev[-1] == "'")):
                ev = ev[1:-1]
            if ek:
                env_map[ek] = ev

out = {
    "config": cfg,
    "workspace_root": str(ws_root),
    "state_dir": str(state_dir),
    "md_cache_dir": str(md_cache_dir),
    "workspace_file": str(ws_file),
    "workspace": ws_data,
    "env": env_map,
}
print(json.dumps(out, ensure_ascii=True))
'@

    $pyExe = Resolve-AkePythonExecutable
    if ([string]::IsNullOrWhiteSpace($pyExe)) {
        throw "Python executable not found (WindowsApps Store stub ignored); required to load config."
    }

    $prevUtf8 = $env:PYTHONUTF8
    $prevIoEnc = $env:PYTHONIOENCODING
    try {
        $env:PYTHONUTF8 = "1"
        $env:PYTHONIOENCODING = "utf-8"
        $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($pyScript))
        $jsonOut = & $pyExe -c "import base64,sys;b=sys.argv.pop(1);exec(base64.b64decode(b).decode('utf-8'))" $b64 $resolvedCfgPath $coreRoot
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($jsonOut)) {
            throw "Failed to parse configuration file: $resolvedCfgPath"
        }
    } finally {
        if ($null -eq $prevUtf8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue } else { $env:PYTHONUTF8 = $prevUtf8 }
        if ($null -eq $prevIoEnc) { Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue } else { $env:PYTHONIOENCODING = $prevIoEnc }
    }

    $parsed = $jsonOut | ConvertFrom-Json
    $rawCfg = $parsed.config
    $pathsCfg = if ($rawCfg.paths) { $rawCfg.paths } else { [PSCustomObject]@{} }
    $dashCfg  = if ($rawCfg.dashboard) { $rawCfg.dashboard } else { [PSCustomObject]@{} }
    $schedCfg = if ($rawCfg.scheduler) { $rawCfg.scheduler } else { [PSCustomObject]@{} }
    $modCfg   = if ($rawCfg.models) { $rawCfg.models } else { [PSCustomObject]@{} }

    $agyExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.agy_exe `
        -CommandNames @("agy", "agy.exe") `
        -CandidatePaths @("$env:LOCALAPPDATA\agy\bin\agy.exe")

    $claudeExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.claude_exe `
        -CommandNames @("claude", "claude.exe") `
        -CandidatePaths @(
            "$env:USERPROFILE\.local\bin\claude.exe",
            "$env:LOCALAPPDATA\Programs\claude\claude.exe"
        )

    $markItDownExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.markitdown_exe `
        -CommandNames @("markitdown", "markitdown.exe") `
        -CandidatePaths @("$env:USERPROFILE\.local\bin\markitdown.exe")

    $pdflatexExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.pdflatex_exe `
        -CommandNames @("pdflatex", "pdflatex.exe") `
        -CandidatePaths @(
            "$env:LOCALAPPDATA\Programs\MiKTeX\miktex\bin\x64\pdflatex.exe",
            "C:\Program Files\MiKTeX\miktex\bin\x64\pdflatex.exe",
            "C:\texlive\*\bin\windows\pdflatex.exe"
        )

    $sevenZipExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.sevenzip_exe `
        -CommandNames @("7z", "7z.exe") `
        -CandidatePaths @(
            "C:\Program Files\7-Zip\7z.exe",
            "C:\Program Files (x86)\7-Zip\7z.exe"
        )

    $matlabExe = Resolve-AkeToolExecutable -ConfiguredValue $pathsCfg.matlab_exe `
        -CommandNames @("matlab", "matlab.exe") `
        -CandidatePaths @("C:\Program Files\MATLAB\R*\bin\matlab.exe")

    $envHash = @{}
    if ($parsed.env) {
        $parsed.env.PSObject.Properties | ForEach-Object {
            $envHash[$_.Name] = [string]$_.Value
        }
    }

    $profileName = if ($rawCfg.profile) { [string]$rawCfg.profile } else { "example-academic" }

    $modelsObj = [PSCustomObject]@{
        HomeworkPrimary      = if ($modCfg.homework_primary) { [string]$modCfg.homework_primary } else { "gemini-4-neon-high" }
        HomeworkFallbacks    = if ($modCfg.homework_fallbacks) { @($modCfg.homework_fallbacks) } else { @("claude-opus-5-5-medium", "claude-sonnet-5-5-high") }
        ProjectPrimary       = if ($modCfg.project_primary) { [string]$modCfg.project_primary } else { "gemini-4-carbon-high" }
        ProjectFallbacks     = if ($modCfg.project_fallbacks) { @($modCfg.project_fallbacks) } else { @("claude-opus-5-5-high", "claude-sonnet-5-5-high") }
        AuditPrimary         = if ($modCfg.audit_primary) { [string]$modCfg.audit_primary } else { "gemini-4-neon-medium" }
        AuditFallbacks       = if ($modCfg.audit_fallbacks) { @($modCfg.audit_fallbacks) } else { @("claude-sonnet-5-5-high", "claude-opus-5-5-medium") }
        ReportAuditPrimary   = if ($modCfg.report_audit_primary) { [string]$modCfg.report_audit_primary } else { "gemini-4-carbon-high" }
        ReportAuditFallbacks = if ($modCfg.report_audit_fallbacks) { @($modCfg.report_audit_fallbacks) } else { @("claude-opus-5-5-high", "claude-sonnet-5-5-high") }
        StandardPrimary      = if ($modCfg.standard_primary) { [string]$modCfg.standard_primary } else { "gemini-4-hydrogen-medium" }
        StandardFallbacks    = if ($modCfg.standard_fallbacks) { @($modCfg.standard_fallbacks) } else { @("claude-sonnet-5-5-medium") }
        LightPrimary         = if ($modCfg.light_primary) { [string]$modCfg.light_primary } else { "gemini-4-hydrogen-low" }
        LightFallbacks       = if ($modCfg.light_fallbacks) { @($modCfg.light_fallbacks) } else { @("claude-sonnet-5-5-low", "claude-sonnet-5-5-medium") }
        TerminologyPrimary   = if ($modCfg.terminology_primary) { [string]$modCfg.terminology_primary } else { "gemini-4-hydrogen-low" }
        TerminologyFallbacks = if ($modCfg.terminology_fallbacks) { @($modCfg.terminology_fallbacks) } else { @("claude-sonnet-5-5-low", "gemini-4-hydrogen-medium") }
    }

    $schedulerObj = [PSCustomObject]@{
        TaskPrefix           = if ($schedCfg.task_prefix) { [string]$schedCfg.task_prefix } else { "AKE_" }
        WindowMinutes        = if ($null -ne $schedCfg.window_minutes) { [int]$schedCfg.window_minutes } else { 45 }
        SyncStabilitySeconds = if ($null -ne $schedCfg.sync_stability_seconds) { [int]$schedCfg.sync_stability_seconds } else { 4 }
        SleepWindowStartMin  = if ($null -ne $schedCfg.sleep_window_start_min) { [int]$schedCfg.sleep_window_start_min } else { 50 }
        SleepWindowEndMin    = if ($null -ne $schedCfg.sleep_window_end_min) { [int]$schedCfg.sleep_window_end_min } else { 180 }
        WakeWindowStartMin     = if ($null -ne $schedCfg.wake_window_start_min) { [int]$schedCfg.wake_window_start_min } else { 535 }
        WakeWindowEndMin       = if ($null -ne $schedCfg.wake_window_end_min) { [int]$schedCfg.wake_window_end_min } else { 550 }
        LockTtlMinutes         = if ($null -ne $schedCfg.lock_ttl_minutes) { [int]$schedCfg.lock_ttl_minutes } else { 120 }
        NightMinWeeklyLimitPct = if ($null -ne $schedCfg.night_min_weekly_limit_pct) { [int]$schedCfg.night_min_weekly_limit_pct } else { 0 }
        NightReportOnly = if ($null -ne $schedCfg.night_report_only) { -not ("$($schedCfg.night_report_only)" -match '^(?i)(false|0|no|hayir)$') } else { $true }
    }

    $dashboardObj = [PSCustomObject]@{
        Host  = if ($dashCfg.host) { [string]$dashCfg.host } else { "127.0.0.1" }
        Port  = if ($null -ne $dashCfg.port) { [int]$dashCfg.port } else { 8765 }
        Title = if ($dashCfg.title) { [string]$dashCfg.title } else { "Autonomous Knowledge Engine" }
    }

    return [PSCustomObject]@{
        CoreRoot      = $coreRoot
        ConfigPath    = $resolvedCfgPath
        ConfigDir     = $configDir
        WorkspaceRoot = [string]$parsed.workspace_root
        Profile       = $profileName
        StateDir      = [string]$parsed.state_dir
        MdCacheDir    = [string]$parsed.md_cache_dir
        WorkspaceFile = [string]$parsed.workspace_file
        Workspace     = $parsed.workspace
        Paths         = [PSCustomObject]@{
            PythonExe     = $pyExe
            AgyExe        = $agyExe
            ClaudeExe     = $claudeExe
            MarkItDownExe = $markItDownExe
            PdflatexExe   = $pdflatexExe
            SevenZipExe   = $sevenZipExe
            MatlabExe     = $matlabExe
        }
        Dashboard     = $dashboardObj
        Scheduler     = $schedulerObj
        Models        = $modelsObj
        Telegram      = $rawCfg.telegram
        Notifications = $rawCfg.notifications
        Env           = $envHash
        RawConfig     = $rawCfg
    }
}

function Resolve-AkeSkillPath {
    param(
        [Parameter(Mandatory = $true)]$Config,
        [Parameter(Mandatory = $true)][string]$SkillName,
        [string]$LegacyAlias = ""
    )

    $candidates = @(
        (Join-Path $Config.WorkspaceRoot "profiles\$($Config.Profile)\skills\$SkillName\SKILL.md"),
        (Join-Path $Config.CoreRoot "profiles\$($Config.Profile)\skills\$SkillName\SKILL.md")
    )
    if (-not [string]::IsNullOrWhiteSpace($LegacyAlias)) {
        $candidates += (Join-Path $Config.WorkspaceRoot ".agent\skills\$LegacyAlias\SKILL.md")
    }
    $candidates += (Join-Path $Config.CoreRoot "core\skills-core\$SkillName\SKILL.md")

    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            return $cand
        }
    }
    return (Join-Path $Config.CoreRoot "core\skills-core\$SkillName\SKILL.md")
}

function Get-AkeProfileHookPath {
    param(
        [Parameter(Mandatory = $true)]$Config
    )

    $candidates = @(
        (Join-Path $Config.WorkspaceRoot "profiles\$($Config.Profile)\hooks.ps1"),
        (Join-Path $Config.CoreRoot "profiles\$($Config.Profile)\hooks.ps1")
    )
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            return $cand
        }
    }
    return $null
}
