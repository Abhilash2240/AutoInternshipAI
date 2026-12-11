param(
    [Parameter(Mandatory=$true)][ValidateSet("run_now","pause","resume","status","uninstall")][string]$Action
)
$Root = if ($env:AUTOINTERN_HOME) { $env:AUTOINTERN_HOME } else { (Split-Path -Parent $PSScriptRoot) }
$Py = Join-Path $Root ".venv\Scripts\python.exe"
& $Py -m autointernship scheduler $Action
