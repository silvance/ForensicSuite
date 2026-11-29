#Requires -Version 5.1
<#
.SYNOPSIS
    Start every installed suite app in --self-test mode and report.

.DESCRIPTION
    Proves that the executables in an install folder actually START on
    this machine -- not merely that the files are there. Each app is
    launched with the hidden --self-test flag: it goes through its
    normal start-up (Python runtime, Qt, main window, a couple of
    seconds of event loop) and exits 0, or exits 1 and writes the
    traceback to a report file if anything fails on the way.

    CI runs this against a real install on a Windows runner for every
    pull request and before every release is published, so a frozen
    build that cannot start fails the build instead of being found on
    an operator's workstation.

    It is also safe to run by hand against a real install when
    diagnosing "the app won't open": windows flash up for a few
    seconds and close again; no case data is touched.

.PARAMETER InstallRoot
    The install folder (the one containing Inscription\, CaseForge\,
    CaseGuide\). Default: the per-user install location.

.PARAMETER TimeoutSeconds
    How long each app gets to start and exit. An app still running
    after this is almost certainly sitting on a start-up error dialog.

.EXAMPLE
    .\self-test-install.ps1

.EXAMPLE
    .\self-test-install.ps1 -InstallRoot "C:\InscriptionSuite"
#>
param(
    [string]$InstallRoot = "$env:LOCALAPPDATA\Programs\InscriptionSuite",
    [int]$TimeoutSeconds = 120
)

$ErrorActionPreference = "Stop"

$apps = @("Inscription", "CaseForge", "CaseGuide")
$failed = @()

foreach ($app in $apps) {
    $exe = Join-Path $InstallRoot "$app\$app.exe"
    if (-not (Test-Path -LiteralPath $exe)) {
        Write-Host "FAIL  $app -- not found: $exe" -ForegroundColor Red
        $failed += $app
        continue
    }

    # Where the app writes its traceback if start-up fails. This is the
    # app's own default location; exporting it as well keeps the two
    # in step where TEMP and TMP disagree.
    $report = Join-Path ([IO.Path]::GetTempPath()) "$app-self-test.txt"
    Remove-Item -LiteralPath $report -Force -ErrorAction SilentlyContinue
    $env:SUITE_SELF_TEST_REPORT = $report

    $watch = [Diagnostics.Stopwatch]::StartNew()
    $proc = Start-Process -FilePath $exe -ArgumentList "--self-test" -PassThru
    # Cache the process handle now; without it ExitCode reads back
    # empty once a -PassThru process has exited.
    try { $null = $proc.Handle } catch { }

    # Wait by polling the PID rather than WaitForExit(): Inscription
    # runs elevated, and both WaitForExit and ExitCode throw
    # access-denied on an elevated process when this script is not
    # elevated itself.
    $exited = $false
    while ($watch.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
        if (-not (Get-Process -Id $proc.Id -ErrorAction SilentlyContinue)) {
            $exited = $true
            break
        }
        Start-Sleep -Milliseconds 250
    }
    $seconds = [math]::Round($watch.Elapsed.TotalSeconds, 1)

    $problem = $null
    if (-not $exited) {
        $problem = "still running after ${TimeoutSeconds}s (probably showing a start-up error dialog)"
        try { Stop-Process -Id $proc.Id -Force -ErrorAction Stop } catch { }
    } elseif (Test-Path -LiteralPath $report) {
        $problem = "start-up failed"
    } else {
        $code = $null
        try { $code = $proc.ExitCode } catch { }
        # $null: exit code unreadable (elevated app, unelevated script).
        # A clean exit with no failure report is still a pass.
        if ($null -ne $code -and $code -ne 0) {
            $problem = "exited with code $code"
        }
    }

    if ($problem) {
        Write-Host "FAIL  $app -- $problem (${seconds}s)" -ForegroundColor Red
        if (Test-Path -LiteralPath $report) {
            Write-Host "----- $report"
            Get-Content -LiteralPath $report | ForEach-Object { Write-Host "  $_" }
        }
        $logDir = Join-Path $env:LOCALAPPDATA $app
        if (Test-Path -LiteralPath $logDir) {
            $log = Get-ChildItem -LiteralPath $logDir -Recurse -File -Filter "*.log" -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if ($log) {
                Write-Host "----- last lines of $($log.FullName)"
                Get-Content -LiteralPath $log.FullName -Tail 40 | ForEach-Object { Write-Host "  $_" }
            }
        }
        $failed += $app
    } else {
        Write-Host "ok    $app started and exited cleanly (${seconds}s)" -ForegroundColor Green
    }
}

Remove-Item Env:SUITE_SELF_TEST_REPORT -ErrorAction SilentlyContinue

if ($failed.Count -gt 0) {
    Write-Host ""
    Write-Host "Self-test FAILED for: $($failed -join ', ')" -ForegroundColor Red
    exit 1
}
Write-Host ""
Write-Host "Self-test passed: all $($apps.Count) apps start." -ForegroundColor Green
