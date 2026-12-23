#!/usr/bin/env python3
"""OS-dependent lookups (binaries, model files, API key, vault path) in one place."""
from __future__ import annotations

import getpass
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from common import run_utf8


DEFAULT_VAULT_PAPERS = Path.home() / "Documents/Obsidian Vault/papers"


def _newest(paths) -> Path | None:
    found = [p for p in paths if p.is_file()]
    return max(found, key=lambda p: p.parent.stat().st_mtime) if found else None


def _tex_bin_dirs() -> list[Path]:
    home = Path.home()
    dirs: list[Path] = []
    tinytex = os.environ.get("TINYTEX_DIR", "").strip()
    if tinytex:
        dirs += [Path(tinytex) / "bin/windows", *sorted((Path(tinytex) / "bin").glob("*"))]
    dirs += [home / "Library/TinyTeX/bin/universal-darwin", home / "Library/TinyTeX/bin/arm64-darwin",
             Path("/Library/TeX/texbin"), *sorted(home.glob(".TinyTeX/bin/*"))]
    # The TinyTeX installer uses %ProgramData% when the user name contains a space; old releases use bin/win32.
    for var, sub in (("APPDATA", "TinyTeX/bin/windows"), ("APPDATA", "TinyTeX/bin/win32"),
                     ("LOCALAPPDATA", "TinyTeX/bin/windows"), ("LOCALAPPDATA", "TinyTeX/bin/win32"),
                     ("ProgramData", "TinyTeX/bin/windows"), ("ProgramData", "TinyTeX/bin/win32"),
                     ("LOCALAPPDATA", "Programs/MiKTeX/miktex/bin/x64")):
        base = os.environ.get(var, "").strip()
        if base:
            dirs.append(Path(base) / sub)
    if sys.platform.startswith("win"):
        dirs.append(Path(r"C:\TinyTeX\bin\windows"))
        dirs += [Path(p) for p in sorted(glob.glob(r"C:\texlive\*\bin\windows"), reverse=True)]
    return dirs


def _env_bin(*names: str) -> Path | None:
    for name in names:
        value = os.environ.get(name, "").strip()
        if value and Path(value).expanduser().is_file():
            return Path(value).expanduser()
    return None


def _find_tex_tool(name: str) -> Path | None:
    which = shutil.which(name)
    if which:
        return Path(which)
    for directory in _tex_bin_dirs():
        for suffix in ("", ".exe", ".bat", ".cmd"):
            if (directory / (name + suffix)).is_file():
                return directory / (name + suffix)
    return None


def tex_env(tex_bin: Path, extra_texinputs: Path | None = None) -> dict[str, str]:
    """Environment for every TeX launch. `tex_bin` is the executable: its directory goes first on PATH so that
    helpers (kpsewhich, luaotfload-tool, mktexpk) are found even when PATH was never updated."""
    env = dict(os.environ)
    env["PATH"] = str(Path(tex_bin).parent) + os.pathsep + env.get("PATH", "")
    if extra_texinputs is not None:
        value = os.pathsep.join([".", extra_texinputs.as_posix() + "//", env.get("TEXINPUTS", "")])
        env["TEXINPUTS"] = value if value.endswith(os.pathsep) else value + os.pathsep  # keep the standard tree
    return env


def resolve_lualatex_bin() -> Path | None:
    """env (PAPER_JA_LUALATEX, LUALATEX_BIN) -> PATH -> TinyTeX / MiKTeX / TeX Live."""
    return _env_bin("PAPER_JA_LUALATEX", "LUALATEX_BIN") or _find_tex_tool("lualatex")


def _beside_lualatex(name: str, env_name: str) -> Path | None:
    """env -> same distribution as LuaLaTeX -> PATH / known directories."""
    override = _env_bin(env_name)
    if override:
        return override
    lua = resolve_lualatex_bin()
    if lua:
        for suffix in (lua.suffix, ".exe", ".bat"):
            sibling = lua.with_name(name + suffix)
            if sibling.is_file():
                return sibling
    return _find_tex_tool(name)


def resolve_pdflatex_bin() -> Path | None:
    return _beside_lualatex("pdflatex", "PAPER_JA_PDFLATEX")


def resolve_kpsewhich_bin() -> Path | None:
    return _beside_lualatex("kpsewhich", "PAPER_JA_KPSEWHICH")


def resolve_tlmgr_bin() -> Path | None:
    return _beside_lualatex("tlmgr", "PAPER_JA_TLMGR")


def _api_key_help() -> str:
    if sys.platform == "darwin":
        how = ("set the PLAMO_API_KEY environment variable, or store it in the macOS keychain: "
               "security add-generic-password -a \"$USER\" -s PLAMO_API_KEY -w")
    elif sys.platform.startswith("win"):
        how = ("set the user environment variable PLAMO_API_KEY (Settings > 'Edit environment variables for your "
               "account'), then open a new terminal")
    else:
        how = "set the PLAMO_API_KEY environment variable (e.g. export it from a file readable only by you)"
    return f"PLAMO_API_KEY is not set: {how}"


def resolve_plamo_api_key() -> str:
    """Read the key into memory only. Nothing here may ever echo it (not even in exceptions)."""
    key = os.environ.get("PLAMO_API_KEY", "").strip()
    if not key and sys.platform.startswith("win"):
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
                val, _ = winreg.QueryValueEx(reg_key, "PLAMO_API_KEY")
                if isinstance(val, str):
                    key = val.strip()
        except OSError:
            pass
    if not key and sys.platform == "darwin":
        try:
            accounts = [["-a", getpass.getuser()], []]
        except Exception:
            accounts = [[]]
        for account in accounts:
            try:
                res = run_utf8(["security", "find-generic-password", *account, "-s", "PLAMO_API_KEY", "-w"], timeout=30)
            except (OSError, subprocess.SubprocessError, UnicodeError):
                break
            if res.returncode == 0 and res.stdout.strip():
                key = res.stdout.strip()
                break
    if not key:
        try:
            import keyring  # optional
            key = (keyring.get_password("paper-ja", "PLAMO_API_KEY") or "").strip()
        except Exception:
            key = ""
    if not key:
        raise RuntimeError(_api_key_help())
    # http.client would quote the whole header value in its error for control characters.
    if not all(33 <= ord(c) <= 126 for c in key):
        raise RuntimeError("PLAMO_API_KEY contains invalid characters (value withheld)")
    return key


def resolve_llama_server_bin() -> Path:
    """env PLAMO_LLAMA_SERVER -> LM Studio backends -> PATH."""
    override = os.environ.get("PLAMO_LLAMA_SERVER", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    exe = "llama-server.exe" if sys.platform.startswith("win") else "llama-server"
    hit = _newest((Path.home() / ".lmstudio/extensions/backends").glob(f"llama.cpp-*/{exe}"))
    if hit:
        return hit
    which = shutil.which("llama-server")
    if which:
        return Path(which)
    raise FileNotFoundError(
        "Could not find llama-server under ~/.lmstudio/extensions/backends or on PATH (set PLAMO_LLAMA_SERVER). "
        "To use the official PLaMo API without a local GGUF model, pass --backend api or set PLAMO_BACKEND=api.")


def resolve_plamo_gguf(prefer_size: str = "8b") -> Path:
    """env PLAMO_GGUF_PATH -> ~/.lmstudio/models/pfnet (%USERPROFILE% on Windows)."""
    import re

    override = os.environ.get("PLAMO_GGUF_PATH", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    pfnet_dir = Path.home() / ".lmstudio/models/pfnet"
    if pfnet_dir.is_dir():
        tag_pat = re.compile(r"(?<![.\d])" + re.escape(prefer_size.lower()) + r"(?!\w)")
        for g in sorted(pfnet_dir.rglob("*.gguf")):
            low = g.name.lower()
            if "plamo" in low and "translate" in low and tag_pat.search(low):
                return g
    raise FileNotFoundError(
        f"Could not find PLaMo 3 Translate {prefer_size} GGUF under ~/.lmstudio/models/pfnet "
        "(refusing to silently fall back to another size; pass --size or set PLAMO_GGUF_PATH). "
        "To use the official PLaMo API without a local GGUF model, pass --backend api or set PLAMO_BACKEND=api."
    )


def resolve_vault_papers_dir() -> Path:
    value = (os.environ.get("PAPER_JA_VAULT_DIR", "").strip()
             or str(load_user_settings().get("vault_dir") or "").strip())
    if value:
        return Path(value).expanduser()
    onedrive = os.environ.get("OneDrive", "").strip()
    if not DEFAULT_VAULT_PAPERS.is_dir() and onedrive:
        cand = Path(onedrive) / "Documents/Obsidian Vault/papers"
        if cand.parent.is_dir():
            return cand
    return DEFAULT_VAULT_PAPERS


# ---------------------------------------------------------------- user settings and available LLMs

SETTING_KEYS = ("api_model", "vault_dir", "default_audit_mode")


def load_user_settings() -> dict:
    """Non-secret settings only; anything that looks like a credential is ignored."""
    override = os.environ.get("PAPER_JA_CONFIG", "").strip()
    if override:
        paths = [Path(override).expanduser()]
    else:
        paths = [Path.home() / ".config/paper-ja/settings.json"]
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            paths.append(Path(appdata) / "paper-ja/settings.json")
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"[warn] ignoring unreadable settings file {path}: {type(exc).__name__}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        return {}
    if any(re.search(r"key|secret", str(k), re.I) for k in data):
        print(f"[warn] {path}: credential-like entries are ignored; use an environment variable or keychain",
              file=sys.stderr)
    return {k: data[k] for k in SETTING_KEYS if k in data}


def pick_default_llm(found: dict) -> str:
    """Backend used when `--llm` is not given: claude if installed, else the first one available."""
    backends = found.get("backends") or []
    if "claude" in backends or not backends:
        return "claude"
    return "gemini" if backends[0] == "agy" else backends[0]


LOGIN_COMMANDS = {"claude": "claude auth login", "agy": "agy login", "codex": "codex login"}
_AUTH_PROBES = {"claude": ["claude", "auth", "status"], "agy": ["agy", "models"],
                "codex": ["codex", "login", "status"]}


def check_cli_auth(name: str, timeout: int = 10) -> tuple[bool, str]:
    """(logged in, short reason) from a quick non-billing status command."""
    if not shutil.which(name):
        return False, "not installed"
    cmd = _AUTH_PROBES.get(name)
    if cmd is None:  # `gemini` has no fast non-interactive auth command
        return True, "not checked"
    try:
        res = run_utf8(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, f"status check timed out after {timeout}s"
    except OSError as exc:
        return False, type(exc).__name__
    if name == "claude":
        try:
            logged_in = json.loads(res.stdout).get("loggedIn")
        except (ValueError, AttributeError):
            logged_in = None
        if logged_in is not None:
            return (True, "logged in") if logged_in is True else (False, "not logged in")
    if res.returncode != 0 or (name == "agy" and "please sign in" in f"{res.stdout}{res.stderr}".lower()):
        return False, "not logged in"
    return True, "logged in"


def detect_available_llms(check_auth: bool = True) -> dict:
    """Backends for automatic selection; installed but logged-out CLIs go to `unauthenticated`."""
    found, unauthenticated = [], []
    for name, vendor in (("claude", "anthropic"), ("agy", "google"), ("gemini", "google"), ("codex", "openai")):
        if not shutil.which(name):
            continue
        if check_auth and not check_cli_auth(name)[0]:
            unauthenticated.append({"cli": name, "hint": LOGIN_COMMANDS[name]})
            continue
        found.append((name, vendor))
    if any(u["cli"] == "agy" for u in unauthenticated):  # the gemini backend runs `agy` whenever it is on PATH
        found = [f for f in found if f[0] != "gemini"]
    found += [(name, name) for env, name in (("ANTHROPIC_API_KEY", "anthropic"), ("OPENAI_API_KEY", "openai"))
              if os.environ.get(env, "").strip()]
    vendors = {vendor for _, vendor in found}
    mode = "cross" if len(vendors) >= 2 else ("single" if vendors else "none")
    return {"backends": [name for name, _ in found], "vendors": sorted(vendors), "default_mode": mode,
            "unauthenticated": unauthenticated}
