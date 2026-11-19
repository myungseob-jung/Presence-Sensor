[Setup]
AppId={{B3830849-86AD-4F70-A48E-6F5F5A8156B7}
AppName=Presence Sensor Dashboard
AppVersion={#DashboardVersion}
AppPublisher=Presence Sensor
DefaultDirName={localappdata}\Programs\Presence Sensor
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

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Presence Sensor Dashboard"; Filename: "{app}\run_dashboard.bat"; WorkingDir: "{app}"
Name: "{autodesktop}\Presence Sensor Dashboard"; Filename: "{app}\run_dashboard.bat"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\run_dashboard.bat"; Description: "{cm:LaunchProgram,Presence Sensor Dashboard}"; WorkingDir: "{app}"; Flags: shellexec nowait postinstall skipifsilent
