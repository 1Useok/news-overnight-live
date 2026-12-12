# 작업 스케줄러가 부르는 실행 스크립트. 저장소 위치를 기준으로 환경을 잡고 명령 하나를 실행한다.
param(
    [Parameter(Mandatory = $true)][ValidateSet("collect", "close", "open")][string]$Command,
    [string]$Python = "python"
)
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $root "src"
$env:PYTHONIOENCODING = "utf-8"
Set-Location $root
& $Python -m newslive $Command
exit $LASTEXITCODE
