#Requires -Version 5.1
<#
.SYNOPSIS
    Pester unit tests for Autonomous Knowledge Engine (AKE) orchestrator watcher.ps1.
#>

BeforeAll {
    $repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
    $watcherPath = (Resolve-Path (Join-Path $PSScriptRoot "..\watcher.ps1")).Path
    $exampleWorkspacePath = Join-Path $repoRoot "workspace.example.json"

    $script:TestTempRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("ake-watcher-test-" + [guid]::NewGuid().ToString("N"))
    $script:TestWorkspaceDir = Join-Path $script:TestTempRoot "workspace"
    $script:TestArchiveDir = Join-Path $script:TestTempRoot "archives"
    $script:TestHashDir = Join-Path $script:TestTempRoot "hashes"
    $script:TestLockDir = Join-Path $script:TestTempRoot "locks"

    New-Item -ItemType Directory -Path $script:TestWorkspaceDir, $script:TestArchiveDir, $script:TestHashDir, $script:TestLockDir -Force | Out-Null
    Copy-Item -LiteralPath $exampleWorkspacePath -Destination (Join-Path $script:TestWorkspaceDir "workspace.json") -Force

    $script:TestCfgPath = Join-Path $script:TestTempRoot "config.yaml"
    $yamlWorkspaceRoot = $script:TestWorkspaceDir -replace '\\', '/'
    $configYaml = @"
workspace_root: "$yamlWorkspaceRoot"
profile: "example-academic"
state_dir: ".agent/scripts"
md_cache_dir: ".agent/md-cache"

scheduler:
  lock_ttl_minutes: 120

security:
  require_approval_for_deliverables: false
  max_archive_uncompressed_mb: 5
  max_archive_files: 5
  enable_workspace_git: false
"@
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($script:TestCfgPath, $configYaml, $utf8NoBom)

    $prevEap = $ErrorActionPreference
    try {
        . $watcherPath -ConfigPath $script:TestCfgPath -NoExecute
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

AfterAll {
    if ($script:TestTempRoot -and (Test-Path -LiteralPath $script:TestTempRoot)) {
        Remove-Item -LiteralPath $script:TestTempRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Describe 'Quota waits' {
    BeforeEach {
        Remove-Item -LiteralPath $GeminiPauseFile, $ClaudePauseFile -Force -ErrorAction SilentlyContinue
        $script:QuotaWaitNote = ""
        Mock Invoke-Agy { $true }
        Mock Test-ClaudeBackupGate { $null }
        Mock Send-QuotaAlarmOnce { }
        function Set-TestPause([string]$Path, [int]$Minutes) {
            @{ paused_at = (Get-Date).ToString("o"); retry_after = (Get-Date).AddMinutes($Minutes).ToString("o") } |
                ConvertTo-Json | Set-Content -LiteralPath $Path -Encoding UTF8
        }
    }

    It 'starts no model while the whole chain waits, and reports it once' {
        Set-TestPause $GeminiPauseFile 300
        Invoke-GeminiWithExternalFallbacks "gemini-helium-low" @("claude:sonnet:low") "x" "A" | Should -BeFalse
        Invoke-GeminiWithExternalFallbacks "gemini-helium-low" @("claude:sonnet:low") "x" "B" | Should -BeFalse
        Should -Invoke Invoke-Agy -Times 0 -Exactly
        Should -Invoke Send-QuotaAlarmOnce -Times 1 -Exactly
    }

    It 'still uses a provider that is not waiting' {
        Set-TestPause $ClaudePauseFile 300
        Invoke-GeminiWithExternalFallbacks "claude:opus:medium" @("gemini-helium-low") "x" "A" | Should -BeTrue
        Should -Invoke Invoke-Agy -Times 1 -Exactly -ParameterFilter { $Model -eq "gemini-helium-low" }
    }

    It 'runs again as soon as the reset time has passed' {
        Set-TestPause $GeminiPauseFile -1
        Invoke-GeminiWithExternalFallbacks "gemini-helium-low" @() "x" "A" | Should -BeTrue
        Test-Path -LiteralPath $GeminiPauseFile | Should -BeFalse
    }

    It 'keeps the manual lock after its time' {
        '{"manual_lock": true, "retry_after": "2020-01-01T00:00:00"}' | Set-Content -LiteralPath $GeminiPauseFile -Encoding UTF8
        Test-QuotaWaiting "gemini" | Should -BeTrue
    }
}

Describe 'Pattern Matching ($SolutionPattern and $HomeworkPattern)' {
    It 'matches solution filenames with $SolutionPattern' {
        $solutionNames = @("HW4_S_F26", "Quiz1_Solutions", "Midterm_Answer_Key", "PS2_Soln")
        foreach ($name in $solutionNames) {
            ($name -match $SolutionPattern) | Should -BeTrue -Because "expected '$name' to match SolutionPattern"
        }
    }

    It 'does not match non-solution lecture or homework filenames with $SolutionPattern' {
        $nonSolutionNames = @("Lecture05", "SolnMethod_Notes", "Homework3_Problems")
        foreach ($name in $nonSolutionNames) {
            ($name -match $SolutionPattern) | Should -BeFalse -Because "expected '$name' not to match SolutionPattern"
        }
    }

    It 'matches homework filenames with $HomeworkPattern' {
        $homeworkNames = @("HW3", "Study_Set_2", "ProbDefn_Lab1", "PS4", "Midterm_Review")
        foreach ($name in $homeworkNames) {
            ($name -match $HomeworkPattern) | Should -BeTrue -Because "expected '$name' to match HomeworkPattern"
        }
    }

    It 'does not match regular lecture notes with $HomeworkPattern' {
        $lectureNames = @("Lecture_04_Thermodynamics", "Chapter2_Summary")
        foreach ($name in $lectureNames) {
            ($name -match $HomeworkPattern) | Should -BeFalse -Because "expected '$name' not to match HomeworkPattern"
        }
    }
}

Describe 'SHA-256 Duplicate Detection (Get-FileSha256)' {
    It 'returns identical lowercase 64-char hex hashes for two files with identical byte contents and different filenames' {
        $fileA = Join-Path $script:TestHashDir "CS_101_notes_alpha.pdf"
        $fileB = Join-Path $script:TestHashDir "MATH_201_notes_copy.pdf"
        $payload = [System.Text.Encoding]::UTF8.GetBytes("Autonomous Knowledge Engine identical byte payload v1")
        [System.IO.File]::WriteAllBytes($fileA, $payload)
        [System.IO.File]::WriteAllBytes($fileB, $payload)

        $hashA = Get-FileSha256 $fileA
        $hashB = Get-FileSha256 $fileB

        $hashA | Should -MatchExactly '^[0-9a-f]{64}$'
        $hashB | Should -BeExactly $hashA
    }

    It 'returns different hashes when even 1 byte differs' {
        $fileOrig = Join-Path $script:TestHashDir "CS_101_payload_orig.bin"
        $fileDiff = Join-Path $script:TestHashDir "CS_101_payload_diff.bin"
        $bytesOrig = [byte[]](0x41, 0x4B, 0x45, 0x5F, 0x30, 0x31)
        $bytesDiff = [byte[]](0x41, 0x4B, 0x45, 0x5F, 0x30, 0x32)
        [System.IO.File]::WriteAllBytes($fileOrig, $bytesOrig)
        [System.IO.File]::WriteAllBytes($fileDiff, $bytesDiff)

        $hashOrig = Get-FileSha256 $fileOrig
        $hashDiff = Get-FileSha256 $fileDiff

        $hashOrig | Should -MatchExactly '^[0-9a-f]{64}$'
        $hashDiff | Should -MatchExactly '^[0-9a-f]{64}$'
        $hashDiff | Should -Not -Be $hashOrig
    }
}

Describe 'Lock Cleanup (Clear-StaleWatcherLock)' {
    It 'cleans up a stale lock file whose PID does not exist and returns cleared = $true' {
        $staleLock = Join-Path $script:TestLockDir "stale_pid.lock"
        Set-Content -LiteralPath $staleLock -Value "PID=999999|Mode=NewFileWatch|Started=2026-01-01T00:00:00Z" -Encoding UTF8

        $res = Clear-StaleWatcherLock -TargetLockFile $staleLock -TtlMinutes 120

        $res.hadLock | Should -BeTrue
        $res.cleared | Should -BeTrue
        $res.alive | Should -BeFalse
        $res.pid | Should -Be 999999
        (Test-Path -LiteralPath $staleLock) | Should -BeFalse
    }

    It 'preserves an active lock file owned by the current live PowerShell process and returns cleared = $false' {
        $activeLock = Join-Path $script:TestLockDir "active_pid.lock"
        $nowIso = (Get-Date).ToString("o")
        Set-Content -LiteralPath $activeLock -Value "PID=$PID|Mode=NewFileWatch|Started=$nowIso" -Encoding UTF8

        $res = Clear-StaleWatcherLock -TargetLockFile $activeLock -TtlMinutes 120

        $res.hadLock | Should -BeTrue
        $res.cleared | Should -BeFalse
        $res.alive | Should -BeTrue
        $res.pid | Should -Be $PID
        (Test-Path -LiteralPath $activeLock) | Should -BeTrue
    }

    It 'cleans up a lock file whose Started timestamp exceeds $TtlMinutes even if PID looks alive' {
        $expiredLock = Join-Path $script:TestLockDir "expired_ttl.lock"
        $oldIso = (Get-Date).AddMinutes(-180).ToString("o")
        Set-Content -LiteralPath $expiredLock -Value "PID=$PID|Mode=NewFileWatch|Started=$oldIso" -Encoding UTF8

        $res = Clear-StaleWatcherLock -TargetLockFile $expiredLock -TtlMinutes 60

        $res.hadLock | Should -BeTrue
        $res.cleared | Should -BeTrue
        $res.alive | Should -BeTrue
        $res.pid | Should -Be $PID
        (Test-Path -LiteralPath $expiredLock) | Should -BeFalse
    }
}

Describe 'Archive Security (Test-ArchiveSafety)' {
    BeforeAll {
        $script:CleanZipPath = Join-Path $script:TestArchiveDir "clean.zip"
        $script:ZipSlipPath = Join-Path $script:TestArchiveDir "zipslip.zip"
        $script:ZipBombPath = Join-Path $script:TestArchiveDir "zipbomb_count.zip"

        $pyBuilder = @'
import sys
import zipfile

clean_path, slip_path, bomb_path = sys.argv[1:4]

with zipfile.ZipFile(clean_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("notes/lecture1.pdf", b"%PDF-1.4\n%CS_101 sample\n")

with zipfile.ZipFile(slip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("../../evil.txt", b"path traversal payload")

with zipfile.ZipFile(bomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for idx in range(1, 11):
        zf.writestr(f"items/file_{idx:02d}.txt", f"item {idx}\n".encode("utf-8"))
'@
        $pyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
        if (-not $pyCmd) { throw "Python executable is required to construct test ZIP archives." }
        $pyB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($pyBuilder))
        & $pyCmd.Source -c "import base64,sys;b=sys.argv.pop(1);exec(base64.b64decode(b).decode('utf-8'))" $pyB64 $script:CleanZipPath $script:ZipSlipPath $script:ZipBombPath
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to create test ZIP archives with Python."
        }
    }

    It 'marks clean.zip containing notes/lecture1.pdf as safe ($true)' {
        $archiveInfo = Get-Item -LiteralPath $script:CleanZipPath
        $res = Test-ArchiveSafety -ArchiveFile $archiveInfo -Config $Cfg

        $res.Safe | Should -BeTrue
        $res.kind | Should -Be "ok"
        $res.fileCount | Should -Be 1
    }

    It 'detects ../../evil.txt in zipslip.zip as unsafe with kind zip_slip' {
        $archiveInfo = Get-Item -LiteralPath $script:ZipSlipPath
        $res = Test-ArchiveSafety -ArchiveFile $archiveInfo -Config $Cfg

        $res.Safe | Should -BeFalse
        $res.kind | Should -Be "zip_slip"
    }

    It 'detects zipbomb_count.zip exceeding max_archive_files as unsafe with kind zip_bomb' {
        $archiveInfo = Get-Item -LiteralPath $script:ZipBombPath
        $res = Test-ArchiveSafety -ArchiveFile $archiveInfo -Config $Cfg

        $res.Safe | Should -BeFalse
        $res.kind | Should -Be "zip_bomb"
    }
}
