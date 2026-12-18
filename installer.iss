#ifndef AppName
  #define AppName "EventBroadcastStudio"
#endif
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{8F3B2A1C-4E5D-4F6A-9B0C-1D2E3F4A5B6C}
AppName=Event Broadcast Studio
AppVersion={#AppVersion}
AppPublisher=Event Broadcast Studio
DefaultDirName={autopf}\Event Broadcast Studio
DefaultGroupName=Event Broadcast Studio
OutputDir=installer_out
OutputBaseFilename={#AppName}-Setup-v{#AppVersion}
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
CloseApplications=yes
UninstallDisplayIcon={app}\{#AppName}.exe
#ifdef AppIcon
SetupIconFile={#AppIcon}
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "fwrule"; Description: "Izinkan port TCP 8765 di Windows Firewall (Overlay LAN vMix / OBS)"; GroupDescription: "Jaringan:"

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Event Broadcast Studio"; Filename: "{app}\{#AppName}.exe"
Name: "{autodesktop}\Event Broadcast Studio"; Filename: "{app}\{#AppName}.exe"; Tasks: desktopicon

[Run]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Event Broadcast Studio WS (8765)"""; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Event Broadcast Studio WS (8765)"" dir=in action=allow protocol=TCP localport=8765 profile=any"; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{app}\{#AppName}.exe"; Description: "{cm:LaunchProgram,Event Broadcast Studio}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Event Broadcast Studio WS (8765)"""; Flags: runhidden waituntilterminated; RunOnceId: "RemoveFirewallRule"
