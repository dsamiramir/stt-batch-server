<#
.SYNOPSIS
    Restarts the STT batch server. Uptime Kuma's restart directive calls this.

.DESCRIPTION
    Start-ScheduledTask on its own cannot recover the failure this server
    actually has. When the HTTP listener dies but the process lives on, the
    task stays 'Running', and with MultipleInstances=IgnoreNew Task Scheduler
    refuses the start with 0x800710E0 - which is how the server stayed dead
    for 19 hours on 2026-11-25 while Kuma swung at it every five minutes and
    logged every swing as a success.

    So end the old instance before starting a new one. Stop-ScheduledTask
    kills only the task's direct child (the launching powershell.exe), so the
    server's own python processes have to be ended here too. Leave them and
    the replacement is worse than useless: run_server.ps1 exits quietly when
    the port is taken, and two workers would share data/jobs.db.

    Processes are matched on this project's path and ended by PID. Nothing is
    ever matched by image name - this PC runs several other python servers.

.PARAMETER StopOnly
    Clear the old instance and stop there, without starting a replacement.
#>

[CmdletBinding()]
param(
    [string] $TaskName = 'STT Batch Server',
    [int] $TimeoutSec = 30,
    [switch] $StopOnly
)

$ErrorActionPreference = 'Stop'

$proj = Split-Path -Parent $PSScriptRoot

# Port comes from .env when set, so this script and the server never disagree.
$port = 8760
$envFile = Join-Path $proj '.env'
if (Test-Path $envFile) {
    $hit = Select-String -Path $envFile -Pattern '^\s*STT_PORT\s*=\s*(\d+)' -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($hit) { $port = [int]$hit.Matches[0].Groups[1].Value }
}

function Get-ServerProcess {
    $all = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='powershell.exe'")
    # The launcher and the venv's python both name the project on their
    # command line. Require the project path, so another project's server is
    # never a candidate.
    $named = @($all | Where-Object {
        $_.CommandLine -and $_.CommandLine -like "*$proj*" -and
        ($_.CommandLine -like '*app.serve*' -or $_.CommandLine -like '*run_server.ps1*')
    })
    # The venv's python.exe is a trampoline: it re-execs the base interpreter,
    # whose command line is a bare "-m app.serve" and names no project at all.
    # That one is only reachable through its parent - and it is the process
    # actually serving, so missing it is how orphans survive a restart.
    $ids = @($named | ForEach-Object { $_.ProcessId })
    $children = @($all | Where-Object { $ids -contains $_.ParentProcessId })
    @($named + $children) | Sort-Object ProcessId -Unique
}

if ((Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
    $state = (Get-ScheduledTask -TaskName $TaskName).State
    if ($state -eq 'Running') {
        Write-Output "태스크 '$TaskName' 인스턴스를 중지합니다 (상태: $state)."
        Stop-ScheduledTask -TaskName $TaskName
        Start-Sleep -Seconds 3
    }
} else {
    throw "예약 작업 '$TaskName' 이 없습니다. scripts\install_task.ps1 로 먼저 등록하세요."
}

foreach ($proc in Get-ServerProcess) {
    Write-Output "남은 서버 프로세스 종료: PID $($proc.ProcessId) ($($proc.Name))"
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
}

# The listener outliving its process would make the new instance a no-op.
$deadline = (Get-Date).AddSeconds(10)
while ((Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) -and
       (Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
}

if ($StopOnly) {
    Write-Output "중지만 요청됐으므로 기동하지 않습니다."
    exit 0
}

Write-Output "태스크 '$TaskName' 을 기동합니다."
Start-ScheduledTask -TaskName $TaskName

$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        Write-Output "포트 $port 응답 확인. 기동 완료."
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

$result = (Get-ScheduledTaskInfo -TaskName $TaskName).LastTaskResult
Write-Output ("포트 $port 가 ${TimeoutSec}초 안에 열리지 않았습니다. LastTaskResult=0x{0:X}" -f $result)
exit 1
