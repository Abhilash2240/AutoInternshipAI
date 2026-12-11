param([Parameter(ValueFromRemainingArguments=$true)][string[]]$ArgsList)
$HomeDir = if ($env:AUTOINTERN_HOME) { $env:AUTOINTERN_HOME } else { (Resolve-Path "$PSScriptRoot\..\..\..").Path }
$Py = Join-Path $HomeDir ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) { $Py = "python" }
& $Py -m autointernship @ArgsList
exit $LASTEXITCODE
