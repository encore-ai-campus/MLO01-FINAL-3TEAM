param([Parameter(Mandatory)][ValidateSet('01','02','03')][string]$Suffix)
$ErrorActionPreference='Stop'
$base=Join-Path $env:LOCALAPPDATA 'VIP-Grafana'
$node=Join-Path $env:ProgramFiles 'nodejs\node.exe'
$vb=Join-Path $env:ProgramFiles 'Oracle\VirtualBox\VBoxManage.exe'
$runner=Join-Path $base 'vm-start.cjs'
$user=[Security.Principal.WindowsIdentity]::GetCurrent().Name
$name='VIP VirtualBox Pair'
if (!(Test-Path $node) -or !(Test-Path $runner)) { throw 'Missing VM launcher' }
foreach($vm in @("vip-k3s-$Suffix","vip-db-$Suffix")){
    & $vb showvminfo $vm --machinereadable | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Profile mismatch' }
}
$action=New-ScheduledTaskAction -Execute $node -Argument ('"'+$runner+'" '+$Suffix) -WorkingDirectory $base
$principal=New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
$boot=New-ScheduledTaskTrigger -AtStartup
$boot.Delay='PT30S'
$login=New-ScheduledTaskTrigger -AtLogOn -User $user
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 2) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Trigger @($boot,$login) -Settings $settings -Description 'Start only the assigned VirtualBox control plane and database pair.' | Out-Null
