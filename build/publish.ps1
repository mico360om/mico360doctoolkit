<#
    Publish the current version as a GitHub Release, using artifacts that are
    ALREADY built under dist\ (does NOT rebuild). Run build\build.ps1 first if
    the installer doesn't exist yet.

    Usage (from the project root):
        powershell -ExecutionPolicy Bypass -File build\publish.ps1

    It authenticates the GitHub CLI in your browser if needed, then creates the
    release tagged vX.Y.Z and uploads the Setup .exe, its .sha256 sidecar, the
    stable MICO360-DocToolkit-Setup-Latest.exe + its .sha256 (used by the README
    direct-download link and the updater's API-free fallback), and the portable
    one-file .exe.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot

# Run a native command quietly and return its exit code. Under
# $ErrorActionPreference = "Stop", Windows PowerShell 5.1 turns REDIRECTED
# native stderr (e.g. gh's "not logged in" / "release not found") into a
# terminating error, so the preference is relaxed to Continue for this call
# only and always restored.
function Invoke-NativeQuiet {
    param([Parameter(Mandatory = $true)][string]$Exe, [string[]]$ArgList = @())
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Exe @ArgList *> $null
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
}
Set-Location $Root

# Portable gh installed earlier; fall back to gh on PATH.
$Gh = Join-Path $env:LOCALAPPDATA "gh-cli\bin\gh.exe"
if (-not (Test-Path $Gh)) {
    $cmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($cmd) { $Gh = $cmd.Source } else { throw "gh.exe not found. Install GitHub CLI." }
}

# Version from mico360/__init__.py
$verLine = Select-String -Path (Join-Path $Root "mico360\__init__.py") -Pattern '__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $verLine) { throw "Could not find __version__ in mico360\__init__.py" }
$Version = $verLine.Matches[0].Groups[1].Value
$Tag = "v$Version"

$Installer = Join-Path $Root "dist\installer\MICO360-DocToolkit-Setup-$Version.exe"
$Sidecar   = "$Installer.sha256"
$Onefile   = Join-Path $Root "dist\onefile\MICO360DocToolkit.exe"
$Notes     = Join-Path $Root "build\RELEASE_NOTES.md"
if (-not (Test-Path $Installer)) { throw "Installer not found: $Installer. Run build\build.ps1 first." }
$Hash = (Get-FileHash -Algorithm SHA256 $Installer).Hash.ToLower()
# Always (re)write the sidecar from the installer on disk so it can't be stale.
"$Hash  $(Split-Path -Leaf $Installer)" | Out-File -FilePath $Sidecar -Encoding ascii -NoNewline

# Stable, version-less copy (+ sidecar), re-derived from THIS version's installer.
$LatestName    = "MICO360-DocToolkit-Setup-Latest.exe"
$Latest        = Join-Path (Split-Path -Parent $Installer) $LatestName
$LatestSidecar = "$Latest.sha256"
Copy-Item -LiteralPath $Installer -Destination $Latest -Force
$LatestHash = (Get-FileHash -Algorithm SHA256 $Latest).Hash.ToLower()
if ($LatestHash -ne $Hash) { throw "Setup-Latest.exe does not match the $Version installer" }
"$LatestHash  $LatestName" | Out-File -FilePath $LatestSidecar -Encoding ascii -NoNewline

# Authenticate if needed (opens your browser).
if ((Invoke-NativeQuiet -Exe $Gh -ArgList @("auth", "status")) -ne 0) {
    Write-Host "Authenticating GitHub CLI (a browser window will open)..." -ForegroundColor Cyan
    & $Gh auth login --hostname github.com --git-protocol https --web
    if ($LASTEXITCODE -ne 0) { throw "gh auth login failed/cancelled." }
}

$assets = @($Installer, $Sidecar, $Latest, $LatestSidecar)
if (Test-Path $Onefile) { $assets += $Onefile }

# "release not found" arrives on stderr - see Invoke-NativeQuiet.
$releaseExists = ((Invoke-NativeQuiet -Exe $Gh -ArgList @("release", "view", $Tag)) -eq 0)
if (-not $releaseExists) {
    Write-Host "Creating release $Tag..." -ForegroundColor Cyan
    $notesArg = if (Test-Path $Notes) { @("--notes-file", $Notes) } else { @("--generate-notes") }
    & $Gh release create $Tag @assets --title $Tag @notesArg
} else {
    Write-Host "Release $Tag exists; uploading/replacing assets..." -ForegroundColor Yellow
    & $Gh release upload $Tag @assets --clobber
}
if ($LASTEXITCODE -ne 0) { throw "gh release failed (exit $LASTEXITCODE)" }

Write-Host "Published ${Tag}:" -ForegroundColor Green
& $Gh release view $Tag --web
