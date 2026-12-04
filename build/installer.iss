; Inno Setup script for MICO360 Doc Toolkit
; Build the app first:  pyinstaller build/mico360.spec --noconfirm
; Then compile this with Inno Setup 6:  iscc build\installer.iss
;
; Bundled third-party engines (Ghostscript, LibreOffice) are picked up from
; ..\vendor and installed alongside the app. See vendor\README.md.

#define AppName "MICO360 Doc Toolkit"
#define AppVersion "7.7.0"
#define AppPublisher "MICO360"
#define AppExeName "MICO360DocToolkit.exe"

[Setup]
AppId={{8E5C2A41-9F3B-4D8E-AB12-CD34EF567890}}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\MICO360\Doc Toolkit
DefaultGroupName=MICO360 Doc Toolkit
DisableProgramGroupPage=yes
OutputDir=..\dist\installer
OutputBaseFilename=MICO360-DocToolkit-Setup-{#AppVersion}
SetupIconFile=..\mico360\resources\app.ico
UninstallDisplayIcon={app}\{#AppExeName}
; Ask Explorer to refresh its icon cache when setup finishes, so shortcuts and a
; pinned taskbar button show the new icon instead of a cached old one.
ChangesAssociations=yes
; The payload is large (~1.7 GB — it bundles the LibreOffice engine). ISCC's
; LZMA compressor is 32-bit, so a single SOLID block with a big dictionary
; exhausts its address space and crashes (islzma.dll access violation). Compress
; files independently with a capped 64 MB dictionary so the 32-bit compressor
; stays well within memory. Slightly larger output, but it builds reliably.
Compression=lzma2/max
SolidCompression=no
LZMADictionarySize=65536
LZMANumBlockThreads=1
LZMAUseSeparateProcess=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
PrivilegesRequired=admin
MinVersion=10.0
; Auto-update support: close the running app during an in-place upgrade and
; restart it afterwards (the updater launches Setup with /CLOSEAPPLICATIONS).
CloseApplications=yes
RestartApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional icons:"
; Optional, and remembered for upgrades (Inno re-uses the previous choice).
Name: "shellmenu"; Description: "Add ""MICO360 Doc Toolkit"" to the File Explorer right-click menu"; GroupDescription: "Integration:"

[InstallDelete]
; Upgrades: wipe the previous PyInstaller payload first so libraries dropped or
; renamed in this version can't linger beside the new ones and get loaded.
; Safe — user data/settings live in %LOCALAPPDATA% / %APPDATA%, never in {app}.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
; Main application (PyInstaller onedir output). This ALREADY contains the
; bundled engines under _internal\vendor\ (the spec copies vendor\ into the
; frozen app, which is where the app looks via _MEIPASS). We intentionally do
; NOT also copy ..\vendor here — that would ship LibreOffice twice and roughly
; double the installer size.
Source: "..\dist\MICO360DocToolkit\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
; Register the "MICO360 Doc Toolkit" right-click menu for supported file types
; (per-user, HKCU — no admin needed). Runs hidden and doesn't block the wizard.
; runasoriginaluser: Setup runs elevated, possibly as a DIFFERENT admin account
; (over-the-shoulder UAC); the menu must land in the logged-in user's HKCU.
; Interactive install with the task ticked: an explicit choice (--force).
; Silent auto-update: re-register, but the app skips it if the user turned the
; menu off in Settings since. Task unticked: remove it and remember that.
Filename: "{app}\{#AppExeName}"; Parameters: "--register-shell --force"; Flags: runhidden nowait runasoriginaluser; Tasks: shellmenu; Check: not WizardSilent; StatusMsg: "Adding the right-click menu…"
Filename: "{app}\{#AppExeName}"; Parameters: "--register-shell"; Flags: runhidden nowait runasoriginaluser; Tasks: shellmenu; Check: WizardSilent
Filename: "{app}\{#AppExeName}"; Parameters: "--unregister-shell --opt-out"; Flags: runhidden nowait runasoriginaluser; Tasks: not shellmenu
; Interactive install: offer to launch on the Finished page.
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent
; Silent install (the in-app auto-updater runs Setup with /SILENT): the wizard
; has no Finished page, so reopen the app ourselves, as the logged-in user.
Filename: "{app}\{#AppExeName}"; Flags: nowait runasoriginaluser; Check: WizardSilent

[UninstallRun]
; Remove the right-click menu before the app's files are deleted.
Filename: "{app}\{#AppExeName}"; Parameters: "--unregister-shell"; Flags: runhidden; RunOnceId: "UnregisterShellMenu"


