#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

SKIP_SKILL=0
SKIP_SMOKE=0
SKILL_TARGET="claude"
for arg in "$@"; do
  case "$arg" in
    --skip-skill-install) SKIP_SKILL=1 ;;
    --skip-smoke-pdf|--skip-compile-check) SKIP_SMOKE=1 ;;
    --agents) SKILL_TARGET="agents" ;;
    --both) SKILL_TARGET="both" ;;
  esac
done

echo "=== [1/4] Setting up Python environment via uv ==="
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

uv python install 3.11
uv sync

echo "=== [2/4] Setting up TinyTeX + Japanese academic LaTeX packages ==="
find_lualatex() {
  for cand in \
    "$HOME/Library/TinyTeX/bin/universal-darwin/lualatex" \
    "$HOME/Library/TinyTeX/bin/arm64-darwin/lualatex" \
    "$HOME/.TinyTeX/bin/x86_64-linux/lualatex" \
    "$HOME/.TinyTeX/bin/aarch64-linux/lualatex" \
    "/Library/TeX/texbin/lualatex"; do
    if [ -x "$cand" ]; then
      echo "$cand"
      return 0
    fi
  done
  command -v lualatex 2>/dev/null || true
}

LUALATEX="$(find_lualatex)"
if [ -z "$LUALATEX" ]; then
  echo "Installing TinyTeX..."
  curl -fsSL "https://yihui.org/tinytex/install-bin-unix.sh" | sh
  LUALATEX="$(find_lualatex)"
fi

if [ -n "$LUALATEX" ]; then
  TEXBIN="$(dirname "$LUALATEX")"
  export PATH="$TEXBIN:$PATH"
  if command -v tlmgr >/dev/null 2>&1; then
    echo "Installing required Japanese academic LaTeX packages via tlmgr..."
    tlmgr install \
      luatexja jlreq haranoaji haranoaji-extra unicode-math \
      tex-gyre tex-gyre-math mathtools amsmath amscls amsfonts \
      booktabs tools multirow adjustbox collectbox graphics \
      float caption enumitem xcolor hyperref pgf pgfplots \
      lualibs luaotfload ctablestack everyhook svn-prov xkeyval \
      etoolbox oberdiek infwarerr kvoptions ltxcmds || true
  fi
fi

echo "=== [3/4] Installing AI agent skill (paper-ja) ==="
if [ "$SKIP_SKILL" -eq 0 ]; then
  uv run python setup/install_skill.py --target "$SKILL_TARGET" --clean
fi

echo "=== [4/4] Running environment verification (doctor) ==="
if [ "$SKIP_SKILL" -eq 0 ]; then
  if [ "$SKILL_TARGET" = "agents" ]; then
    DOCTOR_SCRIPT="$HOME/.agents/skills/paper-ja/scripts/paper_ja.py"
  else
    DOCTOR_SCRIPT="$HOME/.claude/skills/paper-ja/scripts/paper_ja.py"
  fi
else
  DOCTOR_SCRIPT="$REPO_ROOT/scripts/paper_ja.py"
fi

DOCTOR_ARGS=(doctor --json)
if [ "$SKIP_SMOKE" -eq 0 ]; then
  DOCTOR_ARGS+=(--compile-check)
fi

DOCTOR_JSON="$(cd "${TMPDIR:-/tmp}" && uv run --script "$DOCTOR_SCRIPT" "${DOCTOR_ARGS[@]}")" || true

uv run python - "$SKIP_SMOKE" "$DOCTOR_SCRIPT" "$DOCTOR_JSON" <<'PY'
import json
import sys

skip_smoke = sys.argv[1] == "1"
doctor_script = sys.argv[2]
raw = sys.argv[3].strip()
if not raw:
    print("ERROR: doctor produced no JSON output.", file=sys.stderr)
    sys.exit(1)
try:
    report = json.loads(raw)
except json.JSONDecodeError as exc:
    print(f"ERROR: doctor returned invalid JSON: {exc}\n{raw[:400]}", file=sys.stderr)
    sys.exit(1)

py = report.get("python", {})
tex = report.get("tex", {})
cc = report.get("compile_check", {})
tr = report.get("translation", {})

failures = []
if not py.get("ok"):
    failures.append(f"Python check failed: {py}")
if not tex.get("ok"):
    failures.append(f"TeX check failed: {tex}")
if not skip_smoke and not cc.get("ok"):
    failures.append(f"LuaLaTeX compile check failed: {cc}")
if failures:
    for msg in failures:
        print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(1)

print(f"[OK] Python   {py.get('version')} / pymupdf {py.get('pymupdf')} / pillow {py.get('pillow')}")
print(f"[OK] TeX      {tex.get('tools', {}).get('lualatex')}")
if not skip_smoke:
    print(f"[OK] Compile  {cc.get('detail')}")

if not (tr.get("api_key_set") or tr.get("local_ok")):
    print("")
    print("PLAMO_API_KEY is not set yet (and no local GGUF model was found).")
    print("Register PLAMO_API_KEY (e.g. macOS Keychain: security add-generic-password -a \"$USER\" -s PLAMO_API_KEY -w) and re-run:")
    print(f"  uv run --script \"{doctor_script}\" doctor")
else:
    print("")
    print("Setup complete! You can now translate papers with your AI agent or paper_ja.py.")
print("開いている Claude Code やターミナルがある場合は PATH 反映のため一度再起動してください。")
PY
