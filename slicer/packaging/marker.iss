; UniSlicer Marker: the small separate program for the person who takes the prints off the printers.
; Built by .github/workflows/unislicer-windows.yml; nothing here touches an installed UniSlicer.
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif

[Setup]
AppId={{5E0D7A41-93C2-4B7E-8E55-2B6B0C1F7D28}
AppName=UniSlicer Marker
AppVersion={#MyAppVersion}
AppVerName=UniSlicer Marker {#MyAppVersion}
AppPublisher=UniSlicer
DefaultDirName={autopf}\UniSlicer Marker
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=UniSlicerMarker-Setup
SetupIconFile=unislicer.ico
UninstallDisplayIcon={app}\UniSlicerMarker.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
RestartApplications=no

[Languages]
Name: "hebrew"; MessagesFile: "compiler:Languages\Hebrew.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
#if FileExists(AddBackslash(CompilerPath) + "Languages\Arabic.isl")
Name: "arabic"; MessagesFile: "compiler:Languages\Arabic.isl"
#define HaveArabic
#endif

[Registry]
; the language picked here is the program's; an update keeps the one chosen in the program since
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicerMarker"; ValueType: string; ValueName: "language"; ValueData: "he"; Languages: hebrew; Flags: createvalueifdoesntexist
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicerMarker"; ValueType: string; ValueName: "language"; ValueData: "en"; Languages: english; Flags: createvalueifdoesntexist
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicerMarker"; ValueType: string; ValueName: "language"; ValueData: "ru"; Languages: russian; Flags: createvalueifdoesntexist
#ifdef HaveArabic
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicerMarker"; ValueType: string; ValueName: "language"; ValueData: "ar"; Languages: arabic; Flags: createvalueifdoesntexist
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\dist\UniSlicerMarker\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\UniSlicer Marker"; Filename: "{app}\UniSlicerMarker.exe"
Name: "{autodesktop}\UniSlicer Marker"; Filename: "{app}\UniSlicerMarker.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\UniSlicerMarker.exe"; Description: "{cm:LaunchProgram,UniSlicer Marker}"; Flags: nowait postinstall skipifsilent runasoriginaluser
; an update from inside the program installs silently: open it again when it is done
Filename: "{app}\UniSlicerMarker.exe"; Flags: nowait runasoriginaluser skipifnotsilent

[Code]
{ not while it is open: its files are in use. An update from the program (silent) waits for it to close. }
function InitializeSetup(): Boolean;
var
  Waited: Integer;
begin
  Result := True;
  Waited := 0;
  while WizardSilent() and CheckForMutexes('UniSlicerMarkerMutex') and (Waited < 30000) do
  begin
    Sleep(500);
    Waited := Waited + 500;
  end;
  while CheckForMutexes('UniSlicerMarkerMutex') do
    if SuppressibleMsgBox(FmtMessage(SetupMessage(msgSetupAppRunningError), ['UniSlicer Marker']), mbError, MB_OKCANCEL, IDCANCEL) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
end;

function InitializeUninstall(): Boolean;
begin
  Result := True;
  while CheckForMutexes('UniSlicerMarkerMutex') do
    if MsgBox(FmtMessage(SetupMessage(msgUninstallAppRunningError), ['UniSlicer Marker']), mbError, MB_OKCANCEL) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
end;
