<#
Runs ComfyUI at each logon of your Windows session (scheduled task "JARVIS ComfyUI", hidden
window, log in engines\comfyui.log), on 127.0.0.1:8188 where Docker Desktop reaches it.
No administrator rights needed. Docker Desktop must be set to start at sign-in as well.
  .\scripts\comfyui-service.ps1 install     create the task and start it now
  .\scripts\comfyui-service.ps1 remove      stop and delete it
  .\scripts\comfyui-service.ps1 status
#>
param([Parameter(Mandatory)][ValidateSet("install", "remove", "status")][string]$Action)
. (Join-Path $PSScriptRoot "lib.ps1")
$name = "JARVIS ComfyUI"
switch ($Action) {
    "install" {
        if (-not (Test-Path "$Engines\ComfyUI\venv\Scripts\python.exe")) { throw "ComfyUI not installed: .\scripts\install-comfyui.ps1" }
        $shell = (Get-Process -Id $PID).Path
        $log = Join-Path $Engines "comfyui.log"
        $cmd = "& '$PSScriptRoot\start-comfyui.ps1' *> '$log'"
        $action = New-ScheduledTaskAction -Execute $shell -WorkingDirectory $Root `
            -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command `"$cmd`""
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
        Start-ScheduledTask -TaskName $name
        Info "Task '$name' created and started; it runs at each logon. Log: $log"
    }
    "remove" {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $name; Unregister-ScheduledTask -TaskName $name -Confirm:$false
            Info "Removed '$name'"
        } else { Info "No task '$name'" }
    }
    "status" { Get-ScheduledTask -TaskName $name | Get-ScheduledTaskInfo }
}
