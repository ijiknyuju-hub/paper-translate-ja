#!/usr/bin/env python3
"""Comprehensive regression suite for Paper Translation v2 (verifying C1-C7, M1-M9, and all 34 papers)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
SCRIPTS_DIR = _HERE.parent / "scripts" if (_HERE.parent / "scripts").is_dir() else _HERE
for _p in (_HERE, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from arxiv_tex_ingest import ingest_tex_to_paper
import common
import llm_client
import platform_config
from test_audit_math import stamp_math
from math_extract_v2 import classify_glyph_char_and_style, crosscheck_latex_against_raw, try_auto_resolve_simple_inline
from paper_ir import is_reference_stem, load_paper_document
from plamo_translate import translate_paper
from render_latex import compile_latex_bundle, render_latex_document
from render_obsidian import _sanitize_inline_for_gfm_cell, render_obsidian_markdown, write_obsidian_bundle


def test_c1_existing_translation_protection() -> None:
    """C1: translate_paper must refuse to overwrite legacy/meta-less translations without retranslate=True."""
    with tempfile.TemporaryDirectory() as tmp:
        pdir = Path(tmp) / "legacy_paper"
        (pdir / "sections").mkdir(parents=True)
        (pdir / "ja/parts").mkdir(parents=True)
        (pdir / "sections/01-intro.txt").write_text("Hello world.\n", encoding="utf-8")
        (pdir / "ja/parts/01-intro.ja.txt").write_text("既存の監査済み訳文。\n", encoding="utf-8")

        try:
            translate_paper(pdir, retranslate=False)
            raise AssertionError("C1 failed: expected RuntimeError protecting meta-less legacy translation")
        except RuntimeError as exc:
            assert "--retranslate" in str(exc)

        # Also test v1 meta (no version=2)
        (pdir / "ja/parts/01-intro.ja.txt.meta.json").write_text(
            json.dumps({"result": "ok", "backend": "agy"}), encoding="utf-8"
        )
        try:
            translate_paper(pdir, retranslate=False)
            raise AssertionError("C1 failed: expected RuntimeError protecting v1 audited translation")
        except RuntimeError as exc:
            assert "--retranslate" in str(exc)


def test_c2_provenance_honest_trust() -> None:
    """C2 & M7: v2 PLaMo output must downgrade stale `reader_trust: high` to `machine_checked`."""
    eval_dir = SCRIPTS_DIR.parent / "eval/ke2022-plamo-eval"
    if eval_dir.is_dir():
        doc = load_paper_document(eval_dir)
        assert doc.backend == "plamo", f"expected plamo backend, got {doc.backend}"
        assert doc.reader_trust == "machine_checked", f"expected machine_checked trust, got {doc.reader_trust}"


def test_c3_preference_not_reference() -> None:
    """C3: 'preference' stems must never match bibliography filter."""
    assert not is_reference_stem("02-preference", set())
    assert not is_reference_stem("time-preferences-model", set())
    assert is_reference_stem("99-references", set())
    assert is_reference_stem("c12-references", set())
    assert is_reference_stem("bibliography", set())


def test_c4_font_style_separation() -> None:
    """C4: txsy/cmsy calligraphic N and bold N must never auto-resolve to plain italic N."""
    ch_it, st_it = classify_glyph_char_and_style("N", "NimbusRomNo9L-ReguItal")
    ch_cal, st_cal = classify_glyph_char_and_style("N", "txsy")
    ch_bold, st_bold = classify_glyph_char_and_style("𝐍", "CMBX10")
    assert st_it == "italic"
    assert st_cal == "cal"
    assert st_bold == "bold"

    assert try_auto_resolve_simple_inline("N:italic:base", [{"ch": ch_it, "style": st_it, "role": "base", "top_bar": False}]) == "N"
    assert try_auto_resolve_simple_inline("N:cal:base", [{"ch": ch_cal, "style": st_cal, "role": "base", "top_bar": False}]) is None
    assert try_auto_resolve_simple_inline("N:bold:base", [{"ch": ch_bold, "style": st_bold, "role": "base", "top_bar": False}]) is None

    # Q^n vs Q_n and \delta vs \bar{\delta}
    assert try_auto_resolve_simple_inline(
        "Q:italic:base|n:italic:sup",
        [{"ch": "Q", "style": "italic", "role": "base", "top_bar": False}, {"ch": "n", "style": "italic", "role": "sup", "top_bar": False}],
    ) == "Q^n"
    assert try_auto_resolve_simple_inline(
        "Q:italic:base|n:italic:sub",
        [{"ch": "Q", "style": "italic", "role": "base", "top_bar": False}, {"ch": "n", "style": "italic", "role": "sub", "top_bar": False}],
    ) == "Q_n"
    assert len(crosscheck_latex_against_raw("Ψ(μ)", r"\Phi(\mu)")) == 1


def test_m4_gfm_pipe_sanitization() -> None:
    """M4: \\|x\\| and array column specs must not corrupt."""
    assert _sanitize_inline_for_gfm_cell(r"\|x - y\|") == r"\Vert x - y\Vert"
    arr = _sanitize_inline_for_gfm_cell(r"\begin{array}{c|c} a & b \end{array}")
    assert "|" not in arr and r"\mid" not in arr


def test_m2_edit_protection_without_state() -> None:
    """M2: existing paper.ja.md without .build-state.json must refuse silent overwrite."""
    sample_tex = r"""\documentclass{article}
\begin{document}
\title{Lead Text and Multirow Align Test}
Lead paragraph before first section citing \cite{vickrey1969}.
\section{Model}
\begin{align}
a &= b \label{eq:1} \\
c &= d \label{eq:2}
\end{align}
\begin{equation}\label{eq:3}
e = f
\end{equation}
See \eqref{eq:2} and \eqref{eq:3}.
\begin{theorem}[Main]
Cost satisfies:
\begin{equation}\label{eq:4}
g = h
\end{equation}
for all $t > 0$.
\end{theorem}
\end{document}
"""
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)
        tex_f = tdir / "main.tex"
        tex_f.write_text(sample_tex, encoding="utf-8")
        pdir = tdir / "paper"
        info = ingest_tex_to_paper(tex_f, pdir)
        # M9 check: align had 2 numbered rows (1, 2), next equation is 3, theorem equation is 4!
        eqs = json.loads((pdir / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
        assert "1-2" in eqs and "3" in eqs and "4" in eqs, f"M9 eq numbering failed: {list(eqs.keys())}"

        (pdir / "ja/parts").mkdir(parents=True)
        for sec in (pdir / "sections").glob("*.txt"):
            (pdir / "ja/parts" / f"{sec.stem}.ja.txt").write_text(sec.read_text(encoding="utf-8"), encoding="utf-8")

        doc = load_paper_document(pdir)
        # M9 check: lead paragraph before \section must be preserved
        all_text = "\n".join(b.text for b in doc.body_blocks)
        assert "Lead paragraph before first section" in all_text
        assert "(2)" in all_text and "(3)" in all_text

        if platform_config.resolve_lualatex_bin() is None:
            raise unittest.SkipTest("no LaTeX engine")
        rep = compile_latex_bundle(doc, pdir / "out")
        assert rep.ok, f"LaTeX compile failed: {rep.errors}"

        vdir = tdir / "vault"
        vdir.mkdir()
        (vdir / "paper.ja.md").write_text("Pre-existing file without state\n", encoding="utf-8")
        try:
            write_obsidian_bundle(doc, vdir, pdf_path=rep.pdf_path, tex_path=rep.tex_path, overwrite_edits=False)
            raise AssertionError("M2 failed: expected RuntimeError when .build-state.json is missing")
        except RuntimeError:
            pass


def test_all_existing_papers_ir_and_render() -> None:
    """Validate IR loading, Markdown rendering, and LaTeX rendering across an optional local corpus."""
    corpus_env = os.environ.get("PAPER_JA_CORPUS_DIR", "").strip()
    if not corpus_env:
        raise unittest.SkipTest("PAPER_JA_CORPUS_DIR not set")
    papers_root = Path(corpus_env).expanduser()
    if not papers_root.is_dir():
        raise unittest.SkipTest(f"corpus directory not found: {papers_root}")
    checked = 0
    problems: list[str] = []
    for pdir in sorted(papers_root.iterdir()):
        if not pdir.is_dir() or pdir.name.startswith("_"):
            continue
        if not (pdir / "ja/parts").is_dir() or not list((pdir / "ja/parts").glob("*.ja.txt")):
            continue
        try:
            doc = load_paper_document(pdir)
            md = render_obsidian_markdown(doc, has_pdf_ja=True)
            tex = render_latex_document(doc, columns=1)
            # Spot checks for specific edge-case papers flagged by Opus 5.6
            if pdir.name == "starmer2000":
                assert len(doc.body_blocks) > 30, "starmer2000 preference sections missing from body"
            if pdir.name == "jacob2021":
                assert len(doc.abstract_blocks) <= 4, f"jacob2021 intro leaked into abstract ({len(doc.abstract_blocks)} blocks)"
            if pdir.name == "apesteguia2018":
                headings = [b for b in doc.body_blocks if b.kind == "heading"]
                assert len(headings) >= 3, f"apesteguia2018 Roman headings not detected: {len(headings)}"
                assert doc.reader_trust == "high", f"apesteguia2018 trust parse failed: {doc.reader_trust!r}"
            checked += 1
        except Exception as exc:
            problems.append(f"{pdir.name}: {exc}")

    print(f"Checked {checked} existing papers; problems={len(problems)}")
    if problems:
        for pr in problems:
            print("  PROBLEM:", pr)
        raise AssertionError(f"{len(problems)} papers failed strict IR/Markdown/LaTeX validation")


def test_structural_equation_breaking_preserves_superscript_signs() -> None:
    from render_latex import _structural_break_equation
    eq = (
        r"t_a^-=\underset{t\in\mathbb{R}}{\arg\min}\left\{t\mid s(t)=c^{FB*}-(t_f+F_n)-\frac{B}{1-\kappa}\right\},"
        r"\quad t_a^+=\underset{t\in\mathbb{R}}{\arg\max}\left\{t\mid s(t)=c^{FB*}-(t_f+F_n)-\frac{B}{1-\kappa}\right\},"
    )
    out = _structural_break_equation(eq)
    assert "t_a^ \\" not in out, f"superscript sign was split: {out}"
    assert "t_a^+ &=" in out, f"expected clean second clause alignment: {out}"


def test_a2_a3_a6_a7_a8_skill_simplification_guards() -> None:
    from math_extract_v2 import apply_v2_draft
    from paper_ja_v2 import cmd_adopt, cmd_mark_audited
    from verify_v2 import YEAR_RE, _extract_years, verify_paper

    # A6: YEAR_RE matches years followed immediately by Japanese kanji (`2021年`)
    assert "2021" in YEAR_RE.findall("Satsukawa (2021年) の結果"), "YEAR_RE failed on 2021年"
    # English decade plurals (`1940s`, `1970s`) match Japanese `1940年代`, while `2025a`/`1990b` stay distinct.
    assert _extract_years("in the 1940s and 1970s (Liu et al., 2025a, 2025b)") == _extract_years(
        "1940年代と1970年代に（Liu et al., 2025a, 2025b）"
    )

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        draft = tmp / "draft"
        draft.mkdir()
        (draft / "blocks.json").write_text(
            json.dumps([
                {"id": "b0001", "page": 1, "kind": "heading", "text": "1. Introduction"},
                {"id": "b0002", "page": 1, "kind": "paragraph", "text": "Following Vickrey (1969), let ⟦MC:c0001⟧ > 0."},
                {"id": "b0003", "page": 1, "kind": "display", "eq_number": "1", "text": "x = 1 (1)"},
            ]),
            encoding="utf-8",
        )
        (draft / "math-candidates.v2.json").write_text(
            json.dumps({"c0001": {"raw": "x", "is_display": False, "occurrences": [{"block": "b0002", "page": 1, "bbox": [0, 0, 5, 5]}]}}),
            encoding="utf-8",
        )
        (draft / "structure.blocks.json").write_text(
            json.dumps({"version": 1, "blocks": {"b0001": {"kind": "heading", "level": 2}}}),
            encoding="utf-8",
        )
        (draft / "split.template.json").write_text(
            json.dumps([{"name": "01-intro", "from_block": "b0001"}]),
            encoding="utf-8",
        )
        map_p = draft / "map.json"
        map_p.write_text(json.dumps({"c0001": {"latex": "x"}}), encoding="utf-8")
        eq_p = draft / "eq.json"
        eq_p.write_text(json.dumps({"equations": {"1": None}}), encoding="utf-8")

        paper = tmp / "p1"
        # A1: Unfilled equation (None) must raise ValueError at apply time
        try:
            apply_v2_draft(draft, paper, map_path=map_p, equations_path=eq_p, title_ja="テスト論文")
            raise AssertionError("apply_v2_draft should reject null equation")
        except ValueError:
            pass

        eq_p.write_text(json.dumps({"equations": {"1": "x = 1"}}), encoding="utf-8")
        apply_v2_draft(draft, paper, map_path=map_p, equations_path=eq_p, title_ja="テスト論文", citation="Test (2025)")

        # A3: structure.json uses 1-indexed `paragraphs["01-intro:1"]`
        st_data = json.loads((paper / "meta/structure.json").read_text(encoding="utf-8"))
        assert "01-intro:1" in st_data.get("paragraphs", {}), f"structure.json wrong key format: {st_data}"

        # Write translated part + A8: adopt manual translation
        (paper / "ja/parts").mkdir(parents=True)
        ja_file = paper / "ja/parts/01-intro.ja.txt"
        ja_file.write_text("1. はじめに\n\nVickrey (1969年) に従い、⟦IM:im001⟧ > 0 とする。\n\n⟦EQ:1⟧\n", encoding="utf-8")
        cmd_adopt(paper, "01-intro", reason="manual test")

        vf1 = verify_paper(paper, strict=True)
        assert vf1["ok"], f"strict verify failed: {vf1}"
        assert vf1["reader_trust"] == "machine_checked"

        # A7: mark-audited promotes to `high`, and any subsequent edit auto-downgrades back to `machine_checked`
        try:
            cmd_mark_audited(paper, reviewer="claude-opus-5-6-high")
            raise AssertionError("mark-audited must refuse a PDF-derived paper without a math audit")
        except RuntimeError as exc:
            assert "math_audit" in str(exc)
        stamp_math(paper)
        cmd_mark_audited(paper, reviewer="claude-opus-5-6-high")
        assert load_paper_document(paper).reader_trust == "high"
        ja_file.write_text("1. はじめに\n\nVickrey (1969年) に倣い、⟦IM:im001⟧ > 0 とおく。\n\n⟦EQ:1⟧\n", encoding="utf-8")
        stale = load_paper_document(paper)  # math audit still valid, translation stamp stale
        assert (stale.reader_trust, stale.prose_trust) == ("machine_checked", "stale"), "edited translation kept stale high trust!"

        # A2: Unplaced table TSV without ⟦TABLE:1⟧ marker must fail verify
        (paper / "rebuild/tables").mkdir(parents=True)
        (paper / "rebuild/tables-ja").mkdir(parents=True)
        (paper / "rebuild/tables/table-1.tsv").write_text("a\tb\n1\t2\n", encoding="utf-8")
        (paper / "rebuild/tables-ja/table-1.tsv").write_text("項目\t値\n1\t2\n", encoding="utf-8")
        vf_unplaced = verify_paper(paper, strict=True)
        assert not vf_unplaced["ok"] and any("lack ⟦TABLE:k⟧" in e for e in vf_unplaced["errors"])


def test_trial_run_fixes() -> None:
    from paper_ir import Block, PaperDocument, TableData, _classify_paragraph
    from plamo_translate import _load_glossary_entries
    from render_latex import render_latex_document

    # 1. Dict-shaped glossary.json is loaded into PLaMo entries
    with tempfile.TemporaryDirectory() as td:
        gp = Path(td) / "glossary.json"
        gp.write_text(json.dumps({"terms": {"solo driver": "単独運転者"}}), encoding="utf-8")
        entries, exact = _load_glossary_entries(gp)
        assert exact.get("solo driver") == "単独運転者", f"Dict glossary not loaded: {exact}"

    # 2. Shifted structure.json heading hint on long prose falls back to paragraph, while numbered/labeled headings survive
    long_prose = "本節では、第3.1節および第3.2節の定式化に基づき、現実に起こり得る異なる均衡交通シナリオについて検討する。さらに詳細な分析を行う。"
    blks = _classify_paragraph(long_prose, "03-sec", 26, {"kind": "heading", "level": 4})
    assert blks[0].kind == "paragraph", f"Long prose wrongly kept as heading: {blks}"
    for ok_h in ("A. 命題1の証明", "Appendix A. Proofs", "補遺A. 記号"):
        res_h = _classify_paragraph(ok_h, "06-app", 1, {"kind": "heading", "level": 2})
        assert res_h[0].kind == "heading", f"Heading wrongly demoted: {ok_h} -> {res_h}"

    # 3. Trailing table before References emits \clearpage and 6-col long-header table uses tabularx
    tbl = TableData(
        key="1",
        caption="表1. テスト",
        rows_ja=[
            ["シナリオ", "追加費用", "時間帯（ピックアップ前のボトルネック）", "出発率（ピックアップ前のボトルネック）", "時間帯（ピックアップ後のボトルネック）", "出発率（ピックアップ後のボトルネック）"],
            ["単独運転者", "なし", "t", "s", "t", "s"],
        ],
    )
    doc = PaperDocument(
        paper_id="t",
        root=Path("/tmp"),
        title_ja="テスト",
        title_en="Test",
        authors="Author",
        year="2025",
        citation="Author (2025)",
        doi="",
        arxiv_id="",
        source_pdf=None,
        backend="plamo",
        model="plamo-3-translate-8b",
        reader_trust="machine_checked",
        audit_level="machine_checked",
        front_matter_blocks=[],
        abstract_blocks=[],
        body_blocks=[Block(kind="heading", text="略語", level=2), Block(kind="table", text="⟦TABLE:1⟧", asset_key="1")],
        reference_blocks=[Block(kind="verbatim_ref", text="1. Ref A.")],
        footnotes={},
        equations={},
        inline_math={},
        tables={"1": tbl},
        figures={},
        symbols=[],
        missing_assets=[],
        unreferenced_parts=[],
        input_hashes={},
    )
    tex = render_latex_document(doc)
    assert r"\begin{tabularx}{\linewidth}" in tex, "6-col long-header table did not switch to tabularx"
    assert r"\clearpage" in tex and tex.index(r"\clearpage") < tex.index(r"\section{参考文献}"), "Missing float flush before References"


def test_opus_audit_code_fixes() -> None:
    from paper_ja_v2 import cmd_adopt, cmd_mark_audited
    from plamo_translate import _cell_needs_translation
    from render_latex import _structural_break_equation
    from verify_v2 import verify_paper

    # 1. Pure math table cells must NOT be sent to LLM; currency $ cells MUST still be translated & checked
    assert not _cell_needs_translation(r"$\alpha$"), "Pure math cell wrongly marked for translation"
    assert not _cell_needs_translation(r"$\frac{\alpha_1}{\alpha_1 - 2\beta} \cdot s$"), "Fraction cell wrongly marked"
    assert _cell_needs_translation(r"Value at $t^*$")
    assert _cell_needs_translation(r"Toll ($/trip) and fare ($/trip)")

    # 2. `cases` with \dfrac adds \noalign{\vskip ...} spacing (survives after \begin{aligned}[t])
    eq_cases = _structural_break_equation(r"f = \begin{cases} \dfrac{a}{b}, & x < 0 \\ \dfrac{c}{d}, & x \ge 0 \end{cases}")
    assert r"\noalign{\vskip" in eq_cases, f"Missing \\noalign{{\\vskip}} in cases: {eq_cases}"

    # 3. Table math corruption caught by verify --strict, table adopt works, currency row numbers checked per-cell,
    #    and editing either JA table OR EN source invalidates high audit stamp
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "p_audit"
        (p / "sections").mkdir(parents=True)
        (p / "ja/parts").mkdir(parents=True)
        (p / "rebuild/tables").mkdir(parents=True)
        (p / "rebuild/tables-ja").mkdir(parents=True)
        (p / "meta").mkdir(parents=True)

        (p / "meta/page_map.json").write_text(
            json.dumps({"hub": {"title": "監査テスト", "citation": "A (2025)"}, "verbatim_parts": [], "children": [{"key": "01-body", "title": "", "file": "01.md", "parts": ["01-sec"]}]}),
            encoding="utf-8",
        )
        (p / "rebuild/inline-math.json").write_text(json.dumps({"inline": {"im001": "N_1", "im002": "N_2"}}), encoding="utf-8")
        (p / "rebuild/equations.json").write_text(json.dumps({"equations": {}}), encoding="utf-8")
        (p / "sections/01-sec.txt").write_text("First ⟦IM:im001⟧.\n\nSecond ⟦IM:im002⟧.\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        (p / "ja/parts/01-sec.ja.txt").write_text("第一 ⟦IM:im001⟧。\n\n第二 ⟦IM:im002⟧。\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        (p / "rebuild/tables/table-1.tsv").write_text("Unit\tVal\tFormula\n$/h\t12.5\t$\\frac{\\alpha}{\\alpha - 2\\beta}$\n", encoding="utf-8")
        (p / "rebuild/tables-ja/table-1.tsv").write_text("単位\t値\t式\n$/h\t12.5\t$\\frac{\\alpha}{\\alpha - 2\\beta}$\n", encoding="utf-8")
        cmd_adopt(p, "01-sec", reason="init")
        cmd_adopt(p, "table-1", reason="init table")

        # Promote to high
        stamp_math(p)
        cmd_mark_audited(p, reviewer="claude-opus-5-6")
        assert load_paper_document(p).reader_trust == "high"

        # Tamper with table formula -> trust MUST drop to machine_checked AND verify --strict MUST fail
        (p / "rebuild/tables-ja/table-1.tsv").write_text("単位\t値\t式\n$/h\t12.5\t$\\frac{\\alpha}{\\alpha - 2\\gamma}$\n", encoding="utf-8")
        assert load_paper_document(p).reader_trust == "machine_checked", "Table edit did not invalidate high stamp!"
        vf_bad_tbl = verify_paper(p, strict=True)
        assert not vf_bad_tbl["ok"] and any("table inline math mismatch" in e for e in vf_bad_tbl["errors"]), f"Table math corruption missed: {vf_bad_tbl}"

        # Tamper with currency-adjacent number (`12.5` -> `99`) -> per-cell warning MUST fire
        (p / "rebuild/tables-ja/table-1.tsv").write_text("単位\t値\t式\n$/h\t99\t$\\frac{\\alpha}{\\alpha - 2\\beta}$\n", encoding="utf-8")
        vf_curr = verify_paper(p, strict=True)
        assert any("12.5" in w for w in vf_curr["warnings"]), f"Currency-adjacent number change missed: {vf_curr}"

        # Restore table and edit EN source -> trust MUST drop from high
        (p / "rebuild/tables-ja/table-1.tsv").write_text("単位\t値\t式\n$/h\t12.5\t$\\frac{\\alpha}{\\alpha - 2\\beta}$\n", encoding="utf-8")
        assert load_paper_document(p).reader_trust == "high"
        (p / "sections/01-sec.txt").write_text("First modified ⟦IM:im001⟧.\n\nSecond ⟦IM:im002⟧.\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        assert load_paper_document(p).reader_trust == "machine_checked", "EN section edit did not invalidate high stamp!"
        (p / "sections/01-sec.txt").write_text("First ⟦IM:im001⟧.\n\nSecond ⟦IM:im002⟧.\n\n⟦TABLE:1⟧\n", encoding="utf-8")

        # Cross-paragraph placeholder swap fails verify --strict
        (p / "ja/parts/01-sec.ja.txt").write_text("第一 ⟦IM:im002⟧。\n\n第二 ⟦IM:im001⟧。\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        vf_swap = verify_paper(p, strict=True)
        assert not vf_swap["ok"] and any("paragraph placeholder mismatch" in e for e in vf_swap["errors"]), f"Cross-paragraph swap missed: {vf_swap}"

        # Dict missing_numeric_literals warning surfaces without TypeError
        (p / "ja/parts/01-sec.ja.txt").write_text("第一 ⟦IM:im001⟧。\n\n第二 ⟦IM:im002⟧。\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        meta_p = p / "ja/parts/01-sec.ja.txt.meta.json"
        m = json.loads(meta_p.read_text(encoding="utf-8"))
        m["missing_numeric_literals"] = {"42": 1}
        meta_p.write_text(json.dumps(m), encoding="utf-8")
        vf_num = verify_paper(p, strict=True)
        assert any("42" in w for w in vf_num["warnings"]), f"Numeric dict warning swallowed: {vf_num}"


    # 4. Academic punctuation (`，．`) is default in both LaTeX and Obsidian Markdown, leaving math/code/refs intact
    from paper_ir import Block, PaperDocument
    from render_latex import render_latex_document
    from render_obsidian import render_obsidian_markdown
    doc_p = PaperDocument(
        paper_id="punct",
        root=Path("/tmp"),
        title_ja="確率的モデル、および均衡の解析",
        title_en="Stochastic Model, and Equilibrium.",
        authors="Author",
        year="2025",
        citation="Author (2025). Title, Journal.",
        doi="",
        arxiv_id="",
        source_pdf=None,
        backend="plamo",
        model="plamo-3-translate-8b",
        reader_trust="machine_checked",
        audit_level="machine_checked",
        front_matter_blocks=[],
        abstract_blocks=[Block(kind="paragraph", text="要旨では、式⟦IM:im1⟧を用いる。")],
        body_blocks=[Block(kind="paragraph", text="本文では、速度 $v > 0$ と `code、。` を比較する。")],
        reference_blocks=[Block(kind="verbatim_ref", text="1. Smith, A. (2020). Title. Journal.")],
        footnotes={},
        equations={},
        inline_math={"im1": "a, b"},
        tables={},
        figures={},
        symbols=[],
        missing_assets=[],
        unreferenced_parts=[],
        input_hashes={},
    )
    tex_ac = render_latex_document(doc_p)
    md_ac = render_obsidian_markdown(doc_p)
    assert "確率的モデル，および均衡の解析" in tex_ac and "要旨では，式$a, b$を用いる．" in tex_ac
    assert "本文では，速度" in tex_ac and "1. Smith, A. (2020). Title. Journal." in tex_ac
    assert "確率的モデル，および均衡の解析" in md_ac and "要旨では，式$a, b$を用いる．" in md_ac
    assert "本文では，速度 $v > 0$ と `code、。` を比較する．" in md_ac
    assert "1. Smith, A. (2020). Title. Journal." in md_ac
    tex_ja = render_latex_document(doc_p, punctuation="ja")
    md_ja = render_obsidian_markdown(doc_p, punctuation="ja")
    assert "要旨では、式$a, b$を用いる。" in tex_ja and "要旨では、式$a, b$を用いる。" in md_ja


def test_glossary_variant_matching_and_limits() -> None:
    from auto_glossary import term_matches
    from plamo_translate import _load_glossary_entries, _matched_glossary_lines, _matched_glossary_pairs

    assert term_matches("value of time", "Heterogeneous values of time are assumed.")
    assert term_matches("single-peaked", "a single-peak profile") and term_matches("single-peak", "single-peaked preferences")
    assert term_matches("disutility", "the dis-utility of waiting") and term_matches("dis-utility", "the disutility")
    assert term_matches("pre-pickup", "the pre pickup stage") and term_matches("Pre-PC", "the Pre-PC case")
    assert not term_matches("RD", "3rd of the road")
    with tempfile.TemporaryDirectory() as td:
        gp = Path(td) / "glossary.json"
        many = [{"en": f"alpha beta {i:02d}", "ja": f"語{i}"} for i in range(20)]
        gp.write_text(json.dumps([{"en": "time", "ja": "時刻"}, {"en": "values of time", "ja": "時間価値"}] + many), encoding="utf-8")
        entries, _ = _load_glossary_entries(gp)
        lines = _matched_glossary_lines(entries, "The value of time and the values of time at this time.")
        assert lines == ["glossary=values of time => 時間価値"], lines
        pairs = _matched_glossary_pairs(entries, " ".join(m["en"] for m in many) + " user equilibrium")
        assert len(pairs) == 16 and all(p["source"].startswith("alpha") for p in pairs), pairs


def test_chinese_leakage_math_runs_and_paragraph_forbid() -> None:
    from verify_v2 import find_chinese_leakage, has_relation_comma_run, verify_paper

    assert "排隊" in find_chinese_leakage("排隊が生じる") and "队" in find_chinese_leakage("排队が生じる")
    assert not find_chinese_leakage("待ち行列の網は頰 – — ’ ≤ ≥ × ± ⟦IM:im001⟧ $车$")
    assert has_relation_comma_run("t^* - t^{**} > 0, u(t)")
    for ok in (r"\forall i = 1, 2", "(N_1, N_2)", "t_0, t'_0", r"i = 1, \dots, N", r"x_1, x_2 \in X", r"\left(a, b\right) = c"):
        assert not has_relation_comma_run(ok), ok
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "p"
        for d in ("sections", "ja/parts", "rebuild"):
            (p / d).mkdir(parents=True)
        (p / "rebuild/glossary.json").write_text(
            json.dumps([{"en": "value of time", "ja": "時間価値", "forbid": ["時間の値"]}]), encoding="utf-8"
        )
        (p / "sections/01-a.txt").write_text("The values of time differ.\n\nOther text.\n", encoding="utf-8")
        (p / "ja/parts/01-a.ja.txt").write_text("時間の値は異なる。\n\n時間の値と排队。\n", encoding="utf-8")
        warns = verify_paper(p, strict=True)["warnings"]
        forb = [w for w in warns if "forbidden" in w]
        assert len(forb) == 1 and forb[0].startswith("01-a:1:"), warns
        assert any(w.startswith("chinese_leakage: 01-a:2") for w in warns), warns


def test_backends_hash_payload_snapshot_and_front_abstract() -> None:
    import plamo_translate as pt

    base = pt.compute_input_hash("src", [], "", [])
    assert base == pt.compute_input_hash("src", [], "", []), "hash must not depend on the engine"
    assert base != pt.compute_input_hash("src2", [], "", [])
    assert base != pt.compute_input_hash("src", [], "", [{"wrong": "a", "right": "b"}])
    assert base != pt.compute_input_hash("src", [], "", [], "plain")

    pay = pt.build_api_payload("mod", "Hi.", ["glossary=a b => 訳"], "ctx", "plain", 0.0)
    assert [m["role"] for m in pay["messages"]] == ["user"] and "cache_prompt" not in pay
    assert pay["chat_template_kwargs"] == {
        "target_lang": "ja", "source_lang": "en", "form": "plain",
        "glossary": [{"source": "a b", "target": "訳"}], "context": "ctx",
    }
    empty = pt.build_api_payload("mod", "Hi.")["chat_template_kwargs"]
    assert "context" not in empty and "glossary" not in empty

    class FakeServer:
        backend_kind, identity, model_id, calls = "official_api", {"api_model": "m"}, "m", []
        sent: list[str] = []

        def translate_raw(self, text, **kwargs):
            self.sent.append(text)
            return "出発率。", {}

    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        (p / "sections").mkdir()
        src = p / "sections/01-a.txt"
        src.write_text("The department rate.\n", encoding="utf-8")
        out = p / "ja/parts/01-a.ja.txt"
        server = FakeServer()
        pt.translate_section_with_guard(
            server, src, out, [], source_typos=[{"wrong": "department rate", "right": "departure rate"}]
        )
        assert server.sent == ["The departure rate."] and "department" in src.read_text(encoding="utf-8")
        assert json.loads(Path(f"{out}.meta.json").read_text(encoding="utf-8"))["source_typo_replacements"] == 1
        out.write_text("手修正。\n", encoding="utf-8")
        assert (p / "ja/raw/01-a.raw.ja.txt").read_text(encoding="utf-8") == "出発率。\n"

        (p / "sections/00-front.txt").write_text(
            "A Title\n\nAbstract: we study how the riders choose when to leave home and how the queue at the "
            "bottleneck evolves over the morning peak when the pickup point is shared by all of them.\n",
            encoding="utf-8",
        )
        assert pt._front_abstract(p).startswith("we study")


def test_auto_glossary_filters_and_merge() -> None:
    from auto_glossary import build_prompt, filter_candidates, merge_glossary

    src = "The marginal cost pricing rule\napplies. The department rate rises. Congestion grows."
    cands = {
        "terms": [
            {"en": "marginal cost pricing", "ja": "限界費用価格形成", "quote": "The marginal cost pricing rule applies."},
            {"en": "ghost term", "ja": "幽霊", "quote": "This sentence is invented."},
            {"en": "Congestion", "ja": "混雑", "quote": "Congestion grows."},
        ],
        "source_typos": [{"wrong": "department rate", "right": "departure rate", "quote": "The department rate rises."}],
    }
    terms, typos, rejected = filter_candidates(cands, src)
    assert [t["en"] for t in terms] == ["marginal cost pricing"] and len(typos) == 1
    assert {r["reason"] for r in rejected} == {"quote_not_in_source", "single_word"}
    merged = merge_glossary({"terms": [{"en": "marginal cost pricing", "ja": ["手動訳"]}], "symbols": []}, terms, typos)
    assert merged["terms"] == [{"en": "marginal cost pricing", "ja": ["手動訳"]}] and "symbols" in merged
    assert "<paper>" in build_prompt("x")

def test_pdf_hazard_guards() -> None:
    """Quality gate, JSTOR cover, band-based two-column order, glyph codes."""
    import pymupdf as fitz
    from math_extract_v2 import Line, extract_v2_candidates, math_mask, order_page

    prose = "the quick brown traveller chooses a departure time"
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        for name, pages, expect in (
            ("sparse.pdf", ["x"], "too sparse"),
            ("ocr.pdf", ["p:roportion of cost;time trips and the flow|rate here\n" * 5], "Broken OCR"),
        ):
            doc = fitz.open()
            for body in pages:
                doc.new_page().insert_text((72, 72), body, fontsize=9)
            doc.save(t / name)
            try:
                extract_v2_candidates(t / name, t / "out")
                raise AssertionError(f"gate did not stop {name}")
            except RuntimeError as exc:
                assert expect in str(exc), str(exc)

        doc = fitz.open()
        doc.new_page().insert_text((72, 72), "JSTOR is a not-for-profit service.\nTerms and Conditions of use.", fontsize=10)
        doc.new_page().insert_text((72, 100), "\n".join([prose + " at http://x.org 10:00"] * 6), fontsize=10)
        doc.save(t / "jstor.pdf")
        res = extract_v2_candidates(t / "jstor.pdf", t / "j")
        assert res["skipped_cover_pages"] == [1]
        assert "JSTOR" not in (t / "j/blocks.json").read_text(encoding="utf-8")

    def line(text: str, x0: float, x1: float, y: float) -> Line:
        w = (x1 - x0) / len(text)
        return Line(2, [{"text": c, "bbox": [x0 + i * w, y, x0 + (i + 1) * w, y + 9], "font": "Times", "size": 9.0} for i, c in enumerate(text)], 0)

    rows = [line(prose, 50, 560, 60 + 11 * i) for i in range(12)]
    for i in range(6):
        rows.append(line("L " + prose, 50 + 40 * (i % 2), 295, 300 + 11 * i))
        rows.append(line("R " + prose, 317 + 40 * (i % 2), 560, 300 + 11 * i))
    ordered, ncol = order_page(rows, fitz.Rect(0, 0, 612, 792))
    marks = "".join(l.text[0] for l in ordered[12:])
    assert ncol == 2 and marks == "L" * 6 + "R" * 6, (ncol, marks)

    assert all(math_mask(line("\x02\x0c\x1f\uf0b7", 50, 90, 10)))


class FoundationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        return path

    def test_hash_and_atomic_write(self):
        crlf, lf, binary = self.put("a.txt", "x\r\ny\r\n"), self.put("b.txt", "x\ny\n"), self.put("c.png", "x\r\n")
        self.assertEqual(common.sha256_file(crlf), common.sha256_file(lf))
        self.assertEqual(common.sha256_file(lf), common.sha256_text("x\r\ny\r\n"))
        self.assertEqual(common.sha256_file(binary), common.sha256_bytes(b"x\r\n"))
        common.atomic_write_text(lf, "⟦\n")
        self.assertEqual(lf.read_bytes(), "⟦\n".encode("utf-8"))
        with mock.patch("common.os.replace", side_effect=PermissionError), mock.patch("common.time.sleep") as sleep:
            with self.assertRaisesRegex(PermissionError, "locked by another process"):
                common.atomic_write_text(lf, "z")
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_currency_is_not_math(self):
        for cell in ("$60 and $80", "$1、確率.1で$60", "$60-$80"):
            self.assertEqual(common.extract_cell_math_spans(cell), [], cell)
            self.assertEqual(common.strip_cell_math_spans(cell), cell)
        for inner in ("60 and ", "1、確率.1で"):
            self.assertTrue(common.looks_like_currency_span(inner), inner)
        self.assertEqual(common.extract_cell_math_spans("$x_1$ costs $2\\times x$"), ["$x_1$", "$2\\times x$"])
        self.assertFalse(common.looks_like_currency_span("2 \\text{ if } x>0"))

    def test_llm_long_prompts(self):
        reply = '{"result": "ok", "status": "SUCCESS", "response": "ok"}'
        with mock.patch("llm_client._run", return_value=reply) as run:
            llm_client.call_llm("claude", "S" * 5000, "user")
            cmd, stdin, _ = run.call_args.args
            self.assertLess(len(cmd[cmd.index("--system-prompt") + 1]), 100)
            self.assertTrue(stdin.startswith("SSSS") and stdin.endswith("user"))
        event = '{"type": "result", "result": "long"}\n'
        with mock.patch("llm_client._run", return_value=event) as run, mock.patch("llm_client.shutil.which", return_value="agy"):
            self.assertEqual(llm_client.call_llm("gemini", "", "p" * 250000)["text"], "long")
            cmd, stdin, _ = run.call_args.args
            self.assertEqual(cmd[-2:], ["-p", ""])
            self.assertEqual(json.loads(stdin)["message"]["content"], "p" * 250000)

    def test_symbol_file_formats(self):
        self.put("ja/parts/01-a.ja.txt", "本文です。\n")
        self.put("rebuild/inline-math.json", '{"inline": {"a": "|x|"}}')
        self.put("rebuild/symbols.json", json.dumps({"symbols": [
            {"tex": "x", "definition": "size ⟦IM:a⟧"}, {"latex": "y", "meaning_ja": "量"},
            {"tex": "z", "definition_en": "rate"}]}, ensure_ascii=False))
        symbols = load_paper_document(self.root).symbols
        self.assertEqual([s.description_ja for s in symbols], ["size $\\vert x\\vert $", "量", "rate"])

    def test_extract_stays_offline_and_apply_records_source(self):
        import pymupdf as fitz
        from math_extract_v2 import apply_v2_draft, extract_v2_candidates
        pdf = self.root / "in.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_textbox(fitz.Rect(72, 72, 540, 700), "The traveller chooses a departure time. " * 20)
            doc.save(pdf)
        draft, paper = self.root / "draft", self.root / "paper"
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")) as net:
            extract_v2_candidates(pdf, draft)
            net.assert_not_called()
        self.put("map.json", "{}")
        apply_v2_draft(draft, paper, map_path=self.root / "map.json")
        self.assertEqual((paper / "SOURCE.txt").read_text(encoding="utf-8").strip(), str(pdf.resolve()))

    def test_acronym_keeps_english_and_label(self):
        from auto_glossary import filter_candidates
        cands = {"terms": [{"en": "VOT", "ja": "時間価値", "expansion_en": "value of time", "quote": "The VOT is high."}]}
        term = filter_candidates(cands, "The VOT is high.")[0][0]
        self.assertEqual((term["ja"], term["label_ja"], term["abbr"], term["expansion_en"]),
                         ("VOT", "時間価値", "VOT", "value of time"))


class RegressionTest(unittest.TestCase):
    """Runs the module-level regression functions under unittest discovery."""


for _name, _fn in list(globals().items()):
    if _name.startswith("test_") and callable(_fn):
        setattr(RegressionTest, _name, lambda self, fn=_fn: fn())
del _name, _fn


class Pass2Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def test_model_change_does_not_retranslate(self):
        import plamo_translate as pt
        src = self.put("sections/01-a.txt", "The departure rate.\n")
        out = self.root / "ja/parts/01-a.ja.txt"

        class Server:
            def __init__(self, model):
                self.model_id, self.backend_kind, self.identity = model, "official_api", {"api_model": model}
                self.calls, self.sent = [], 0

            def translate_raw(self, text, **kw):
                self.sent += 1
                return "出発率。", {}

        trial = Server("plamo-3.0-translate-trial")
        pt.translate_section_with_guard(trial, src, out, [])
        paid = Server("plamo-3.0-translate")
        self.assertEqual(pt.translate_section_with_guard(paid, src, out, [])["status"], "skip_cached")
        meta_path = Path(f"{out}.meta.json")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["input_hash"] = pt._digest_inputs("The departure rate.\n", [], "", [], "plain", {
            "backend": "plamo", "backend_kind": "official_api",
            "model_identity": trial.identity, "model": trial.model_id})
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        self.assertEqual(pt.translate_section_with_guard(paid, src, out, [])["status"], "skip_cached")
        self.assertEqual(paid.sent, 0)

    def test_trial_end_message_and_model_order(self):
        import io
        import urllib.error
        import plamo_translate as pt
        client = pt.PlamoApiClient(pt.DEFAULT_API_MODEL)
        client.url = "https://example.invalid"
        for code, expected in ((404, "has ended"), (400, "HTTP 400")):
            opener = mock.Mock()
            opener.open.side_effect = urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(b"model not found"))
            with mock.patch("plamo_translate.urllib.request.build_opener", return_value=opener):
                with self.assertRaisesRegex(RuntimeError, expected):
                    client.translate_raw("x")
        with mock.patch.dict("os.environ", {"PLAMO_API_MODEL": "env-model"}):
            self.assertEqual(pt.resolve_api_model(), "env-model")
            self.assertEqual(pt.resolve_api_model("cli-model"), "cli-model")

    def test_obsidian_math_currency_macros_and_abbreviations(self):
        import common
        from verify_v2 import missing_acronyms, validate_obsidian_math
        for span in ("$2x+1$", "$1-p$", "$k_0$", "$2x$"):
            self.assertTrue(common.is_math_dollar_span(span), span)
        for text in ("$60 and $80", "($) and ($)", "($60–100,000)", "$1、確率.1で$60", "$60/h and $",
                     "「$-bet」と呼ばれ，M($)を問う", "M($) > M(P)で$-bet"):
            self.assertEqual(common.extract_cell_math_spans(text), [], text)
        self.put("rebuild/macros.tex", "\\newcommand{\\R}{\\mathbb{R}}\n\\DeclareMathOperator{\\argmax}{arg\\,max}\n")
        self.put("rebuild/inline-math.json", json.dumps({"inline": {
            "d": "\\displaystyle x \\in \\R", "m": "\\argmax_x\n + 1"}}))
        self.put("rebuild/glossary.json", json.dumps({"terms": [{"en": "VOT", "ja": "時間価値"}]}, ensure_ascii=False))
        self.put("rebuild/tables/table-1.tsv", "a\tb\n$2x+1$\t$k_0$ costs $60\n")
        self.put("rebuild/tables-ja/table-1.tsv", "甲\t乙\n$2x+1$\t$k_0$ は $60\n")
        self.put("sections/01-a.txt", "a\n\nb\n\n⟦TABLE:1⟧\n")
        self.put("ja/parts/01-a.ja.txt", "⟦IM:d⟧\n\n値 ⟦IM:m⟧ は $60 and $80 と $1、確率.1で$60。\n\n⟦TABLE:1⟧\n")
        pdf = self.put("src dir/a.pdf", "x")
        self.put("SOURCE.txt", str(pdf) + "\n")
        doc = load_paper_document(self.root)
        md = render_obsidian_markdown(doc)
        self.assertIn("$$\nx \\in \\mathbb{R}\n$$", md)
        self.assertIn("$\\operatorname{arg\\,max}_x + 1$", md)
        self.assertIn("\\$60 and \\$80", md)
        self.assertIn("\\$1，確率.1で\\$60", md)
        self.assertIn("$2x+1$", md)
        self.assertIn("$k_0$", md)
        self.assertNotIn("USD", md)
        self.assertNotIn("file://", md)
        self.assertNotIn("./source.pdf", md)
        self.assertIn("[原典PDF](./source.pdf)", render_obsidian_markdown(doc, has_source_pdf=True))
        self.assertIn("略語・英語表記一覧", md)
        self.assertIn("略語・英語表記一覧", render_latex_document(doc))
        self.assertEqual(validate_obsidian_math(md, {"R": None}), [])
        self.assertTrue(validate_obsidian_math("a $x\n+1$ b\n", {}))
        self.assertTrue(validate_obsidian_math("$\\R$\n", {"R": None}))
        self.assertEqual(validate_obsidian_math("$\\$$ と $\\$$ の賭け\n", {}), [])
        self.assertEqual(missing_acronyms("value (VOT), points (RPs), part (II)", "RP を使う"), ["VOT"])

    def test_latex_timeout_is_reported(self):
        import subprocess
        self.put("ja/parts/01-a.ja.txt", "本文です。\n")
        with mock.patch("render_latex.find_lualatex", return_value=Path("lualatex")), \
                mock.patch("render_latex.subprocess.run", side_effect=subprocess.TimeoutExpired("lualatex", 1)):
            rep = compile_latex_bundle(load_paper_document(self.root), self.root / "out")
        self.assertFalse(rep.ok)
        self.assertIn("timed out", rep.errors[0])

    def test_doctor_json(self):
        import contextlib
        import io
        import paper_ja
        buf = io.StringIO()
        with mock.patch.dict("os.environ", {"PLAMO_API_KEY": "dummy-secret-value"}), \
                mock.patch("common.configure_utf8_stdio"), mock.patch("paper_ja.configure_utf8_stdio"), \
                contextlib.redirect_stdout(buf):
            paper_ja.main(["doctor", "--json"])
        self.assertNotIn("dummy-secret-value", buf.getvalue())
        report = json.loads(buf.getvalue())
        self.assertTrue(report["translation"]["api_key_set"])
        self.assertTrue({"python", "tex", "translation", "audit", "vault"} <= set(report))


if __name__ == "__main__":
    unittest.main()
