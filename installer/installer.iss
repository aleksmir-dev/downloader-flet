; Inno Setup script для YouTube Downloader.
;
; Собирает установщик из готовой сборки flet build windows.
; Запуск (в GitHub Actions или локально):
;   iscc /DAppVersion=1.0.0 /DSourceDir="build\windows\x64\runner\Release" installer\installer.iss
;
; Результат: <SourceDir>\..\..\..\..\YouTubeDownloader-Setup-<версия>.exe
; (путь задаётся параметром OutputDir ниже)

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

#ifndef SourceDir
  #define SourceDir "..\build\windows\x64\runner\Release"
#endif

#define AppName "YouTube Downloader"
#define AppPublisher "Aleks"
#define AppExeName "youtube-downloader.exe"

[Setup]
; Уникальный идентификатор приложения; НЕ менять между версиями
AppId={{8C4B2A61-7F3D-4A9E-9C21-5D6E1B0A4F77}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
OutputBaseFilename=YouTubeDownloader-Setup-{#AppVersion}
OutputDir=..\dist
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesInstallIn64BitMode=x64compatible
ArchitecturesAllowed=x64compatible
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\{#AppExeName}
; Иконка установщика (если есть .ico рядом; PNG не подходит)
; SetupIconFile=app.ico

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
; Вся сборка целиком: exe, data\, app\, DLL и т.д.
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(AppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
