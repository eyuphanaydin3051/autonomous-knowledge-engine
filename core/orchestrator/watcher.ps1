<#
.SYNOPSIS
    Config-driven Autonomous Knowledge Engine (AKE) orchestrator watcher.
#>
param(
    [string]$ConfigPath = "",

    [ValidateSet("CourseLoop", "HomeworkLoop", "NewFileWatch", "DailyAudit", "Organize", "NightPipeline", "QuotaProbe", "TerminologyAudit")]
    [string]$Mode = "NewFileWatch",

    [string]$Course = "",

    [int]$WindowMinutes = 45,

    [string[]]$TargetFiles = @(),

    [switch]$VerifySync,

    [switch]$DryRun,

    [switch]$NoExecute
)

$ErrorActionPreference = "SilentlyContinue"
. (Join-Path $PSScriptRoot "config-loader.ps1")
. (Join-Path $PSScriptRoot "security-isolation.ps1")
. (Join-Path $PSScriptRoot "notifications-telemetry.ps1")
$WifiReconnectPs1 = Join-Path $PSScriptRoot "wifi-reconnect.ps1"
if (Test-Path -LiteralPath $WifiReconnectPs1) {
    # wifi-reconnect.ps1 has its own param() block; dot-sourcing it rebinds $ConfigPath to ""
    # in this scope, which silently switched every run to the bundled example workspace.
    $__AkeCfgPathArg = $ConfigPath
    . $WifiReconnectPs1
    $ConfigPath = $__AkeCfgPathArg
}

$Cfg = Get-AkeConfig -ConfigPath $ConfigPath
$Ws  = $Cfg.Workspace

if (-not $PSBoundParameters.ContainsKey("WindowMinutes") -and $Cfg.Scheduler.WindowMinutes -gt 0) {
    $WindowMinutes = [int]$Cfg.Scheduler.WindowMinutes
}

$RootDir       = $Cfg.WorkspaceRoot
$ScriptDir     = $Cfg.StateDir
$MdCacheDir    = $Cfg.MdCacheDir
if (-not (Test-Path -LiteralPath $ScriptDir)) { New-Item -ItemType Directory -Path $ScriptDir -Force | Out-Null }
if (-not (Test-Path -LiteralPath $MdCacheDir)) { New-Item -ItemType Directory -Path $MdCacheDir -Force | Out-Null }

$LogFile           = Join-Path $ScriptDir "izleyici.log"
$LiveLogFile       = Join-Path $ScriptDir "canli-cikti.log"
$LockFile          = Join-Path $ScriptDir ".running.lock"
$PauseLockFile     = Join-Path $ScriptDir ".pause.lock"
$QueueFile         = Join-Path $ScriptDir "oncelik-kuyrugu.json"
$QueueSettingsFile = Join-Path $ScriptDir "kuyruk-ayarlar.json"
$FileStatusesFile  = Join-Path $ScriptDir "dosya-durumlari.json"
$SessionsFile      = Join-Path $ScriptDir "oturumlar.json"
$TriageLogFile     = Join-Path $ScriptDir "triyaj-kayitlari.json"
$GeminiPauseFile   = Join-Path $ScriptDir ".gemini-quota-pause.json"
$ClaudePauseFile   = Join-Path $ScriptDir ".claude-quota-pause.json"
$Agy3pPauseFile    = Join-Path $ScriptDir ".agy-3p-quota-pause.json"
$AuditRetryFile    = Join-Path $ScriptDir "tekrar-denetim-kuyrugu.json"
$AuditRegistryFile   = Join-Path $ScriptDir "audit-registry.json"
$LiveStateFile       = Join-Path $ScriptDir "canli-durum.json"
$TermRulesFile       = Join-Path $RootDir ".agent\config\terminology-rules.json"
$TermStateFile       = Join-Path $ScriptDir "terminology-registry.json"
$TermQueueFile       = Join-Path $ScriptDir "terminology-queue.json"
$TermPromptItemsFile = Join-Path $ScriptDir "terminology-prompt-items.json"
$TermDecisionsFile   = Join-Path $ScriptDir "terminology-decisions.json"
$TermVerifierPy      = Join-Path $PSScriptRoot "terminology_verifier.py"

$AgyExe        = $Cfg.Paths.AgyExe
$ClaudeExe     = $Cfg.Paths.ClaudeExe
$MarkItDownExe = $Cfg.Paths.MarkItDownExe
$PdflatexExe   = if ($Cfg.Paths.PdflatexExe) { $Cfg.Paths.PdflatexExe } else { "pdflatex" }
$MatlabExe     = $Cfg.Paths.MatlabExe
$SevenZipExe   = ""
if ($Cfg.Paths.SevenZipExe) {
    $SevenZipExe = [string]$Cfg.Paths.SevenZipExe
} elseif ($Cfg.Paths.sevenzip_exe) {
    $SevenZipExe = [string]$Cfg.Paths.sevenzip_exe
}
if ([string]::IsNullOrWhiteSpace($SevenZipExe)) {
    $szCmd = Get-Command 7z -ErrorAction SilentlyContinue
    if ($szCmd) { $SevenZipExe = $szCmd.Source }
}
$LockTtlMin       = [int]$Cfg.Scheduler.LockTtlMinutes
$SyncStabilitySec = 4
if ($null -ne $Cfg.Scheduler.SyncStabilitySeconds) {
    $SyncStabilitySec = [int]$Cfg.Scheduler.SyncStabilitySeconds
} elseif ($null -ne $Cfg.Scheduler.sync_stability_seconds) {
    $SyncStabilitySec = [int]$Cfg.Scheduler.sync_stability_seconds
}
if ($SyncStabilitySec -lt 1) { $SyncStabilitySec = 1 }
if ($SyncStabilitySec -gt 15) { $SyncStabilitySec = 15 }
$NightMinWeeklyLimitPct = 0
if ($null -ne $Cfg.Scheduler.NightMinWeeklyLimitPct) {
    $NightMinWeeklyLimitPct = [int]$Cfg.Scheduler.NightMinWeeklyLimitPct
} elseif ($null -ne $Cfg.Scheduler.night_min_weekly_limit_pct) {
    $NightMinWeeklyLimitPct = [int]$Cfg.Scheduler.night_min_weekly_limit_pct
}
if ($NightMinWeeklyLimitPct -lt 0) { $NightMinWeeklyLimitPct = 0 }
if ($NightMinWeeklyLimitPct -gt 100) { $NightMinWeeklyLimitPct = 100 }
# Night audit is report-only by default: findings are written to the audit report with a suggested
# owner model; files are never changed at night (the user hands each item to the right model).
$NightReportOnly = $true
foreach ($nroVal in @($Cfg.Scheduler.NightReportOnly, $Cfg.Scheduler.night_report_only)) {
    if ($null -ne $nroVal) { $NightReportOnly = -not ("$nroVal" -match '^(?i)(false|0|no|hayir)$'); break }
}
$MaxArchiveDepth  = 2

$script:FileStatusMap         = [ordered]@{}
$script:SyncPendingLogged     = @{}
$script:SyncPendingThisRun    = @{}
$script:VerifiedStableThisRun = @{}
$script:PauseLogged           = $false
$script:ActiveStagingDir      = ""
$script:CurrentTelemetrySkill = ""
$script:CurrentFallbackUsed   = $false
$script:LiveRunStartedIso     = (Get-Date).ToString("o")
$script:LiveRunStopwatch      = [System.Diagnostics.Stopwatch]::StartNew()
$script:LiveRecentEvents      = New-Object System.Collections.Generic.List[string]
$script:LiveSummary           = ""
$script:CurStep               = 0
$script:CurTotal              = 0
$script:CurPct                = 0
$script:RunFailed             = $false

$Courses = @()
if ($Ws.courses) { $Courses = @($Ws.courses | ForEach-Object { [string]$_ }) }
$SummaryFolderName = if ($Ws.summary_folder_name) { [string]$Ws.summary_folder_name } else { "Daily_Summaries" }

$TriageExtraTargets = @()
if ($Ws.triage_extra_targets) { $TriageExtraTargets = @($Ws.triage_extra_targets | ForEach-Object { [string]$_ }) }
$TriageTargetList = @($Courses + $TriageExtraTargets | Select-Object -Unique) -join ", "

$CourseAliasMap = [ordered]@{}
if ($Ws.course_aliases) {
    $Ws.course_aliases.PSObject.Properties | ForEach-Object {
        $CourseAliasMap[$_.Name] = [string]$_.Value
    }
}

$ImageExts        = @(".png", ".jpg", ".jpeg", ".webp")
$PresentationExts = @(".ppt", ".pptx")
$OfficeCacheExts  = @(".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xlsm")
$MarkItDownExts   = $OfficeCacheExts + @(".pdf")
$AllowedExts      = @(".pdf", ".ppt", ".pptx", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".webp")

$RootProtectedPattern = if ($Ws.root_protected_pattern) { [string]$Ws.root_protected_pattern } else { "(?i)(README|LICENSE|CONTRIBUTING|CV|config\.yaml|workspace\.json)" }
$HomeworkPattern      = if ($Ws.homework_pattern) { [string]$Ws.homework_pattern } else { "(?i)(?:ProbDefn|Study[\s_\-]?Set|Home[\s_\-]?w[o0]?rk|Assign(?:m[ae]nt)?|Worksheet|Midterm|Exercise(?:s)?|(?:^|[\s_\-\.])(HW\d*|Odev|Ödev|Problem|PS\d*|Quiz|Exam|Final|Soru(?:lar)?|Lab\d*|Proje(?:ct)?\d*)(?:$|[\s_\-\.\d]))" }
$SolutionPattern      = if ($Ws.solution_pattern) { [string]$Ws.solution_pattern } else { "(?i)(?:_S(?:oln)?(?:$|[\s_\-\.])|Solutions?(?:$|[\s_\-\.])|Answer[\s_\-]?Key)" }
$ProjectSkipPattern   = if ($Ws.project_skip_pattern) { [string]$Ws.project_skip_pattern } else { "(?i)(ProbDefn|Template|Input)" }

$SkillSummaryPath = Resolve-AkeSkillPath -Config $Cfg -SkillName "summary-notes" -LegacyAlias "konu-anlatimi"
$SkillSolverPath  = Resolve-AkeSkillPath -Config $Cfg -SkillName "problem-solver" -LegacyAlias "soru-cozucu"
$SkillLatexPath   = Resolve-AkeSkillPath -Config $Cfg -SkillName "latex-formatter" -LegacyAlias "latex-asistan-v2"

$AutoExamPackMarker = "% [OTOMATIK_SINAV_PAKETI]"

function Add-SharedText([string]$Path, [string]$Text) {
    # Append without blocking (or being blocked by) readers such as `tail -F` or Get-Content -Wait:
    # Add-Content needs exclusive write sharing and fails while a reader holds the file open.
    $enc = New-Object System.Text.UTF8Encoding($false)
    $bytes = $enc.GetBytes($Text + [Environment]::NewLine)
    for ($try = 1; $try -le 5; $try++) {
        $fs = $null
        try {
            $share = [System.IO.FileShare]::ReadWrite -bor [System.IO.FileShare]::Delete
            $fs = New-Object System.IO.FileStream($Path, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write, $share)
            $fs.Write($bytes, 0, $bytes.Length)
            return $true
        } catch [System.IO.IOException] {
            Start-Sleep -Milliseconds (40 * $try)
        } finally {
            if ($fs) { $fs.Dispose() }
        }
    }
    return $false
}

function Write-Log([string]$Msg) {
    if ((Test-Path -LiteralPath $LogFile) -and ((Get-Item -LiteralPath $LogFile).Length -gt 5242880)) {
        try { Move-Item -Path $LogFile -Destination (Join-Path $ScriptDir "izleyici.log.old") -Force -ErrorAction Stop } catch { }
    }
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    [void](Add-SharedText $LogFile "[$ts] [$Mode $Course] $Msg")
}

function Update-LiveRunState(
    [string]$State = "running",
    [int]$Step = 0,
    [int]$TotalSteps = 0,
    [int]$Percent = 0,
    [string]$StageTitle = "",
    [string]$StageDetail = "",
    [string]$ActiveModel = "",
    [string]$ActiveTarget = "",
    [int]$AgyPid = 0,
    [int]$AgyElapsedSec = 0,
    [string]$Summary = "",
    [string]$EventLine = ""
) {
    if ($NoExecute -or $DryRun) { return }
    try {
        if (-not [string]::IsNullOrWhiteSpace($EventLine)) {
            $hms = Get-Date -Format "HH:mm:ss"
            $script:LiveRecentEvents.Add("[$hms] $EventLine")
            while ($script:LiveRecentEvents.Count -gt 8) {
                $script:LiveRecentEvents.RemoveAt(0)
            }
        }
        $nowIso = (Get-Date).ToString("o")
        $finishedAt = if ($State -in @("completed", "failed", "paused", "stopped")) { $nowIso } else { $null }
        $durSec = [int][Math]::Round($script:LiveRunStopwatch.Elapsed.TotalSeconds)
        $payload = [ordered]@{
            state         = $State
            pid           = $PID
            mode          = $Mode
            course        = $Course
            startedAt     = $script:LiveRunStartedIso
            updatedAt     = $nowIso
            finishedAt    = $finishedAt
            durationSec   = $durSec
            step          = $Step
            totalSteps    = $TotalSteps
            percent       = $Percent
            stageTitle    = $StageTitle
            stageDetail   = $StageDetail
            activeModel   = $ActiveModel
            activeTarget  = $ActiveTarget
            agyPid        = $AgyPid
            agyElapsedSec = $AgyElapsedSec
            summary       = $Summary
            recentEvents  = @($script:LiveRecentEvents)
        }
        $tmpFile = "$LiveStateFile.tmp"
        $json = $payload | ConvertTo-Json -Depth 4
        Set-Content -Path $tmpFile -Value $json -Encoding UTF8
        Move-Item -LiteralPath $tmpFile -Destination $LiveStateFile -Force
    } catch { }
}

function Write-Stage([int]$Step, [int]$TotalSteps, [int]$Percent, [string]$Title, [string]$Detail = "") {
    $script:CurStep  = $Step
    $script:CurTotal = $TotalSteps
    $script:CurPct   = $Percent
    $logSuffix = if ($Detail) { " - $Detail" } else { "" }
    Write-Log "[ASAMA $Step/$TotalSteps] $Title$logSuffix"
    $evLine = if ($Detail) { "${Title}: $Detail" } else { $Title }
    Update-LiveRunState -State "running" -Step $Step -TotalSteps $TotalSteps -Percent $Percent -StageTitle $Title -StageDetail $Detail -EventLine $evLine
    if ($script:LockAcquired -and (Test-Path -LiteralPath $LockFile)) {
        try {
            $lockPayload = "PID=$PID|Mode=$Mode|Started=$($script:LiveRunStartedIso)|Stage=$Step/$TotalSteps $Title"
            Set-Content -Path $LockFile -Value $lockPayload -Encoding UTF8
        } catch { }
    }
}

if (-not [string]::IsNullOrWhiteSpace($Course) -and ($Courses -notcontains $Course)) {
    Write-Log "[UYARI] Bilinmeyen ders parametresi: '$Course' (tanimli dersler: $($Courses -join ', ')). Cikiliyor."
    exit 0
}

function Test-IsExamPackFile([System.IO.FileInfo]$FileInfo) {
    if ($null -eq $FileInfo) { return $false }
    if ($FileInfo.FullName -match "[\\/]Sinav_Paketleri([\\/]|$)") { return $true }
    if ($FileInfo.Extension.ToLower() -eq ".tex") {
        if ($FileInfo.Name -like "*_Paket.tex") { return $true }
        try {
            $head = Get-Content -LiteralPath $FileInfo.FullName -TotalCount 10 -Encoding UTF8 -ErrorAction SilentlyContinue
            if ($head -and (($head -join "`n") -match [regex]::Escape($AutoExamPackMarker))) {
                return $true
            }
        } catch { }
    }
    return $false
}

function Clear-StaleWatcherLock(
    [string]$TargetLockFile = $LockFile,
    [int]$TtlMinutes = $LockTtlMin
) {
    if (-not (Test-Path -LiteralPath $TargetLockFile)) {
        return [PSCustomObject]@{ hadLock = $false; cleared = $false; alive = $false; pid = 0 }
    }
    $rawLock = ""
    try { $rawLock = (Get-Content -LiteralPath $TargetLockFile -Raw -Encoding UTF8).Trim() } catch { $rawLock = "" }
    $lockedPid = 0
    if ($rawLock -match "PID[:=]\s*(\d+)") {
        $lockedPid = [int]$matches[1]
    } elseif ($rawLock -match "^\d+$") {
        $lockedPid = [int]$rawLock
    }
    $procAlive = $false
    if ($lockedPid -gt 0) {
        $proc = Get-Process -Id $lockedPid -ErrorAction SilentlyContinue
        if ($proc -and ($proc.ProcessName -match "powershell|pwsh")) {
            $procAlive = $true
        }
    }
    $age = (Get-Date) - (Get-Item -LiteralPath $TargetLockFile).LastWriteTime
    if ($rawLock -match "Started[:=]\s*([^|\r\n]+)") {
        try {
            $parsedStart = [datetime]::Parse($matches[1].Trim())
            $age = (Get-Date) - $parsedStart
        } catch { }
    }
    if ($procAlive -and ($age.TotalMinutes -lt $TtlMinutes)) {
        return [PSCustomObject]@{ hadLock = $true; cleared = $false; alive = $true; pid = $lockedPid }
    }
    Remove-Item -LiteralPath $TargetLockFile -Force -ErrorAction SilentlyContinue
    return [PSCustomObject]@{ hadLock = $true; cleared = $true; alive = $procAlive; pid = $lockedPid }
}

function Acquire-Lock {
    $lockCheck = Clear-StaleWatcherLock -TargetLockFile $LockFile -TtlMinutes $LockTtlMin
    if ($lockCheck.hadLock -and (-not $lockCheck.cleared) -and ($Mode -in @("NightPipeline", "DailyAudit"))) {
        # The night run is scheduled at the same minute as the short NewFileWatch scan; skipping
        # on that lock meant the nightly audit never ran. Wait (max 10 min) for a short holder.
        $waitUntil = (Get-Date).AddMinutes(10)
        Write-Log "[KILIT_BEKLENIYOR] Kilit PID $($lockCheck.pid) tarafindan tutuluyor; en fazla 10 dk bekleniyor."
        while ((Get-Date) -lt $waitUntil) {
            Start-Sleep -Seconds 15
            $lockCheck = Clear-StaleWatcherLock -TargetLockFile $LockFile -TtlMinutes $LockTtlMin
            if (-not ($lockCheck.hadLock -and (-not $lockCheck.cleared))) { break }
        }
    }
    if ($lockCheck.hadLock -and (-not $lockCheck.cleared)) {
        Write-Log "Baska bir agy islemi devam ediyor (lock aktif, PID: $($lockCheck.pid)), atlaniyor."
        return $false
    }
    if ($lockCheck.cleared) {
        Write-Log "[BAYAT_KILIT_TEMIZLENDI] Onceki surec (PID: $($lockCheck.pid)) artik calismiyor veya suresi doldu; kilit sifirlandi."
    }
    $lockPayload = "PID=$PID|Mode=$Mode|Started=$((Get-Date).ToString('o'))"
    Set-Content -Path $LockFile -Value $lockPayload -Encoding UTF8
    return $true
}

function Release-Lock {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}

function Test-PauseRequested {
    if (Test-Path -LiteralPath $PauseLockFile) {
        if (-not $script:PauseLogged) {
            Write-Log "[GUVENLI_DURAKLAT_AKTIF] .pause.lock tespit edildi; yeni LLM gorevi baslatilmadan duraklatiliyor."
            $script:PauseLogged = $true
        }
        return $true
    }
    return $false
}

function Get-WorkspaceRelPath([string]$FullPath) {
    if ([string]::IsNullOrWhiteSpace($FullPath)) { return "" }
    $normRoot = $RootDir.TrimEnd('\', '/')
    if ($FullPath.StartsWith($normRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        return ($FullPath.Substring($normRoot.Length).TrimStart('\', '/') -replace '\\', '/')
    }
    return ([System.IO.Path]::GetFileName($FullPath))
}

function Set-FileStatusEntry(
    [string]$CourseName,
    [System.IO.FileInfo]$FileInfo,
    [string]$Status,
    [string]$Reason = ""
) {
    if ($null -eq $FileInfo) { return }
    $relPath = Get-WorkspaceRelPath $FileInfo.FullName
    $key = "$CourseName|$relPath"
    $script:FileStatusMap[$key] = [PSCustomObject]@{
        course    = $CourseName
        fileName  = $FileInfo.Name
        relPath   = $relPath
        status    = $Status
        reason    = $Reason
        updatedAt = (Get-Date).ToString("o")
    }
}

function Save-FileStatuses {
    $items = @($script:FileStatusMap.Values)
    $json = ConvertTo-Json -InputObject @($items) -Depth 4
    if ([string]::IsNullOrWhiteSpace($json)) { $json = "[]" }
    Set-Content -Path $FileStatusesFile -Value $json -Encoding UTF8
}

function Test-FileSyncStable([System.IO.FileInfo]$FileInfo) {
    if ($null -eq $FileInfo) { return $false }
    $path = $FileInfo.FullName
    if ([string]::IsNullOrWhiteSpace($path) -or (-not (Test-Path -LiteralPath $path))) { return $false }

    $fs = $null
    try {
        $fs = [System.IO.File]::Open($path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
    } catch {
        return $false
    } finally {
        if ($fs) { $fs.Dispose() }
    }

    try {
        $freshInfo = New-Object System.IO.FileInfo($path)
        if (-not $freshInfo.Exists) { return $false }
        $ageSec = ((Get-Date) - $freshInfo.LastWriteTime).TotalSeconds
        if ($VerifySync -or ($ageSec -lt 120)) {
            $len1 = $freshInfo.Length
            $utc1 = $freshInfo.LastWriteTimeUtc
            Start-Sleep -Seconds $SyncStabilitySec
            $reInfo = New-Object System.IO.FileInfo($path)
            if (-not $reInfo.Exists) { return $false }
            if (($reInfo.Length -ne $len1) -or ($reInfo.LastWriteTimeUtc -ne $utc1)) {
                return $false
            }
            $fs2 = $null
            try {
                $fs2 = [System.IO.File]::Open($path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            } finally {
                if ($fs2) { $fs2.Dispose() }
            }
        }
        return $true
    } catch {
        return $false
    }
}

function Assert-SyncStableOrRecord([string]$CourseName, [System.IO.FileInfo]$FileInfo) {
    if ($null -eq $FileInfo) { return $false }
    $path = $FileInfo.FullName
    if ($script:SyncPendingThisRun.ContainsKey($path)) {
        return $false
    }
    $sig = "$($FileInfo.Length)|$($FileInfo.LastWriteTimeUtc.Ticks)"
    if ($script:VerifiedStableThisRun.ContainsKey($path) -and ($script:VerifiedStableThisRun[$path] -eq $sig)) {
        $fsQuick = $null
        try {
            $fsQuick = [System.IO.File]::Open($path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None)
            return $true
        } catch {
            $script:VerifiedStableThisRun.Remove($path)
        } finally {
            if ($fsQuick) { $fsQuick.Dispose() }
        }
    }
    if (Test-FileSyncStable $FileInfo) {
        $latest = New-Object System.IO.FileInfo($path)
        if ($latest.Exists) {
            $script:VerifiedStableThisRun[$path] = "$($latest.Length)|$($latest.LastWriteTimeUtc.Ticks)"
            return $true
        }
    }
    $script:SyncPendingThisRun[$path] = $true
    if (-not $script:SyncPendingLogged.ContainsKey($path)) {
        Write-Log "[SYNC_BEKLEMEDE] Dosya kilitli veya senkronize ediliyor, atlaniyor: $CourseName / $($FileInfo.Name)"
        $script:SyncPendingLogged[$path] = $true
    }
    Set-FileStatusEntry $CourseName $FileInfo "SyncPending" "File locked or actively syncing"
    return $false
}

function Get-ClassOverride([System.IO.FileInfo]$FileInfo) {
    # siniflandirma-kapisi.py'nin (Hydrogen / kullanici karari) yazdigi tur: "Odev" | "DersNotu" | $null
    try {
        $ovPath = Join-Path $ScriptDir "siniflandirma-override.json"
        if (-not (Test-Path -LiteralPath $ovPath)) { return $null }
        $rel = $FileInfo.FullName.Substring($RootDir.Length).TrimStart('\')
        $course = ($rel -split '\\')[0]
        $ov = Get-Content -LiteralPath $ovPath -Raw -Encoding UTF8 | ConvertFrom-Json
        $key = "$course|$($FileInfo.Name.ToLower())"
        $val = $ov.PSObject.Properties[$key]
        if ($val) { return [string]$val.Value }
    } catch { }
    return $null
}

function Test-IsHomeworkFile([System.IO.FileInfo]$FileInfo) {
    $ov = Get-ClassOverride $FileInfo
    if ($ov) { return ($ov -eq "Odev") }
    return (($FileInfo.BaseName -match $HomeworkPattern) -and ($FileInfo.BaseName -notmatch $ProjectSkipPattern))
}

function Test-IsTopicFile([System.IO.FileInfo]$FileInfo) {
    $ov = Get-ClassOverride $FileInfo
    if ($ov) { return ($ov -eq "DersNotu") }
    return (($FileInfo.BaseName -notmatch $HomeworkPattern) -and ($FileInfo.BaseName -notmatch $ProjectSkipPattern))
}

function Invoke-ClassificationGate([int]$MaxHydrogen = 4) {
    # Yeni ham dosyalari islenmeden once siniflandirir (0-token sinyaller + Hydrogen hakem).
    if ($DryRun) { return }
    $gate = Join-Path $RootDir ".agent\scripts\siniflandirma-kapisi.py"
    if (-not (Test-Path -LiteralPath $gate)) { return }
    try {
        $raw = & python $gate aday --root "$RootDir" --state "$ScriptDir" --limit $MaxHydrogen 2>$null
        $res = ($raw -join "`n") | ConvertFrom-Json
        foreach ($l in @($res.loglar)) { if ($l) { Write-Log $l } }
        foreach ($b in @($res.bildirimler)) { if ($b) { Send-AkeNotification -Config $Cfg -EventType $b.olay -Title $b.baslik -Message $b.mesaj } }
        $asked = 0
        foreach ($job in @($res.hydrogen)) {
            if (-not $job) { continue }
            if (Test-PauseRequested) { break }
            $script:CurrentTelemetrySkill = "siniflandirma"
            try { [void](Invoke-HydrogenLowAgy $job.prompt $job.etiket 6) } finally { $script:CurrentTelemetrySkill = "" }
            $asked++
        }
        if ($asked -gt 0 -or @($res.hydrogen).Count -eq 0) {
            $raw2 = & python $gate karar --root "$RootDir" --state "$ScriptDir" 2>$null
            $res2 = ($raw2 -join "`n") | ConvertFrom-Json
            foreach ($l in @($res2.loglar)) { if ($l) { Write-Log $l } }
            foreach ($b in @($res2.bildirimler)) { if ($b) { Send-AkeNotification -Config $Cfg -EventType $b.olay -Title $b.baslik -Message $b.mesaj } }
        }
    } catch {
        Write-Log "[SINIFLANDIRMA_UYARI] Siniflandirma kapisi hatasi: $($_.Exception.Message)"
    }
}

function Get-RawFiles([string]$CourseName) {
    $pendingRoot = Join-Path $RootDir "$CourseName\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
    if (-not (Test-Path -LiteralPath $pendingRoot)) {
        return @()
    }
    $files = @(Get-ChildItem -Recurse -File -Path $pendingRoot | Where-Object { $AllowedExts -contains $_.Extension.ToLower() })
    return @($files | Where-Object { Assert-SyncStableOrRecord $CourseName $_ })
}

function Has-CompletedPdf([string]$CourseName, [string]$BaseName) {
    $legacyPdf = Join-Path $RootDir "$CourseName\03_LaTeX_Kaynaklari\$BaseName.pdf"
    if (Test-Path -LiteralPath $legacyPdf) { return $true }
    $pdfRoot = Join-Path $RootDir "$CourseName\03_LaTeX_Kaynaklari\PDF"
    if (Test-Path -LiteralPath $pdfRoot) {
        $found = Get-ChildItem -Recurse -File -Path $pdfRoot -Filter "$BaseName.pdf" -ErrorAction SilentlyContinue
        if ($found.Count -gt 0) { return $true }
    }
    return $false
}

function Get-IncompleteMarkdownList([string]$CourseName, [string]$SubFolder) {
    $dir = Join-Path $RootDir "$CourseName\$SubFolder"
    $list = @()
    if (-not (Test-Path -LiteralPath $dir)) { return $list }
    $mds = Get-ChildItem -Recurse -File -Path $dir -Filter "*.md" | Where-Object {
        $_.FullName -notmatch "[\\/]Sinav_Paketleri([\\/]|$)"
    }
    foreach ($m in $mds) {
        $raw = Get-Content -LiteralPath $m.FullName -Raw -Encoding UTF8
        if ($raw -notmatch "<!--\s*TAMAMLANDI\s*-->") {
            $list += $m
        }
    }
    return $list
}

function Get-WorkflowName([string]$CourseName) {
    return ($CourseName.ToLower() -replace "_", "") + "-isleyici.md"
}

$script:LockAcquired = $false

function Ensure-TurnLock {
    if ($script:LockAcquired) { return $true }
    if (Acquire-Lock) {
        $script:LockAcquired = $true
        return $true
    }
    return $false
}

function Test-InternetConnection {
    foreach ($ip in @("1.1.1.1", "8.8.8.8")) {
        $client = $null
        try {
            $client = New-Object System.Net.Sockets.TcpClient
            $ar = $client.BeginConnect($ip, 443, $null, $null)
            if ($ar.AsyncWaitHandle.WaitOne(2500, $false) -and $client.Connected) {
                $client.EndConnect($ar)
                return $true
            }
        } catch { } finally {
            if ($client) { $client.Dispose() }
        }
    }
    return $false
}

function Wait-ForInternet([int]$MaxChecks = 3, [int]$DelaySec = 30) {
    $hasWifiHelper = [bool](Get-Command Ensure-AkeWifiConnected -ErrorAction SilentlyContinue)
    $midCheck = if ($MaxChecks -ge 4) { [int][math]::Ceiling($MaxChecks / 2) } else { 0 }
    for ($i = 1; $i -le $MaxChecks; $i++) {
        if (Test-InternetConnection) { return $true }
        if ($hasWifiHelper -and (($i -eq 1) -or ($midCheck -gt 1 -and $i -eq $midCheck))) {
            if (Ensure-AkeWifiConnected -LogFile $LogFile -LockDir $ScriptDir -QuietWhenOnline) {
                return $true
            }
        }
        Write-Log "[BAGLANTI_BEKLEME] Internet kesildi, bekleniyor ($i/$MaxChecks)..."
        Start-Sleep -Seconds $DelaySec
    }
    return (Test-InternetConnection)
}

function Get-AgySessions {
    if (-not (Test-Path -LiteralPath $SessionsFile)) { return @() }
    try {
        $raw = Get-Content -LiteralPath $SessionsFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return @() }
        $parsed = $raw | ConvertFrom-Json
        if ($null -eq $parsed) { return @() }
        return @($parsed)
    } catch {
        return @()
    }
}

function Get-LastSessionId([string]$TargetDesc, [string]$Model) {
    if ([string]::IsNullOrWhiteSpace($TargetDesc)) { return $null }
    $cutoff = (Get-Date).AddHours(-24)
    $sessions = @(Get-AgySessions)
    $match = $sessions | Where-Object {
        ($_.Target -eq $TargetDesc) -and ($_.Model -eq $Model) -and ($_.ConversationId)
    } | Select-Object -Last 1
    if ($match) {
        try {
            if ([datetime]::Parse($match.Timestamp) -ge $cutoff) {
                return [string]$match.ConversationId
            }
        } catch { }
    }
    return $null
}

function Parse-ModelSpec([string]$ModelSpec) {
    $raw = if ($ModelSpec) { $ModelSpec.Trim() } else { "" }
    if ($raw -match '^claude:([^:]+)(?::([^:]+))?$') {
        $mName = $matches[1].Trim()
        $mEffort = if ($matches[2]) { $matches[2].Trim() } else { "" }
        return [PSCustomObject]@{
            Provider     = "claude"
            Model        = $mName
            Effort       = $mEffort
            Raw          = $raw
            ResumePrefix = "claude --resume"
        }
    }
    if ($raw -match '^agy:(.+)$') {
        $mName = $matches[1].Trim()
        return [PSCustomObject]@{
            Provider     = "agy"
            Model        = $mName
            Effort       = ""
            Raw          = $raw
            ResumePrefix = "agy --conversation"
        }
    }
    return [PSCustomObject]@{
        Provider     = "agy"
        Model        = $raw
        Effort       = ""
        Raw          = $raw
        ResumePrefix = "agy --conversation"
    }
}

function Test-ClaudeQuotaPaused {
    if (-not (Test-Path -LiteralPath $ClaudePauseFile)) { return $false }
    try {
        $raw = Get-Content -LiteralPath $ClaudePauseFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $false }
        $d = $raw | ConvertFrom-Json
        if ($d.retry_after) {
            $until = [datetime]::Parse([string]$d.retry_after)
            if ((Get-Date) -lt $until) { return $true }
        }
        Remove-Item -LiteralPath $ClaudePauseFile -Force -ErrorAction SilentlyContinue
    } catch { }
    return $false
}

function Set-ClaudeQuotaPauseFromLog([string]$ErrDetail = "") {
    $errLogFile = Join-Path $ScriptDir "canli-hata.log"
    $txt = $ErrDetail
    if ([string]::IsNullOrWhiteSpace($txt) -and (Test-Path -LiteralPath $errLogFile)) {
        try { $txt = Get-Content -LiteralPath $errLogFile -Raw -Encoding UTF8 } catch { }
    }
    if ($txt -match "(?i)(rate[\s_-]*limit|usage[\s_-]*limit|429|overloaded|quota|limit\s+reached|hit\s+your\s+limit)") {
        $now = Get-Date
        $until = $now.AddMinutes(20)
        $obj = [PSCustomObject]@{
            paused_at   = $now.ToString("o")
            retry_after = $until.ToString("o")
            provider    = "claude"
            reason      = "CLAUDE_RATE_LIMIT"
        }
        $obj | ConvertTo-Json -Depth 3 | Set-Content -Path $ClaudePauseFile -Encoding UTF8
        Write-Log "[CLAUDE_KOTA_BEKLEME] Claude rate/usage limiti algilandi; 20 dk ($($until.ToString('HH:mm'))) yedek modele yonlendirilecek."
    }
}

function Save-AgySessionRecord([string]$TargetDesc, [string]$Model, [string]$ConvId, [int]$ExitCode, $DurationSec = $null, $TotalTokens = $null) {
    if ([string]::IsNullOrWhiteSpace($ConvId)) { return }
    $spec = Parse-ModelSpec $Model
    $resumeCmd = "$($spec.ResumePrefix) $ConvId"
    $list = @(Get-AgySessions)
    $list += [PSCustomObject]@{
        Timestamp      = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        Target         = $TargetDesc
        Provider       = $spec.Provider
        Model          = $Model
        ConversationId = $ConvId
        ResumeCmd      = $resumeCmd
        ExitCode       = $ExitCode
        DurationSec    = $DurationSec
        TotalTokens    = $TotalTokens
    }
    if ($list.Count -gt 200) {
        $list = @($list | Select-Object -Last 200)
    }
    $list | ConvertTo-Json -Depth 3 | Set-Content -Path $SessionsFile -Encoding UTF8
}

function Invoke-Agy([string]$Model, [string]$PromptText, [string]$TargetDesc = "", [int]$TimeoutMinutes = 15) {
    if (Test-PauseRequested) {
        return $false
    }
    $spec = Parse-ModelSpec $Model
    $isClaude = ($spec.Provider -eq "claude")
    $cliName = if ($isClaude) { "claude" } else { "agy" }
    $exeToRun = if ($isClaude) { $ClaudeExe } else { $AgyExe }

    if ([string]::IsNullOrWhiteSpace($exeToRun) -or (-not (Test-Path -LiteralPath $exeToRun))) {
        Write-Log "HATA: ${cliName}.exe bulunamadi: $exeToRun"
        return $false
    }
    if (-not (Test-InternetConnection)) {
        if (-not (Wait-ForInternet 8 5)) {
            Write-Log "[BAGLANTI_YOK] Internet baglantisi yok (40sn beklendi), $cliName baslatilmadi -> Hedef: $TargetDesc"
            return $false
        }
        Write-Log "[BAGLANTI_GELDI] Uyanma sonrasi internet baglantisi kuruldu -> Hedef: $TargetDesc"
    }
    if (-not (Ensure-TurnLock)) { return $false }

    $errLogFile = Join-Path $ScriptDir "canli-hata.log"
    $safePrompt = '"' + (($PromptText -replace "`r?`n", " ") -replace '"', '\"') + '"'
    $resumeId = Get-LastSessionId $TargetDesc $Model
    $telemetrySkill = if ($script:CurrentTelemetrySkill) { $script:CurrentTelemetrySkill } else { $Mode }
    $agyTimer = [System.Diagnostics.Stopwatch]::StartNew()

    for ($attempt = 1; $attempt -le 2; $attempt++) {
        if ($isClaude) {
            $argStr = "-p $safePrompt --model $($spec.Model) --output-format json --dangerously-skip-permissions"
            if (-not [string]::IsNullOrWhiteSpace($spec.Effort)) {
                $argStr += " --effort $($spec.Effort)"
            }
            if ($resumeId) {
                $argStr += " --resume $resumeId"
            }
        } else {
            $argStr = "-p $safePrompt --model $($spec.Model) --output-format json --dangerously-skip-permissions"
            if ($resumeId) {
                $argStr += " --conversation $resumeId"
            }
        }
        $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Set-Content -Path $LiveLogFile -Value "=== [$ts] [$Mode $Course] Model: $Model ($cliName, Deneme $attempt) | Hedef: $TargetDesc ===" -Encoding UTF8
        Write-Log "$cliName baslatiliyor (Deneme $attempt, Max ${TimeoutMinutes}dk) -> Model: $Model | Hedef: $TargetDesc"
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $exeToRun
        $psi.Arguments = $argStr
        $psi.WorkingDirectory = if ($script:ActiveStagingDir -and (Test-Path -LiteralPath $script:ActiveStagingDir)) { $script:ActiveStagingDir } else { $RootDir }
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardInput = $isClaude
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
        $psi.StandardErrorEncoding = New-Object System.Text.UTF8Encoding($false)
        $proc = [System.Diagnostics.Process]::Start($psi)
        if ($isClaude) {
            try { $proc.StandardInput.Close() } catch { }
        }
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $maxMs = $TimeoutMinutes * 60 * 1000
        $lastBeatLogSec = 0
        while (-not $proc.WaitForExit(2000)) {
            $elMs = $agyTimer.ElapsedMilliseconds
            $elSec = [int][Math]::Floor($elMs / 1000)
            Update-LiveRunState -State "running" -Step $script:CurStep -TotalSteps $script:CurTotal -Percent $script:CurPct -StageTitle "LLM Modeli Çalışıyor ($Model)" -StageDetail "Hedef: $TargetDesc (Deneme $attempt)" -ActiveModel $Model -ActiveTarget $TargetDesc -AgyPid $proc.Id -AgyElapsedSec $elSec
            if (($elSec - $lastBeatLogSec) -ge 15) {
                $lastBeatLogSec = $elSec
                $hbTs = Get-Date -Format "HH:mm:ss"
                [void](Add-SharedText $LiveLogFile "[$hbTs] [CANLI] Model calisiyor ($Model) | Gecen sure: ${elSec} sn | Hedef: $TargetDesc")
            }
            if ($elMs -ge $maxMs) { break }
        }
        $finished = $proc.HasExited
        if (-not $finished) {
            Write-Log "[ZAMAN_ASIMI] $cliName ($TimeoutMinutes dk) suresini asti, sonlandiriliyor -> $TargetDesc"
            try { & taskkill /PID $($proc.Id) /T /F 2>&1 | Out-Null } catch { }
            $code = 124
        } else {
            $proc.WaitForExit()
            $code = $proc.ExitCode
        }
        $rawOut = ""
        try {
            if ($outTask.IsCompleted) { $rawOut = $outTask.Result }
            if ($errTask.IsCompleted -and $errTask.Result) { Set-Content -Path $errLogFile -Value $errTask.Result -Encoding UTF8 }
        } catch { }
        $proc.Dispose()

        $convId = $null
        $durSec = $null
        $totTok = $null
        if (-not [string]::IsNullOrWhiteSpace($rawOut)) {
            $jsonLine = ($rawOut -split "`r?`n" | Where-Object { $_ -match '"(conversation_id|session_id)"' } | Select-Object -Last 1)
            if ($jsonLine) {
                try {
                    $j = $jsonLine | ConvertFrom-Json
                    if ($j.conversation_id) { $convId = [string]$j.conversation_id }
                    elseif ($j.session_id) { $convId = [string]$j.session_id }

                    if ($null -ne $j.duration_seconds) { $durSec = $j.duration_seconds }
                    elseif ($null -ne $j.duration_ms) { $durSec = [Math]::Round(([double]$j.duration_ms) / 1000.0, 2) }

                    if ($j.usage) {
                        if ($null -ne $j.usage.total_tokens) {
                            $totTok = $j.usage.total_tokens
                        } else {
                            $inT = if ($null -ne $j.usage.input_tokens) { [int]$j.usage.input_tokens } else { 0 }
                            $outT = if ($null -ne $j.usage.output_tokens) { [int]$j.usage.output_tokens } else { 0 }
                            $crT = if ($null -ne $j.usage.cache_read_input_tokens) { [int]$j.usage.cache_read_input_tokens } else { 0 }
                            $ccT = if ($null -ne $j.usage.cache_creation_input_tokens) { [int]$j.usage.cache_creation_input_tokens } else { 0 }
                            if (($inT + $outT + $crT + $ccT) -gt 0) { $totTok = $inT + $outT + $crT + $ccT }
                        }
                    }

                    if ($isClaude -and ($j.is_error -eq $true)) {
                        $code = if ($code -eq 0) { 1 } else { $code }
                        if ($j.result) { Set-Content -Path $errLogFile -Value ([string]$j.result) -Encoding UTF8 }
                    }

                    if ($j.response) { [void](Add-SharedText $LiveLogFile ([string]$j.response)) }
                    elseif ($j.result) { [void](Add-SharedText $LiveLogFile ([string]$j.result)) }
                    else { [void](Add-SharedText $LiveLogFile ([string]$rawOut)) }
                } catch {
                    [void](Add-SharedText $LiveLogFile ([string]$rawOut))
                }
            } else {
                [void](Add-SharedText $LiveLogFile ([string]$rawOut))
            }
        }
        if ($convId) {
            $resumeId = $convId
            Save-AgySessionRecord $TargetDesc $Model $convId $code $durSec $totTok
            Write-Log "[OTURUM] ID: $convId | Komut: $($spec.ResumePrefix) $convId | Hedef: $TargetDesc"
        }

        $agyElapsed = [Math]::Round($agyTimer.Elapsed.TotalSeconds, 1)
        Write-Log "$cliName tamamlandi (ExitCode: $code, Sure: ${agyElapsed}sn) | Hedef: $TargetDesc"
        if ($code -eq 0) {
            Update-LiveRunState -State "running" -Step $script:CurStep -TotalSteps $script:CurTotal -Percent $script:CurPct -StageTitle "Model Yanıtı Alındı ($Model)" -StageDetail "Tamamlandı: $TargetDesc (${agyElapsed} sn)" -ActiveModel "" -ActiveTarget "" -AgyPid 0 -AgyElapsedSec 0 -EventLine "Model tamamlandı ($Model, ${agyElapsed} sn): $TargetDesc"
            $agyTimer.Stop()
            Write-AkeTelemetry -Config $Cfg -Course $Course -Skill $telemetrySkill -Model $Model -FallbackUsed ([bool]$script:CurrentFallbackUsed) -DurationSec $agyTimer.Elapsed.TotalSeconds -PdfRetries 0 -Status "success" -Target $TargetDesc
            return $true
        }

        $errText = ""
        if (Test-Path -LiteralPath $errLogFile) {
            try { $errText = Get-Content -LiteralPath $errLogFile -Raw -Encoding UTF8 } catch { }
        }
        $shortErr = ""
        if (-not [string]::IsNullOrWhiteSpace($errText)) {
            if ($errText -match '"short_error"\s*:\s*"([^"]+)"') {
                $shortErr = $matches[1]
            } else {
                $firstLine = ($errText -split "`r?`n" | Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Select-Object -First 1)
                if ($firstLine) { $shortErr = $firstLine.Trim() }
            }
            if ($shortErr.Length -gt 180) { $shortErr = $shortErr.Substring(0, 180) + "..." }
        }
        if (-not [string]::IsNullOrWhiteSpace($shortErr)) {
            Write-Log "[AGY_HATA_DETAY] ExitCode: $code | Model: $Model | $shortErr"
        }
        Update-LiveRunState -State "running" -Step $script:CurStep -TotalSteps $script:CurTotal -Percent $script:CurPct -StageTitle "Model Başarısız ($Model)" -StageDetail $(if ($shortErr) { $shortErr } else { "ExitCode: $code" }) -ActiveModel "" -ActiveTarget "" -AgyPid 0 -AgyElapsedSec 0 -EventLine "Model başarısız ($Model, ExitCode=$code)"
        if (($attempt -eq 1) -and ($errText -match "(?i)(empty conversation id|failed to start conversation)")) {
            Write-Log "[GECICI_CLI_HATASI] Backend bos oturum ID dondurdu; 8sn beklenip ayni model tekrar deneniyor -> $TargetDesc"
            $resumeId = $null
            Start-Sleep -Seconds 8
            continue
        }

        if (($attempt -eq 1) -and (-not (Test-InternetConnection))) {
            Write-Log "[BAGLANTI_KOPTU] Islem sirasinda internet kesildi, geri gelmesi bekleniyor..."
            if (Wait-ForInternet 3 30) {
                Write-Log "[BAGLANTI_GELDI] Internet geri geldi, ayni islem yeniden deneniyor -> $TargetDesc"
                continue
            }
            Write-Log "[BAGLANTI_YOK] Internet gelmedi, islem iptal edildi -> $TargetDesc"
            $agyTimer.Stop()
            Write-AkeTelemetry -Config $Cfg -Course $Course -Skill $telemetrySkill -Model $Model -FallbackUsed ([bool]$script:CurrentFallbackUsed) -DurationSec $agyTimer.Elapsed.TotalSeconds -PdfRetries 0 -Status "failed" -Target $TargetDesc
            return $false
        }
        break
    }
    $agyTimer.Stop()
    Write-AkeTelemetry -Config $Cfg -Course $Course -Skill $telemetrySkill -Model $Model -FallbackUsed ([bool]$script:CurrentFallbackUsed) -DurationSec $agyTimer.Elapsed.TotalSeconds -PdfRetries 0 -Status "failed" -Target $TargetDesc
    return $false
}

function Get-QuotaPauseData {
    if (-not (Test-Path -LiteralPath $GeminiPauseFile)) { return $null }
    try {
        $raw = Get-Content -LiteralPath $GeminiPauseFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Save-QuotaPauseData(
    [datetime]$PausedAt,
    [datetime]$RetryAfter,
    [int]$BackoffStep,
    [string]$ErrorCode,
    [bool]$ManualLock = $false
) {
    $pIso = $PausedAt.ToString("o")
    $rIso = $RetryAfter.ToString("o")
    $obj = [PSCustomObject]@{
        paused_at    = $pIso
        retry_after  = $rIso
        backoff_step = $BackoffStep
        error_code   = $ErrorCode
        manual_lock  = $ManualLock
        PausedAt     = $pIso
        PauseUntil   = $rIso
        Reason       = "GEMINI_SHARED_QUOTA_EXHAUSTED ($ErrorCode)"
    }
    $obj | ConvertTo-Json -Depth 3 | Set-Content -Path $GeminiPauseFile -Encoding UTF8
}

function Invoke-QuotaProbe {
    $pauseData = Get-QuotaPauseData
    if ($pauseData -and ($pauseData.manual_lock -eq $true)) {
        Write-Log "[KOTA_PROBE_KILITLI] manual_lock aktif; kota testi atlandi."
        return [PSCustomObject]@{
            ok          = $false
            reason      = "manual_lock"
            manual_lock = $true
            checked_at  = (Get-Date).ToString("o")
        }
    }

    if (-not (Test-InternetConnection)) {
        return [PSCustomObject]@{
            ok         = $false
            reason     = "offline"
            checked_at = (Get-Date).ToString("o")
        }
    }

    if ([string]::IsNullOrWhiteSpace($AgyExe) -or (-not (Test-Path -LiteralPath $AgyExe))) {
        return [PSCustomObject]@{
            ok         = $false
            reason     = "agy_not_found"
            checked_at = (Get-Date).ToString("o")
        }
    }

    $probeModel = if ($Cfg.Models.LightPrimary) { [string]$Cfg.Models.LightPrimary } else { "gemini-4-hydrogen-low" }
    $argStr = '-p "Reply with OK." --model ' + $probeModel + ' --output-format json'
    $code = 1
    $stdOut = ""
    $errOut = ""
    $proc = $null
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $AgyExe
        $psi.Arguments = $argStr
        $psi.WorkingDirectory = if ($script:ActiveStagingDir -and (Test-Path -LiteralPath $script:ActiveStagingDir)) { $script:ActiveStagingDir } else { $RootDir }
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $finished = $proc.WaitForExit(15000)
        if (-not $finished) {
            try { & taskkill /PID $($proc.Id) /T /F 2>&1 | Out-Null } catch { }
            $code = 124
        } else {
            $proc.WaitForExit()
            $code = $proc.ExitCode
        }
        try {
            if ($outTask.IsCompleted) { $stdOut = $outTask.Result }
            if ($errTask.IsCompleted) { $errOut = $errTask.Result }
        } catch { }
    } catch {
        $code = 1
        $errOut = $_.Exception.Message
    } finally {
        if ($proc) { $proc.Dispose() }
    }

    $now = Get-Date
    if ($code -eq 0) {
        if (Test-Path -LiteralPath $GeminiPauseFile) {
            Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
        }
        Write-Log "[KOTA_PROBE_BASARILI] Model '$probeModel' yanit verdi; birincil Gemini havuzu acildi."
        return [PSCustomObject]@{
            ok         = $true
            reason     = "ok"
            model      = $probeModel
            exit_code  = 0
            cleared    = $true
            checked_at = $now.ToString("o")
        }
    }

    $prevStep = 0
    $pausedAt = $now
    if ($pauseData) {
        if ($null -ne $pauseData.backoff_step) {
            try { $prevStep = [int]$pauseData.backoff_step } catch { $prevStep = 0 }
        }
        $pStr = if ($pauseData.paused_at) { [string]$pauseData.paused_at } elseif ($pauseData.PausedAt) { [string]$pauseData.PausedAt } else { "" }
        if ($pStr) {
            try { $pausedAt = [datetime]::Parse($pStr) } catch { $pausedAt = $now }
        }
    }
    $nextStep = if ($prevStep -ge 1) { $prevStep + 1 } else { 1 }
    $backoffMin = if ($nextStep -le 1) { 30 } else { 60 }
    $combinedErr = "$errOut`n$stdOut"
    $errCode = if ($combinedErr -match "(?i)RESOURCE_EXHAUSTED") {
        "RESOURCE_EXHAUSTED"
    } elseif ($combinedErr -match "429") {
        "429"
    } elseif ($code -eq 124) {
        "TIMEOUT"
    } else {
        "EXIT_$code"
    }

    $retryAt = $now.AddMinutes($backoffMin)
    Save-QuotaPauseData -PausedAt $pausedAt -RetryAfter $retryAt -BackoffStep $nextStep -ErrorCode $errCode -ManualLock $false
    Write-Log ("[KOTA_PROBE_BASARISIZ] Model '$probeModel' probe basarisiz (ExitCode: $code, Error: $errCode); yeni deneme " + $retryAt.ToString("yyyy-MM-dd HH:mm") + " (step=$nextStep, ${backoffMin}dk).")
    return [PSCustomObject]@{
        ok           = $false
        reason       = "probe_failed"
        model        = $probeModel
        exit_code    = $code
        error_code   = $errCode
        backoff_step = $nextStep
        retry_after  = $retryAt.ToString("o")
        checked_at   = $now.ToString("o")
    }
}

function Get-AgyWeeklyLimitStatus {
    if ([string]::IsNullOrWhiteSpace($AgyExe) -or (-not (Test-Path -LiteralPath $AgyExe))) {
        return [PSCustomObject]@{
            Success      = $false
            RemainingPct = $null
            ResetAtUtc   = ""
            RawLine      = ""
            Error        = "agy.exe bulunamadi"
        }
    }

    if (-not (Test-InternetConnection)) {
        [void](Wait-ForInternet 4 5)
    }

    for ($attempt = 1; $attempt -le 2; $attempt++) {
        try {
            $rawLines = @(& $AgyExe usage 2>&1 | ForEach-Object { [string]$_ })
            $exitCode = $LASTEXITCODE
            if ($exitCode -eq 0 -and $rawLines.Count -gt 0) {
                foreach ($line in $rawLines) {
                    if ($line -match '(?i)^\s*Gemini\s+Models\s+Weekly\s+Limit\s+Remaining\s+(\d+(?:\.\d+)?)%(?:\s+(\S+))?') {
                        $pct = [double]::Parse($Matches[1], [System.Globalization.CultureInfo]::InvariantCulture)
                        $resetUtc = if ($Matches[2]) { [string]$Matches[2] } else { "" }
                        return [PSCustomObject]@{
                            Success      = $true
                            RemainingPct = $pct
                            ResetAtUtc   = $resetUtc
                            RawLine      = $line.Trim()
                            Error        = ""
                        }
                    }
                    if ($line -match '(?i)^\s*Gemini\s+Models\s+Weekly\s+Limit\s+Remaining\s+disabled(?:\s+(\S+))?') {
                        $resetUtc = if ($Matches[1]) { [string]$Matches[1] } else { "" }
                        return [PSCustomObject]@{
                            Success      = $true
                            RemainingPct = 0.0
                            ResetAtUtc   = $resetUtc
                            RawLine      = $line.Trim()
                            Error        = ""
                        }
                    }
                }
                return [PSCustomObject]@{
                    Success      = $false
                    RemainingPct = $null
                    ResetAtUtc   = ""
                    RawLine      = ($rawLines -join " | ")
                    Error        = "Gemini Models Weekly Limit Remaining satiri bulunamadi"
                }
            }
            if ($attempt -lt 2) { Start-Sleep -Seconds 3 }
        } catch {
            if ($attempt -lt 2) {
                Start-Sleep -Seconds 3
            } else {
                return [PSCustomObject]@{
                    Success      = $false
                    RemainingPct = $null
                    ResetAtUtc   = ""
                    RawLine      = ""
                    Error        = $_.Exception.Message
                }
            }
        }
    }

    return [PSCustomObject]@{
        Success      = $false
        RemainingPct = $null
        ResetAtUtc   = ""
        RawLine      = ""
        Error        = "agy usage basarisiz oldu"
    }
}

function Test-NightWeeklyLimitSufficient([string]$ModeLabel) {
    if ($NightMinWeeklyLimitPct -le 0) {
        return [PSCustomObject]@{
            Allowed      = $true
            ThresholdPct = 0
            RemainingPct = $null
            ResetAtUtc   = ""
            Reason       = "Haftalik limit esigi kapali"
        }
    }

    $st = Get-AgyWeeklyLimitStatus
    if (-not $st.Success) {
        Write-Log "[HAFTALIK_LIMIT_OKUNAMADI] $ModeLabel icin agy usage okunamadi ($($st.Error)); akisa devam ediliyor."
        return [PSCustomObject]@{
            Allowed      = $true
            ThresholdPct = $NightMinWeeklyLimitPct
            RemainingPct = $null
            ResetAtUtc   = ""
            Reason       = "agy usage okunamadi: $($st.Error)"
        }
    }

    if ($st.RemainingPct -lt $NightMinWeeklyLimitPct) {
        $resetSuffix = if (-not [string]::IsNullOrWhiteSpace($st.ResetAtUtc)) { " | Yenilenme (UTC): $($st.ResetAtUtc)" } else { "" }
        Write-Log "[GECE_LIMIT_ATLANDI] $ModeLabel tetiklenmedi: Gemini haftalik kalan limit %$($st.RemainingPct) < %$NightMinWeeklyLimitPct$resetSuffix"
        return [PSCustomObject]@{
            Allowed      = $false
            ThresholdPct = $NightMinWeeklyLimitPct
            RemainingPct = $st.RemainingPct
            ResetAtUtc   = $st.ResetAtUtc
            Reason       = "Gemini haftalık kalan limit %$($st.RemainingPct), gece eşiği olan %$NightMinWeeklyLimitPct altında."
        }
    }

    Write-Log "[GECE_LIMIT_UYGUN] $ModeLabel icin Gemini haftalik kalan limit %$($st.RemainingPct) >= %$NightMinWeeklyLimitPct."
    return [PSCustomObject]@{
        Allowed      = $true
        ThresholdPct = $NightMinWeeklyLimitPct
        RemainingPct = $st.RemainingPct
        ResetAtUtc   = $st.ResetAtUtc
        Reason       = "Haftalık limit yeterli (%$($st.RemainingPct) >= %$NightMinWeeklyLimitPct)."
    }
}

function Test-GeminiQuotaPaused {
    if (-not (Test-Path -LiteralPath $GeminiPauseFile)) { return $false }
    try {
        $data = Get-QuotaPauseData
        if ($null -eq $data) {
            Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
            return $false
        }
        if ($data.manual_lock -eq $true) {
            return $true
        }
        $retryStr = if ($data.retry_after) { [string]$data.retry_after } elseif ($data.PauseUntil) { [string]$data.PauseUntil } else { "" }
        if ([string]::IsNullOrWhiteSpace($retryStr)) {
            Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
            return $false
        }
        $retryAfter = [datetime]::Parse($retryStr)
        if ((Get-Date) -lt $retryAfter) {
            return $true
        }
        $probeRes = Invoke-QuotaProbe
        if ($probeRes -and ($probeRes.ok -eq $true)) {
            return $false
        }
        return $true
    } catch {
        Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
        return $false
    }
}

function Set-GeminiQuotaPauseFromLog {
    $errLog = Join-Path $ScriptDir "canli-hata.log"
    if (-not (Test-Path -LiteralPath $errLog)) { return }
    $raw = Get-Content -LiteralPath $errLog -Raw -Encoding UTF8
    if ($raw -notmatch "(?i)(RESOURCE_EXHAUSTED|Individual quota reached|429)") { return }

    $existing = Get-QuotaPauseData
    $prevStep = 0
    $manualLock = $false
    if ($existing) {
        if ($null -ne $existing.backoff_step) {
            try { $prevStep = [int]$existing.backoff_step } catch { $prevStep = 0 }
        }
        if ($existing.manual_lock -eq $true) { $manualLock = $true }
    }

    $backoffStep = if ($prevStep -ge 1) { $prevStep + 1 } else { 1 }
    $backoffMin = if ($backoffStep -le 1) { 30 } else { 60 }
    $delaySec = $backoffMin * 60

    if ($raw -match "Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?") {
        $h = if ($matches[1]) { [int]$matches[1] } else { 0 }
        $m = if ($matches[2]) { [int]$matches[2] } else { 0 }
        $s = if ($matches[3]) { [int]$matches[3] } else { 0 }
        $totalSec = ($h * 3600) + ($m * 60) + $s
        if ($totalSec -gt 0) {
            $delaySec = [Math]::Min($totalSec, $backoffMin * 60)
        }
    }

    $errCode = if ($raw -match "(?i)RESOURCE_EXHAUSTED") { "RESOURCE_EXHAUSTED" } else { "429" }
    $now = Get-Date
    $pauseUntil = $now.AddSeconds($delaySec)
    Save-QuotaPauseData -PausedAt $now -RetryAfter $pauseUntil -BackoffStep $backoffStep -ErrorCode $errCode -ManualLock $manualLock
    Write-Log ("[GEMINI_ORTAK_KOTA_BEKLEME] Gemini ortak kotasi doldu ($errCode, step=$backoffStep); " + $pauseUntil.ToString("yyyy-MM-dd HH:mm") + " tarihine kadar yedek modeller kullanilacak.")
}

# --- agy third-party (Claude/GPT inside agy) quota pause -------------------------------------
# agy's "Claude and GPT models" bucket is separate from Gemini. When it is empty every agy
# claude-*/gpt-* fallback fails in seconds, so skip them until the reset agy reports.
function Test-IsAgyThirdPartyModel($Spec) {
    return (($Spec.Provider -eq "agy") -and ($Spec.Model -notlike "gemini-*"))
}

function Test-Agy3pQuotaPaused {
    if (-not (Test-Path -LiteralPath $Agy3pPauseFile)) { return $false }
    try {
        $d = Get-Content -LiteralPath $Agy3pPauseFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($d.retry_after -and ((Get-Date) -lt [datetime]::Parse([string]$d.retry_after))) { return $true }
    } catch { }
    Remove-Item -LiteralPath $Agy3pPauseFile -Force -ErrorAction SilentlyContinue
    return $false
}

function Set-Agy3pQuotaPauseFromLog {
    $errLog = Join-Path $ScriptDir "canli-hata.log"
    if (-not (Test-Path -LiteralPath $errLog)) { return }
    $raw = Get-Content -LiteralPath $errLog -Raw -Encoding UTF8
    # agy wording varies: "Third-party quota reached", "5-hour third-party usage limit reached".
    if ($raw -notmatch "(?i)third-party (quota|usage limit) reached") { return }
    $delaySec = 3600
    if ($raw -match "Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?") {
        $h = if ($matches[1]) { [int]$matches[1] } else { 0 }
        $m = if ($matches[2]) { [int]$matches[2] } else { 0 }
        $sec = if ($matches[3]) { [int]$matches[3] } else { 0 }
        $t = ($h * 3600) + ($m * 60) + $sec
        if ($t -gt 0) { $delaySec = $t + 60 }
    }
    $until = (Get-Date).AddSeconds($delaySec)
    [PSCustomObject]@{ paused_at = (Get-Date).ToString("o"); retry_after = $until.ToString("o"); reason = "AGY_THIRD_PARTY_QUOTA" } |
        ConvertTo-Json -Depth 3 | Set-Content -Path $Agy3pPauseFile -Encoding UTF8
    Write-Log ("[AGY_3P_KOTA_BEKLEME] agy Claude/GPT kotasi doldu; " + $until.ToString("yyyy-MM-dd HH:mm") + " tarihine kadar agy claude-*/gpt-* modelleri atlanacak.")
}

# --- Claude Code backup gate (same rules as the Python router) --------------------------------
# A `claude:` model after agy models in a chain is a BACKUP: it runs only when real /usage leaves
# the project floors free and the backup's own booked share is under its cap
# (config models.claude_backup). Night chains get no Claude backup.
function Test-ClaudeBackupGate([string]$Model, [string]$TargetDesc) {
    if ($Mode -in @("NightPipeline", "DailyAudit")) {
        Write-Log "[CLAUDE_YEDEK_GECE_YOK] Gece hattinda Claude Code yedegi kullanilmaz ($Model) -> Hedef: $TargetDesc"
        return $null
    }
    $gatePy = Join-Path $PSScriptRoot "claude_backup_gate.py"
    $pyExe = Resolve-AkePythonExecutable
    if ((-not $pyExe) -or (-not (Test-Path -LiteralPath $gatePy))) {
        Write-Log "[CLAUDE_YEDEK_ENGELLENDI] Kapi calistirilamadi (python/claude_backup_gate.py yok) -> $Model"
        return $null
    }
    $ctxFile = Join-Path $ScriptDir (".claude-yedek-ctx-" + [guid]::NewGuid().ToString("N").Substring(0, 8) + ".json")
    # Course of the job ("<COURSE> / file.pdf ...") lets the active exam course use the relaxed limits.
    $jobCourse = if ($TargetDesc -match '^\s*([A-Za-z]+_\d+)\b') { $matches[1] } else { "" }
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $raw = & $pyExe $gatePy check --config "$($Cfg.ConfigPath)" "--course=$jobCourse" --ctx-out "$ctxFile" 2>$null
        $res = ($raw -join "`n") | ConvertFrom-Json
    } catch {
        $res = $null
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($res -and ($res.allowed -eq $true)) {
        Write-Log "[CLAUDE_YEDEK_IZIN] $Model agy yedegi olarak calisacak ($($res.reason)) -> Hedef: $TargetDesc"
        return $ctxFile
    }
    $why = if ($res) { [string]$res.reason } else { "kapi yaniti okunamadi" }
    $script:LastClaudeGateBlock = ($why -replace '\s*\(.*$', '')
    Write-Log "[CLAUDE_YEDEK_ENGELLENDI] $Model atlandi: $why -> Hedef: $TargetDesc"
    Remove-Item -LiteralPath $ctxFile -Force -ErrorAction SilentlyContinue
    return $null
}

function Save-ClaudeBackupUsage([string]$CtxFile) {
    if ([string]::IsNullOrWhiteSpace($CtxFile) -or (-not (Test-Path -LiteralPath $CtxFile))) { return }
    $gatePy = Join-Path $PSScriptRoot "claude_backup_gate.py"
    $pyExe = Resolve-AkePythonExecutable
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        [void](& $pyExe $gatePy book --config "$($Cfg.ConfigPath)" --ctx "$CtxFile" 2>$null)
    } catch { } finally {
        $ErrorActionPreference = $prevEap
        Remove-Item -LiteralPath $CtxFile -Force -ErrorAction SilentlyContinue
    }
}

# --- Quota alarm de-duplication -------------------------------------------------------------
# The chain runs every 15 min; while the same providers stay exhausted the alarm is sent once,
# with the known reset times. Any successful model run clears the state.
$QuotaAlarmFile = Join-Path $ScriptDir ".kota-alarm-durumu.json"

function Get-PauseUntilText([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return "" }
    try {
        $d = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
        $r = if ($d.retry_after) { [string]$d.retry_after } elseif ($d.PauseUntil) { [string]$d.PauseUntil } else { "" }
        if ($r) { return ([datetime]::Parse($r)).ToString("dd.MM HH:mm") }
    } catch { }
    return ""
}

function Send-QuotaAlarmOnce([string]$TargetDesc) {
    $parts = @(); $lines = @()
    if (Test-GeminiQuotaPaused) { $parts += "gemini"; $lines += "Gemini (agy): kota dolu, yeniden deneme " + (Get-PauseUntilText $GeminiPauseFile) }
    if (Test-Agy3pQuotaPaused) { $parts += "agy3p"; $lines += "agy Claude/GPT: kota dolu, yenilenme " + (Get-PauseUntilText $Agy3pPauseFile) }
    if (Test-ClaudeQuotaPaused) { $parts += "claude"; $lines += "Claude Code: limit, yeniden deneme " + (Get-PauseUntilText $ClaudePauseFile) }
    if ($script:LastClaudeGateBlock) { $parts += "claude-kapi"; $lines += "Claude Code yedegi: $($script:LastClaudeGateBlock)" }
    $key = if ($parts.Count) { ($parts | Sort-Object) -join "+" } else { "bilinmeyen" }
    $prev = $null
    try { if (Test-Path -LiteralPath $QuotaAlarmFile) { $prev = Get-Content -LiteralPath $QuotaAlarmFile -Raw -Encoding UTF8 | ConvertFrom-Json } } catch { }
    if ($prev -and ([string]$prev.key -eq $key)) {
        Write-Log "[KOTA_ALARM_TEKRAR_YOK] Ayni kota durumu ($key) icin bildirim $($prev.sent_at) tarihinde gonderildi; tekrar gonderilmedi."
        return
    }
    [PSCustomObject]@{ key = $key; sent_at = (Get-Date).ToString("o"); target = $TargetDesc } | ConvertTo-Json -Depth 3 | Set-Content -Path $QuotaAlarmFile -Encoding UTF8
    $msg = "Tüm birincil ve yedek modeller başarısız oldu: $TargetDesc"
    if ($lines.Count) { $msg += "`n" + ($lines -join "`n") }
    $msg += "`nAynı kota durumu sürdükçe bu bildirim tekrarlanmayacak."
    Send-AkeNotification -Config $Cfg -EventType "quota_exhausted" -Title "Model Havuzu / Kota Alarmı" -Message $msg
}

function Clear-QuotaAlarmState {
    if (Test-Path -LiteralPath $QuotaAlarmFile) { Remove-Item -LiteralPath $QuotaAlarmFile -Force -ErrorAction SilentlyContinue }
}

function Add-AuditRetryRecord([string]$ReportPath) {
    if ([string]::IsNullOrWhiteSpace($ReportPath)) { return }
    $list = @()
    if (Test-Path -LiteralPath $AuditRetryFile) {
        try {
            $raw = Get-Content -LiteralPath $AuditRetryFile -Raw -Encoding UTF8
            if (-not [string]::IsNullOrWhiteSpace($raw)) { $list = @($raw | ConvertFrom-Json) }
        } catch { $list = @() }
    }
    if (-not ($list | Where-Object { $_.ReportPath -eq $ReportPath })) {
        $list += [PSCustomObject]@{
            ReportPath = $ReportPath
            AddedAt    = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        }
        $list | ConvertTo-Json -Depth 3 | Set-Content -Path $AuditRetryFile -Encoding UTF8
        Write-Log "[TEKRAR_DOGRULAMA_KUYRUGU] Ana model kotasi acildiginda tekrar dogrulanacak: $ReportPath"
    }
}

function Invoke-GeminiWithExternalFallbacks(
    [string]$PrimaryGemini,
    [string[]]$ExternalFallbacks,
    [string]$PromptText,
    [string]$TargetDesc = "",
    [int]$TimeoutMinutes = 45,
    [string]$RetryTagOnGpt = ""
) {
    $prevFallback = $script:CurrentFallbackUsed
    $script:LastClaudeGateBlock = $null
    try {
        $script:CurrentFallbackUsed = $false
        $primarySpec = Parse-ModelSpec $PrimaryGemini
        if ($primarySpec.Provider -eq "claude") {
            if (-not (Test-ClaudeQuotaPaused)) {
                if (Invoke-Agy $PrimaryGemini $PromptText $TargetDesc $TimeoutMinutes) {
                    Clear-QuotaAlarmState
                    return $true
                }
                if (-not (Test-InternetConnection)) {
                    Write-Log "[BAGLANTI_YOK] Internet olmadigi icin yedek modele gecilmedi -> $TargetDesc"
                    return $false
                }
                if ((-not $script:LockAcquired) -and (Test-Path -LiteralPath $LockFile)) {
                    return $false
                }
                Set-ClaudeQuotaPauseFromLog
                Write-Log "UYARI: $PrimaryGemini basarisiz oldu (Claude CLI hata/limit); yedek zincire geciliyor -> Hedef: $TargetDesc"
            } else {
                Write-Log "[CLAUDE_KOTA_PAS] Claude kotasi beklemede ($PrimaryGemini atlandi); yedek modele geciliyor -> Hedef: $TargetDesc"
            }
        } else {
            if (-not (Test-GeminiQuotaPaused)) {
                if (Invoke-Agy $PrimaryGemini $PromptText $TargetDesc $TimeoutMinutes) {
                    Clear-QuotaAlarmState
                    return $true
                }
                if (-not (Test-InternetConnection)) {
                    Write-Log "[BAGLANTI_YOK] Internet olmadigi icin yedek modele gecilmedi -> $TargetDesc"
                    return $false
                }
                if ((-not $script:LockAcquired) -and (Test-Path -LiteralPath $LockFile)) {
                    return $false
                }
                Set-GeminiQuotaPauseFromLog
                Write-Log "UYARI: $PrimaryGemini basarisiz oldu (ortak Gemini kotasi/hata); yedek zincire geciliyor -> Hedef: $TargetDesc"
            } else {
                Write-Log "[GEMINI_KOTA_PAS] Ortak Gemini kotasi beklemede ($PrimaryGemini atlandi); dogrudan yedek modelle baslatiliyor -> Hedef: $TargetDesc"
            }
        }

        $script:CurrentFallbackUsed = $true
        foreach ($fb in $ExternalFallbacks) {
            $fbSpec = Parse-ModelSpec $fb
            if (($fbSpec.Provider -eq "claude") -and (Test-ClaudeQuotaPaused)) {
                Write-Log "[CLAUDE_KOTA_PAS] Yedek $fb atlandi (Claude kotasi beklemede) -> Hedef: $TargetDesc"
                continue
            }
            if (($fbSpec.Provider -eq "agy") -and ($fbSpec.Model -like "gemini-*") -and (Test-GeminiQuotaPaused)) {
                Write-Log "[GEMINI_KOTA_PAS] Yedek $fb atlandi (Gemini kotasi beklemede) -> Hedef: $TargetDesc"
                continue
            }
            if ((Test-IsAgyThirdPartyModel $fbSpec) -and (Test-Agy3pQuotaPaused)) {
                Write-Log "[AGY_3P_KOTA_PAS] Yedek $fb atlandi (agy Claude/GPT kotasi beklemede) -> Hedef: $TargetDesc"
                continue
            }
            # Claude Code after an agy primary = backup: same gate as the Python router.
            $backupCtx = $null
            if (($fbSpec.Provider -eq "claude") -and ($primarySpec.Provider -ne "claude")) {
                $backupCtx = Test-ClaudeBackupGate $fb $TargetDesc
                if (-not $backupCtx) { continue }
            }
            $fbOk = Invoke-Agy $fb $PromptText $TargetDesc $TimeoutMinutes
            if ($backupCtx) { Save-ClaudeBackupUsage $backupCtx }
            if ($fbOk) {
                if (($fb -like "gpt-oss*") -and (-not [string]::IsNullOrWhiteSpace($RetryTagOnGpt))) {
                    Add-AuditRetryRecord $RetryTagOnGpt
                }
                Clear-QuotaAlarmState
                return $true
            }
            if ($fbSpec.Provider -eq "claude") {
                Set-ClaudeQuotaPauseFromLog
            }
            if (Test-IsAgyThirdPartyModel $fbSpec) {
                Set-Agy3pQuotaPauseFromLog
            }
            if (-not (Test-InternetConnection)) {
                Write-Log "[BAGLANTI_YOK] Internet olmadigi icin sonraki yedege gecilmedi -> $TargetDesc"
                return $false
            }
            if ((-not $script:LockAcquired) -and (Test-Path -LiteralPath $LockFile)) {
                return $false
            }
            Write-Log "UYARI: Yedek model $fb basarisiz oldu, sonraki modele geciliyor -> Hedef: $TargetDesc"
        }
        Write-Log "[TUM_MODEL_KOTASI_DOLU] Tum ana ve yedek modeller basarisiz oldu -> $TargetDesc"
        Send-QuotaAlarmOnce $TargetDesc
        return $false
    } finally {
        $script:CurrentFallbackUsed = $prevFallback
    }
}

function Invoke-HomeworkBrainAgy([string]$PromptText, [string]$TargetDesc = "") {
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.HomeworkPrimary $Cfg.Models.HomeworkFallbacks $PromptText $TargetDesc 90 "ODEV: $TargetDesc")
}

function Invoke-ProjectBrainAgy([string]$PromptText, [string]$TargetDesc = "") {
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.ProjectPrimary $Cfg.Models.ProjectFallbacks $PromptText $TargetDesc 90 "PROJE: $TargetDesc")
}

function Invoke-ReportAuditCarbonAgy([string]$PromptText, [string]$TargetDesc = "", [string]$ReportPathForRetry = "") {
    $rTag = if ($ReportPathForRetry) { "CARBON_RAPOR_DENETIM: $ReportPathForRetry" } else { "" }
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.ReportAuditPrimary $Cfg.Models.ReportAuditFallbacks $PromptText $TargetDesc 45 $rTag)
}

function Invoke-AuditBrainAgy([string]$PromptText, [string]$TargetDesc = "", [string]$ReportPathForRetry = "") {
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.AuditPrimary $Cfg.Models.AuditFallbacks $PromptText $TargetDesc 45 $ReportPathForRetry)
}

function Invoke-HydrogenStandardAgy([string]$PromptText, [string]$TargetDesc = "", [int]$TimeoutMinutes = 20) {
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.StandardPrimary $Cfg.Models.StandardFallbacks $PromptText $TargetDesc $TimeoutMinutes "")
}

function Invoke-HydrogenLowAgy([string]$PromptText, [string]$TargetDesc = "", [int]$TimeoutMinutes = 20) {
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.LightPrimary $Cfg.Models.LightFallbacks $PromptText $TargetDesc $TimeoutMinutes "")
}

function Invoke-TerminologyMicroAgy([string]$PromptText, [string]$TargetDesc = "", [int]$TimeoutMinutes = 10) {
    # Profile: models.terminology_primary / terminology_fallbacks (a trailing `claude:` model is a gated backup).
    return (Invoke-GeminiWithExternalFallbacks $Cfg.Models.TerminologyPrimary $Cfg.Models.TerminologyFallbacks $PromptText $TargetDesc $TimeoutMinutes "")
}

function Run-TerminologyAudit(
    [bool]$OnlyUnaudited = $true,
    [string[]]$ExplicitFiles = @(),
    [string]$CourseFilter = ""
) {
    if (-not (Test-Path -LiteralPath $TermVerifierPy)) {
        Write-Log "[TERMINOLOJI_HATA] terminology_verifier.py bulunamadi: $TermVerifierPy"
        return $false
    }
    if (-not (Test-Path -LiteralPath $TermRulesFile)) {
        Write-Log "[TERMINOLOJI_UYARI] terminology-rules.json bulunamadi: $TermRulesFile"
        return $false
    }

    $dateTag = Get-Date -Format "yyyy-MM-dd"
    $termReportPath = Join-Path $ScriptDir "terminoloji-raporu-$dateTag.md"

    Write-Stage 1 3 20 "Terminoloji Tarama (0 Token)" "Dosyalar aktif sözlük ve yeni terim adayları için taranıyor..."
    $scanArgs = @(
        $TermVerifierPy, "scan",
        "--workspace", $RootDir,
        "--rules", $TermRulesFile,
        "--state", $TermStateFile,
        "--queue", $TermQueueFile,
        "--prompt-items", $TermPromptItemsFile,
        "--mark-clean"
    )
    if ($OnlyUnaudited -and ($ExplicitFiles.Count -eq 0)) {
        $scanArgs += "--only-unaudited"
    }
    if (-not [string]::IsNullOrWhiteSpace($CourseFilter)) {
        $scanArgs += @("--course", $CourseFilter)
    }
    if ($ExplicitFiles.Count -gt 0) {
        $scanArgs += "--files"
        foreach ($ef in $ExplicitFiles) { $scanArgs += $ef }
    }

    $scanOut = & python @scanArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Log "[TERMINOLOJI_HATA] Python tarama hatasi: $($scanOut -join ' ')"
        return $false
    }
    $scanJsonLine = ($scanOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
    if (-not $scanJsonLine) {
        Write-Log "[TERMINOLOJI_HATA] Tarama JSON ciktisi okunamadi."
        return $false
    }
    $scanRes = $scanJsonLine | ConvertFrom-Json
    $autoCount = if ($null -ne $scanRes.auto_items) { [int]$scanRes.auto_items } else { 0 }
    $llmCount  = if ($null -ne $scanRes.llm_items) { [int]$scanRes.llm_items } else { [int]$scanRes.total_items }
    Write-Log "[TERMINOLOJI_TARAMA] Taranan: $($scanRes.scanned_files) | Atlanan(temiz): $($scanRes.skipped_audited) | 0-Token Mekanik: $autoCount | LLM(Tekil): $llmCount | Toplam: $($scanRes.total_items)"

    if ([int]$scanRes.total_items -eq 0) {
        Write-Stage 3 3 100 "Terminoloji Denetimi Tamamlandı" "0 ihlal, 0 yeni aday (0 token)."
        if ([string]::IsNullOrWhiteSpace($script:LiveSummary)) {
            $script:LiveSummary = "Terminoloji denetimi tamamlandı: $($scanRes.scanned_files) dosya tarandı, ihlal bulunmadı (0 token)."
        }
        return $true
    }

    if (Test-PauseRequested) { return $false }

    $parsedPrompt = Get-Content -LiteralPath $TermPromptItemsFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $promptItems = New-Object System.Collections.Generic.List[object]
    if ($parsedPrompt -is [System.Array]) {
        foreach ($pi in $parsedPrompt) { $promptItems.Add($pi) }
    } elseif ($null -ne $parsedPrompt) {
        $promptItems.Add($parsedPrompt)
    }

    $batchSize = 60
    $allDecisions = New-Object System.Collections.Generic.List[object]
    $totalBatches = if ($promptItems.Count -gt 0) { [int][Math]::Ceiling($promptItems.Count / [double]$batchSize) } else { 0 }

    if ($totalBatches -gt 0) {
        Write-Stage 2 3 25 "Hydrogen Low Karar Turu" "$($promptItems.Count) tekil madde ($totalBatches paket) + $autoCount 0-token mekanik kural..."
    } else {
        Write-Stage 2 3 60 "0-Token Hızlı Yol" "Tüm $autoCount madde kesin kurallarla 0 token olarak çözüldü; LLM atlanıyor."
    }

    for ($b = 0; $b -lt $totalBatches; $b++) {
        if (Test-PauseRequested) { break }
        $startIdx = $b * $batchSize
        $takeCnt = [Math]::Min($batchSize, $promptItems.Count - $startIdx)
        $slice = @()
        for ($k = 0; $k -lt $takeCnt; $k++) {
            $slice += $promptItems[$startIdx + $k]
        }
        $batchNum = $b + 1
        $batchPct = [int][Math]::Min(82, 25 + [Math]::Floor((55.0 * $b) / [Math]::Max(1, $totalBatches)))
        $sampleCourses = (@($slice | ForEach-Object { $_.course } | Sort-Object -Unique) -join ", ")
        Update-LiveRunState -State "running" -Step 2 -TotalSteps 3 -Percent $batchPct `
            -StageTitle "Hydrogen Low Karar Turu (Paket $batchNum/$totalBatches)" `
            -StageDetail "$($slice.Count) madde değerlendiriliyor ($sampleCourses) — toplam karar: $($allDecisions.Count)/$($promptItems.Count)" `
            -ActiveModel "gemini-4-hydrogen-low" `
            -ActiveTarget "Terminoloji Paket $batchNum/$totalBatches ($sampleCourses)" `
            -EventLine "Paket $batchNum/$totalBatches başlatıldı ($($slice.Count) madde)"

        $batchInPath  = Join-Path $ScriptDir "terminology-batch-in-$batchNum.json"
        $batchDecPath = Join-Path $ScriptDir "terminology-decisions-b$batchNum.json"
        if (Test-Path -LiteralPath $batchDecPath) { Remove-Item -LiteralPath $batchDecPath -Force -ErrorAction SilentlyContinue }
        ConvertTo-Json -InputObject @($slice) -Depth 5 | Set-Content -Path $batchInPath -Encoding UTF8

        $microPrompt = @"
Sen bir universite Makina Muhendisligi terminoloji denetcisisin.
KESIN KURAL: HICBIR ders dosyasi (.md/.tex/.pdf) OKUMA, klasor tarama veya terminal komutu calistirma. YALNIZCA su kucuk JSON paket dosyasini oku: '$batchInPath' ve kararlarini YALNIZCA '$batchDecPath' dosyasina write_file ile saf JSON dizisi olarak yaz.

KURAL:
- Muhendislik yontem, algoritma, denklem veya teknik terim adlari ASLA Turkceye cevrilmez (orn. 'forward elimination' asla 'ileri eleme' olmaz).
- Yalnizca belgede ilk geciste 'English Term (kisa Turkce karsilik)' biciminde paranteze izin verilir.
- issue_type == NEW_CANDIDATE: matched_phrase gercek bir teknik terimin Turkce cevirisiyse is_term: true, canonical_en: <Ingilizce terim>, action: "keep_first_parenthetical", replacement: "". Normal parantez ici aciklama/ornekse is_term: false, action: "ignore", replacement: "".
- issue_type == BARE_TR, REPEAT_PARENTHETICAL veya REVERSE_PARENTHETICAL: Terim ihlaliyse is_term: true, action: "replace" ve replacement alanina cumledeki Turkce eke tam uyumlu Ingilizce ifadeyi yaz (orn. "ileri elemede" -> "forward elimination'da", "ileri eleme" -> "forward elimination", "Tek Cozum (Unique Solution)" -> "Unique Solution").
- issue_type == CODE_FONT: Normal duzyazi teknik teriminde backtick/\texttt varsa is_term: true, action: "replace", replacement olarak duz metin halini yaz (orn. "forward elimination").

BELIRSIZLIK: Bir kayitta kural tam oturmuyorsa veya kararindan emin degilsen yine en iyi tahminini yaz, ama o kayda "uncertain": true ve "note": "<kisa gerekce>" ekle. Bu kayit dosyaya UYGULANMAZ; daha guclu bir modele ikinci gorus icin gider. Emin oldugun kayitlarda bu iki alani hic yazma. Gereksiz isaretleme yapma; yalnizca gercekten yoruma acik kayitlarda kullan. Supheni duz metin olarak yazma, cunku duz metin okunmaz; yalnizca bu alanlar dikkate alinir.

Cikti formati (yalnizca JSON dizisi, baska metin yazma):
[{"id":"T0001","is_term":true,"canonical_en":"forward elimination","action":"replace","replacement":"forward elimination'da"},{"id":"T0002","is_term":false,"canonical_en":"","action":"ignore","replacement":"","uncertain":true,"note":"ters parantez bicimi, kural net degil"}]
"@

        $okMicro = Invoke-TerminologyMicroAgy $microPrompt "Terminoloji Mikro Karar (PID$PID-P$batchNum/$totalBatches)" 10
        Remove-Item -LiteralPath $batchInPath -Force -ErrorAction SilentlyContinue
        $rawDec = ""
        if ($okMicro -and (Test-Path -LiteralPath $batchDecPath)) {
            $rawDec = Get-Content -LiteralPath $batchDecPath -Raw -Encoding UTF8
            Remove-Item -LiteralPath $batchDecPath -Force -ErrorAction SilentlyContinue
        } elseif ($okMicro -and (Test-Path -LiteralPath $LiveLogFile)) {
            # Fallback: extract JSON array from stdout if model printed it directly
            $liveTxt = Get-Content -LiteralPath $LiveLogFile -Raw -Encoding UTF8
            if ($liveTxt -match '(?s)(\[\s*\{.*?\}\s*\])') {
                $rawDec = $matches[1]
            }
        }
        if (-not [string]::IsNullOrWhiteSpace($rawDec)) {
            try {
                $rawDec = $rawDec -replace '(?s)^.*?```(?:json)?\s*', '' -replace '(?s)\s*```.*$', ''
                if ($rawDec -match '(?s)(\[.*\])') { $rawDec = $matches[1] }
                $parsedDec = $rawDec.Trim() | ConvertFrom-Json
                if ($parsedDec -is [System.Array]) {
                    foreach ($d in $parsedDec) { $allDecisions.Add($d) }
                } elseif ($null -ne $parsedDec) {
                    $allDecisions.Add($parsedDec)
                }
            } catch {
                Write-Log "[TERMINOLOJI_UYARI] Paket $batchNum JSON parse edilemedi: $($_.Exception.Message)"
            }
        } else {
            Write-Log "[TERMINOLOJI_UYARI] Paket $batchNum Hydrogen Low karari alinamadi."
        }
    }

    if (($allDecisions.Count -eq 0) -and ($autoCount -eq 0)) {
        Write-Log "[TERMINOLOJI_UYARI] Hic karar uretilemedi; apply atlaniyor."
        return $false
    }

    if ($allDecisions.Count -gt 0) {
        ConvertTo-Json -InputObject ($allDecisions.ToArray()) -Depth 5 | Set-Content -Path $TermDecisionsFile -Encoding UTF8
    } else {
        Set-Content -Path $TermDecisionsFile -Value "[]" -Encoding UTF8
    }

    Write-Stage 3 3 85 "Python Cerrahi Uygulama & PDF" "$($allDecisions.Count) karar sözlüğe ve dosyalara uygulanıyor..."
    $applyOut = & python $TermVerifierPy apply `
        --rules $TermRulesFile `
        --state $TermStateFile `
        --queue $TermQueueFile `
        --decisions $TermDecisionsFile `
        --report $termReportPath `
        --model "gemini-4-hydrogen-low" 2>&1

    if ($LASTEXITCODE -ne 0) {
        Write-Log "[TERMINOLOJI_HATA] Python apply hatasi: $($applyOut -join ' ')"
        return $false
    }
    $applyJsonLine = ($applyOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
    if ($applyJsonLine) {
        $applyRes = $applyJsonLine | ConvertFrom-Json
        Write-Log "[TERMINOLOJI_UYGULANDI] Duzeltme: $($applyRes.total_replacements) | Degisen dosya: $($applyRes.modified_files.Count) | Yeni kural: $($applyRes.added_rules_count) | Yok sayilan: $($applyRes.added_ignores_count) | Belirsiz(beklemede): $($applyRes.held_uncertain_count)"
        Publish-TerminologyTexPdfs @($applyRes.modified_tex_files) "Terminoloji PDF Guncelleme"
        $script:LiveSummary = "Terminoloji denetimi tamamlandı: $($applyRes.total_replacements) düzeltme ($($applyRes.modified_files.Count) dosya), +$($applyRes.added_rules_count) yeni kural."
    }
    return $true
}

function Publish-TerminologyTexPdfs([string[]]$TexFiles, [string]$TargetDesc = "Terminoloji PDF Guncelleme") {
    foreach ($modTex in @($TexFiles)) {
        if ([string]::IsNullOrWhiteSpace($modTex)) { continue }
        $okPdf = Compile-LatexZeroToken $modTex $TargetDesc
        if (-not $okPdf) { continue }
        $tfInfo = Get-Item -LiteralPath $modTex
        $srcPdf = Join-Path $tfInfo.DirectoryName ($tfInfo.BaseName + ".pdf")
        $courseRoot = Split-Path (Split-Path $tfInfo.DirectoryName -Parent) -Parent
        foreach ($pdfSub in @("03_LaTeX_Kaynaklari\PDF\Konu_Anlatimlari", "03_LaTeX_Kaynaklari\PDF\Odev_ve_Projeler")) {
            $destPdf = Join-Path $courseRoot (Join-Path $pdfSub ($tfInfo.BaseName + ".pdf"))
            if (Test-Path -LiteralPath $destPdf) {
                Copy-Item -LiteralPath $srcPdf -Destination $destPdf -Force -ErrorAction SilentlyContinue
                Remove-Item -LiteralPath $srcPdf -Force -ErrorAction SilentlyContinue
                break
            }
        }
    }
}

# Uncertain terminology decisions (held by the micro pass) get a second opinion from the stronger
# audit chain (models.audit_primary/audit_fallbacks). Still-uncertain ones become "human" and the user
# is notified once per new batch; nothing uncertain is ever written to course files.
function Run-TerminologySecondOpinion {
    if (-not (Test-Path -LiteralPath $TermVerifierPy)) { return $false }
    $inPath  = Join-Path $ScriptDir "terminology-review-in.json"
    $decPath = Join-Path $ScriptDir "terminology-review-decisions.json"
    if (Test-Path -LiteralPath $decPath) { Remove-Item -LiteralPath $decPath -Force -ErrorAction SilentlyContinue }

    $rpOut = & python $TermVerifierPy review-plan --state $TermStateFile --out $inPath --status pending --max-items 40 2>&1
    $rpLine = ($rpOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
    if (($LASTEXITCODE -ne 0) -or (-not $rpLine)) {
        Write-Log "[TERMINOLOJI_IKINCI_GORUS_HATA] review-plan hatasi: $($rpOut -join ' ')"
        return $false
    }
    $rpRes = $rpLine | ConvertFrom-Json
    if ([int]$rpRes.items_count -eq 0) {
        Remove-Item -LiteralPath $inPath -Force -ErrorAction SilentlyContinue
        return $true
    }
    if (Test-PauseRequested) { return $false }
    Write-Log "[TERMINOLOJI_IKINCI_GORUS] $($rpRes.items_count) belirsiz karar guclu modele gonderiliyor."

    $sPrompt = @"
Sen kidemli bir universite Makina Muhendisligi terminoloji denetcisisin. Daha hafif bir model asagidaki kayitlarda karar verememis ("uncertain") ve bunlar dosyalara UYGULANMAMIS. Senin kararin dogrudan uygulanacak.
KESIN KURAL: HICBIR ders dosyasi OKUMA, klasor tarama veya terminal komutu calistirma. YALNIZCA '$inPath' dosyasini oku ve kararlarini YALNIZCA '$decPath' dosyasina write_file ile saf JSON dizisi olarak yaz.

TERMINOLOJI KURALI:
- Muhendislik yontem, algoritma, denklem veya teknik terim adlari Turkceye cevrilmez; metinde Ingilizce kalir.
- Belgede ilk geciste yalnizca 'English Term (kisa Turkce karsilik)' bicimine izin verilir.
- Ters bicim ('Turkce terim (English)') veya ciplak Turkce terim ihlaldir; duzeltmede Turkce eki koru (orn. "ileri elemede" -> "forward elimination'da").
- Gundelik sozcukler (orn. "duzlem", "kesit" tek basina genel anlamdaysa) terim degildir.

Her kayitta: sentence, matched_phrase, issue_type, ilk modelin tahmini (first_guess) ve notlari (notes) var. Alanlar:
- NEW_CANDIDATE: gercek terimse is_term: true, canonical_en, action: "keep_first_parenthetical", replacement: "". Degilse is_term: false, action: "ignore".
- BARE_TR / REPEAT_PARENTHETICAL / REVERSE_PARENTHETICAL / CODE_FONT: ihlalse is_term: true, action: "replace", replacement: matched_phrase'in yerine gececek tam metin. Ihlal degilse action: "ignore".
- Sen de gercekten karar veremiyorsan (baglam yetersiz, iki okuma da makul) "uncertain": true ve "note": "<kullaniciya sorulacak net soru>" ekle; bu kayit kullaniciya sorulur. Bunu yalnizca son care olarak kullan.

Cikti formati (yalnizca JSON dizisi):
[{"id":"R0001","is_term":true,"canonical_en":"forward elimination","action":"replace","replacement":"forward elimination'da"}]
"@

    $okS = Invoke-AuditBrainAgy $sPrompt "Terminoloji Ikinci Gorus (PID$PID)"
    Remove-Item -LiteralPath $inPath -Force -ErrorAction SilentlyContinue
    if ((-not $okS) -or (-not (Test-Path -LiteralPath $decPath))) {
        Write-Log "[TERMINOLOJI_IKINCI_GORUS_UYARI] Ikinci gorus karari alinamadi; kayitlar beklemede kaldi."
        return $false
    }

    $dateTag = Get-Date -Format "yyyy-MM-dd"
    $soReport = Join-Path $ScriptDir "terminoloji-ikinci-gorus-$dateTag.md"
    $raOut = & python $TermVerifierPy review-apply --rules $TermRulesFile --state $TermStateFile --decisions $decPath `
        --stage second_opinion --model "$($Cfg.Models.AuditPrimary)" --report $soReport 2>&1
    Remove-Item -LiteralPath $decPath -Force -ErrorAction SilentlyContinue
    $raLine = ($raOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
    if (($LASTEXITCODE -ne 0) -or (-not $raLine)) {
        Write-Log "[TERMINOLOJI_IKINCI_GORUS_HATA] review-apply hatasi: $($raOut -join ' ')"
        return $false
    }
    $raRes = $raLine | ConvertFrom-Json
    Write-Log "[TERMINOLOJI_IKINCI_GORUS_OK] Cozulen: $($raRes.resolved) | Duzeltme: $($raRes.total_replacements) | Kullaniciya kalan(yeni): $($raRes.escalated_to_human) | Acik toplam: $($raRes.human_open_count)"
    Publish-TerminologyTexPdfs @($raRes.modified_tex_files) "Terminoloji Ikinci Gorus PDF"

    if ([int]$raRes.escalated_to_human -gt 0) {
        $lines = @()
        foreach ($h in @($raRes.human_open | Select-Object -First 8)) {
            $lastNote = if (@($h.notes).Count) { @($h.notes)[-1] } else { "" }
            $lines += "$($h.rid): '$($h.matched_phrase)' ($($h.rel_path):$($h.line)) $lastNote"
        }
        $msg = "Iki model de emin olamadigi $($raRes.escalated_to_human) terminoloji kaydi senin kararini bekliyor (acik toplam: $($raRes.human_open_count)). Dosyalara dokunulmadi.`n" + ($lines -join "`n") + "`nKuyruk: .agent/scripts/terminology-review.json"
        Send-AkeNotification -Config $Cfg -EventType "terminology_review" -Title "Terminoloji: Karar Bekleyen Kayitlar" -Message $msg
    }
    return $true
}

function Run-MechanicalAuditVerification {
    if (-not (Test-Path -LiteralPath $TermVerifierPy)) { return $false }
    $planPath = Join-Path $ScriptDir "terminology-verify-plan.json"
    $inPath   = Join-Path $ScriptDir "terminology-verify-in.json"
    $decPath  = Join-Path $ScriptDir "terminology-verify-decisions.json"
    if (Test-Path -LiteralPath $decPath) { Remove-Item -LiteralPath $decPath -Force -ErrorAction SilentlyContinue }

    $vpOut = & python $TermVerifierPy verify-plan --rules $TermRulesFile --state $TermStateFile --out $planPath --max-items 60 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Log "[MEKANIK_DOGRULAMA_HATA] verify-plan hatasi: $($vpOut -join ' ')"
        return $false
    }
    $vpJsonLine = ($vpOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
    if (-not $vpJsonLine) { return $false }
    $vpRes = $vpJsonLine | ConvertFrom-Json
    Write-Log "[MEKANIK_DOGRULAMA_PLAN] Otomatik trusted onay: $($vpRes.auto_verified_trusted) | Incelenecek yeni/supheli kural: $($vpRes.verify_items_count)"

    if ([int]$vpRes.verify_items_count -eq 0) {
        return $true
    }
    if (Test-PauseRequested) { return $false }

    $planObj = Get-Content -LiteralPath $planPath -Raw -Encoding UTF8 | ConvertFrom-Json
    ConvertTo-Json -InputObject @($planObj.prompt_items) -Depth 5 | Set-Content -Path $inPath -Encoding UTF8

    $vPrompt = @"
Sen universite Makina Muhendisligi mekanik terminoloji dogrulama denetcisisin.
KESIN KURAL: HICBIR ders dosyasi OKUMA, terminal komutu calistirma. YALNIZCA '$inPath' dosyasini oku ve karar JSON dizisini YALNIZCA '$decPath' dosyasina write_file ile yaz.

Her madde bir 0-token mekanik degisikligin (old_phrase -> new_phrase) temsili ornegidir. Su 3 karardan birini ver:
- verdict: "approve" -> Kural dogru bir teknik terim cevirisidir, kalici guvenilir (trusted) yap.
- verdict: "fix_row" -> Kural iyi ama bu cumlede Turkce ek/uyum hatasi var; "replacement" alanina dogru halini yaz.
- verdict: "revert_rule" -> Kural asiri genis veya yanlis (orn. gundelik tekil kelime veya yanlis eslesme); kurali sil ve degisiklikleri geri al.

Cikti formati (yalnizca JSON dizisi):
[{"vid":"V001","verdict":"approve","replacement":""}]
"@

    $okV = Invoke-TerminologyMicroAgy $vPrompt "Mekanik Terminoloji Dogrulama (PID$PID)" 10
    Remove-Item -LiteralPath $inPath -Force -ErrorAction SilentlyContinue
    if ($okV -and (Test-Path -LiteralPath $decPath)) {
        $vaOut = & python $TermVerifierPy verify-apply --workspace $RootDir --rules $TermRulesFile --state $TermStateFile --plan $planPath --decisions $decPath 2>&1
        $vaJsonLine = ($vaOut | Where-Object { $_ -match '^\s*\{' } | Select-Object -Last 1)
        if ($vaJsonLine) {
            $vaRes = $vaJsonLine | ConvertFrom-Json
            Write-Log "[MEKANIK_DOGRULAMA_OK] Trusted onay: $($vaRes.approved_rules) | Geri alinan kural: $($vaRes.reverted_rules) ($($vaRes.reverted_edits) satir) | Satir duzeltme: $($vaRes.fixed_rows)"
            foreach ($modTex in @($vaRes.modified_tex_files)) {
                if (-not [string]::IsNullOrWhiteSpace($modTex)) {
                    [void](Compile-LatexZeroToken $modTex "Mekanik Dogrulama PDF Guncelleme")
                }
            }
        }
        Remove-Item -LiteralPath $decPath -Force -ErrorAction SilentlyContinue
    }
    return $true
}

function Compile-LatexZeroToken([string]$TexPath, [string]$TargetDesc = "") {
    if (-not (Test-Path -LiteralPath $TexPath)) {
        Write-Log "[LATEX_0_TOKEN_UYARI] .tex dosyasi bulunamadi: $TexPath"
        return $false
    }
    $texFile = Get-Item -LiteralPath $TexPath
    $workDir = $texFile.DirectoryName
    $pdfPath = Join-Path $workDir ($texFile.BaseName + ".pdf")
    $swPdf   = [System.Diagnostics.Stopwatch]::StartNew()
    $retriesUsed = 0

    for ($pass = 1; $pass -le 2; $pass++) {
        $errOut = ""
        $ok = $true
        for ($run = 1; $run -le 2; $run++) {
            $out = & $PdflatexExe -interaction=nonstopmode -halt-on-error -output-directory="$workDir" "$TexPath" 2>&1
            if ($LASTEXITCODE -ne 0) {
                $ok = $false
                $errOut = ($out | Select-Object -Last 25) -join "`n"
                break
            }
        }
        foreach ($ext in @(".aux", ".log", ".out", ".toc")) {
            $tmp = Join-Path $workDir ($texFile.BaseName + $ext)
            if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
        }
        if ($ok -and (Test-Path -LiteralPath $pdfPath)) {
            $swPdf.Stop()
            Write-Log "[LATEX_0_TOKEN_OK] PDF 0 tokenla derlendi: $pdfPath"
            Write-AkeTelemetry -Config $Cfg -Course $Course -Skill "latex-formatter" -Model "0-token-pdflatex" -FallbackUsed $false -DurationSec $swPdf.Elapsed.TotalSeconds -PdfRetries $retriesUsed -Status "success" -Target $TargetDesc
            return $true
        }
        if ($pass -eq 1) {
            $retriesUsed = 1
            Write-Log "[LATEX_0_TOKEN_DUZELTME] pdflatex hatasi, kisa duzeltme turu aciliyor -> $TargetDesc"
            $fixPrompt = "Su LaTeX dosyasinda derleme hatasi olustu: $TexPath. Hata ozeti: $errOut. Sadece hatayi duzeltip $TexPath dosyasini guncelle; pdflatex calistirma."
            if (-not (Invoke-HydrogenLowAgy $fixPrompt "$TargetDesc (LaTeX Duzeltme)" 10)) {
                $swPdf.Stop()
                Write-AkeTelemetry -Config $Cfg -Course $Course -Skill "latex-formatter" -Model "pdflatex" -FallbackUsed $false -DurationSec $swPdf.Elapsed.TotalSeconds -PdfRetries $retriesUsed -Status "compile_failed" -Target $TargetDesc
                Send-AkeNotification -Config $Cfg -EventType "pdflatex_failed" -Title "LaTeX Derleme Hatası" -Message "pdflatex başarısız (düzeltme de yapılamadı): $($texFile.Name) | Hedef: $TargetDesc"
                return $false
            }
        }
    }
    $swPdf.Stop()
    Write-Log "[LATEX_0_TOKEN_HATA] PDF derlenemedi: $TexPath"
    Write-AkeTelemetry -Config $Cfg -Course $Course -Skill "latex-formatter" -Model "pdflatex" -FallbackUsed $false -DurationSec $swPdf.Elapsed.TotalSeconds -PdfRetries $retriesUsed -Status "compile_failed" -Target $TargetDesc
    Send-AkeNotification -Config $Cfg -EventType "pdflatex_failed" -Title "LaTeX Derleme Hatası" -Message "pdflatex 2 denemede başarısız oldu: $($texFile.Name) | Hedef: $TargetDesc"
    return $false
}

function Move-RawFileToProcessed([string]$CourseName, [System.IO.FileInfo]$SourceFile) {
    if (-not $SourceFile -or (-not (Test-Path -LiteralPath $SourceFile.FullName))) { return }
    $doneDir = Join-Path $RootDir "$CourseName\00_Ham_Materyaller\Islenenler"
    if (-not (Test-Path -LiteralPath $doneDir)) { New-Item -ItemType Directory -Path $doneDir -Force | Out-Null }
    $dest = Join-Path $doneDir $SourceFile.Name
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Force -ErrorAction SilentlyContinue }
    Move-Item -LiteralPath $SourceFile.FullName -Destination $dest -Force -ErrorAction SilentlyContinue
    Write-Log "[ISLENENLERE_TASINDI_0_TOKEN] $CourseName / $($SourceFile.Name)"
}

function Get-FileSha256([string]$FilePath) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($FilePath)
        try {
            $hashBytes = $sha.ComputeHash($stream)
            return ([System.BitConverter]::ToString($hashBytes) -replace '-', '').ToLowerInvariant()
        } finally {
            $stream.Dispose()
        }
    } catch {
        return ""
    } finally {
        $sha.Dispose()
    }
}

function Is-RawFileProcessed([string]$CourseName, [System.IO.FileInfo]$FileInfo) {
    if (Has-CompletedPdf $CourseName $FileInfo.BaseName) {
        return $true
    }
    if (Get-Command Invoke-ProfileIsRawProcessed -ErrorAction SilentlyContinue) {
        try {
            $hookRes = Invoke-ProfileIsRawProcessed -Course $CourseName -FileInfo $FileInfo -Config $Cfg
            if ($hookRes -eq $true) { return $true }
        } catch {
            Write-Log "[HOOK_UYARI] Invoke-ProfileIsRawProcessed hatasi: $($_.Exception.Message)"
        }
    }
    if (($FileInfo.DirectoryName -notmatch "\\Islenenler(\\|$)") -and (Test-Path -LiteralPath $FileInfo.FullName)) {
        $doneDir = Join-Path $RootDir "$CourseName\00_Ham_Materyaller\Islenenler"
        if (Test-Path -LiteralPath $doneDir) {
            $sameSize = Get-ChildItem -Recurse -File -Path $doneDir -ErrorAction SilentlyContinue | Where-Object { $_.Length -eq $FileInfo.Length }
            if ($sameSize.Count -gt 0) {
                $srcHash = Get-FileSha256 $FileInfo.FullName
                if ($srcHash) {
                    foreach ($cand in $sameSize) {
                        if ((Get-FileSha256 $cand.FullName) -eq $srcHash) {
                            Write-Log "[KOPYA_ICERIK_ATLANDI] $CourseName / $($FileInfo.Name) -> Islenenler\$($cand.Name) ile birebir ayni (SHA-256), tekrar islenmeyecek."
                            return $true
                        }
                    }
                }
            }
        }
    }
    return $false
}

function Get-SafeFileName([string]$FileName) {
    $base = [System.IO.Path]::GetFileNameWithoutExtension($FileName)
    $ext  = [System.IO.Path]::GetExtension($FileName)
    $pairs = @(
        @('ç','c'), @('ğ','g'), @('ı','i'), @('ö','o'), @('ş','s'), @('ü','u'),
        @('Ç','C'), @('Ğ','G'), @('İ','I'), @('Ö','O'), @('Ş','S'), @('Ü','U')
    )
    foreach ($p in $pairs) { $base = $base.Replace($p[0], $p[1]) }
    $base = $base -replace '[#%&?\*:<>\|"]', '_'
    $base = ($base -replace '_{2,}', '_').Trim('_')
    if (-not $base) { $base = "Dosya_" + (Get-Date -Format "yyyyMMddHHmmss") }
    return "$base$ext"
}

function Move-RawFileSafe([System.IO.FileInfo]$FileInfo, [string]$DestDir) {
    if (-not (Test-Path -LiteralPath $DestDir)) {
        New-Item -ItemType Directory -Path $DestDir -Force | Out-Null
    }
    $safeName = Get-SafeFileName $FileInfo.Name
    $destPath = Join-Path $DestDir $safeName
    if (Test-Path -LiteralPath $destPath) {
        $existing = Get-Item -LiteralPath $destPath
        if ($existing.Length -eq $FileInfo.Length) {
            Remove-Item -LiteralPath $FileInfo.FullName -Force -ErrorAction SilentlyContinue
            return
        }
        $stamp = Get-Date -Format "yyyyMMddHHmmss"
        $destPath = Join-Path $DestDir ("{0}_{1}{2}" -f $FileInfo.BaseName, $stamp, $FileInfo.Extension)
    }
    Move-Item -LiteralPath $FileInfo.FullName -Destination $destPath -Force
}

function Resolve-CourseFromFileName([string]$FileName) {
    foreach ($entry in $CourseAliasMap.GetEnumerator()) {
        if ($entry.Value -and ($FileName -match $entry.Value)) {
            return [string]$entry.Key
        }
    }
    return ""
}

function Get-TriageRecords {
    if (-not (Test-Path -LiteralPath $TriageLogFile)) { return @() }
    try {
        $raw = Get-Content -LiteralPath $TriageLogFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return @() }
        $parsed = $raw | ConvertFrom-Json
        if ($null -eq $parsed) { return @() }
        return @($parsed)
    } catch { return @() }
}

function Is-FileAlreadyTriaged($FileInfo) {
    $sig = "$($FileInfo.Name)|$($FileInfo.Length)"
    $recs = @(Get-TriageRecords)
    return ($recs | Where-Object { $_.Signature -eq $sig }).Count -gt 0
}

function Add-TriageRecord([string]$FileName, [long]$Length, [string]$CourseHint, [string]$Status) {
    $recs = @(Get-TriageRecords)
    $sig = "$FileName|$Length"
    if (($recs | Where-Object { $_.Signature -eq $sig }).Count -gt 0) { return }
    $recs += [PSCustomObject]@{
        Timestamp = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        Signature = $sig
        FileName  = $FileName
        Course    = $CourseHint
        Status    = $Status
    }
    if ($recs.Count -gt 300) { $recs = @($recs | Select-Object -Last 300) }
    $recs | ConvertTo-Json -Depth 3 | Set-Content -Path $TriageLogFile -Encoding UTF8
}

function Get-MarkItDownBinary {
    if ($MarkItDownExe -and (Test-Path -LiteralPath $MarkItDownExe)) { return $MarkItDownExe }
    $cmd = Get-Command markitdown -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

function Get-MarkItDownCachePath([System.IO.FileInfo]$FileInfo, [string]$Scope = "General") {
    $sha1 = [System.Security.Cryptography.SHA1]::Create()
    try {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($FileInfo.FullName.ToLowerInvariant())
        $hashBytes = $sha1.ComputeHash($bytes)
        $shortHash = ([System.BitConverter]::ToString($hashBytes) -replace '-', '').Substring(0, 8).ToLowerInvariant()
    } finally {
        $sha1.Dispose()
    }
    $safeStem = (Get-SafeFileName $FileInfo.Name) -replace '\.', '_'
    return (Join-Path (Join-Path $MdCacheDir $Scope) "${safeStem}_${shortHash}.md")
}

function Ensure-MarkItDownSidecar([System.IO.FileInfo]$FileInfo, [string]$Scope = "General", [int]$TimeoutSec = 45) {
    if ($null -eq $FileInfo) { return $null }
    if (-not (Test-Path -LiteralPath $FileInfo.FullName)) { return $null }
    $ext = $FileInfo.Extension.ToLower()
    if ($MarkItDownExts -notcontains $ext) { return $null }
    if (($FileInfo.Length -le 0) -or ($FileInfo.Length -gt 40MB)) { return $null }
    if (($ext -in @(".xlsx", ".xlsm")) -and ($FileInfo.Length -gt 2MB)) { return $null }

    $bin = Get-MarkItDownBinary
    if (-not $bin) { return $null }

    $cachePath = Get-MarkItDownCachePath $FileInfo $Scope
    $parentDir = Split-Path -Path $cachePath -Parent
    if (-not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }

    if (Test-Path -LiteralPath $cachePath) {
        $cacheItem = Get-Item -LiteralPath $cachePath
        if ($cacheItem.LastWriteTimeUtc -ge $FileInfo.LastWriteTimeUtc) {
            $head = (Get-Content -LiteralPath $cachePath -TotalCount 3 -Encoding UTF8 | Out-String)
            if ($head -match "MARKITDOWN_EMPTY_OR_SCANNED") { return $null }
            if ($cacheItem.Length -ge 40) { return $cachePath }
        }
    }

    $tmpOut = "$cachePath.tmp"
    if (Test-Path -LiteralPath $tmpOut) { Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue }
    $quotedArgs = ('"{0}" -o "{1}"' -f $FileInfo.FullName, $tmpOut)

    $prevUtf8 = $env:PYTHONUTF8
    $prevIoEnc = $env:PYTHONIOENCODING
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    try {
        $env:PYTHONUTF8 = "1"
        $env:PYTHONIOENCODING = "utf-8"
        $proc = Start-Process -FilePath $bin -ArgumentList $quotedArgs -WindowStyle Hidden -PassThru -ErrorAction Stop
        if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
            try { $proc.Kill() } catch { }
            Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue
            $timeoutSentinel = "<!-- MARKITDOWN_EMPTY_OR_SCANNED | Source: $($FileInfo.FullName) | Reason: TIMEOUT_${TimeoutSec}s -->`r`n"
            [System.IO.File]::WriteAllText($cachePath, $timeoutSentinel, $utf8NoBom)
            Write-Log "[MARKITDOWN_ZAMAN_ASIMI] $Scope / $($FileInfo.Name)"
            return $null
        }

        if (($proc.ExitCode -eq 0) -and (Test-Path -LiteralPath $tmpOut)) {
            $extracted = [System.IO.File]::ReadAllText($tmpOut, [System.Text.Encoding]::UTF8)
            Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue
            $cleanLen = if ($extracted) { ($extracted -replace '\s+', '').Length } else { 0 }
            if ($cleanLen -ge 30) {
                $header = "<!-- MARKITDOWN_CACHE | Source: $($FileInfo.FullName) | Ext: $ext -->`r`n"
                [System.IO.File]::WriteAllText($cachePath, ($header + $extracted), $utf8NoBom)
                Write-Log "[MD_ONBELLEK_URETILDI] $Scope / $($FileInfo.Name) ($cleanLen krk)"
                return $cachePath
            }
        }

        if (Test-Path -LiteralPath $tmpOut) { Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue }
        $sentinel = "<!-- MARKITDOWN_EMPTY_OR_SCANNED | Source: $($FileInfo.FullName) | ExitCode: $($proc.ExitCode) -->`r`n"
        [System.IO.File]::WriteAllText($cachePath, $sentinel, $utf8NoBom)
        return $null
    } catch {
        if (Test-Path -LiteralPath $tmpOut) { Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue }
        Write-Log "[MARKITDOWN_HATA] $Scope / $($FileInfo.Name): $($_.Exception.Message)"
        return $null
    } finally {
        if ($null -eq $prevUtf8) { Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue } else { $env:PYTHONUTF8 = $prevUtf8 }
        if ($null -eq $prevIoEnc) { Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue } else { $env:PYTHONIOENCODING = $prevIoEnc }
    }
}

function Get-SidecarPromptHint(
    [System.IO.FileInfo]$FileInfo,
    [string]$Scope,
    [ValidateSet("Triage", "Topic", "Homework")][string]$Role
) {
    if ($null -eq $FileInfo) { return "" }
    $ext = $FileInfo.Extension.ToLower()

    if (($Role -eq "Homework") -and ($ext -eq ".pdf")) {
        [void](Ensure-MarkItDownSidecar $FileInfo $Scope)
        $courseCacheDir = Join-Path $MdCacheDir $Scope
        return " [PERFORMANS VE TOKEN DENGESI]: Bu odev/sinav PDF foyunu ('$($FileInfo.FullName)') formullerde, indislerde ve sekillerde sifir kayip icin mutlaka dogrudan read_file ile oku; dersin uzun referans dokumanlarinda hizli kavram/sayfa aramasi gerekirse '$courseCacheDir' altindaki MarkItDown (.md) indekslerinde grep_search yapip ilgili sayfayi orijinal PDF'ten acabilirsin."
    }

    $mdCache = Ensure-MarkItDownSidecar $FileInfo $Scope
    if (-not $mdCache) { return "" }

    if ($Role -eq "Triage") {
        return " [TOKEN TASARRUFU — HAZIR METIN ONBELLEGI]: Bu dosyanin MarkItDown metin ciktisi hazirdir: '$mdCache'. Ders ve tur siniflandirmasi icin Python betigi yazmadan veya tum dosyayi taramadan once '$mdCache' dosyasinin ilk 120 satirini read_file (StartLine=1, EndLine=120) ile oku. ANCAK dosya DersNotu_Tahta veya Odev_Soru cikar da konu anlatimi / soru cozumu ureteceksen, formul/indis ve diyagram kaybi olmamasi icin mutlaka orijinal dosyayi ('$($FileInfo.FullName)') baz al."
    }

    if ($Role -eq "Topic") {
        if ($OfficeCacheExts -contains $ext) {
            return " [HAZIR METIN ONBELLEGI]: Bu Ofis/Sunum dosyasinin tam MarkItDown metin ve tablo ciktisi hazirdir: '$mdCache'. Icerigi okumak icin Python betigi yazmak yerine dogrudan '$mdCache' dosyasini read_file ile oku; slaytlarda/belgede gorsel diyagram veya karmasik denklem varsa orijinal dosyayi ('$($FileInfo.FullName)') ek olarak kontrol et."
        }
        return " [YARDIMCI METIN INDEKSI]: Baslik haritasi ve hizli metin aramasi icin MarkItDown yan-indeksi mevcuttur: '$mdCache'. ANCAK KALITE KORUMA KURALI GEREGI formulleri, alt/ust indisleri, tablolari ve [DIYAGRAM: ...] cizimlerini ASLA yalnizca bu .md indeksinden aktarma; mutlaka orijinal PDF sayfalarini ('$($FileInfo.FullName)') read_file ile dogrudan okuyarak dogrula."
    }

    return " [HAZIR METIN ONBELLEGI]: Bu Ofis odev dosyasinin MarkItDown metin/tablo ciktisi hazirdir: '$mdCache' (read_file ile dogrudan okuyabilirsin; gorsel sema, denklem ve hucre yapisi kontrolu icin orijinal dosya: '$($FileInfo.FullName)')."
}

function Sync-MarkItDownCache([int]$MaxPdfPerRun = 8) {
    if (-not (Get-MarkItDownBinary)) { return }

    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | Where-Object {
        ($_.Name -notmatch $RootProtectedPattern) -and ($OfficeCacheExts -contains $_.Extension.ToLower())
    } | ForEach-Object {
        if (Assert-SyncStableOrRecord "Root" $_) {
            [void](Ensure-MarkItDownSidecar $_ "Root")
        }
    }

    foreach ($c in $Courses) {
        $hamDir = Join-Path $RootDir "$c\00_Ham_Materyaller"
        $scanDirs = @((Join-Path $hamDir "Islenmeyi_Bekleyenler"))
        $doneHam = Join-Path $hamDir "Islenenler"
        if (Test-Path -LiteralPath $doneHam) {
            $scanDirs += $doneHam
        }
        foreach ($sd in $scanDirs) {
            if (-not (Test-Path -LiteralPath $sd)) { continue }
            Get-ChildItem -Recurse -File -Path $sd -ErrorAction SilentlyContinue | Where-Object {
                $OfficeCacheExts -contains $_.Extension.ToLower()
            } | ForEach-Object {
                if (Assert-SyncStableOrRecord $c $_) {
                    [void](Ensure-MarkItDownSidecar $_ $c)
                }
            }
        }
    }

    $pdfJobs = @()
    Get-ChildItem -File -Path $RootDir -Filter "*.pdf" -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -notmatch $RootProtectedPattern
    } | ForEach-Object {
        $pdfJobs += [PSCustomObject]@{ Scope = "Root"; File = $_ }
    }
    foreach ($c in $Courses) {
        $pendingDir = Join-Path $RootDir "$c\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
        if (Test-Path -LiteralPath $pendingDir) {
            Get-ChildItem -Recurse -File -Path $pendingDir -Filter "*.pdf" -ErrorAction SilentlyContinue | ForEach-Object {
                $pdfJobs += [PSCustomObject]@{ Scope = $c; File = $_ }
            }
        }
    }

    $pdfDone = 0
    foreach ($job in $pdfJobs) {
        if ($pdfDone -ge $MaxPdfPerRun) { break }
        if (-not (Assert-SyncStableOrRecord $job.Scope $job.File)) { continue }
        $cp = Get-MarkItDownCachePath $job.File $job.Scope
        $needsBuild = (-not (Test-Path -LiteralPath $cp)) -or ((Get-Item -LiteralPath $cp).LastWriteTimeUtc -lt $job.File.LastWriteTimeUtc)
        if ($needsBuild) {
            [void](Ensure-MarkItDownSidecar $job.File $job.Scope)
            $pdfDone++
        }
    }

    # Optional audio transcription (.m4a, .mp3, .mp4, .wav) via faster-whisper if installed
    $audioScript = Join-Path $PSScriptRoot "audio_transcriber.py"
    if (Test-Path -LiteralPath $audioScript) {
        foreach ($c in $Courses) {
            $pendingDir = Join-Path $RootDir "$c\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
            if (-not (Test-Path -LiteralPath $pendingDir)) { continue }
            Get-ChildItem -Recurse -File -Path $pendingDir -ErrorAction SilentlyContinue | Where-Object {
                $_.Extension.ToLower() -in @(".m4a", ".mp3", ".mp4", ".wav")
            } | ForEach-Object {
                if (Assert-SyncStableOrRecord $c $_) {
                    $null = & python $audioScript transcribe --file "$($_.FullName)" --workspace "$RootDir" --course $c 2>$null
                }
            }
        }
    }
}

function Sync-KnowledgeIndex {
    $idxScript = Join-Path $PSScriptRoot "knowledge_index.py"
    if (-not (Test-Path -LiteralPath $idxScript)) { return }
    try {
        $null = & python $idxScript sync --workspace "$RootDir" 2>$null
    } catch { }
}

function Get-FtsKnowledgeHint([string]$QueryText, [string]$CourseName) {
    $idxScript = Join-Path $PSScriptRoot "knowledge_index.py"
    if (-not (Test-Path -LiteralPath $idxScript)) { return "" }
    if ([string]::IsNullOrWhiteSpace($QueryText)) { return "" }
    try {
        $raw = & python $idxScript query --workspace "$RootDir" --q "$QueryText" --course "$CourseName" --top 4 --json 2>$null
        if (-not $raw) { return "" }
        $parsed = ($raw -join "`n") | ConvertFrom-Json
        $chunks = @($parsed.results)
        if ($chunks.Count -eq 0) { return "" }
        $hints = @()
        foreach ($ch in $chunks) {
            $hints += "- [$($ch.rel_path) :: $($ch.section_title)] $($ch.snippet)"
        }
        return "`n[FTS5 ILGILI BILGI PARCALARI]:`n" + ($hints -join "`n")
    } catch {
        return ""
    }
}

function Get-ActiveExamCourse {
    # models.claude_backup.sinav_modu {ders, bitis}: until `bitis` the exam course goes first in the queue.
    if ($null -ne $script:ExamCourseCache) { return $script:ExamCourseCache }
    $script:ExamCourseCache = ""
    $gatePy = Join-Path $PSScriptRoot "claude_backup_gate.py"
    $pyExe = Resolve-AkePythonExecutable
    if ($pyExe -and (Test-Path -LiteralPath $gatePy)) {
        $prevEap = $ErrorActionPreference
        try {
            $ErrorActionPreference = "Continue"
            $ex = ((& $pyExe $gatePy exam --config "$($Cfg.ConfigPath)" 2>$null) -join "`n") | ConvertFrom-Json
            if ($ex -and $ex.ders) {
                $script:ExamCourseCache = [string]$ex.ders
                Write-Log "[SINAV_MODU] $($ex.ders) sinav modu aktif ($($ex.bitis) tarihine kadar): kuyrukta one alinir, Claude Code yedegi esnek sinirlarla calisir."
            }
        } catch { } finally { $ErrorActionPreference = $prevEap }
    }
    return $script:ExamCourseCache
}

function Get-UrgentDeadlineCourses {
    $dlScript = Join-Path $PSScriptRoot "deadline_manager.py"
    $urgentCourses = @{}
    $examCourse = Get-ActiveExamCourse
    if ($examCourse) { $urgentCourses[$examCourse] = $true }
    if (-not (Test-Path -LiteralPath $dlScript)) { return $urgentCourses }
    try {
        $raw = & python $dlScript list --workspace "$RootDir" --state-dir "$ScriptDir" --urgent-hours 72 --json 2>$null
        if (-not $raw) { return $urgentCourses }
        $parsed = ($raw -join "`n") | ConvertFrom-Json
        foreach ($d in @($parsed.deadlines)) {
            if (($d.urgent -eq $true) -and $d.course) {
                $urgentCourses[[string]$d.course] = $true
            }
        }
    } catch { }
    return $urgentCourses
}

function Invoke-ScatteredAndMediaTriage([int]$MaxItems = 3) {
    $triageExts = $AllowedExts + @(".xlsx", ".xlsm", ".m")
    $candidates = @()

    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        if ($triageExts -notcontains $_.Extension.ToLower()) { return }
        if (Is-FileAlreadyTriaged $_) { return }
        $candidates += [PSCustomObject]@{ Scope = "RootScattered"; Course = ""; File = $_ }
    }

    foreach ($c in $Courses) {
        $pendingRoot = Join-Path $RootDir "$c\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
        $otherRoot   = Join-Path $RootDir "$c\00_Ham_Materyaller\_Diger_Dosyalar"
        foreach ($scanDir in @($pendingRoot, $otherRoot)) {
            if (-not (Test-Path -LiteralPath $scanDir)) { continue }
            Get-ChildItem -Recurse -File -Path $scanDir -ErrorAction SilentlyContinue | ForEach-Object {
                $ext = $_.Extension.ToLower()
                if (($ImageExts -contains $ext) -or ($PresentationExts -contains $ext)) {
                    if (-not (Is-FileAlreadyTriaged $_)) {
                        $candidates += [PSCustomObject]@{ Scope = "MediaOrSlide"; Course = $c; File = $_ }
                    }
                }
            }
        }
    }

    $done = 0
    foreach ($item in ($candidates | Select-Object -First $MaxItems)) {
        if (Test-PauseRequested) { break }
        $f = $item.File
        $courseLabel = if ($item.Course) { $item.Course } else { "Belirsiz (Kok Dizin)" }
        $triageScope = if ($item.Course) { $item.Course } else { "Root" }
        if (-not (Assert-SyncStableOrRecord $triageScope $f)) { continue }

        # Faz 4 pre-screen: blurry/tiny/low-contrast images or unknown/low-confidence items -> _Inceleme_Gerekli
        $reviewScript = Join-Path $PSScriptRoot "review_router.py"
        if ((Test-Path -LiteralPath $reviewScript) -and ($ImageExts -contains $f.Extension.ToLower())) {
            try {
                $confArg = if ($item.Course) { "0.85" } else { "0.50" }
                $revRaw = & python $reviewScript check --file "$($f.FullName)" --workspace "$RootDir" --state-dir "$ScriptDir" --confidence $confArg --course "$($item.Course)" --move 2>$null
                if ($revRaw) {
                    $revObj = ($revRaw -join "`n") | ConvertFrom-Json
                    if ($revObj.needs_review -eq $true) {
                        Write-Log "[INCELEME_GEREKLI_YONLENDIRILDI] $courseLabel / $($f.Name) -> $($revObj.reasons -join ', ')"
                        Send-AkeNotification -Config $Cfg -EventType "review_needed" -Title "İnsan Onayı Gerekli (_Inceleme_Gerekli)" -Message "$courseLabel / $($f.Name) -> $($revObj.reasons -join ', ')"
                        continue
                    }
                }
            } catch { }
        }

        Set-FileStatusEntry $triageScope $f "Processing" "Media/scattered triage"
        Save-FileStatuses
        $triageHint  = Get-SidecarPromptHint $f $triageScope "Triage"
        $prompt = "Daginik dosya / gorsel / sunum triyaji gorevi: '$($f.FullName)' (Mevcut konum/ders: $courseLabel). " +
                  "Bu dosyayi dogrudan oku/incele (gorselse read_file ile goruntuyu analiz et, .pptx/.m/.pdf ise icerigini oku) ve ne olduguna karar ver: " +
                  "1) Hangi derse ait ($TriageTargetList)? " +
                  "2) Turu ne? (DersNotu_Tahta | Odev_Soru | Sunum_Odevi | Cozum_Referans | Kod_Script | Ilgisiz_Diger). " +
                  "3) Kararina gore aksiyon al: " +
                  "- DersNotu_Tahta ise ilgili dersin 01_Konu_Anlatimlari altina temiz .md + pdflatex PDF uret ve ham dosyayi 00_Ham_Materyaller\Islenenler\ altina tasi. " +
                  "- Odev_Soru ise ilgili dersin 00_Ham_Materyaller\Islenmeyi_Bekleyenler\ klasorune aciklayici adla tasi (tek soruluk kisa gorselse dogrudan '$SkillSolverPath' kurallariyla cozup 02_Odev_Cozumleri\ altina kaydet ve gorseli Islenenler'e al). " +
                  "- Sunum_Odevi ise ilgili ders klasorune tasi ve kisa ozet notu birak. " +
                  "- Cozum_Referans ise gereksiz yere cozmeden ilgili dersin 00_Ham_Materyaller\Islenenler\ klasorune tasi. " +
                  "- Kod_Script (.m vb.) ise ait oldugu dersin 02_Odev_Cozumleri\ veya 00_Ham_Materyaller\Islenenler\ altina tasi. " +
                  "- Ilgisiz_Diger ise _Diger_Dosyalar altina tasi. " +
                  "Ciktinda 2-3 satirla verdigin karari (Ders, Tur, Hedef Yol) ozetle." + $triageHint

        Write-Log "[TRIYAJ_BASLADI] ($($item.Scope)) $courseLabel / $($f.Name)"
        if (Invoke-HydrogenStandardAgy $prompt "Triyaj: $courseLabel / $($f.Name)" 15) {
            Add-TriageRecord $f.Name $f.Length $courseLabel "Triaged"
            Write-Log "[TRIYAJ_TAMAMLANDI] $courseLabel / $($f.Name)"
            $done++
        }
    }
    return $done
}

function Expand-SingleArchive(
    [System.IO.FileInfo]$ArchiveFile,
    [string]$DestDir,
    [string]$CourseName
) {
    if ($null -eq $ArchiveFile) { return $false }
    $ext = $ArchiveFile.Extension.ToLower()
    if ($ext -eq ".zip") {
        Expand-Archive -LiteralPath $ArchiveFile.FullName -DestinationPath $DestDir -Force -ErrorAction Stop
        return $true
    }
    if ($ext -in @(".rar", ".7z")) {
        $szOk = (-not [string]::IsNullOrWhiteSpace($SevenZipExe)) -and ((Test-Path -LiteralPath $SevenZipExe) -or [bool](Get-Command $SevenZipExe -ErrorAction SilentlyContinue))
        if (-not $szOk) {
            Write-Log "[ARSIV_ARACI_YOK] $CourseName / $($ArchiveFile.Name) acilamadi (7z.exe bulunamadi); dosya atlaniyor."
            Set-FileStatusEntry $CourseName $ArchiveFile "Skipped" "7z.exe missing for $ext archive"
            return $false
        }
        $out = & $SevenZipExe x -y "-o$DestDir" "$($ArchiveFile.FullName)" 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "7z cikis kodu: $LASTEXITCODE ($($out -join ' '))"
        }
        return $true
    }
    return $false
}

function Expand-PendingArchives {
    $syncExts    = $AllowedExts + @(".xlsx", ".xlsm", ".m")
    $archiveExts = @(".zip", ".rar", ".7z")
    $archiveJobs = @()

    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | Where-Object {
        $archiveExts -contains $_.Extension.ToLower()
    } | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        $matchedCourse = Resolve-CourseFromFileName $_.Name
        if ($matchedCourse -and ($Courses -contains $matchedCourse)) {
            $archiveJobs += [PSCustomObject]@{ Course = $matchedCourse; File = $_ }
        }
    }

    foreach ($c in $Courses) {
        $courseRoot = Join-Path $RootDir $c
        $hamPath    = Join-Path $courseRoot "00_Ham_Materyaller"
        $archiveDir = Join-Path $hamPath "_Arsiv_Zipleri"
        $doneDir    = Join-Path $hamPath "Islenenler"

        if (Test-Path -LiteralPath $courseRoot) {
            Get-ChildItem -File -Path $courseRoot -ErrorAction SilentlyContinue | Where-Object {
                $archiveExts -contains $_.Extension.ToLower()
            } | ForEach-Object {
                $archiveJobs += [PSCustomObject]@{ Course = $c; File = $_ }
            }
        }
        if (Test-Path -LiteralPath $hamPath) {
            Get-ChildItem -Recurse -File -Path $hamPath -ErrorAction SilentlyContinue | Where-Object {
                ($archiveExts -contains $_.Extension.ToLower()) -and
                ($_.FullName -notlike "$archiveDir\*") -and
                ($_.FullName -notlike "$doneDir\*")
            } | ForEach-Object {
                $archiveJobs += [PSCustomObject]@{ Course = $c; File = $_ }
            }
        }
    }

    foreach ($job in $archiveJobs) {
        $c    = $job.Course
        $arch = $job.File
        if (-not (Test-Path -LiteralPath $arch.FullName)) { continue }
        if (-not (Assert-SyncStableOrRecord $c $arch)) { continue }

        $safety = Test-ArchiveSafety $arch $Cfg
        if (-not $safety.safe) {
            Move-ArchiveToQuarantine $Cfg $arch $c $safety
            Write-Log "[KARANTINA_ARSIV_REDDEDILDI] $c / $($arch.Name): $($safety.reason)"
            Send-AkeNotification -Config $Cfg -EventType "quarantine_alert" -Title "Güvenlik Karantinası Uyarısı" -Message "$c / $($arch.Name): $($safety.reason)"
            continue
        }

        $hamPath    = Join-Path $RootDir "$c\00_Ham_Materyaller"
        $pendingDir = Join-Path $hamPath "Islenmeyi_Bekleyenler"
        $doneDir    = Join-Path $hamPath "Islenenler"
        $archiveDir = Join-Path $hamPath "_Arsiv_Zipleri"
        $otherDir   = Join-Path $hamPath "_Diger_Dosyalar"
        $tempDir1   = Join-Path $env:TEMP ("ake_arch1_" + [guid]::NewGuid().ToString("N"))

        try {
            New-Item -ItemType Directory -Path $tempDir1 -Force | Out-Null
            if (-not (Expand-SingleArchive $arch $tempDir1 $c)) {
                continue
            }

            $extractedCount = 0
            $layer1Files = @(Get-ChildItem -Recurse -File -Path $tempDir1 -ErrorAction SilentlyContinue)
            foreach ($f1 in $layer1Files) {
                if ($f1.FullName -match "(?i)(__MACOSX|\\\.DS_Store$|\\Thumbs\.db$)") { continue }
                $ext1 = $f1.Extension.ToLower()
                if ($archiveExts -contains $ext1) {
                    if ($MaxArchiveDepth -ge 2) {
                        $innerSafety = Test-ArchiveSafety $f1 $Cfg
                        if (-not $innerSafety.safe) {
                            Move-ArchiveToQuarantine $Cfg $f1 $c $innerSafety
                            Write-Log "[KARANTINA_ARSIV_REDDEDILDI] $c / $($f1.Name): $($innerSafety.reason)"
                            Send-AkeNotification -Config $Cfg -EventType "quarantine_alert" -Title "Güvenlik Karantinası Uyarısı (İç Arşiv)" -Message "$c / $($f1.Name): $($innerSafety.reason)"
                            continue
                        }
                        $tempDir2 = Join-Path $env:TEMP ("ake_arch2_" + [guid]::NewGuid().ToString("N"))
                        try {
                            New-Item -ItemType Directory -Path $tempDir2 -Force | Out-Null
                            if (-not (Expand-SingleArchive $f1 $tempDir2 $c)) {
                                Move-RawFileSafe $f1 $otherDir
                                continue
                            }
                            $layer2Files = @(Get-ChildItem -Recurse -File -Path $tempDir2 -ErrorAction SilentlyContinue)
                            foreach ($f2 in $layer2Files) {
                                if ($f2.FullName -match "(?i)(__MACOSX|\\\.DS_Store$|\\Thumbs\.db$)") { continue }
                                $ext2 = $f2.Extension.ToLower()
                                if ($archiveExts -contains $ext2) {
                                    Write-Log "[ARSIV_DERINLIK_SINIRI] $c / $($f2.Name) maksimum arsiv derinligini ($MaxArchiveDepth) astigi icin acilmadi; arsive tasindi."
                                    Move-RawFileSafe $f2 $archiveDir
                                } elseif ($syncExts -contains $ext2) {
                                    $targetDir = if ($f2.BaseName -match $SolutionPattern) { $doneDir } else { $pendingDir }
                                    Move-RawFileSafe $f2 $targetDir
                                    $extractedCount++
                                } else {
                                    Move-RawFileSafe $f2 $otherDir
                                }
                            }
                        } catch {
                            Write-Log "[UYARI] Ic arsiv acilamadi ($c / $($f1.Name)): $($_.Exception.Message)"
                            if (Test-Path -LiteralPath $f1.FullName) { Move-RawFileSafe $f1 $otherDir }
                        } finally {
                            if (Test-Path -LiteralPath $tempDir2) {
                                Remove-Item -LiteralPath $tempDir2 -Recurse -Force -ErrorAction SilentlyContinue
                            }
                        }
                    } else {
                        Write-Log "[ARSIV_DERINLIK_SINIRI] $c / $($f1.Name) derinlik siniri nedeniyle acilmadi."
                        Move-RawFileSafe $f1 $archiveDir
                    }
                } elseif ($syncExts -contains $ext1) {
                    $targetDir = if ($f1.BaseName -match $SolutionPattern) { $doneDir } else { $pendingDir }
                    Move-RawFileSafe $f1 $targetDir
                    $extractedCount++
                } else {
                    Move-RawFileSafe $f1 $otherDir
                }
            }

            Move-RawFileSafe $arch $archiveDir
            Write-Log "[ARSIV_ACILDI] $c / $($arch.Name) -> $extractedCount dosya cikartildi, arsivlendi."
        } catch {
            Write-Log "[UYARI] Arsiv acilamadi ($c / $($arch.Name)): $($_.Exception.Message)"
        } finally {
            if (Test-Path -LiteralPath $tempDir1) {
                Remove-Item -LiteralPath $tempDir1 -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Expand-PendingZips {
    Expand-PendingArchives
}

function Sync-RawMaterialFolders {
    $script:FileStatusMap = [ordered]@{}
    $script:SyncPendingThisRun = @{}
    Expand-PendingArchives
    $syncExts = $AllowedExts + @(".xlsx", ".xlsm", ".m")

    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        $ext = $_.Extension.ToLower()
        if ($syncExts -notcontains $ext) { return }
        $matchedCourse = Resolve-CourseFromFileName $_.Name
        if ($matchedCourse -and ($Courses -contains $matchedCourse)) {
            if (-not (Assert-SyncStableOrRecord $matchedCourse $_)) { return }
            $cHam     = Join-Path $RootDir "$matchedCourse\00_Ham_Materyaller"
            $cPending = Join-Path $cHam "Islenmeyi_Bekleyenler"
            $cDone    = Join-Path $cHam "Islenenler"
            foreach ($d in @($cHam, $cPending, $cDone)) {
                if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
            }
            $dest = if ($_.BaseName -match $SolutionPattern) { $cDone } else { $cPending }
            Write-Log "[DAGINIK_DOSYA_TASINDI] Kok dizinden $matchedCourse klasorune alindi: $($_.Name)"
            Move-RawFileSafe $_ $dest
        }
    }

    foreach ($c in $Courses) {
        $rootPath    = Join-Path $RootDir $c
        $hamPath     = Join-Path $rootPath "00_Ham_Materyaller"
        $pendingRoot = Join-Path $hamPath "Islenmeyi_Bekleyenler"
        $doneRoot    = Join-Path $hamPath "Islenenler"

        foreach ($d in @($hamPath, $pendingRoot, $doneRoot)) {
            if (-not (Test-Path -LiteralPath $d)) {
                New-Item -ItemType Directory -Path $d -Force | Out-Null
            }
        }

        $otherDir = Join-Path $hamPath "_Diger_Dosyalar"
        if (Test-Path -LiteralPath $rootPath) {
            Get-ChildItem -File -Path $rootPath | ForEach-Object {
                if (-not (Assert-SyncStableOrRecord $c $_)) { return }
                $ext = $_.Extension.ToLower()
                if ($syncExts -contains $ext) {
                    if ($_.BaseName -match $SolutionPattern) {
                        Write-Log "[COZUM_DOSYASI_ATLANDI] Cozum/anahtar PDF dogrudan Islenenler'e alindi: $c / $($_.Name)"
                        Move-RawFileSafe $_ $doneRoot
                    } else {
                        $targetBase = if (Is-RawFileProcessed $c $_) { $doneRoot } else { $pendingRoot }
                        Move-RawFileSafe $_ $targetBase
                    }
                } else {
                    Write-Log "[UYARI] Desteklenmeyen dosya turu (_Diger_Dosyalar'a alindi): $c / $($_.Name)"
                    Move-RawFileSafe $_ $otherDir
                }
            }
        }

        if (Test-Path -LiteralPath $hamPath) {
            $looseFiles = Get-ChildItem -Recurse -File -Path $hamPath | Where-Object {
                ($_.FullName -notlike "$pendingRoot\*") -and
                ($_.FullName -notlike "$doneRoot\*") -and
                ($_.FullName -notmatch "_Arsiv_Zipleri") -and
                ($_.FullName -notlike "$otherDir\*")
            }
            foreach ($f in $looseFiles) {
                if (-not (Assert-SyncStableOrRecord $c $f)) { continue }
                $ext = $f.Extension.ToLower()
                if ($syncExts -notcontains $ext) {
                    Write-Log "[UYARI] Desteklenmeyen dosya turu (_Diger_Dosyalar'a alindi): $c / $($f.Name)"
                    Move-RawFileSafe $f $otherDir
                    continue
                }
                $relDir = ""
                if ($f.DirectoryName.Length -gt $hamPath.Length) {
                    $relDir = $f.DirectoryName.Substring($hamPath.Length).TrimStart('\')
                }
                if ($f.BaseName -match $SolutionPattern) {
                    Write-Log "[COZUM_DOSYASI_ATLANDI] Cozum/anahtar PDF dogrudan Islenenler'e alindi: $c / $($f.Name)"
                    $targetDir = if ($relDir) { Join-Path $doneRoot $relDir } else { $doneRoot }
                    Move-RawFileSafe $f $targetDir
                    continue
                }
                $targetBase = if (Is-RawFileProcessed $c $f) { $doneRoot } else { $pendingRoot }
                $targetDir  = if ($relDir) { Join-Path $targetBase $relDir } else { $targetBase }
                Move-RawFileSafe $f $targetDir
            }

            Get-ChildItem -Directory -Path $hamPath | Where-Object {
                $_.Name -notin @("Islenmeyi_Bekleyenler", "Islenenler", "_Arsiv_Zipleri", "_Diger_Dosyalar")
            } | ForEach-Object {
                $remainingFiles = Get-ChildItem -Recurse -File -Force -Path $_.FullName
                if ($remainingFiles.Count -eq 0) {
                    Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }

        if (Test-Path -LiteralPath $pendingRoot) {
            $pendingFiles = Get-ChildItem -Recurse -File -Path $pendingRoot | Where-Object { $syncExts -contains $_.Extension.ToLower() }
            foreach ($f in $pendingFiles) {
                if (-not (Assert-SyncStableOrRecord $c $f)) { continue }
                if (Is-RawFileProcessed $c $f) {
                    $relDir = ""
                    if ($f.DirectoryName.Length -gt $pendingRoot.Length) {
                        $relDir = $f.DirectoryName.Substring($pendingRoot.Length).TrimStart('\')
                    }
                    $targetDir = if ($relDir) { Join-Path $doneRoot $relDir } else { $doneRoot }
                    Move-RawFileSafe $f $targetDir
                }
            }
        }

        $latexRoot  = Join-Path $rootPath "03_LaTeX_Kaynaklari"
        $texDir     = Join-Path $latexRoot "TeX"
        $pdfKonuDir = Join-Path $latexRoot "PDF\Konu_Anlatimlari"
        $pdfOdevDir = Join-Path $latexRoot "PDF\Odev_ve_Projeler"
        foreach ($d in @($latexRoot, $texDir, $pdfKonuDir, $pdfOdevDir)) {
            if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
        }
        Get-ChildItem -File -Path $latexRoot | ForEach-Object {
            if (-not (Assert-SyncStableOrRecord $c $_)) { return }
            $ext = $_.Extension.ToLower()
            if ($ext -eq ".tex") {
                Move-RawFileSafe $_ $texDir
            } elseif ($ext -eq ".pdf") {
                $isOdev = ($_.BaseName -match $HomeworkPattern) -or ($_.BaseName -match "(?i)(Rapor|Odev|P\d+\.\d+|Phase\d+)")
                $dest = if ($isOdev) { $pdfOdevDir } else { $pdfKonuDir }
                Move-RawFileSafe $_ $dest
            }
        }

        $konuRoot = Join-Path $rootPath "01_Konu_Anlatimlari"
        if (Test-Path -LiteralPath $konuRoot) {
            Get-ChildItem -File -Path $konuRoot -Filter "*.pdf" | ForEach-Object {
                if (Assert-SyncStableOrRecord $c $_) {
                    Move-RawFileSafe $_ $pdfKonuDir
                }
            }
        }

        $odevRoot = Join-Path $rootPath "02_Odev_Cozumleri"
        if (Test-Path -LiteralPath $odevRoot) {
            Get-ChildItem -File -Path $odevRoot -Filter "*.pdf" | ForEach-Object {
                if (Assert-SyncStableOrRecord $c $_) {
                    Move-RawFileSafe $_ $pdfOdevDir
                }
            }
        }

        if (Get-Command Invoke-ProfileSyncCourseExtras -ErrorAction SilentlyContinue) {
            try {
                Invoke-ProfileSyncCourseExtras -Course $c -Config $Cfg
            } catch {
                Write-Log "[HOOK_UYARI] Invoke-ProfileSyncCourseExtras ($c) hatasi: $($_.Exception.Message)"
            }
        }

        if (Test-Path -LiteralPath $odevRoot) {
            Get-ChildItem -File -Path $odevRoot | ForEach-Object {
                if (Assert-SyncStableOrRecord $c $_) {
                    Move-RawFileSafe $_ (Join-Path $odevRoot $_.BaseName)
                }
            }
        }
    }

    Invoke-ClassificationGate 4
    Sync-MarkItDownCache 8
    Sync-KnowledgeIndex
    Save-FileStatuses
}

function Invoke-HomeworkTwoStage([string]$CourseName, [System.IO.FileInfo]$TargetFile, [string]$Label) {
    if (Test-PauseRequested) { return $false }
    Set-FileStatusEntry $CourseName $TargetFile "Processing" "Homework two-stage"
    Save-FileStatuses

    $base    = $TargetFile.BaseName
    $odevDir = Join-Path $RootDir "$CourseName\02_Odev_Cozumleri\$base"
    if (-not (Test-Path -LiteralPath $odevDir)) { New-Item -ItemType Directory -Path $odevDir -Force | Out-Null }
    $mdPath  = Join-Path $odevDir "$base.md"
    $texPath = Join-Path $RootDir "$CourseName\03_LaTeX_Kaynaklari\$base.tex"

    $mdDone = (Test-Path -LiteralPath $mdPath) -and ((Get-Content -LiteralPath $mdPath -Raw -Encoding UTF8) -match "<!--\s*TAMAMLANDI\s*-->")
    if (-not $mdDone) {
        if (Test-PauseRequested) { return $false }
        $hwHint = Get-SidecarPromptHint $TargetFile $CourseName "Homework"
        $ftsHint = Get-FtsKnowledgeHint $base $CourseName
        $matlabCmdHint = if ($MatlabExe) { "$MatlabExe -batch" } else { "matlab -batch" }
        $hwJob = New-StagingJob -Config $Cfg -Course $CourseName -JobType "Homework" -TargetName $TargetFile.Name -Outputs @(
            [PSCustomObject]@{ staged_path = (Join-Path ".agent\staging" "temp"); final_path = $mdPath }
        )
        $stagedMdPath = Join-Path $hwJob.staging_dir "$base.md"
        $hwJob.outputs[0].staged_path = $stagedMdPath
        $hwJob | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $hwJob.manifest_path -Encoding UTF8
        $verifyPyPath = Join-Path $odevDir "dogrulama.py"
        $p1 = "$Label tespit edildi: $($TargetFile.FullName). '$SkillSolverPath' kurallarini uygula. Sadece $CourseName\01_Konu_Anlatimlari, $CourseName\02_Odev_Cozumleri (onceki odevlere atif varsa) ve 00_Ham_Materyaller kaynaklarina dayanarak sorulari soru soru ve alt sistemleri sistem sistem (parca parca bolmeden, butunluklu sekilde) coz ve sonucu gecici staging dosyasi olan $stagedMdPath yoluna yazip sonuna <!-- TAMAMLANDI --> ekle. Sayisal hesaplamalar varsa pint (birim tutarliligi) ve sympy/numpy ile $verifyPyPath dogrulama betigini de yaz. AI oldugu belli olan meta-uyari kutulari, 'Kaynaklar' listesi, 'ExitCode' gibi ifadeler ve yapay sablon basliklari KULLANMA; gercek ogrenci diliyle yaz. EGER odevde MATLAB kodu/simulasyon/grafik isteniyorsa Python/matplotlib ile taklit ETME; .m dosyalarini otomasyon/gizli pencere/export satirlari ve AI yorumlari olmadan sade ogrenci kodu olarak $odevDir\matlab\ altina yaz, disaridan yerel MATLAB ($matlabCmdHint) ile sararak calistirip 300 dpi PNG figurleri $odevDir\grafikler\ altina uret, gercek sayisal ciktilari, figur yollarini ve tam MATLAB kodunu $stagedMdPath icine eksiksiz ekle. BU ASAMADA KESINLIKLE .tex olusturma ve pdflatex calistirma." + $hwHint + $ftsHint
        $script:ActiveStagingDir = $hwJob.staging_dir
        $script:CurrentTelemetrySkill = "problem-solver"
        try {
            [void](Invoke-HomeworkBrainAgy $p1 "$CourseName / $($TargetFile.Name) (Asama 1 Cozum)")
        } finally {
            $script:CurrentTelemetrySkill = ""
            $script:ActiveStagingDir = ""
        }
        $compRes = Complete-StagingJob -Config $Cfg -JobId $hwJob.job_id
        if (-not $compRes.ok) {
            Write-Log "[STAGING_DOGRULAMA_HATASI] $CourseName / $($TargetFile.Name): $($compRes.error)"
        } elseif ($compRes.status -eq "ready_for_approval") {
            Write-Log "[STAGING_ONAY_BEKLIYOR] $CourseName / $($TargetFile.Name) ($($hwJob.job_id))"
        }
        $mdDone = (Test-Path -LiteralPath $mdPath) -and ((Get-Content -LiteralPath $mdPath -Raw -Encoding UTF8) -match "<!--\s*TAMAMLANDI\s*-->")
        $verifierPy = Join-Path $PSScriptRoot "numeric_verifier.py"
        if ($mdDone -and (Test-Path -LiteralPath $verifyPyPath) -and (Test-Path -LiteralPath $verifierPy)) {
            $null = & python $verifierPy verify-script --script "$verifyPyPath" --md "$mdPath" --state-dir "$ScriptDir" --target "$CourseName / $($TargetFile.Name)" --allow-warn 2>$null
            Write-Log "[SAYISAL_DOGRULAMA_TAMAMLANDI] $CourseName / $($TargetFile.Name)"
        }
    }

    if ($mdDone -and (-not (Has-CompletedPdf $CourseName $base))) {
        if (Test-PauseRequested) { return $mdDone }
        $p2 = "Tamamlanmis odev cozumu: $mdPath. '$SkillLatexPath' kurallarini uygula (preambulde \renewcommand{\familydefault}{\sfdefault}, \begin{document} sonrasi \sffamily, \pagestyle{empty}, duzyazida gereksiz \texttt yok). Eger $odevDir\grafikler\ altinda MATLAB figurleri varsa \usepackage{graphicx} ile tam yolla gom; $mdPath icindeki MATLAB kodunu \usepackage{listings}, \usepackage{matlab-prettifier}, \usepackage{upquote} ile (style=Matlab-editor, upquote=true, columns=fullflexible, numbers=none, frame=none, breaklines=true) ekle. SADECE $texPath dosyasini yaz; pdflatex calistirma ve dosya tasima (sistem 0 tokenla derleyecek)."
        $script:CurrentTelemetrySkill = "latex-formatter"
        try {
            if (Invoke-HydrogenLowAgy $p2 "$CourseName / $($TargetFile.Name) (Asama 2 PDF)" 20) {
                $pdfCompiled = Compile-LatexZeroToken $texPath "$CourseName / $($TargetFile.Name)"
                if ($pdfCompiled) {
                    Send-AkeNotification -Config $Cfg -EventType "homework_completed" -Title "Ödev Tamamlandı ($CourseName)" -Message "$CourseName / $($TargetFile.Name) çözümü ve PDF çıktısı hazır."
                }
            }
        } finally {
            $script:CurrentTelemetrySkill = ""
        }
        return $true
    }
    return $mdDone
}

function Run-OldTopicBatch([string]$PreferredCourse, [int]$Limit) {
    $qSettings = Get-QueueSettings
    $order = @()
    if ($PreferredCourse -and ($Courses -contains $PreferredCourse)) { $order += $PreferredCourse }
    foreach ($c in $Courses) {
        if ($order -notcontains $c) { $order += $c }
    }

    $processed = 0
    while ($processed -lt $Limit) {
        if (Test-PauseRequested) { break }
        $didOne = $false
        foreach ($c in $order) {
            if (Test-PauseRequested) { break }
            $incomplete = Get-IncompleteMarkdownList $c "01_Konu_Anlatimlari"
            $pending = @(Get-RawFiles $c | Where-Object {
                ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
                (Test-IsTopicFile $_) -and
                (-not (Has-CompletedPdf $c $_.BaseName))
            })
            if (($incomplete.Count -eq 0) -and ($pending.Count -eq 0)) { continue }

            $wf = Get-WorkflowName $c
            $wfPath = Join-Path $RootDir ".agent\workflows\$wf"
            $wfHint = if (Test-Path -LiteralPath $wfPath) { "'$wfPath' dosyasindaki kurallari ve " } else { "" }
            $targetName = if ($incomplete.Count -gt 0) { $incomplete[0].Name + " (devam)" } else { $pending[0].Name }
            $topicHint = if ($incomplete.Count -eq 0 -and $pending.Count -gt 0) { Get-SidecarPromptHint $pending[0] $c "Topic" } else { "" }
            if ($incomplete.Count -eq 0 -and $pending.Count -gt 0) {
                Set-FileStatusEntry $c $pending[0] "Processing" "Old topic batch"
                Save-FileStatuses
            }
            $prompt = "${wfHint}'$SkillSummaryPath' ve '$SkillLatexPath' becerilerindeki kurallari eksiksiz uygula (ders: $c, hedef: $targetName). En fazla 1 dosya isle ve pdflatex ile 2 kez derleyerek PDF uret." + $topicHint
            if (-not (Invoke-HydrogenStandardAgy $prompt "$c / $targetName" 20)) {
                return $processed
            }
            $processed++
            $didOne = $true
            break
        }
        if (-not $didOne) { break }
    }
    return $processed
}

function Load-AuditRegistry {
    $reg = @{ updated_at = $null; files = @{} }
    if (-not (Test-Path -LiteralPath $AuditRegistryFile)) { return $reg }
    try {
        $raw = Get-Content -LiteralPath $AuditRegistryFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $reg }
        $parsed = $raw | ConvertFrom-Json
        if ($parsed -and $parsed.files) {
            $reg.updated_at = $parsed.updated_at
            foreach ($prop in $parsed.files.PSObject.Properties) {
                $val = $prop.Value
                $normKey = ([string]$prop.Name).Replace("\", "/")
                $reg.files[$normKey] = @{
                    status           = if ($val.status) { [string]$val.status } else { "pending" }
                    last_audited_at  = $val.last_audited_at
                    file_hash        = if ($val.file_hash) { [string]$val.file_hash } else { "" }
                    model            = if ($val.model) { [string]$val.model } else { "" }
                    result           = if ($val.result) { [string]$val.result } else { "" }
                    note             = if ($val.note) { [string]$val.note } else { "" }
                    force_next_audit = [bool]$val.force_next_audit
                }
            }
        }
    } catch { }
    return $reg
}

function Save-AuditRegistry([hashtable]$Registry) {
    try {
        $payload = [ordered]@{
            updated_at = (Get-Date).ToString("o")
            files      = $Registry.files
        }
        $json = $payload | ConvertTo-Json -Depth 5
        $tmpPath = "$AuditRegistryFile.tmp"
        Set-Content -Path $tmpPath -Value $json -Encoding UTF8
        Move-Item -LiteralPath $tmpPath -Destination $AuditRegistryFile -Force
    } catch {
        Write-Log "[DENETIM_KAYIT_UYARI] audit-registry.json kaydedilemedi: $($_.Exception.Message)"
    }
}

function Get-RelativeAuditPath([string]$FullPath) {
    try {
        $rootFull = [System.IO.Path]::GetFullPath($RootDir).TrimEnd('\', '/')
        $fileFull = [System.IO.Path]::GetFullPath($FullPath)
        if ($fileFull.StartsWith($rootFull, [System.StringComparison]::OrdinalIgnoreCase)) {
            return $fileFull.Substring($rootFull.Length).TrimStart('\', '/').Replace('\', '/')
        }
    } catch { }
    return $FullPath.Replace('\', '/')
}

function Resolve-NormalizedTargetFiles([string[]]$RawTargets) {
    $resolved = @()
    if (-not $RawTargets -or $RawTargets.Count -eq 0) { return $resolved }
    $expanded = @()
    foreach ($entry in $RawTargets) {
        if ([string]::IsNullOrWhiteSpace($entry)) { continue }
        $trimmed = $entry.Trim()
        if ($trimmed.StartsWith("@")) {
            $manifestPath = $trimmed.Substring(1).Trim()
            if (Test-Path -LiteralPath $manifestPath -PathType Leaf) {
                try {
                    $parsedJson = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
                    if ($parsedJson -is [System.Collections.IEnumerable] -and -not ($parsedJson -is [string])) {
                        foreach ($mi in $parsedJson) {
                            if (-not [string]::IsNullOrWhiteSpace([string]$mi)) { $expanded += [string]$mi }
                        }
                    } elseif (-not [string]::IsNullOrWhiteSpace([string]$parsedJson)) {
                        $expanded += [string]$parsedJson
                    }
                } catch { }
            }
            continue
        }
        foreach ($part in ($trimmed -split ';')) {
            if (-not [string]::IsNullOrWhiteSpace($part)) { $expanded += $part.Trim() }
        }
    }
    foreach ($p in $expanded) {
        $cand = if ([System.IO.Path]::IsPathRooted($p)) { $p } else { Join-Path $RootDir $p }
        if (Test-Path -LiteralPath $cand -PathType Leaf) {
            $full = (Get-Item -LiteralPath $cand).FullName
            if ($resolved -notcontains $full) { $resolved += $full }
        }
    }
    return $resolved
}

function Get-AuditRegistryTargets([hashtable]$Registry) {
    $forced   = @()
    $pending  = @()
    $modified = @()

    # Case-insensitive lookup of registry keys
    $ciMap = @{}
    foreach ($k in $Registry.files.Keys) {
        $ciMap[$k.ToLowerInvariant()] = $k
    }

    foreach ($c in $Courses) {
        foreach ($sub in @("01_Konu_Anlatimlari", "02_Odev_Cozumleri", "03_LaTeX_Kaynaklari", "04_Projeler", "Projeler")) {
            $dir = Join-Path $RootDir "$c\$sub"
            if (-not (Test-Path -LiteralPath $dir)) { continue }
            $files = Get-ChildItem -Recurse -File -Path $dir | Where-Object {
                ($_.Extension -in @(".md", ".tex")) -and (-not (Test-IsExamPackFile $_))
            }
            foreach ($f in $files) {
                $rel = Get-RelativeAuditPath $f.FullName
                $lk  = $rel.ToLowerInvariant()
                $curHash = Get-FileSha256 $f.FullName
                if ($ciMap.ContainsKey($lk)) {
                    $entry = $Registry.files[$ciMap[$lk]]
                    if ($entry.force_next_audit) {
                        $forced += $f.FullName
                        continue
                    }
                    if (-not $entry.last_audited_at -or $entry.status -eq "pending") {
                        $pending += $f.FullName
                    } elseif ($entry.file_hash -and $curHash -and ($entry.file_hash -ne $curHash)) {
                        $entry.status = "modified_needs_reaudit"
                        $modified += $f.FullName
                    } elseif ($entry.status -eq "modified_needs_reaudit") {
                        $modified += $f.FullName
                    }
                } else {
                    $pending += $f.FullName
                }
            }
        }
    }
    return @{
        Forced   = @($forced | Sort-Object -Unique)
        Pending  = @($pending | Sort-Object -Unique)
        Modified = @($modified | Sort-Object -Unique)
    }
}

function Update-AuditRegistryAfterRun([hashtable]$Registry, [string[]]$AuditedPaths, [string]$ModelName, [string]$ResultStatus) {
    if (-not $AuditedPaths -or $AuditedPaths.Count -eq 0) { return }
    $nowIso = (Get-Date).ToString("o")
    $ciMap = @{}
    foreach ($k in @($Registry.files.Keys)) {
        $ciMap[$k.ToLowerInvariant()] = $k
    }
    foreach ($fp in $AuditedPaths) {
        if (-not (Test-Path -LiteralPath $fp -PathType Leaf)) { continue }
        $rel = Get-RelativeAuditPath $fp
        $lk  = $rel.ToLowerInvariant()
        if ($ciMap.ContainsKey($lk) -and ($ciMap[$lk] -ne $rel)) {
            $Registry.files.Remove($ciMap[$lk])
        }
        $Registry.files[$rel] = @{
            status           = "audited"
            last_audited_at  = $nowIso
            file_hash        = (Get-FileSha256 $fp)
            model            = $ModelName
            result           = $ResultStatus
            note             = ""
            force_next_audit = $false
        }
    }
    Save-AuditRegistry $Registry
}

function Run-DailyAudit {
    $cutoff = (Get-Date).AddHours(-24)
    $dateTag = Get-Date -Format "yyyy-MM-dd"
    $reportPath = Join-Path $ScriptDir "denetim-raporu-$dateTag.md"

    $auditRegistry = Load-AuditRegistry
    $explicitTargets = Resolve-NormalizedTargetFiles $TargetFiles
    $isTargetedRun = ($explicitTargets.Count -gt 0)

    $recentFiles = @()
    $mechIssues  = @()

    Write-Stage 2 5 25 "Mekanik Ön Tarama" "$($Courses.Count) ders klasörü denetim defteri, son 24 saat ve LaTeX/MD kuralları için taranıyor..."

    foreach ($c in $Courses) {
        foreach ($sub in @("01_Konu_Anlatimlari", "02_Odev_Cozumleri", "03_LaTeX_Kaynaklari")) {
            $dir = Join-Path $RootDir "$c\$sub"
            if (-not (Test-Path -LiteralPath $dir)) { continue }

            $leftovers = Get-ChildItem -Recurse -File -Path $dir | Where-Object {
                ($_.Extension -in @(".aux", ".log", ".out", ".toc")) -and
                ($_.FullName -notmatch "[\\/]Sinav_Paketleri([\\/]|$)")
            }
            foreach ($lo in $leftovers) {
                $mechIssues += "ARTIK_GECICI_DOSYA: $($lo.FullName)"
            }

            $files = Get-ChildItem -Recurse -File -Path $dir | Where-Object {
                ($_.LastWriteTime -ge $cutoff) -and
                ($_.Extension -in @(".md", ".tex", ".pdf", ".xlsx", ".xlsm", ".m")) -and
                (-not (Test-IsExamPackFile $_))
            }
            foreach ($f in $files) {
                $recentFiles += $f.FullName
                if ($f.Extension -eq ".md") {
                    $raw = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8
                    if ($raw -notmatch "<!--\s*(TAMAMLANDI|PLAN_TAMAMLANDI|EXCEL_TAMAMLANDI)\s*-->") {
                        $mechIssues += "EKSIK_ETIKET (.md sonunda TAMAMLANDI yok): $($f.FullName)"
                    }
                    if (($sub -eq "01_Konu_Anlatimlari") -and ($raw -notmatch "(Ana Ba[sş]l[iı]k Haritas[iı]|Ba[sş]l[iı]k Haritas[iı])")) {
                        $mechIssues += "EKSIK_BASLIK_HARITASI: $($f.FullName)"
                    }
                    if (($sub -eq "01_Konu_Anlatimlari") -and (($raw -notmatch "Konunun [OÖ]z[uü]") -or ($raw -notmatch "Form[uü]ller ve Modeller") -or ($raw -notmatch "Fiziksel Sezgi"))) {
                        $mechIssues += "EKSIK_KONU_SABLONU (1. Konunun Ozu -> 2. Kavramlar ve Terimler -> 3. Detayli Anlatim -> 4. Formuller ve Modeller + Degiskenler/Fiziksel Sezgi eksik): $($f.FullName)"
                    }
                } elseif ($f.Extension -eq ".tex") {
                    $raw = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8
                    $isTwoColReport = ($raw -match "twocolumn")
                    $reqList = if ($isTwoColReport) {
                        @("inputenc", "fontenc", "babel", "lmodern", "amsmath", "booktabs", "geometry", "hyperref", "\\sffamily", "fancyhdr")
                    } elseif ($sub -eq "03_LaTeX_Kaynaklari" -and ($raw -match "Matlab-editor|lstlisting")) {
                        @("inputenc", "fontenc", "babel", "lmodern", "amsmath", "booktabs", "geometry", "hyperref", "sfdefault", "\\sffamily", "\\tableofcontents", "pagestyle\{empty\}", "matlab-prettifier", "upquote")
                    } else {
                        @("inputenc", "fontenc", "babel", "lmodern", "amsmath", "booktabs", "geometry", "hyperref", "\\sffamily", "\\tableofcontents")
                    }
                    foreach ($req in $reqList) {
                        if ($raw -notmatch $req) {
                            $mechIssues += "EKSIK_LATEX_KURALI ($req): $($f.FullName)"
                        }
                    }
                    if ($raw -match "\\section\*?\{[^}]*Ba[sş]l[iı]k Haritas[iı]") {
                        $mechIssues += "FAZLA_BASLIK_HARITASI (.tex icinde yalnizca \tableofcontents olmali): $($f.FullName)"
                    }
                    if (($raw -match "\([ŞS]ekil\s+\d+[^)]*g[oö]sterir") -and ($raw -notmatch "\\begin\{tikzpicture\}")) {
                        $mechIssues += "EKSIK_TIKZ_DIYAGRAMI (Sekil metni yerine gercek TikZ cizilmeli): $($f.FullName)"
                    }
                    if (-not (Has-CompletedPdf $c $f.BaseName)) {
                        $mechIssues += "EKSIK_PDF: $($f.BaseName).pdf"
                    }
                }
            }
        }
    }

    $summaryDir = Join-Path $RootDir $SummaryFolderName
    if (-not (Test-Path -LiteralPath $summaryDir)) { New-Item -ItemType Directory -Path $summaryDir -Force | Out-Null }
    $summaryPdf = Join-Path $summaryDir "Gunluk_Ozet_$dateTag.pdf"
    $summaryTex = Join-Path $ScriptDir "Gunluk_Ozet_$dateTag.tex"
    $dataDump   = Join-Path $ScriptDir "gunluk-veri-$dateTag.txt"

    $log24h = @()
    if (Test-Path -LiteralPath $LogFile) {
        $yesterdayStr = (Get-Date).AddDays(-1).ToString("yyyy-MM-dd")
        $todayStr     = (Get-Date).ToString("yyyy-MM-dd")
        $log24h = Get-Content -LiteralPath $LogFile -Encoding UTF8 | Where-Object { $_ -match "^\[($yesterdayStr|$todayStr)\s" }
    }

    $dumpLines = @(
        "=== GUNLUK VERI ($dateTag) ===",
        "--- SON 24 SAATTE OLUSTURULAN / GUNCELLENEN DOSYALAR ---"
    )
    if ($recentFiles.Count -gt 0) { $dumpLines += ($recentFiles | Sort-Object -Unique) } else { $dumpLines += "(Yok)" }
    $dumpLines += "--- MEKANIK ON TARAMA BULGULARI ---"
    if ($mechIssues.Count -gt 0) { $dumpLines += $mechIssues } else { $dumpLines += "(Mekanik sorun yok)" }
    $dumpLines += "--- SON 24 SAAT IZLEYICI LOGU ---"
    if ($log24h.Count -gt 0) { $dumpLines += $log24h } else { $dumpLines += "(Log kaydi yok)" }
    Set-Content -Path $dataDump -Value $dumpLines -Encoding UTF8

    $neonDiagramStateFile = Join-Path $ScriptDir "neon-diyagram-denetim.json"
    $diagramState = @{}
    if (Test-Path -LiteralPath $neonDiagramStateFile) {
        try {
            $parsed = Get-Content -LiteralPath $neonDiagramStateFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($parsed) {
                $parsed.PSObject.Properties | ForEach-Object { $diagramState[$_.Name] = [string]$_.Value }
            }
        } catch { $diagramState = @{} }
    }

    $unauditedDiagramFiles = @()
    $diagramScanFiles = @()
    foreach ($c in $Courses) {
        $texDir = Join-Path $RootDir "$c\03_LaTeX_Kaynaklari\TeX"
        if (Test-Path -LiteralPath $texDir) {
            $texFiles = Get-ChildItem -File -Path $texDir -Filter "*.tex" | Where-Object { -not (Test-IsExamPackFile $_) }
            foreach ($tf in $texFiles) {
                $rawTex = Get-Content -LiteralPath $tf.FullName -Raw -Encoding UTF8
                if ($rawTex -match "(\\begin\{tikzpicture\}|\\begin\{axis\}|\[D[Iİ]YAGRAM:|\[DIYAGRAM:)") {
                    $diagramScanFiles += $tf
                    $stamp = $tf.LastWriteTimeUtc.ToString("o")
                    if ((-not $diagramState.ContainsKey($tf.FullName)) -or ($diagramState[$tf.FullName] -ne $stamp)) {
                        $unauditedDiagramFiles += $tf.FullName
                    }
                }
            }
        }
    }

    Write-Log "[DENETIM_TARAMA_OZETI] Son 24s dosya: $($recentFiles.Count) | Mekanik sorun: $($mechIssues.Count) | Denetlenmemis diyagram: $($unauditedDiagramFiles.Count)"

    Write-Stage 3 5 45 "Proje Raporu Denetimi" "Profil rapor denetim kancası kontrol ediliyor..."

    # Profile-specific project report audit hook (Section A)
    $reportAuditTargets = @()
    $projReportAuditPath = ""
    if (Get-Command Invoke-ProfileReportAudit -ErrorAction SilentlyContinue) {
        try {
            $repRes = Invoke-ProfileReportAudit -Config $Cfg -RecentFiles $recentFiles -DateTag $dateTag -ScriptDir $ScriptDir
            if ($repRes) {
                if ($repRes.AuditTargets) { $reportAuditTargets = @($repRes.AuditTargets) }
                if ($repRes.AuditReportPath) { $projReportAuditPath = [string]$repRes.AuditReportPath }
            }
        } catch {
            Write-Log "[HOOK_UYARI] Invoke-ProfileReportAudit hatasi: $($_.Exception.Message)"
        }
    }
    if ($reportAuditTargets.Count -eq 0) {
        Write-Log "[DENETIM_RAPOR] Son 24 saatte yeni proje raporu hedefi yok, atlandi."
    }

    $nonReportRecentFiles = @($recentFiles | Where-Object { $reportAuditTargets -notcontains $_ })
    $unauditedDiagramFiles = @($unauditedDiagramFiles | Where-Object { $reportAuditTargets -notcontains $_ })

    # Priority order from audit-registry.json:
    # 1) Explicit -TargetFiles (if passed via dashboard/CLI)
    # 2) Manually selected force_next_audit: true
    # 3) Never audited (pending)
    # 4) Modified since last audit (modified_needs_reaudit)
    $regTargets = Get-AuditRegistryTargets $auditRegistry
    $orderedRegistryTargets = @()
    if ($isTargetedRun) {
        $orderedRegistryTargets = @($explicitTargets)
        Write-Log "[DENETIM_HEDEFLI] Kullanici secimli anlik denetim: $($explicitTargets.Count) dosya."
    } else {
        foreach ($grp in @($regTargets.Forced, $regTargets.Pending, $regTargets.Modified)) {
            foreach ($p in $grp) {
                if ($orderedRegistryTargets -notcontains $p) { $orderedRegistryTargets += $p }
            }
        }
        Write-Log "[DENETIM_DEFTERI] Secili(force): $($regTargets.Forced.Count) | Bekleyen(pending): $($regTargets.Pending.Count) | Degisen(modified): $($regTargets.Modified.Count)"
    }

    if (-not $isTargetedRun -and -not (Test-PauseRequested)) {
        Write-Log "[GECE_TERMINOLOJI] Denetlenmemis dosyalar icin otomatik terminoloji denetimi baslatiliyor..."
        [void](Run-TerminologyAudit -OnlyUnaudited $true)
        [void](Run-TerminologySecondOpinion)
        [void](Run-MechanicalAuditVerification)
    }

    if ((-not $isTargetedRun) -and ($recentFiles.Count -eq 0) -and ($mechIssues.Count -eq 0) -and ($unauditedDiagramFiles.Count -eq 0) -and ($reportAuditTargets.Count -eq 0) -and ($orderedRegistryTargets.Count -eq 0)) {
        if (Test-PauseRequested) { return }
        Write-Log "Son 24 saatte yeni dosya, mekanik sorun ve denetlenmemis diyagram/rapor dosyasi bulunamadi, gece denetimi atlandi; yalnizca ozet PDF uretilecek."
        Write-Stage 5 5 85 "Günlük Özet PDF Üretimi" "Son 24 saatte sorun yok; kısa Günlük Özet PDF derleniyor ($dateTag)..."
        $quietPrompt = "Son 24 saatte ($dateTag) yeni dokuman uretilmedi. '$SkillLatexPath' kurallarina uygun (\usepackage{lmodern}, \usepackage{hyperref}, \begin{document} sonrasi \sffamily) kisa bir Gunluk Ozet .tex dosyasini $summaryTex yoluna yaz, $ScriptDir icinde pdflatex ile 2 kez derleyip PDF olustur, olusan PDF'i '$summaryPdf' yoluna tasi ve $ScriptDir icindeki gecici .aux/.log/.out/.toc/.tex dosyalarini sil."
        $sumOk = Invoke-HydrogenStandardAgy $quietPrompt "Gunluk Ozet PDF ($dateTag)" 20
        if ($sumOk -and (Test-Path -LiteralPath $summaryPdf)) {
            $script:LiveSummary = "Gece denetimi tamamlandı: sorun bulunmadı, $summaryPdf üretildi."
            Write-Log "[GUNLUK_OZET_HAZIR] $summaryPdf"
        } else {
            $script:LiveSummary = "Gece denetimi taraması bitti ancak Günlük Özet PDF üretilemedi (model/kota hatası)."
            Write-Log "[GUNLUK_OZET_HATA] Gunluk Ozet PDF uretilemedi ($summaryPdf)."
        }
        return
    }

    # Section B: Topic notes, homework & diagrams audit
    if ($isTargetedRun) {
        $allAuditTargets = @($explicitTargets)
    } else {
        $combinedTargets = @()
        foreach ($item in ($orderedRegistryTargets + $nonReportRecentFiles + $unauditedDiagramFiles)) {
            if ($item -and ($combinedTargets -notcontains $item)) { $combinedTargets += $item }
        }
        # Cap automatic backlog per night run to keep prompts bounded while always including all forced files
        $maxAutoTargets = [Math]::Max(20, $regTargets.Forced.Count + $nonReportRecentFiles.Count)
        if ($combinedTargets.Count -gt $maxAutoTargets) {
            $allAuditTargets = @($combinedTargets | Select-Object -First $maxAutoTargets)
        } else {
            $allAuditTargets = @($combinedTargets)
        }
    }
    $auditOk = $false
    $needsRevision = $false

    if (($allAuditTargets.Count -gt 0) -or ($mechIssues.Count -gt 0)) {
        if (Test-PauseRequested) { return }
        Write-Stage 4 5 65 "Konu/Ödev & Diyagram Denetimi" "$($allAuditTargets.Count) dosya ve $($mechIssues.Count) mekanik bulgu inceleniyor..."
        $recentText = if ($allAuditTargets.Count -gt 0) { ($allAuditTargets -join "`n- ") } else { "(Yok)" }
        $diagText   = if ($unauditedDiagramFiles.Count -gt 0) { ($unauditedDiagramFiles -join "`n- ") } else { "(Yeni veya guncellenmis denetlenmemis diyagram dosyasi yok)" }
        $mechText   = if ($mechIssues.Count -gt 0) { ($mechIssues -join "`n- ") } else { "Mekanik on taramada sorun tespit edilmedi (diyagram/graf ve icerik denetimi yapilacak)." }

        $auditPrompt = @"
Son 24 saatte olusturulan/guncellenen konu anlatimi ve odev dosyalarini VE mekanik sorun olmasa dahi diyagram/graf iceren dosyalari ilgili becerilere ('$SkillSummaryPath', '$SkillSolverPath', '$SkillLatexPath') gore DENETLE.

PowerShell Mekanik On Tarama Bulgulari:
- $mechText

Oncelikli Diyagram / Graf Kontrol Listesi (TikZ / PGFPlots):
- $diagText

Denetim Kapsamindaki Konu ve Odev Dosyalari:
- $recentText

Gorevin (ONCELIK SIRASIYLA):
1. [1. ONCELIK — DIYAGRAMLAR VE GRAF KONTROLLERI]: Yukaridaki dosyalardaki tum TikZ/PGFPlots cizimlerini, blok/sistem semalari ve [DIYAGRAM:...] aciklamalarini incele:
   - Cizimler fiziksel ve matematiksel olarak dogru mu? Dugum numaralari, ok yonleri ve eleman etiketleri metin/denklemlerle uyusuyor mu?
   - Graflar islevsel ve okunabilir mi? Ust uste binen yazilar, kopuk oklar, sayfa disina tasma (\resizebox eksigi) veya bozuk semalar var mi?
   - Metinde sekil/grafik anlatilip TikZ/PGFPlots cizimi eksik birakilan yer var mi?
2. [2. ONCELIK — ICERIK VE BECERI KURALLARI]:
   - summary-notes: Her bolumde 4 katmanli yapi ('1. Konunun Ozu' -> '2. Kavramlar ve Terimler' -> '3. Detayli Anlatim' -> '4. Formuller ve Modeller') var mi? Formullerin altinda 'Degiskenler' (birimleriyle) ve 'Fiziksel Sezgi' yazilmis mi?
   - problem-solver: Cozumler parca parca bolunmeden soru soru butunluklu mu, AI izi (meta kutular, dosya adi kaynak listesi, yapay otomasyon/yorum satirlari) yok mu?
   - latex-formatter: hyperref/lmodern/\renewcommand{\familydefault}{\sfdefault}/\sffamily/\tableofcontents eksigi, fazladan 'Ana Baslik Haritasi' tekrari, eksik TAMAMLANDI etiketi, eksik PDF veya artan gecici dosya var mi?
3. Bulgularini $reportPath dosyasina iki net bolum halinde yaz:
   - ## Kontrolden Sorunsuz Gecen Dosyalar (her dosya adi + neden gectigi)
   - ## Revize Gerektiren Dosyalar (sorunlu dosya yoksa 'Yok' yaz; varsa her dosya icin tam dosya yolu + yapilacak duzeltmeyi net yaz + "Onerilen model:" satiri: konu anlatimi/odev/LaTeX/diyagram icin agy (Neon veya Hydrogen), proje klasoru (04_Proje) dosyalari icin Claude Opus)
4. Eger hicbir sorun yoksa raporun en sonuna <!-- SORUN_YOK --> ekle; duzeltme gereken maddeler varsa raporun en sonuna <!-- DENETIM_TAMAMLANDI --> ekle. Bu asamada dosyalari duzeltme, sadece denetim raporunu olustur.
"@

        $auditOk = Invoke-AuditBrainAgy $auditPrompt "Gece Konu/Odev Denetimi ($dateTag)"
        if (-not $auditOk) {
            Write-Log "[DENETIM_HATA] Konu/odev on denetim basarisiz oldu ($dateTag)."
        }

        if (Test-Path -LiteralPath $reportPath) {
            $repRaw = Get-Content -LiteralPath $reportPath -Raw -Encoding UTF8
            if (($repRaw -notmatch "<!--\s*SORUN_YOK\s*-->") -and ($repRaw -notmatch "<!--\s*REVIZYON_TAMAMLANDI\s*-->")) {
                $needsRevision = $true
            }
        }
    } else {
        $auditOk = $true
    }

    if (Test-Path -LiteralPath $AuditRetryFile) {
        try {
            $retryItems = @(Get-Content -LiteralPath $AuditRetryFile -Raw -Encoding UTF8 | ConvertFrom-Json)
            $remainingRetry = @()
            foreach ($ri in $retryItems) {
                if ($ri.ReportPath -match "^(PROJE|RAPOR|CARBON_RAPOR_DENETIM|ODEV|ODEV_VEYA_PROJE):\s*(.+)$") {
                    $kind  = $matches[1]
                    $hedef = $matches[2].Trim()
                    $rpPrompt = if ($NightReportOnly) {
                        "Daha once son yedek model ile cozulen/uretilen '$hedef' ciktisini ilgili dersin 02_Odev_Cozumleri ve 03_LaTeX_Kaynaklari klasorlerinde bul, tum hesaplamalari/formulleri/rapor mizanpajini/sonuclari dogrula. DOSYALARI DEGISTIRME: bulgulari (dosya, sorun, onerilen model) $reportPath dosyasinin sonuna 'Tekrar Dogrulama Bulgulari' basligiyla ekle."
                    } else {
                        "Daha once son yedek model ile cozulen/uretilen '$hedef' ciktisini ilgili dersin 02_Odev_Cozumleri ve 03_LaTeX_Kaynaklari klasorlerinde bul, tum hesaplamalari/formulleri/rapor mizanpajini/sonuclari dogrula, hata varsa duzelt ve PDF'i guncelle."
                    }
                    $doneRetry = if ($kind -in @("PROJE", "RAPOR", "CARBON_RAPOR_DENETIM")) {
                        Invoke-ReportAuditCarbonAgy $rpPrompt "Tekrar Dogrulama ($kind - $($ri.AddedAt))"
                    } else {
                        Invoke-HomeworkBrainAgy $rpPrompt "Tekrar Dogrulama ($kind - $($ri.AddedAt))"
                    }
                    if (-not $doneRetry) { $remainingRetry += $ri }
                } elseif (Test-Path -LiteralPath $ri.ReportPath) {
                    $rpPrompt = if ($NightReportOnly) {
                        "Onceki gece denetim raporu ($($ri.ReportPath)) kapsamindaki tum .md ve .tex dosyalarini — OZELLIKLE DIYAGRAM VE GRAFLARI — tekrar denetle. DOSYALARI DEGISTIRME: bulgulari (dosya, sorun, onerilen model) $reportPath sonuna ekle ve rapor sonuna <!-- TEKRAR_DENETIM_TAMAM --> ekle."
                    } else {
                        "Onceki gece denetim raporu ($($ri.ReportPath)) kapsamindaki tum .md ve .tex dosyalarini — OZELLIKLE DIYAGRAM VE GRAFLARI — tekrar denetle, eksik/hata varsa duzelt ve rapor sonuna <!-- TEKRAR_DENETIM_TAMAM --> ekle."
                    }
                    if (-not (Invoke-AuditBrainAgy $rpPrompt "Tekrar Denetim ($($ri.AddedAt))")) {
                        $remainingRetry += $ri
                    }
                }
            }
            if ($remainingRetry.Count -eq 0) {
                Remove-Item -LiteralPath $AuditRetryFile -Force -ErrorAction SilentlyContinue
            } else {
                $remainingRetry | ConvertTo-Json -Depth 3 | Set-Content -Path $AuditRetryFile -Encoding UTF8
            }
        } catch { }
    }

    $fixApplied = $false
    if ($needsRevision -and $NightReportOnly) {
        Write-Log "[DENETIM_RAPOR_MODU] Duzeltme yapilmadi; revize maddeleri rapora yazildi, devir kullanicida: $reportPath"
    }
    if ($needsRevision -and (-not $NightReportOnly) -and (-not (Test-PauseRequested))) {
        $fixPrompt = "Denetim raporu hazir: $reportPath. Rapordaki 'Revize Gerektiren Dosyalar' altindaki tum maddeleri ilgili .md ve .tex dosyalarinda yuksek kaliteyle duzelt. 1. ONCELIK: Bozuk, yanlis yonlu, dugum/etiket hatali, ust uste binen veya islevsiz TikZ/PGFPlots diyagramlarini ve graflarini duzgun ve fiziksel olarak dogru ciz; ardindan eksik icerik ve formulleri tamamla. Duzeltmeler bitince raporun sonuna <!-- DUZELTME_UYGULANDI --> ekle. PDF derlemesini bir sonraki adim yapacak."
        $fixApplied = Invoke-AuditBrainAgy $fixPrompt "Gece Cerrahi Duzeltme ($dateTag)" $reportPath
    }

    if (Test-PauseRequested) { return }

    $compileStepText = if ($needsRevision -and $NightReportOnly) {
        "1. Gece denetimi RAPOR MODUNDA: hicbir .md/.tex/.py dosyasini degistirme veya yeniden derleme; $reportPath icindeki 'Revize Gerektiren Dosyalar' maddelerini (onerilen modelleriyle) gunluk ozete aynen tasi ve dogrudan 2. adima gec."
    } elseif ($needsRevision -and $fixApplied) {
        "1. ONCE $reportPath icinde duzeltilen tum .tex dosyalarini '$SkillLatexPath' kurallarina gore pdflatex ile 2 kez derleyip guncel .pdf uret, gecici dosyalari (.aux, .log, .out, .toc) sil ve raporun sonuna <!-- REVIZYON_TAMAMLANDI --> ekle."
    } elseif ($needsRevision) {
        "1. Duzeltme adimi basarisiz oldugu icin <!-- REVIZYON_TAMAMLANDI --> EKLEME; yalnizca mevcut durumla 2. adima gec."
    } else {
        "1. Denetim raporunda revize gereken dosya bulunmadi; dogrudan 2. adima gec."
    }

    $coursesText = $Courses -join ", "
    $projAuditHint = if ($projReportAuditPath) { " ve $projReportAuditPath (proje raporu denetimi, varsa)" } else { "" }
    $summaryPrompt = @"
$compileStepText

2. ARDINDAN gunluk ozet PDF raporunu olustur:
   - Veri kaynaklari: $dataDump (ders bazli olusturulan dosyalar ve 24 saatlik izleyici.log kayitlari), $reportPath (gece sonu konu/odev/diyagram denetimi, varsa)$projAuditHint.
   - '$SkillLatexPath' kurallarina tam uyumlu (\usepackage[utf8]{inputenc}, \usepackage[T1]{fontenc}, \usepackage[turkish]{babel}, \usepackage{lmodern}, \usepackage{booktabs}, \usepackage{geometry}, \usepackage{hyperref}, \begin{document} sonrasi \sffamily, \tableofcontents) kapsamli bir LaTeX belgesini $summaryTex yoluna yaz.
   - Raporda su bolumler mutlaka olsun:
     a) Gunluk Genel Ozet (Tarih: $dateTag, toplam islenen dosya sayisi, kullanilan modeller, islem sureleri)
     b) Ders Bazli Yapilan Islemler ve Olusturulan Dosyalar ($coursesText ayri ayri)
     c) Gece Sonu Denetim ve Revizyon Sonuclari (rapor modunda: "Devredilecek Duzeltmeler" tablosu — dosya, sorun, onerilen model)
   - $ScriptDir icinde pdflatex ile art arda 2 kez derle, olusan PDF dosyasini '$summaryPdf' yoluna tasi ve $ScriptDir icindeki gecici .aux, .log, .out, .toc ve .tex dosyalarini temizle.
"@

    Write-Stage 5 5 85 "Günlük Özet PDF Derleme" "Denetim sonuçları ve Günlük Özet PDF ($dateTag) derleniyor..."
    $sumOk = Invoke-HydrogenStandardAgy $summaryPrompt "Gece PDF Derleme + Gunluk Ozet ($dateTag)" 25

    if ($auditOk -and ((-not $needsRevision) -or $fixApplied -or $NightReportOnly)) {
        $auditModelUsed = if ($Cfg.Models.AuditPrimary) { [string]$Cfg.Models.AuditPrimary } else { "gemini-4-neon-medium" }
        $auditResTag = if ($needsRevision -and $fixApplied) { "fixed" } elseif ($needsRevision) { "reported" } else { "passed" }
        Update-AuditRegistryAfterRun -Registry $auditRegistry -AuditedPaths $allAuditTargets -ModelName $auditModelUsed -ResultStatus $auditResTag
        foreach ($tf in $diagramScanFiles) {
            if (Test-Path -LiteralPath $tf.FullName) {
                $diagramState[$tf.FullName] = (Get-Item -LiteralPath $tf.FullName).LastWriteTimeUtc.ToString("o")
            }
        }
        $diagramState | ConvertTo-Json -Depth 3 | Set-Content -Path $neonDiagramStateFile -Encoding UTF8
    }
    if ($sumOk -and (Test-Path -LiteralPath $summaryPdf)) {
        $script:LiveSummary = "Gece denetimi tamamlandı ($($allAuditTargets.Count) hedef, $($mechIssues.Count) bulgu): $summaryPdf üretildi."
        Write-Log "[GUNLUK_OZET_HAZIR] $summaryPdf"
    } else {
        $script:LiveSummary = "Gece denetimi tamamlandı ($($allAuditTargets.Count) hedef, $($mechIssues.Count) bulgu) ancak Günlük Özet PDF üretilemedi."
        Write-Log "[GUNLUK_OZET_HATA] Gunluk Ozet PDF uretilemedi ($summaryPdf)."
    }
}

function Get-PriorityQueue {
    if (-not (Test-Path -LiteralPath $QueueFile)) { return @() }
    try {
        $raw = Get-Content -LiteralPath $QueueFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return @() }
        $parsed = $raw | ConvertFrom-Json
        if ($null -eq $parsed) { return @() }
        return @($parsed)
    } catch {
        return @()
    }
}

function Save-PriorityQueue([array]$Items) {
    if ($Items.Count -eq 0) {
        Set-Content -Path $QueueFile -Value "[]" -Encoding UTF8
    } else {
        $json = ConvertTo-Json -InputObject @($Items) -Depth 3
        Set-Content -Path $QueueFile -Value $json -Encoding UTF8
    }
}

function Get-QueueSettings {
    $res = [PSCustomObject]@{
        Pinned         = @()
        Deferred       = @()
        Removed        = @()
        UrgentTelegram = @()
    }
    if (-not (Test-Path -LiteralPath $QueueSettingsFile)) { return $res }
    try {
        $raw = Get-Content -LiteralPath $QueueSettingsFile -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $res }
        $parsed = $raw | ConvertFrom-Json
        if ($parsed.pinned)          { $res.Pinned         = @($parsed.pinned | ForEach-Object { [string]$_ }) }
        if ($parsed.deferred)        { $res.Deferred       = @($parsed.deferred | ForEach-Object { [string]$_ }) }
        if ($parsed.removed)         { $res.Removed        = @($parsed.removed | ForEach-Object { [string]$_ }) }
        if ($parsed.urgent_telegram) { $res.UrgentTelegram = @($parsed.urgent_telegram | ForEach-Object { [string]$_ }) }
    } catch { }
    return $res
}

function Update-PriorityQueue([int]$Minutes) {
    $cutoff = (Get-Date).AddMinutes(-$Minutes)
    $existing = @(Get-PriorityQueue)
    $prevNewMap = @{}
    foreach ($e in $existing) {
        if ($e.IsNew -eq $true) {
            $prevNewMap["$($e.Course)|$($e.FileName)"] = $true
        }
    }

    $qSettings = Get-QueueSettings
    $urgentCourses = Get-UrgentDeadlineCourses
    $preservedStatuses = [ordered]@{}
    foreach ($k in $script:FileStatusMap.Keys) {
        $st = $script:FileStatusMap[$k].status
        if ($st -in @("SyncPending", "Skipped")) {
            $preservedStatuses[$k] = $script:FileStatusMap[$k]
        }
    }
    $script:FileStatusMap = $preservedStatuses

    $queueList = @()
    foreach ($c in $Courses) {
        $cRoot = Join-Path $RootDir $c
        $cHam  = Join-Path $cRoot "00_Ham_Materyaller"
        $candidates = @()
        if (Test-Path -LiteralPath $cRoot) {
            $candidates += Get-ChildItem -File -Path $cRoot | Where-Object { $AllowedExts -contains $_.Extension.ToLower() }
        }
        if (Test-Path -LiteralPath $cHam) {
            $candidates += Get-ChildItem -Recurse -File -Path $cHam | Where-Object {
                ($AllowedExts -contains $_.Extension.ToLower()) -and
                ($_.FullName -notmatch "_Arsiv_Zipleri") -and
                ($_.FullName -notlike "$cHam\Islenenler\*")
            }
        }
        foreach ($f in $candidates) {
            if (Is-RawFileProcessed $c $f) { continue }
            $key = "$c|$($f.Name)"
            if ($qSettings.Removed -contains $key) {
                Set-FileStatusEntry $c $f "Skipped" "Removed via kuyruk-ayarlar.json"
                continue
            }
            if (-not (Assert-SyncStableOrRecord $c $f)) {
                continue
            }

            $isPinned   = ($qSettings.Pinned -contains $key)
            $isDeferred = ($qSettings.Deferred -contains $key)
            $isUrgentTg = ($qSettings.UrgentTelegram -contains $key)
            $isUrgentDl = $urgentCourses.ContainsKey($c)
            $isUrgent   = $isPinned -or $isUrgentTg -or $isUrgentDl
            $isFresh    = ($f.CreationTime -ge $cutoff) -or ($f.LastWriteTime -ge $cutoff) -or $prevNewMap.ContainsKey($key)
            $isOdev     = (-not (Test-IsTopicFile $f))
            $tier = if ($isFresh -and (-not $isOdev)) { "1_Yeni_Konu" }
                    elseif ($isFresh -and $isOdev)    { "2_Yeni_Odev" }
                    elseif (-not $isOdev)             { "3_Eski_Konu" }
                    else                              { "4_Eski_Odev" }
            $lane = if ($isUrgent -or ($isFresh -and (-not $isOdev)) -or ($f.BaseName -match "(?i)(formula|sheet|ozet|summary|cheatsheet)")) {
                "FastLane"
            } else {
                "HeavyLane"
            }

            $queueList += [PSCustomObject]@{
                Tier       = $tier
                Lane       = $lane
                Course     = $c
                IsNew      = [bool]$isFresh
                IsUrgent   = [bool]$isUrgent
                IsPinned   = [bool]$isPinned
                IsDeferred = [bool]$isDeferred
                Category   = if ($isOdev) { "Odev/Proje" } else { "Konu" }
                FileName   = $f.Name
                LastWrite  = $f.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss")
            }
            Set-FileStatusEntry $c $f "Queued" "$lane / $tier"
        }
    }

    $sorted = @($queueList | Sort-Object `
        @{ Expression = { if ($_.IsDeferred) { 3 } elseif ($_.IsUrgent) { 0 } elseif ($_.Lane -eq "FastLane") { 1 } else { 2 } } },
        Tier, Course, FileName)
    Save-PriorityQueue $sorted
    Save-FileStatuses
    return ,$sorted
}

function Process-NewFilesWithRules([int]$Minutes, [int]$MaxItems = 10) {
    $cutoff = (Get-Date).AddMinutes(-$Minutes)
    $queueItems = @(Update-PriorityQueue $Minutes)
    $qSettings = Get-QueueSettings
    $totalTopicsProcessed = 0

    $queues = @{}
    foreach ($c in $Courses) {
        $q = @()
        $priorityNames = @($queueItems | Where-Object { $_.Course -eq $c -and ($_.IsNew -eq $true -or $_.IsUrgent -eq $true) } | ForEach-Object { $_.FileName })
        $newFiles = @(Get-RawFiles $c | Where-Object {
            ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
            (($_.CreationTime -ge $cutoff) -or ($_.LastWriteTime -ge $cutoff) -or ($priorityNames -contains $_.Name)) -and
            (-not (Is-RawFileProcessed $c $_))
        } | Sort-Object `
            @{ Expression = { if ($qSettings.Deferred -contains "$c|$($_.Name)") { 2 } elseif (($qSettings.Pinned -contains "$c|$($_.Name)") -or ($qSettings.UrgentTelegram -contains "$c|$($_.Name)")) { 0 } else { 1 } } },
            @{ Expression = { $_.LastWriteTime }; Descending = $true })

        if (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue) {
            if (-not (Test-PauseRequested)) {
                try {
                    $profDone = [int](Invoke-ProfileFastSteps -Config $Cfg -Course $c -NewFiles $newFiles -Limit ([Math]::Max(1, $MaxItems - $totalTopicsProcessed)))
                    $totalTopicsProcessed += $profDone
                } catch {
                    Write-Log "[HOOK_UYARI] Invoke-ProfileFastSteps ($c) hatasi: $($_.Exception.Message)"
                }
            }
        }

        foreach ($target in $newFiles) {
            if (Test-IsTopicFile $target) {
                $q += [PSCustomObject]@{ Kind = "Topic"; Course = $c; File = $target }
            }
        }
        $queues[$c] = $q
    }

    $indices = @{}
    foreach ($c in $Courses) { $indices[$c] = 0 }

    while ($totalTopicsProcessed -lt $MaxItems) {
        if (Test-PauseRequested) { break }
        $progressed = $false
        foreach ($c in $Courses) {
            if (Test-PauseRequested) { break }
            if ($totalTopicsProcessed -ge $MaxItems) { break }
            $idx = $indices[$c]
            $q = $queues[$c]
            if ($idx -lt $q.Count) {
                $item = $q[$idx]
                $indices[$c] = $idx + 1
                $t = $item.File
                Set-FileStatusEntry $c $t "Processing" "Topic processing"
                Save-FileStatuses
                $base = $t.BaseName
                $mdOut  = Join-Path $RootDir "$c\01_Konu_Anlatimlari\$base.md"
                $texOut = Join-Path $RootDir "$c\03_LaTeX_Kaynaklari\$base.tex"
                $noteHint = if ($base -match "(?i)(ders|kasim|aralik|ocak|subat|mart|nisan|mayis|ekim|eylul|el[\s_\-]?yaz|lecture|notes)") {
                    " NOT: Ogrenci ders notu olabilir; olasi formul/yazim hatalarini ayni dersin kaynaklariyla kontrol edip duzeltmeleri kutuyla belirt."
                } else { "" }
                $topicHint = Get-SidecarPromptHint $t $c "Topic"
                $topicJob = New-StagingJob -Config $Cfg -Course $c -JobType "Topic" -TargetName $t.Name -Outputs @(
                    [PSCustomObject]@{ staged_path = ""; final_path = $mdOut },
                    [PSCustomObject]@{ staged_path = ""; final_path = $texOut }
                )
                $stagedTopicMd  = Join-Path $topicJob.staging_dir "$base.md"
                $stagedTopicTex = Join-Path $topicJob.staging_dir "$base.tex"
                $topicJob.outputs[0].staged_path = $stagedTopicMd
                $topicJob.outputs[1].staged_path = $stagedTopicTex
                $topicJob | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $topicJob.manifest_path -Encoding UTF8
                $prompt = "Kaynak dosya: $($t.FullName). Klasor taramasi veya baska dosya kesfi YAPMA. '$SkillSummaryPath' kurallarina gore kaynaga sadik kalarak konu anlatimi/ozetini Turkce (teknik terimler Ingilizce) olarak gecici staging dosyasi $stagedTopicMd yoluna yazip sonuna <!-- TAMAMLANDI --> ekle; ardindan '$SkillLatexPath' standartlarinda (\usepackage{lmodern}, \renewcommand{\familydefault}{\sfdefault}, \sffamily, \pagestyle{empty}) tam derlenebilir LaTeX belgesini $stagedTopicTex yoluna yaz. pdflatex calistirma ve kaynak dosyayi tasima (sistem bunlari 0 tokenla yapacak).$noteHint$topicHint"
                $useLow = ($base -match "(?i)(formula|sheet|ozet|summary|soln|guide|recap|table)")
                $script:ActiveStagingDir = $topicJob.staging_dir
                $script:CurrentTelemetrySkill = "summary-notes"
                try {
                    $okRun = if ($useLow) { Invoke-HydrogenLowAgy $prompt "$c / $($t.Name)" 20 } else { Invoke-HydrogenStandardAgy $prompt "$c / $($t.Name)" 20 }
                } finally {
                    $script:CurrentTelemetrySkill = ""
                    $script:ActiveStagingDir = ""
                }
                if ($okRun) {
                    $compTopic = Complete-StagingJob -Config $Cfg -JobId $topicJob.job_id
                    if ($compTopic.ok -and $compTopic.moved) {
                        [void](Compile-LatexZeroToken $texOut "$c / $($t.Name)")
                        Move-RawFileToProcessed $c $t
                        $totalTopicsProcessed++
                        $progressed = $true
                    } elseif ($compTopic.ok -and ($compTopic.status -eq "ready_for_approval")) {
                        Write-Log "[STAGING_ONAY_BEKLIYOR] $c / $($t.Name) ($($topicJob.job_id))"
                    } else {
                        Write-Log "[STAGING_DOGRULAMA_HATASI] $c / $($t.Name): $($compTopic.error)"
                    }
                }
            }
        }
        if (-not $progressed) { break }
    }

    if ($totalTopicsProcessed -gt 0) {
        return $totalTopicsProcessed
    }
    if (Test-PauseRequested) {
        return 0
    }

    foreach ($c in $Courses) {
        if (Test-PauseRequested) { break }
        $priorityNames = @($queueItems | Where-Object { $_.Course -eq $c -and ($_.IsNew -eq $true -or $_.IsUrgent -eq $true) } | ForEach-Object { $_.FileName })
        $newHw = Get-RawFiles $c | Where-Object {
            ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
            (($_.CreationTime -ge $cutoff) -or ($_.LastWriteTime -ge $cutoff) -or ($priorityNames -contains $_.Name)) -and
            (-not (Has-CompletedPdf $c $_.BaseName)) -and
            (Test-IsHomeworkFile $_)
        } | Sort-Object `
            @{ Expression = { if ($qSettings.Deferred -contains "$c|$($_.Name)") { 2 } elseif (($qSettings.Pinned -contains "$c|$($_.Name)") -or ($qSettings.UrgentTelegram -contains "$c|$($_.Name)")) { 0 } else { 1 } } },
            @{ Expression = { $_.LastWriteTime }; Descending = $true }

        if ($newHw.Count -gt 0) {
            $target = $newHw | Select-Object -First 1
            if (Invoke-HomeworkTwoStage $c $target "Yeni eklenen odev dosyasi") {
                return 1
            }
        }
    }

    return 0
}

function Invoke-DryRunSimulation {
    $syncExts = $AllowedExts + @(".xlsx", ".xlsm", ".m")
    $archiveExts = @(".zip", ".rar", ".7z")
    $qSettings = Get-QueueSettings
    $urgentCourses = Get-UrgentDeadlineCourses
    $cutoff = (Get-Date).AddMinutes(-$WindowMinutes)
    $planItems = @()

    # 1. Root-level scattered files & archives
    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        $ext = $_.Extension.ToLower()
        $matchedCourse = Resolve-CourseFromFileName $_.Name
        if ($archiveExts -contains $ext) {
            $safety = Test-ArchiveSafety $_ $Cfg
            $planItems += [PSCustomObject]@{
                course      = if ($matchedCourse) { $matchedCourse } else { "Root" }
                file        = $_.Name
                kind        = "Archive"
                lane        = "FastLane"
                action      = if ($safety.safe) { "ExtractToCourse" } else { "Quarantine ($($safety.kind))" }
                skill       = "archive-inspect"
                model       = "0-token"
                duplicate   = $false
            }
        } elseif ($syncExts -contains $ext) {
            $isSol = ($_.BaseName -match $SolutionPattern)
            $isHw  = ($_.BaseName -match $HomeworkPattern)
            $act   = if ($matchedCourse) {
                if ($isSol) { "SkipToProcessed (Solution)" } else { "MoveAndQueue ($matchedCourse)" }
            } else {
                "Triage"
            }
            $planItems += [PSCustomObject]@{
                course    = if ($matchedCourse) { $matchedCourse } else { "Root" }
                file      = $_.Name
                kind      = if ($isSol) { "Solution" } elseif ($isHw) { "Homework" } else { "Topic/Triage" }
                lane      = if ($isHw -and (-not $isSol)) { "HeavyLane" } else { "FastLane" }
                action    = $act
                skill     = if ($matchedCourse) { if ($isHw) { "problem-solver" } else { "summary-notes" } } else { "triage" }
                model     = if ($isHw) { $Cfg.Models.HomeworkPrimary } else { $Cfg.Models.StandardPrimary }
                duplicate = $false
            }
        }
    }

    # 2. Course folders & archives (read-only simulation)
    $targetCourses = if (-not [string]::IsNullOrWhiteSpace($Course)) { @($Course) } else { @($Courses) }
    foreach ($c in $targetCourses) {
        $cRoot = Join-Path $RootDir $c
        $cHam  = Join-Path $cRoot "00_Ham_Materyaller"
        $cPending = Join-Path $cHam "Islenmeyi_Bekleyenler"
        $cArchiveDir = Join-Path $cHam "_Arsiv_Zipleri"
        $cDoneDir    = Join-Path $cHam "Islenenler"

        foreach ($scanDir in @($cRoot, $cPending)) {
            if (-not (Test-Path -LiteralPath $scanDir)) { continue }
            $recurse = ($scanDir -eq $cPending)
            $files = if ($recurse) { Get-ChildItem -Recurse -File -Path $scanDir -ErrorAction SilentlyContinue } else { Get-ChildItem -File -Path $scanDir -ErrorAction SilentlyContinue }
            foreach ($f in $files) {
                $ext = $f.Extension.ToLower()
                if ($archiveExts -contains $ext) {
                    if (($f.FullName -notlike "$cArchiveDir\*") -and ($f.FullName -notlike "$cDoneDir\*")) {
                        $safety = Test-ArchiveSafety $f $Cfg
                        $planItems += [PSCustomObject]@{
                            course    = $c
                            file      = $f.Name
                            kind      = "Archive"
                            lane      = "FastLane"
                            action    = if ($safety.safe) { "ExtractArchive" } else { "Quarantine ($($safety.kind))" }
                            skill     = "archive-inspect"
                            model     = "0-token"
                            duplicate = $false
                        }
                    }
                    continue
                }
                if ($AllowedExts -notcontains $ext) { continue }
                $key = "$c|$($f.Name)"
                if ($qSettings.Removed -contains $key) { continue }

                $isDup = Is-RawFileProcessed $c $f
                $isSol = ($f.BaseName -match $SolutionPattern)
                $isHw  = (-not (Test-IsTopicFile $f))
                $isFresh = ($f.CreationTime -ge $cutoff) -or ($f.LastWriteTime -ge $cutoff)
                $isUrgent = ($qSettings.Pinned -contains $key) -or ($qSettings.UrgentTelegram -contains $key) -or $urgentCourses.ContainsKey($c)
                $lane = if ($isUrgent -or ($isFresh -and (-not $isHw)) -or ($f.BaseName -match "(?i)(formula|sheet|ozet|summary|cheatsheet)")) { "FastLane" } else { "HeavyLane" }

                $actionName = if ($isSol) {
                    "SkipToProcessed (Solution)"
                } elseif ($isDup) {
                    "SkipDuplicate (SHA-256/PDF)"
                } elseif ($qSettings.Deferred -contains $key) {
                    "DeferredQueue"
                } elseif ($isHw) {
                    "SolveHomeworkTwoStage"
                } else {
                    "GenerateTopicSummaryAndPdf"
                }

                $planItems += [PSCustomObject]@{
                    course    = $c
                    file      = $f.Name
                    kind      = if ($isSol) { "Solution" } elseif ($isHw) { "Homework" } else { "Topic" }
                    lane      = $lane
                    action    = $actionName
                    skill     = if ($isSol -or $isDup) { "0-token-skip" } elseif ($isHw) { "problem-solver" } else { "summary-notes" }
                    model     = if ($isSol -or $isDup) { "none" } elseif ($isHw) { $Cfg.Models.HomeworkPrimary } else { $Cfg.Models.StandardPrimary }
                    duplicate = [bool]$isDup
                }
            }
        }
    }

    $sortedItems = @($planItems | Sort-Object @{ Expression = { if ($_.lane -eq "FastLane") { 0 } else { 1 } } }, course, file)
    $summary = [PSCustomObject]@{
        mode            = $Mode
        course_filter   = $Course
        total_items     = $sortedItems.Count
        fast_lane_count = @($sortedItems | Where-Object { $_.lane -eq "FastLane" }).Count
        heavy_lane_count= @($sortedItems | Where-Object { $_.lane -eq "HeavyLane" }).Count
        duplicate_skips = @($sortedItems | Where-Object { $_.duplicate -eq $true }).Count
        quarantine_hits = @($sortedItems | Where-Object { $_.action -like "Quarantine*" }).Count
        mutated_files   = 0
        timestamp       = (Get-Date).ToString("o")
    }
    $payload = [PSCustomObject]@{
        ok      = $true
        dry_run = $true
        summary = $summary
        items   = @($sortedItems)
    }
    Write-Output ("DRY_RUN_SUMMARY: items=" + $summary.total_items + " fast=" + $summary.fast_lane_count + " heavy=" + $summary.heavy_lane_count + " dupSkip=" + $summary.duplicate_skips)
    if ($sortedItems.Count -gt 0) {
        ($sortedItems | Select-Object course, file, kind, lane, action, model | Format-Table -AutoSize | Out-String).TrimEnd() | Write-Output
    }
    Write-Output ("DRY_RUN_JSON: " + ($payload | ConvertTo-Json -Depth 6 -Compress))
}

# Load optional profile hooks after all core helpers are defined
$HookPath = Get-AkeProfileHookPath -Config $Cfg
if ($HookPath) {
    . $HookPath
}

if (-not $NoExecute) {
if ($DryRun) {
    Invoke-DryRunSimulation
    exit 0
}
try {
    if ($Mode -ne "QuotaProbe") {
        [void](Ensure-WorkspaceGitRepo $Cfg)
    }
    if ($Mode -eq "QuotaProbe") {
        $probeResult = Invoke-QuotaProbe
        $probeJson = $probeResult | ConvertTo-Json -Compress -Depth 4
        Write-Output $probeJson
        exit 0
    }

    if (-not (Ensure-TurnLock)) {
        Update-LiveRunState -State "running" -Summary "Başka bir izleyici turu zaten çalışıyor."
        exit 0
    }
    $script:PauseSkipped = $false
    $courseSuffix = if ($Course) { " | Ders: $Course" } else { "" }
    Write-Log "[TUR_BASLADI] Mod: $Mode$courseSuffix | PID: $PID"

    if (Test-PauseRequested) {
        $script:PauseSkipped = $true
        Write-Log "[DURAKLATILDI] Guvenli duraklatma (.pause.lock) aktif oldugu icin $Mode turu baslatilmadi."
        $script:LiveSummary = "Güvenli duraklatma (.pause.lock) aktif olduğu için $Mode çalıştırılmadı."
        Update-LiveRunState -State "paused" -Percent 100 -StageTitle "Duraklatıldı" -StageDetail "Güvenli duraklatma (.pause.lock) aktif" -Summary $script:LiveSummary -EventLine "Duraklatma kilidi nedeniyle atlandı"
        exit 0
    }

    if ($Mode -eq "NightPipeline") {
        $limitGate = Test-NightWeeklyLimitSufficient "NightPipeline"
        if (-not $limitGate.Allowed) {
            $resetInfo = if (-not [string]::IsNullOrWhiteSpace($limitGate.ResetAtUtc)) { " (yenilenme UTC: $($limitGate.ResetAtUtc))" } else { "" }
            $script:LiveSummary = "Gece Hattı (NightPipeline) atlandı: Gemini haftalık kalan limit %$($limitGate.RemainingPct) < %$($limitGate.ThresholdPct)$resetInfo."
            Update-LiveRunState -State "completed" -Percent 100 -StageTitle "Haftalık Limit Koruması" -StageDetail $limitGate.Reason -Summary $script:LiveSummary -EventLine "Haftalık limit %$($limitGate.ThresholdPct) altında olduğu için atlandı"
            Send-AkeNotification -Config $Cfg -EventType "night_limit_skipped" -Title "Gece Kontrolü Atlandı (Limit Koruması)" -Message $script:LiveSummary
            exit 0
        }
        Write-Stage 1 6 10 "Klasör & Kuyruk Senkronizasyonu" "Ham materyal klasörleri ve öncelik kuyruğu güncelleniyor..."
        Sync-RawMaterialFolders
        [void](Update-PriorityQueue $WindowMinutes)
        Write-Log "[NIGHT_PIPELINE_BASLADI] Tekil sirali gece hatti baslatiliyor."

        $maxNight = 10
        $doneTriage = 0
        if (-not (Test-PauseRequested)) {
            Write-Stage 2 6 22 "Dağınık Dosya & Medya Triyajı" "Kökteki yeni medya ve dağınık belgeler tasnif ediliyor..."
            $doneTriage = Invoke-ScatteredAndMediaTriage 5
        }
        $doneNew = 0
        if (-not (Test-PauseRequested)) {
            Write-Stage 3 6 38 "Yeni Ham Dosyalar" "Kuyruktaki yeni ders materyalleri ve ödevler işleniyor..."
            $doneNew = Process-NewFilesWithRules $WindowMinutes 10
        }
        $rem = [Math]::Max(0, $maxNight - $doneTriage - $doneNew)
        $doneOldTopics = 0
        $backlogDone = $false
        if (($rem -gt 0) -and (-not (Test-PauseRequested))) {
            Write-Stage 4 6 52 "Bekleyen Konu & Proje Kuyruğu" "Kalan eski konu anlatımları ve proje adımları kontrol ediliyor..."
            $prefCourse = if ($Courses.Count -gt 0) { $Courses[0] } else { "" }
            $doneOldTopics = Run-OldTopicBatch $prefCourse $rem
            $rem = [Math]::Max(0, $rem - $doneOldTopics)
            if (($doneOldTopics -eq 0) -and ($rem -gt 0) -and (-not (Test-PauseRequested))) {
                if (Get-Command Invoke-ProfileHeavySteps -ErrorAction SilentlyContinue) {
                    if ((Invoke-ProfileHeavySteps -Config $Cfg -Limit 1) -gt 0) { $backlogDone = $true }
                }
                if ((-not $backlogDone) -and (-not (Test-PauseRequested)) -and (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue)) {
                    if ((Invoke-ProfileFastSteps -Config $Cfg -Limit 1) -gt 0) { $backlogDone = $true }
                }
                if ((-not $backlogDone) -and (-not (Test-PauseRequested))) {
                    $qSettings = Get-QueueSettings
                    foreach ($c in $Courses) {
                        if (Test-PauseRequested) { break }
                        $hwPending = @(Get-RawFiles $c | Where-Object {
                            ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
                            (Test-IsHomeworkFile $_) -and
                            (-not (Has-CompletedPdf $c $_.BaseName))
                        })
                        if ($hwPending.Count -gt 0) {
                            [void](Invoke-HomeworkTwoStage $c $hwPending[0] "Eski odev dosyasi")
                            $backlogDone = $true
                            break
                        }
                    }
                }
            }
        }

        if (-not (Test-PauseRequested)) {
            Write-Stage 5 6 70 "Gece Denetimi & Günlük Özet PDF" "Kalite denetimi ve günlük özet PDF süreci başlıyor..."
            Run-DailyAudit
            Send-AkeNotification -Config $Cfg -EventType "night_summary_completed" -Title "Gece Hattı Tamamlandı" -Message "NightPipeline ve günlük özet/denetim turu tamamlandı."
        } else {
            Write-Log "[NIGHT_PIPELINE_DURAKLATILDI] Guvenli duraklatma aktif; Run-DailyAudit atlaniyor."
            $script:LiveSummary = "Gece Hattı güvenli duraklatma nedeniyle denetim öncesi durduruldu."
        }
        if ([string]::IsNullOrWhiteSpace($script:LiveSummary)) {
            $script:LiveSummary = "Gece Hattı (NightPipeline) tamamlandı: triyaj=$doneTriage, yeni=$doneNew, eskiKonu=$doneOldTopics."
        }
        Write-Log "[NIGHT_PIPELINE_TAMAMLANDI] Gece hatti tamamlandi."
        exit 0
    }

    if ($Mode -eq "Organize") {
        Write-Stage 1 3 25 "Klasör Senkronizasyonu" "Ham materyal klasörleri ve dosya yapısı doğrulanıyor..."
        Sync-RawMaterialFolders
        Write-Stage 2 3 55 "Dağınık Dosya & Medya Triyajı" "Kökteki ve dağınık konumlardaki dosyalar inceleniyor..."
        $doneOrg = Invoke-ScatteredAndMediaTriage 10
        Write-Stage 3 3 85 "Kuyruk Güncelleme" "Öncelik kuyruğu yenileniyor..."
        [void](Update-PriorityQueue $WindowMinutes)
        $script:LiveSummary = "Düzenleme (Organize) tamamlandı: $doneOrg dağınık/medya dosyası işlendi."
        exit 0
    }

    if ($Mode -eq "TerminologyAudit") {
        $explicitTermTargets = @(Resolve-NormalizedTargetFiles $TargetFiles)
        $onlyUnauditedFlag = ($explicitTermTargets.Count -eq 0)
        [void](Run-TerminologyAudit -OnlyUnaudited $onlyUnauditedFlag -ExplicitFiles $explicitTermTargets -CourseFilter $Course)
        if (-not (Test-PauseRequested)) { [void](Run-TerminologySecondOpinion) }
        if ([string]::IsNullOrWhiteSpace($script:LiveSummary)) {
            $script:LiveSummary = "Terminoloji denetimi (TerminologyAudit) tamamlandı."
        }
        exit 0
    }

    if ($Mode -eq "DailyAudit") {
        $hasExplicitTargets = ((Resolve-NormalizedTargetFiles $TargetFiles).Count -gt 0)
        if (-not $hasExplicitTargets) {
            $limitGate = Test-NightWeeklyLimitSufficient "DailyAudit"
            if (-not $limitGate.Allowed) {
                $resetInfo = if (-not [string]::IsNullOrWhiteSpace($limitGate.ResetAtUtc)) { " (yenilenme UTC: $($limitGate.ResetAtUtc))" } else { "" }
                $script:LiveSummary = "Gece denetimi (DailyAudit) atlandı: Gemini haftalık kalan limit %$($limitGate.RemainingPct) < %$($limitGate.ThresholdPct)$resetInfo."
                Update-LiveRunState -State "completed" -Percent 100 -StageTitle "Haftalık Limit Koruması" -StageDetail $limitGate.Reason -Summary $script:LiveSummary -EventLine "Haftalık limit %$($limitGate.ThresholdPct) altında olduğu için atlandı"
                Send-AkeNotification -Config $Cfg -EventType "night_limit_skipped" -Title "Gece Denetimi Atlandı (Limit Koruması)" -Message $script:LiveSummary
                exit 0
            }
        }
        $doneAuditTriage = 0
        if (-not $hasExplicitTargets) {
            Write-Stage 1 5 10 "Klasör & Dağınık Dosya Triyajı" "Denetim öncesi ham materyaller ve kökteki dosyalar taranıyor..."
            Sync-RawMaterialFolders
            [void](Update-PriorityQueue $WindowMinutes)
            $doneAuditTriage = Invoke-ScatteredAndMediaTriage 5
        } else {
            Write-Stage 1 5 10 "Hedefli Anlık Denetim" "Seçili dosyalar doğrudan denetim hattına alınıyor..."
        }
        Run-DailyAudit
        if ([string]::IsNullOrWhiteSpace($script:LiveSummary)) {
            $script:LiveSummary = "Gece denetimi (DailyAudit) tamamlandı (triyaj=$doneAuditTriage)."
        }
        exit 0
    }

    if ($Mode -eq "NewFileWatch") {
        Write-Stage 1 4 15 "Klasör & Kuyruk Taraması" "Yeni materyaller için ders klasörleri ve öncelik kuyruğu taranıyor..."
        Sync-RawMaterialFolders
        [void](Update-PriorityQueue $WindowMinutes)
        Write-Stage 2 4 35 "Dağınık Dosya Triyajı" "Yeni eklenen dağınık dosyalar kontrol ediliyor..."
        $maxWatch = 10
        $doneTriage = Invoke-ScatteredAndMediaTriage 3
        $doneNew = 0
        $doneOldTopics = 0
        $didBacklog = $false
        if (-not (Test-PauseRequested)) {
            Write-Stage 3 4 60 "Yeni Ham Dosyalar" "Yeni tespit edilen ham dosyalar işleniyor..."
            $doneNew = Process-NewFilesWithRules $WindowMinutes ([Math]::Max(1, $maxWatch - $doneTriage))
        }
        $rem = $maxWatch - $doneTriage - $doneNew
        if (($rem -gt 0) -and (-not (Test-PauseRequested))) {
            Write-Stage 4 4 80 "Bekleyen Konu & Ödev Kuyruğu" "Kalan eski konular ve bekleyen ödevler taranıyor..."
            $prefCourse = if ($Courses.Count -gt 0) { $Courses[0] } else { "" }
            $doneOldTopics = Run-OldTopicBatch $prefCourse $rem
            $rem = $rem - $doneOldTopics
            if (($doneOldTopics -eq 0) -and ($rem -gt 0) -and (-not (Test-PauseRequested))) {
                if (Get-Command Invoke-ProfileHeavySteps -ErrorAction SilentlyContinue) {
                    if ((Invoke-ProfileHeavySteps -Config $Cfg -Limit 1) -gt 0) { $didBacklog = $true }
                }
                if ((-not $didBacklog) -and (-not (Test-PauseRequested)) -and (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue)) {
                    if ((Invoke-ProfileFastSteps -Config $Cfg -Limit 1) -gt 0) { $didBacklog = $true }
                }
                if (-not $didBacklog) {
                    $qSettings = Get-QueueSettings
                    foreach ($c in $Courses) {
                        if (Test-PauseRequested) { break }
                        $hwPending = @(Get-RawFiles $c | Where-Object {
                            ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
                            (Test-IsHomeworkFile $_) -and
                            (-not (Has-CompletedPdf $c $_.BaseName))
                        })
                        if ($hwPending.Count -gt 0) {
                            [void](Invoke-HomeworkTwoStage $c $hwPending[0] "Eski odev dosyasi")
                            $didBacklog = $true
                            break
                        }
                    }
                }
            }
        }
        $totalAct = $doneTriage + $doneNew + $doneOldTopics + $(if ($didBacklog) { 1 } else { 0 })
        if ($totalAct -eq 0) {
            $script:LiveSummary = "NewFileWatch taraması tamamlandı: işlenecek yeni veya bekleyen ham dosya bulunamadı."
        } else {
            $script:LiveSummary = "NewFileWatch tamamlandı: triyaj=$doneTriage, yeni=$doneNew, konu=$doneOldTopics."
        }
        exit 0
    }

    Sync-RawMaterialFolders
    [void](Update-PriorityQueue $WindowMinutes)

    if ((Process-NewFilesWithRules 60 10) -gt 0) {
        $script:LiveSummary = "$Mode turunda bekleyen yeni dosyalar işlendi."
        exit 0
    }

    if ($Mode -eq "CourseLoop") {
        if (-not $Course) {
            $script:LiveSummary = "CourseLoop için ders belirtilmedi."
            exit 0
        }
        Write-Stage 1 2 50 "Ders Konu Kuyruğu ($Course)" "$Course dersindeki bekleyen konular işleniyor..."
        $cntCourse = Run-OldTopicBatch $Course 2
        $script:LiveSummary = "CourseLoop ($Course) tamamlandı: $cntCourse konu işlendi."
        exit 0
    }

    if ($Mode -eq "HomeworkLoop") {
        Write-Stage 1 2 50 "Ödev & Proje Döngüsü" "Bekleyen ödev ve profil proje adımları kontrol ediliyor..."
        $hwRan = $false
        if (Get-Command Invoke-ProfileHeavySteps -ErrorAction SilentlyContinue) {
            if ((Invoke-ProfileHeavySteps -Config $Cfg -Limit 1) -gt 0) { $hwRan = $true }
        }
        if ((-not $hwRan) -and (-not (Test-PauseRequested)) -and (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue)) {
            if ((Invoke-ProfileFastSteps -Config $Cfg -Limit 1) -gt 0) { $hwRan = $true }
        }
        if (-not $hwRan) {
            $qSettings = Get-QueueSettings
            foreach ($c in $Courses) {
                if (Test-PauseRequested) { break }
                $hwPending = @(Get-RawFiles $c | Where-Object {
                    ($qSettings.Removed -notcontains "$c|$($_.Name)") -and
                    (Test-IsHomeworkFile $_) -and
                    (-not (Has-CompletedPdf $c $_.BaseName))
                })
                if ($hwPending.Count -gt 0) {
                    [void](Invoke-HomeworkTwoStage $c $hwPending[0] "Eski odev dosyasi")
                    $hwRan = $true
                    break
                }
            }
        }
        $script:LiveSummary = if ($hwRan) { "HomeworkLoop bir ödev/proje adımını tamamladı." } else { "HomeworkLoop tamamlandı: bekleyen ödev bulunamadı." }
        exit 0
    }
}
catch {
    $script:RunFailed = $true
    $script:LiveSummary = "Hata oluştu: $($_.Exception.Message)"
    Write-Log "[KRITIK_HATA] $($_.Exception.Message)"
    throw
}
finally {
    if ($script:LockAcquired) {
        if (-not $script:PauseSkipped -and -not $script:RunFailed) {
            Update-LiveRunState -State "running" -Step $script:CurStep -TotalSteps $script:CurTotal -Percent 95 -StageTitle "Kapanış & Harita Güncelleme" -StageDetail "FTS5 bilgi indeksi ve DOSYA_HARITASI.html güncelleniyor..."
        }
        try { Sync-RawMaterialFolders } catch { }
        try { Sync-KnowledgeIndex } catch { }
        try { [void](Update-PriorityQueue $WindowMinutes) } catch { }
        try {
            $mapScript = Join-Path $PSScriptRoot "map-generator.ps1"
            if (Test-Path -LiteralPath $mapScript) { & $mapScript -ConfigPath $Cfg.ConfigPath *>$null }
        } catch { }
        try { [void](Save-WorkspaceGitSnapshot $Cfg "Session" $Mode) } catch { }
        Release-Lock
        if (-not $script:PauseSkipped) {
            $finalState = if ($script:RunFailed) { "failed" } else { "completed" }
            $finalTitle = if ($script:RunFailed) { "Hata ile Sonlandı" } else { "Tamamlandı" }
            if ([string]::IsNullOrWhiteSpace($script:LiveSummary)) {
                $script:LiveSummary = "$Mode turu tamamlandı."
            }
            Update-LiveRunState -State $finalState -Step $script:CurTotal -TotalSteps $script:CurTotal -Percent 100 -StageTitle $finalTitle -StageDetail "" -Summary $script:LiveSummary -EventLine "Tur tamamlandı"
            Write-Log "[TUR_TAMAMLANDI] Mod: $Mode | Sure: $([Math]::Round($script:LiveRunStopwatch.Elapsed.TotalSeconds, 1)) sn | Ozet: $script:LiveSummary"
        }
        # Error visibility: the script runs with ErrorActionPreference=SilentlyContinue, which hides
        # non-terminating errors. Record a deduplicated summary of $Error per run (read-only, no flow change).
        try {
            $errItems = @($Error | Select-Object -First 500)
            if ($errItems.Count -gt 0) {
                $errLog = Join-Path $ScriptDir "izleyici-hatalar.log"
                $groups = $errItems | ForEach-Object {
                    $pos = ""
                    if ($_.InvocationInfo -and $_.InvocationInfo.ScriptLineNumber) {
                        $pos = "{0}:{1}" -f (Split-Path -Leaf ([string]$_.InvocationInfo.ScriptName)), $_.InvocationInfo.ScriptLineNumber
                    }
                    $m = ([string]$_.ToString()) -replace "\s+", " "
                    if ($m.Length -gt 220) { $m = $m.Substring(0, 220) + "..." }
                    "$pos | $m"
                } | Group-Object | Sort-Object Count -Descending | Select-Object -First 15
                $lines = New-Object System.Collections.Generic.List[string]
                $lines.Add(("[{0}] Mod: {1} | Toplam gizli hata: {2} | Farkli: {3}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Mode, $errItems.Count, @($groups).Count))
                foreach ($g in $groups) { $lines.Add(("    x{0}  {1}" -f $g.Count, $g.Name)) }
                $enc = New-Object System.Text.UTF8Encoding($false)
                [System.IO.File]::AppendAllText($errLog, (($lines -join "`r`n") + "`r`n"), $enc)
                $efi = Get-Item -LiteralPath $errLog -ErrorAction SilentlyContinue
                if ($efi -and $efi.Length -gt 2MB) {
                    $tail = Get-Content -LiteralPath $errLog -Tail 3000 -Encoding UTF8
                    [System.IO.File]::WriteAllLines($errLog, [string[]]$tail, $enc)
                }
            }
        } catch { }
    }
}
}
