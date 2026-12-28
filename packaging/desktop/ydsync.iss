; Установщик ydsync для Windows (Inno Setup 6). Сборка: iscc /DAppVersion=0.27.5 /DSrcDir=dist-desktop\ydsync packaging\desktop\ydsync.iss
; Ставится для текущего пользователя (без прав администратора): демон запускается Планировщиком при входе, значок в трее — ключом Run.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SrcDir
  #define SrcDir "..\..\dist-desktop\ydsync"
#endif

[Setup]
AppId={{5E0A4C2D-3B7F-4D1A-9C6E-8A2F1B7D4E90}
AppName=ydsync
AppVersion={#AppVersion}
AppPublisher=leshiy2k
AppPublisherURL=https://github.com/leshiy2k/ydsync
; Метаданные файла установщика (SignPath проверяет название продукта и версию)
VersionInfoProductName=ydsync
VersionInfoVersion={#AppVersion}
VersionInfoProductVersion={#AppVersion}
VersionInfoProductTextVersion={#AppVersion}
VersionInfoTextVersion={#AppVersion}
VersionInfoCompany=leshiy2k
VersionInfoDescription=ydsync setup
VersionInfoCopyright=Copyright (c) 2026 leshiy2k, MIT License
DefaultDirName={autopf}\ydsync
DefaultGroupName=ydsync
PrivilegesRequired=lowest
OutputDir=..\..\dist-desktop
OutputBaseFilename=ydsync-{#AppVersion}-windows-setup
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
SetupIconFile=ydsync.ico
UninstallDisplayIcon={app}\ydsync-tray.exe
DisableProgramGroupPage=yes
UninstallDisplayName=ydsync
CloseApplications=force
RestartApplications=no
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Files]
Source: "{#SrcDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\ydsync"; Filename: "{app}\ydsync-tray.exe"
Name: "{userstartmenu}\ydsync"; Filename: "{app}\ydsync-tray.exe"

[Run]
Filename: "{app}\ydsync.exe"; Parameters: "autostart on"; Flags: runhidden; StatusMsg: "Настройка автозапуска…"
Filename: "schtasks"; Parameters: "/Run /TN ydsync"; Flags: runhidden; StatusMsg: "Запуск демона…"
Filename: "{app}\ydsync-tray.exe"; Parameters: "--open"; Description: "Открыть ydsync"; Flags: nowait postinstall skipifsilent
; тихая установка (автообновление): установщик закрыл значок в трее, возвращаем его без открытия окна
Filename: "{app}\ydsync-tray.exe"; Parameters: "--minimized"; Flags: nowait runasoriginaluser; Check: WizardSilent

[UninstallRun]
Filename: "{app}\ydsync.exe"; Parameters: "autostart off"; Flags: runhidden; RunOnceId: "ydsync-autostart-off"
Filename: "schtasks"; Parameters: "/End /TN ydsync"; Flags: runhidden; RunOnceId: "ydsync-task-end"
Filename: "taskkill"; Parameters: "/F /IM ydsync-daemon.exe /IM ydsync-tray.exe"; Flags: runhidden; RunOnceId: "ydsync-kill"
