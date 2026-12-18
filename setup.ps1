# Windows launcher for the Auto-Orchestrator setup wizard.
# Finds Python 3.11 or newer (py -3.11, then python) and runs tools\setup_wizard.py with all
# arguments. It downloads nothing and runs no downloaded code.
#   powershell -ExecutionPolicy Bypass -File setup.ps1             guided setup
#   powershell -ExecutionPolicy Bypass -File setup.ps1 --dry-run   plan only
#   powershell -ExecutionPolicy Bypass -File setup.ps1 --yes       accept the defaults
# No param block on purpose: every argument (including --dry-run style flags) is passed through $args.

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$wizard = Join-Path $here 'tools\setup_wizard.py'
$versionCheck = 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'

$candidates = @(
    @{ Exe = 'py'; Prefix = @('-3.11') },
    @{ Exe = 'python'; Prefix = @() }
)

$found = $null
foreach ($candidate in $candidates) {
    if (-not (Get-Command $candidate.Exe -ErrorAction SilentlyContinue)) { continue }
    try {
        & $candidate.Exe @($candidate.Prefix) -c $versionCheck *> $null
        if ($LASTEXITCODE -eq 0) { $found = $candidate; break }
    }
    catch {
        # not usable (for example the Microsoft Store alias); try the next candidate
    }
}

if (-not $found) {
    Write-Host 'error: Python 3.11 or newer was not found (tried: py -3.11, python).' -ForegroundColor Red
    Write-Host 'Install it from https://www.python.org/downloads/ (tick "Add python.exe to PATH"),'
    Write-Host 'then open a new PowerShell window and run this script again.'
    exit 1
}

$wizardArgs = @($found.Prefix) + @($wizard) + @($args)
& $found.Exe @wizardArgs
exit $LASTEXITCODE
