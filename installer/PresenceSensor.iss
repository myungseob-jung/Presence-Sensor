#define DashboardName "SmartThings 재실 센서 모니터"

[Setup]
AppId={{B3830849-86AD-4F70-A48E-6F5F5A8156B7}
AppName={#DashboardName}
AppVersion={#DashboardVersion}
AppPublisher=Presence Sensor
DefaultDirName=D:\SmartThings\Presence Sensor
DisableDirPage=no
DefaultGroupName=Presence Sensor
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#BuildOutput}
OutputBaseFilename=Presence-Sensor-Setup
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
InfoAfterFile={#Payload}\RAW_CSV_SETUP.txt

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Payload}\raw_archive_config.example.json"; DestDir: "{app}"; DestName: "raw_archive_config.json"; Flags: onlyifdoesntexist

[Icons]
Name: "{group}\Presence Sensor Live Monitor"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\dashboard_monitor.ps1"""; WorkingDir: "{app}"
Name: "{group}\{#DashboardName}"; Filename: "{app}\run_dashboard.bat"; WorkingDir: "{app}"
Name: "{autodesktop}\{#DashboardName}"; Filename: "{app}\run_dashboard.bat"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\run_dashboard.bat"; Description: "{cm:LaunchProgram,{#DashboardName}}"; WorkingDir: "{app}"; Flags: shellexec nowait postinstall skipifsilent
