<# What this machine has, and which -Gpu option to give install-comfyui.ps1. #>
$os = Get-CimInstance Win32_OperatingSystem
"OS:      $($os.Caption) $($os.Version)"
"CPU:     $((Get-CimInstance Win32_Processor).Name.Trim())"
"RAM:     {0:N1} GB" -f ((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
"Disk C:  {0:N1} GB free" -f ((Get-PSDrive C).Free / 1GB)
$gpus = Get-CimInstance Win32_VideoController | ForEach-Object Name
"GPU(s):"; $gpus | ForEach-Object { "  $_" }
"Docker:  $(try { docker --version } catch { 'not installed' })"
"Python:  $(try { python --version } catch { 'not installed' })"
$g = $gpus -join " "
if ($g -match "NVIDIA") { $rec = "nvidia" }
elseif ($g -match "Radeon\(TM\) Graphics|Radeon Graphics|Vega") { $rec = "directml (integrated Radeon), or cpu" }
elseif ($g -match "AMD|Radeon") { $rec = "amd (ROCm for recent Radeon RX on Windows 11), or directml" }
elseif ($g -match "Arc") { $rec = "intel" }
else { $rec = "cpu" }
""
"Suggested: .\scripts\install-comfyui.ps1 -Gpu $rec"
