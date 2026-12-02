param(
    [Parameter(Mandatory=$true)][string]$Version,
    [Parameter(Mandatory=$true)][ValidateSet('production','development','stable')][string]$Channel,
    [int]$BuildRevision = 1,
    [string]$PythonPath = '',
    [switch]$SkipArchive
)


function Get-CriticalReleasePaths {
    param([Parameter(Mandatory=$true)][string]$ReleaseDir)
    $required = @(
        "QCSCKP.exe", "VERSION.txt", "bin\package-layout.json", "bin\python312.dll", "bin\release.json",
        "bin\DEFAULT-CONFIG.json", "bin\apply_channel_update.ps1",
        "bin\_ssl.pyd", "bin\libssl-3.dll", "bin\libcrypto-3.dll", "bin\certifi\cacert.pem",
        "bin\static\index.html", "bin\static\license.html",
        "bin\pythonnet\runtime\Python.Runtime.dll",
        "bin\clr_loader\ffi\dlls\amd64\ClrLoader.dll",
        "bin\webview\lib\Microsoft.Web.WebView2.Core.dll",
        "bin\webview\lib\Microsoft.Web.WebView2.WinForms.dll",
        "bin\webview\lib\WebBrowserInterop.x64.dll",
        "bin\webview\lib\runtimes\win-x64\native\WebView2Loader.dll",
        "runtime\MicrosoftEdgeWebview2Setup.exe",
        "QCSCKP-License-Repair.cmd"
    )
    foreach ($relative in $required) {
        if (-not (Test-Path -LiteralPath (Join-Path $ReleaseDir $relative) -PathType Leaf)) {
            throw "Critical release file is missing: $relative"
        }
    }
    # Some PyInstaller hooks also place copies in bin's root. Verify every
    # actual load candidate, including optional Wpf from dependency upgrades.
    $runtimeNames = @("Python.Runtime.dll", "ClrLoader.dll", "Microsoft.Web.WebView2.Core.dll",
        "Microsoft.Web.WebView2.WinForms.dll", "Microsoft.Web.WebView2.Wpf.dll",
        "WebBrowserInterop.x64.dll", "WebView2Loader.dll")
    $root = [IO.Path]::GetFullPath($ReleaseDir).TrimEnd('\') + '\'
    $additional = @(Get-ChildItem -LiteralPath (Join-Path $ReleaseDir "bin") -Recurse -File |
        Where-Object { $_.Name -in $runtimeNames } |
        ForEach-Object {
            $resolved = [IO.Path]::GetFullPath($_.FullName)
            if (-not $resolved.StartsWith($root, [StringComparison]::OrdinalIgnoreCase)) {
                throw "Unexpected dependency path outside release."
            }
            $resolved.Substring($root.Length)
        })
    return @(($required + $additional) | Sort-Object -Unique)
}

function Get-ReleaseSha256 {
    param([Parameter(Mandatory=$true)][string]$Path)
    $stream = [IO.File]::OpenRead($Path)
    $algorithm = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    }
    finally {
        $algorithm.Dispose()
        $stream.Dispose()
    }
}

function Get-CriticalReleaseHashes {
    param([Parameter(Mandatory=$true)][string]$ReleaseDir)
    foreach ($relative in (Get-CriticalReleasePaths -ReleaseDir $ReleaseDir)) {
        $absolute = Join-Path $ReleaseDir $relative
        [ordered]@{
            path = ($relative -replace "\\", "/")
            size = (Get-Item -LiteralPath $absolute).Length
            sha256 = Get-ReleaseSha256 -Path $absolute
        }
    }
}

$ErrorActionPreference = "Stop"

if ($env:OS -ne "Windows_NT") {
    throw "The Windows release must be built on Windows."
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = (Resolve-Path -LiteralPath (Join-Path $scriptDir "..\..")).Path
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"
if ($PythonPath) { $python = (Resolve-Path -LiteralPath $PythonPath).Path }
$pyinstaller = Join-Path (Split-Path -Parent $python) "pyinstaller.exe"
$entry = Join-Path $projectRoot "startup_bootstrap.py"
$icon = Join-Path $projectRoot "logo.ico"
$staticDir = Join-Path $projectRoot "static"
$contactConfig = Join-Path $projectRoot "services\contact_config.py"
$contactHttp = Join-Path $projectRoot "services\contact_http.py"
$contactFallback = Join-Path $staticDir "images\contact-author-fallback.svg"
$licenseClient = Join-Path $projectRoot "services\license_client.py"
$deviceIdentity = Join-Path $projectRoot "services\device_identity.py"
$licenseStorage = Join-Path $projectRoot "services\license_storage.py"
$licenseManager = Join-Path $projectRoot "services\license_manager.py"
$licensePage = Join-Path $staticDir "license.html"
$licenseManagementPage = Join-Path $staticDir "license_management.html"
$usageFile = Join-Path $scriptDir "README-Windows.txt"
$diagnosticLauncher = Join-Path $scriptDir "QCSCKP-Startup-Diagnostics.cmd"
$licenseRepairLauncher = Join-Path $scriptDir "QCSCKP-License-Repair.cmd"
$unpackScript = Join-Path $scriptDir 'QCSCKP-Unpack.ps1'
$unpackLauncher = Join-Path $scriptDir 'QCSCKP-Unpack.cmd'
$privacyVerifier = Join-Path $scriptDir "verify_release_privacy.py"
$runtimeArchiveVerifier = Join-Path $scriptDir "verify_runtime_archive.py"
$layoutVerifier = Join-Path $scriptDir 'verify_release_layout.py'
$hooksDir = Join-Path $scriptDir 'hooks'
$runtimeManifestSource = Join-Path $projectRoot "services\runtime_supervisor.py"

foreach ($required in @($python, $pyinstaller, $entry, $icon, $staticDir, $contactConfig, $contactHttp, $contactFallback, $licenseClient, $deviceIdentity, $licenseStorage, $licenseManager, $licensePage, $licenseManagementPage, $usageFile, $diagnosticLauncher, $licenseRepairLauncher, $unpackScript, $unpackLauncher, $privacyVerifier, $runtimeArchiveVerifier, $layoutVerifier, $hooksDir, $runtimeManifestSource)) {
    if (-not (Test-Path -LiteralPath $required)) {
        throw "Required build input does not exist: $required"
    }
}
& $python -B -c "import os,struct,sys; sys.exit(0 if os.name=='nt' and struct.calcsize('P')==8 and sys.version_info[:2]==(3,12) else 'This release requires Windows x64 Python 3.12.')"
if ($LASTEXITCODE -ne 0) { throw 'Unsupported Python build runtime.' }

if ($Version -notmatch '^\d+\.\d+\.\d+$' -or $BuildRevision -lt 1) { throw 'Invalid release identity' }
$outputRoot = Join-Path $projectRoot "output\windows\v$Version\$Channel\r$BuildRevision"
$distRoot = Join-Path $outputRoot "dist"
$workRoot = Join-Path $outputRoot "build"
$specRoot = Join-Path $outputRoot "spec"

$safeOutputParent = [System.IO.Path]::GetFullPath((Join-Path $projectRoot "output\windows"))
$resolvedOutput = [System.IO.Path]::GetFullPath($outputRoot)
if (-not $resolvedOutput.StartsWith($safeOutputParent + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to clean an unexpected path: $resolvedOutput"
}
if (Test-Path -LiteralPath $outputRoot) {
    throw "Release build path already exists; refusing overwrite: $outputRoot"
}
New-Item -ItemType Directory -Path $distRoot, $workRoot, $specRoot -Force | Out-Null
$sourceCommit = (& git -C $projectRoot rev-parse HEAD).Trim()
$metadataPath = Join-Path $outputRoot 'release.json'
$releaseIdentity = [ordered]@{app_name='QCSCKP';version=$Version;channel=$Channel;build_revision=$BuildRevision;source_commit=$sourceCommit;business_baseline='0.1.65'}
[IO.File]::WriteAllText($metadataPath, ($releaseIdentity | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
$updateHelper = Join-Path $scriptDir 'apply_channel_update.ps1'
$defaultConfigPath = Join-Path $outputRoot 'DEFAULT-CONFIG.json'
# Generate only public defaults from the exact requested release identity.
# Importing this standard-library policy never initializes services or a DB.
Push-Location $projectRoot
try {
    & $python -B -c "import json,sys; from pathlib import Path; from release_configuration import public_default_configuration; identity=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8-sig')); Path(sys.argv[2]).write_text(json.dumps(public_default_configuration(identity),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')" $metadataPath $defaultConfigPath
    if ($LASTEXITCODE -ne 0) { throw 'Public default configuration generation failed.' }
    $dependencyVersionsJson = & $python -B -c "import importlib.metadata as m,json; print(json.dumps({p:m.version(p) for p in ['pythonnet','clr-loader','pywebview','pyinstaller','pyinstaller-hooks-contrib']}))"
    if ($LASTEXITCODE -ne 0) { throw 'Runtime dependency version discovery failed.' }
    $dependencyVersions = $dependencyVersionsJson | ConvertFrom-Json
}
finally { Pop-Location }

$appName = "QCSCKP"
$pyinstallerArgs = @(
    "--noconfirm",
    "--clean",
    "--windowed",
    "--onedir",
    "--contents-directory", "bin",
    "--additional-hooks-dir", $hooksDir,
    "--name", $appName,
    "--icon", $icon,
    "--add-data", "$staticDir;static",
    "--add-data", "$metadataPath;.",
    "--add-data", "$defaultConfigPath;.",
    "--add-data", "$updateHelper;.",
    "--collect-all", "playwright",
    "--collect-all", "webview",
    "--collect-binaries", "pythonnet",
    "--collect-binaries", "clr_loader",
    "--hidden-import", "clr",
    "--hidden-import", "pythonnet",
    "--hidden-import", "clr_loader",
    "--collect-all", "pystray",
    "--collect-all", "PIL",
    "--collect-data", "certifi",
    "--hidden-import", "webview.platforms.edgechromium",
    "--hidden-import", "services.contact_config",
    "--hidden-import", "services.contact_http",
    "--hidden-import", "services.license_client",
    "--hidden-import", "services.device_identity",
    "--hidden-import", "services.license_storage",
    "--hidden-import", "services.license_manager",
    "--hidden-import", "services.failure_report",
    "--hidden-import", "services.update_manifest",
    "--hidden-import", "services.update_service_win",
    "--distpath", $distRoot,
    "--workpath", $workRoot,
    "--specpath", $specRoot,
    $entry
)

Push-Location $projectRoot
try {
    # Clean only the build child environment; do not set sys.frozen or mutate
    # this PowerShell process's developer settings.
    & $python -B -c "import sys; from release_configuration import enforce_packaged_configuration; enforce_packaged_configuration(for_build=True); import PyInstaller.__main__; PyInstaller.__main__.run(sys.argv[1:])" @pyinstallerArgs
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}

$builtDir = Join-Path $distRoot $appName
$releaseName = "$appName-r$BuildRevision"
$archiveName = "$appName-v$Version-$Channel-r$BuildRevision-Windows-x64"
$releaseDir = Join-Path $distRoot $releaseName
if (-not (Test-Path -LiteralPath $builtDir)) {
    throw "PyInstaller output directory was not found: $builtDir"
}
if (Test-Path -LiteralPath $releaseDir) {
    throw "Release directory already exists: $releaseDir"
}
foreach ($movingPath in @($builtDir, $releaseDir)) {
    $resolvedMove = [IO.Path]::GetFullPath($movingPath)
    if (-not $resolvedMove.StartsWith([IO.Path]::GetFullPath($distRoot).TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Refusing to move a path outside the checked distribution directory.'
    }
}
Move-Item -LiteralPath $builtDir -Destination $releaseDir
# Validate the FINAL EXE's embedded PYZ, not the source tree or build TOC.
# This reads every registry module without importing config or starting workers.
# Run before runtime downloads and before either SkipArchive success or ZIP.
& $python -B $runtimeArchiveVerifier (Join-Path $releaseDir "$appName.exe") --manifest $runtimeManifestSource
if ($LASTEXITCODE -ne 0) {
    throw "Runtime archive verification failed; this build cannot be released."
}
Copy-Item -LiteralPath $usageFile -Destination (Join-Path $releaseDir "README-Windows.txt") -Force
Copy-Item -LiteralPath $diagnosticLauncher -Destination (Join-Path $releaseDir "QCSCKP-Startup-Diagnostics.cmd") -Force
Copy-Item -LiteralPath $licenseRepairLauncher -Destination (Join-Path $releaseDir "QCSCKP-License-Repair.cmd") -Force
foreach ($unpackFile in @($unpackScript,$unpackLauncher)) {
    if ($unpackFile -eq $unpackLauncher) {
        $template = [IO.File]::ReadAllText($unpackLauncher)
        $payload = [IO.File]::ReadAllText($unpackScript)
        $standaloneLauncher = $template.Replace('@@POWERSHELL_PAYLOAD@@',$payload)
        foreach ($destinationRoot in @($releaseDir,$outputRoot)) {
            [IO.File]::WriteAllText((Join-Path $destinationRoot 'QCSCKP-Unpack.cmd'),$standaloneLauncher,[Text.UTF8Encoding]::new($false))
        }
    } else {
        Copy-Item -LiteralPath $unpackFile -Destination $releaseDir
        Copy-Item -LiteralPath $unpackFile -Destination $outputRoot
    }
}

foreach ($writableDir in @("data", "logs", "temp")) {
    New-Item -ItemType Directory -Path (Join-Path $releaseDir $writableDir) -Force | Out-Null
}

$repoRoot = Split-Path -Parent $projectRoot
$commit = (& git -C $repoRoot rev-parse --short HEAD 2>$null)
$branch = (& git -C $repoRoot branch --show-current 2>$null)
$versionInfo = @(
    "Application version: $Version",
    "Channel: $Channel",
    "Build revision: $BuildRevision",
    "Git branch: $branch",
    "Git commit: $commit",
    "Build time: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')",
    "Target: Windows x64"
)
Set-Content -LiteralPath (Join-Path $releaseDir "VERSION.txt") -Value $versionInfo -Encoding UTF8

# Ship Microsoft's small Evergreen bootstrapper. The application asks for user
# confirmation and runs it only when WebView2 is genuinely absent. Never accept
# an unsigned or non-Microsoft binary in a public release.
$runtimeDir = Join-Path $releaseDir "runtime"
New-Item -ItemType Directory -Path $runtimeDir -Force | Out-Null
$webViewBootstrapper = Join-Path $runtimeDir "MicrosoftEdgeWebview2Setup.exe"
Invoke-WebRequest -Uri "https://go.microsoft.com/fwlink/p/?LinkId=2124703" -OutFile $webViewBootstrapper -UseBasicParsing
$webViewSignature = Get-AuthenticodeSignature -FilePath $webViewBootstrapper
if ($webViewSignature.Status -ne "Valid" -or -not $webViewSignature.SignerCertificate -or $webViewSignature.SignerCertificate.Subject -notmatch "Microsoft Corporation") {
    throw "The downloaded WebView2 bootstrapper is not validly signed by Microsoft Corporation."
}

# A public package must start with a completely blank local runtime. In
# particular, never ship another Windows user's DPAPI ciphertext: it cannot be
# decrypted on the recipient's computer and would make API setup appear broken.
# Sanitize the fully staged release before zipping. Local Feishu profiles and
# bindings, DPAPI blobs, tokens, cookies, databases, logs, and history are
# removed automatically. The command then verifies that none remain.
& $python $privacyVerifier --sanitize $releaseDir
if ($LASTEXITCODE -ne 0) {
    throw "Release privacy cleanup or verification failed with exit code $LASTEXITCODE"
}

& $python -B $layoutVerifier $releaseDir --report (Join-Path $releaseDir 'bin\package-layout.json')
if ($LASTEXITCODE -ne 0) { throw 'Release layout verification failed.' }

$criticalFiles = @(Get-CriticalReleaseHashes -ReleaseDir $releaseDir)
$packageManifest = [ordered]@{
    app_name = "QCSCKP"
    version = $Version
    channel = $Channel
    build_revision = $BuildRevision
    source_commit = $sourceCommit
    runtime_dependencies = $dependencyVersions
    software_contract_sha256 = (Get-Content -LiteralPath $defaultConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json).software_contract_sha256
    critical_files = @($criticalFiles)
}
[IO.File]::WriteAllText(
    (Join-Path $releaseDir "PACKAGE-MANIFEST.json"),
    ($packageManifest | ConvertTo-Json -Depth 5),
    [Text.UTF8Encoding]::new($false)
)

$exePath = Join-Path $releaseDir "$appName.exe"
if (-not (Test-Path -LiteralPath $exePath)) {
    throw "The built executable was not found: $exePath"
}

# Execute the actual frozen importer and retained driver, without activation,
# real authorization, daily Chrome profiles or the user's data directory.
$probeReport = Join-Path $outputRoot 'PACKAGED-RUNTIME-PROBE.json'
$probeProcess = Start-Process -FilePath $exePath -WorkingDirectory $releaseDir -WindowStyle Hidden -PassThru -ArgumentList @('--verify-package-runtime',('"{0}"' -f $probeReport))
if (!$probeProcess.WaitForExit(90000)) {
    Stop-Process -Id $probeProcess.Id -Force -ErrorAction SilentlyContinue
    throw 'Packaged runtime probe timed out.'
}
if ($probeProcess.ExitCode -ne 0 -or !(Test-Path -LiteralPath $probeReport) -or
    !(Get-Content -LiteralPath $probeReport -Raw -Encoding UTF8 | ConvertFrom-Json).success) {
    throw 'Packaged runtime SDK or Chrome verification failed.'
}

if ($SkipArchive) {
    Write-Output "RELEASE_DIR=$releaseDir"
    Write-Output "EXE_PATH=$exePath"
    Write-Output "ARCHIVE_SKIPPED=true"
    return
}

$zipPath = Join-Path $outputRoot "$archiveName.zip"
Push-Location $distRoot
try {
    & tar.exe -a -c -f $zipPath $releaseName
    if ($LASTEXITCODE -ne 0) {
        throw "ZIP creation failed with exit code $LASTEXITCODE"
    }
}
finally {
    Pop-Location
}
$zipHash = Get-ReleaseSha256 -Path $zipPath
$checksumPath = "$zipPath.sha256.txt"
Set-Content -LiteralPath $checksumPath -Value "$zipHash  $([System.IO.Path]::GetFileName($zipPath))" -Encoding ASCII

Write-Output "RELEASE_DIR=$releaseDir"
Write-Output "EXE_PATH=$exePath"
Write-Output "ZIP_PATH=$zipPath"
Write-Output "ZIP_SHA256=$zipHash"
Write-Output "CHECKSUM_PATH=$checksumPath"
