; Karaoke installer. Built by build.ps1, which passes AppVersion, Payload and OutDir.
; Per user, no administrator rights. Python, PyTorch and the AI model go to %USERPROFILE%\.karaoke
; (a short path: PyTorch exceeds the Windows 260-character limit in deep folders).
#define Torch "torch==2.7.1 torchaudio==2.7.1"
#define Runtime "{%USERPROFILE}\.karaoke"
#define UvUrl "https://github.com/astral-sh/uv/releases/download/0.14.0/uv-x86_64-pc-windows-msvc.zip"
#define UvSha256 "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"

[Setup]
AppId={{6B0F6E0B-6C0E-4F43-9A35-3C3B7C1D5E21}
AppName=ออแกน คาราโอเกะ
AppVersion={#AppVersion}
AppPublisher=Karaoke
VersionInfoVersion={#AppVersion}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DefaultDirName={localappdata}\Programs\Karaoke
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
CloseApplications=no
; Child processes inherit this guard, and it stops them from using the folder link that uv makes for
; Python. It protects installers running as administrator, which this one never does.
RedirectionGuard=no
OutputDir={#OutDir}
OutputBaseFilename=KaraokeSetup
SetupIconFile=..\karaoke.ico
UninstallDisplayIcon={app}\app\karaoke.ico
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
SetupLogging=yes
ArchiveExtraction=full

[Languages]
Name: "th"; MessagesFile: "compiler:Languages\Thai.isl"

[Tasks]
Name: "desktopicon"; Description: "สร้างไอคอนบนเดสก์ท็อป"

[InstallDelete]
Type: filesandordirs; Name: "{app}\app"
; Shortcuts of version 1.0, before the program was renamed.
Type: files; Name: "{userprograms}\คาราโอเกะ.lnk"
Type: files; Name: "{userdesktop}\คาราโอเกะ.lnk"

[Files]
Source: "{#Payload}\*"; DestDir: "{app}\app"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{userprograms}\ออแกน คาราโอเกะ"; Filename: "{#Runtime}\venv\Scripts\pythonw.exe"; Parameters: """{app}\app\desktop.py"""; WorkingDir: "{app}"; IconFilename: "{app}\app\karaoke.ico"; AppUserModelID: "Karaoke.Desktop"
Name: "{userdesktop}\ออแกน คาราโอเกะ"; Filename: "{#Runtime}\venv\Scripts\pythonw.exe"; Parameters: """{app}\app\desktop.py"""; WorkingDir: "{app}"; IconFilename: "{app}\app\karaoke.ico"; AppUserModelID: "Karaoke.Desktop"; Tasks: desktopicon

[Run]
Filename: "{#Runtime}\venv\Scripts\pythonw.exe"; Parameters: """{app}\app\desktop.py"""; WorkingDir: "{app}"; Description: "เปิดออแกน คาราโอเกะ"; Flags: postinstall nowait skipifsilent
Filename: "{#Runtime}\venv\Scripts\pythonw.exe"; Parameters: """{app}\app\desktop.py"""; WorkingDir: "{app}"; Flags: nowait; Check: IsUpdate

[UninstallDelete]
Type: filesandordirs; Name: "{app}\app"

[Code]
const
  AppMutexName = 'Local\KaraokeApp';

var
  Progress: TOutputMarqueeProgressWizardPage;

function SetEnvironmentVariable(Name, Value: String): Boolean;
  external 'SetEnvironmentVariableW@kernel32.dll stdcall';

function RuntimeDir: String;
begin
  Result := ExpandConstant('{#Runtime}');
end;

// The program itself starts the installer with /UPDATE and then closes.
function IsUpdate: Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/UPDATE') = 0 then
      Result := True;
end;

function WaitUntilClosed(Seconds: Integer): Boolean;
var
  I: Integer;
begin
  for I := 1 to Seconds * 4 do
  begin
    if not CheckForMutexes(AppMutexName) then
      Break;
    Sleep(250);
  end;
  Result := not CheckForMutexes(AppMutexName);
end;

function AskToClose(Seconds: Integer): Boolean;
begin
  Result := WaitUntilClosed(Seconds);
  while not Result do
  begin
    if SuppressibleMsgBox('โปรแกรมออแกน คาราโอเกะ เปิดอยู่ ปิดโปรแกรมก่อน แล้วกด OK', mbInformation, MB_OKCANCEL, IDCANCEL) = IDCANCEL then
      Exit;
    Result := WaitUntilClosed(1);
  end;
end;

function InitializeSetup: Boolean;
begin
  if IsUpdate then
    Result := AskToClose(30)
  else
    Result := AskToClose(0);
end;

function InitializeUninstall: Boolean;
begin
  Result := AskToClose(0);
end;

procedure InitializeWizard;
begin
  Progress := CreateOutputMarqueeProgressPage('กำลังเตรียมโปรแกรม', 'ครั้งแรกใช้เวลาสักพัก ครั้งต่อไปจะข้ามขั้นตอนนี้');
end;

procedure ShowOutput(const S: String; const Error, FirstLine: Boolean);
begin
  Log(S);
  if Trim(S) <> '' then
    Progress.SetText(Progress.Msg1Label.Caption, Trim(S));
  Progress.Animate;
end;

function RunStep(const Title, Exe, Params: String): String;
var
  Code: Integer;
begin
  Result := '';
  Progress.SetText(Title, '');
  Log('Step: ' + Title);
  if not ExecAndLogOutput(Exe, Params, '', SW_HIDE, ewWaitUntilTerminated, Code, @ShowOutput) then
    Result := SysErrorMessage(Code)
  else if Code <> 0 then
    Result := 'รหัส ' + IntToStr(Code);
  if Result <> '' then
    Result := Title + ' ไม่สำเร็จ (' + Result + ')' + #13#10#13#10
      + 'ตรวจอินเทอร์เน็ตแล้วลองใหม่ ส่วนที่โหลดแล้วไม่ต้องโหลดซ้ำ' + #13#10 + 'รายละเอียด: ' + ExpandConstant('{log}');
end;

// uv installs Python and the packages. The download is checked against a fixed hash.
function FetchUv: String;
begin
  Result := '';
  Progress.SetText('โหลดตัวจัดการแพ็กเกจ', '');
  try
    DownloadTemporaryFile('{#UvUrl}', 'uv.zip', '{#UvSha256}', nil);
    ForceDirectories(RuntimeDir + '\uv');
    ExtractArchive(ExpandConstant('{tmp}\uv.zip'), RuntimeDir + '\uv', '', True, nil);
  except
    Result := 'โหลดตัวจัดการแพ็กเกจไม่สำเร็จ ตรวจอินเทอร์เน็ตแล้วลองใหม่' + #13#10 + GetExceptionMessage;
  end;
end;

// Runs before any program file is replaced, so the old version keeps working if this fails.
function PrepareRuntime: String;
var
  Uv, Py, Requirements, Stamp, Wanted, Variant, Extra: String;
  Have: AnsiString;
  Free, Total: Int64;
begin
  Result := '';
  ExtractTemporaryFile('requirements.txt');
  Requirements := ExpandConstant('{tmp}\requirements.txt');
  Py := RuntimeDir + '\venv\Scripts\python.exe';
  Stamp := RuntimeDir + '\setup.stamp';
  // Changes whenever a version needs different packages.
  Wanted := GetSHA256OfFile(Requirements) + ' {#Torch}';
  if FileExists(Py) and LoadStringFromFile(Stamp, Have) and (Trim(String(Have)) = Wanted) then
    Exit;

  if not DirExists(RuntimeDir + '\venv\Lib\site-packages\torch') then
    if GetSpaceOnDisk64(ExtractFileDrive(RuntimeDir), Free, Total) and (Free < Int64(12) * 1024 * 1024 * 1024) then
    begin
      Result := 'พื้นที่ว่างในไดรฟ์ ' + ExtractFileDrive(RuntimeDir) + ' ไม่พอ ต้องมีอย่างน้อย 12 GB';
      Exit;
    end;

  Uv := RuntimeDir + '\uv\uv.exe';
  SetEnvironmentVariable('UV_CACHE_DIR', RuntimeDir + '\cache');
  SetEnvironmentVariable('UV_PYTHON_INSTALL_DIR', RuntimeDir + '\python');
  SetEnvironmentVariable('UV_PYTHON_INSTALL_BIN', '0');
  SetEnvironmentVariable('UV_PYTHON_INSTALL_REGISTRY', '0');
  SetEnvironmentVariable('UV_PYTHON_PREFERENCE', 'only-managed');
  SetEnvironmentVariable('UV_NO_PROGRESS', '1');
  SetEnvironmentVariable('TORCH_HOME', RuntimeDir + '\models');

  Progress.Show;
  try
    if not FileExists(Uv) then
      Result := FetchUv;
    if (Result = '') and not FileExists(Py) then
      Result := RunStep('1/4 ติดตั้ง Python', Uv, 'venv --allow-existing --python 3.12 "' + RuntimeDir + '\venv"');
    // CUDA build when an NVIDIA card is present, otherwise the much smaller CPU build.
    if Result = '' then
    begin
      Variant := 'cpu';
      if FileExists(ExpandConstant('{sys}\nvidia-smi.exe')) then
        Variant := 'cu126';
      Result := RunStep('2/4 โหลด AI ตัดเสียงร้อง (ประมาณ 3 GB ถ้ามีการ์ดจอ NVIDIA)', Uv,
        'pip install --python "' + Py + '" {#Torch} --index-url https://download.pytorch.org/whl/' + Variant);
    end;
    // yt-dlp needs a JavaScript engine for YouTube: Node.js if the computer has it, otherwise Deno.
    if Result = '' then
    begin
      Extra := '';
      if FileSearch('node.exe', GetEnv('PATH')) = '' then
        Extra := ' deno';
      Result := RunStep('3/4 ติดตั้งส่วนประกอบ', Uv,
        'pip install --python "' + Py + '" --upgrade-package yt-dlp -r "' + Requirements + '"' + Extra);
    end;
    // Loading everything once here also spares the first start a long wait for the virus scanner.
    if Result = '' then
      Result := RunStep('4/4 โหลดโมเดล', Py, '-c "import yt_dlp, uvicorn, fastapi, webview, imageio_ffmpeg, faster_whisper; from demucs.pretrained import get_model; get_model(''htdemucs'')"');
    if Result = '' then
    begin
      RunStep('เก็บกวาดไฟล์ชั่วคราว', Uv, 'cache clean');
      SaveStringToFile(Stamp, AnsiString(Wanted), False);
    end;
  finally
    Progress.Hide;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := PrepareRuntime;
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
begin
  if (Step = usPostUninstall) and not UninstallSilent then
    if MsgBox('เพลงที่เก็บไว้จะไม่ถูกลบ' + #13#10#13#10 + 'ลบ AI และการตั้งค่า (ประมาณ 8 GB) ด้วยไหม'
      + #13#10 + 'ตอบ "ไม่" ถ้าจะติดตั้งใหม่ภายหลัง', mbConfirmation, MB_YESNO) = IDYES then
      DelTree(RuntimeDir, True, True, True);
end;
