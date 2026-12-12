# Run Python only in the project prefix; inherited base/user Python paths are ignored.
# Usage: & ./scripts/run_project.ps1 -m pytest ...
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$projectEnv = Join-Path $projectRoot '.conda-env'
if (-not (Test-Path -LiteralPath (Join-Path $projectEnv 'python.exe')) -or
    -not (Test-Path -LiteralPath (Join-Path $projectEnv 'conda-meta/history'))) {
    throw "Project Conda environment missing: $projectEnv. Complete W1-T1; see environment.yml."
}
$condaManager = $env:CONDA_EXE
if (-not $condaManager -or -not (Test-Path -LiteralPath $condaManager)) {
    $condaCommand = Get-Command conda.exe -ErrorAction SilentlyContinue
    if ($condaCommand) { $condaManager = $condaCommand.Source }
    elseif (Test-Path -LiteralPath 'D:\Anaconda\Scripts\conda.exe') {
        $condaManager = 'D:\Anaconda\Scripts\conda.exe'
    } else { throw 'Conda manager not found. Set CONDA_EXE to its absolute path.' }
}
$overrides = @{
    PYTHONNOUSERSITE = '1'; PYTHONPATH = $null; PYTHONHOME = $null
    PYTHONUSERBASE = $null; PYTHONDONTWRITEBYTECODE = '1'
    PROJ_DATA = $null; PROJ_LIB = $null
    PIP_CONFIG_FILE = 'NUL'; PIP_TARGET = $null; PIP_PREFIX = $null; PIP_USER = $null
    CONDA_OVERRIDE_CUDA = ' '; CONDA_REPORT_ERRORS = 'false'
}
$saved = @{}
foreach ($key in $overrides.Keys) {
    $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $overrides[$key], 'Process')
}
$exitCode = 1
Push-Location $projectRoot
try {
    & $condaManager run --no-capture-output --prefix $projectEnv python @args
    $exitCode = $LASTEXITCODE
} finally {
    Pop-Location
    foreach ($key in $saved.Keys) {
        [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process')
    }
}
exit $exitCode
