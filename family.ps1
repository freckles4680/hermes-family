# Launcher for scripts/family.py on Windows PowerShell:  .\family.ps1 init
# accounts.ps1 uses it to start scripts/accounts.py in the same way.
#
# Uses Python 3.11+ if this machine has one (as py, python or python3).
# Otherwise it runs the same script in a small container, so Docker Desktop is
# all you need. Set $env:FAMILY_USE_DOCKER = "1" to force the container.
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$name = if ($env:FAMILY_LAUNCHER) { $env:FAMILY_LAUNCHER } else { "family" }
$env:FAMILY_CMD = ".\$name.ps1"

function Test-Python([string[]]$Command) {
    $exe = $Command[0]
    $rest = @($Command | Select-Object -Skip 1)
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $false }
    try {
        & $exe @rest -c "import sys; sys.exit(sys.version_info < (3, 11))" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

if ($env:FAMILY_USE_DOCKER -ne "1") {
    # `py -3` first: on Windows a bare `python` is often the Microsoft Store stub.
    foreach ($candidate in @(@("py", "-3"), @("python"), @("python3"))) {
        if (Test-Python $candidate) {
            $exe = $candidate[0]
            $rest = @($candidate | Select-Object -Skip 1)
            & $exe @rest "scripts/$name.py" @args
            exit $LASTEXITCODE
        }
    }
    Write-Host "${name}: no Python 3.11+ found; running in a container instead."
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Error "${name}: Docker is not installed or not on PATH."
}
docker build -q -t hermes-family/tools images/tools | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Error "${name}: could not build the tools image. Is Docker Desktop running?" }

# A backup to restore can be in another folder: the container gets that folder as /backup.
$given = @($args)
$backup = @()
if ($given.Count -gt 1 -and $given[0] -eq "restore") {
    foreach ($i in 1..($given.Count - 1)) {
        if (Test-Path -LiteralPath $given[$i] -PathType Leaf) {
            $file = Get-Item -LiteralPath $given[$i]
            $backup = @("-v", "$($file.DirectoryName):/backup:ro")
            $given[$i] = "/backup/$($file.Name)"
        }
    }
}

$tty = @()
if (-not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected) { $tty = @("-t") }
docker run --rm -i @tty `
    -e FAMILY_CMD `
    -v "${PWD}:/work" @backup -v "//var/run/docker.sock:/var/run/docker.sock" `
    hermes-family/tools "scripts/$name.py" @given
exit $LASTEXITCODE
