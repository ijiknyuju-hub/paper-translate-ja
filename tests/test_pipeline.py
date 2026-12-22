#!/usr/bin/env python3
"""Self-contained cross-platform test suite for paper-translate-ja (Windows / macOS / Linux)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile

import pymupdf

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from math_extract_v2 import apply_v2_draft, extract_v2_candidates  # noqa: E402
from paper_ir import Block, PaperDocument, _classify_paragraph, load_paper_document  # noqa: E402
from paper_translate_ja import cmd_adopt, cmd_build, cmd_doctor, cmd_mark_audited  # noqa: E402
from plamo_translate import _cell_needs_translation, _load_glossary_entries  # noqa: E402
from render_latex import _structural_break_equation, find_lualatex, render_latex_document  # noqa: E402
from render_obsidian import render_obsidian_markdown  # noqa: E402
from verify_v2 import YEAR_RE, verify_paper  # noqa: E402


def _make_sample_pdf(pdf_path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 90), "Sample Commute Model with Ridesharing", fontsize=15)
    page.insert_text((72, 118), "Alice Smith and Bob Jones", fontsize=11)
    page.insert_text((72, 155), "1. Introduction", fontsize=12)
    page.insert_text(
        (72, 180),
        "Following Vickrey (1969), commuters choose departure times to trade off queuing delay and schedule cost.",
        fontsize=10,
    )
    page.insert_text(
        (72, 210),
        "Let N be the total demand and c(t) = a T(t) be the generalized cost.",
        fontsize=10,
    )
    page.insert_text((72, 260), "References", fontsize=12)
    page.insert_text((72, 285), "1. Vickrey, W. S. (1969). Congestion theory and transport investment. AER.", fontsize=9)
    doc.save(str(pdf_path))
    doc.close()


def test_end_to_end_synthetic_paper() -> None:
    with tempfile.TemporaryDirectory(prefix="ptja-test-") as td:
        tmp = Path(td)
        pdf = tmp / "sample.pdf"
        _make_sample_pdf(pdf)

        draft_dir = tmp / "draft"
        summary = extract_v2_candidates(pdf, draft_dir)
        assert summary["pages"] == 1 and summary["total_blocks"] >= 3, f"Bad extract summary: {summary}"

        # Complete math map (mark any detected candidates deterministically)
        raw_map = json.loads((draft_dir / "math-map.template.json").read_text(encoding="utf-8"))
        for cid, entry in raw_map.items():
            if entry.get("latex") is None:
                entry["latex"] = entry.get("raw") or "x"
        map_path = draft_dir / "math-map.json"
        map_path.write_text(json.dumps(raw_map, ensure_ascii=False, indent=2), encoding="utf-8")

        eq_tmpl = json.loads((draft_dir / "equations.template.json").read_text(encoding="utf-8"))
        for k in list(eq_tmpl.get("equations", {}).keys()):
            eq_tmpl["equations"][k] = "c(t) = \\alpha T(t)"
        eq_path = draft_dir / "equations.json"
        eq_path.write_text(json.dumps(eq_tmpl, ensure_ascii=False, indent=2), encoding="utf-8")

        blocks = json.loads((draft_dir / "blocks.json").read_text(encoding="utf-8"))
        split_path = draft_dir / "split.json"
        split_path.write_text(json.dumps([{"name": "01-body", "from_block": blocks[0]["id"]}]), encoding="utf-8")

        paper_dir = tmp / "work-sample"
        paper_dir.mkdir()
        (paper_dir / "SOURCE.txt").write_text(str(pdf) + "\n", encoding="utf-8")
        apply_v2_draft(
            draft_dir,
            paper_dir,
            map_path=map_path,
            equations_path=eq_path,
            sections_path=split_path,
            title_ja="ライドシェアを伴う通勤モデルの試作検証",
            citation="Smith, A., & Jones, B. (2025). Sample Commute Model with Ridesharing.",
            force=True,
        )

        # Write AI/manual translation + table and test adopt, verify, mark-audited, and build
        en_sec = (paper_dir / "sections/01-body.txt").read_text(encoding="utf-8")
        (paper_dir / "sections/01-body.txt").write_text(en_sec.rstrip() + "\n\n⟦TABLE:1⟧\n", encoding="utf-8")
        en_paras = [p.strip() for p in (paper_dir / "sections/01-body.txt").read_text(encoding="utf-8").split("\n\n") if p.strip()]
        ja_paras = []
        for ep in en_paras:
            if ep == "⟦TABLE:1⟧":
                ja_paras.append("⟦TABLE:1⟧")
            elif "1969" in ep:
                ja_paras.append("Vickrey (1969年) に従い、通勤者は待ち行列遅延とスケジュール費用のトレードオフを考慮して出発時刻を選択する。" + " ".join(p for p in ep.split() if p.startswith("⟦")))
            else:
                toks = " ".join(p for p in ep.split() if p.startswith("⟦"))
                ja_paras.append(f"日本語の翻訳本文であり、記号 {toks} を保持して全訳する。".strip())
        (paper_dir / "ja/parts").mkdir(parents=True)
        (paper_dir / "ja/parts/01-body.ja.txt").write_text("\n\n".join(ja_paras) + "\n", encoding="utf-8")

        (paper_dir / "rebuild/tables").mkdir(parents=True)
        (paper_dir / "rebuild/tables-ja").mkdir(parents=True)
        (paper_dir / "rebuild/tables/table-1.tsv").write_text("Param\tUnit\tFormula\nValue of time\t$/h\t$\\alpha + \\beta$\n", encoding="utf-8")
        (paper_dir / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t単位\t式\n時間価値\t$/h\t$\\alpha + \\beta$\n", encoding="utf-8")

        cmd_adopt(paper_dir, "01-body", reason="test translation")
        cmd_adopt(paper_dir, "table-1", reason="test table")

        vf = verify_paper(paper_dir, strict=True)
        assert vf["ok"], f"strict verify failed: {vf}"
        assert vf["reader_trust"] == "machine_checked"

        cmd_mark_audited(paper_dir, reviewer="independent-auditor")
        assert load_paper_document(paper_dir).reader_trust == "high"

        # Verify table tampering invalidates high trust AND triggers verify error
        (paper_dir / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t単位\t式\n時間価値\t$/h\t$\\alpha + \\gamma$\n", encoding="utf-8")
        assert load_paper_document(paper_dir).reader_trust == "machine_checked"
        vf_bad = verify_paper(paper_dir, strict=True)
        assert not vf_bad["ok"] and any("table inline math mismatch" in e for e in vf_bad["errors"])

        # Restore table and test custom --out build (PDF if lualatex exists, plus academic punctuation)
        (paper_dir / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t単位\t式\n時間価値\t$/h\t$\\alpha + \\beta$\n", encoding="utf-8")
        assert load_paper_document(paper_dir).reader_trust == "high"

        custom_out = tmp / "custom-output"
        has_tex = find_lualatex() is not None
        res = cmd_build(paper_dir, out_dir=custom_out, no_pdf=not has_tex, punctuation="academic", overwrite_edits=True)
        md_text = Path(res["output_md"]).read_text(encoding="utf-8")
        assert "，" in md_text and "．" in md_text, "Academic punctuation missing in Markdown"
        assert "file:///" in md_text, f"Cross-platform file URI missing in Markdown: {md_text[:600]}"
        if has_tex:
            assert res["latex"]["ok"] and res["latex"]["missing_chars_count"] == 0
            assert Path(res["latex"]["pdf"]).is_file()


def test_unit_guards() -> None:
    assert "2021" in YEAR_RE.findall("Satsukawa (2021年) の結果")
    assert not _cell_needs_translation(r"$\frac{\alpha}{\alpha - 2\beta}$")
    assert _cell_needs_translation(r"Toll ($/trip) and fare ($/trip)")

    eq_cases = _structural_break_equation(r"f = \begin{cases} \dfrac{a}{b}, & x < 0 \\ \dfrac{c}{d}, & x \ge 0 \end{cases}")
    assert r"\noalign{\vskip" in eq_cases

    for ok_h in ("A. 命題1の証明", "Appendix A. Proofs", "補遺A. 記号"):
        assert _classify_paragraph(ok_h, "06-app", 1, {"kind": "heading", "level": 2})[0].kind == "heading"

    with tempfile.TemporaryDirectory() as td:
        gp = Path(td) / "glossary.json"
        gp.write_text(json.dumps({"terms": {"solo driver": "単独運転者"}}), encoding="utf-8")
        _, exact = _load_glossary_entries(gp)
        assert exact.get("solo driver") == "単独運転者"

    doc = PaperDocument(
        paper_id="p",
        root=Path("."),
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
    assert "要旨では，式$a, b$を用いる．" in render_latex_document(doc)
    assert "本文では，速度 $v > 0$ と `code、。` を比較する．" in render_obsidian_markdown(doc)
    assert "要旨では、式$a, b$を用いる。" in render_obsidian_markdown(doc, punctuation="ja")

    diag = cmd_doctor(smoke_pdf=find_lualatex() is not None)
    assert diag["python_deps"]["pymupdf"] and diag["python_deps"]["PIL"] and diag["python_deps"]["pylatexenc"]
    if find_lualatex() is not None:
        assert diag["smoke_pdf"]["ok"], f"Doctor smoke PDF failed: {diag}"


if __name__ == "__main__":
    test_unit_guards()
    test_end_to_end_synthetic_paper()
    print("ALL PAPER-TRANSLATE-JA CROSS-PLATFORM TESTS PASSED")
