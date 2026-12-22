#!/usr/bin/env python3
"""Unified CLI for paper-translate-ja (PDF/TeX -> Academic Japanese LuaLaTeX PDF & Markdown)."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

from arxiv_tex_ingest import ingest_tex_to_paper
from math_extract_v2 import apply_v2_draft, extract_v2_candidates
from paper_ir import Block, PaperDocument, load_paper_document
from plamo_translate import discover_llama_server, discover_plamo_gguf, translate_paper
from render_latex import compile_latex_bundle, find_lualatex
from render_obsidian import update_vault_index, write_obsidian_bundle
from verify_v2 import PLACEHOLDER_RE, _extract_cell_math_spans, _split_paras, verify_paper


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _detect_ram_gb() -> float | None:
    try:
        sysname = platform.system()
        if sysname == "Darwin":
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip()
            return round(int(out) / (1024**3), 1)
        if sysname == "Linux":
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ln.startswith("MemTotal:"):
                    kb = int(ln.split()[1])
                    return round(kb / (1024**2), 1)
        if sysname == "Windows":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / (1024**3), 1)
    except Exception:
        return None
    return None


def _detect_gpu() -> str:
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return "Apple Silicon (Metal)"
    nv = shutil.which("nvidia-smi")
    if nv:
        try:
            out = subprocess.check_output(
                [nv, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                text=True,
                timeout=5,
            ).strip()
            if out:
                return f"NVIDIA ({out.splitlines()[0]})"
        except Exception:
            pass
    return "CPU / integrated"


def cmd_doctor(smoke_pdf: bool = False) -> dict:
    """Inspect OS, RAM/GPU, Python deps, LuaLaTeX + Japanese packages, PLaMo, and skill installation."""
    py_deps: dict[str, bool] = {}
    for mod in ("pymupdf", "PIL", "pylatexenc"):
        try:
            __import__(mod)
            py_deps[mod] = True
        except Exception:
            py_deps[mod] = False

    lualatex = find_lualatex()
    tex_packages: dict[str, bool] = {}
    if lualatex is not None:
        kpse = lualatex.parent / ("kpsewhich.exe" if os.name == "nt" else "kpsewhich")
        kpse_bin = str(kpse) if kpse.is_file() else (shutil.which("kpsewhich") or "")
        for pkg in ("jlreq.cls", "luatexja.sty", "unicode-math.sty", "adjustbox.sty", "booktabs.sty", "HaranoAjiMincho-Regular.otf"):
            if not kpse_bin:
                tex_packages[pkg] = False
                continue
            r = subprocess.run([kpse_bin, pkg], capture_output=True, text=True)
            tex_packages[pkg] = (r.returncode == 0 and bool(r.stdout.strip()))

    plamo_server = None
    try:
        plamo_server = str(discover_llama_server())
    except Exception:
        pass
    plamo_gguf_8b = None
    plamo_gguf_2b = None
    try:
        plamo_gguf_8b = str(discover_plamo_gguf("8b"))
    except Exception:
        pass
    try:
        plamo_gguf_2b = str(discover_plamo_gguf("2b"))
    except Exception:
        pass
    has_plamo_api_key = bool(os.environ.get("PLAMO_API_KEY", "").strip())

    ram_gb = _detect_ram_gb()
    gpu = _detect_gpu()

    if plamo_server and plamo_gguf_8b:
        rec = "local_plamo_8b (ready)"
    elif plamo_server and plamo_gguf_2b:
        rec = "local_plamo_2b (ready)"
    elif has_plamo_api_key:
        rec = "plamo_api (ready)"
    elif ram_gb is not None and ram_gb >= 12.0:
        rec = "install_local_plamo_8b_or_use_claude_direct"
    elif ram_gb is not None and ram_gb >= 8.0:
        rec = "install_local_plamo_2b_or_plamo_api_or_claude_direct"
    else:
        rec = "plamo_api_or_claude_direct"

    claude_skill = Path.home() / ".claude/skills/paper-translate-ja/SKILL.md"
    agents_skill = Path.home() / ".agents/skills/paper-translate-ja/SKILL.md"

    smoke_result: dict | None = None
    if smoke_pdf:
        if lualatex is None:
            smoke_result = {"ok": False, "error": "lualatex not found"}
        else:
            doc = PaperDocument(
                paper_id="doctor-smoke",
                root=Path("."),
                title_ja="環境診断テスト，および日本語組版の確認",
                title_en="Environment Smoke Test",
                authors="paper-translate-ja",
                year=str(date.today().year),
                citation="paper-translate-ja smoke test.",
                doi="",
                arxiv_id="",
                source_pdf=None,
                backend="doctor",
                model="doctor",
                reader_trust="machine_checked",
                audit_level="machine_checked",
                front_matter_blocks=[],
                abstract_blocks=[Block(kind="paragraph", text="要旨では、数式⟦IM:im1⟧と全角句読点の組版を確認する。")],
                body_blocks=[
                    Block(kind="heading", text="1. はじめに", level=2),
                    Block(kind="paragraph", text="日本語組版と数式 $x^2 + y^2 = z^2$ が正しく出力されることを確認する。"),
                ],
                reference_blocks=[Block(kind="verbatim_ref", text="1. Vickrey, W. S. (1969). Congestion theory and transport investment. AER.")],
                footnotes={},
                equations={},
                inline_math={"im1": r"\alpha + \beta = \gamma"},
                tables={},
                figures={},
                symbols=[],
                missing_assets=[],
                unreferenced_parts=[],
                input_hashes={},
            )
            with tempfile.TemporaryDirectory(prefix="ptja-smoke-") as td:
                rep = compile_latex_bundle(doc, Path(td), punctuation="academic")
                smoke_result = {
                    "ok": rep.ok,
                    "missing_chars": len(rep.missing_chars),
                    "overfull_boxes": rep.overfull_boxes,
                    "errors": rep.errors[:5],
                }

    core_ready = all(py_deps.values()) and lualatex is not None and (not tex_packages or all(tex_packages.values()))
    if smoke_result is not None:
        core_ready = core_ready and bool(smoke_result.get("ok"))

    return {
        "ok": core_ready,
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": sys.version.split()[0],
        "ram_gb": ram_gb,
        "gpu": gpu,
        "python_deps": py_deps,
        "lualatex": str(lualatex) if lualatex else None,
        "tex_packages": tex_packages,
        "plamo": {
            "llama_server": plamo_server,
            "gguf_8b": plamo_gguf_8b,
            "gguf_2b": plamo_gguf_2b,
            "api_key_set": has_plamo_api_key,
            "recommended_mode": rec,
        },
        "skills_installed": {
            "claude_code": claude_skill.is_file(),
            "agents_shared": agents_skill.is_file(),
        },
        "smoke_pdf": smoke_result,
    }


def cmd_adopt(paper_dir: Path, stem: str, reason: str) -> dict:
    """Adopt a manually or AI-translated file (`ja/parts/<stem>.ja.txt` or `rebuild/tables-ja/table-<k>.tsv`)."""
    paper_dir = paper_dir.resolve()
    if stem.startswith("table-") or stem.startswith("tables-ja/"):
        tname = Path(stem).name
        if not tname.endswith(".tsv"):
            tname += ".tsv"
        en_tsv = paper_dir / "rebuild/tables" / tname
        ja_tsv = paper_dir / "rebuild/tables-ja" / tname
        if not en_tsv.is_file() or not ja_tsv.is_file():
            raise FileNotFoundError(f"Both {en_tsv} and {ja_tsv} must exist")
        with en_tsv.open("r", encoding="utf-8", newline="") as f:
            r_en = [row for row in csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]
        with ja_tsv.open("r", encoding="utf-8", newline="") as f:
            r_ja = [row for row in csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]
        if len(r_en) != len(r_ja):
            raise ValueError(f"Table row count mismatch for {tname}: EN={len(r_en)} vs JA={len(r_ja)}")
        for ri, (re_row, rj_row) in enumerate(zip(r_en, r_ja), 1):
            if len(re_row) != len(rj_row):
                raise ValueError(f"Table col count mismatch for {tname} row {ri}: EN={len(re_row)} vs JA={len(rj_row)}")
            for ci, (ce, cj) in enumerate(zip(re_row, rj_row), 1):
                if Counter(_extract_cell_math_spans(ce)) != Counter(_extract_cell_math_spans(cj)):
                    raise ValueError(f"Table math mismatch for {tname} r{ri}c{ci}: EN={ce!r} vs JA={cj!r}")
                if Counter(PLACEHOLDER_RE.findall(ce)) != Counter(PLACEHOLDER_RE.findall(cj)):
                    raise ValueError(f"Table placeholder mismatch for {tname} r{ri}c{ci}")
        meta_path = Path(str(ja_tsv) + ".meta.json")
        meta = {
            "version": 2,
            "backend": "manual",
            "model": "manual",
            "result": "manual",
            "reason": reason.strip(),
            "date": str(date.today()),
            "source_hash": _sha256_file(en_tsv),
            "output_hash": _sha256_file(ja_tsv),
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"adopted": tname, "rows": len(r_ja), "meta": str(meta_path)}

    clean_stem = stem[:-7] if stem.endswith(".ja.txt") else (stem[:-4] if stem.endswith(".txt") else stem)
    en_path = paper_dir / "sections" / f"{clean_stem}.txt"
    ja_path = paper_dir / "ja/parts" / f"{clean_stem}.ja.txt"
    if not en_path.is_file() or not ja_path.is_file():
        raise FileNotFoundError(f"Both {en_path} and {ja_path} must exist")
    en_txt = en_path.read_text(encoding="utf-8")
    ja_txt = ja_path.read_text(encoding="utf-8")
    en_p = _split_paras(en_txt)
    ja_p = _split_paras(ja_txt)
    if len(en_p) != len(ja_p):
        raise ValueError(f"Paragraph count mismatch for {clean_stem}: EN={len(en_p)} vs JA={len(ja_p)}")
    en_ph = Counter(PLACEHOLDER_RE.findall(en_txt))
    ja_ph = Counter(PLACEHOLDER_RE.findall(ja_txt))
    if en_ph != ja_ph:
        raise ValueError(f"Placeholder mismatch for {clean_stem}: EN={dict(en_ph)} vs JA={dict(ja_ph)}")
    meta_path = Path(str(ja_path) + ".meta.json")
    meta = {
        "version": 2,
        "backend": "manual",
        "model": "manual",
        "result": "manual",
        "reason": reason.strip(),
        "date": str(date.today()),
        "source_hash": _sha256_file(en_path),
        "output_hash": _sha256_file(ja_path),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"adopted": clean_stem, "paragraphs": len(ja_p), "meta": str(meta_path)}


def _audit_tracked_hashes(input_hashes: dict[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in input_hashes.items()
        if k.startswith(("sections/", "ja/parts/", "rebuild/tables/table-", "rebuild/tables-ja/table-", "figures/"))
        or k in ("rebuild/equations.json", "rebuild/inline-math.json", "meta/page_map.json", "meta/structure.json")
    }


def cmd_mark_audited(paper_dir: Path, reviewer: str, note: str = "") -> dict:
    """Stamp `meta/audit.json` with current SHA-256s so `reader_trust` promotes to `high` until any edit."""
    paper_dir = paper_dir.resolve()
    vf = verify_paper(paper_dir, strict=True)
    if not vf["ok"]:
        raise RuntimeError(f"Cannot mark-audited while strict verify fails: {vf['errors']}")
    doc = load_paper_document(paper_dir)
    tracked_hashes = _audit_tracked_hashes(doc.input_hashes)
    if not tracked_hashes:
        raise RuntimeError("No translated parts found to stamp")
    audit_path = paper_dir / "meta/audit.json"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 2,
        "reviewer": reviewer.strip(),
        "date": str(date.today()),
        "note": note.strip(),
        "hashes": tracked_hashes,
    }
    audit_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"paper_id": doc.paper_id, "reader_trust": "high", "stamped_files": len(tracked_hashes), "audit_file": str(audit_path)}


def _resolve_vault_papers(cli_vault: Path | None) -> Path | None:
    if cli_vault is not None:
        return cli_vault.expanduser().resolve()
    env_v = os.environ.get("PAPER_TRANSLATE_OBSIDIAN_VAULT", "").strip()
    if env_v:
        return Path(env_v).expanduser().resolve()
    return None


def cmd_build(
    paper_dir: Path,
    out_dir: Path | None = None,
    vault_papers: Path | None = None,
    fontsize_pt: float = 9.25,
    punctuation: str = "academic",
    no_pdf: bool = False,
    overwrite_edits: bool = False,
) -> dict:
    t0 = time.time()
    doc = load_paper_document(paper_dir)
    target_out = (out_dir.expanduser().resolve() if out_dir is not None else (paper_dir.resolve() / "output"))
    target_out.mkdir(parents=True, exist_ok=True)

    pdf_path: Path | None = None
    tex_path: Path | None = None
    latex_info: dict = {"skipped": True}

    if not no_pdf:
        rep = compile_latex_bundle(
            doc,
            build_dir=target_out,
            columns=1,
            fontsize_pt=fontsize_pt,
            punctuation=punctuation,
        )
        tex_path = rep.tex_path
        pdf_path = rep.pdf_path
        latex_info = {
            "ok": rep.ok,
            "pdf": str(rep.pdf_path) if rep.pdf_path else None,
            "tex": str(rep.tex_path),
            "errors": rep.errors,
            "missing_chars_count": len(rep.missing_chars),
            "missing_chars_sample": rep.missing_chars[:5],
            "overfull_boxes": rep.overfull_boxes,
            "undefined_refs": rep.undefined_refs,
        }
        if not rep.ok:
            raise RuntimeError(f"LuaLaTeX compile/character gate failed for {doc.paper_id}: {rep.errors[:5]}")

    local_md = write_obsidian_bundle(
        doc,
        out_dir=target_out,
        pdf_path=pdf_path,
        tex_path=tex_path,
        overwrite_edits=True,
        punctuation=punctuation,
    )

    vault_md: Path | None = None
    resolved_vault = _resolve_vault_papers(vault_papers)
    if resolved_vault is not None:
        vault_target = resolved_vault / doc.paper_id
        vault_md = write_obsidian_bundle(
            doc,
            out_dir=vault_target,
            pdf_path=pdf_path,
            tex_path=tex_path,
            overwrite_edits=overwrite_edits,
            punctuation=punctuation,
        )
        update_vault_index(resolved_vault)

    return {
        "paper_id": doc.paper_id,
        "title_ja": doc.title_ja,
        "backend": doc.backend,
        "reader_trust": doc.reader_trust,
        "equations": len(doc.equations),
        "inline_math": len(doc.inline_math),
        "tables": len(doc.tables),
        "figures": len(doc.figures),
        "output_dir": str(target_out),
        "output_md": str(local_md),
        "vault_md": str(vault_md) if vault_md else None,
        "latex": latex_info,
        "elapsed_sec": round(time.time() - t0, 2),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Diagnose OS, Python deps, LuaLaTeX/TinyTeX, PLaMo, and skill setup")
    p_doc.add_argument("--smoke-pdf", action="store_true", help="Compile a 1-page Japanese+math smoke test PDF")

    p_tex = sub.add_parser("ingest-tex", help="Ingest .tex source directly into Paper IR")
    p_tex.add_argument("main_tex", type=Path)
    p_tex.add_argument("paper_dir", type=Path)

    p_ex = sub.add_parser("extract", help="Extract PDF blocks, auto-resolved math, and Vision contact sheets")
    p_ex.add_argument("pdf", type=Path)
    p_ex.add_argument("draft_dir", type=Path)

    p_ap = sub.add_parser("apply", help="Apply resolved math-map, equations, and splits to paper dir")
    p_ap.add_argument("draft_dir", type=Path)
    p_ap.add_argument("paper_dir", type=Path)
    p_ap.add_argument("--map", required=True, type=Path)
    p_ap.add_argument("--equations", type=Path, default=None)
    p_ap.add_argument("--sections", type=Path, default=None)
    p_ap.add_argument("--title", default="", help="Japanese paper title for hub.title")
    p_ap.add_argument("--citation", default="", help="Bibliographic citation line")
    p_ap.add_argument("--force", action="store_true")

    p_tr = sub.add_parser("translate", help="Translate via PLaMo (local 8B/2B or API), verify, and build outputs")
    p_tr.add_argument("paper_dir", type=Path)
    p_tr.add_argument("--backend", choices=("auto", "local", "api"), default="auto")
    p_tr.add_argument("--size", choices=("8b", "2b"), default="8b")
    p_tr.add_argument("--retranslate", action="store_true", help="Back up and retranslate existing translations")
    p_tr.add_argument("--out", type=Path, default=None, help="Output folder for paper.ja.pdf and paper.ja.md (default: <paper_dir>/output)")
    p_tr.add_argument("--obsidian-vault", type=Path, default=None, help="Optional Obsidian Vault papers/ folder to sync")
    p_tr.add_argument("--fontsize-pt", type=float, default=9.25)
    p_tr.add_argument("--punctuation", choices=("academic", "ja"), default="academic", help="Japanese prose punctuation: academic (，．) or ja (、。)")
    p_tr.add_argument("--no-pdf", action="store_true")
    p_tr.add_argument("--overwrite-edits", action="store_true")

    p_vf = sub.add_parser("verify", help="Run mechanical alignment, anti-compression, math, and render checks")
    p_vf.add_argument("paper_dir", type=Path)
    p_vf.add_argument("--strict", action="store_true")

    p_ad = sub.add_parser("adopt", help="Adopt a translated ja/parts/<stem>.ja.txt or table-<k>.tsv with parity check")
    p_ad.add_argument("paper_dir", type=Path)
    p_ad.add_argument("stem")
    p_ad.add_argument("--reason", required=True)

    p_au = sub.add_parser("mark-audited", help="Record hash-bound audit stamp to promote reader_trust to high")
    p_au.add_argument("paper_dir", type=Path)
    p_au.add_argument("--reviewer", required=True)
    p_au.add_argument("--note", default="")

    p_build = sub.add_parser("build", help="Build Markdown + LuaLaTeX PDF into --out (and optional Obsidian Vault)")
    p_build.add_argument("paper_dir", type=Path)
    p_build.add_argument("--out", type=Path, default=None, help="Output folder (default: <paper_dir>/output)")
    p_build.add_argument("--obsidian-vault", type=Path, default=None, help="Optional Obsidian Vault papers/ folder to sync")
    p_build.add_argument("--fontsize-pt", type=float, default=9.25)
    p_build.add_argument("--punctuation", choices=("academic", "ja"), default="academic", help="Japanese prose punctuation: academic (，．) or ja (、。)")
    p_build.add_argument("--no-pdf", action="store_true")
    p_build.add_argument("--overwrite-edits", action="store_true")

    p_sync = sub.add_parser("sync-all", help="Build & sync all translated papers under a workspace root")
    p_sync.add_argument("papers_root", type=Path)
    p_sync.add_argument("--ids", default="")
    p_sync.add_argument("--obsidian-vault", type=Path, default=None)
    p_sync.add_argument("--fontsize-pt", type=float, default=9.25)
    p_sync.add_argument("--punctuation", choices=("academic", "ja"), default="academic")
    p_sync.add_argument("--no-pdf", action="store_true")
    p_sync.add_argument("--overwrite-edits", action="store_true")

    args = ap.parse_args(argv)

    if args.cmd == "doctor":
        res = cmd_doctor(smoke_pdf=args.smoke_pdf)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "ingest-tex":
        print(json.dumps(ingest_tex_to_paper(args.main_tex, args.paper_dir), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "extract":
        print(json.dumps(extract_v2_candidates(args.pdf, args.draft_dir), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "apply":
        res = apply_v2_draft(
            args.draft_dir,
            args.paper_dir,
            map_path=args.map,
            equations_path=args.equations,
            sections_path=args.sections,
            title_ja=args.title,
            citation=args.citation,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "verify":
        res = verify_paper(args.paper_dir, strict=args.strict)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    if args.cmd == "adopt":
        print(json.dumps(cmd_adopt(args.paper_dir, args.stem, args.reason), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "mark-audited":
        print(json.dumps(cmd_mark_audited(args.paper_dir, args.reviewer, args.note), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "build":
        res = cmd_build(
            args.paper_dir,
            out_dir=args.out,
            vault_papers=args.obsidian_vault,
            fontsize_pt=args.fontsize_pt,
            punctuation=args.punctuation,
            no_pdf=args.no_pdf,
            overwrite_edits=args.overwrite_edits,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "translate":
        tr_res = translate_paper(
            args.paper_dir,
            prefer_size=args.size,
            target_words=900,
            retranslate=args.retranslate,
            backend=args.backend,
        )
        vf_res = verify_paper(args.paper_dir, strict=True)
        if not vf_res["ok"]:
            print(json.dumps({"translation": tr_res, "verify": vf_res}, ensure_ascii=False, indent=2))
            return 1
        b_res = cmd_build(
            args.paper_dir,
            out_dir=args.out,
            vault_papers=args.obsidian_vault,
            fontsize_pt=args.fontsize_pt,
            punctuation=args.punctuation,
            no_pdf=args.no_pdf,
            overwrite_edits=args.overwrite_edits,
        )
        print(json.dumps({"translation": tr_res, "verify": vf_res, "build": b_res}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sync-all":
        wanted = {s.strip() for s in args.ids.split(",") if s.strip()}
        results, failures = [], []
        for pdir in sorted(args.papers_root.iterdir()):
            if not pdir.is_dir() or pdir.name.startswith("_") or (wanted and pdir.name not in wanted):
                continue
            if not (pdir / "ja/parts").is_dir() or not list((pdir / "ja/parts").glob("*.ja.txt")):
                continue
            try:
                r = cmd_build(
                    pdir,
                    vault_papers=args.obsidian_vault,
                    fontsize_pt=args.fontsize_pt,
                    punctuation=args.punctuation,
                    no_pdf=args.no_pdf,
                    overwrite_edits=args.overwrite_edits,
                )
                results.append(r)
                print(f"[OK] {pdir.name} ({r['elapsed_sec']}s)", file=sys.stderr)
            except Exception as exc:
                failures.append({"paper_id": pdir.name, "error": str(exc)})
                print(f"[FAIL] {pdir.name}: {exc}", file=sys.stderr)
        print(json.dumps({"built": len(results), "failed": failures}, ensure_ascii=False, indent=2))
        return 1 if failures else 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
