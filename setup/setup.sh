#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

SKIP_SKILL=0
SKIP_SMOKE=0
for arg in "$@"; do
  case "$arg" in
    --skip-skill-install) SKIP_SKILL=1 ;;
    --skip-smoke-pdf) SKIP_SMOKE=1 ;;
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

LUALATEX_PATH="$(find_lualatex)"
if [ -z "$LUALATEX_PATH" ]; then
  echo "Installing TinyTeX..."
  curl -sL "https://yihui.org/tinytex/install-bin-unix.sh" | sh
  LUALATEX_PATH="$(find_lualatex)"
fi

if [ -z "$LUALATEX_PATH" ]; then
  echo "ERROR: lualatex was not found after installing TinyTeX." >&2
  exit 1
fi

TEX_BIN_DIR="$(dirname "$LUALATEX_PATH")"
export PATH="$TEX_BIN_DIR:$PATH"

if command -v tlmgr >/dev/null 2>&1; then
  # Only install missing packages if haranoaji or jlreq is absent
  if ! kpsewhich jlreq.cls >/dev/null 2>&1 || ! kpsewhich HaranoAjiMincho-Regular.otf >/dev/null 2>&1; then
    echo "Installing Japanese academic LaTeX packages via tlmgr..."
    tlmgr install \
      luatexja jlreq haranoaji haranoaji-extra unicode-math \
      tex-gyre tex-gyre-math mathtools amsmath amsthm \
      booktabs tabularx multirow adjustbox collectbox \
      float caption enumitem xcolor hyperref \
      lualibs luaotfload ctablestack everyhook svn-prov xkeyval \
      etoolbox oberdiek infwarerr kvoptions ltxcmds || true
  fi
fi

echo "=== [3/4] Installing Claude Code skill ==="
if [ "$SKIP_SKILL" -eq 0 ]; then
  SKILL_DEST="$HOME/.claude/skills/paper-translate-ja"
  mkdir -p "$SKILL_DEST/references" "$SKILL_DEST/scripts"
  cp "$REPO_ROOT/skill/SKILL.md" "$SKILL_DEST/SKILL.md"
  cp "$REPO_ROOT/skill/references/"* "$SKILL_DEST/references/"
  cp "$REPO_ROOT/scripts/"*.py "$SKILL_DEST/scripts/"
  chmod +x "$SKILL_DEST/scripts/paper_translate_ja.py"
  echo "Installed skill to $SKILL_DEST"
fi

echo "=== [4/4] Running environment verification (doctor) ==="
if [ "$SKIP_SMOKE" -eq 1 ]; then
  uv run python scripts/paper_translate_ja.py doctor
else
  uv run python scripts/paper_translate_ja.py doctor --smoke-pdf
fi

echo ""
echo "Setup complete! You can now translate papers with Claude Code or scripts/paper_translate_ja.py."
