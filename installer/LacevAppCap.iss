; Inno Setup Script for Lacev-App-Cap (Windows 64-bit)
; Bundles LacevAppCap.exe + official WHQL ESP32 USB-Serial drivers (CP210x & CH340/CH341)

#define MyAppName "Lacev-App-Cap"
#define MyAppVersion "2.1.0"
#define MyAppPublisher "LACEV / PPGFV / UFPel"
#define MyAppURL "https://github.com/destritux/Lacev-App-Cap"
#define MyAppExeName "LacevAppCap.exe"

[Setup]
AppId={{8F3A4C2B-6E91-4D85-A93D-2E7B1C4F9012}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist\installer
OutputBaseFilename=LacevAppCap-Setup-x64
SetupIconFile=..\lacev-App.ico
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes

[Languages]
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "driver_cp210x"; Description: "Instalar driver USB ESP32 - Silicon Labs CP210x (CP2102 / CP2104)"; GroupDescription: "Drivers USB-Serial do ESP32 (recomendado):"
Name: "driver_ch341"; Description: "Instalar driver USB ESP32 - WCH CH340 / CH341"; GroupDescription: "Drivers USB-Serial do ESP32 (recomendado):"

[Files]
Source: "..\dist\LacevAppCap\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\drivers\*"; DestDir: "{app}\drivers"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "install_drivers_windows.bat"; DestDir: "{app}\drivers"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\{#MyAppName} - Reinstalar Drivers ESP32"; Filename: "{app}\drivers\install_drivers_windows.bat"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{sys}\pnputil.exe"; Parameters: "/add-driver ""{app}\drivers\cp210x\silabser.inf"" /install"; Flags: runhidden waituntilterminated; Tasks: driver_cp210x; StatusMsg: "Instalando driver USB ESP32 (Silicon Labs CP210x)..."
Filename: "{sys}\pnputil.exe"; Parameters: "/add-driver ""{app}\drivers\ch341\CH341SER\CH341SER.INF"" /install"; Flags: runhidden waituntilterminated; Tasks: driver_ch341; StatusMsg: "Instalando driver USB ESP32 (WCH CH340/CH341)..."
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
