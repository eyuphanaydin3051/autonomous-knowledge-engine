<#
.SYNOPSIS
    Health watchdog for Autonomous Knowledge Engine scheduled tasks and the Telegram bot.

.DESCRIPTION
    Compares the real Windows scheduled tasks with an expected-task registry (profile file),
    reports failed critical tasks, and keeps the Telegram bot alive.

    Mode Check  (scheduled): acts and notifies only on NEW problems (deduplicated in a state file).
    Mode Report (manual)   : prints the full comparison; never restarts or notifies.

    Bot rule: a dead bot (lock PID not running) is restarted through its scheduled task, at most
    MaxBotRestartsPerHour times. A live bot with a stale log is only reported, never killed
    (a long model call may legitimately keep it quiet).

    The script is ASCII-only on purpose (Windows PowerShell 5.1 reads BOM-less files as ANSI).
#>
param(
    [ValidateSet("Check", "Report")]
    [string]$Mode = "Check",
    [string]$ConfigPath = "",
    [string]$ExpectedTasksPath = "",
    [int]$MaxBotRestartsPerHour = 3,
    [switch]$NoNotify   # test aid: log alerts instead of sending them
)

$ErrorActionPreference = "Continue"
$savedConfigPath = $ConfigPath
. (Join-Path $PSScriptRoot "config-loader.ps1")
. (Join-Path $PSScriptRoot "notifications-telemetry.ps1")
$ConfigPath = $savedConfigPath

$Cfg = Get-AkeConfig -ConfigPath $ConfigPath
$StateDir = [string]$Cfg.StateDir
if ([string]::IsNullOrWhiteSpace($ExpectedTasksPath)) {
    $ExpectedTasksPath = Join-Path (Split-Path -Parent ([string]$Cfg.ConfigPath)) "beklenen-gorevler.json"
}
$LogPath   = Join-Path $StateDir "saglik-bekcisi.log"
$StatePath = Join-Path $StateDir ".saglik-bekcisi.json"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-WatchdogLog([string]$Message) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    if ($Mode -eq "Report") { Write-Output $line; return }
    try {
        [System.IO.File]::AppendAllText($LogPath, ($line + "`r`n"), $Utf8NoBom)
        $fi = Get-Item -LiteralPath $LogPath -ErrorAction SilentlyContinue
        if ($fi -and $fi.Length -gt 1MB) {
            $tail = Get-Content -LiteralPath $LogPath -Tail 2000 -Encoding UTF8
            [System.IO.File]::WriteAllLines($LogPath, [string[]]$tail, $Utf8NoBom)
        }
    } catch { }
}

function Read-WatchdogState {
    $empty = [PSCustomObject]@{ notified = [PSCustomObject]@{}; bot_restarts = @() }
    if (-not (Test-Path -LiteralPath $StatePath)) { return $empty }
    try {
        $s = Get-Content -LiteralPath $StatePath -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $s.PSObject.Properties["notified"]) { $s | Add-Member -NotePropertyName notified -NotePropertyValue ([PSCustomObject]@{}) }
        if (-not $s.PSObject.Properties["bot_restarts"]) { $s | Add-Member -NotePropertyName bot_restarts -NotePropertyValue @() }
        return $s
    } catch { return $empty }
}

function Save-WatchdogState($State) {
    if ($Mode -eq "Report") { return }
    try {
        [System.IO.File]::WriteAllText($StatePath, ($State | ConvertTo-Json -Depth 10), $Utf8NoBom)
    } catch { }
}

function Test-AlreadyNotified($State, [string]$Key, [string]$Value) {
    $p = $State.notified.PSObject.Properties[$Key]
    return ($p -and ([string]$p.Value -eq $Value))
}

function Set-Notified($State, [string]$Key, [string]$Value) {
    if ($State.notified.PSObject.Properties[$Key]) { $State.notified.$Key = $Value }
    else { $State.notified | Add-Member -NotePropertyName $Key -NotePropertyValue $Value }
}

function Clear-Notified($State, [string]$Key) {
    if ($State.notified.PSObject.Properties[$Key]) { $State.notified.PSObject.Properties.Remove($Key) }
}

function Send-WatchdogAlert([string]$Title, [string]$Message) {
    Write-WatchdogLog ("[UYARI] {0}: {1}" -f $Title, $Message)
    if ($Mode -eq "Report" -or $NoNotify) { return }
    Send-AkeNotification -Config $Cfg -EventType "health_watchdog" -Title $Title -Message $Message
}

if (-not (Test-Path -LiteralPath $ExpectedTasksPath)) {
    Write-WatchdogLog "[HATA] Beklenen gorev kaydi bulunamadi: $ExpectedTasksPath"
    exit 1
}
try {
    $Expected = Get-Content -LiteralPath $ExpectedTasksPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    Write-WatchdogLog "[HATA] Beklenen gorev kaydi okunamadi: $($_.Exception.Message)"
    exit 1
}

$State = Read-WatchdogState
$ignoreResults = @()
if ($Expected.PSObject.Properties["ignore_results"]) { $ignoreResults = @($Expected.ignore_results | ForEach-Object { [long]$_ }) }
# 0x800710E0 (2147946720): trigger refused because an instance is already running (IgnoreNew).
$overlapResults = @([long]2147946720)
if ($Expected.PSObject.Properties["overlap_results"]) { $overlapResults = @($Expected.overlap_results | ForEach-Object { [long]$_ }) }

# Skip the first minutes after boot/resume-from-hibernate: tasks are still starting.
$uptimeMin = 999
try {
    $os = Get-CimInstance Win32_OperatingSystem -ErrorAction Stop
    $uptimeMin = ((Get-Date) - $os.LastBootUpTime).TotalMinutes
} catch { }

# ---------------------------------------------------------------------------
# 1) Drift: expected registry vs real tasks
# ---------------------------------------------------------------------------
$driftLines = New-Object System.Collections.Generic.List[string]
$failLines  = New-Object System.Collections.Generic.List[string]

foreach ($exp in @($Expected.tasks)) {
    $name = [string]$exp.name
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) {
        $driftLines.Add("$name : gorev yok (beklenen $($exp.state))")
        continue
    }
    $realState = [string]$task.State
    $expState  = [string]$exp.state
    $stateOk = ($realState -eq $expState) -or ($expState -eq "Ready" -and $realState -eq "Running")
    if (-not $stateOk) {
        # A bot task that is briefly Ready while being restarted is handled by the bot section.
        $driftLines.Add("$name : durum $realState (beklenen $expState)")
    }
    if ($exp.PSObject.Properties["logon_type"] -and ([string]$task.Principal.LogonType -ne [string]$exp.logon_type)) {
        $driftLines.Add("$name : oturum turu $($task.Principal.LogonType) (beklenen $($exp.logon_type))")
    }
    if ($exp.PSObject.Properties["wake_to_run"] -and ([bool]$task.Settings.WakeToRun -ne [bool]$exp.wake_to_run)) {
        $driftLines.Add("$name : WakeToRun $($task.Settings.WakeToRun) (beklenen $($exp.wake_to_run))")
    }

    # 2) Failed critical task (new run with a non-benign result)
    if ($exp.PSObject.Properties["critical"] -and [bool]$exp.critical -and $realState -ne "Disabled") {
        $info = Get-ScheduledTaskInfo -TaskName $name -ErrorAction SilentlyContinue
        if ($info -and $info.LastRunTime -and $info.LastRunTime.Year -gt 2000) {
            $res = [long]$info.LastTaskResult
            $key = "fail:$name"
            $runStamp = $info.LastRunTime.ToString("s")
            # Overlap skip: with MultipleInstances=IgnoreNew a trigger that fires while the previous
            # instance is still running is refused and recorded as 0x800710E0. Not a failure when the
            # task is Running, or when battery rules cannot be the cause of the refusal.
            $isOverlapSkip = $false
            if ($overlapResults -contains $res -and [string]$task.Settings.MultipleInstances -eq "IgnoreNew") {
                $isOverlapSkip = ($realState -eq "Running") -or (-not [bool]$task.Settings.DisallowStartIfOnBatteries)
            }
            if ($isOverlapSkip) {
                if ($Mode -eq "Report") { Write-WatchdogLog "[CAKISMA_ATLAMA] $name : $($info.LastRunTime.ToString('dd.MM HH:mm')) tetigi onceki calisma surerken atlandi (IgnoreNew)" }
                Clear-Notified $State $key
            } elseif ($ignoreResults -notcontains $res) {
                $hex = "0x{0:X}" -f ([uint32]($res -band 0xFFFFFFFF))
                $line = "$name : son calisma $($info.LastRunTime.ToString('dd.MM HH:mm')) sonuc $res ($hex)"
                $failLines.Add($line)
                if ($Mode -eq "Check" -and -not (Test-AlreadyNotified $State $key $runStamp)) {
                    Send-WatchdogAlert "Gorev basarisiz" $line
                    Set-Notified $State $key $runStamp
                }
            } else {
                Clear-Notified $State $key
            }
        }
    }
}

$driftText = ($driftLines -join "; ")
if ($driftLines.Count -gt 0) {
    if ($Mode -eq "Report") {
        foreach ($d in $driftLines) { Write-WatchdogLog "[SAPMA] $d" }
    } elseif ($uptimeMin -ge 5 -and -not (Test-AlreadyNotified $State "drift" $driftText)) {
        Send-WatchdogAlert "Gorev kaydi sapmasi" $driftText
        Set-Notified $State "drift" $driftText
    }
} else {
    Clear-Notified $State "drift"
    if ($Mode -eq "Report") { Write-WatchdogLog "[OK] Tum gorevler beklenen kayitla uyumlu." }
}
if ($Mode -eq "Report" -and $failLines.Count -eq 0) { Write-WatchdogLog "[OK] Kritik gorevlerde basarisiz son calisma yok." }
if ($Mode -eq "Report") { foreach ($f in $failLines) { Write-WatchdogLog "[BASARISIZ] $f" } }

# ---------------------------------------------------------------------------
# 3) Telegram bot liveness
# ---------------------------------------------------------------------------
if ($Expected.PSObject.Properties["bot"] -and $Expected.bot) {
    $botTaskName = [string]$Expected.bot.task
    $botTask = Get-ScheduledTask -TaskName $botTaskName -ErrorAction SilentlyContinue
    $lockPath = Join-Path $StateDir ([string]$Expected.bot.lock_file)
    $botLog   = Join-Path $StateDir ([string]$Expected.bot.log_file)
    $staleMin = 15
    if ($Expected.bot.PSObject.Properties["stale_log_minutes"]) { $staleMin = [int]$Expected.bot.stale_log_minutes }

    if ($botTask -and [string]$botTask.State -ne "Disabled") {
        $botPid = 0
        if (Test-Path -LiteralPath $lockPath) {
            $raw = [string](Get-Content -LiteralPath $lockPath -Raw -ErrorAction SilentlyContinue)
            if ($raw -match "PID=(\d+)") { $botPid = [int]$Matches[1] }
        }
        $alive = $false
        if ($botPid -gt 0) {
            $p = Get-Process -Id $botPid -ErrorAction SilentlyContinue
            $alive = [bool]($p -and $p.ProcessName -match "python")
        }

        if ($alive) {
            Clear-Notified $State "bot_dead"
            $fi = Get-Item -LiteralPath $botLog -ErrorAction SilentlyContinue
            $ageMin = if ($fi) { ((Get-Date) - $fi.LastWriteTime).TotalMinutes } else { 0 }
            if ($Mode -eq "Report") {
                Write-WatchdogLog ("[OK] Bot calisiyor (PID {0}), log {1:N1} dk once yazildi." -f $botPid, $ageMin)
            }
            if ($ageMin -gt $staleMin -and $uptimeMin -ge 5) {
                $msg = "Bot sureci calisiyor (PID $botPid) ama log $([int]$ageMin) dakikadir yazilmadi; takilmis olabilir. Otomatik durdurulmadi."
                if ($Mode -eq "Report") { Write-WatchdogLog "[SAPMA] $msg" }
                elseif (-not (Test-AlreadyNotified $State "bot_stale" "$botPid")) {
                    Send-WatchdogAlert "Telegram botu sessiz" $msg
                    Set-Notified $State "bot_stale" "$botPid"
                }
            } else {
                Clear-Notified $State "bot_stale"
            }
        } elseif ($Mode -eq "Report") {
            Write-WatchdogLog "[SAPMA] Bot sureci calismiyor (kilit PID: $botPid)."
        } elseif ($uptimeMin -lt 3) {
            Write-WatchdogLog "[BEKLE] Bot calismiyor ama sistem yeni acildi ($([int]$uptimeMin) dk); bu tur atlandi."
        } else {
            $hourAgo = (Get-Date).AddHours(-1)
            $recent = @($State.bot_restarts | Where-Object { $_ -and ([datetime]$_ -gt $hourAgo) })
            if ($recent.Count -ge $MaxBotRestartsPerHour) {
                if (-not (Test-AlreadyNotified $State "bot_dead" "giveup")) {
                    Send-WatchdogAlert "Telegram botu calismiyor" "Son 1 saatte $($recent.Count) yeniden baslatma denendi, bot ayakta kalmadi. Elle inceleme gerekli (telegram-bot.log)."
                    Set-Notified $State "bot_dead" "giveup"
                }
            } else {
                Write-WatchdogLog "[BOT] Bot sureci calismiyor (kilit PID: $botPid); gorev uzerinden yeniden baslatiliyor."
                if ([string]$botTask.State -eq "Running") {
                    Stop-ScheduledTask -TaskName $botTaskName -ErrorAction SilentlyContinue
                    Start-Sleep -Seconds 2
                }
                if (Test-Path -LiteralPath $lockPath) { Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue }
                Start-ScheduledTask -TaskName $botTaskName -ErrorAction SilentlyContinue
                $recent += (Get-Date).ToString("s")
                $State.bot_restarts = @($recent)
                Start-Sleep -Seconds 12
                $newPid = 0
                if (Test-Path -LiteralPath $lockPath) {
                    $raw2 = [string](Get-Content -LiteralPath $lockPath -Raw -ErrorAction SilentlyContinue)
                    if ($raw2 -match "PID=(\d+)") { $newPid = [int]$Matches[1] }
                }
                $ok = ($newPid -gt 0) -and [bool](Get-Process -Id $newPid -ErrorAction SilentlyContinue)
                if ($ok) {
                    Send-WatchdogAlert "Telegram botu yeniden baslatildi" "Bot sureci durmustu; saglik bekcisi gorev uzerinden yeniden baslatti (yeni PID $newPid)."
                } else {
                    Send-WatchdogAlert "Telegram botu baslatilamadi" "Yeniden baslatma denendi ama 12 sn icinde yeni bot sureci gorulmedi. Sonraki turda tekrar denenecek."
                }
            }
        }
    } elseif ($Mode -eq "Report") {
        Write-WatchdogLog "[BILGI] Bot gorevi yok veya devre disi; bot kontrolu atlandi."
    }
}

Save-WatchdogState $State
exit 0
