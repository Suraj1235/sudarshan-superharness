<#
.SYNOPSIS
Sudarshan installer wrapper for Windows PowerShell 5.1 and PowerShell 7.

.DESCRIPTION
Finds Python 3.9 or newer (SUDARSHAN_PYTHON, then "py -3", python, python3)
and runs install.py next to this script with the mapped flags.
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$AgentRoot,
    [switch]$NonInteractive,
    [switch]$Repair,
    [switch]$Uninstall,
    [switch]$WithSearXNG,
    [switch]$SkipSearXNG,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$installScript = Join-Path $scriptDir 'install.py'

if (-not (Test-Path -LiteralPath $installScript)) {
    [Console]::Error.WriteLine('ERROR: install.py not found next to install.ps1. From a wheel install run: python -m install --agent-root PATH')
    exit 1
}

function Test-SupportedPython {
    param([string]$Exe, [string[]]$Prefix)
    try {
        & $Exe @Prefix -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' *> $null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

$candidates = @()
if ($env:SUDARSHAN_PYTHON) {
    $candidates += @{ Exe = $env:SUDARSHAN_PYTHON; Prefix = @() }
} else {
    $candidates += @{ Exe = 'py'; Prefix = @('-3') }
    $candidates += @{ Exe = 'python'; Prefix = @() }
    $candidates += @{ Exe = 'python3'; Prefix = @() }
}

$python = $null
foreach ($candidate in $candidates) {
    if (-not (Get-Command $candidate.Exe -ErrorAction SilentlyContinue)) { continue }
    if (Test-SupportedPython -Exe $candidate.Exe -Prefix $candidate.Prefix) {
        $python = $candidate
        break
    }
}

if (-not $python) {
    [Console]::Error.WriteLine('ERROR: Python 3.9 or newer is required (tried SUDARSHAN_PYTHON, py -3, python, python3).')
    exit 1
}

$installArgs = @($installScript, '--agent-root', $AgentRoot)
if ($NonInteractive) { $installArgs += '--noninteractive' }
if ($Repair) { $installArgs += '--repair' }
if ($Uninstall) { $installArgs += '--uninstall' }
if ($WithSearXNG) { $installArgs += '--with-searxng' }
if ($SkipSearXNG) { $installArgs += '--skip-searxng' }
if ($DryRun) { $installArgs += '--dry-run' }

$pythonExe = $python.Exe
$pythonPrefix = $python.Prefix
& $pythonExe @pythonPrefix @installArgs
exit $LASTEXITCODE
