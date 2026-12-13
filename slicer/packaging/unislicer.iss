; Inno Setup script for the Windows installer. Built by .github/workflows/unislicer-windows.yml
#ifndef MyAppVersion
  #define MyAppVersion "1.0.0"
#endif
; PreForm Server (Formlabs' free background program, used by "Send to Formlabs"): downloaded from Formlabs
; during setup only when this computer has none yet - never shipped inside the installer
#define PreFormServerUrl "https://downloads.formlabs.com/PreFormServer/Release/3.65.2/PreForm_Server_win_3.65.2_release_releaser_676_142401.zip"

[Setup]
AppId={{8C4C5D2E-6B1A-4F0E-9B7A-1E2D3C4B5A69}
AppName=UniSlicer
AppVersion={#MyAppVersion}
AppVerName=UniSlicer {#MyAppVersion}
AppPublisher=UniSlicer
DefaultDirName={autopf}\UniSlicer
DefaultGroupName=UniSlicer
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\dist
OutputBaseFilename=UniSlicer-Setup
SetupIconFile=unislicer.ico
UninstallDisplayIcon={app}\UniSlicer.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; a running UniSlicer locks its files: it holds the mutex UniSlicerAppMutex, checked in InitializeSetup below
; (not with AppMutex=, which checks at once: an update started from the program found it still closing and
; stopped with "Setup has detected that UniSlicer is currently running")
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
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
; the language picked in the installer becomes the app's language (QSettings "UniSlicer/UniSlicer")
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicer"; ValueType: string; ValueName: "language"; ValueData: "he"; Languages: hebrew
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicer"; ValueType: string; ValueName: "language"; ValueData: "en"; Languages: english
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicer"; ValueType: string; ValueName: "language"; ValueData: "ru"; Languages: russian
#ifdef HaveArabic
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicer"; ValueType: string; ValueName: "language"; ValueData: "ar"; Languages: arabic
#endif

; the "Ask Claude" window was removed: delete an API key an earlier version saved on this computer
Root: HKCU; Subkey: "Software\UniSlicer\UniSlicer"; ValueType: none; ValueName: "claude_api_key"; Flags: deletevalue

; "Open with UniSlicer" for model files (does not take over the default program)
; ZOE's "open in UniSlicer": unislicer://open?req=<id> (a request file in K:\_unislicer\requests; nothing is printed from a link)
Root: HKCU; Subkey: "Software\Classes\unislicer"; ValueType: string; ValueName: ""; ValueData: "URL:UniSlicer"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\unislicer"; ValueType: string; ValueName: "URL Protocol"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\unislicer\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\UniSlicer.exe,0"
Root: HKCU; Subkey: "Software\Classes\unislicer\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\UniSlicer.exe"" ""%1"""
Root: HKCU; Subkey: "Software\Classes\UniSlicer.Model"; ValueType: string; ValueName: ""; ValueData: "3D model (UniSlicer)"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\UniSlicer.Model\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\UniSlicer.exe,0"
Root: HKCU; Subkey: "Software\Classes\UniSlicer.Model\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\UniSlicer.exe"" ""%1"""
Root: HKCU; Subkey: "Software\Classes\.stl\OpenWithProgids"; ValueType: string; ValueName: "UniSlicer.Model"; ValueData: ""; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Classes\.3mf\OpenWithProgids"; ValueType: string; ValueName: "UniSlicer.Model"; ValueData: ""; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Classes\.obj\OpenWithProgids"; ValueType: string; ValueName: "UniSlicer.Model"; ValueData: ""; Flags: uninsdeletevalue
Root: HKCU; Subkey: "Software\Classes\.ply\OpenWithProgids"; ValueType: string; ValueName: "UniSlicer.Model"; ValueData: ""; Flags: uninsdeletevalue

[CustomMessages]
hebrew.PfsTask=התקן את PreForm Server של Formlabs (נדרש לשליחה למדפסות Formlabs; הורדה של כ-160MB)
english.PfsTask=Install Formlabs PreForm Server (needed to send to Formlabs printers; about a 160 MB download)
russian.PfsTask=Установить Formlabs PreForm Server (нужен для отправки на принтеры Formlabs; загрузка около 160 МБ)
hebrew.PfsGroup=Formlabs:
english.PfsGroup=Formlabs:
russian.PfsGroup=Formlabs:
hebrew.PfsFailed=לא ניתן היה להוריד או להתקין את PreForm Server (%1). UniSlicer הותקן; אפשר להוריד את PreForm Server מאתר Formlabs ולבחור אותו בחלון "שלח ל-Formlabs".
english.PfsFailed=PreForm Server could not be downloaded or installed (%1). UniSlicer is installed; PreForm Server can be downloaded from Formlabs' site and chosen in the "Send to Formlabs" window.
russian.PfsFailed=Не удалось загрузить или установить PreForm Server (%1). UniSlicer установлен; PreForm Server можно скачать на сайте Formlabs и выбрать в окне «Отправить в Formlabs».
hebrew.FwTask=אפשר למדפסות ברשת המקומית להתחבר ל-UniSlicer (חומת האש של Windows; נדרש ל-Phrozen XL. יופיע אישור מנהל)
english.FwTask=Let printers on the local network connect to UniSlicer (Windows firewall; needed for the Phrozen XL. Asks for administrator approval)
russian.FwTask=Разрешить принтерам локальной сети подключаться к UniSlicer (брандмауэр Windows; нужно для Phrozen XL. Потребуется подтверждение администратора)
hebrew.FwGroup=רשת:
english.FwGroup=Network:
russian.FwGroup=Сеть:
hebrew.FwFailed=כלל חומת האש לא נוסף (האישור בוטל או נכשל). אפשר להריץ שוב את ההתקנה, או לאשר את חלון Windows כשמדפסת מתחברת לראשונה.
english.FwFailed=The firewall rule was not added (approval was cancelled or failed). Run Setup again, or allow the Windows prompt when a printer first connects.
russian.FwFailed=Правило брандмауэра не добавлено (подтверждение отменено или не удалось). Запустите установку ещё раз или разрешите запрос Windows при первом подключении принтера.
#ifdef HaveArabic
arabic.FwTask=Let printers on the local network connect to UniSlicer (Windows firewall; needed for the Phrozen XL. Asks for administrator approval)
arabic.FwGroup=Network:
arabic.FwFailed=The firewall rule was not added (approval was cancelled or failed). Run Setup again, or allow the Windows prompt when a printer first connects.
arabic.PfsTask=Install Formlabs PreForm Server (needed to send to Formlabs printers; about a 160 MB download)
arabic.PfsGroup=Formlabs:
arabic.PfsFailed=PreForm Server could not be downloaded or installed (%1). UniSlicer is installed; PreForm Server can be downloaded from Formlabs' site and chosen in the "Send to Formlabs" window.
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
; offered (and ticked) only when no PreForm Server is found on this computer: never installed twice
Name: "preformserver"; Description: "{cm:PfsTask}"; GroupDescription: "{cm:PfsGroup}"; Check: not PreFormServerFound
; offered (and ticked) only when this installed UniSlicer.exe has no firewall rule yet: the Phrozen XL printers
; (SDCP V2) connect IN to UniSlicer, which Windows blocks until allowed
Name: "firewall"; Description: "{cm:FwTask}"; GroupDescription: "{cm:FwGroup}"; Check: not FirewallRuleFound

[Dirs]
; exported print files: <install folder>\Prints\<file name>\<file name>.<ext>; writable for the user even
; in Program Files, and kept when UniSlicer is uninstalled or updated
Name: "{app}\Prints"; Permissions: users-modify; Flags: uninsneveruninstall

[Files]
Source: "..\dist\UniSlicer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\UniSlicer"; Filename: "{app}\UniSlicer.exe"
Name: "{autodesktop}\UniSlicer"; Filename: "{app}\UniSlicer.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\UniSlicer.exe"; Description: "{cm:LaunchProgram,UniSlicer}"; Flags: nowait postinstall skipifsilent runasoriginaluser
; an update from inside the program installs silently: open the program again when it is done
Filename: "{app}\UniSlicer.exe"; Flags: nowait runasoriginaluser skipifnotsilent

[Code]
{ the places UniSlicer looks for PreForm Server (formlabs.candidate_paths), and the path chosen in it before }
function PreFormServerFound(): Boolean;
var
  Saved: String;
begin
  Result := FileExists(ExpandConstant('{localappdata}\Formlabs\PreFormServer\PreFormServer.exe')) or
            FileExists(ExpandConstant('{localappdata}\PreFormServer\PreFormServer.exe')) or
            FileExists(ExpandConstant('{commonpf64}\Formlabs\PreFormServer\PreFormServer.exe')) or
            FileExists(ExpandConstant('{commonpf64}\PreFormServer\PreFormServer.exe')) or
            FileExists(ExpandConstant('{%USERPROFILE}\Downloads\PreFormServer\PreFormServer.exe')) or
            FileExists(ExpandConstant('{%USERPROFILE}\Desktop\PreFormServer\PreFormServer.exe'));
  if (not Result) and RegQueryStringValue(HKCU, 'Software\UniSlicer\UniSlicer', 'formlabs_exe', Saved) then
    Result := (Saved <> '') and FileExists(Saved);
end;

{ download Formlabs' zip and unpack it to %LOCALAPPDATA%\Formlabs\PreFormServer - where UniSlicer looks first.
  A failure never stops UniSlicer's own install: it is said, and the program can be pointed at it later. }
procedure InstallPreFormServer();
var
  Zip, Dest, Params: String;
  Code: Integer;
begin
  if PreFormServerFound() then
    Exit;
  Zip := ExpandConstant('{tmp}\PreFormServer.zip');
  Dest := ExpandConstant('{localappdata}\Formlabs');
  try
    WizardForm.StatusLabel.Caption := 'PreForm Server (Formlabs)...';
    WizardForm.ProgressGauge.Style := npbstMarquee;
    DownloadTemporaryFile('{#PreFormServerUrl}', 'PreFormServer.zip', '', nil);
    ForceDirectories(Dest);
    Params := '-NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath ''' + Zip +
              ''' -DestinationPath ''' + Dest + ''' -Force"';
    if (not Exec('powershell.exe', Params, '', SW_HIDE, ewWaitUntilTerminated, Code)) or (Code <> 0) or
       (not FileExists(Dest + '\PreFormServer\PreFormServer.exe')) then
      RaiseException('unzip ' + IntToStr(Code));
  except
    SuppressibleMsgBox(FmtMessage(CustomMessage('PfsFailed'), [GetExceptionMessage]), mbError, MB_OK, IDOK);
  end;
  WizardForm.ProgressGauge.Style := npbstNormal;
end;

{ the firewall rule "UniSlicer printers" for THIS UniSlicer.exe (whoever installed it, wherever): already there? }
function FirewallRuleFound(): Boolean;
var
  Tmp: String;
  Text: AnsiString;
  Code: Integer;
begin
  Result := False;
  try
    Tmp := ExpandConstant('{tmp}\fwrule.txt');
    if Exec(ExpandConstant('{cmd}'), '/c netsh advfirewall firewall show rule name="UniSlicer printers" verbose > "' + Tmp + '"',
            '', SW_HIDE, ewWaitUntilTerminated, Code) and LoadStringFromFile(Tmp, Text) then
      Result := Pos(Lowercase(ExpandConstant('{app}\UniSlicer.exe')), Lowercase(String(Text))) > 0;
  except
    Result := False;
  end;
end;

{ add it, asking Windows for administrator approval just for this (the install itself needs none): inbound TCP to
  UniSlicer.exe from the local network only. An older rule for the same program is replaced, never doubled. }
procedure AddFirewallRule();
var
  App, Params: String;
  Code: Integer;
begin
  App := ExpandConstant('{app}\UniSlicer.exe');
  Params := '/c netsh advfirewall firewall delete rule name="UniSlicer printers" program="' + App + '" & ' +
            'netsh advfirewall firewall add rule name="UniSlicer printers" dir=in action=allow program="' + App +
            '" protocol=TCP remoteip=localsubnet profile=any';
  if (not ShellExec('runas', ExpandConstant('{cmd}'), Params, '', SW_HIDE, ewWaitUntilTerminated, Code)) or
     (not FirewallRuleFound()) then
    SuppressibleMsgBox(CustomMessage('FwFailed'), mbInformation, MB_OK, IDOK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  { not in a silent update from the program: no approval window pops up in the middle of it }
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('firewall') and not WizardSilent() then
    AddFirewallRule();
  { an update from the program (/FROMAPP=1, silent) installs it too when the computer still has none }
  if (CurStep = ssPostInstall) and (WizardIsTaskSelected('preformserver') or
     ((ExpandConstant('{param:FROMAPP|0}') = '1') and not PreFormServerFound())) then
    InstallPreFormServer();
end;

function InitializeSetup(): Boolean;
var
  Waited: Integer;
begin
  Result := True;
  Waited := 0;
  { started by the program's own Update (/FROMAPP=1): it is closing - give it up to 30 seconds }
  if ExpandConstant('{param:FROMAPP|0}') = '1' then
  begin
    while CheckForMutexes('UniSlicerAppMutex') and (Waited < 30000) do
    begin
      Sleep(500);
      Waited := Waited + 500;
    end;
  end;
  { still running (or Setup run by hand while it is open): ask to close it, as before }
  while CheckForMutexes('UniSlicerAppMutex') do
  begin
    if SuppressibleMsgBox(FmtMessage(SetupMessage(msgSetupAppRunningError), ['UniSlicer']), mbError, MB_OKCANCEL, IDCANCEL) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

{ the uninstaller too: not while UniSlicer is open (its files are in use) - AppMutex= did this before }
function InitializeUninstall(): Boolean;
begin
  Result := True;
  while CheckForMutexes('UniSlicerAppMutex') do
  begin
    if MsgBox(FmtMessage(SetupMessage(msgUninstallAppRunningError), ['UniSlicer']), mbError, MB_OKCANCEL) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
end;
