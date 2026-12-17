<#
The desktop window of this AI server's fleet agent (fleet\jarvis_node_gui.py): connect to the hub
or leave it, Ollama models (pull, delete, offer), ComfyUI packs, voices, capabilities.
Set the server up once first: .\scripts\fleet-worker.ps1 install -Join CODE ...
  .\scripts\fleet-gui.ps1              opens the window
  .\scripts\fleet-gui.ps1 -Shortcut    adds "JARVIS fleet node" to the desktop and the Start menu
#>
param([switch]$Shortcut)
. (Join-Path $PSScriptRoot "lib.ps1")
$Gui = Join-Path $Root "fleet\jarvis_node_gui.py"

# The agent's Python (Python 3.12, as fleet-worker.ps1), else any Python 3.11+ with Tk
$python = $null
foreach ($v in "-3.12", "-3.13", "-3.11", "-3") {
    $exe = & py $v -c "import sys, tkinter; print(sys.executable)" 2>$null
    if (-not $LASTEXITCODE -and $exe) { $python = ($exe | Select-Object -Last 1).Trim(); break }
}
if (-not $python) {
    throw "No Python with Tk found: winget install Python.Python.3.12 (the python.org build includes Tk)"
}
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = $python }

if ($Shortcut) {
    $shell = New-Object -ComObject WScript.Shell
    $places = @([Environment]::GetFolderPath("Desktop"), [Environment]::GetFolderPath("Programs"))
    foreach ($folder in $places) {
        $link = $shell.CreateShortcut((Join-Path $folder "JARVIS fleet node.lnk"))
        $link.TargetPath = $pythonw
        $link.Arguments = "`"$Gui`""
        $link.WorkingDirectory = $Root
        $link.Description = "Connect this AI server to the JARVIS hub, manage its models and capabilities"
        $link.IconLocation = "$env:SystemRoot\System32\imageres.dll,109"
        $link.Save()
    }
    Info "Shortcut 'JARVIS fleet node' added to the desktop and the Start menu"
    return
}
Start-Process -FilePath $pythonw -ArgumentList "`"$Gui`"" -WorkingDirectory $Root
