<#
.SYNOPSIS
    Ders sistemini bu Windows'a kurar: çalışma alanı, dersler, beceriler, panel ve zamanlanmış görevler.

.DESCRIPTION
    Var olan config.yaml, workspace.json, .env ve becerilerin üzerine yazmaz; ders eklemek için yeniden
    çalıştırılabilir. Zamanlanmış görev yalnız -Gorevler verilirse kurulur.

.EXAMPLE
    .\scripts\kur.ps1 -CalismaAlani "D:\Dersler" -Dersler FIZ_101,MAT_102 -YalnizClaude
    .\scripts\kur.ps1 -CalismaAlani "D:\Dersler" -Gorevler
    .\scripts\kur.ps1 -CalismaAlani "D:\Dersler" -GorevleriKaldir
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$CalismaAlani,
    [string[]]$Dersler = @(),
    [switch]$YalnizClaude,
    [switch]$Gorevler,
    [switch]$TelegramBotu,
    [switch]$ProjeZamanlayici,
    [switch]$UyutUyandir,
    [switch]$GorevleriKaldir
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$CalismaAlani = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CalismaAlani).TrimEnd('\')
$Config = Join-Path $CalismaAlani "config.yaml"
$WsFile = Join-Path $CalismaAlani "workspace.json"
$Launcher = Join-Path $CalismaAlani ".agent\scripts\gizli-calistir.vbs"
$PanelDir = Join-Path $CalismaAlani "Akademik_Izleyici_Paneli"

function Read-Text([string]$Path) { [System.IO.File]::ReadAllText($Path, $Utf8) }
function Write-Text([string]$Path, [string]$Text) { [System.IO.File]::WriteAllText($Path, $Text, $Utf8) }
function Write-Ok([string]$Text) { Write-Host "[TAMAM] $Text" -ForegroundColor Green }

function Get-TaskPrefix {
    if ((Read-Text $Config) -cmatch '(?m)^\s*task_prefix\s*:\s*["'']?([A-Za-z0-9_\-]+)') { return $Matches[1] }
    return "AKE_"
}

$TaskNames = @("YeniDosya", "Gece_Denetim", "Saglik_Bekcisi", "Proje_Zamanlayici", "Telegram_Bot", "Uyut", "Uyandir")

if ($GorevleriKaldir) {
    if (-not (Test-Path -LiteralPath $Config)) { throw "config.yaml bulunamadı: $Config" }
    $prefix = Get-TaskPrefix
    foreach ($name in $TaskNames) {
        $task = Get-ScheduledTask -TaskName "$prefix$name" -ErrorAction SilentlyContinue
        # Aynı önekle kurulmuş başka bir çalışma alanının görevine dokunma
        if ($task -and ($task.Actions | Where-Object { $_.Arguments -like "*$Config*" })) {
            Unregister-ScheduledTask -TaskName "$prefix$name" -Confirm:$false
            Write-Ok "Görev kaldırıldı: $prefix$name"
        }
    }
    return
}

# 1. Dersler: workspace.json
New-Item -ItemType Directory -Path $CalismaAlani -Force | Out-Null
$Dersler = @($Dersler | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
foreach ($ders in $Dersler) {
    # -cnotmatch: Türkçe Windows'ta harf duyarsız eşleşme "I" harfini a-z dışında sayar
    if ($ders -cnotmatch '^[A-Za-z0-9]+(_[A-Za-z0-9]+)*$') {
        throw "Ders kodu yalnız İngilizce harf, rakam ve alt çizgi içersin (ör. FIZ_101): $ders"
    }
}
$isNew = -not (Test-Path -LiteralPath $WsFile)
if ($isNew -and -not $Dersler) { throw "İlk kurulumda ders ver, ör. -Dersler FIZ_101,MAT_102" }
$ws = Read-Text $(if ($isNew) { Join-Path $Repo "workspace.example.json" } else { $WsFile }) | ConvertFrom-Json
if ($isNew) {
    $ws.workspace_name = Split-Path -Leaf $CalismaAlani
    foreach ($old in @($ws.courses) + "GEN_100") {
        $ws.course_aliases.PSObject.Properties.Remove($old)
        $ws.descriptions.PSObject.Properties.Remove($old)
        $ws.community_map.PSObject.Properties.Remove($old)
    }
    foreach ($group in "1", "2", "3", "4") { $ws.group_names.PSObject.Properties.Remove($group) }
    $ws.courses = @()
    $ws.triage_extra_targets = @("General")
}
$group = 100
foreach ($ders in $Dersler) {
    if (@($ws.courses) -contains $ders) { continue }
    $ws.courses = @(@($ws.courses) + $ders)
    # FIZ_101 kodu dosya adında "FIZ 101", "fiz-101" veya "FIZ101" olarak da geçebilir
    $code = ($ders -creplace '[Ii]', '[Iiİı]') -replace '_', '[\s_\-]?'
    $pattern = '(?i)(?<![A-Za-z0-9])' + $code + '(?![0-9])'
    $ws.course_aliases | Add-Member -NotePropertyName $ders -NotePropertyValue $pattern -Force
    $ws.descriptions | Add-Member -NotePropertyName $ders -NotePropertyValue $ders -Force
    while ($ws.group_names.PSObject.Properties["$group"]) { $group++ }
    $ws.community_map | Add-Member -NotePropertyName $ders -NotePropertyValue $group -Force
    $ws.group_names | Add-Member -NotePropertyName "$group" -NotePropertyValue $ders -Force
}
Write-Text $WsFile ($ws | ConvertTo-Json -Depth 8)
Write-Ok "Dersler: $(@($ws.courses) -join ', ')"

# 2. config.yaml, .env ve araç denetimi
$configIsNew = -not (Test-Path -LiteralPath $Config)
& (Join-Path $PSScriptRoot "setup.ps1") -NonInteractive -WorkspaceRoot $CalismaAlani
if ($YalnizClaude) {
    if ($configIsNew) {
        $map = @{ homework = "claude:opus:medium"; project = "claude:opus:medium"; audit = "claude:sonnet:medium"
                  report_audit = "claude:opus:medium"; standard = "claude:sonnet:medium"; light = "claude:haiku" }
        $text = Read-Text $Config
        foreach ($key in $map.Keys) {
            $text = [regex]::Replace($text, "(?m)^(\s+${key}_primary:).*$", "`$1 `"$($map[$key])`"")
        }
        $text = [regex]::Replace($text, '(?m)^models:\s*$',
            "models:`n  terminology_primary: `"claude:haiku`"`n  terminology_fallbacks:`n    - `"claude:sonnet:low`"")
        Write-Text $Config $text
        Write-Ok "Tüm işler Claude Code ile yapılacak (agy gerekmez)"
    } else {
        Write-Warning "config.yaml zaten vardı; -YalnizClaude uygulanmadı. models: bölümünü elle düzenle."
    }
}

# 3. Ders klasörleri
$folders = "00_Ham_Materyaller\Islenmeyi_Bekleyenler", "00_Ham_Materyaller\Islenenler", "01_Konu_Anlatimlari",
           "02_Odev_Cozumleri", "03_LaTeX_Kaynaklari\TeX", "03_LaTeX_Kaynaklari\PDF"
foreach ($ders in @($ws.courses)) {
    foreach ($folder in $folders) {
        New-Item -ItemType Directory -Path (Join-Path $CalismaAlani "$ders\$folder") -Force | Out-Null
    }
}

# 4. Beceriler: motor ve panel bu Türkçe adları arar. Kopyalar kişiye göre düzenlenebilir.
$skills = [ordered]@{
    "konu-anlatimi" = "summary-notes"; "soru-cozucu" = "problem-solver"; "latex-asistan-v2" = "latex-formatter"
    "sinav-paketi" = "exam-pack"; "pptx-sunum-asistani" = "presentation-helper"; "dosya-haritasi" = "file-map"
    "akademik-izleyici-bakim" = "system-maintenance"; "telegram-bot-bakim" = "system-maintenance"
}
foreach ($name in $skills.Keys) {
    $target = Join-Path $CalismaAlani ".agent\skills\$name"
    if (Test-Path -LiteralPath (Join-Path $target "SKILL.md")) { continue }
    New-Item -ItemType Directory -Path $target -Force | Out-Null
    $text = (Read-Text (Join-Path $Repo "core\skills-core\$($skills[$name])\SKILL.md")).Replace("<ENGINE_ROOT>", $Repo)
    Write-Text (Join-Path $target "SKILL.md") ([regex]::Replace($text, '(?m)^name:.*$', "name: $name"))
}
Write-Ok "Beceriler: $CalismaAlani\.agent\skills"

# 5. Başlatıcılar
Write-Text $Launcher @'
' Verilen komutu pencere acmadan calistirir ve cikis kodunu dondurur.
Dim shell, cmd, i
Set shell = CreateObject("WScript.Shell")
For i = 0 To WScript.Arguments.Count - 1
    cmd = cmd & " """ & WScript.Arguments(i) & """"
Next
WScript.Quit shell.Run(Trim(cmd), 0, True)
'@
New-Item -ItemType Directory -Path $PanelDir -Force | Out-Null
$server = @'
"""Paneli bu çalışma alanının ayarlarıyla başlatır (kur.ps1 tarafından üretildi)."""

import os
import runpy
import sys

CORE_SERVER = r"@@REPO@@\core\dashboard\server.py"
CONFIG = r"@@CONFIG@@"

if __name__ == "__main__":
    os.environ.setdefault("AKE_CONFIG", CONFIG)
    sys.argv = [CORE_SERVER, "--config", CONFIG, *sys.argv[1:]]
    runpy.run_path(CORE_SERVER, run_name="__main__")
'@
Write-Text (Join-Path $PanelDir "izleyici-paneli-sunucu.py") $server.Replace("@@REPO@@", $Repo).Replace("@@CONFIG@@", $Config)

Set-StrictMode -Off   # motorun yükleyicisi eksik ayarları boş kabul eder
. (Join-Path $Repo "core\orchestrator\config-loader.ps1")
$cfg = Get-AkeConfig -ConfigPath $Config
$python = $cfg.Paths.PythonExe
$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
$url = "http://$($cfg.Dashboard.Host):$($cfg.Dashboard.Port)"
[System.IO.File]::WriteAllText((Join-Path $PanelDir "PANELI_AC.bat"), @"
@echo off
chcp 65001 >nul
start "" "$pythonw" "%~dp0izleyici-paneli-sunucu.py"
timeout /t 3 /nobreak >nul
start "" "$url"
"@.Replace("`r`n", "`n").Replace("`n", "`r`n"), $Utf8)
Write-Ok "Panel: $PanelDir\PANELI_AC.bat  ($url)"

# 6. Zamanlanmış görevler
if ($Gorevler) {
    $prefix = Get-TaskPrefix
    $core = Join-Path $Repo "core"
    $ps = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    $psArgs = @($ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File")
    $watcher = $psArgs + "$core\orchestrator\watcher.ps1", "-ConfigPath", $Config, "-Mode"
    $me = "$env:USERDOMAIN\$env:USERNAME"
    $soon = (Get-Date).AddMinutes(5)
    function New-Repeat([int]$Minutes) {
        New-ScheduledTaskTrigger -Once -At $soon -RepetitionInterval (New-TimeSpan -Minutes $Minutes)
    }

    $plan = @(
        @{ Name = "YeniDosya"; Cmd = $watcher + "NewFileWatch"; Trigger = (New-Repeat 15); Limit = 120 }
        @{ Name = "Gece_Denetim"; Cmd = $watcher + "NightPipeline"; Limit = 120
           Trigger = (New-ScheduledTaskTrigger -Daily -At "00:00") }
        @{ Name = "Saglik_Bekcisi"; Trigger = (New-Repeat 5); Limit = 2
           Cmd = $psArgs + "$core\orchestrator\health-watchdog.ps1", "-ConfigPath", $Config }
    )
    if ($ProjeZamanlayici) {
        $plan += @{ Name = "Proje_Zamanlayici"; Trigger = (New-Repeat 60); Limit = 10
                    Cmd = @($python, "$core\orchestrator\project_scheduler.py", "--workspace", $CalismaAlani, "--config", $Config) }
    }
    if ($TelegramBotu) {
        if ((Read-Text (Join-Path $CalismaAlani ".env")) -notmatch '(?m)^TELEGRAM_BOT_TOKEN=\S+') {
            throw "Önce $CalismaAlani\.env içine TELEGRAM_BOT_TOKEN ve TELEGRAM_ALLOWED_USER_ID yaz"
        }
        $plan += @{ Name = "Telegram_Bot"; Trigger = (New-Repeat 5); Limit = 0
                    Cmd = @($python, "$core\integrations\telegram\bot.py", "--config", $Config) }
    }

    if ($UyutUyandir) {
        # Saatler config.yaml penceresinin içinde kalmalı; power-manager.ps1 pencere dışında çalışmaz
        $power = $psArgs + "$core\orchestrator\power-manager.ps1", "-ConfigPath", $Config, "-Action"
        $sleepAt = [datetime]::Today.AddMinutes(($cfg.Scheduler.SleepWindowStartMin + 10) % 1440)
        $wakeAt = [datetime]::Today.AddMinutes(($cfg.Scheduler.WakeWindowStartMin + 5) % 1440)
        $plan += @{ Name = "Uyut"; Cmd = $power + "Sleep"; Limit = 180
                    Trigger = (New-ScheduledTaskTrigger -Daily -At $sleepAt) }
        $plan += @{ Name = "Uyandir"; Cmd = $power + "Wake"; Limit = 120; Wake = $true
                    Trigger = (New-ScheduledTaskTrigger -Daily -At $wakeAt) }
    }

    $expected = @()
    foreach ($item in $plan) {
        $name = "$prefix$($item.Name)"
        $existing = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        if ($existing -and -not ($existing.Actions | Where-Object { $_.Arguments -like "*$Config*" })) {
            throw "'$name' görevi başka bir kuruluma ait. config.yaml içindeki task_prefix değerini değiştir."
        }
        $arguments = (@("//B", $Launcher) + $item.Cmd | ForEach-Object { "`"$_`"" }) -join " "
        $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\wscript.exe" -Argument $arguments
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes $item.Limit) `
            -WakeToRun:([bool]$item.Wake)
        $principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $item.Trigger -Settings $settings `
            -Principal $principal -Force | Out-Null
        Write-Ok "Görev: $name"
        $expected += [ordered]@{ name = $name; state = $(if ($item.Name -eq "Telegram_Bot") { "Running" } else { "Ready" })
                                 logon_type = "Interactive"; critical = ($item.Name -ne "Saglik_Bekcisi")
                                 wake_to_run = [bool]$item.Wake }
    }
    $registry = [ordered]@{
        ignore_results = 0, 267008, 267009, 267011, 267014
        overlap_results = , 2147946720
        tasks = $expected
    }
    if ($TelegramBotu) {
        $registry.bot = [ordered]@{ task = "${prefix}Telegram_Bot"; lock_file = ".telegram-bot.lock"
                                    log_file = "telegram-bot.log"; stale_log_minutes = 15 }
    }
    Write-Text (Join-Path $CalismaAlani "beklenen-gorevler.json") ($registry | ConvertTo-Json -Depth 5)
}

Write-Host ""
Write-Host "Kurulum bitti. Ders materyalini şuraya bırak:" -ForegroundColor Cyan
Write-Host "  $CalismaAlani\<DERS>\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
if (-not $Gorevler) { Write-Host "Otomatik çalışsın istersen aynı komutu -Gorevler ile yeniden çalıştır." }
