#!/usr/bin/env python3
"""Unit tests for IR theorem/caption/footnote fixes, display-IM promotion, row_tags,
PDF footnote/reference heuristics, consecutive theorem callout merging, and --md-flavor gfm.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pymupdf as fitz

import arxiv_tex_ingest as tex_ingest
import audit_math
import math_extract_v2 as me
import paper_ir
import paper_ja
import render_latex
import render_obsidian


def _make_line(
    text: str,
    *,
    x0: float = 72.0,
    y0: float = 100.0,
    x1: float = 480.0,
    y1: float = 110.0,
    size: float = 10.0,
    font: str = "Times-Roman",
    page: int = 1,
    column: int | None = None,
    edge: tuple[float, float] = (72.0, 520.0),
    kind: str = "paragraph",
) -> me.Line:
    n = max(1, len(text))
    step = (x1 - x0) / n
    glyphs = [
        {"text": ch, "bbox": [x0 + i * step, y0, x0 + (i + 1) * step, y1], "font": font, "size": size}
        for i, ch in enumerate(text)
    ]
    return me.Line(page=page, glyphs=glyphs, source=0, column=column, edge=edge, kind=kind)


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class TheoremAndStructureShiftTest(_Tmp):
    def test_theorem_ja_no_empty_number_backtrack(self):
        for prose in (
            "定理 3 は，SWH の存在を主張する。",
            "補題 5.5 および定理 2 から次が従う。",
            "定理 A1 は自明である。",
            "命題 3 の証明は付録にある。",
            "命題として本文を続ける。",
        ):
            self.assertIsNone(paper_ir.THEOREM_JA.match(prose), prose)

        for head, expected_kind, expected_num in (
            ("定理 3. 解は存在する。", "定理", "3"),
            ("定義 2.1. (短期均衡)", "定義", "2.1"),
            ("命題 3.2（短期均衡問題の解）", "命題", "3.2"),
            ("定理 II. 一意性が成り立つ。", "定理", "II"),
            ("補題 A.1. 付録の補題である。", "補題", "A.1"),
            ("注釈. ここは補足である。", "注釈", None),
            ("備考（追加条件）", "備考", None),
            ("定義：関数を定める。", "定義", None),
        ):
            m = paper_ir.THEOREM_JA.match(head)
            self.assertIsNotNone(m, head)
            self.assertEqual((m.group(1), m.group(2)), (expected_kind, expected_num), head)

    def test_shifted_structure_hints_and_heading_only_theorem_merge(self):
        paper = self.root / "p"
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "meta").mkdir(parents=True)
        (paper / "meta/page_map.json").write_text(
            json.dumps(
                {
                    "hub": {"title": "テスト論文"},
                    "children": [{"key": "01-model", "title": "1. モデル", "parts": ["01-model"]}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        # Paragraph indices shifted by +1 relative to structure.json:
        # p1: prose (receives shifted heading hint)
        # p2: "1.1 短期均衡" (real numbered heading)
        # p3: "命題 3.1. 均衡は存在する。" (receives shifted theorem hint "命題 3.2")
        # p4: normal prose (receives shifted theorem hint "定義 2.1")
        # p5: "定義 2.1. (短期均衡)" (heading+subtitle only)
        # p6: "均衡条件は次を満たす。" (body of 定義 2.1)
        # p7: "命題 3.2.（短期均衡問題の解）" (heading+subtitle only)
        # p8: "解は一意である。" (body of 命題 3.2)
        (paper / "ja/parts/01-model.ja.txt").write_text(
            "\n\n".join(
                [
                    "この導入は通常の段落である",
                    "1.1 短期均衡",
                    "命題 3.1. 均衡は存在する。",
                    "ここでは前段の議論を補足する。",
                    "定義 2.1. (短期均衡)",
                    "均衡条件は次を満たす。",
                    "命題 3.2.（短期均衡問題の解）",
                    "解は一意である。",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (paper / "meta/structure.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "paragraphs": {
                        "01-model:1": {"kind": "heading", "level": 3},
                        "01-model:3": {"kind": "theorem", "label": "命題 3.2"},
                        "01-model:4": {"kind": "theorem", "label": "定義 2.1"},
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        doc = paper_ir.load_paper_document(paper)
        blocks = [b for b in doc.body_blocks if b.para_index > 0]
        # p1 should NOT be turned into a heading by the shifted hint
        self.assertEqual(blocks[0].kind, "paragraph")
        # p2 is still recognized as a heading via HEADING_NUM_JA
        self.assertEqual((blocks[1].kind, blocks[1].level), ("heading", 3))
        # p3 adopts its own label "命題 3.1" instead of shifted "命題 3.2"
        self.assertEqual((blocks[2].kind, blocks[2].label_title), ("theorem", "命題 3.1"))
        # p4 ignores shifted theorem hint "定義 2.1" because p5 starts with "定義 2.1"
        self.assertEqual(blocks[3].kind, "paragraph")
        # p5+p6 merged into one theorem block
        self.assertEqual((blocks[4].kind, blocks[4].label_title), ("theorem", "定義 2.1"))
        self.assertIn("均衡条件は次を満たす。", blocks[4].text)
        # p7+p8 merged into one theorem block
        self.assertEqual((blocks[5].kind, blocks[5].label_title), ("theorem", "命題 3.2"))
        self.assertIn("解は一意である。", blocks[5].text)

    def test_remark_synonym_does_not_drop_headings_and_moshi_label_not_duplicated(self):
        paper = self.root / "p2"
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "meta").mkdir(parents=True)
        (paper / "meta/page_map.json").write_text(
            json.dumps({"hub": {"title": "テスト"}, "children": [{"key": "01-s", "title": "1", "parts": ["01-s"]}]}),
            encoding="utf-8",
        )
        (paper / "ja/parts/01-s.ja.txt").write_text(
            "\n\n".join(["はじめに", "備考 1. これは注の同義訳である。", "定理 1", "もし価格が正ならば均衡は一意である。"]) + "\n",
            encoding="utf-8",
        )
        (paper / "meta/structure.json").write_text(
            json.dumps({
                "version": 2,
                "paragraphs": {
                    "01-s:1": {"kind": "heading", "level": 2},
                    "01-s:2": {"kind": "theorem", "label": "注 1"},
                    "01-s:3": {"kind": "theorem", "label": "定理 1"},
                },
            }),
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        blocks = [b for b in doc.body_blocks if b.para_index > 0]
        self.assertEqual((blocks[0].kind, blocks[0].text), ("heading", "はじめに"))
        self.assertEqual(blocks[1].kind, "theorem")
        md = render_obsidian.render_obsidian_markdown(doc)
        self.assertIn("> [!tip] 定理 1\n> もし価格が正ならば均衡は一意である．", md)
        self.assertNotIn("> 定理 1", md.split("> [!tip] 定理 1\n", 1)[1])


class UnnumberedDisplayPromotionTest(_Tmp):
    def test_render_latex_promotes_standalone_display_im_and_theorem_lines(self):
        paper = self.root / "p"
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "rebuild").mkdir(parents=True)
        (paper / "rebuild/inline-math.json").write_text(
            json.dumps(
                {
                    "inline": {
                        "0001": r"\displaystyle \sum_{i=1}^n x_i = 1",
                        "0002": r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}",
                        "0003": r"x > 0",
                    }
                }
            ),
            encoding="utf-8",
        )
        (paper / "ja/parts/01-main.ja.txt").write_text(
            "\n\n".join(
                [
                    "1. モデル",
                    "制約条件は次のように表される：",
                    "⟦IM:0001⟧",
                    "ここで、⟦IM:0003⟧ である。",
                    "命題 1. 次が成り立つ。\n⟦IM:0002⟧\nただし ⟦IM:0003⟧。",
                    "証明. 同様に\n⟦IM:0001⟧\nが成り立つ。",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        tex = render_latex.render_latex_document(doc)
        # Top-level IM:0001 promoted to equation*, without duplicate \displaystyle
        self.assertEqual(tex.count(r"\begin{equation*}"), 3)
        self.assertNotIn(r"\displaystyle \displaystyle", tex)
        # Continuation spacing before & after promoted equation* (single newline, no blank line)
        self.assertIn("表される：\n\\begin{equation*}", tex)
        self.assertIn("\\end{equation*}\nここで，$x > 0$ である．", tex)
        # Regular inline IM:0003 stays inline
        self.assertIn("$x > 0$", tex)


class RowTagsEndToEndTest(_Tmp):
    def test_tex_ingest_records_row_tags_and_normalizes_paragraphs(self):
        src = r"""\documentclass{article}
\begin{document}
\section{Model}
\begin{align}
  \text{[ST-SO]} &\quad \notag \\
  x + y &= 1 \label{eq:a} \\
  y &\ge 0 \label{eq:b}
\end{align}
\begin{subequations}
\begin{gather}
  u = 1 \label{eq:s1} \\
  v = 2 \label{eq:s2}
\end{gather}
\end{subequations}
See \eqref{eq:a}, \eqref{eq:b}, \eqref{eq:s1}, \eqref{eq:s2}.
\end{document}
"""
        main_tex = self.root / "main.tex"
        main_tex.write_text(src, encoding="utf-8")
        paper = self.root / "p"
        res = tex_ingest.ingest_tex_to_paper(main_tex, paper)
        self.assertEqual(res["unresolved_refs"], [])
        raw_eq = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_eq["row_tags"]["1-2"], ["", "1", "2"])
        self.assertEqual(raw_eq["row_tags"]["3a-3b"], ["3a", "3b"])
        # Paragraph count in sections/01-model.txt matches structure.json max index
        paras = [p for p in (paper / "sections/01-model.txt").read_text(encoding="utf-8").strip().split("\n\n") if p.strip()]
        struct = json.loads((paper / "meta/structure.json").read_text(encoding="utf-8"))["paragraphs"]
        max_idx = max(int(k.split(":")[1]) for k in struct if k.startswith("01-model:"))
        self.assertLessEqual(max_idx, len(paras))

    def test_paper_ir_fallback_and_latex_obsidian_row_tags_rendering(self):
        paper = self.root / "p"
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "rebuild").mkdir(parents=True)
        long_mid = " + ".join(f"a_{{{i}}} x_{{{i}}}" for i in range(1, 14))
        long_over = " + ".join(f"b_{{{i}}} y_{{{i}}}" for i in range(1, 22))
        (paper / "rebuild/equations.json").write_text(
            json.dumps(
                {
                    "equations": {
                        # Fallback M == B - A + 1 (short -> align)
                        "13-15": "\\begin{aligned}\nx &= 1 \\\\\ny &= 2 \\\\\nz &= 3\n\\end{aligned}",
                        # Fallback M == B - A + 2 with model label row (gathered -> gather)
                        "20-21": "\\begin{gathered}\n\\text{[ST-SO]} &\\quad \\\\\nu = 1 \\\\\nv = 2\n\\end{gathered}",
                        # Mismatched row count -> NO fallback
                        "115-116": "\\begin{aligned}\na &= 1 \\\\\nb &= 2 \\\\\nc &= 3 \\\\\nd &= 4\n\\end{aligned}",
                        # Medium visual width (72 < max_v <= 84 -> \small align)
                        "30-31": f"\\begin{{aligned}}\nf &= {long_mid} \\\\\ng &= 0\n\\end{{aligned}}",
                        # Very wide (max_v > 84 -> equation* + adjustbox + \qquad \text{(...)})
                        "40-41": f"\\begin{{aligned}}\nh &= {long_over} \\\\\nk &= 0\n\\end{{aligned}}",
                        # dcases inside row_tags for MathJax compat check
                        "50-51": "\\begin{aligned}\np &= \\begin{dcases} 1 & a \\\\ 0 & b \\end{dcases} \\\\\nq &= 2\n\\end{aligned}",
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (paper / "ja/parts/01-eqs.ja.txt").write_text(
            "\n\n".join(["1. 式", "⟦EQ:13-15⟧", "⟦EQ:20-21⟧", "⟦EQ:115-116⟧", "⟦EQ:30-31⟧", "⟦EQ:40-41⟧", "⟦EQ:50-51⟧"]) + "\n",
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        self.assertEqual(doc.equation_row_tags["13-15"], ["13", "14", "15"])
        self.assertEqual(doc.equation_row_tags["20-21"], ["", "20", "21"])
        self.assertNotIn("115-116", doc.equation_row_tags)

        # Verify visual width ranges match the 3 LaTeX branches
        v_mid = render_latex._visual_math_len(f"f &= {long_mid}")
        v_over = render_latex._visual_math_len(f"h &= {long_over}")
        self.assertTrue(72 < v_mid <= 84, v_mid)
        self.assertGreater(v_over, 84)

        tex = render_latex.render_latex_document(doc)
        self.assertIn("\\begin{align}\nx &= 1 \\tag{13} \\\\\ny &= 2 \\tag{14} \\\\\nz &= 3 \\tag{15}\n\\end{align}", tex)
        self.assertIn("\\begin{gather}\n\\text{[ST-SO]} &\\quad \\notag \\\\\nu = 1 \\tag{20} \\\\\nv = 2 \\tag{21}\n\\end{gather}", tex)
        self.assertIn("\\begin{equation}\\tag{115-116}", tex)
        self.assertIn("{\\small\n\\begin{align}\nf &= " + long_mid + " \\tag{30}", tex)
        self.assertIn("max width=0.96\\linewidth", tex)
        self.assertIn(r"\qquad \text{(40)}", tex)

        md = render_obsidian.render_obsidian_markdown(doc)
        self.assertIn("$$\n\\begin{align}\nx &= 1 \\tag{13} \\\\\ny &= 2 \\tag{14} \\\\\nz &= 3 \\tag{15}\n\\end{align}\n$$", md)
        self.assertNotIn("\\tag{13-15}", md)
        self.assertIn("$$\n\\begin{gather}\n\\text{[ST-SO]} &\\quad \\notag \\\\\nu = 1 \\tag{20} \\\\\nv = 2 \\tag{21}\n\\end{gather}\n$$", md)
        self.assertNotIn("\\tag{20-21}", md)
        self.assertIn("\\tag{115-116}", md)
        self.assertNotIn("dcases", md)

    def test_verify_tex_tags_uses_row_tags(self):
        paper = self.root / "p"
        for sub in ("rebuild", "meta", "sections", "ja/parts"):
            (paper / sub).mkdir(parents=True)
        pdf = paper / "source.pdf"
        with fitz.open() as d:
            pg = d.new_page()
            for idx, num in enumerate(["1a", "1b", "10", "12"]):
                pg.insert_text((500, 120 + idx * 40), f"({num})")
            d.save(pdf)
        (paper / "SOURCE.txt").write_text(str(pdf) + "\n", encoding="utf-8")
        (paper / "meta/structure.json").write_text(json.dumps({"source": "tex", "paragraphs": {}}), encoding="utf-8")
        (paper / "rebuild/equations.json").write_text(
            json.dumps(
                {
                    "equations": {"1a-1b": "a", "10-12": "b"},
                    "row_tags": {"1a-1b": ["1a", "1b"], "10-12": ["10", "", "12"]},
                }
            ),
            encoding="utf-8",
        )
        rep = audit_math.verify_tex_tags(paper, dry_run=True)
        self.assertTrue(rep["passed"], rep)
        self.assertEqual((rep["only_in_json"], rep["only_in_pdf"]), ([], []))


class TexFootnotesAndCaptionAndCalloutTest(_Tmp):
    def test_tex_footnotes_separate_and_do_not_collide_with_ieee_citations(self):
        src = r"""\documentclass{article}
\begin{document}
\section{Intro}
As shown in [1], equilibrium holds.\footnote{First note with $x > 0$.}
\section{Analysis}
Another remark.\footnote{Second note.}
\end{document}
"""
        main_tex = self.root / "main.tex"
        main_tex.write_text(src, encoding="utf-8")
        paper = self.root / "p"
        tex_ingest.ingest_tex_to_paper(main_tex, paper)
        s1 = (paper / "sections/01-intro.txt").read_text(encoding="utf-8")
        s2 = (paper / "sections/02-analysis.txt").read_text(encoding="utf-8")
        self.assertIn("As shown in [1], equilibrium holds.[^1]", s1)
        self.assertIn("[^1] First note with ⟦IM:0001⟧.", s1)
        self.assertIn("Another remark.[^2]", s2)
        self.assertIn("[^2] Second note.", s2)
        struct = json.loads((paper / "meta/structure.json").read_text(encoding="utf-8"))["paragraphs"]
        self.assertEqual(struct["01-intro:3"], {"kind": "footnote", "num": "1"})
        self.assertEqual(struct["02-analysis:3"], {"kind": "footnote", "num": "2"})

        # Translate (copy sections to ja/parts) and render both LaTeX and Markdown
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "ja/parts/01-intro.ja.txt").write_text(
            "1. はじめに\n\n文献[1]で示されたように、均衡が成り立つ[^1]。\n\n[^1] 最初の注記（⟦IM:0001⟧）。\n",
            encoding="utf-8",
        )
        (paper / "ja/parts/02-analysis.ja.txt").write_text(
            "2. 分析\n\n別の注記がある[^2]。\n\n[^2] 2番目の注記。\n",
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        self.assertEqual(sorted(doc.footnotes.keys()), ["1", "2"])

        tex = render_latex.render_latex_document(doc)
        # IEEE citation [1] preserved, while [^1] and [^2] become \footnote[1]{...} and \footnote[2]{...}
        self.assertIn("文献[1]で示されたように", tex)
        self.assertIn(r"\footnote[1]{最初の注記（$x > 0$）．}", tex)
        self.assertIn(r"\footnote[2]{2番目の注記．}", tex)

        md = render_obsidian.render_obsidian_markdown(doc)
        self.assertIn("均衡が成り立つ[^1]．", md)
        self.assertIn("[^1]: 最初の注記（$x > 0$）．", md)
        self.assertIn("[^2]: 2番目の注記．", md)

    def test_abstract_and_heading_footnotes_and_align_star_row_break(self):
        src = r"""\documentclass{article}
\begin{document}
\begin{abstract}
Abstract claim.\footnote{Abstract note.}
\end{abstract}
\section{Intro\footnote{Heading note.}}
\begin{align}
  a &= b \\*
  c &= d
\end{align}
\end{document}
"""
        main_tex = self.root / "main2.tex"
        main_tex.write_text(src, encoding="utf-8")
        paper = self.root / "p2"
        tex_ingest.ingest_tex_to_paper(main_tex, paper)
        eqs = json.loads((paper / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
        self.assertNotIn("*", eqs["1-2"])
        (paper / "ja/parts").mkdir(parents=True)
        for p in (paper / "sections").glob("*.txt"):
            (paper / "ja/parts" / f"{p.stem}.ja.txt").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        doc = paper_ir.load_paper_document(paper)
        # Abstract blocks must NOT contain the footnote text itself
        self.assertEqual(len(doc.abstract_blocks), 1)
        self.assertNotIn("Abstract note", doc.abstract_blocks[0].text)
        tex = render_latex.render_latex_document(doc)
        self.assertNotIn(r"\textasciicircum", tex)
        self.assertIn(r"\textsuperscript{[1]}", tex)
        self.assertIn(r"\texorpdfstring{\textsuperscript{[2]}}{[2]}", tex)
        self.assertIn(r"\section{注記}", tex)

    def test_visual_math_len_measures_max_stacked_branch_not_sum(self):
        dcases_row = (
            r"&\begin{dcases} \int_{h \in \mathcal{H}} Q_i(h)\mathrm{d}h = A_i & \mathrm{if}\quad r_i > 0 \\ "
            r"\int_{h \in \mathcal{H}} Q_i(h)\mathrm{d}h \le A_i & \mathrm{if}\quad r_i = 0 \end{dcases} "
            r"&&\forall i \in \mathcal{I},"
        )
        self.assertLessEqual(render_latex._visual_math_len(dcases_row), 72)

    def test_caption_label_normalization_ja_only(self):
        self.assertEqual(paper_ir.normalize_caption_label("TABLE II: パラメータ一覧"), "表 II: パラメータ一覧")
        self.assertEqual(paper_ir.normalize_caption_label("Table 1. 実験結果"), "表 1. 実験結果")
        self.assertEqual(paper_ir.normalize_caption_label("FIGURE 3—フロー図"), "図 3—フロー図")
        self.assertEqual(paper_ir.normalize_caption_label("FIG. 2: 収束曲線"), "図 2: 収束曲線")
        # Pure English captions untouched
        self.assertEqual(paper_ir.normalize_caption_label("TABLE II: Parameter summary"), "TABLE II: Parameter summary")
        self.assertEqual(paper_ir.normalize_caption_label("Figure 1. Flow chart"), "Figure 1. Flow chart")

        paper = self.root / "p"
        for sub in ("ja/parts", "rebuild/tables", "rebuild/tables-ja"):
            (paper / sub).mkdir(parents=True)
        (paper / "rebuild/tables/table-1.tsv").write_text("A\tB\n1\t2\n", encoding="utf-8")
        (paper / "rebuild/tables-ja/table-1.tsv").write_text("甲\t乙\n1\t2\n", encoding="utf-8")
        (paper / "ja/parts/01-t.ja.txt").write_text(
            "1. 結果\n\nTABLE II: 推定値の比較\n\n⟦TABLE:1⟧\n",
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        self.assertEqual(doc.tables["1"].caption, "表 II: 推定値の比較")

    def test_obsidian_merges_consecutive_theorem_callouts(self):
        paper = self.root / "p"
        (paper / "ja/parts").mkdir(parents=True)
        (paper / "rebuild").mkdir(parents=True)
        (paper / "rebuild/equations.json").write_text(json.dumps({"equations": {"1": "x = y"}}), encoding="utf-8")
        (paper / "rebuild/inline-math.json").write_text(
            json.dumps({"inline": {"0001": r"\displaystyle y = z"}}),
            encoding="utf-8",
        )
        (paper / "ja/parts/01-thm.ja.txt").write_text("1. 理論\n", encoding="utf-8")
        doc = paper_ir.load_paper_document(paper)
        doc.body_blocks = [
            paper_ir.Block(kind="theorem", text="命題 1. 第1条件が成り立つ。", label_title="命題 1"),
            paper_ir.Block(kind="theorem", text="命題 1. 第2条件も成り立つ。", label_title="命題 1"),
            paper_ir.Block(kind="display_eq", text="⟦EQ:1⟧", eq_num="1"),
            paper_ir.Block(kind="paragraph", text="⟦IM:0001⟧"),
            paper_ir.Block(kind="paragraph", text="このとき、解は一意である。"),
            paper_ir.Block(kind="paragraph", text="次に別の話題に移る。"),
            paper_ir.Block(kind="theorem", text="命題 2. 別の命題である。", label_title="命題 2"),
        ]
        md = render_obsidian.render_obsidian_markdown(doc)
        self.assertEqual(md.count("> [!tip] 命題 1"), 1)
        self.assertEqual(md.count("> [!tip] 命題 2"), 1)
        self.assertIn("> 第1条件が成り立つ．\n>\n> 第2条件も成り立つ．\n>\n> $$\n> x = y", md)
        self.assertIn("> このとき，解は一意である．", md)
        # Non-continuation prose stays outside the callout
        self.assertIn("\n次に別の話題に移る．\n", md)


class PdfFootnoteAndReferenceJoinTest(unittest.TestCase):
    def test_classify_line_footnote_below_horizontal_bar(self):
        bar = (72.0, 520.0, 210.0, 520.8)  # y=520 > 800*0.55=440, width=138 in [18, 360]
        full_table_rule = (72.0, 500.0, 520.0, 500.8)  # width=448 > 360 -> not footnote rule
        fn_ln = _make_line("1 This is a footnote.", y0=526.0, y1=534.0, size=8.8)
        me.classify_line(fn_ln, body_size=10.0, height=800.0, hits=[], page_bars=[bar], page_width=600.0)
        self.assertEqual(fn_ln.kind, "footnote")

        body_ln = _make_line("Normal body line below rule.", y0=526.0, y1=536.0, size=10.0)
        me.classify_line(body_ln, body_size=10.0, height=800.0, hits=[], page_bars=[bar], page_width=600.0)
        self.assertEqual(body_ln.kind, "paragraph")

        under_table = _make_line("Table note text.", y0=506.0, y1=514.0, size=8.8)
        me.classify_line(under_table, body_size=10.0, height=800.0, hits=[], page_bars=[full_table_rule], page_width=600.0)
        self.assertNotEqual(under_table.kind, "footnote")

    def test_can_join_lines_references_hanging_and_new_entries(self):
        edge = (72.0, 520.0)
        prev = _make_line(
            "Smith, J., & Doe, A. (2020). Equilibrium analysis of dynamic",
            x0=72.0, y0=100.0, x1=510.0, y1=110.0, edge=edge, kind="reference",
        )
        # Hanging-indent continuation line -> True
        hang = _make_line(
            "traffic assignment. Transportation Research Part B, 145, 1-20.",
            x0=92.0, y0=113.0, x1=420.0, y1=123.0, edge=edge, kind="reference",
        )
        self.assertTrue(me.can_join_lines(prev, hang))

        # Hanging-indent continuation across page break -> True
        hang_next_page = _make_line(
            "https://doi.org/10.1016/j.trb.2020.01.001",
            x0=92.0, y0=70.0, x1=320.0, y1=80.0, page=2, edge=edge, kind="reference",
        )
        self.assertTrue(me.can_join_lines(hang, hang_next_page))

        # New reference entries -> always False
        for new_txt in (
            "[2] Brown, K. (2021). Routing games.",
            "2. Brown, K. (2021). Routing games.",
            "Brown, K., & Lee, M. (2021). Routing games.",
            "OECD, 2021. Transport Outlook.",
            "———. (2022). Follow-up study.",
        ):
            nxt = _make_line(new_txt, x0=72.0, y0=126.0, x1=450.0, y1=136.0, edge=edge, kind="reference")
            self.assertFalse(me.can_join_lines(hang, nxt), new_txt)


class MdFlavorGfmTest(_Tmp):
    def _build_rich_paper(self) -> Path:
        paper = self.root / "p"
        for sub in ("ja/parts", "rebuild/tables", "rebuild/tables-ja", "meta"):
            (paper / sub).mkdir(parents=True)
        pdf = paper / "source.pdf"
        with fitz.open() as d:
            d.new_page().insert_text((50, 50), "This is a valid vector PDF test page with sufficient text characters for verify.")
            d.save(pdf)
        (paper / "SOURCE.txt").write_text(str(pdf) + "\n", encoding="utf-8")
        (paper / "meta/page_map.json").write_text(
            json.dumps(
                {
                    "hub": {"title": "GFM テスト論文", "citation": "Smith (2024). Test."},
                    "children": [
                        {"key": "00-abstract", "title": "表題・要旨", "parts": ["00-abstract"]},
                        {"key": "01-body", "title": "1. 本文", "parts": ["01-body"]},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (paper / "rebuild/glossary.json").write_text(
            json.dumps({"terms": [{"en": "VOT", "ja": "時間価値"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (paper / "rebuild/symbols.json").write_text(
            json.dumps({"symbols": [{"latex": "x", "ja": "流量", "page": 1}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (paper / "rebuild/tables/table-1.tsv").write_text("Param\tVal\na\t1\n", encoding="utf-8")
        (paper / "rebuild/tables-ja/table-1.tsv").write_text("変数\t値\na\t1\n", encoding="utf-8")
        (paper / "ja/parts/00-abstract.ja.txt").write_text(
            "責任著者: a@example.com\n\n本研究は均衡を分析する。\n",
            encoding="utf-8",
        )
        (paper / "ja/parts/01-body.ja.txt").write_text(
            "1. モデル\n\n命題 1. 均衡は存在する。\n\n証明. 自明である。\n\n表 1: パラメータ\n\n⟦TABLE:1⟧\n",
            encoding="utf-8",
        )
        return paper

    def test_gfm_flavor_output_and_obsidian_default_compat(self):
        paper = self._build_rich_paper()
        doc = paper_ir.load_paper_document(paper)
        md_obs = render_obsidian.render_obsidian_markdown(doc)
        md_gfm = render_obsidian.render_obsidian_markdown(doc, md_flavor="gfm")

        # Obsidian default still uses callouts and never leaks local file:// URLs
        self.assertIn("> [!abstract] 要旨", md_obs)
        self.assertIn("> [!tip] 命題 1", md_obs)
        self.assertIn("> [!note]- 証明", md_obs)
        self.assertIn("> [!example] 表 1: パラメータ", md_obs)
        self.assertNotIn("file://", md_obs)
        self.assertNotIn("./source.pdf", md_obs)
        self.assertIn("[原典PDF](./source.pdf)", render_obsidian.render_obsidian_markdown(doc, has_source_pdf=True))

        # GFM flavor emits zero Obsidian callouts and omits file:// link
        for tok in ("[!tip]", "[!abstract]", "[!quote]", "[!info]", "[!note]", "[!example]", "file://"):
            self.assertNotIn(tok, md_gfm, tok)
        self.assertIn("> **要旨**", md_gfm)
        self.assertIn("> **命題 1**", md_gfm)
        self.assertIn("<details>\n<summary>証明</summary>", md_gfm)
        self.assertIn("<details>\n<summary>記号・変数早見表", md_gfm)
        self.assertIn("<details>\n<summary>略語・英語表記一覧", md_gfm)
        self.assertIn("**表 1: パラメータ**\n\n| 変数 | 値 |", md_gfm)

    def test_cli_md_flavor_wiring(self):
        paper = self._build_rich_paper()
        out_dir = self.root / "out-gfm"
        rc = paper_ja.main(["build", str(paper), "--no-pdf", "--no-vault", "--out", str(out_dir), "--md-flavor", "gfm"])
        self.assertEqual(rc, 0)
        built_md = (out_dir / "paper.ja.md").read_text(encoding="utf-8")
        self.assertNotIn("[!tip]", built_md)
        self.assertIn("> **命題 1**", built_md)

        for argv in (["translate", "p"], ["build", "p"], ["sync-all", "p"]):
            seen = []
            real = paper_ja.argparse.ArgumentParser.parse_args

            def capture(parser, args=None, namespace=None):
                seen.append(real(parser, args, namespace))
                raise SystemExit(0)

            with mock.patch.object(paper_ja.argparse.ArgumentParser, "parse_args", capture), \
                    mock.patch("paper_ja.configure_utf8_stdio"), self.assertRaises(SystemExit):
                paper_ja.main(argv + ["--md-flavor", "gfm"])
            self.assertEqual(seen[0].md_flavor, "gfm", argv)


if __name__ == "__main__":
    unittest.main()
