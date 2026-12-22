<#
.SYNOPSIS
  Windows automated setup for paper-translate-ja:
  1. Installs uv + isolated Python 3.11 environment (pymupdf, pillow, pylatexenc)
  2. Installs lightweight TinyTeX + Japanese academic typesetting packages (jlreq, luatexja, haranoaji, unicode-math)
  3. Installs the Claude Code skill (~/.claude/skills/paper-translate-ja)
  4. Runs `doctor --smoke-pdf` to verify end-to-end Japanese + math PDF compilation
#>
[CmdletBinding()]
param(
    [switch]$SkipSkillInstall,
    [switch]$SkipSmokePdf
)

$ErrorActionPreference = "Stop"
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
& uv sync

Write-Host "=== [2/4] Setting up TinyTeX + Japanese academic LaTeX packages ===" -ForegroundColor Cyan
$tinyTexDir = Join-Path $env:APPDATA "TinyTeX"
$lualatexBin = $null

function Find-LuaLaTeX {
    $cands = @(
        (Join-Path $tinyTexDir "bin\windows\lualatex.exe"),
        (Join-Path $tinyTexDir "bin\win32\lualatex.exe"),
        "C:\TinyTeX\bin\windows\lualatex.exe"
    )
    foreach ($c in $cands) {
        if (Test-Path $c) { return $c }
    }
    $cmd = Get-Command lualatex -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}

$lualatexBin = Find-LuaLaTeX
if (-not $lualatexBin) {
    Write-Host "Downloading Windows TinyTeX-1.zip (~90MB, no admin privileges required)..."
    $zipPath = Join-Path $env:TEMP "TinyTeX-1.zip"
    $extractTmp = Join-Path $env:TEMP "TinyTeX-extract"
    if (Test-Path $extractTmp) { Remove-Item -Recurse -Force $extractTmp }
    Invoke-WebRequest -Uri "https://github.com/rstudio/tinytex-releases/releases/download/daily/TinyTeX-1.zip" -OutFile $zipPath -UseBasicParsing
    Expand-Archive -Path $zipPath -DestinationPath $extractTmp -Force
    Remove-Item -Force $zipPath

    $innerDir = Join-Path $extractTmp "TinyTeX"
    if (-not (Test-Path $innerDir)) {
        $innerDir = (Get-ChildItem -Directory $extractTmp | Select-Object -First 1).FullName
    }
    if (Test-Path $tinyTexDir) { Remove-Item -Recurse -Force $tinyTexDir }
    Move-Item -Path $innerDir -Destination $tinyTexDir
    if (Test-Path $extractTmp) { Remove-Item -Recurse -Force $extractTmp }
    $lualatexBin = Find-LuaLaTeX
}

if (-not $lualatexBin) {
    throw "lualatex.exe was not found after installing TinyTeX."
}

$texBinDir = Split-Path -Parent $lualatexBin
if ($env:PATH -notlike "*$texBinDir*") {
    $env:PATH = "$texBinDir;$env:PATH"
}
# Persist TinyTeX bin dir in User PATH so future terminals and Claude Code see it automatically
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
    Write-Host "Installing Japanese academic LaTeX packages via tlmgr..."
    $pkgs = @(
        "luatexja", "jlreq", "haranoaji", "haranoaji-extra", "unicode-math",
        "tex-gyre", "tex-gyre-math", "mathtools", "amsmath", "amsthm",
        "booktabs", "tabularx", "multirow", "adjustbox", "collectbox",
        "float", "caption", "enumitem", "xcolor", "hyperref",
        "lualibs", "luaotfload", "ctablestack", "everyhook", "svn-prov", "xkeyval",
        "etoolbox", "oberdiek", "infwarerr", "kvoptions", "ltxcmds"
    )
    & $tlmgr install @pkgs
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "tlmgr install exited with $LASTEXITCODE (some packages may already be bundled or require update); continuing to verification..."
    }
}

Write-Host "=== [3/4] Installing Claude Code skill ===" -ForegroundColor Cyan
if (-not $SkipSkillInstall) {
    $skillDest = Join-Path $env:USERPROFILE ".claude\skills\paper-translate-ja"
    New-Item -ItemType Directory -Force -Path (Join-Path $skillDest "references") | Out-Null
    New-Item -ItemType Directory -Force -Path (Join-Path $skillDest "scripts") | Out-Null
    Copy-Item -Force (Join-Path $RepoRoot "skill\SKILL.md") (Join-Path $skillDest "SKILL.md")
    Copy-Item -Force (Join-Path $RepoRoot "skill\references\*") (Join-Path $skillDest "references\")
    Copy-Item -Force (Join-Path $RepoRoot "scripts\*.py") (Join-Path $skillDest "scripts\")
    Write-Host "Installed skill to $skillDest"
}

Write-Host "=== [4/4] Running environment verification (doctor) ===" -ForegroundColor Cyan
if ($SkipSmokePdf) {
    & uv run python scripts\paper_translate_ja.py doctor
} else {
    & uv run python scripts\paper_translate_ja.py doctor --smoke-pdf
}
if ($LASTEXITCODE -ne 0) {
    throw "Environment doctor failed. Check the JSON report above."
}
Write-Host "`nSetup complete! You can now translate papers with Claude Code or scripts\paper_translate_ja.py." -ForegroundColor Green
