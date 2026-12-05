<#
.SYNOPSIS
    Interactive and non-interactive setup wizard for Autonomous Knowledge Engine (AKE).

.DESCRIPTION
    Initializes a local workspace configuration (config.yaml, workspace.json, .env),
    creates standard workspace directories, verifies Python and tool dependencies,
    and activates the repository pre-commit privacy gate hook.
#>

[CmdletBinding()]
param(
    [switch]$NonInteractive,
    [string]$WorkspaceRoot = ".\workspace",
    [string]$Profile = "example-academic",
    [string]$ConfigOut = "",
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Status {
    param(
        [string]$Level,
        [string]$Message
    )
    $prefix = "[$Level]"
    switch ($Level) {
        "OK"   { Write-Host "$prefix $Message" -ForegroundColor Green }
        "WARN" { Write-Host "$prefix $Message" -ForegroundColor Yellow }
        "SKIP" { Write-Host "$prefix $Message" -ForegroundColor DarkGray }
        "ERR"  { Write-Host "$prefix $Message" -ForegroundColor Red }
        default { Write-Host "$prefix $Message" }
    }
}

function Resolve-TargetPath {
    param(
        [string]$BaseDir,
        [string]$Candidate
    )
    if ([System.IO.Path]::IsPathRooted($Candidate)) {
        return [System.IO.Path]::GetFullPath($Candidate)
    }
    return [System.IO.Path]::GetFullPath((Join-Path $BaseDir $Candidate))
}

function Ensure-Directory {
    param([string]$PathToCreate)
    if (-not (Test-Path -LiteralPath $PathToCreate)) {
        New-Item -ItemType Directory -Path $PathToCreate -Force | Out-Null
        return $true
    }
    return $false
}

function Copy-WithGuard {
    param(
        [string]$SourcePath,
        [string]$DestPath,
        [switch]$AllowOverwrite,
        [string]$Label
    )
    if (-not (Test-Path -LiteralPath $SourcePath)) {
        Write-Status "WARN" "Template missing: $SourcePath (skipped $Label)"
        return $false
    }
    if ((Test-Path -LiteralPath $DestPath) -and (-not $AllowOverwrite)) {
        Write-Status "SKIP" "$Label already exists at $DestPath (use -Force to overwrite)"
        return $false
    }
    $destParent = Split-Path -Parent $DestPath
    if ($destParent) {
        Ensure-Directory $destParent | Out-Null
    }
    $content = [System.IO.File]::ReadAllText($SourcePath, [System.Text.Encoding]::UTF8)
    [System.IO.File]::WriteAllText($DestPath, $content, $Utf8NoBom)
    Write-Status "OK" "Created $Label -> $DestPath"
    return $true
}

Write-Host "=== Autonomous Knowledge Engine Setup ===" -ForegroundColor Cyan
Write-Host "Repository root: $RepoRoot"

if (-not $NonInteractive) {
    $inputWs = Read-Host "Workspace root path [$WorkspaceRoot]"
    if (-not [string]::IsNullOrWhiteSpace($inputWs)) {
        $WorkspaceRoot = $inputWs.Trim()
    }

    $profilesDir = Join-Path $RepoRoot "profiles"
    if (Test-Path -LiteralPath $profilesDir) {
        $availableProfiles = Get-ChildItem -LiteralPath $profilesDir -Directory -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -ne "local-custom" } |
            Select-Object -ExpandProperty Name
        if ($availableProfiles) {
            Write-Host ("Available profiles: " + ($availableProfiles -join ", "))
        }
    }
    $inputProfile = Read-Host "Profile name [$Profile]"
    if (-not [string]::IsNullOrWhiteSpace($inputProfile)) {
        $Profile = $inputProfile.Trim()
    }
}

$WorkspacePath = Resolve-TargetPath -BaseDir $RepoRoot -Candidate $WorkspaceRoot
$NormalizedWorkspace = $WorkspacePath.TrimEnd('\', '/') -replace '\\', '/'

if (Ensure-Directory $WorkspacePath) {
    Write-Status "OK" "Created workspace directory -> $WorkspacePath"
} else {
    Write-Status "OK" "Using workspace directory -> $WorkspacePath"
}

# 1. config.yaml (patched with workspace_root and profile)
$ConfigSrc = Join-Path $RepoRoot "config.example.yaml"
if ([string]::IsNullOrWhiteSpace($ConfigOut)) {
    $ConfigDest = Join-Path $WorkspacePath "config.yaml"
} else {
    $ConfigDest = Resolve-TargetPath -BaseDir $RepoRoot -Candidate $ConfigOut
}

if (-not (Test-Path -LiteralPath $ConfigSrc)) {
    Write-Status "WARN" "Template missing: $ConfigSrc (skipped config.yaml)"
} elseif ((Test-Path -LiteralPath $ConfigDest) -and (-not $Force)) {
    Write-Status "SKIP" "config.yaml already exists at $ConfigDest (use -Force to overwrite)"
} else {
    $configParent = Split-Path -Parent $ConfigDest
    if ($configParent) { Ensure-Directory $configParent | Out-Null }

    $yamlText = [System.IO.File]::ReadAllText($ConfigSrc, [System.Text.Encoding]::UTF8)
    if ($yamlText -match '(?m)^workspace_root\s*:') {
        $yamlText = [regex]::Replace($yamlText, '(?m)^workspace_root\s*:.*$', "workspace_root: `"$NormalizedWorkspace`"")
    } else {
        $yamlText = "workspace_root: `"$NormalizedWorkspace`"`n" + $yamlText
    }
    if ($yamlText -match '(?m)^profile\s*:') {
        $yamlText = [regex]::Replace($yamlText, '(?m)^profile\s*:.*$', "profile: `"$Profile`"")
    } else {
        $yamlText = "profile: `"$Profile`"`n" + $yamlText
    }
    [System.IO.File]::WriteAllText($ConfigDest, $yamlText, $Utf8NoBom)
    Write-Status "OK" "Created config.yaml -> $ConfigDest (profile=$Profile)"
}

# 2. workspace.json
$WsSrc = Join-Path $RepoRoot "workspace.example.json"
$WsDest = Join-Path $WorkspacePath "workspace.json"
Copy-WithGuard -SourcePath $WsSrc -DestPath $WsDest -AllowOverwrite:$Force -Label "workspace.json" | Out-Null

# 3. .env
$EnvSrc = Join-Path $RepoRoot ".env.example"
$EnvDest = Join-Path $WorkspacePath ".env"
Copy-WithGuard -SourcePath $EnvSrc -DestPath $EnvDest -AllowOverwrite:$Force -Label ".env" | Out-Null

# 4. Standard workspace directory structure
$standardDirs = @(
    ".agent",
    ".agent\scripts",
    ".agent\md-cache",
    ".agent\staging",
    "Daily_Summaries",
    "Sinav_Paketleri"
)
foreach ($rel in $standardDirs) {
    $dirPath = Join-Path $WorkspacePath $rel
    Ensure-Directory $dirPath | Out-Null
}

if (Test-Path -LiteralPath $WsDest) {
    try {
        $wsData = [System.IO.File]::ReadAllText($WsDest, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
        if ($wsData.courses) {
            $courseSubdirs = @(
                "00_Ham_Materyaller",
                "01_Konu_Anlatimlari",
                "02_Odev_Cozumleri",
                "03_LaTeX_Kaynaklari"
            )
            foreach ($course in $wsData.courses) {
                if (-not [string]::IsNullOrWhiteSpace($course)) {
                    $courseDir = Join-Path $WorkspacePath $course
                    Ensure-Directory $courseDir | Out-Null
                    foreach ($sub in $courseSubdirs) {
                        Ensure-Directory (Join-Path $courseDir $sub) | Out-Null
                    }
                }
            }
        }
    } catch {
        Write-Status "WARN" "Could not parse $WsDest for course directories: $($_.Exception.Message)"
    }
}
Write-Status "OK" "Verified standard workspace directories under $WorkspacePath"

# 5. Dependency verification
Write-Host ""
Write-Host "--- Environment & Dependency Check ---" -ForegroundColor Cyan

$PythonCmd = $null
$PythonArgs = @()
if (Get-Command python -ErrorAction SilentlyContinue) {
    $verCheck = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
    if ($LASTEXITCODE -eq 0 -and $verCheck) {
        $PythonCmd = "python"
    }
}
if (-not $PythonCmd -and (Get-Command py -ErrorAction SilentlyContinue)) {
    $verCheck = & py -3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')" 2>$null
    if ($LASTEXITCODE -eq 0 -and $verCheck) {
        $PythonCmd = "py"
        $PythonArgs = @("-3")
    }
}

if ($PythonCmd) {
    $pyVersion = & $PythonCmd @PythonArgs --version 2>&1
    Write-Status "OK" "Python detected: $pyVersion"

    $modules = @(
        @{ Import = "yaml"; Package = "pyyaml"; Required = $true },
        @{ Import = "pint"; Package = "pint"; Required = $false },
        @{ Import = "sympy"; Package = "sympy"; Required = $false },
        @{ Import = "telegram"; Package = "python-telegram-bot"; Required = $false }
    )
    foreach ($mod in $modules) {
        $checkCode = "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('$($mod.Import)') else 1)"
        & $PythonCmd @PythonArgs -c $checkCode 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Status "OK" "Python module '$($mod.Import)' ($($mod.Package)) is installed"
        } else {
            $tag = if ($mod.Required) { "WARN" } else { "WARN" }
            Write-Status $tag "Python module '$($mod.Import)' missing (install: pip install $($mod.Package))"
        }
    }
} else {
    Write-Status "WARN" "Python 3.9+ not found on PATH"
}

foreach ($tool in @("pdflatex", "agy")) {
    $cmdInfo = Get-Command $tool -ErrorAction SilentlyContinue
    if ($cmdInfo) {
        Write-Status "OK" "CLI tool '$tool' found at $($cmdInfo.Source)"
    } else {
        Write-Status "WARN" "CLI tool '$tool' not found on PATH (optional depending on enabled features)"
    }
}

# 6. Configure repository Git hooks
Write-Host ""
Write-Host "--- Git Privacy Gate ---" -ForegroundColor Cyan
if (Test-Path -LiteralPath (Join-Path $RepoRoot ".git")) {
    if (Get-Command git -ErrorAction SilentlyContinue) {
        & git -C $RepoRoot config core.hooksPath .githooks
        if ($LASTEXITCODE -eq 0) {
            Write-Status "OK" "Configured git core.hooksPath = .githooks"
        } else {
            Write-Status "WARN" "Failed to set git core.hooksPath"
        }
    } else {
        Write-Status "WARN" "git CLI not found; set 'git config core.hooksPath .githooks' manually"
    }
} else {
    Write-Status "SKIP" "No .git directory at $RepoRoot"
}

Write-Host ""
Write-Status "OK" "Setup complete. Edit $ConfigDest, $WsDest, and $EnvDest before running the orchestrator."
