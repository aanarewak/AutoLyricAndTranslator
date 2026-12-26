#ifndef AppName
  #define AppName "AutoLyricTranslate"
#endif
#ifndef DisplayName
  #define DisplayName "AutoLyric & Translate"
#endif
#ifndef FolderName
  #define FolderName "AutoLyric Translate"
#endif
#ifndef AppVersion
  #define AppVersion "1.0.3"
#endif

[Setup]
AppId={{4C7E91A2-8B35-4D12-9F60-2E5A8D1C7B34}
AppName={#DisplayName}
AppVersion={#AppVersion}
AppPublisher=aanarewak
DefaultDirName={autopf}\{#FolderName}
DefaultGroupName={#DisplayName}
UsePreviousAppDir=no
OutputDir=installer_out
OutputBaseFilename={#AppName}-Setup-v{#AppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
CloseApplications=yes
SetupIconFile={#AppIcon}
UninstallDisplayIcon={app}\{#AppName}.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "fwrule"; Description: "Izinkan port TCP 80/8765 & UDP 5353 di Windows Firewall (livecue.local / vMix / OBS)"; GroupDescription: "Jaringan:"

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#DisplayName}"; Filename: "{app}\{#AppName}.exe"
Name: "{autodesktop}\{#DisplayName}"; Filename: "{app}\{#AppName}.exe"; Tasks: desktopicon

[Run]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Event Broadcast Studio WS (8765)"""; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate WS (8765)"""; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate HTTP (80)"""; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate mDNS (5353)"""; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""AutoLyric Translate HTTP (80)"" dir=in action=allow protocol=TCP localport=80 profile=any"; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""AutoLyric Translate WS (8765)"" dir=in action=allow protocol=TCP localport=8765 profile=any"; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""AutoLyric Translate mDNS (5353)"" dir=in action=allow protocol=UDP localport=5353 profile=any"; Flags: runhidden waituntilterminated; Tasks: fwrule
Filename: "{app}\{#AppName}.exe"; Description: "Jalankan AutoLyric && Translate"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate HTTP (80)"""; Flags: runhidden waituntilterminated; RunOnceId: "RmHttp80"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate mDNS (5353)"""; Flags: runhidden waituntilterminated; RunOnceId: "RmMdns5353"
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""AutoLyric Translate WS (8765)"""; Flags: runhidden waituntilterminated; RunOnceId: "RemoveFirewallRule"
