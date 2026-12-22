<#
.SYNOPSIS
    Unified sleep/hibernate and scheduled wake power-management script for Autonomous Knowledge Engine.
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("Sleep", "Wake")]
    [string]$Action,

    [string]$ConfigPath = ""
)

$ErrorActionPreference = "SilentlyContinue"
. (Join-Path $PSScriptRoot "config-loader.ps1")
$WifiReconnectPs1 = Join-Path $PSScriptRoot "wifi-reconnect.ps1"
if (Test-Path -LiteralPath $WifiReconnectPs1) {
    # wifi-reconnect.ps1 has its own param() block; dot-sourcing it rebinds $ConfigPath to ""
    # in this scope, which silently switched every run to the bundled example workspace.
    $__AkeCfgPathArg = $ConfigPath
    . $WifiReconnectPs1
    $ConfigPath = $__AkeCfgPathArg
}

$Cfg        = Get-AkeConfig -ConfigPath $ConfigPath
$RootDir    = $Cfg.WorkspaceRoot
$ScriptDir  = $Cfg.StateDir
if (-not (Test-Path -LiteralPath $ScriptDir)) {
    New-Item -ItemType Directory -Path $ScriptDir -Force | Out-Null
}
$LockFile   = Join-Path $ScriptDir ".running.lock"
$LogFile    = Join-Path $ScriptDir "izleyici.log"
$WatcherPs1 = Join-Path $PSScriptRoot "watcher.ps1"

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

function Write-PowerLog {
    param([string]$Tag, [string]$Msg)
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    [void](Add-SharedText $LogFile "[$ts] [$Tag] $Msg")
}

function Test-MinuteWindow {
    param([int]$StartMin, [int]$EndMin)
    $now = Get-Date
    $totalMin = ($now.Hour * 60) + $now.Minute
    if ($StartMin -le $EndMin) {
        return ($totalMin -ge $StartMin -and $totalMin -le $EndMin)
    }
    return ($totalMin -ge $StartMin -or $totalMin -le $EndMin)
}

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;

public static class AkePowerHelper {
    [StructLayout(LayoutKind.Sequential)]
    struct LASTINPUTINFO {
        public uint cbSize;
        public uint dwTime;
    }

    [DllImport("kernel32.dll")]
    public static extern uint SetThreadExecutionState(uint esFlags);

    [DllImport("user32.dll")]
    static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);

    public static double GetIdleSeconds() {
        LASTINPUTINFO lii = new LASTINPUTINFO();
        lii.cbSize = (uint)Marshal.SizeOf(typeof(LASTINPUTINFO));
        if (!GetLastInputInfo(ref lii)) return 999999;
        uint elapsedTicks = unchecked((uint)Environment.TickCount - lii.dwTime);
        return elapsedTicks / 1000.0;
    }
}
"@ -ErrorAction SilentlyContinue

if ($Action -eq "Sleep") {
    $sleepStart = $Cfg.Scheduler.SleepWindowStartMin
    $sleepEnd   = $Cfg.Scheduler.SleepWindowEndMin
    $extEnd     = $sleepEnd + 90

    # Guard against running missed sleep tasks during daytime/evening
    if (-not (Test-MinuteWindow -StartMin $sleepStart -EndMin $sleepEnd)) {
        $nowStr = Get-Date -Format "HH:mm:ss"
        Write-PowerLog "SistemUyut   " "Gece uyutma saat penceresi ($sleepStart-$sleepEnd dk) disinda tetiklendi ($nowStr); bilgisayar acik birakiliyor."
        exit 0
    }

    Write-PowerLog "SistemUyut   " "Gece uyutma kontrolu baslatildi."

    # 1. Wait for active watcher process or lock file to clear (max 60 minutes)
    $maxWaitMin = 60
    $waited = 0
    while ($waited -lt ($maxWaitMin * 60)) {
        $watcherProcs = Get-CimInstance Win32_Process -Filter "Name='powershell.exe' OR Name='pwsh.exe'" -ErrorAction SilentlyContinue |
            Where-Object { ($_.CommandLine -like "*watcher.ps1*") -or ($_.CommandLine -like "*akademik-izleyici.ps1*") }
        if ((Test-Path -LiteralPath $LockFile) -or $watcherProcs) {
            Start-Sleep -Seconds 15
            $waited += 15
        } else {
            break
        }
    }

    # 2. Wait briefly for filesystem / cloud sync flush
    Write-PowerLog "SistemUyut   " "Izleyici tamamlandi. Senkronizasyon icin 60 sn bekleniyor..."
    Start-Sleep -Seconds 60

    # 3. Wait if GoogleDriveFS is actively uploading (max 5 minutes)
    $driveCheck = 0
    while ($driveCheck -lt 300) {
        $driveProcs = Get-Process -Name "GoogleDriveFS" -ErrorAction SilentlyContinue
        if (-not $driveProcs) { break }
        $cpu1 = ($driveProcs | Measure-Object -Property CPU -Sum).Sum
        Start-Sleep -Seconds 10
        $driveProcs2 = Get-Process -Name "GoogleDriveFS" -ErrorAction SilentlyContinue
        $cpu2 = ($driveProcs2 | Measure-Object -Property CPU -Sum).Sum
        if (($cpu2 - $cpu1) -lt 0.5) {
            break
        }
        $driveCheck += 10
    }

    # 4. Active user guard: do not hibernate if user interacted in the last 10 minutes
    $minIdleSec = 600
    $userWaitSec = 0
    $maxUserWaitSec = 3600
    try {
        $idleSec = [AkePowerHelper]::GetIdleSeconds()
        if ($idleSec -lt $minIdleSec) {
            Write-PowerLog "SistemUyut   " ("Kullanici bilgisayari aktif kullaniyor (son girdi: " + [int]$idleSec + " sn once). Bos kalmasi bekleniyor...")
        }
        while (($idleSec -lt $minIdleSec) -and ($userWaitSec -lt $maxUserWaitSec) -and (Test-MinuteWindow -StartMin $sleepStart -EndMin $extEnd)) {
            Start-Sleep -Seconds 30
            $userWaitSec += 30
            $idleSec = [AkePowerHelper]::GetIdleSeconds()
        }
        if ($idleSec -lt $minIdleSec) {
            Write-PowerLog "SistemUyut   " "Kullanici hala aktif oldugu icin gece hazirda bekletme iptal edildi."
            exit 0
        }
    } catch { }

    # 5. Final window verification
    if (-not (Test-MinuteWindow -StartMin $sleepStart -EndMin $extEnd)) {
        $nowStr = Get-Date -Format "HH:mm:ss"
        Write-PowerLog "SistemUyut   " "Bekleme sonrasi gece penceresi asildi ($nowStr); hazirda bekletme iptal edildi."
        exit 0
    }

    Write-PowerLog "SistemUyut   " "Tum islemler tamamlandi. Bilgisayar hazirda bekletme (Hibernate) moduna aliniyor."
    & shutdown.exe /h
    exit 0
}

if ($Action -eq "Wake") {
    $wakeStart = $Cfg.Scheduler.WakeWindowStartMin
    $wakeEnd   = $Cfg.Scheduler.WakeWindowEndMin

    if (-not (Test-MinuteWindow -StartMin $wakeStart -EndMin $wakeEnd)) {
        Write-PowerLog "SistemUyandir" "Zamanlanmis sabah uyandirma araligi ($wakeStart-$wakeEnd dk) disinda tetiklendi; islem atlandi."
        exit 0
    }

    $now = Get-Date
    $lastStartOrWake = $null
    try {
        $os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
        if ($os -and $os.LastBootUpTime) {
            $lastStartOrWake = [datetime]$os.LastBootUpTime
        }
    } catch { }

    try {
        $wakeEvt = Get-WinEvent -FilterHashtable @{
            LogName      = 'System'
            ProviderName = 'Microsoft-Windows-Power-Troubleshooter','Microsoft-Windows-Kernel-Power'
            Id           = 1, 107, 507
            StartTime    = $now.AddHours(-12)
        } -MaxEvents 5 -ErrorAction SilentlyContinue | Select-Object -First 1

        if ($wakeEvt -and ((-not $lastStartOrWake) -or ($wakeEvt.TimeCreated -gt $lastStartOrWake))) {
            $lastStartOrWake = $wakeEvt.TimeCreated
        }
    } catch { }

    $awakeSec = if ($lastStartOrWake) { ($now - $lastStartOrWake).TotalSeconds } else { 0 }
    $idleSec  = [AkePowerHelper]::GetIdleSeconds()

    if ($awakeSec -gt 240) {
        $awakeMin = [math]::Round($awakeSec / 60.0, 1)
        Write-PowerLog "SistemUyandir" "Bilgisayar zaten $awakeMin dakikadir acik; otomatik uyandirma islemleri atlandi."
        exit 0
    }

    if (($idleSec -lt 60) -and (($awakeSec -le 0) -or ($idleSec -lt ($awakeSec - 3)))) {
        Write-PowerLog "SistemUyandir" "Kullanici aktif (son girdi: $([int]$idleSec) sn once); otomatik uyandirma islemleri atlandi."
        exit 0
    }

    Write-PowerLog "SistemUyandir" "Sabah uyandirma tetiklendi; sistem uyanik tutuluyor."

    & powercfg /change standby-timeout-ac 0 2>$null
    & powercfg /change hibernate-timeout-ac 0 2>$null
    & powercfg /setacvalueindex SCHEME_CURRENT SUB_SLEEP UNATTENDSLEEP 0 2>$null
    & powercfg /setdcvalueindex SCHEME_CURRENT SUB_SLEEP UNATTENDSLEEP 0 2>$null
    & powercfg /setactive SCHEME_CURRENT 2>$null

    [void][AkePowerHelper]::SetThreadExecutionState([uint32]0x80000001)

    Start-Sleep -Seconds 5
    if (Get-Command Ensure-AkeWifiConnected -ErrorAction SilentlyContinue) {
        [void](Ensure-AkeWifiConnected -LogFile $LogFile -LockDir $ScriptDir -QuietWhenOnline)
    }
    Start-Sleep -Seconds 10
    if (Test-Path -LiteralPath $WatcherPs1) {
        $winMin = $Cfg.Scheduler.WindowMinutes
        & powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File $WatcherPs1 -ConfigPath $Cfg.ConfigPath -Mode NewFileWatch -WindowMinutes $winMin
    }
    exit 0
}
