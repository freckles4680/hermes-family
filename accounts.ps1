# Launcher for scripts/accounts.py on Windows PowerShell:  .\accounts.ps1 init
# The same as family.ps1, but for separate accounts.
$env:FAMILY_LAUNCHER = "accounts"
try { & (Join-Path $PSScriptRoot "family.ps1") @args } finally { Remove-Item Env:FAMILY_LAUNCHER }
exit $LASTEXITCODE
