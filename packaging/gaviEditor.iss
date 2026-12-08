; Inno Setup 6 script for gaviEditor (Windows x64)
#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif
#ifndef NumericVersion
  #define NumericVersion "0.1.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\gaviEditor"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "gaviEditor-win64-setup"
#endif
#ifndef LicenseFile
  #define LicenseFile "..\LICENSE"
#endif
#ifndef IconFile
  #define IconFile "..\desktop\src\gavi_desktop\icon.ico"
#endif

[Setup]
AppId={{7A9E4C1B-5F32-4D8E-9C1A-2B6E8D4F1A03}
AppName=gaviEditor
AppVersion={#AppVersion}
AppVerName=gaviEditor {#AppVersion}
AppPublisher=gaviEditor contributors
AppPublisherURL=https://github.com/Seohd99/GaviEditor
AppSupportURL=https://github.com/Seohd99/GaviEditor/issues
AppUpdatesURL=https://github.com/Seohd99/GaviEditor/releases
VersionInfoVersion={#NumericVersion}
DefaultDirName={autopf}\gaviEditor
DefaultGroupName=gaviEditor
AllowNoIcons=yes
LicenseFile={#LicenseFile}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\gaviEditor.exe
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ChangesAssociations=no

[Languages]
#ifdef HasKorean
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[CustomMessages]
english.OpenWithGaviEditor=Open with gaviEditor
english.AddContextMenu=Add "Open with gaviEditor" to Explorer context menu
english.LaunchProgram=Launch gaviEditor
#ifdef HasKorean
korean.OpenWithGaviEditor=gaviEditor로 열기
korean.AddContextMenu=탐색기 우클릭 메뉴에 "gaviEditor로 열기" 추가
korean.LaunchProgram=gaviEditor 실행
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked
Name: "contextmenu"; Description: "{cm:AddContextMenu}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\gaviEditor"; Filename: "{app}\gaviEditor.exe"
Name: "{autodesktop}\gaviEditor"; Filename: "{app}\gaviEditor.exe"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\*\shell\gaviEditor"; ValueType: string; ValueName: ""; ValueData: "{cm:OpenWithGaviEditor}"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\*\shell\gaviEditor"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\gaviEditor.exe"",0"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\*\shell\gaviEditor\command"; ValueType: string; ValueName: ""; ValueData: """{app}\gaviEditor.exe"" ""%1"""; Tasks: contextmenu

[Run]
Filename: "{app}\gaviEditor.exe"; Description: "{cm:LaunchProgram}"; Flags: nowait postinstall skipifsilent
