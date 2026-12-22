# Build the Windows package (TODO 74, Decision 40) into desktop\target\:
#   powershell -ExecutionPolicy Bypass -File desktop\windows\build.ps1
# Result: AnimeHub-windows-x64.zip, one AnimeHub\ folder with
#   AnimeHub.exe   the desktop wrapper (window + hub)
#   python\        Python's official embeddable build - users install no Python.
#                  Add nothing here: up to build 606 / v0.6 the app's updater
#                  takes any change in python\ for a new Python and refuses
#                  to install (Decision 129)
#   app\           hub.py, animehub\, web\, mpv\, LICENSE
#   app\bundled\   Python's license (LICENSE-python.txt, the PSF license) and
#                  Mozilla's CA roots (cacert.pem, LICENSE-certifi.txt, MPL-2.0)
#   README.txt     what to install next to it (mpv, Git for Windows, ani-cli)
#   Add to Start menu.cmd   puts a Start-menu shortcut to AnimeHub.exe
# Needs cargo (Rust; the GNU toolchain also wants binutils' windres for the
# icon). The Python zip is downloaded once into desktop\target\tools\ and
# checked against the hash pinned here.
$ErrorActionPreference = "Stop"
$PyVersion = "3.12.10"
$PySha256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"  # python.org's MD5 cross-checked 2026-10-25
$CertifiVersion = "2026.11.20"
$CertifiUrl = "https://files.pythonhosted.org/packages/6d/39/5eec3296860b94ac20bb8ed807725b88f6adfab3f343df592afd975f5f86/certifi-$CertifiVersion-py3-none-any.whl"
$CertifiSha256 = "7422df25243767b9877031a2248cb14d09ddac9beee846f4cef3d5c9191d488f"

$Repo = (Resolve-Path "$PSScriptRoot\..\..").Path
$Out = Join-Path $Repo "desktop\target"
$Stage = Join-Path $Out "windows\AnimeHub"
$Zip = Join-Path $Out "AnimeHub-windows-x64.zip"

Push-Location (Join-Path $Repo "desktop")
try { cargo build --release; if ($LASTEXITCODE) { throw "cargo build failed" } } finally { Pop-Location }

$Tools = Join-Path $Out "tools"
$PyZip = Join-Path $Tools "python-$PyVersion-embed-amd64.zip"
if (-not (Test-Path $PyZip)) {
    New-Item -ItemType Directory -Force $Tools | Out-Null
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip" -OutFile "$PyZip.part" -UseBasicParsing
    Move-Item "$PyZip.part" $PyZip
}
if ((Get-FileHash $PyZip -Algorithm SHA256).Hash -ne $PySha256) {
    Remove-Item $PyZip
    throw "$PyZip does not match the pinned SHA-256 - removed, run again"
}

$CertifiWhl = Join-Path $Tools "certifi-$CertifiVersion-py3-none-any.whl"
if (-not (Test-Path $CertifiWhl)) {
    New-Item -ItemType Directory -Force $Tools | Out-Null
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest $CertifiUrl -OutFile "$CertifiWhl.part" -UseBasicParsing
    Move-Item "$CertifiWhl.part" $CertifiWhl
}
if ((Get-FileHash $CertifiWhl -Algorithm SHA256).Hash -ne $CertifiSha256) {
    Remove-Item $CertifiWhl
    throw "$CertifiWhl does not match the pinned SHA-256 - removed, run again"
}

if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force "$Stage\app\bundled" | Out-Null
Copy-Item (Join-Path $Out "release\anime-hub-desktop.exe") "$Stage\AnimeHub.exe"
Expand-Archive $PyZip "$Stage\python"
# The embeddable Python takes sys.path from its ._pth file only (not the
# script's folder): add the app folder, relative to python\.
$Pth = Get-ChildItem "$Stage\python\python*._pth" | Select-Object -First 1
Add-Content $Pth.FullName "../app" -Encoding Ascii
# The PSF license travels with the package (the Android build ships the same file).
Copy-Item (Join-Path $Repo "android\licenses\LICENSE-python.txt") "$Stage\app\bundled\LICENSE-python.txt"
# Clean Windows installs keep ~15 cached root CAs and rely on CryptoAPI's lazy
# fetch, which Python's OpenSSL never triggers: bundle Mozilla's CA roots
# with the app so HTTPS works out of the box on a fresh PC (TODO 326).
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem
$Whl = [IO.Compression.ZipFile]::OpenRead($CertifiWhl)
try {
    $CaEntry = $Whl.GetEntry("certifi/cacert.pem")
    $LicEntry = $Whl.Entries | Where-Object { $_.FullName -like "certifi-*.dist-info/*/LICENSE" -or $_.FullName -like "certifi-*.dist-info/LICENSE" } | Select-Object -First 1
    if (-not $CaEntry -or -not $LicEntry) { throw "certifi wheel missing cacert.pem or LICENSE" }
    [IO.Compression.ZipFileExtensions]::ExtractToFile($CaEntry, "$Stage\app\bundled\cacert.pem", $true)
    [IO.Compression.ZipFileExtensions]::ExtractToFile($LicEntry, "$Stage\app\bundled\LICENSE-certifi.txt", $true)
} finally { $Whl.Dispose() }
foreach ($item in "hub.py", "animehub", "web", "mpv", "LICENSE") {
    Copy-Item -Recurse (Join-Path $Repo $item) "$Stage\app\"
}
Get-ChildItem "$Stage\app" -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force
Copy-Item (Join-Path $PSScriptRoot "README.txt") "$Stage\README.txt"
# Set-Content writes CRLF lines, which cmd.exe wants (the source may be LF).
Get-Content (Join-Path $PSScriptRoot "start-menu.cmd") | Set-Content "$Stage\Add to Start menu.cmd" -Encoding Ascii

if (Test-Path $Zip) { Remove-Item $Zip }
# Entry by entry, named with "/": Windows PowerShell 5.1's CreateFromDirectory
# writes "\" separators, which unzippers outside Windows warn about.
$Base = Split-Path $Stage -Parent
$Archive = [IO.Compression.ZipFile]::Open($Zip, [IO.Compression.ZipArchiveMode]::Create)
try {
    Get-ChildItem $Stage -Recurse -File | ForEach-Object {
        $Name = $_.FullName.Substring($Base.Length).TrimStart("\", "/").Replace("\", "/")
        [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($Archive, $_.FullName, $Name, [IO.Compression.CompressionLevel]::Optimal)
    }
} finally { $Archive.Dispose() }
"Built: $Zip ({0:N1} MB)" -f ((Get-Item $Zip).Length / 1MB)
