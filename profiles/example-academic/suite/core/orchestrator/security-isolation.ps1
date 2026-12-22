<#
.SYNOPSIS
    Staging isolation, local workspace Git snapshot, and archive security helpers
    for Autonomous Knowledge Engine (PowerShell 5.1 compatible).
#>

Set-StrictMode -Off

function Get-AkePropValue {
    <#
    .SYNOPSIS
        Safely reads a named property or key from a PSCustomObject or hashtable.
    #>
    param(
        $Object,
        [string[]]$Names,
        $Default = $null
    )

    if ($null -eq $Object) { return $Default }
    foreach ($name in $Names) {
        if ($Object -is [System.Collections.IDictionary]) {
            if ($Object.Contains($name) -and $null -ne $Object[$name]) {
                return $Object[$name]
            }
        } else {
            $prop = $Object.PSObject.Properties[$name]
            if ($prop -and $null -ne $prop.Value) {
                return $prop.Value
            }
        }
    }
    return $Default
}

function Get-AkeSecurityConfig {
    <#
    .SYNOPSIS
        Normalizes security configuration settings with safe defaults.
    #>
    param($Config)

    $secObj = Get-AkePropValue -Object $Config -Names @("Security", "security")
    if ($null -eq $secObj) {
        $rawCfg = Get-AkePropValue -Object $Config -Names @("RawConfig", "raw_config")
        if ($null -ne $rawCfg) {
            $secObj = Get-AkePropValue -Object $rawCfg -Names @("security", "Security")
        }
    }

    $reqApproval = [bool](Get-AkePropValue -Object $secObj -Names @("require_approval_for_deliverables", "RequireApprovalForDeliverables") -Default $false)
    $maxMbRaw = Get-AkePropValue -Object $secObj -Names @("max_archive_uncompressed_mb", "MaxArchiveUncompressedMb") -Default 500
    $maxFilesRaw = Get-AkePropValue -Object $secObj -Names @("max_archive_files", "MaxArchiveFiles") -Default 200
    $enableGitRaw = Get-AkePropValue -Object $secObj -Names @("enable_workspace_git", "EnableWorkspaceGit") -Default $true

    return [PSCustomObject]@{
        RequireApprovalForDeliverables = $reqApproval
        MaxArchiveUncompressedMb       = [int]$maxMbRaw
        MaxArchiveFiles                = [int]$maxFilesRaw
        EnableWorkspaceGit             = [bool]$enableGitRaw
    }
}

function Write-AkeUtf8NoBom {
    <#
    .SYNOPSIS
        Writes text to a file as UTF-8 without BOM, creating parent directories if needed.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Content
    )

    $parent = Split-Path -Path $Path -Parent
    if (-not [string]::IsNullOrWhiteSpace($parent) -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
}

function Read-AkeJsonSafe {
    <#
    .SYNOPSIS
        Reads and parses a UTF-8 JSON file, returning $null if missing or malformed.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$Path
    )

    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $null
    }
    try {
        $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Write-AkeJsonObject {
    <#
    .SYNOPSIS
        Serializes an object as UTF-8 (no BOM) JSON.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Data
    )

    $json = ConvertTo-Json -InputObject $Data -Depth 10
    Write-AkeUtf8NoBom -Path $Path -Content $json
}

function Write-AkeJsonArray {
    <#
    .SYNOPSIS
        Serializes a collection as a JSON array even when empty or single-element (PS 5.1 safe).
    #>
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        $Items
    )

    $arr = @($Items)
    if ($arr.Count -eq 0) {
        $json = "[]"
    } elseif ($arr.Count -eq 1) {
        $singleJson = ConvertTo-Json -InputObject $arr[0] -Depth 10
        $json = "[$singleJson]"
    } else {
        $json = ConvertTo-Json -InputObject $arr -Depth 10
    }
    Write-AkeUtf8NoBom -Path $Path -Content $json
}

function Invoke-AkeExternal {
    <#
    .SYNOPSIS
        Runs a native executable capturing merged output without throwing on stderr warnings under ErrorActionPreference=Stop.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$ExePath,
        [string[]]$Arguments = @()
    )

    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        $rawOut = & $ExePath @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }

    $lines = New-Object System.Collections.ArrayList
    foreach ($item in @($rawOut)) {
        if ($item -is [System.Management.Automation.ErrorRecord]) {
            [void]$lines.Add([string]$item.ToString())
        } elseif ($null -ne $item) {
            [void]$lines.Add([string]$item)
        }
    }

    return [PSCustomObject]@{
        ExitCode = $exitCode
        Lines    = @($lines.ToArray())
        Text     = (($lines.ToArray()) -join "`n").Trim()
    }
}

function Resolve-AkeSevenZipPath {
    <#
    .SYNOPSIS
        Resolves the 7-Zip executable path from config, PATH, or standard install locations.
    #>
    param($Config)

    $pathsObj = Get-AkePropValue -Object $Config -Names @("Paths", "paths")
    $candidate = [string](Get-AkePropValue -Object $pathsObj -Names @("SevenZipExe", "sevenzip_exe") -Default "")
    if ([string]::IsNullOrWhiteSpace($candidate)) {
        $rawCfg = Get-AkePropValue -Object $Config -Names @("RawConfig", "raw_config")
        $rawPaths = Get-AkePropValue -Object $rawCfg -Names @("paths", "Paths")
        $candidate = [string](Get-AkePropValue -Object $rawPaths -Names @("sevenzip_exe", "SevenZipExe") -Default "")
    }

    if (-not [string]::IsNullOrWhiteSpace($candidate) -and ($candidate.Trim().ToLowerInvariant() -ne "auto")) {
        $expanded = [Environment]::ExpandEnvironmentVariables($candidate.Trim())
        if (Test-Path -LiteralPath $expanded -PathType Leaf) {
            return $expanded
        }
        $cmd = Get-Command $expanded -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }

    foreach ($cmdName in @("7z", "7z.exe")) {
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) { return $cmd.Source }
    }

    foreach ($stdPath in @(
        "C:\Program Files\7-Zip\7z.exe",
        "C:\Program Files (x86)\7-Zip\7z.exe"
    )) {
        if (Test-Path -LiteralPath $stdPath -PathType Leaf) {
            return $stdPath
        }
    }

    return ""
}

# ==============================================================================
# A) Staging Isolation (.agent/staging/<job_id>/)
# ==============================================================================

function Get-AkeApprovalRequired {
    <#
    .SYNOPSIS
        Returns whether staging approval is required based on staging-ayarlar.json or config fallback.
    #>
    param($Config)

    $sec = Get-AkeSecurityConfig -Config $Config
    $stateDir = [string](Get-AkePropValue -Object $Config -Names @("StateDir", "state_dir") -Default "")
    if (-not [string]::IsNullOrWhiteSpace($stateDir)) {
        $settingsPath = Join-Path $stateDir "staging-ayarlar.json"
        $settings = Read-AkeJsonSafe -Path $settingsPath
        if ($null -ne $settings) {
            $val = Get-AkePropValue -Object $settings -Names @("require_approval", "RequireApproval")
            if ($null -ne $val) {
                return [bool]$val
            }
        }
    }

    return [bool]$sec.RequireApprovalForDeliverables
}

function New-StagingJob {
    <#
    .SYNOPSIS
        Creates a staging job directory and writes its manifest.json.
    #>
    param(
        [Parameter(Mandatory = $true)]$Config,
        [Parameter(Mandatory = $true)][string]$Course,
        [Parameter(Mandatory = $true)][ValidateSet("Topic", "Homework", "Project", "Other")][string]$JobType,
        [Parameter(Mandatory = $true)][string]$TargetName,
        [array]$Outputs = @(),
        [switch]$IsDeliverable
    )

    $wsRoot = [string](Get-AkePropValue -Object $Config -Names @("WorkspaceRoot", "workspace_root"))
    if ([string]::IsNullOrWhiteSpace($wsRoot)) {
        throw "WorkspaceRoot is required in Config."
    }

    $shortGuid = ([guid]::NewGuid().ToString("N")).Substring(0, 8)
    $jobId = "{0}_{1}" -f (Get-Date).ToString("yyyyMMdd_HHmmss"), $shortGuid

    $stagingRoot = Join-Path $wsRoot ".agent\staging"
    $stagingDir = Join-Path $stagingRoot $jobId
    New-Item -ItemType Directory -Path $stagingDir -Force | Out-Null

    $globalApproval = Get-AkeApprovalRequired -Config $Config
    $sec = Get-AkeSecurityConfig -Config $Config
    $deliverableRequested = [bool]$sec.RequireApprovalForDeliverables

    $stateDir = [string](Get-AkePropValue -Object $Config -Names @("StateDir", "state_dir") -Default "")
    if (-not [string]::IsNullOrWhiteSpace($stateDir)) {
        $settings = Read-AkeJsonSafe -Path (Join-Path $stateDir "staging-ayarlar.json")
        if ($null -ne $settings) {
            $delivVal = Get-AkePropValue -Object $settings -Names @("require_approval_for_deliverables", "RequireApprovalForDeliverables")
            if ($null -ne $delivVal) {
                $deliverableRequested = [bool]$delivVal
            }
        }
    }

    $requireApproval = $globalApproval -or ([bool]$IsDeliverable -and $deliverableRequested)

    $normOutputs = New-Object System.Collections.ArrayList
    foreach ($item in @($Outputs)) {
        if ($null -eq $item) { continue }
        $sPath = [string](Get-AkePropValue -Object $item -Names @("staged_path", "StagedPath") -Default "")
        $fPath = [string](Get-AkePropValue -Object $item -Names @("final_path", "FinalPath") -Default "")
        [void]$normOutputs.Add([PSCustomObject]@{
            staged_path = $sPath
            final_path  = $fPath
        })
    }

    $manifestPath = Join-Path $stagingDir "manifest.json"
    $manifest = [PSCustomObject]@{
        job_id           = $jobId
        created_at       = (Get-Date).ToString("o")
        course           = $Course
        job_type         = $JobType
        target_name      = $TargetName
        is_deliverable   = [bool]$IsDeliverable
        require_approval = [bool]$requireApproval
        status           = "pending"
        outputs          = @($normOutputs.ToArray())
    }

    Write-AkeJsonObject -Path $manifestPath -Data $manifest

    return [PSCustomObject]@{
        job_id           = $manifest.job_id
        created_at       = $manifest.created_at
        course           = $manifest.course
        job_type         = $manifest.job_type
        target_name      = $manifest.target_name
        is_deliverable   = $manifest.is_deliverable
        require_approval = $manifest.require_approval
        status           = $manifest.status
        outputs          = $manifest.outputs
        staging_dir      = $stagingDir
        manifest_path    = $manifestPath
    }
}

function Test-AkeStagingOutputEntry {
    <#
    .SYNOPSIS
        Validates a single staged output file before moving it into the main workspace.
    #>
    param(
        $Entry,
        [string]$JobType
    )

    $stagedPath = [string](Get-AkePropValue -Object $Entry -Names @("staged_path", "StagedPath") -Default "")
    $finalPath = [string](Get-AkePropValue -Object $Entry -Names @("final_path", "FinalPath") -Default "")

    if ([string]::IsNullOrWhiteSpace($stagedPath)) {
        return "Output entry has empty staged_path"
    }
    if ([string]::IsNullOrWhiteSpace($finalPath)) {
        return "Output entry for '$stagedPath' has empty final_path"
    }
    if (-not (Test-Path -LiteralPath $stagedPath -PathType Leaf)) {
        return "Staged file does not exist: $stagedPath"
    }

    $fileInfo = Get-Item -LiteralPath $stagedPath
    if ($fileInfo.Length -le 50) {
        return "Staged file is too small ($($fileInfo.Length) bytes, must be > 50): $stagedPath"
    }

    $ext = [System.IO.Path]::GetExtension($stagedPath).ToLowerInvariant()
    if ($ext -eq ".md" -and ($JobType -ne "Other")) {
        $content = [System.IO.File]::ReadAllText($stagedPath, [System.Text.Encoding]::UTF8)
        if ($content -notmatch '<!--\s*(TAMAMLANDI|PLAN_TAMAMLANDI|EXCEL_TAMAMLANDI)\s*-->') {
            return "Markdown output missing completion marker: $stagedPath"
        }
    } elseif ($ext -eq ".tex") {
        $content = [System.IO.File]::ReadAllText($stagedPath, [System.Text.Encoding]::UTF8)
        if ([string]::IsNullOrWhiteSpace($content) -or
            ($content -notmatch '\\begin\{document\}') -or
            ($content -notmatch '\\end\{document\}')) {
            return "LaTeX output missing \begin{document} or \end{document}: $stagedPath"
        }
    }

    return $null
}

function Complete-StagingJob {
    <#
    .SYNOPSIS
        Validates staged outputs and either marks ready_for_approval or commits them into workspace.
    #>
    param(
        [Parameter(Mandatory = $true)]$Config,
        [Parameter(Mandatory = $true)][string]$JobId,
        [switch]$ForceMove
    )

    $wsRoot = [string](Get-AkePropValue -Object $Config -Names @("WorkspaceRoot", "workspace_root"))
    if ([string]::IsNullOrWhiteSpace($wsRoot)) {
        throw "WorkspaceRoot is required in Config."
    }

    $stagingDir = Join-Path $wsRoot ".agent\staging\$JobId"
    $manifestPath = Join-Path $stagingDir "manifest.json"
    $manifest = Read-AkeJsonSafe -Path $manifestPath
    if ($null -eq $manifest) {
        return [PSCustomObject]@{
            ok     = $false
            status = "failed_validation"
            error  = "Manifest not found or invalid JSON: $manifestPath"
            job_id = $JobId
        }
    }

    $outputs = @($manifest.outputs)
    if ($outputs.Count -eq 0) {
        $err = "No outputs declared in manifest"
        $manifest | Add-Member -NotePropertyName "status" -NotePropertyValue "failed_validation" -Force
        $manifest | Add-Member -NotePropertyName "error" -NotePropertyValue $err -Force
        $manifest | Add-Member -NotePropertyName "failed_at" -NotePropertyValue (Get-Date).ToString("o") -Force
        Write-AkeJsonObject -Path $manifestPath -Data $manifest
        return [PSCustomObject]@{
            ok     = $false
            status = "failed_validation"
            error  = $err
            job_id = $JobId
        }
    }

    $jobType = [string](Get-AkePropValue -Object $manifest -Names @("job_type") -Default "Other")
    foreach ($entry in $outputs) {
        $validationError = Test-AkeStagingOutputEntry -Entry $entry -JobType $jobType
        if (-not [string]::IsNullOrWhiteSpace($validationError)) {
            $manifest | Add-Member -NotePropertyName "status" -NotePropertyValue "failed_validation" -Force
            $manifest | Add-Member -NotePropertyName "error" -NotePropertyValue $validationError -Force
            $manifest | Add-Member -NotePropertyName "failed_at" -NotePropertyValue (Get-Date).ToString("o") -Force
            Write-AkeJsonObject -Path $manifestPath -Data $manifest
            return [PSCustomObject]@{
                ok     = $false
                status = "failed_validation"
                error  = $validationError
                job_id = $JobId
            }
        }
    }

    $needsApproval = ([bool]$manifest.require_approval -eq $true) -or (Get-AkeApprovalRequired -Config $Config)
    if ($needsApproval -and (-not $ForceMove)) {
        $manifest | Add-Member -NotePropertyName "status" -NotePropertyValue "ready_for_approval" -Force
        $manifest | Add-Member -NotePropertyName "validated_at" -NotePropertyValue (Get-Date).ToString("o") -Force
        if ($manifest.PSObject.Properties["error"]) {
            $manifest.PSObject.Properties.Remove("error")
        }
        Write-AkeJsonObject -Path $manifestPath -Data $manifest
        return [PSCustomObject]@{
            ok     = $true
            status = "ready_for_approval"
            moved  = $false
            job_id = $JobId
        }
    }

    foreach ($entry in $outputs) {
        $stagedPath = [string]$entry.staged_path
        $finalPath = [string]$entry.final_path
        $finalParent = Split-Path -Path $finalPath -Parent
        if (-not [string]::IsNullOrWhiteSpace($finalParent) -and -not (Test-Path -LiteralPath $finalParent)) {
            New-Item -ItemType Directory -Path $finalParent -Force | Out-Null
        }
        Move-Item -LiteralPath $stagedPath -Destination $finalPath -Force
    }

    $manifest | Add-Member -NotePropertyName "status" -NotePropertyValue "committed" -Force
    $manifest | Add-Member -NotePropertyName "committed_at" -NotePropertyValue (Get-Date).ToString("o") -Force
    if ($manifest.PSObject.Properties["error"]) {
        $manifest.PSObject.Properties.Remove("error")
    }
    Write-AkeJsonObject -Path $manifestPath -Data $manifest

    $courseName = [string](Get-AkePropValue -Object $manifest -Names @("course") -Default "Workspace")
    $targetName = [string](Get-AkePropValue -Object $manifest -Names @("target_name") -Default "snapshot")
    $commitHash = Save-WorkspaceGitSnapshot -Config $Config -Course $courseName -FileName $targetName

    return [PSCustomObject]@{
        ok     = $true
        status = "committed"
        moved  = $true
        job_id = $JobId
        commit = $commitHash
    }
}

function Reject-StagingJob {
    <#
    .SYNOPSIS
        Marks a staging job manifest as rejected without moving any staged files.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$WorkspaceRoot,
        [Parameter(Mandatory = $true)][string]$JobId,
        [string]$Reason = "Rejected"
    )

    $manifestPath = Join-Path $WorkspaceRoot ".agent\staging\$JobId\manifest.json"
    $manifest = Read-AkeJsonSafe -Path $manifestPath
    if ($null -eq $manifest) {
        return [PSCustomObject]@{
            ok     = $false
            status = "not_found"
            job_id = $JobId
            error  = "Manifest not found: $manifestPath"
        }
    }

    $rejectedAt = (Get-Date).ToString("o")
    $manifest | Add-Member -NotePropertyName "status" -NotePropertyValue "rejected" -Force
    $manifest | Add-Member -NotePropertyName "reason" -NotePropertyValue $Reason -Force
    $manifest | Add-Member -NotePropertyName "rejected_at" -NotePropertyValue $rejectedAt -Force
    Write-AkeJsonObject -Path $manifestPath -Data $manifest

    return [PSCustomObject]@{
        ok          = $true
        job_id      = $JobId
        status      = "rejected"
        reason      = $Reason
        rejected_at = $rejectedAt
    }
}

function Get-StagingJobs {
    <#
    .SYNOPSIS
        Returns all staging job manifests under .agent/staging sorted newest-first.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$WorkspaceRoot
    )

    $stagingRoot = Join-Path $WorkspaceRoot ".agent\staging"
    if (-not (Test-Path -LiteralPath $stagingRoot -PathType Container)) {
        return @()
    }

    $jobs = New-Object System.Collections.ArrayList
    $dirs = Get-ChildItem -LiteralPath $stagingRoot -Directory -ErrorAction SilentlyContinue
    foreach ($dir in $dirs) {
        $manifestPath = Join-Path $dir.FullName "manifest.json"
        $manifest = Read-AkeJsonSafe -Path $manifestPath
        if ($null -ne $manifest) {
            $manifest | Add-Member -NotePropertyName "staging_dir" -NotePropertyValue $dir.FullName -Force
            $manifest | Add-Member -NotePropertyName "manifest_path" -NotePropertyValue $manifestPath -Force
            [void]$jobs.Add($manifest)
        }
    }

    return @($jobs.ToArray() | Sort-Object -Property created_at, job_id -Descending)
}

# ==============================================================================
# B) Local Workspace Git Snapshot
# ==============================================================================

function Ensure-WorkspaceGitRepo {
    <#
    .SYNOPSIS
        Initializes a local Git snapshot repository and strict text-only .gitignore in WorkspaceRoot.
    #>
    param(
        [Parameter(Mandatory = $true)]$Config
    )

    $sec = Get-AkeSecurityConfig -Config $Config
    if (-not $sec.EnableWorkspaceGit) {
        return $false
    }

    $wsRoot = [string](Get-AkePropValue -Object $Config -Names @("WorkspaceRoot", "workspace_root"))
    if ([string]::IsNullOrWhiteSpace($wsRoot)) {
        return $false
    }

    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) {
        return $false
    }

    if (-not (Test-Path -LiteralPath $wsRoot -PathType Container)) {
        New-Item -ItemType Directory -Path $wsRoot -Force | Out-Null
    }

    $gitDir = Join-Path $wsRoot ".git"
    if (-not (Test-Path -LiteralPath $gitDir)) {
        $initRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "init", "-b", "main")
        if ($initRes.ExitCode -ne 0) {
            $initRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "init")
            if ($initRes.ExitCode -ne 0) {
                return $false
            }
        }
        $null = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "config", "user.name", "Workspace Snapshot")
        $null = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "config", "user.email", "snapshot@local")
        $null = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "config", "core.autocrlf", "false")
    }

    $gitignorePath = Join-Path $wsRoot ".gitignore"
    if (-not (Test-Path -LiteralPath $gitignorePath -PathType Leaf)) {
        $gitignoreContent = @'
# Whitelist ONLY text outputs (.md, .tex, .py, .json) while ignoring binaries, raw materials, caches & state
*
!*/
!*.md
!*.tex
!*.py
!*.json
!.gitignore

# Always ignore raw materials, caches, staging, quarantine, review, graphs, and runtime state
00_Ham_Materyaller/
.agent/md-cache/
.agent/staging/
.agent/report_site/
.agents/
.tmp.driveupload/
graphify-out/
_Karantina/
_Inceleme_Gerekli/
__pycache__/
.env
.env.*
config.yaml
*.pdf
*.log
*.log.*
*.lock
oturumlar.json
triyaj-kayitlari.json
oncelik-kuyrugu.json
dosya-durumlari.json
kuyruk-ayarlar.json
karantina-kayitlari.json
staging-ayarlar.json
tekrar-denetim-kuyrugu.json
sayisal-dogrulama.json
metrics.jsonl
knowledge.db*
'@
        Write-AkeUtf8NoBom -Path $gitignorePath -Content $gitignoreContent
    }

    return $true
}

function Save-WorkspaceGitSnapshot {
    <#
    .SYNOPSIS
        Stages whitelisted text outputs and commits a snapshot if changes exist.
    #>
    param(
        [Parameter(Mandatory = $true)]$Config,
        [string]$Course = "Workspace",
        [string]$FileName = "snapshot"
    )

    if (-not (Ensure-WorkspaceGitRepo -Config $Config)) {
        return ""
    }

    $wsRoot = [string](Get-AkePropValue -Object $Config -Names @("WorkspaceRoot", "workspace_root"))
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) { return "" }

    $safeCourse = if ([string]::IsNullOrWhiteSpace($Course)) { "Workspace" } else { ($Course -replace '[\r\n]+', ' ').Trim() }
    $safeFile = if ([string]::IsNullOrWhiteSpace($FileName)) { "snapshot" } else { ($FileName -replace '[\r\n]+', ' ').Trim() }

    $null = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "add", "-A")
    $statusRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "status", "--porcelain")
    if ($statusRes.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($statusRes.Text)) {
        return ""
    }

    $commitMsg = "auto: $safeCourse/$safeFile"
    $commitRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "commit", "-m", $commitMsg)
    if ($commitRes.ExitCode -ne 0) {
        return ""
    }

    $hashRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $wsRoot, "rev-parse", "HEAD")
    if ($hashRes.ExitCode -eq 0 -and -not [string]::IsNullOrWhiteSpace($hashRes.Text)) {
        return $hashRes.Text
    }
    return ""
}

function Get-WorkspaceGitLog {
    <#
    .SYNOPSIS
        Returns recent snapshot commits from the local workspace Git repository.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$WorkspaceRoot,
        [int]$Limit = 20
    )

    $gitDir = Join-Path $WorkspaceRoot ".git"
    if (-not (Test-Path -LiteralPath $gitDir)) {
        return @()
    }

    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) { return @() }

    if ($Limit -lt 1) { $Limit = 20 }
    $sep = [char]0x1F
    $format = "%H%x1f%h%x1f%aI%x1f%s"
    $logRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $WorkspaceRoot, "log", "-n", [string]$Limit, "--pretty=format:$format")
    if ($logRes.ExitCode -ne 0 -or $logRes.Lines.Count -eq 0) {
        return @()
    }

    $entries = New-Object System.Collections.ArrayList
    foreach ($line in $logRes.Lines) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        $parts = $line.Split($sep)
        if ($parts.Count -ge 4) {
            [void]$entries.Add([PSCustomObject]@{
                hash       = $parts[0]
                short_hash = $parts[1]
                date       = $parts[2]
                message    = $parts[3]
            })
        }
    }

    return @($entries.ToArray())
}

function Invoke-WorkspaceGitRevert {
    <#
    .SYNOPSIS
        Reverts a specific snapshot commit in the local workspace Git repository.
    #>
    param(
        [Parameter(Mandatory = $true)][string]$WorkspaceRoot,
        [Parameter(Mandatory = $true)][string]$CommitHash
    )

    if ($CommitHash -notmatch '^[0-9a-fA-F]{4,40}$') {
        return [PSCustomObject]@{
            ok     = $false
            commit = $CommitHash
            error  = "Invalid commit hash format."
        }
    }

    $gitDir = Join-Path $WorkspaceRoot ".git"
    if (-not (Test-Path -LiteralPath $gitDir)) {
        return [PSCustomObject]@{
            ok     = $false
            commit = $CommitHash
            error  = "Workspace git repository not initialized."
        }
    }

    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $gitCmd) {
        return [PSCustomObject]@{
            ok     = $false
            commit = $CommitHash
            error  = "Git executable not found."
        }
    }

    $revRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $WorkspaceRoot, "revert", "--no-edit", $CommitHash)
    if ($revRes.ExitCode -ne 0) {
        $null = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $WorkspaceRoot, "revert", "--abort")
        return [PSCustomObject]@{
            ok     = $false
            commit = $CommitHash
            error  = $revRes.Text
        }
    }

    $hashRes = Invoke-AkeExternal -ExePath $gitCmd.Source -Arguments @("-C", $WorkspaceRoot, "rev-parse", "HEAD")
    return [PSCustomObject]@{
        ok            = $true
        commit        = $CommitHash
        revert_commit = if ($hashRes.ExitCode -eq 0) { $hashRes.Text } else { "" }
    }
}

# ==============================================================================
# C) Archive Security (Zip Slip & Zip Bomb Prevention)
# ==============================================================================

function Test-AkeArchiveEntryPathUnsafe {
    <#
    .SYNOPSIS
        Checks whether an archive entry path contains path traversal or rooted components.
    #>
    param([string]$EntryPath)

    if ([string]::IsNullOrWhiteSpace($EntryPath)) { return $false }
    return (
        ($EntryPath -match '(^|[/\\])\.\.([/\\]|$)') -or
        ($EntryPath -match '^[A-Za-z]:') -or
        ($EntryPath -match '^[/\\]')
    )
}

function Test-ArchiveSafety {
    <#
    .SYNOPSIS
        Inspects .zip, .7z, or .rar archives for Zip Slip and Zip Bomb risks prior to extraction.
    #>
    param(
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$ArchiveFile,
        $Config
    )

    $sec = Get-AkeSecurityConfig -Config $Config
    $maxMb = if ($sec.MaxArchiveUncompressedMb -gt 0) { $sec.MaxArchiveUncompressedMb } else { 500 }
    $maxFiles = if ($sec.MaxArchiveFiles -gt 0) { $sec.MaxArchiveFiles } else { 200 }
    $maxBytes = [int64]$maxMb * 1MB

    if (-not $ArchiveFile.Exists) {
        return [PSCustomObject]@{
            safe       = $false
            reason     = "Archive file does not exist: $($ArchiveFile.FullName)"
            kind       = "missing_file"
            fileCount  = 0
            totalBytes = [int64]0
            entries    = @()
        }
    }

    $ext = $ArchiveFile.Extension.ToLowerInvariant()
    $entries = New-Object System.Collections.ArrayList
    $entryCount = 0
    [int64]$totalBytes = 0

    if ($ext -eq ".zip") {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zip = $null
        try {
            $zip = [System.IO.Compression.ZipFile]::OpenRead($ArchiveFile.FullName)
            foreach ($entry in $zip.Entries) {
                $name = [string]$entry.FullName
                [int64]$size = [int64]$entry.Length
                $entryCount++
                $totalBytes += $size

                if ($entries.Count -lt 100) {
                    [void]$entries.Add([PSCustomObject]@{ name = $name; size = $size })
                }

                if (Test-AkeArchiveEntryPathUnsafe -EntryPath $name) {
                    return [PSCustomObject]@{
                        safe       = $false
                        reason     = "Zip Slip path traversal detected in entry: $name"
                        kind       = "zip_slip"
                        fileCount  = $entryCount
                        totalBytes = $totalBytes
                        entries    = @($entries.ToArray() | Select-Object -First 100)
                    }
                }
                if ($entryCount -gt $maxFiles) {
                    return [PSCustomObject]@{
                        safe       = $false
                        reason     = "Archive file count ($entryCount) exceeds max_archive_files ($maxFiles)"
                        kind       = "zip_bomb"
                        fileCount  = $entryCount
                        totalBytes = $totalBytes
                        entries    = @($entries.ToArray() | Select-Object -First 100)
                    }
                }
                if ($totalBytes -gt $maxBytes) {
                    return [PSCustomObject]@{
                        safe       = $false
                        reason     = "Archive uncompressed size ($totalBytes bytes) exceeds max_archive_uncompressed_mb ($maxMb MB)"
                        kind       = "zip_bomb"
                        fileCount  = $entryCount
                        totalBytes = $totalBytes
                        entries    = @($entries.ToArray() | Select-Object -First 100)
                    }
                }
            }

            return [PSCustomObject]@{
                safe       = $true
                reason     = "OK"
                kind       = "ok"
                fileCount  = $entryCount
                totalBytes = $totalBytes
                entries    = @($entries.ToArray() | Select-Object -First 100)
            }
        } catch {
            return [PSCustomObject]@{
                safe       = $false
                reason     = "Failed to inspect ZIP archive: $($_.Exception.Message)"
                kind       = "archive_error"
                fileCount  = $entryCount
                totalBytes = $totalBytes
                entries    = @($entries.ToArray() | Select-Object -First 100)
            }
        } finally {
            if ($null -ne $zip) {
                $zip.Dispose()
            }
        }
    } elseif ($ext -in @(".7z", ".rar")) {
        $sevenZipExe = Resolve-AkeSevenZipPath -Config $Config
        if ([string]::IsNullOrWhiteSpace($sevenZipExe)) {
            return [PSCustomObject]@{
                safe       = $false
                reason     = "7-Zip executable is not available to inspect $ext archive"
                kind       = "inspector_unavailable"
                fileCount  = 0
                totalBytes = [int64]0
                entries    = @()
            }
        }

        $szRes = Invoke-AkeExternal -ExePath $sevenZipExe -Arguments @("l", "-slt", $ArchiveFile.FullName)
        if ($szRes.ExitCode -ne 0) {
            return [PSCustomObject]@{
                safe       = $false
                reason     = "7-Zip failed to list $ext archive: $($szRes.Text)"
                kind       = "archive_error"
                fileCount  = 0
                totalBytes = [int64]0
                entries    = @()
            }
        }
        $lines = $szRes.Lines

        $inEntries = $false
        $curPath = $null
        [int64]$curSize = 0
        $stats = @{ count = 0; bytes = [int64]0 }

        $checkEntry = {
            param([string]$p, [int64]$s)
            if ([string]::IsNullOrWhiteSpace($p)) { return $null }
            $stats.count = $stats.count + 1
            $stats.bytes = $stats.bytes + $s
            if ($entries.Count -lt 100) {
                [void]$entries.Add([PSCustomObject]@{ name = $p; size = $s })
            }
            if (Test-AkeArchiveEntryPathUnsafe -EntryPath $p) {
                return [PSCustomObject]@{
                    safe       = $false
                    reason     = "Zip Slip path traversal detected in entry: $p"
                    kind       = "zip_slip"
                    fileCount  = $stats.count
                    totalBytes = $stats.bytes
                    entries    = @($entries.ToArray() | Select-Object -First 100)
                }
            }
            if ($stats.count -gt $maxFiles) {
                return [PSCustomObject]@{
                    safe       = $false
                    reason     = "Archive file count ($($stats.count)) exceeds max_archive_files ($maxFiles)"
                    kind       = "zip_bomb"
                    fileCount  = $stats.count
                    totalBytes = $stats.bytes
                    entries    = @($entries.ToArray() | Select-Object -First 100)
                }
            }
            if ($stats.bytes -gt $maxBytes) {
                return [PSCustomObject]@{
                    safe       = $false
                    reason     = "Archive uncompressed size ($($stats.bytes) bytes) exceeds max_archive_uncompressed_mb ($maxMb MB)"
                    kind       = "zip_bomb"
                    fileCount  = $stats.count
                    totalBytes = $stats.bytes
                    entries    = @($entries.ToArray() | Select-Object -First 100)
                }
            }
            return $null
        }

        foreach ($rawLine in @($lines)) {
            $line = [string]$rawLine
            if (-not $inEntries) {
                if ($line.Trim() -eq "----------") {
                    $inEntries = $true
                }
                continue
            }

            $trimmed = $line.Trim()
            if ([string]::IsNullOrWhiteSpace($trimmed)) {
                if ($null -ne $curPath) {
                    $violation = & $checkEntry $curPath $curSize
                    if ($null -ne $violation) { return $violation }
                    $curPath = $null
                    $curSize = [int64]0
                }
                continue
            }

            if ($trimmed -match '^Path\s*=\s*(.*)$') {
                $curPath = $Matches[1]
            } elseif ($trimmed -match '^Size\s*=\s*(\d+)$') {
                $curSize = [int64]$Matches[1]
            }
        }

        if ($null -ne $curPath) {
            $violation = & $checkEntry $curPath $curSize
            if ($null -ne $violation) { return $violation }
        }

        return [PSCustomObject]@{
            safe       = $true
            reason     = "OK"
            kind       = "ok"
            fileCount  = $stats.count
            totalBytes = $stats.bytes
            entries    = @($entries.ToArray() | Select-Object -First 100)
        }
    } else {
        return [PSCustomObject]@{
            safe       = $false
            reason     = "Unsupported archive format: $ext"
            kind       = "unsupported_format"
            fileCount  = 0
            totalBytes = [int64]0
            entries    = @()
        }
    }
}

function Move-ArchiveToQuarantine {
    <#
    .SYNOPSIS
        Moves an unsafe archive to _Karantina and logs the quarantine record to karantina-kayitlari.json.
    #>
    param(
        [Parameter(Mandatory = $true)]$Config,
        [Parameter(Mandatory = $true)][System.IO.FileInfo]$ArchiveFile,
        [string]$Course = "Unknown",
        [Parameter(Mandatory = $true)]$SafetyResult
    )

    $wsRoot = [string](Get-AkePropValue -Object $Config -Names @("WorkspaceRoot", "workspace_root"))
    $stateDir = [string](Get-AkePropValue -Object $Config -Names @("StateDir", "state_dir"))
    if ([string]::IsNullOrWhiteSpace($wsRoot) -or [string]::IsNullOrWhiteSpace($stateDir)) {
        throw "WorkspaceRoot and StateDir are required in Config."
    }

    $quarantineDir = Join-Path $wsRoot "_Karantina"
    if (-not (Test-Path -LiteralPath $quarantineDir)) {
        New-Item -ItemType Directory -Path $quarantineDir -Force | Out-Null
    }

    $destPath = Join-Path $quarantineDir $ArchiveFile.Name
    if (Test-Path -LiteralPath $destPath) {
        $base = [System.IO.Path]::GetFileNameWithoutExtension($ArchiveFile.Name)
        $ext = [System.IO.Path]::GetExtension($ArchiveFile.Name)
        $stamp = (Get-Date).ToString("yyyyMMdd_HHmmss")
        $destPath = Join-Path $quarantineDir ("{0}_{1}{2}" -f $base, $stamp, $ext)
        if (Test-Path -LiteralPath $destPath) {
            $shortGuid = ([guid]::NewGuid().ToString("N")).Substring(0, 6)
            $destPath = Join-Path $quarantineDir ("{0}_{1}_{2}{3}" -f $base, $stamp, $shortGuid, $ext)
        }
    }

    $originalPath = $ArchiveFile.FullName
    Move-Item -LiteralPath $originalPath -Destination $destPath -Force

    $recordId = "{0}_{1}" -f (Get-Date).ToString("yyyyMMdd_HHmmss"), ([guid]::NewGuid().ToString("N")).Substring(0, 8)
    $record = [PSCustomObject]@{
        id             = $recordId
        fileName       = $ArchiveFile.Name
        originalPath   = $originalPath
        quarantinePath = $destPath
        course         = $Course
        reason         = [string](Get-AkePropValue -Object $SafetyResult -Names @("reason") -Default "Unsafe archive")
        kind           = [string](Get-AkePropValue -Object $SafetyResult -Names @("kind") -Default "unsafe")
        fileCount      = [int](Get-AkePropValue -Object $SafetyResult -Names @("fileCount") -Default 0)
        totalBytes     = [int64](Get-AkePropValue -Object $SafetyResult -Names @("totalBytes") -Default 0)
        entries        = @(Get-AkePropValue -Object $SafetyResult -Names @("entries") -Default @())
        detectedAt     = (Get-Date).ToString("o")
        status         = "quarantined"
    }

    $logPath = Join-Path $stateDir "karantina-kayitlari.json"
    $existing = Read-AkeJsonSafe -Path $logPath
    $records = New-Object System.Collections.ArrayList
    if ($null -ne $existing) {
        foreach ($item in @($existing)) {
            if ($null -ne $item) {
                [void]$records.Add($item)
            }
        }
    }
    [void]$records.Add($record)
    Write-AkeJsonArray -Path $logPath -Items $records.ToArray()

    return $record
}
