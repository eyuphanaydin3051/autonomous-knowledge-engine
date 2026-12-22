<#
.SYNOPSIS
    Telemetry JSONL writer and safe notification bridge for Autonomous Knowledge Engine (PowerShell 5.1 compatible).
#>

Set-StrictMode -Off

function Resolve-AkeTelemetryStateDir {
    param(
        $Config = $null,
        [string]$StateDir = ""
    )

    if (-not [string]::IsNullOrWhiteSpace($StateDir)) {
        return $StateDir.Trim()
    }
    if ($null -eq $Config) {
        return ""
    }
    if ($Config -is [string]) {
        return $Config.Trim()
    }
    if ($Config -is [System.Collections.IDictionary]) {
        foreach ($key in @("StateDir", "state_dir")) {
            if ($Config.Contains($key) -and -not [string]::IsNullOrWhiteSpace([string]$Config[$key])) {
                return ([string]$Config[$key]).Trim()
            }
        }
        return ""
    }
    foreach ($propName in @("StateDir", "state_dir")) {
        $prop = $Config.PSObject.Properties[$propName]
        if ($prop -and -not [string]::IsNullOrWhiteSpace([string]$prop.Value)) {
            return ([string]$prop.Value).Trim()
        }
    }
    return ""
}

function Get-AkeConfigField {
    param(
        $Config,
        [string[]]$Names
    )

    if ($null -eq $Config -or ($Config -is [string])) {
        return ""
    }
    if ($Config -is [System.Collections.IDictionary]) {
        foreach ($name in $Names) {
            if ($Config.Contains($name) -and $null -ne $Config[$name]) {
                return [string]$Config[$name]
            }
        }
        return ""
    }
    foreach ($name in $Names) {
        $prop = $Config.PSObject.Properties[$name]
        if ($prop -and $null -ne $prop.Value) {
            return [string]$prop.Value
        }
    }
    return ""
}

function Write-AkeTelemetry {
    <#
    .SYNOPSIS
        Appends a compact single-line UTF-8 (no BOM) telemetry record to <StateDir>\metrics.jsonl.
    #>
    param(
        $Config = $null,
        [string]$StateDir = "",
        [string]$Course = "",
        [string]$Skill = "",
        [string]$Model = "",
        [bool]$FallbackUsed = $false,
        [double]$DurationSec = 0.0,
        [int]$PdfRetries = 0,
        [string]$Status = "",
        [string]$Target = ""
    )

    try {
        $resolvedStateDir = Resolve-AkeTelemetryStateDir -Config $Config -StateDir $StateDir
        if ([string]::IsNullOrWhiteSpace($resolvedStateDir)) {
            return
        }
        if (-not (Test-Path -LiteralPath $resolvedStateDir)) {
            New-Item -ItemType Directory -Path $resolvedStateDir -Force | Out-Null
        }

        $record = [ordered]@{
            timestamp     = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
            course        = $Course
            skill         = $Skill
            model         = $Model
            fallback_used = [bool]$FallbackUsed
            duration_sec  = [math]::Round([double]$DurationSec, 2)
            pdf_retries   = [int]$PdfRetries
            status        = $Status
            target        = $Target
        }

        $jsonLine = ($record | ConvertTo-Json -Compress)
        $metricsPath = Join-Path $resolvedStateDir "metrics.jsonl"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::AppendAllText($metricsPath, ($jsonLine + "`n"), $utf8NoBom)
    } catch {
        # Telemetry failures must never interrupt orchestrator execution.
    }
}

function Send-AkeNotification {
    <#
    .SYNOPSIS
        Safely invokes notifier.py send without throwing or polluting pipeline output.
    #>
    param(
        $Config = $null,
        [string]$EventType = "",
        [string]$Title = "",
        [string]$Message = "",
        [switch]$Force
    )

    try {
        $notifierPath = Join-Path $PSScriptRoot "notifier.py"
        if (-not (Test-Path -LiteralPath $notifierPath -PathType Leaf)) {
            return
        }

        $pyExe = ""
        if ($Config -and $Config.PSObject.Properties["Paths"] -and $Config.Paths -and $Config.Paths.PSObject.Properties["PythonExe"] -and -not [string]::IsNullOrWhiteSpace([string]$Config.Paths.PythonExe)) {
            $pyExe = [string]$Config.Paths.PythonExe
        } elseif (Get-Command Resolve-AkePythonExecutable -ErrorAction SilentlyContinue) {
            $pyExe = Resolve-AkePythonExecutable
        } else {
            foreach ($cmdName in @("python", "python3")) {
                $cmds = @(Get-Command $cmdName -All -ErrorAction SilentlyContinue)
                foreach ($c in $cmds) {
                    if ($c -and $c.Source -and ($c.Source -notmatch "\\Microsoft\\WindowsApps\\python[^\\]*\.exe$")) {
                        $pyExe = $c.Source
                        break
                    }
                }
                if (-not [string]::IsNullOrWhiteSpace($pyExe)) { break }
            }
        }
        if ([string]::IsNullOrWhiteSpace($pyExe)) {
            return
        }

        $configPath = Get-AkeConfigField -Config $Config -Names @("ConfigPath", "config_path")
        $stateDir   = Resolve-AkeTelemetryStateDir -Config $Config

        $pyArgs = [System.Collections.Generic.List[string]]::new()
        $pyArgs.Add($notifierPath)
        $pyArgs.Add("send")

        if (-not [string]::IsNullOrWhiteSpace($configPath)) {
            $pyArgs.Add("--config")
            $pyArgs.Add($configPath)
        }
        if (-not [string]::IsNullOrWhiteSpace($stateDir)) {
            $pyArgs.Add("--state-dir")
            $pyArgs.Add($stateDir)
        }
        if (-not [string]::IsNullOrWhiteSpace($EventType)) {
            $pyArgs.Add("--event")
            $pyArgs.Add($EventType)
        }
        if (-not [string]::IsNullOrWhiteSpace($Title)) {
            $pyArgs.Add("--title")
            $pyArgs.Add($Title)
        }
        if (-not [string]::IsNullOrWhiteSpace($Message)) {
            $pyArgs.Add("--message")
            $pyArgs.Add($Message)
        }
        if ($Force) {
            $pyArgs.Add("--force")
        }
        $pyArgs.Add("--json")

        $prevUtf8 = $env:PYTHONUTF8
        $prevIoEnc = $env:PYTHONIOENCODING
        try {
            $env:PYTHONUTF8 = "1"
            $env:PYTHONIOENCODING = "utf-8"
            $null = & $pyExe @pyArgs 2>$null
        } finally {
            if ($null -eq $prevUtf8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue } else { $env:PYTHONUTF8 = $prevUtf8 }
            if ($null -eq $prevIoEnc) { Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue } else { $env:PYTHONIOENCODING = $prevIoEnc }
        }
    } catch {
        # Notification failures must never interrupt orchestrator execution.
    }
}
