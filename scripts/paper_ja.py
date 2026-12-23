#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pymupdf>=1.24.0",
#     "pillow>=10.0.0",
# ]
# ///
"""Unified CLI for Academic Paper Translation v2 (PLaMo + LuaLaTeX PDF + Obsidian Vault)."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path
import re
import sys
import time

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from common import atomic_write_json, configure_utf8_stdio, extract_cell_math_spans, sha256_file  # noqa: E402
from llm_client import LLM_BACKENDS  # noqa: E402
from platform_config import resolve_vault_papers_dir  # noqa: E402


DEFAULT_VAULT_PAPERS = resolve_vault_papers_dir()


def update_vault_index(vault_papers_dir: Path):
    from render_obsidian import update_vault_index as _update_vault_index

    return _update_vault_index(vault_papers_dir)


def cmd_adopt(paper_dir: Path, stem: str, reason: str) -> dict:
    """Adopt a manually edited translation file (`ja/parts/<stem>.ja.txt` or `rebuild/tables-ja/table-<k>.tsv`) after parity checks."""
    from verify_v2 import PLACEHOLDER_RE, _split_paras

    paper_dir = paper_dir.resolve()
    if re.match(r"table(?:-|\d)", stem) or stem.startswith("tables-ja/"):
        tname = Path(stem).name
        if not tname.endswith(".tsv"):
            tname += ".tsv"
        en_tsv = paper_dir / "rebuild/tables" / tname
        ja_tsv = paper_dir / "rebuild/tables-ja" / tname
        if not en_tsv.is_file() or not ja_tsv.is_file():
            raise FileNotFoundError(f"Both {en_tsv} and {ja_tsv} must exist")
        import csv as _csv
        with en_tsv.open("r", encoding="utf-8-sig", newline="") as f:
            r_en = [row for row in _csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]
        with ja_tsv.open("r", encoding="utf-8-sig", newline="") as f:
            r_ja = [row for row in _csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]
        if len(r_en) != len(r_ja):
            raise ValueError(f"Table row count mismatch for {tname}: EN={len(r_en)} vs JA={len(r_ja)}")
        for ri, (re_row, rj_row) in enumerate(zip(r_en, r_ja), 1):
            if len(re_row) != len(rj_row):
                raise ValueError(f"Table col count mismatch for {tname} row {ri}: EN={len(re_row)} vs JA={len(rj_row)}")
            for ci, (ce, cj) in enumerate(zip(re_row, rj_row), 1):
                if Counter(extract_cell_math_spans(ce)) != Counter(extract_cell_math_spans(cj)):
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
            "source_hash": sha256_file(en_tsv),
            "output_hash": sha256_file(ja_tsv),
        }
        atomic_write_json(meta_path, meta)
        return {"adopted": tname, "rows": len(r_ja), "meta": str(meta_path)}

    clean_stem = stem[:-7] if stem.endswith(".ja.txt") else (stem[:-4] if stem.endswith(".txt") else stem)
    en_path = paper_dir / "sections" / f"{clean_stem}.txt"
    ja_path = paper_dir / "ja/parts" / f"{clean_stem}.ja.txt"
    if not en_path.is_file() or not ja_path.is_file():
        raise FileNotFoundError(f"Both {en_path} and {ja_path} must exist")
    en_txt = en_path.read_text(encoding="utf-8-sig")
    ja_txt = ja_path.read_text(encoding="utf-8-sig")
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
        "source_hash": sha256_file(en_path),
        "output_hash": sha256_file(ja_path),
    }
    atomic_write_json(meta_path, meta)
    return {"adopted": clean_stem, "paragraphs": len(ja_p), "meta": str(meta_path)}


def cmd_mark_audited(paper_dir: Path, reviewer: str, note: str = "") -> dict:
    """Stamp `meta/audit.json` with current SHA-256s so `reader_trust` promotes to `high` until any edit (A7)."""
    from paper_ir import auditable_hashes, has_unconverted_tokens, is_tex_source, load_paper_document, math_stamp_valid
    from verify_v2 import verify_paper

    paper_dir = paper_dir.resolve()
    vf = verify_paper(paper_dir, strict=True)
    if not vf["ok"]:
        raise RuntimeError(f"Cannot mark-audited while strict verify fails: {vf['errors']}")
    doc = load_paper_document(paper_dir)
    if not math_stamp_valid(paper_dir):
        if not is_tex_source(paper_dir):
            raise RuntimeError("Cannot mark-audited: PDF-derived paper has no valid meta/math_audit.json (run audit-math)")
        if has_unconverted_tokens(paper_dir):
            raise RuntimeError("Cannot mark-audited: unconverted LaTeX tokens remain")
    tracked_hashes = auditable_hashes(doc.input_hashes)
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
    atomic_write_json(audit_path, payload)
    return {"paper_id": doc.paper_id, "reader_trust": load_paper_document(paper_dir).reader_trust, "stamped_files": len(tracked_hashes), "audit_file": str(audit_path)}


def cmd_build(
    paper_dir: Path,
    vault_papers: Path | None,
    fontsize_pt: float = 9.25,
    punctuation: str = "academic",
    no_pdf: bool = False,
    overwrite_edits: bool = False,
    update_index: bool = True,
    out_dir: Path | None = None,
    md_flavor: str = "obsidian",
) -> dict:
    from paper_ir import load_paper_document
    from render_latex import compile_latex_bundle
    from render_obsidian import write_obsidian_bundle

    t0 = time.time()
    doc = load_paper_document(paper_dir)
    local_out = out_dir.expanduser().resolve() if out_dir is not None else (paper_dir.resolve() / "rebuild/v2")
    local_out.mkdir(parents=True, exist_ok=True)

    pdf_path: Path | None = None
    tex_path: Path | None = None
    latex_info: dict = {"skipped": True}

    if not no_pdf:
        rep = compile_latex_bundle(
            doc,
            build_dir=local_out,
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
        out_dir=local_out,
        pdf_path=pdf_path,
        tex_path=tex_path,
        overwrite_edits=True,
        punctuation=punctuation,
        md_flavor=md_flavor,
    )

    vault_md: Path | None = None
    if vault_papers is not None:
        vault_target = vault_papers.resolve() / doc.paper_id
        vault_md = write_obsidian_bundle(
            doc,
            out_dir=vault_target,
            pdf_path=pdf_path,
            tex_path=tex_path,
            overwrite_edits=overwrite_edits,
            punctuation=punctuation,
            md_flavor=md_flavor,
        )
        if update_index:
            update_vault_index(vault_papers.resolve())

    return {
        "paper_id": doc.paper_id,
        "title_ja": doc.title_ja,
        "backend": doc.backend,
        "reader_trust": doc.reader_trust,
        "equations": len(doc.equations),
        "inline_math": len(doc.inline_math),
        "tables": len(doc.tables),
        "figures": len(doc.figures),
        "local_md": str(local_md),
        "vault_md": str(vault_md) if vault_md else None,
        "latex": latex_info,
        "elapsed_sec": round(time.time() - t0, 2),
    }


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tex = sub.add_parser("ingest-tex", help="Ingest .tex source directly into Paper IR")
    p_tex.add_argument("main_tex", type=Path)
    p_tex.add_argument("paper_dir", type=Path)

    p_ex = sub.add_parser("extract", help="Extract PDF blocks, auto-resolved math, and Vision contact sheets")
    p_ex.add_argument("pdf", type=Path)
    p_ex.add_argument("draft_dir", type=Path)

    p_ex.add_argument("--check-arxiv", action="store_true", help="Send the title to export.arxiv.org")

    p_af = sub.add_parser("auto-fill", help="Auto-draft unresolved PDF math candidates and numbered equations via Vision")
    p_af.add_argument("draft_dir", type=Path)
    p_af.add_argument("--model", default="claude-sonnet-5-6")
    p_af.add_argument("--workers", type=int, default=3)

    p_ca = sub.add_parser("check-arxiv", help="Look for public arXiv TeX source (sends the title to arXiv)")
    p_ca.add_argument("pdf", type=Path)

    p_ap = sub.add_parser("apply", help="Apply resolved math-map, equations, and splits to paper dir")
    p_ap.add_argument("draft_dir", type=Path)
    p_ap.add_argument("paper_dir", type=Path)
    p_ap.add_argument("--map", required=True, type=Path)
    p_ap.add_argument("--equations", type=Path, default=None)
    p_ap.add_argument("--sections", type=Path, default=None)
    p_ap.add_argument("--title", default="", help="Japanese paper title for hub.title")
    p_ap.add_argument("--citation", default="", help="Bibliographic citation line")
    p_ap.add_argument("--force", action="store_true")

    p_tr = sub.add_parser("translate", help="Translate via PLaMo (official API or local GGUF), verify, and build outputs")
    p_tr.add_argument("paper_dir", type=Path)
    p_tr.add_argument("--retranslate", action="store_true", help="Back up and retranslate existing translations")
    p_tr.add_argument("--out", type=Path, default=None, help="Output folder for paper.ja.pdf and paper.ja.md (skips default Vault unless --vault-dir is also passed)")
    p_tr.add_argument("--vault-papers", "--vault-dir", "--obsidian-vault", dest="vault_papers", type=Path, default=None)
    p_tr.add_argument("--no-vault", action="store_true")
    p_tr.add_argument("--fontsize-pt", type=float, default=9.25)
    p_tr.add_argument("--punctuation", choices=("academic", "ja"), default="academic", help="Japanese prose punctuation: academic (，．) or ja (、。)")
    p_tr.add_argument("--md-flavor", choices=("obsidian", "gfm"), default="obsidian", help="Markdown flavor: obsidian (callouts) or gfm (standard GitHub-flavored Markdown)")
    p_tr.add_argument("--no-pdf", action="store_true")
    p_tr.add_argument("--overwrite-edits", action="store_true")

    p_tr.add_argument("--backend", choices=("auto", "local", "api"), default=None, help="default: $PLAMO_BACKEND or local")
    p_tr.add_argument("--gguf", type=Path, default=None)
    p_tr.add_argument("--api-model", default=None, help="default: $PLAMO_API_MODEL, settings, then the trial model")

    p_tr.add_argument("--jobs", type=int, default=None, help="parallel files (official API only; default 4)")
    p_tr.add_argument("--auto-glossary", action="store_true",
                      help="Draft rebuild/glossary.json first when it does not exist")

    p_aud = sub.add_parser("audit", help="Patch-only LLM audit with cross-vendor verification (audit_paper.py)")
    p_aud.add_argument("paper_dir", type=Path)
    for opt in ("--llm", "--model", "--verifier-llm", "--verifier-model", "--mode"):
        p_aud.add_argument(opt, default=None)
    p_aud.add_argument("--shards", type=int, default=None)
    p_aud.add_argument("--max-repair-rounds", type=int, default=None)
    for opt in ("--apply-minor", "--dry-run", "--stamp"):
        p_aud.add_argument(opt, action="store_true")

    p_am = sub.add_parser("audit-math", help="Check PDF-derived math against page images (audit_math.py)")
    p_am.add_argument("paper_dir", type=Path)
    p_am.add_argument("--model", default=None)
    for opt in ("--dry-run", "--verify-tex-tags", "--no-cache"):
        p_am.add_argument(opt, action="store_true")

    p_ag = sub.add_parser("auto-glossary", help="Draft rebuild/glossary.json with an LLM (quote-verified)")
    p_ag.add_argument("paper_dir", type=Path)
    p_ag.add_argument("--llm", choices=LLM_BACKENDS + ("auto",), default=None)
    p_ag.add_argument("--model", default=None)
    p_ag.add_argument("--dry-run", action="store_true")

    p_vf = sub.add_parser("verify", help="Run mechanical alignment, anti-compression, math, and render checks")
    p_vf.add_argument("paper_dir", type=Path)
    p_vf.add_argument("--strict", action="store_true")

    p_ad = sub.add_parser("adopt", help="Adopt a manually fixed ja/parts/<stem>.ja.txt with parity check")
    p_ad.add_argument("paper_dir", type=Path)
    p_ad.add_argument("stem")
    p_ad.add_argument("--reason", required=True)

    p_au = sub.add_parser("mark-audited", help="Record hash-bound audit stamp to promote reader_trust to high")
    p_au.add_argument("paper_dir", type=Path)
    p_au.add_argument("--reviewer", required=True)
    p_au.add_argument("--note", default="")

    p_build = sub.add_parser("build", help="Build Markdown + LuaLaTeX PDF")
    p_build.add_argument("paper_dir", type=Path)
    p_build.add_argument("--out", type=Path, default=None, help="Output folder for paper.ja.pdf and paper.ja.md (skips default Vault unless --vault-dir is also passed)")
    p_build.add_argument("--vault-papers", "--vault-dir", "--obsidian-vault", dest="vault_papers", type=Path, default=None)
    p_build.add_argument("--no-vault", action="store_true")
    p_build.add_argument("--fontsize-pt", type=float, default=9.25)
    p_build.add_argument("--punctuation", choices=("academic", "ja"), default="academic", help="Japanese prose punctuation: academic (，．) or ja (、。)")
    p_build.add_argument("--md-flavor", choices=("obsidian", "gfm"), default="obsidian", help="Markdown flavor: obsidian (callouts) or gfm (standard GitHub-flavored Markdown)")
    p_build.add_argument("--no-pdf", action="store_true")
    p_build.add_argument("--overwrite-edits", action="store_true")

    p_sync = sub.add_parser("sync-all", help="Build & sync existing papers into Obsidian Vault")
    p_sync.add_argument("papers_root", type=Path)
    p_sync.add_argument("--ids", default="")
    p_sync.add_argument("--vault-papers", "--vault-dir", "--obsidian-vault", dest="vault_papers", type=Path, default=DEFAULT_VAULT_PAPERS)
    p_sync.add_argument("--fontsize-pt", type=float, default=9.25)
    p_sync.add_argument("--punctuation", choices=("academic", "ja"), default="academic", help="Japanese prose punctuation: academic (，．) or ja (、。)")
    p_sync.add_argument("--md-flavor", choices=("obsidian", "gfm"), default="obsidian", help="Markdown flavor: obsidian (callouts) or gfm (standard GitHub-flavored Markdown)")
    p_sync.add_argument("--no-pdf", action="store_true")
    p_sync.add_argument("--overwrite-edits", action="store_true")

    p_doc = sub.add_parser("doctor", help="Check Python, TeX, backends, audit CLIs and the vault path")
    p_doc.add_argument("--json", action="store_true")
    p_doc.add_argument("--compile-check", "--smoke-pdf", dest="compile_check", action="store_true", help="Compile one test page (up to 600s)")

    configure_utf8_stdio()
    args = ap.parse_args(argv)

    if args.cmd == "doctor":
        import doctor

        return doctor.run(as_json=args.json, compile_check=args.compile_check)

    if args.cmd == "ingest-tex":
        from arxiv_tex_ingest import ingest_tex_to_paper

        print(json.dumps(ingest_tex_to_paper(args.main_tex, args.paper_dir), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "extract":
        from math_extract_v2 import extract_v2_candidates

        res = extract_v2_candidates(args.pdf, args.draft_dir, check_arxiv=args.check_arxiv)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "auto-fill":
        from audit_math import auto_fill_draft

        res = auto_fill_draft(args.draft_dir, model=args.model, workers=args.workers)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "check-arxiv":
        from math_extract_v2 import arxiv_tip, check_arxiv_source

        hit = check_arxiv_source(args.pdf)
        print(arxiv_tip(hit) if hit else "no arXiv candidate")
        return 0

    if args.cmd == "apply":
        from math_extract_v2 import apply_v2_draft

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

    if args.cmd == "audit":
        import audit_paper

        forwarded = [str(args.paper_dir)]
        for name in ("llm", "model", "verifier_llm", "verifier_model", "mode", "shards", "max_repair_rounds"):
            value = getattr(args, name)
            if value is not None:
                forwarded += ["--" + name.replace("_", "-"), str(value)]
        forwarded += ["--" + name.replace("_", "-") for name in ("apply_minor", "dry_run", "stamp")
                      if getattr(args, name)]
        return audit_paper.main(forwarded)

    if args.cmd == "audit-math":
        import audit_math

        forwarded = [str(args.paper_dir)] + (["--model", args.model] if args.model else [])
        forwarded += ["--" + n.replace("_", "-") for n in ("dry_run", "verify_tex_tags", "no_cache") if getattr(args, n)]
        return audit_math.main(forwarded)

    if args.cmd == "auto-glossary":
        from auto_glossary import generate_glossary

        res = generate_glossary(args.paper_dir, backend=args.llm, model=args.model, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "verify":
        from verify_v2 import verify_paper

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
        vp = None if args.no_vault else (args.vault_papers if args.vault_papers is not None else (None if args.out is not None else DEFAULT_VAULT_PAPERS))
        res = cmd_build(
            args.paper_dir,
            vp,
            fontsize_pt=args.fontsize_pt,
            punctuation=args.punctuation,
            no_pdf=args.no_pdf,
            overwrite_edits=args.overwrite_edits,
            out_dir=args.out,
            md_flavor=args.md_flavor,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "translate":
        from auto_glossary import generate_glossary, load_glossary_data
        from plamo_translate import translate_paper
        from verify_v2 import verify_paper

        if args.auto_glossary and not load_glossary_data(args.paper_dir / "rebuild/glossary.json")[0]:
            ag_res = generate_glossary(args.paper_dir)
            print(f"[auto-glossary] {len(ag_res['accepted'])} terms -> {ag_res['glossary']}", file=sys.stderr)
        tr_res = translate_paper(args.paper_dir, prefer_size="8b", target_words=900, retranslate=args.retranslate,
                                 backend=args.backend, gguf=args.gguf, api_model=args.api_model, jobs=args.jobs)
        vf_res = verify_paper(args.paper_dir, strict=True)
        if not vf_res["ok"]:
            print(json.dumps({"translation": tr_res, "verify": vf_res}, ensure_ascii=False, indent=2))
            return 1
        vp = None if args.no_vault else (args.vault_papers if args.vault_papers is not None else (None if args.out is not None else DEFAULT_VAULT_PAPERS))
        b_res = cmd_build(
            args.paper_dir,
            vp,
            fontsize_pt=args.fontsize_pt,
            punctuation=args.punctuation,
            no_pdf=args.no_pdf,
            overwrite_edits=args.overwrite_edits,
            out_dir=args.out,
            md_flavor=args.md_flavor,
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
                    args.vault_papers,
                    fontsize_pt=args.fontsize_pt,
                    punctuation=args.punctuation,
                    no_pdf=args.no_pdf,
                    overwrite_edits=args.overwrite_edits,
                    update_index=False,
                    md_flavor=args.md_flavor,
                )
                results.append(r)
                print(f"[OK] {pdir.name} ({r['elapsed_sec']}s)", file=sys.stderr)
            except Exception as exc:
                failures.append({"paper_id": pdir.name, "error": str(exc)})
                print(f"[FAIL] {pdir.name}: {exc}", file=sys.stderr)
        if results:
            update_vault_index(args.vault_papers.resolve())
        print(json.dumps({"built": len(results), "failed": failures}, ensure_ascii=False, indent=2))
        return 1 if failures else 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
