; DirectADB Windows x64 All-in-One Installer (Inno Setup 6)
; Bundles DirectADB.exe + wfd-host.exe + gnirehtet + adb.exe + scrcpy.exe (Zero external dependencies)

#define MyAppName "DirectADB"
#define MyAppVersion "0.4.7"
#define MyAppPublisher "yytw21"
#define MyAppURL "https://github.com/yytw21/DirectADB"
#define MyAppExeName "DirectADB.exe"

[Setup]
AppId={{D1AADB01-4B2C-4F00-9A11-000000000403}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
OutputDir=..\dist_release
OutputBaseFilename=DirectADB-Setup-v{#MyAppVersion}-x64
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\pc\dist\DirectADB.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\pc\bin\wfd-host.exe"; DestDir: "{app}\bin"; Flags: ignoreversion
Source: "..\pc\bin\scrcpy\*"; DestDir: "{app}\bin\scrcpy"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\pc\bin\gnirehtet\*"; DestDir: "{app}\bin\gnirehtet"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\pc\scripts\*"; DestDir: "{app}\scripts"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\THIRD_PARTY_NOTICES.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent shellexec
