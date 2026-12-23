; The Windows installer of the JARVIS fleet node app (Inno Setup 6), made from the folder
; packaging/build_node_app.py builds (dist\JARVIS-Fleet-Node). For the user only: no administrator rights.
;   iscc /DAppVersion=0.1.0 packaging\windows\jarvis-fleet-node.iss
; -> dist\installers\JARVIS-Fleet-Node-Setup-0.1.0.exe

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6F3B2C1E-8D4A-4E7B-9C2F-5A1D7E9B3C40}
AppName=JARVIS Fleet Node
AppVersion={#AppVersion}
AppPublisher=JARVIS
AppPublisherURL=https://github.com/CyrilGendarme/Self-Hosted-AI-Server
DefaultDirName={localappdata}\Programs\JARVIS Fleet Node
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\dist\installers
OutputBaseFilename=JARVIS-Fleet-Node-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\JARVIS-Fleet-Node.exe
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "..\..\dist\JARVIS-Fleet-Node\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion createallsubdirs

[Icons]
Name: "{autoprograms}\JARVIS Fleet Node"; Filename: "{app}\JARVIS-Fleet-Node.exe"
Name: "{autodesktop}\JARVIS Fleet Node"; Filename: "{app}\JARVIS-Fleet-Node.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\JARVIS-Fleet-Node.exe"; Description: "Open JARVIS Fleet Node"; Flags: nowait postinstall skipifsilent
