<#
.SYNOPSIS
    Wi-Fi auto-reconnect helper for Autonomous Knowledge Engine.
    Can be dot-sourced (Ensure-AkeWifiConnected) or executed directly (-RunCheck).
#>
param(
    [switch]$RunCheck,
    [string]$ConfigPath = "",
    [switch]$QuietWhenOnline
)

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

function Test-AkeInternetConnection {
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

function Get-AkeWifiInterfaceInfo {
    $out = & netsh wlan show interfaces 2>$null
    if (-not $out) { return $null }

    $name = ""
    $state = ""
    $ssid = ""
    $profile = ""
    $radioOff = $false

    foreach ($line in $out) {
        $l = [string]$line
        if ($l -match '^\s*(?:Name|Ad)\s*:\s*(.+?)\s*$') {
            if (-not $name) { $name = $matches[1].Trim() }
        } elseif ($l -match '^\s*(?:State|Durum)\s*:\s*(.+?)\s*$') {
            if (-not $state) { $state = $matches[1].Trim() }
        } elseif ($l -match '^\s*SSID\s*:\s*(.+?)\s*$') {
            if (-not $ssid) { $ssid = $matches[1].Trim() }
        } elseif ($l -match '^\s*(?:Profile|Profil)\s*:\s*(.+?)\s*$') {
            if (-not $profile) { $profile = $matches[1].Trim() }
        } elseif ($l -match 'Software Off|Hardware Off|Yaz.l.m Kapal.|Donan.m Kapal.') {
            $radioOff = $true
        }
    }

    if (-not $name) { return $null }
    return [PSCustomObject]@{
        Name     = $name
        State    = $state
        SSID     = $ssid
        Profile  = $profile
        RadioOff = $radioOff
    }
}

function Get-AkeSavedWifiProfiles {
    $out = & netsh wlan show profiles 2>$null
    $profiles = New-Object System.Collections.Generic.List[string]
    if (-not $out) { return @() }
    foreach ($line in $out) {
        $l = [string]$line
        if ($l -match '^\s*(?:All User Profile|Current User Profile|T.m Kullan.c. Profili|Ge.erli Kullan.c. Profili)\s*:\s*(.+?)\s*$') {
            $p = $matches[1].Trim()
            if ($p -and -not $profiles.Contains($p)) {
                [void]$profiles.Add($p)
            }
        }
    }
    return @($profiles)
}

function Get-AkeVisibleWifiNetworks {
    param([string]$InterfaceName = "")
    $argsList = @("wlan", "show", "networks", "mode=bssid")
    if ($InterfaceName) {
        $argsList = @("wlan", "show", "networks", "interface=$InterfaceName", "mode=bssid")
    }
    $out = & netsh @argsList 2>$null
    $bestBySsid = @{}
    if (-not $out) { return @() }

    $currentSsid = ""
    foreach ($line in $out) {
        $l = [string]$line
        if ($l -match '^\s*SSID\s+\d+\s*:\s*(.*)$') {
            $currentSsid = $matches[1].Trim()
            if ($currentSsid -and (-not $bestBySsid.ContainsKey($currentSsid))) {
                $bestBySsid[$currentSsid] = 0
            }
        } elseif ($currentSsid -and ($l -match '^\s*(?:Signal|Sinyal)\s*:\s*(\d+)\s*%')) {
            $sig = [int]$matches[1]
            if ($sig -gt $bestBySsid[$currentSsid]) {
                $bestBySsid[$currentSsid] = $sig
            }
        }
    }

    $results = @()
    foreach ($k in $bestBySsid.Keys) {
        $results += [PSCustomObject]@{
            SSID   = $k
            Signal = [int]$bestBySsid[$k]
        }
    }
    return @($results | Sort-Object -Property Signal -Descending)
}

function Ensure-AkeWifiConnected {
    param(
        [string]$LogFile = "",
        [string]$LockDir = "",
        [int]$MaxProfilesToTry = 5,
        [int]$WaitAfterConnectSec = 12,
        [switch]$QuietWhenOnline
    )

    $writeLog = {
        param([string]$Msg)
        if ($LogFile) {
            try {
                $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
                [void](Add-SharedText $LogFile "[$ts] [WifiOtoBaglan] $Msg")
            } catch { }
        }
    }

    if (Test-AkeInternetConnection) {
        if (-not $QuietWhenOnline) {
            & $writeLog "[WIFI_OK] Internet baglantisi aktif."
        }
        return $true
    }

    # Lightweight lock to avoid overlapping reconnect attempts
    $lockPath = if ($LockDir) { Join-Path $LockDir ".wifi-reconnect.lock" } else { "" }
    if ($lockPath) {
        try {
            if (Test-Path -LiteralPath $lockPath) {
                $ageSec = ((Get-Date) - (Get-Item -LiteralPath $lockPath).LastWriteTime).TotalSeconds
                if ($ageSec -lt 60) {
                    Start-Sleep -Seconds 3
                    return (Test-AkeInternetConnection)
                }
            }
            Set-Content -Path $lockPath -Value "$PID" -Encoding ASCII -ErrorAction SilentlyContinue
        } catch { }
    }

    try {
        $iface = Get-AkeWifiInterfaceInfo
        if (-not $iface) {
            & $writeLog "[WIFI_YOK] Etkin bir Wi-Fi arayuzu bulunamadi."
            return $false
        }
        if ($iface.RadioOff) {
            & $writeLog "[WIFI_KAPALI] Wi-Fi radyosu kapali ($($iface.Name)); otomatik baglanti atlandi."
            return $false
        }

        $savedProfiles = @(Get-AkeSavedWifiProfiles)
        if ($savedProfiles.Count -eq 0) {
            & $writeLog "[WIFI_PROFIL_YOK] Kayitli Wi-Fi profili bulunamadi."
            return $false
        }

        # Map lowercase profile name -> exact saved profile name
        $savedMap = @{}
        foreach ($p in $savedProfiles) {
            $k = $p.ToLowerInvariant()
            if (-not $savedMap.ContainsKey($k)) { $savedMap[$k] = $p }
        }

        # Scan visible networks (retry once after 3s if scan list is empty right after wake)
        $visible = @(Get-AkeVisibleWifiNetworks -InterfaceName $iface.Name)
        if ($visible.Count -eq 0) {
            Start-Sleep -Seconds 3
            $visible = @(Get-AkeVisibleWifiNetworks -InterfaceName $iface.Name)
        }

        $candidates = New-Object System.Collections.Generic.List[object]
        $seen = @{}

        # If currently associated to a saved profile without internet, try reconnecting it first after disconnect
        $isZombieConnected = ($iface.State -match '(?i)connected|ba.l.') -and (-not [string]::IsNullOrWhiteSpace($iface.Profile))
        if ($isZombieConnected) {
            $curKey = $iface.Profile.ToLowerInvariant()
            if ($savedMap.ContainsKey($curKey)) {
                $curSig = 0
                foreach ($v in $visible) {
                    if ($v.SSID.ToLowerInvariant() -eq $curKey) { $curSig = $v.Signal; break }
                }
                [void]$candidates.Add([PSCustomObject]@{ Profile = $savedMap[$curKey]; Signal = $curSig; WasCurrent = $true })
                $seen[$curKey] = $true
            }
        }

        foreach ($v in $visible) {
            $vk = $v.SSID.ToLowerInvariant()
            if ($savedMap.ContainsKey($vk) -and (-not $seen.ContainsKey($vk))) {
                [void]$candidates.Add([PSCustomObject]@{ Profile = $savedMap[$vk]; Signal = $v.Signal; WasCurrent = $false })
                $seen[$vk] = $true
            }
        }

        if ($candidates.Count -eq 0) {
            & $writeLog "[WIFI_AG_YOK] Internet yok; menzilde kayitli Wi-Fi agi bulunamadi (gorunur ag: $($visible.Count))."
            return $false
        }

        $candNames = ($candidates | Select-Object -First $MaxProfilesToTry | ForEach-Object { "$($_.Profile)($($_.Signal)%)" }) -join ", "
        & $writeLog "[WIFI_ARANIYOR] Internet yok; kayitli aglara baglaniliyor -> $candNames"

        $tried = 0
        foreach ($cand in $candidates) {
            if ($tried -ge $MaxProfilesToTry) { break }
            $tried++

            if ($cand.WasCurrent) {
                & netsh wlan disconnect interface="$($iface.Name)" 2>$null | Out-Null
                Start-Sleep -Seconds 2
            }

            $connOut = & netsh wlan connect name="$($cand.Profile)" interface="$($iface.Name)" 2>&1
            $waited = 0
            while ($waited -lt $WaitAfterConnectSec) {
                Start-Sleep -Seconds 2
                $waited += 2
                if (Test-AkeInternetConnection) {
                    & $writeLog "[WIFI_BAGLANDI] Kayitli aga baglanildi: $($cand.Profile) (sinyal: $($cand.Signal)%, sure: ${waited}sn)"
                    return $true
                }
            }
        }

        & $writeLog "[WIFI_BASARISIZ] $tried kayitli ag denendi ancak internet baglantisi kurulamadi."
        return $false
    } finally {
        if ($lockPath -and (Test-Path -LiteralPath $lockPath)) {
            Remove-Item -LiteralPath $lockPath -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($RunCheck) {
    $ErrorActionPreference = "SilentlyContinue"
    $loaderPath = Join-Path $PSScriptRoot "config-loader.ps1"
    $logFile = ""
    $lockDir = ""
    if (Test-Path -LiteralPath $loaderPath) {
        . $loaderPath
        $cfg = Get-AkeConfig -ConfigPath $ConfigPath
        if ($cfg -and $cfg.StateDir) {
            $lockDir = $cfg.StateDir
            $logFile = Join-Path $cfg.StateDir "izleyici.log"
        }
    }
    $ok = Ensure-AkeWifiConnected -LogFile $logFile -LockDir $lockDir -QuietWhenOnline:$QuietWhenOnline
    if ($ok) { exit 0 } else { exit 1 }
}
