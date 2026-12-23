<#
.SYNOPSIS
  Windows automated setup for paper-translate-ja:
  1. Installs uv + isolated Python 3.11 environment (pymupdf, pillow)
  2. Installs lightweight TinyTeX + Japanese academic typesetting packages (uses C:\ProgramData\TinyTeX when APPDATA contains spaces or non-ASCII characters)
  3. Installs the AI agent skill (paper-ja)
  4. Runs `doctor --compile-check` to verify end-to-end Japanese + math PDF compilation
#>
[CmdletBinding()]
param(
    [switch]$SkipSkillInstall,
    [switch]$SkipSmokePdf,
    [ValidateSet("claude", "agents", "both")]
    [string]$SkillTarget = "claude"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

Write-Host "=== [1/4] Setting up Python environment via uv ===" -ForegroundColor Cyan
$uvPaths = @(
    (Join-Path $env:USERPROFILE ".local\bin"),
    (Join-Path $env:USERPROFILE ".cargo\bin")
)
foreach ($p in $uvPaths) {
    if ((Test-Path $p) -and ($env:PATH -notlike "*$p*")) {
        $env:PATH = "$p;$env:PATH"
    }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..."
    powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
    foreach ($p in $uvPaths) {
        if ((Test-Path $p) -and ($env:PATH -notlike "*$p*")) {
            $env:PATH = "$p;$env:PATH"
        }
    }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv installation did not put uv.exe on PATH. Restart PowerShell and re-run setup\setup.bat."
}

& uv python install 3.11
if ($LASTEXITCODE -ne 0) { throw "uv python install 3.11 failed (exit code $LASTEXITCODE)." }
& uv sync
if ($LASTEXITCODE -ne 0) { throw "uv sync failed (exit code $LASTEXITCODE)." }

Write-Host "=== [2/4] Setting up TinyTeX + Japanese academic LaTeX packages ===" -ForegroundColor Cyan
function Test-DirWritable([string]$DirPath) {
    try {
        $existed = Test-Path $DirPath
        if (-not $existed) {
            New-Item -ItemType Directory -Path $DirPath -Force | Out-Null
        }
        $probe = Join-Path $DirPath ".paper-ja-write-test-$PID"
        Set-Content -Path $probe -Value "ok" -Encoding ASCII
        Remove-Item -Force $probe
        if (-not $existed) {
            Remove-Item -Force $DirPath
        }
        return $true
    } catch {
        return $false
    }
}

$programDataDir = if ($env:ProgramData) { $env:ProgramData } else { "C:\ProgramData" }
if (-not $env:APPDATA -or ($env:APPDATA -notmatch '^[!-~]+$')) {
    $tinyTexParent = $null
    $fallbackParents = @($programDataDir)
    if ($env:LOCALAPPDATA -and ($env:LOCALAPPDATA -match '^[!-~]+$')) {
        $fallbackParents += $env:LOCALAPPDATA
    }
    $fallbackParents += "C:\"
    foreach ($candParent in $fallbackParents) {
        if (($candParent -match '^[!-~]+$') -and (Test-DirWritable (Join-Path $candParent "TinyTeX"))) {
            $tinyTexParent = $candParent
            break
        }
    }
    if (-not $tinyTexParent) {
        $tinyTexParent = "C:\"
    }
    if ($tinyTexParent -ne $programDataDir) {
        Write-Warning "Cannot write to $(Join-Path $programDataDir 'TinyTeX'); falling back to $(Join-Path $tinyTexParent 'TinyTeX')."
    }
} else {
    $tinyTexParent = $env:APPDATA
}
$tinyTexDir = Join-Path $tinyTexParent "TinyTeX"

function Find-LuaLaTeX {
    $cands = @(
        (Join-Path $tinyTexDir "bin\windows\lualatex.exe"),
        (Join-Path $tinyTexDir "bin\win32\lualatex.exe"),
        (Join-Path $env:APPDATA "TinyTeX\bin\windows\lualatex.exe"),
        (Join-Path $env:APPDATA "TinyTeX\bin\win32\lualatex.exe"),
        (Join-Path $env:LOCALAPPDATA "TinyTeX\bin\windows\lualatex.exe"),
        (Join-Path $env:LOCALAPPDATA "TinyTeX\bin\win32\lualatex.exe"),
        "C:\ProgramData\TinyTeX\bin\windows\lualatex.exe",
        "C:\TinyTeX\bin\windows\lualatex.exe"
    )
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    $cmd = Get-Command lualatex -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$lualatexBin = Find-LuaLaTeX
if (-not $lualatexBin) {
    Write-Host "Installing TinyTeX into $tinyTexDir via official installer..."
    $installerPs1 = Join-Path $env:TEMP "install-tinytex-paper-ja.ps1"
    $prevTinyTexDir = $env:TINYTEX_DIR
    $prevTinyTexInstaller = $env:TINYTEX_INSTALLER
    try {
        Invoke-WebRequest -Uri "https://tinytex.yihui.org/install-bin-windows.ps1" -OutFile $installerPs1 -UseBasicParsing
        $env:TINYTEX_DIR = $tinyTexParent
        $env:TINYTEX_INSTALLER = "TinyTeX-1"
        & powershell -NoProfile -ExecutionPolicy Bypass -File $installerPs1
        if ($LASTEXITCODE -ne 0) {
            throw "TinyTeX official installer failed (exit code $LASTEXITCODE)."
        }
    } finally {
        if ($null -ne $prevTinyTexDir) {
            $env:TINYTEX_DIR = $prevTinyTexDir
        } else {
            Remove-Item Env:TINYTEX_DIR -ErrorAction SilentlyContinue
        }
        if ($null -ne $prevTinyTexInstaller) {
            $env:TINYTEX_INSTALLER = $prevTinyTexInstaller
        } else {
            Remove-Item Env:TINYTEX_INSTALLER -ErrorAction SilentlyContinue
        }
        if (Test-Path $installerPs1) {
            Remove-Item -Force $installerPs1 -ErrorAction SilentlyContinue
        }
    }
    $lualatexBin = Find-LuaLaTeX
}

if (-not $lualatexBin) {
    throw "lualatex.exe was not found after installing TinyTeX."
}

$texBinDir = Split-Path -Parent $lualatexBin
if ($env:PATH -notlike "*$texBinDir*") {
    $env:PATH = "$texBinDir;$env:PATH"
}
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $userPath) { $userPath = "" }
if ($userPath -notlike "*$texBinDir*") {
    $newUserPath = if ($userPath) { "$texBinDir;$userPath" } else { $texBinDir }
    [Environment]::SetEnvironmentVariable("Path", $newUserPath, "User")
}

$tlmgr = Join-Path $texBinDir "tlmgr.bat"
if (-not (Test-Path $tlmgr)) {
    $tlmgrCmd = Get-Command tlmgr -ErrorAction SilentlyContinue
    if ($tlmgrCmd) { $tlmgr = $tlmgrCmd.Source }
}

if ($tlmgr -and (Test-Path $tlmgr)) {
    Write-Host "Installing required Japanese academic LaTeX packages via tlmgr..."
    $pkgs = @(
        "luatexja", "jlreq", "haranoaji", "haranoaji-extra", "unicode-math",
        "tex-gyre", "tex-gyre-math", "mathtools", "amsmath", "amscls", "amsfonts",
        "booktabs", "tools", "multirow", "adjustbox", "collectbox", "graphics",
        "float", "caption", "enumitem", "xcolor", "hyperref", "pgf", "pgfplots",
        "lualibs", "luaotfload", "ctablestack", "everyhook", "svn-prov", "xkeyval",
        "etoolbox", "oberdiek", "infwarerr", "kvoptions", "ltxcmds"
    )
    & $tlmgr install @pkgs
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "tlmgr install exited with $LASTEXITCODE (some packages may already be bundled); continuing to verification..."
    }
}

Write-Host "=== [3/4] Installing AI agent skill (paper-ja) ===" -ForegroundColor Cyan
if (-not $SkipSkillInstall) {
    & uv run python setup\install_skill.py --target $SkillTarget --clean
    if ($LASTEXITCODE -ne 0) { throw "install_skill.py failed (exit code $LASTEXITCODE)." }
}

Write-Host "=== [4/4] Running environment verification (doctor) ===" -ForegroundColor Cyan
if (-not $SkipSkillInstall) {
    $skillRel = if ($SkillTarget -eq "agents") {
        ".agents\skills\paper-ja\scripts\paper_ja.py"
    } else {
        ".claude\skills\paper-ja\scripts\paper_ja.py"
    }
    $doctorScript = Join-Path $env:USERPROFILE $skillRel
} else {
    $doctorScript = Join-Path $RepoRoot "scripts\paper_ja.py"
}

$doctorArgs = @("run", "--script", $doctorScript, "doctor", "--json")
if (-not $SkipSmokePdf) {
    $doctorArgs += "--compile-check"
}

Push-Location $env:TEMP
try {
    $doctorJson = (& uv @doctorArgs | Out-String)
    $doctorExit = $LASTEXITCODE
} finally {
    Pop-Location
}

if (-not $doctorJson.Trim()) {
    throw "doctor produced no output (exit code $doctorExit)."
}
$report = $doctorJson | ConvertFrom-Json

if (-not $report.python.ok) {
    throw "Python check failed: $($report.python | ConvertTo-Json -Compress)"
}
if (-not $report.tex.ok) {
    throw "TeX check failed: $($report.tex | ConvertTo-Json -Compress)"
}
if ((-not $SkipSmokePdf) -and (-not $report.compile_check.ok)) {
    throw "LuaLaTeX compile check failed: $($report.compile_check.detail)"
}

Write-Host "[OK] Python   $($report.python.version) / pymupdf $($report.python.pymupdf) / pillow $($report.python.pillow)" -ForegroundColor Green
Write-Host "[OK] TeX      $($report.tex.tools.lualatex)" -ForegroundColor Green
if (-not $SkipSmokePdf) {
    Write-Host "[OK] Compile  $($report.compile_check.detail)" -ForegroundColor Green
}

if ((-not $report.translation.api_key_set) -and (-not $report.translation.local_ok)) {
    Write-Warning "PLAMO_API_KEY is not set yet (and no local GGUF model was found)."
    Write-Host "Register PLAMO_API_KEY in Windows User Environment Variables, then re-run:" -ForegroundColor Yellow
    Write-Host "  uv run --script `"$doctorScript`" doctor" -ForegroundColor Yellow
} else {
    Write-Host "`nSetup complete! You can now translate papers with your AI agent or paper_ja.py." -ForegroundColor Green
}
Write-Host "開いている Claude Code やターミナルがある場合は PATH 反映のため一度再起動してください。" -ForegroundColor Cyan
