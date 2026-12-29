#!/usr/bin/env python3
"""`paper_ja.py doctor`: report what this machine can do. Never prints a secret value."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

import llm_client
import platform_config
from common import run_utf8
from plamo_translate import resolve_api_model

REQUIRED_TEX_FILES = (
    "jlreq.cls", "luatexja.sty", "luatexja-preset.sty", "HaranoAjiMincho-Regular.otf",
    "HaranoAjiGothic-Regular.otf", "unicode-math.sty", "texgyretermes-math.otf", "mathtools.sty",
    "amsthm.sty", "booktabs.sty", "tabularx.sty", "multirow.sty", "adjustbox.sty", "msbm10.pfb",
    "texgyretermes-regular.otf", "float.sty", "caption.sty", "enumitem.sty", "xcolor.sty", "hyperref.sty",
    "graphicx.sty",
)
OPTIONAL_TEX_FILES = ("tikz.sty", "pgfplots.sty")
TEX_FILES = (*REQUIRED_TEX_FILES, *OPTIONAL_TEX_FILES)
TLMGR_PACKAGE = {
    "jlreq.cls": "jlreq", "luatexja.sty": "luatexja", "luatexja-preset.sty": "luatexja",
    "HaranoAjiMincho-Regular.otf": "haranoaji", "HaranoAjiGothic-Regular.otf": "haranoaji",
    "unicode-math.sty": "unicode-math", "texgyretermes-math.otf": "tex-gyre-math", "mathtools.sty": "mathtools",
    "amsthm.sty": "amscls", "booktabs.sty": "booktabs", "tabularx.sty": "tools", "multirow.sty": "multirow",
    "adjustbox.sty": "adjustbox", "tikz.sty": "pgf", "pgfplots.sty": "pgfplots", "msbm10.pfb": "amsfonts",
    "texgyretermes-regular.otf": "tex-gyre", "float.sty": "float", "caption.sty": "caption",
    "enumitem.sty": "enumitem", "xcolor.sty": "xcolor", "hyperref.sty": "hyperref", "graphicx.sty": "graphics",
}
TEST_TEX = r"""\documentclass{jlreq}
\usepackage{mathtools}
\usepackage{unicode-math}
\setmainfont{TeX Gyre Termes}
\setmathfont{TeX Gyre Termes Math}
\usepackage[haranoaji]{luatexja-preset}
\begin{document}
日本語と数式 $\sum_{i=1}^{n} x_i = \alpha$ と $\text{\usefont{U}{msb}{m}{n}\symbol{"7A}}$（\textbackslash digamma）。
\end{document}
"""


def _install_hint() -> str:
    if sys.platform.startswith("win"):
        return 'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://tinytex.yihui.org/install-bin-windows.ps1 | iex"'
    return "curl -fsSL https://yihui.org/tinytex/install-bin-unix.sh | sh"


def _python_info() -> dict:
    info = {"version": sys.version.split()[0], "ok": sys.version_info >= (3, 11),
            "stdout_encoding": sys.stdout.encoding, "pymupdf": None, "pillow": None}
    try:
        import pymupdf as fitz
        info["pymupdf"] = getattr(fitz, "VersionBind", "installed")
    except ImportError:
        info["ok"] = False
    try:
        import PIL
        info["pillow"] = getattr(PIL, "__version__", "installed")
    except ImportError:
        info["ok"] = False
    return info


def _tex_info() -> dict:
    tools = {"lualatex": platform_config.resolve_lualatex_bin(), "pdflatex": platform_config.resolve_pdflatex_bin(),
             "kpsewhich": platform_config.resolve_kpsewhich_bin(), "tlmgr": platform_config.resolve_tlmgr_bin()}
    info = {"tools": {k: str(v) if v else None for k, v in tools.items()},
            "missing_files": None, "optional_missing_files": [], "fix": None, "optional_fix": None}
    if not tools["lualatex"] or not tools["kpsewhich"]:
        info["fix"] = _install_hint()
        info["ok"] = False
    else:
        out = run_utf8([str(tools["kpsewhich"]), *TEX_FILES], timeout=60,
                       env=platform_config.tex_env(Path(tools["kpsewhich"]))).stdout
        found = {Path(line.strip()).name.lower() for line in out.splitlines() if line.strip()}
        missing = [f for f in REQUIRED_TEX_FILES if f.lower() not in found]
        opt_missing = [f for f in OPTIONAL_TEX_FILES if f.lower() not in found]
        info["missing_files"] = missing
        info["optional_missing_files"] = opt_missing
        if missing:
            info["fix"] = "tlmgr install " + " ".join(sorted({TLMGR_PACKAGE[f] for f in missing}))
        if opt_missing:
            info["optional_fix"] = "tlmgr install " + " ".join(sorted({TLMGR_PACKAGE[f] for f in opt_missing}))
        info["ok"] = (missing == [])
    return info


def _compile_check(lualatex: str | None) -> dict:
    if not lualatex:
        return {"ok": False, "detail": "lualatex not found"}
    with tempfile.TemporaryDirectory(prefix="paper-ja-doctor-") as tmp:
        (Path(tmp) / "t.tex").write_text(TEST_TEX, encoding="utf-8")
        try:
            res = run_utf8([lualatex, "--no-shell-escape", "--interaction=nonstopmode", "--halt-on-error", "t.tex"],
                           cwd=Path(tmp), timeout=600, env=platform_config.tex_env(Path(lualatex)))
        except Exception as exc:
            return {"ok": False, "detail": type(exc).__name__}
        ok = res.returncode == 0 and (Path(tmp) / "t.pdf").is_file()
        errors = [ln for ln in res.stdout.splitlines() if ln.startswith("! ")]
        return {"ok": ok, "detail": "one page compiled" if ok else "; ".join(errors[:3]) or "failed"}


def _translation_info() -> dict:
    try:
        platform_config.resolve_plamo_api_key()
        has_key = True
    except Exception:
        has_key = False
    info = {"api_key_set": has_key, "api_model": resolve_api_model(), "trial_ends": "2027-01-31",
            "llama_server": None, "gguf": None}
    for key, resolver in (("llama_server", platform_config.resolve_llama_server_bin),
                          ("gguf", platform_config.resolve_plamo_gguf)):
        try:
            info[key] = str(resolver())
        except FileNotFoundError:
            pass
    info["local_ok"] = bool(info["llama_server"] and info["gguf"])
    return info


def _models_info(llms: dict, settings_info: dict) -> dict:
    """Summarize effective per-stage (llm, model, source) without importing pymupdf/PIL."""
    settings = settings_info.get("settings") or {}
    cfg_models = settings.get("models") or {}
    vendors = llms.get("vendors") or []
    avail_backends = set(llms.get("backends") or [])
    if "agy" in avail_backends:
        avail_backends.add("gemini")
    unauth = {u["cli"] for u in llms.get("unauthenticated", [])}

    def candidates(stage: str) -> list[dict]:
        return (cfg_models.get(stage) or {}).get("candidates") or []

    def cli_problem(cand: dict) -> str | None:
        """Why this backend cannot be called right now (None when it can, or when that is not checkable)."""
        cli = "agy" if (cand["llm"] == "gemini" and shutil.which("agy")) else cand["llm"]
        if cli not in ("claude", "agy", "gemini", "codex"):
            return None
        if not shutil.which(cli):
            return f"{cli!r} is not installed"
        if cli in unauth:
            return f"{cli!r} is not logged in (run '{platform_config.LOGIN_COMMANDS.get(cli, f'{cli} login')}')"
        return None

    auto_math = (platform_config.SINGLE_CLAUDE_MODEL if len(vendors) <= 1
                 else platform_config.AUDIT_MATH_DEFAULT_MODEL)
    default_llm = platform_config.pick_default_llm(llms)

    stages: dict[str, dict] = {}
    warnings: list[str] = []

    for stage in ("auto_fill", "audit_math"):
        sc = cfg_models.get(stage) or {}
        if stage == "audit_math":  # the audit skips lightweight candidates
            sc = next((c for c in candidates(stage) if not platform_config.is_lightweight_model(c["model"])), sc)
        default_m = platform_config.AUTO_FILL_DEFAULT_MODEL if stage == "auto_fill" else auto_math
        model = sc.get("model") or default_m
        source = "settings" if sc.get("model") else "auto"
        stages[stage] = {"llm": "claude", "model": model, "source": source, "effort": sc.get("effort")}
        if stage == "audit_math" and platform_config.is_lightweight_model(model):
            warnings.append(f"{stage}: lightweight model {model!r} is rejected by audit-math")

    ag_sc = cfg_models.get("auto_glossary") or {}
    ag_llm = ag_sc.get("llm") or default_llm
    ag_model = ag_sc.get("model")
    stages["auto_glossary"] = {
        "llm": ag_llm,
        "model": ag_model or "default",
        "source": "settings" if ag_sc else "auto",
        "effort": ag_sc.get("effort"),
    }

    ap_sc = cfg_models.get("audit_primary") or {}
    av_sc = cfg_models.get("audit_verifier") or {}
    req_mode = settings.get("default_audit_mode") or "auto"
    if req_mode == "cross":
        ap_sc = next((c for c in candidates("audit_primary") if not platform_config.is_lightweight_model(c["model"])), ap_sc)
    eff_primary_llm = ap_sc.get("llm") or default_llm
    primary_vendor = llm_client.vendor_of(eff_primary_llm, ap_sc.get("model"))
    # Same choice as the audit: a verifier from another vendor first, or from the same vendor in single mode.
    av_sc = next((c for c in candidates("audit_verifier") if c["llm"]
                  and (req_mode == "single" or not platform_config.is_lightweight_model(c["model"]))
                  and (llm_client.vendor_of(c["llm"], c["model"]) == primary_vendor) == (req_mode == "single")), av_sc)
    av_same_vendor = (
        bool(av_sc.get("llm"))
        and llm_client.vendor_of(av_sc["llm"], av_sc.get("model")) == primary_vendor
    )
    if req_mode != "auto":
        eff_mode = req_mode
    elif av_sc.get("llm"):
        eff_mode = "single" if av_same_vendor else "cross"
    else:
        eff_mode = "cross" if len(vendors) >= 2 else "single"

    eff_primary_model = ap_sc.get("model") or (
        platform_config.SINGLE_CLAUDE_MODEL if (eff_mode == "single" and eff_primary_llm == "claude") else None
    )
    stages["audit_primary"] = {
        "llm": eff_primary_llm,
        "model": eff_primary_model or "default",
        "source": "settings" if ap_sc else "auto",
        "effort": ap_sc.get("effort"),
    }

    if eff_mode == "single":
        if av_sc.get("llm") and av_same_vendor:
            eff_ver_llm = av_sc["llm"]
            eff_ver_model = av_sc.get("model") or eff_primary_model
            ver_source = "settings"
            ver_effort = av_sc.get("effort")
        else:
            ver_effort = ap_sc.get("effort")
            eff_ver_llm = eff_primary_llm
            eff_ver_model = eff_primary_model
            ver_source = "single"
    else:
        ver_effort = av_sc.get("effort")
        if av_sc.get("llm"):
            eff_ver_llm = av_sc["llm"]
            eff_ver_model = av_sc.get("model")
            ver_source = "settings"
            if av_same_vendor:
                warnings.append("audit_verifier: same vendor as audit_primary contradicts default_audit_mode='cross'")
        else:
            order = ("gemini", "codex", "openai") if primary_vendor == "anthropic" else (
                "claude", "anthropic", "gemini", "codex", "openai"
            )
            eff_ver_llm = next((b for b in order if llm_client.VENDORS[b] != primary_vendor and b in avail_backends),
                               next(b for b in order if llm_client.VENDORS[b] != primary_vendor))
            eff_ver_model = None
            ver_source = "auto"
        if eff_ver_llm == "gemini" and not eff_ver_model and shutil.which("agy"):
            eff_ver_model = os.environ.get("PAPER_AUDIT_GEMINI_MODEL", platform_config.DEFAULT_GEMINI_AUDIT_MODEL)
    stages["audit_verifier"] = {
        "llm": eff_ver_llm,
        "model": eff_ver_model or "default",
        "source": ver_source,
        "effort": ver_effort,
    }

    p_cands = candidates("audit_primary") or [{"llm": eff_primary_llm, "model": eff_primary_model}]
    usable_p_vendors = {
        llm_client.vendor_of(c["llm"], c["model"])
        for c in p_cands
        if c.get("llm") and not cli_problem(c)
        and (eff_mode != "cross" or not platform_config.is_lightweight_model(c.get("model")))
    }

    for stage, info in stages.items():
        info["fallbacks"] = 0
        if info["source"] != "settings":
            continue
        cands = candidates(stage)
        eligible = cands
        if eff_mode == "cross" and stage == "audit_verifier":
            eligible = [
                c for c in cands
                if not platform_config.is_lightweight_model(c.get("model"))
                and any(pv != llm_client.vendor_of(c["llm"], c.get("model")) for pv in (usable_p_vendors or {primary_vendor}))
            ]
        info["fallbacks"] = max(0, len(eligible) - 1)
        if len(cands) > 1:
            problems = [cli_problem(c) for c in eligible]
            if not eligible or all(problems):
                detail = "; ".join(dict.fromkeys(p for p in problems if p)) or "all candidates share primary vendor or are lightweight"
                warnings.append(f"{stage}: no configured candidate is usable: {detail}")
        elif problem := cli_problem(info):
            warnings.append(f"{stage}: configured CLI {problem}")
        if eff_mode == "cross" and stage in ("audit_primary", "audit_verifier"):
            for model in dict.fromkeys([info["model"], *(c["model"] for c in cands)]):
                if platform_config.is_lightweight_model(model):
                    warnings.append(f"{stage}: lightweight model {model!r} is rejected in cross audit")

    return {"pinned": bool(cfg_models), "stages": stages, "warnings": warnings}


def collect(compile_check: bool = False) -> dict:
    llms = platform_config.detect_available_llms()
    settings_info = platform_config.inspect_user_settings()
    vault = platform_config.resolve_vault_papers_dir()
    models_info = _models_info(llms, settings_info)
    report = {
        "python": _python_info(),
        "tex": _tex_info(),
        "translation": _translation_info(),
        "settings": {
            "path": settings_info["path"],
            "exists": settings_info["exists"],
            "ok": settings_info["ok"],
            "error": settings_info["error"],
        },
        "audit": {"cli": {n: shutil.which(n) for n in ("claude", "agy", "gemini", "codex")},
                  "vendors": llms["vendors"], "default_mode": llms["default_mode"],
                  "unauthenticated": llms.get("unauthenticated", []),
                  "payg_skipped": llms.get("payg_skipped", [])},
        "models": models_info,
        "vault": {"path": str(vault), "exists": vault.is_dir(), "parent_exists": vault.parent.is_dir()},
    }
    if compile_check:
        report["compile_check"] = _compile_check(report["tex"]["tools"]["lualatex"])
    translation = report["translation"]
    report["ok"] = (report["python"]["ok"] and report["tex"]["ok"] and settings_info["ok"]
                    and (translation["local_ok"] or translation["api_key_set"])
                    and report.get("compile_check", {}).get("ok", True))
    return report


def format_table(r: dict) -> str:
    def row(status, name, detail):
        tag = ("OK" if status else "NG") if isinstance(status, bool) else status
        return f"[{tag}] {name:<10} {detail}"

    py, tex, tr, au, va = r["python"], r["tex"], r["translation"], r["audit"], r["vault"]
    lines = [row(py["ok"], "Python",
                 f"{py['version']} / {py['stdout_encoding']} / pymupdf {py['pymupdf'] or 'missing'} / pillow {py.get('pillow') or 'missing'}")]
    lines.append(row(tex["ok"], "TeX", tex["tools"]["lualatex"] or "lualatex not found"))
    if tex["fix"]:
        lines.append(f"     missing: {', '.join(tex['missing_files'] or ['TeX distribution'])}\n     fix: {tex['fix']}")
    if tex.get("optional_missing_files"):
        lines.append(f"     optional missing (TikZ plots only): {', '.join(tex['optional_missing_files'])} "
                     f"({tex['optional_fix']})")
    api_status = "OK" if tr["api_key_set"] else ("OPT" if tr["local_ok"] else "NG")
    lines.append(row(api_status, "PLaMo API",
                     f"key {'set' if tr['api_key_set'] else 'not set'}, model {tr['api_model']} (trial ends {tr['trial_ends']})"))
    local_status = "OK" if tr["local_ok"] else "OPT"
    local_detail = (
        f"llama-server {'found' if tr['llama_server'] else 'missing'}, "
        f"GGUF {'found' if tr['gguf'] else 'missing'}"
    )
    if not tr["local_ok"] and not tr["api_key_set"]:
        local_detail += " (optional; set PLAMO_API_KEY to use official API)"
    lines.append(row(local_status, "Local", local_detail))
    found = ", ".join(f"{k}={v}" for k, v in au["cli"].items() if v) or "none"
    lines.append(row(au["default_mode"] != "none", "Audit", f"mode {au['default_mode']} (auth check only): {found}"))
    if au.get("unauthenticated"):
        lines.append("     unauthenticated: " + ", ".join(f"{u['cli']} (run '{u['hint']}')" for u in au["unauthenticated"]))
    if au.get("payg_skipped"):
        names = ", ".join(env for env, name in platform_config.PAYG_API_KEYS if name in au["payg_skipped"])
        lines.append(f"     pay-as-you-go API not used: {names} is set but ignored by automatic selection "
                     "(to allow it, set \"allow_payg_api\": true in settings.json or PAPER_JA_ALLOW_PAYG_API=1)")
    if "settings" in r and not r["settings"]["ok"]:
        lines.append(row(False, "Settings", r["settings"]["error"] or "invalid settings.json"))
    if "models" in r:
        md = r["models"]
        st = md["stages"]
        summary = ", ".join(
            f"{k}={platform_config.describe_candidate(st[k])}{' (pinned)' if st[k]['source'] == 'settings' else ''}"
            + (f" (+{st[k]['fallbacks']} fallback{'s' if st[k]['fallbacks'] > 1 else ''})" if st[k].get("fallbacks") else "")
            for k in ("auto_fill", "audit_math", "auto_glossary", "audit_primary", "audit_verifier")
            if k in st
        )
        m_tag = "WARN" if md.get("warnings") else ("OK" if md.get("pinned") else "OPT")
        lines.append(row(m_tag, "Models", summary))
        for w in md.get("warnings") or []:
            lines.append(f"     warning: {w}")
    vault_status = "OK" if va["parent_exists"] else "OPT"
    vault_detail = (
        va["path"]
        if va["parent_exists"]
        else f"{va['path']} (not found; pass --out <dir> or set PAPER_JA_VAULT_DIR)"
    )
    lines.append(row(vault_status, "Vault", vault_detail))
    if "compile_check" in r:
        lines.append(row(r["compile_check"]["ok"], "Compile", r["compile_check"]["detail"]))
    return "\n".join(lines)


def run(as_json: bool = False, compile_check: bool = False) -> int:
    report = collect(compile_check)
    # ensure_ascii=True keeps JSON 7-bit clean so Windows PowerShell CP932 pipes never corrupt `\uXXXX` paths.
    print(json.dumps(report, ensure_ascii=True, indent=2) if as_json else format_table(report))
    return 0 if report["ok"] else 1
