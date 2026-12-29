# Builds dist\KaraokeSetup.exe with Inno Setup.
#   powershell -ExecutionPolicy Bypass -File build.ps1 -Version 1.0.1 -Repo owner/name
param(
    [Parameter(Mandatory)][ValidatePattern('^\d+\.\d+\.\d+$')][string]$Version,
    [ValidatePattern('^$|^[\w.-]+/[\w.-]+$')][string]$Repo = '',  # remembered in repo.txt
    [string]$UpdateApi = '',  # tests only: a stand-in for https://api.github.com
    [string]$Out = ''  # default: the dist folder beside this script
)
$ErrorActionPreference = 'Stop'
if (-not $Out) { $Out = "$PSScriptRoot\dist" }
$iscc = "$env:USERPROFILE\.innosetup\ISCC.exe"
if (-not (Test-Path $iscc)) { throw "Inno Setup not found at $iscc (get it from https://jrsoftware.org/isdl.php)" }
$remembered = "$PSScriptRoot\repo.txt"
if (-not $Repo -and (Test-Path $remembered)) { $Repo = (Get-Content $remembered -Raw).Trim() }
elseif ($Repo -and -not $UpdateApi) { Set-Content $remembered $Repo -Encoding ascii }

$app = Join-Path ([IO.Path]::GetTempPath()) ('karaoke-build-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force $app, $Out | Out-Null
try {
    foreach ($f in 'server.py', 'library.py', 'lyrics.py', 'updater.py', 'desktop.py', 'requirements.txt', 'karaoke.ico') {
        Copy-Item "$PSScriptRoot\$f" $app
    }
    Copy-Item "$PSScriptRoot\web" $app -Recurse
    $info = [ordered]@{ version = $Version; repo = $Repo }
    if ($UpdateApi) { $info.updateApi = $UpdateApi }
    $info | ConvertTo-Json | Set-Content "$app\app.json" -Encoding ascii

    & $iscc /Qp "/DAppVersion=$Version" "/DPayload=$app" "/DOutDir=$Out" "$PSScriptRoot\installer\Karaoke.iss"
    if ($LASTEXITCODE -ne 0) { throw 'building the installer failed' }
    $file = Get-Item "$Out\KaraokeSetup.exe"
    "Built $($file.FullName)  version $Version  repo '$Repo'  $([math]::Round($file.Length/1MB,1)) MB"
}
finally { Remove-Item $app -Recurse -Force }
