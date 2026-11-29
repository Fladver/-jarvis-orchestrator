<# Install a pinned Jarvis release for the current Windows account; no WSL or elevation. #>
[CmdletBinding()]
param(
    [string]$Revision = 'v0.2.0',
    [string]$Source,
    [string]$InstallDir,
    [string]$BinDir,
    [string]$StateDir,
    [switch]$NoConnect
)

$ErrorActionPreference = 'Stop'
$temporary = $null

function Invoke-Checked {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Command failed: $Executable (exit $LASTEXITCODE)" }
}

try {
    if ($Revision -notmatch '^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)$') {
        throw 'Use a release tag or full commit for -Revision.'
    }
    $python = $null
    $pythonPrefix = @()
    if ($env:JARVIS_PYTHON) {
        $python = (Get-Command $env:JARVIS_PYTHON -ErrorAction Stop).Source
    } elseif (Get-Command py -ErrorAction SilentlyContinue) {
        $python = (Get-Command py).Source
        $pythonPrefix = @('-3')
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        $python = (Get-Command python).Source
    } else {
        throw 'Python 3.11 or newer is required. Install Python from python.org, then rerun this script.'
    }
    Invoke-Checked $python ($pythonPrefix + @('-c', 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)'))
    if (-not $NoConnect -and -not (Get-Command codex -ErrorAction SilentlyContinue)) {
        throw 'Install the Codex CLI first, then rerun this installer (https://developers.openai.com/codex/cli/).'
    }
    if (-not $Source) {
        $git = (Get-Command git -ErrorAction SilentlyContinue).Source
        if (-not $git) { throw 'Git is required. Install Git for Windows from git-scm.com, then retry.' }
        $temporary = Join-Path ([System.IO.Path]::GetTempPath()) ('jarvis-install-' + [guid]::NewGuid().ToString('N'))
        $Source = Join-Path $temporary 'source'
        New-Item -ItemType Directory -Path $temporary | Out-Null
        Invoke-Checked $git @('init', '--quiet', $Source)
        Invoke-Checked $git @('-C', $Source, 'remote', 'add', 'origin', 'https://github.com/Fladver/-jarvis-orchestrator.git')
        Invoke-Checked $git @('-C', $Source, '-c', 'core.hooksPath=NUL', 'fetch', '--quiet', '--depth=1', 'origin', $Revision)
        $resolved = (& $git -C $Source rev-parse --verify 'FETCH_HEAD^{commit}').Trim()
        if ($LASTEXITCODE -ne 0 -or $resolved -notmatch '^[0-9a-f]{40,64}$') { throw 'Cannot resolve the selected revision.' }
        Invoke-Checked $git @('-C', $Source, '-c', 'core.hooksPath=NUL', 'checkout', '--quiet', '--detach', $resolved)
        $Revision = $resolved
    }
    $installer = Join-Path $Source 'jarvis_orchestrator/resources/installer.py'
    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
        throw 'This revision does not include the installer. Choose v0.2.0 or a newer release.'
    }
    $arguments = $pythonPrefix + @($installer, '--source', $Source, '--revision', $Revision)
    if ($InstallDir) { $arguments += @('--install-dir', $InstallDir) }
    if ($BinDir) { $arguments += @('--bin-dir', $BinDir) }
    if ($StateDir) { $arguments += @('--state-dir', $StateDir) }
    if ($NoConnect) { $arguments += '--no-connect' }
    Invoke-Checked $python $arguments
} catch {
    Write-Error "Jarvis installation stopped: $_"
    exit 1
} finally {
    if ($temporary -and (Test-Path -LiteralPath $temporary)) {
        Remove-Item -LiteralPath $temporary -Recurse -Force
    }
}
