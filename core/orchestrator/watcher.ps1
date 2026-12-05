<#
.SYNOPSIS
    Config-driven Autonomous Knowledge Engine (AKE) orchestrator watcher.
#>
param(
    [string]$ConfigPath = "",

    [ValidateSet("CourseLoop", "HomeworkLoop", "NewFileWatch", "DailyAudit", "Organize")]
    [string]$Mode = "NewFileWatch",

    [string]$Course = "",

    [int]$WindowMinutes = 45
)

$ErrorActionPreference = "SilentlyContinue"
. (Join-Path $PSScriptRoot "config-loader.ps1")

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

$LogFile       = Join-Path $ScriptDir "izleyici.log"
$LiveLogFile   = Join-Path $ScriptDir "canli-cikti.log"
$LockFile      = Join-Path $ScriptDir ".running.lock"
$QueueFile     = Join-Path $ScriptDir "oncelik-kuyrugu.json"
$SessionsFile  = Join-Path $ScriptDir "oturumlar.json"
$TriageLogFile = Join-Path $ScriptDir "triyaj-kayitlari.json"
$GeminiPauseFile = Join-Path $ScriptDir ".gemini-quota-pause.json"
$AuditRetryFile  = Join-Path $ScriptDir "tekrar-denetim-kuyrugu.json"

$AgyExe        = $Cfg.Paths.AgyExe
$MarkItDownExe = $Cfg.Paths.MarkItDownExe
$PdflatexExe   = if ($Cfg.Paths.PdflatexExe) { $Cfg.Paths.PdflatexExe } else { "pdflatex" }
$MatlabExe     = $Cfg.Paths.MatlabExe
$LockTtlMin    = [int]$Cfg.Scheduler.LockTtlMinutes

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

function Write-Log([string]$Msg) {
    if ((Test-Path -LiteralPath $LogFile) -and ((Get-Item -LiteralPath $LogFile).Length -gt 5242880)) {
        Move-Item -Path $LogFile -Destination (Join-Path $ScriptDir "izleyici.log.old") -Force
    }
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] [$Mode $Course] $Msg" -Encoding UTF8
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

function Acquire-Lock {
    if (Test-Path -LiteralPath $LockFile) {
        $lockedPid = 0
        try { $lockedPid = [int]((Get-Content -LiteralPath $LockFile -Raw -Encoding UTF8).Trim()) } catch { $lockedPid = 0 }
        $procAlive = $false
        if ($lockedPid -gt 0) {
            $proc = Get-Process -Id $lockedPid -ErrorAction SilentlyContinue
            if ($proc -and ($proc.ProcessName -match "powershell|pwsh")) {
                $procAlive = $true
            }
        }
        $age = (Get-Date) - (Get-Item -LiteralPath $LockFile).LastWriteTime
        if ($procAlive -and ($age.TotalMinutes -lt $LockTtlMin)) {
            Write-Log "Baska bir agy islemi devam ediyor (lock aktif, PID: $lockedPid), atlaniyor."
            return $false
        }
        Write-Log "[BAYAT_KILIT_TEMIZLENDI] Onceki surec (PID: $lockedPid) artik calismiyor veya suresi doldu; kilit sifirlandi."
        Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
    }
    Set-Content -Path $LockFile -Value $PID -Encoding UTF8
    return $true
}

function Release-Lock {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
}

function Get-RawFiles([string]$CourseName) {
    $pendingRoot = Join-Path $RootDir "$CourseName\00_Ham_Materyaller\Islenmeyi_Bekleyenler"
    if (-not (Test-Path -LiteralPath $pendingRoot)) {
        return @()
    }
    return @(Get-ChildItem -Recurse -File -Path $pendingRoot | Where-Object { $AllowedExts -contains $_.Extension.ToLower() })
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
    for ($i = 1; $i -le $MaxChecks; $i++) {
        if (Test-InternetConnection) { return $true }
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

function Save-AgySessionRecord([string]$TargetDesc, [string]$Model, [string]$ConvId, [int]$ExitCode, $DurationSec = $null, $TotalTokens = $null) {
    if ([string]::IsNullOrWhiteSpace($ConvId)) { return }
    $list = @(Get-AgySessions)
    $list += [PSCustomObject]@{
        Timestamp      = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
        Target         = $TargetDesc
        Model          = $Model
        ConversationId = $ConvId
        ResumeCmd      = "agy --conversation $ConvId"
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
    if ([string]::IsNullOrWhiteSpace($AgyExe) -or (-not (Test-Path -LiteralPath $AgyExe))) {
        Write-Log "HATA: agy.exe bulunamadi: $AgyExe"
        return $false
    }
    if (-not (Test-InternetConnection)) {
        if (-not (Wait-ForInternet 8 5)) {
            Write-Log "[BAGLANTI_YOK] Internet baglantisi yok (40sn beklendi), agy baslatilmadi -> Hedef: $TargetDesc"
            return $false
        }
        Write-Log "[BAGLANTI_GELDI] Uyanma sonrasi internet baglantisi kuruldu -> Hedef: $TargetDesc"
    }
    if (-not (Ensure-TurnLock)) { return $false }

    $errLogFile = Join-Path $ScriptDir "canli-hata.log"
    $safePrompt = '"' + (($PromptText -replace "`r?`n", " ") -replace '"', '\"') + '"'
    $resumeId = Get-LastSessionId $TargetDesc $Model

    for ($attempt = 1; $attempt -le 2; $attempt++) {
        $argStr = "-p $safePrompt --model $Model --output-format json --dangerously-skip-permissions"
        if ($resumeId) {
            $argStr += " --conversation $resumeId"
        }
        $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
        Set-Content -Path $LiveLogFile -Value "=== [$ts] [$Mode $Course] Model: $Model (Deneme $attempt) | Hedef: $TargetDesc ===" -Encoding UTF8
        Write-Log "agy baslatiliyor (Deneme $attempt, Max ${TimeoutMinutes}dk) -> Model: $Model | Hedef: $TargetDesc"
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $AgyExe
        $psi.Arguments = $argStr
        $psi.WorkingDirectory = $RootDir
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $proc = [System.Diagnostics.Process]::Start($psi)
        $outTask = $proc.StandardOutput.ReadToEndAsync()
        $errTask = $proc.StandardError.ReadToEndAsync()
        $finished = $proc.WaitForExit($TimeoutMinutes * 60 * 1000)
        if (-not $finished) {
            Write-Log "[ZAMAN_ASIMI] agy ($TimeoutMinutes dk) suresini asti, sonlandiriliyor -> $TargetDesc"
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
            $jsonLine = ($rawOut -split "`r?`n" | Where-Object { $_ -match '"conversation_id"' } | Select-Object -Last 1)
            if ($jsonLine) {
                try {
                    $j = $jsonLine | ConvertFrom-Json
                    $convId = $j.conversation_id
                    $durSec = $j.duration_seconds
                    if ($j.usage) { $totTok = $j.usage.total_tokens }
                    if ($j.response) { Add-Content -Path $LiveLogFile -Value $j.response -Encoding UTF8 }
                    else { Add-Content -Path $LiveLogFile -Value $rawOut -Encoding UTF8 }
                } catch {
                    Add-Content -Path $LiveLogFile -Value $rawOut -Encoding UTF8
                }
            } else {
                Add-Content -Path $LiveLogFile -Value $rawOut -Encoding UTF8
            }
        }
        if ($convId) {
            $resumeId = $convId
            Save-AgySessionRecord $TargetDesc $Model $convId $code $durSec $totTok
            Write-Log "[OTURUM] ID: $convId | Komut: agy --conversation $convId | Hedef: $TargetDesc"
        }

        Write-Log "agy tamamlandi (ExitCode: $code) | Hedef: $TargetDesc"
        if ($code -eq 0) { return $true }

        $errText = ""
        if (Test-Path -LiteralPath $errLogFile) {
            try { $errText = Get-Content -LiteralPath $errLogFile -Raw -Encoding UTF8 } catch { }
        }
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
            return $false
        }
        break
    }
    return $false
}

function Test-GeminiQuotaPaused {
    if (-not (Test-Path -LiteralPath $GeminiPauseFile)) { return $false }
    try {
        $data = Get-Content -LiteralPath $GeminiPauseFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $until = [datetime]::Parse($data.PauseUntil)
        if ((Get-Date) -lt $until) {
            return $true
        }
        Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
    } catch {
        Remove-Item -LiteralPath $GeminiPauseFile -Force -ErrorAction SilentlyContinue
    }
    return $false
}

function Set-GeminiQuotaPauseFromLog {
    $errLog = Join-Path $ScriptDir "canli-hata.log"
    if (-not (Test-Path -LiteralPath $errLog)) { return }
    $raw = Get-Content -LiteralPath $errLog -Raw -Encoding UTF8
    if ($raw -notmatch "(?i)(RESOURCE_EXHAUSTED|Individual quota reached|429)") { return }

    $pauseHours = 4.0
    if ($raw -match "Resets in\s+(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?") {
        $h = if ($matches[1]) { [int]$matches[1] } else { 0 }
        $m = if ($matches[2]) { [int]$matches[2] } else { 0 }
        $s = if ($matches[3]) { [int]$matches[3] } else { 0 }
        $totalSec = ($h * 3600) + ($m * 60) + $s
        if ($totalSec -gt 0) {
            $pauseUntil = (Get-Date).AddSeconds($totalSec)
        } else {
            $pauseUntil = (Get-Date).AddHours($pauseHours)
        }
    } else {
        $pauseUntil = (Get-Date).AddHours($pauseHours)
    }

    $obj = [PSCustomObject]@{
        PausedAt   = (Get-Date).ToString("o")
        PauseUntil = $pauseUntil.ToString("o")
        Reason     = "GEMINI_SHARED_QUOTA_EXHAUSTED (429)"
    }
    $obj | ConvertTo-Json | Set-Content -Path $GeminiPauseFile -Encoding UTF8
    Write-Log ("[GEMINI_ORTAK_KOTA_BEKLEME] Gemini ortak kotasi doldu; " + $pauseUntil.ToString("yyyy-MM-dd HH:mm") + " tarihine kadar dogrudan yedek modeller kullanilacak.")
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
    if (-not (Test-GeminiQuotaPaused)) {
        if (Invoke-Agy $PrimaryGemini $PromptText $TargetDesc $TimeoutMinutes) {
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

    foreach ($fb in $ExternalFallbacks) {
        if (Invoke-Agy $fb $PromptText $TargetDesc $TimeoutMinutes) {
            if (($fb -like "gpt-oss*") -and (-not [string]::IsNullOrWhiteSpace($RetryTagOnGpt))) {
                Add-AuditRetryRecord $RetryTagOnGpt
            }
            return $true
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
    return $false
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

function Compile-LatexZeroToken([string]$TexPath, [string]$TargetDesc = "") {
    if (-not (Test-Path -LiteralPath $TexPath)) {
        Write-Log "[LATEX_0_TOKEN_UYARI] .tex dosyasi bulunamadi: $TexPath"
        return $false
    }
    $texFile = Get-Item -LiteralPath $TexPath
    $workDir = $texFile.DirectoryName
    $pdfPath = Join-Path $workDir ($texFile.BaseName + ".pdf")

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
            Write-Log "[LATEX_0_TOKEN_OK] PDF 0 tokenla derlendi: $pdfPath"
            return $true
        }
        if ($pass -eq 1) {
            Write-Log "[LATEX_0_TOKEN_DUZELTME] pdflatex hatasi, kisa duzeltme turu aciliyor -> $TargetDesc"
            $fixPrompt = "Su LaTeX dosyasinda derleme hatasi olustu: $TexPath. Hata ozeti: $errOut. Sadece hatayi duzeltip $TexPath dosyasini guncelle; pdflatex calistirma."
            if (-not (Invoke-HydrogenLowAgy $fixPrompt "$TargetDesc (LaTeX Duzeltme)" 10)) {
                return $false
            }
        }
    }
    Write-Log "[LATEX_0_TOKEN_HATA] PDF derlenemedi: $TexPath"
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
        [void](Ensure-MarkItDownSidecar $_ "Root")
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
                [void](Ensure-MarkItDownSidecar $_ $c)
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
        $cp = Get-MarkItDownCachePath $job.File $job.Scope
        $needsBuild = (-not (Test-Path -LiteralPath $cp)) -or ((Get-Item -LiteralPath $cp).LastWriteTimeUtc -lt $job.File.LastWriteTimeUtc)
        if ($needsBuild) {
            [void](Ensure-MarkItDownSidecar $job.File $job.Scope)
            $pdfDone++
        }
    }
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
        $f = $item.File
        $courseLabel = if ($item.Course) { $item.Course } else { "Belirsiz (Kok Dizin)" }
        $triageScope = if ($item.Course) { $item.Course } else { "Root" }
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

function Expand-PendingZips {
    $syncExts = $AllowedExts + @(".xlsx", ".xlsm", ".m")
    $zipJobs = @()

    Get-ChildItem -File -Path $RootDir -Filter "*.zip" -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        $matchedCourse = Resolve-CourseFromFileName $_.Name
        if ($matchedCourse -and ($Courses -contains $matchedCourse)) {
            $zipJobs += [PSCustomObject]@{ Course = $matchedCourse; File = $_ }
        }
    }

    foreach ($c in $Courses) {
        $courseRoot = Join-Path $RootDir $c
        $hamPath    = Join-Path $courseRoot "00_Ham_Materyaller"
        $archiveDir = Join-Path $hamPath "_Arsiv_Zipleri"
        $doneDir    = Join-Path $hamPath "Islenenler"

        if (Test-Path -LiteralPath $courseRoot) {
            Get-ChildItem -File -Path $courseRoot -Filter "*.zip" -ErrorAction SilentlyContinue | ForEach-Object {
                $zipJobs += [PSCustomObject]@{ Course = $c; File = $_ }
            }
        }
        if (Test-Path -LiteralPath $hamPath) {
            Get-ChildItem -Recurse -File -Path $hamPath -Filter "*.zip" -ErrorAction SilentlyContinue | Where-Object {
                ($_.FullName -notlike "$archiveDir\*") -and
                ($_.FullName -notlike "$doneDir\*")
            } | ForEach-Object {
                $zipJobs += [PSCustomObject]@{ Course = $c; File = $_ }
            }
        }
    }

    foreach ($job in $zipJobs) {
        $c   = $job.Course
        $zip = $job.File
        if (-not (Test-Path -LiteralPath $zip.FullName)) { continue }

        $hamPath    = Join-Path $RootDir "$c\00_Ham_Materyaller"
        $pendingDir = Join-Path $hamPath "Islenmeyi_Bekleyenler"
        $doneDir    = Join-Path $hamPath "Islenenler"
        $archiveDir = Join-Path $hamPath "_Arsiv_Zipleri"
        $otherDir   = Join-Path $hamPath "_Diger_Dosyalar"
        $tempDir    = Join-Path $env:TEMP ("ake_zip_" + [guid]::NewGuid().ToString("N"))

        try {
            New-Item -ItemType Directory -Path $tempDir -Force | Out-Null
            Expand-Archive -LiteralPath $zip.FullName -DestinationPath $tempDir -Force -ErrorAction Stop

            $extractedCount = 0
            Get-ChildItem -Recurse -File -Path $tempDir -ErrorAction SilentlyContinue | ForEach-Object {
                if ($_.FullName -match "(?i)(__MACOSX|\\.DS_Store$|\\Thumbs\\.db$)") { return }
                $ext = $_.Extension.ToLower()
                if ($syncExts -contains $ext) {
                    $targetDir = if ($_.BaseName -match $SolutionPattern) { $doneDir } else { $pendingDir }
                    Move-RawFileSafe $_ $targetDir
                    $extractedCount++
                } else {
                    Move-RawFileSafe $_ $otherDir
                }
            }

            Move-RawFileSafe $zip $archiveDir
            Write-Log "[ZIP_ACILDI] $c / $($zip.Name) -> $extractedCount dosya cikartildi, arsivlendi."
        } catch {
            Write-Log "[UYARI] Zip acilamadi ($c / $($zip.Name)): $($_.Exception.Message)"
        } finally {
            if (Test-Path -LiteralPath $tempDir) {
                Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
}

function Sync-RawMaterialFolders {
    Expand-PendingZips
    $syncExts = $AllowedExts + @(".xlsx", ".xlsm", ".m")

    Get-ChildItem -File -Path $RootDir -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.Name -match $RootProtectedPattern) { return }
        $ext = $_.Extension.ToLower()
        if ($syncExts -notcontains $ext) { return }
        $matchedCourse = Resolve-CourseFromFileName $_.Name
        if ($matchedCourse -and ($Courses -contains $matchedCourse)) {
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
                Move-RawFileSafe $_ $pdfKonuDir
            }
        }

        $odevRoot = Join-Path $rootPath "02_Odev_Cozumleri"
        if (Test-Path -LiteralPath $odevRoot) {
            Get-ChildItem -File -Path $odevRoot -Filter "*.pdf" | ForEach-Object {
                Move-RawFileSafe $_ $pdfOdevDir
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
                Move-RawFileSafe $_ (Join-Path $odevRoot $_.BaseName)
            }
        }
    }

    Sync-MarkItDownCache 8
}

function Invoke-HomeworkTwoStage([string]$CourseName, [System.IO.FileInfo]$TargetFile, [string]$Label) {
    $base    = $TargetFile.BaseName
    $odevDir = Join-Path $RootDir "$CourseName\02_Odev_Cozumleri\$base"
    if (-not (Test-Path -LiteralPath $odevDir)) { New-Item -ItemType Directory -Path $odevDir -Force | Out-Null }
    $mdPath  = Join-Path $odevDir "$base.md"
    $texPath = Join-Path $RootDir "$CourseName\03_LaTeX_Kaynaklari\$base.tex"

    $mdDone = (Test-Path -LiteralPath $mdPath) -and ((Get-Content -LiteralPath $mdPath -Raw -Encoding UTF8) -match "<!--\s*TAMAMLANDI\s*-->")
    if (-not $mdDone) {
        $hwHint = Get-SidecarPromptHint $TargetFile $CourseName "Homework"
        $matlabCmdHint = if ($MatlabExe) { "$MatlabExe -batch" } else { "matlab -batch" }
        $p1 = "$Label tespit edildi: $($TargetFile.FullName). '$SkillSolverPath' kurallarini uygula. Sadece $CourseName\01_Konu_Anlatimlari, $CourseName\02_Odev_Cozumleri (onceki odevlere atif varsa) ve 00_Ham_Materyaller kaynaklarina dayanarak sorulari soru soru ve alt sistemleri sistem sistem (parca parca bolmeden, butunluklu sekilde) coz ve sonucu $mdPath dosyasina yazip sonuna <!-- TAMAMLANDI --> ekle. AI oldugu belli olan meta-uyari kutulari, 'Kaynaklar' listesi, 'ExitCode' gibi ifadeler ve yapay sablon basliklari KULLANMA; gercek ogrenci diliyle yaz. EGER odevde MATLAB kodu/simulasyon/grafik isteniyorsa Python/matplotlib ile taklit ETME; .m dosyalarini otomasyon/gizli pencere/export satirlari ve AI yorumlari olmadan sade ogrenci kodu olarak $odevDir\matlab\ altina yaz, disaridan yerel MATLAB ($matlabCmdHint) ile sararak calistirip 300 dpi PNG figurleri $odevDir\grafikler\ altina uret, gercek sayisal ciktilari, figur yollarini ve tam MATLAB kodunu $mdPath icine eksiksiz ekle. BU ASAMADA KESINLIKLE .tex olusturma ve pdflatex calistirma." + $hwHint
        [void](Invoke-HomeworkBrainAgy $p1 "$CourseName / $($TargetFile.Name) (Asama 1 Cozum)")
        $mdDone = (Test-Path -LiteralPath $mdPath) -and ((Get-Content -LiteralPath $mdPath -Raw -Encoding UTF8) -match "<!--\s*TAMAMLANDI\s*-->")
    }

    if ($mdDone -and (-not (Has-CompletedPdf $CourseName $base))) {
        $p2 = "Tamamlanmis odev cozumu: $mdPath. '$SkillLatexPath' kurallarini uygula (preambulde \renewcommand{\familydefault}{\sfdefault}, \begin{document} sonrasi \sffamily, \pagestyle{empty}, duzyazida gereksiz \texttt yok). Eger $odevDir\grafikler\ altinda MATLAB figurleri varsa \usepackage{graphicx} ile tam yolla gom; $mdPath icindeki MATLAB kodunu \usepackage{listings}, \usepackage{matlab-prettifier}, \usepackage{upquote} ile (style=Matlab-editor, upquote=true, columns=fullflexible, numbers=none, frame=none, breaklines=true) ekle. SADECE $texPath dosyasini yaz; pdflatex calistirma ve dosya tasima (sistem 0 tokenla derleyecek)."
        if (Invoke-HydrogenLowAgy $p2 "$CourseName / $($TargetFile.Name) (Asama 2 PDF)" 20) {
            [void](Compile-LatexZeroToken $texPath "$CourseName / $($TargetFile.Name)")
        }
        return $true
    }
    return $mdDone
}

function Run-OldTopicBatch([string]$PreferredCourse, [int]$Limit) {
    $order = @()
    if ($PreferredCourse -and ($Courses -contains $PreferredCourse)) { $order += $PreferredCourse }
    foreach ($c in $Courses) {
        if ($order -notcontains $c) { $order += $c }
    }

    $processed = 0
    while ($processed -lt $Limit) {
        $didOne = $false
        foreach ($c in $order) {
            $incomplete = Get-IncompleteMarkdownList $c "01_Konu_Anlatimlari"
            $pending = Get-RawFiles $c | Where-Object {
                ($_.BaseName -notmatch $HomeworkPattern) -and ($_.BaseName -notmatch $ProjectSkipPattern) -and (-not (Has-CompletedPdf $c $_.BaseName))
            }
            if (($incomplete.Count -eq 0) -and ($pending.Count -eq 0)) { continue }

            $wf = Get-WorkflowName $c
            $wfPath = Join-Path $RootDir ".agent\workflows\$wf"
            $wfHint = if (Test-Path -LiteralPath $wfPath) { "'$wfPath' dosyasindaki kurallari ve " } else { "" }
            $targetName = if ($incomplete.Count -gt 0) { $incomplete[0].Name + " (devam)" } else { $pending[0].Name }
            $topicHint = if ($incomplete.Count -eq 0 -and $pending.Count -gt 0) { Get-SidecarPromptHint $pending[0] $c "Topic" } else { "" }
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

function Run-DailyAudit {
    $cutoff = (Get-Date).AddHours(-24)
    $dateTag = Get-Date -Format "yyyy-MM-dd"
    $reportPath = Join-Path $ScriptDir "denetim-raporu-$dateTag.md"

    $recentFiles = @()
    $mechIssues  = @()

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

    $nonReportRecentFiles = @($recentFiles | Where-Object { $reportAuditTargets -notcontains $_ })
    $unauditedDiagramFiles = @($unauditedDiagramFiles | Where-Object { $reportAuditTargets -notcontains $_ })

    if (($recentFiles.Count -eq 0) -and ($mechIssues.Count -eq 0) -and ($unauditedDiagramFiles.Count -eq 0) -and ($reportAuditTargets.Count -eq 0)) {
        Write-Log "Son 24 saatte yeni dosya, mekanik sorun ve denetlenmemis diyagram/rapor dosyasi bulunamadi, gece denetimi atlandi; yalnizca ozet PDF uretilecek."
        $quietPrompt = "Son 24 saatte ($dateTag) yeni dokuman uretilmedi. '$SkillLatexPath' kurallarina uygun (\usepackage{lmodern}, \usepackage{hyperref}, \begin{document} sonrasi \sffamily) kisa bir Gunluk Ozet .tex dosyasini $summaryTex yoluna yaz, $ScriptDir icinde pdflatex ile 2 kez derleyip PDF olustur, olusan PDF'i '$summaryPdf' yoluna tasi ve $ScriptDir icindeki gecici .aux/.log/.out/.toc/.tex dosyalarini sil."
        [void](Invoke-HydrogenStandardAgy $quietPrompt "Gunluk Ozet PDF ($dateTag)" 20)
        return
    }

    # Section B: Topic notes, homework & diagrams audit
    $allAuditTargets = @($nonReportRecentFiles + $unauditedDiagramFiles | Sort-Object -Unique)
    $auditOk = $false
    $needsRevision = $false

    if (($allAuditTargets.Count -gt 0) -or ($mechIssues.Count -gt 0)) {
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
   - ## Revize Gerektiren Dosyalar (sorunlu dosya yoksa 'Yok' yaz; varsa her dosya icin tam dosya yolu + yapilacak duzeltmeyi net yaz)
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
                    $rpPrompt = "Daha once son yedek model ile cozulen/uretilen '$hedef' ciktisini ilgili dersin 02_Odev_Cozumleri ve 03_LaTeX_Kaynaklari klasorlerinde bul, tum hesaplamalari/formulleri/rapor mizanpajini/sonuclari dogrula, hata varsa duzelt ve PDF'i guncelle."
                    $doneRetry = if ($kind -in @("PROJE", "RAPOR", "CARBON_RAPOR_DENETIM")) {
                        Invoke-ReportAuditCarbonAgy $rpPrompt "Tekrar Dogrulama ($kind - $($ri.AddedAt))"
                    } else {
                        Invoke-HomeworkBrainAgy $rpPrompt "Tekrar Dogrulama ($kind - $($ri.AddedAt))"
                    }
                    if (-not $doneRetry) { $remainingRetry += $ri }
                } elseif (Test-Path -LiteralPath $ri.ReportPath) {
                    $rpPrompt = "Onceki gece denetim raporu ($($ri.ReportPath)) kapsamindaki tum .md ve .tex dosyalarini — OZELLIKLE DIYAGRAM VE GRAFLARI — tekrar denetle, eksik/hata varsa duzelt ve rapor sonuna <!-- TEKRAR_DENETIM_TAMAM --> ekle."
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
    if ($needsRevision) {
        $fixPrompt = "Denetim raporu hazir: $reportPath. Rapordaki 'Revize Gerektiren Dosyalar' altindaki tum maddeleri ilgili .md ve .tex dosyalarinda yuksek kaliteyle duzelt. 1. ONCELIK: Bozuk, yanlis yonlu, dugum/etiket hatali, ust uste binen veya islevsiz TikZ/PGFPlots diyagramlarini ve graflarini duzgun ve fiziksel olarak dogru ciz; ardindan eksik icerik ve formulleri tamamla. Duzeltmeler bitince raporun sonuna <!-- DUZELTME_UYGULANDI --> ekle. PDF derlemesini bir sonraki adim yapacak."
        $fixApplied = Invoke-AuditBrainAgy $fixPrompt "Gece Cerrahi Duzeltme ($dateTag)" $reportPath
    }

    $compileStepText = if ($needsRevision -and $fixApplied) {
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
     c) Gece Sonu Denetim ve Revizyon Sonuclari
   - $ScriptDir icinde pdflatex ile art arda 2 kez derle, olusan PDF dosyasini '$summaryPdf' yoluna tasi ve $ScriptDir icindeki gecici .aux, .log, .out, .toc ve .tex dosyalarini temizle.
"@

    [void](Invoke-HydrogenStandardAgy $summaryPrompt "Gece PDF Derleme + Gunluk Ozet ($dateTag)" 25)

    if ($auditOk -and ((-not $needsRevision) -or $fixApplied)) {
        foreach ($tf in $diagramScanFiles) {
            if (Test-Path -LiteralPath $tf.FullName) {
                $diagramState[$tf.FullName] = (Get-Item -LiteralPath $tf.FullName).LastWriteTimeUtc.ToString("o")
            }
        }
        $diagramState | ConvertTo-Json -Depth 3 | Set-Content -Path $neonDiagramStateFile -Encoding UTF8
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
        $Items | ConvertTo-Json -Depth 3 | Set-Content -Path $QueueFile -Encoding UTF8
    }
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
            $isFresh = ($f.CreationTime -ge $cutoff) -or ($f.LastWriteTime -ge $cutoff) -or $prevNewMap.ContainsKey($key)
            $isOdev  = ($f.BaseName -match $HomeworkPattern) -or ($f.BaseName -match $ProjectSkipPattern)
            $tier = if ($isFresh -and (-not $isOdev)) { "1_Yeni_Konu" }
                    elseif ($isFresh -and $isOdev)    { "2_Yeni_Odev" }
                    elseif (-not $isOdev)             { "3_Eski_Konu" }
                    else                              { "4_Eski_Odev" }
            $queueList += [PSCustomObject]@{
                Tier      = $tier
                Course    = $c
                IsNew     = [bool]$isFresh
                Category  = if ($isOdev) { "Odev/Proje" } else { "Konu" }
                FileName  = $f.Name
                LastWrite = $f.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss")
            }
        }
    }

    $sorted = @($queueList | Sort-Object Tier, Course, FileName)
    Save-PriorityQueue $sorted
    return ,$sorted
}

function Process-NewFilesWithRules([int]$Minutes, [int]$MaxItems = 10) {
    $cutoff = (Get-Date).AddMinutes(-$Minutes)
    $queueItems = @(Update-PriorityQueue $Minutes)
    $totalTopicsProcessed = 0

    $queues = @{}
    foreach ($c in $Courses) {
        $q = @()
        $newQueueNames = @($queueItems | Where-Object { $_.Course -eq $c -and $_.IsNew -eq $true } | ForEach-Object { $_.FileName })
        $newFiles = @(Get-RawFiles $c | Where-Object {
            (($_.CreationTime -ge $cutoff) -or ($_.LastWriteTime -ge $cutoff) -or ($newQueueNames -contains $_.Name)) -and
            (-not (Is-RawFileProcessed $c $_))
        } | Sort-Object LastWriteTime -Descending)

        if (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue) {
            try {
                $profDone = [int](Invoke-ProfileFastSteps -Config $Cfg -Course $c -NewFiles $newFiles -Limit ([Math]::Max(1, $MaxItems - $totalTopicsProcessed)))
                $totalTopicsProcessed += $profDone
            } catch {
                Write-Log "[HOOK_UYARI] Invoke-ProfileFastSteps ($c) hatasi: $($_.Exception.Message)"
            }
        }

        foreach ($target in $newFiles) {
            if (($target.BaseName -notmatch $HomeworkPattern) -and ($target.BaseName -notmatch $ProjectSkipPattern)) {
                $q += [PSCustomObject]@{ Kind = "Topic"; Course = $c; File = $target }
            }
        }
        $queues[$c] = $q
    }

    $indices = @{}
    foreach ($c in $Courses) { $indices[$c] = 0 }

    while ($totalTopicsProcessed -lt $MaxItems) {
        $progressed = $false
        foreach ($c in $Courses) {
            if ($totalTopicsProcessed -ge $MaxItems) { break }
            $idx = $indices[$c]
            $q = $queues[$c]
            if ($idx -lt $q.Count) {
                $item = $q[$idx]
                $indices[$c] = $idx + 1
                $t = $item.File
                $base = $t.BaseName
                $mdOut  = Join-Path $RootDir "$c\01_Konu_Anlatimlari\$base.md"
                $texOut = Join-Path $RootDir "$c\03_LaTeX_Kaynaklari\$base.tex"
                $noteHint = if ($base -match "(?i)(ders|kasim|aralik|ocak|subat|mart|nisan|mayis|ekim|eylul|el[\s_\-]?yaz|lecture|notes)") {
                    " NOT: Ogrenci ders notu olabilir; olasi formul/yazim hatalarini ayni dersin kaynaklariyla kontrol edip duzeltmeleri kutuyla belirt."
                } else { "" }
                $topicHint = Get-SidecarPromptHint $t $c "Topic"
                $prompt = "Kaynak dosya: $($t.FullName). Klasor taramasi veya baska dosya kesfi YAPMA. '$SkillSummaryPath' kurallarina gore kaynaga sadik kalarak konu anlatimi/ozetini Turkce (teknik terimler Ingilizce) olarak $mdOut dosyasina yazip sonuna <!-- TAMAMLANDI --> ekle; ardindan '$SkillLatexPath' standartlarinda (\usepackage{lmodern}, \renewcommand{\familydefault}{\sfdefault}, \sffamily, \pagestyle{empty}) tam derlenebilir LaTeX belgesini $texOut dosyasina yaz. pdflatex calistirma ve kaynak dosyayi tasima (sistem bunlari 0 tokenla yapacak).$noteHint$topicHint"
                $useLow = ($base -match "(?i)(formula|sheet|ozet|summary|soln|guide|recap|table)")
                $okRun = if ($useLow) { Invoke-HydrogenLowAgy $prompt "$c / $($t.Name)" 20 } else { Invoke-HydrogenStandardAgy $prompt "$c / $($t.Name)" 20 }
                if ($okRun) {
                    [void](Compile-LatexZeroToken $texOut "$c / $($t.Name)")
                    Move-RawFileToProcessed $c $t
                    $totalTopicsProcessed++
                    $progressed = $true
                }
            }
        }
        if (-not $progressed) { break }
    }

    if ($totalTopicsProcessed -gt 0) {
        return $totalTopicsProcessed
    }

    foreach ($c in $Courses) {
        $newQueueNames = @($queueItems | Where-Object { $_.Course -eq $c -and $_.IsNew -eq $true } | ForEach-Object { $_.FileName })
        $newHw = Get-RawFiles $c | Where-Object {
            (($_.CreationTime -ge $cutoff) -or ($_.LastWriteTime -ge $cutoff) -or ($newQueueNames -contains $_.Name)) -and
            (-not (Has-CompletedPdf $c $_.BaseName)) -and
            ($_.BaseName -match $HomeworkPattern) -and
            ($_.BaseName -notmatch $ProjectSkipPattern)
        } | Sort-Object LastWriteTime -Descending

        if ($newHw.Count -gt 0) {
            $target = $newHw | Select-Object -First 1
            if (Invoke-HomeworkTwoStage $c $target "Yeni eklenen odev dosyasi") {
                return 1
            }
        }
    }

    return 0
}

# Load optional profile hooks after all core helpers are defined
$HookPath = Get-AkeProfileHookPath -Config $Cfg
if ($HookPath) {
    . $HookPath
}

try {
    if (-not (Test-Path -LiteralPath $LockFile)) {
        Sync-RawMaterialFolders
    }
    [void](Update-PriorityQueue $WindowMinutes)

    if ($Mode -eq "Organize") {
        Sync-RawMaterialFolders
        [void](Invoke-ScatteredAndMediaTriage 10)
        exit 0
    }

    if ($Mode -eq "DailyAudit") {
        [void](Invoke-ScatteredAndMediaTriage 5)
        Run-DailyAudit
        exit 0
    }

    if ($Mode -eq "NewFileWatch") {
        $maxWatch = 10
        $doneTriage = Invoke-ScatteredAndMediaTriage 3
        $doneNew = Process-NewFilesWithRules $WindowMinutes ([Math]::Max(1, $maxWatch - $doneTriage))
        $rem = $maxWatch - $doneTriage - $doneNew
        if ($rem -gt 0) {
            $prefCourse = if ($Courses.Count -gt 0) { $Courses[0] } else { "" }
            $doneOldTopics = Run-OldTopicBatch $prefCourse $rem
            $rem = $rem - $doneOldTopics
            if (($doneOldTopics -eq 0) -and ($rem -gt 0)) {
                if (Get-Command Invoke-ProfileHeavySteps -ErrorAction SilentlyContinue) {
                    if ((Invoke-ProfileHeavySteps -Config $Cfg -Limit 1) -gt 0) { exit 0 }
                }
                if (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue) {
                    if ((Invoke-ProfileFastSteps -Config $Cfg -Limit 1) -gt 0) { exit 0 }
                }
                foreach ($c in $Courses) {
                    $hwPending = Get-RawFiles $c | Where-Object {
                        ($_.BaseName -match $HomeworkPattern) -and ($_.BaseName -notmatch $ProjectSkipPattern) -and (-not (Has-CompletedPdf $c $_.BaseName))
                    }
                    if ($hwPending.Count -gt 0) {
                        [void](Invoke-HomeworkTwoStage $c $hwPending[0] "Eski odev dosyasi")
                        exit 0
                    }
                }
            }
        }
        exit 0
    }

    if ((Process-NewFilesWithRules 60 10) -gt 0) {
        exit 0
    }

    if ($Mode -eq "CourseLoop") {
        if (-not $Course) { exit 0 }
        [void](Run-OldTopicBatch $Course 2)
        exit 0
    }

    if ($Mode -eq "HomeworkLoop") {
        if (Get-Command Invoke-ProfileHeavySteps -ErrorAction SilentlyContinue) {
            if ((Invoke-ProfileHeavySteps -Config $Cfg -Limit 1) -gt 0) { exit 0 }
        }
        if (Get-Command Invoke-ProfileFastSteps -ErrorAction SilentlyContinue) {
            if ((Invoke-ProfileFastSteps -Config $Cfg -Limit 1) -gt 0) { exit 0 }
        }
        foreach ($c in $Courses) {
            $hwPending = Get-RawFiles $c | Where-Object {
                ($_.BaseName -match $HomeworkPattern) -and ($_.BaseName -notmatch $ProjectSkipPattern) -and (-not (Has-CompletedPdf $c $_.BaseName))
            }
            if ($hwPending.Count -gt 0) {
                [void](Invoke-HomeworkTwoStage $c $hwPending[0] "Eski odev dosyasi")
                exit 0
            }
        }
        exit 0
    }
}
finally {
    if ($script:LockAcquired) {
        try { Sync-RawMaterialFolders } catch { }
        try { [void](Update-PriorityQueue $WindowMinutes) } catch { }
        try {
            $mapScript = Join-Path $PSScriptRoot "map-generator.ps1"
            if (Test-Path -LiteralPath $mapScript) { & $mapScript -ConfigPath $Cfg.ConfigPath | Out-Null }
        } catch { }
        Release-Lock
    }
}
