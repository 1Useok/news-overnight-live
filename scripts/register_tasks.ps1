# 평일마다 세 번 실행되도록 Windows 작업 스케줄러에 등록한다.
#   등록:  powershell -ExecutionPolicy Bypass -File scripts\register_tasks.ps1 -Python C:\path\to\python.exe
#   해제:  powershell -ExecutionPolicy Bypass -File scripts\register_tasks.ps1 -Unregister
# 로그인한 사용자 권한으로 돌며, PC가 켜져 있고 로그인된 상태에서만 실행된다.
param(
    [string]$Python = "python",
    [switch]$Unregister
)
$schedule = [ordered]@{ "open" = "08:20"; "collect" = "09:00"; "close" = "14:55" }
$runner = Join-Path $PSScriptRoot "run_task.ps1"
foreach ($name in $schedule.Keys) {
    $task = "newslive-$name"
    if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $task -Confirm:$false
    }
    if ($Unregister) { Write-Output "해제: $task"; continue }
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`" -Command $name -Python `"$Python`""
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday, Tuesday, Wednesday, Thursday, Friday -At $schedule[$name]
    # 예정 시각에 PC가 꺼져 있었으면 켜진 뒤 바로 실행한다. 늦게 시작한 경우의 처리는 프로그램이 한다
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Hours 7) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings `
        -Description "news-overnight-live: $name" | Out-Null
    Write-Output "등록: $task (평일 $($schedule[$name]))"
}
