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

SETTING_KEYS = ("api_model", "vault_dir", "default_audit_mode", "allow_payg_api", "models")
MODEL_STAGES = ("auto_fill", "audit_math", "auto_glossary", "audit_primary", "audit_verifier")
VISION_CLAUDE_STAGES = ("auto_fill", "audit_math")
KNOWN_LLM_BACKENDS = ("claude", "gemini", "openai", "anthropic", "codex")
VALID_AUDIT_MODES = ("auto", "cross", "single")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
AUTO_FILL_DEFAULT_MODEL = "claude-sonnet-5-6"
AUDIT_MATH_DEFAULT_MODEL = "claude-opus-5-6"
SINGLE_CLAUDE_MODEL = "claude-sonnet-5-6"
DEFAULT_GEMINI_AUDIT_MODEL = "gemini-4-neon-high"
LIGHTWEIGHT_MODEL_RE = re.compile(
    r"(?<![a-z])(?:luna|haiku|flash|lite|mini|nano|helium|small)(?![a-z])",
    re.I,
)


def is_lightweight_model(model: str | None) -> bool:
    """True for lightweight/fast model tiers regardless of generation number (does not match 'gemini' or 'minimax')."""
    return bool(model and LIGHTWEIGHT_MODEL_RE.search(str(model)))


def resolve_settings_path(*, strict: bool = False) -> tuple[Path | None, list[Path]]:
    override = os.environ.get("PAPER_JA_CONFIG", "").strip()
    if override.lower() == "none":
        return None, []
    if override:
        target = Path(override).expanduser()
        if strict and not target.is_file():
            raise ValueError(f"PAPER_JA_CONFIG points to a non-existent file: {target}")
        return (target if target.is_file() else None), [target]
    paths = [Path.home() / ".config/paper-ja/settings.json"]
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        paths.append(Path(appdata) / "paper-ja/settings.json")
    return next((p for p in paths if p.is_file()), None), paths


def _parse_effort(value, label: str) -> str | None:
    if value is None:
        return None
    effort = value.strip().lower() if isinstance(value, str) else value
    if effort not in EFFORT_LEVELS:
        raise ValueError(f"{label}: effort must be one of {', '.join(EFFORT_LEVELS)}: {value!r}")
    return effort


def _split_effort(text: str, label: str) -> tuple[str, str | None]:
    """Split `<model>@<effort>`; an all-digit suffix is a dated model version (`model@20250514`), not an effort."""
    head, sep, tail = text.rpartition("@")
    if not sep or tail.strip().isdigit():
        return text, None
    return head.strip(), _parse_effort(tail, label)


def _clean_name(value, label: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    cleaned = value.strip()
    return cleaned if cleaned and cleaned.lower() != "auto" else None


def _normalize_candidate(stage: str, entry, label: str) -> dict[str, str | None] | None:
    """One `{llm, model, effort}` object or `<llm>:<model>[@<effort>]` string; None when it means `auto`."""
    if isinstance(entry, str):
        text = entry.strip()
        if not text or text.lower() == "auto":
            return None
        text, effort = _split_effort(text, label)
        if ":" in text:
            llm, model = (part.strip() for part in text.split(":", 1))
            if llm not in KNOWN_LLM_BACKENDS:
                raise ValueError(f"{label}: unknown llm backend {llm!r}")
        elif stage in VISION_CLAUDE_STAGES:
            llm, model = "claude", text
        else:
            raise ValueError(f"{label}: string value must be '<llm>:<model>[@<effort>]' or an object "
                             "{\"llm\": ..., \"model\": ..., \"effort\": ...}")
        model = _clean_name(model, f"{label}.model")
    elif isinstance(entry, dict):
        bad_keys = sorted(set(map(str, entry)) - {"llm", "model", "effort"})
        if bad_keys:
            raise ValueError(f"{label}: unexpected key(s) {', '.join(bad_keys)} "
                             "(only 'llm', 'model' and 'effort' are allowed)")
        llm = _clean_name(entry.get("llm"), f"{label}.llm")
        model = _clean_name(entry.get("model"), f"{label}.model")
        effort = _parse_effort(entry.get("effort"), label)
    else:
        raise ValueError(f"{label} must be an object {{\"llm\": ..., \"model\": ..., \"effort\": ...}} "
                         "or '<llm>:<model>[@<effort>]'")

    if stage in VISION_CLAUDE_STAGES:
        if llm not in (None, "claude"):
            raise ValueError(f"{label}.llm must be 'claude' (Vision stages require Claude CLI)")
        llm = "claude"
    elif llm is not None and llm not in KNOWN_LLM_BACKENDS:
        raise ValueError(f"{label}.llm must be one of {', '.join(KNOWN_LLM_BACKENDS)}: {llm!r}")
    elif model is not None and llm is None:
        raise ValueError(f"{label}: 'llm' is required when 'model' is specified")
    if llm is None and model is None and effort is None:
        return None
    return {"llm": llm, "model": model, "effort": effort}


def validate_models_config(raw_models) -> dict[str, dict]:
    """Validate and normalize `settings['models']`.

    Each stage takes one candidate or a priority-ordered list of candidates and becomes
    `{'llm', 'model', 'effort', 'candidates': [{'llm', 'model', 'effort'}, ...]}`, where the top-level
    values repeat the first candidate."""
    if not isinstance(raw_models, dict):
        raise ValueError("'models' must be a JSON object mapping stage names to {llm, model, effort} or a list of them")
    unknown_stages = sorted(set(raw_models) - set(MODEL_STAGES))
    if unknown_stages:
        raise ValueError(f"unknown stage(s) in models: {', '.join(unknown_stages)} "
                         f"(allowed: {', '.join(MODEL_STAGES)})")
    normalized: dict[str, dict] = {}
    for stage, entry in raw_models.items():
        if entry is None:
            continue
        candidates: list[dict[str, str | None]] = []
        if isinstance(entry, list):
            for n, item in enumerate(entry):
                label = f"models.{stage}[{n}]"
                cand = _normalize_candidate(stage, item, label)
                if cand is None or cand["llm"] is None:
                    raise ValueError(f"{label}: a candidate must name an llm backend")
                if cand not in candidates:
                    candidates.append(cand)
        else:
            cand = _normalize_candidate(stage, entry, f"models.{stage}")
            candidates = [cand] if cand else []
        if candidates:
            normalized[stage] = {**candidates[0], "candidates": candidates}
    return normalized


def resolve_stage_candidates(stage: str, settings: dict | None = None) -> list[dict]:
    """Configured candidates of `stage` in priority order ([] when unset). `settings=None` reads the settings file."""
    if stage not in MODEL_STAGES:
        raise ValueError(f"unknown stage {stage!r} (allowed: {', '.join(MODEL_STAGES)})")
    if settings is None:
        settings = load_user_settings()
    entry = (settings.get("models") or {}).get(stage)
    if not entry:
        return []
    if not (isinstance(entry, dict) and "candidates" in entry):  # settings built by hand, not by load_user_settings
        entry = validate_models_config({stage: entry}).get(stage) or {"candidates": []}
    return [dict(c) for c in entry["candidates"]]


def stage_attempts(stage: str, llm: str | None = None, model: str | None = None, effort: str | None = None, *,
                   settings: dict | None = None) -> list[dict]:
    """Candidates to try after CLI overrides, never empty; `llm`/`model` None means "use the caller's default".

    An explicit model pins a single attempt, an explicit backend keeps only that backend's candidates, and an
    explicit effort replaces the configured one."""
    llm = None if llm in (None, "", "auto") else llm
    cands = resolve_stage_candidates(stage, settings or {})
    if model:
        same = next((c for c in cands if c["model"] == model and llm in (None, c["llm"])), None)
        attempts = [same or {"llm": llm or (cands[0]["llm"] if cands else None), "model": model, "effort": None}]
    elif llm:
        attempts = [{**c, "llm": llm} for c in cands if c["llm"] in (None, llm)]
    else:
        attempts = cands
    attempts = attempts or [{"llm": llm, "model": None, "effort": None}]
    return [{**c, "effort": effort or c["effort"]} for c in attempts]


def describe_candidate(cand: dict) -> str:
    """`llm:model@effort` for messages."""
    text = f"{cand.get('llm') or 'auto'}:{cand.get('model') or 'default'}"
    return f"{text}@{cand['effort']}" if cand.get("effort") else text


def inspect_user_settings() -> dict:
    """Inspect settings file without printing warnings; returns {'path', 'exists', 'ok', 'error', 'settings'}."""
    try:
        path, candidates = resolve_settings_path(strict=True)
    except ValueError as exc:
        raw_override = os.environ.get("PAPER_JA_CONFIG", "").strip()
        return {"path": raw_override or None, "exists": False, "ok": False, "error": str(exc), "settings": {}}
    default_target = str(candidates[0]) if candidates else None
    if path is None:
        return {"path": default_target, "exists": False, "ok": True, "error": None, "settings": {}}
    try:
        settings = load_user_settings(strict=True)
        return {"path": str(path), "exists": True, "ok": True, "error": None, "settings": settings}
    except ValueError as exc:
        return {"path": str(path), "exists": True, "ok": False, "error": str(exc), "settings": {}}


def load_user_settings(*, strict: bool = False) -> dict:
    """Non-secret settings only; anything that looks like a credential is ignored.
    With `strict=True`, malformed JSON or invalid `models`/`default_audit_mode`/`allow_payg_api` raises ValueError."""
    path, _ = resolve_settings_path(strict=strict)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError(f"unreadable settings file {path}: {type(exc).__name__}: {exc}") from None
        print(f"[warn] ignoring unreadable settings file {path}: {type(exc).__name__}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        if strict:
            raise ValueError(f"settings file {path} must contain a JSON object")
        return {}
    if any(re.search(r"key|secret|token|password", str(k), re.I) for k in data):
        print(f"[warn] {path}: credential-like entries are ignored; use an environment variable or keychain",
              file=sys.stderr)
    out = {k: data[k] for k in SETTING_KEYS if k in data and k != "models"}
    if "default_audit_mode" in out and out["default_audit_mode"] is not None:
        mode = str(out["default_audit_mode"]).strip()
        if mode not in VALID_AUDIT_MODES:
            if strict:
                raise ValueError(f"{path}: default_audit_mode must be auto, cross or single: {mode!r}")
            print(f"[warn] {path}: ignoring invalid default_audit_mode {mode!r}", file=sys.stderr)
            out.pop("default_audit_mode", None)
        else:
            out["default_audit_mode"] = mode
    if "allow_payg_api" in out and not isinstance(out["allow_payg_api"], bool):
        bad = out.pop("allow_payg_api")
        if bad is not None:
            if strict:
                raise ValueError(f"{path}: allow_payg_api must be true or false: {bad!r}")
            print(f"[warn] {path}: ignoring invalid allow_payg_api {bad!r}", file=sys.stderr)
    if "models" in data and data["models"] is not None:
        try:
            out["models"] = validate_models_config(data["models"])
        except ValueError as exc:
            if strict:
                raise ValueError(f"{path}: {exc}") from None
            print(f"[warn] {path}: ignoring invalid models config ({exc})", file=sys.stderr)
    return out


def audit_stamp_uses_lightweight(adata: dict) -> bool:
    """True when an automated `audit_paper` stamp used a lightweight model tier.
    Human `mark-audited` stamps (without `backend:model` tokens or `note == 'audit_paper'`) are not matched."""
    for field in ("primary_model", "verifier_model"):
        if is_lightweight_model(str(adata.get(field) or "")):
            return True
    reviewer = str(adata.get("reviewer") or "")
    if adata.get("note") == "audit_paper":
        for seg in reviewer.split("+"):
            part = seg.strip()
            model_tok = part.split(":", 1)[1].strip() if ":" in part else part
            if is_lightweight_model(model_tok):
                return True
    return False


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
        sub_env = cli_subprocess_env()
        res = run_utf8(cmd, timeout=timeout) if sub_env is None else run_utf8(cmd, timeout=timeout, env=sub_env)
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


PAYG_API_KEYS = (("ANTHROPIC_API_KEY", "anthropic"), ("OPENAI_API_KEY", "openai"))


def payg_api_allowed() -> bool:
    """Whether automatic selection may use pay-as-you-go API keys: PAPER_JA_ALLOW_PAYG_API, then settings, else no."""
    env = os.environ.get("PAPER_JA_ALLOW_PAYG_API", "").strip().lower()
    if env in ("1", "true"):
        return True
    if env in ("0", "false"):
        return False
    return load_user_settings().get("allow_payg_api", False) is True


def cli_subprocess_env() -> dict[str, str] | None:
    """Strip PAYG API keys for subscription CLIs (`claude`, `codex`) unless `allow_payg_api` is enabled."""
    if payg_api_allowed() or not any(os.environ.get(k, "").strip() for k, _ in PAYG_API_KEYS):
        return None
    cleaned = dict(os.environ)
    for key, _ in PAYG_API_KEYS:
        cleaned.pop(key, None)
    return cleaned


def detect_available_llms(check_auth: bool = True, *, allow_payg_api: bool | None = None) -> dict:
    """Backends for automatic selection; installed but logged-out CLIs go to `unauthenticated`.

    API keys that would bill per use are left out and listed in `payg_skipped` unless `allow_payg_api` is on.
    An explicit `--llm anthropic` or `models` entry does not go through this function and keeps working."""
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
    payg = [name for env, name in PAYG_API_KEYS if os.environ.get(env, "").strip()]
    if payg and (payg_api_allowed() if allow_payg_api is None else allow_payg_api):
        found += [(name, name) for name in payg]
        payg = []
    vendors = {vendor for _, vendor in found}
    mode = "cross" if len(vendors) >= 2 else ("single" if vendors else "none")
    return {"backends": [name for name, _ in found], "vendors": sorted(vendors), "default_mode": mode,
            "unauthenticated": unauthenticated, "payg_skipped": payg}
