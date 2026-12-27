#!/usr/bin/env python3
"""Regression tests for Round 4 fixes surfaced on `jacob2021`, `chen2026`, `shen2026`, and `li2022`."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import arxiv_tex_ingest  # noqa: E402
import audit_math  # noqa: E402
import math_extract_v2  # noqa: E402
import paper_ir  # noqa: E402
import plamo_translate  # noqa: E402
import render_latex  # noqa: E402
import verify_v2  # noqa: E402
import pymupdf as fitz  # noqa: E402


class Pilot4RegressionTests(unittest.TestCase):
    def test_bold_cell_preserves_double_asterisks_inside_math_spans(self):
        cell = r"**Model 1** ($^{*}p\lt 0.1;\ {}^{**}p\lt 0.05;\ {}^{***}p\lt 0.01$)"
        out = render_latex._bold_cell(cell)
        self.assertIn(r"\textbf{Model 1}", out)
        self.assertIn(r"($^{*}p\lt 0.1;\ {}^{**}p\lt 0.05;\ {}^{***}p\lt 0.01$)", out)
        self.assertNotIn(r"\textbf{p\lt", out)
        # R1: escaped `\$` or `$math$` inside `**...**` must not break bold conversion
        self.assertEqual(render_latex._bold_cell(r"**時間価値（\$/時）**"), r"\textbf{時間価値（\$/時）}")
        self.assertEqual(render_latex._bold_cell(r"**$\beta$ の係数**"), r"\textbf{$\beta$ の係数}")
        # R9: whitespace-only blank lines inside math collapse cleanly
        self.assertEqual(render_latex._normalize_math_for_unicode_math("a\n \n \nb"), "a\nb")

    def test_proof_deduplicates_trailing_inline_math_qed_square_and_inline_example_not_theorem(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "rebuild/inline-math.json").write_text(
                json.dumps({"inline": {"q1": r"\square"}}), encoding="utf-8"
            )
            (pdir / "sections/01-body.txt").write_text(
                "Theorem 1 (Uniqueness). Equilibrium is unique.\n\n"
                "Proof. Hence the claim holds. ⟦IM:q1⟧\n\n"
                "In the demand pattern introduced in Example 1 (Section 4.1), solo rides dominate.\n",
                encoding="utf-8",
            )
            (pdir / "ja/parts/01-body.ja.txt").write_text(
                "定理 1（一意性）。均衡は一意である。\n\n"
                "証明。ゆえに主張が成り立つ。⟦IM:q1⟧\n\n"
                "例1（第4.1節）で導入した需要パターンでは、単独乗車が支配的となる。\n",
                encoding="utf-8",
            )
            doc = paper_ir.load_paper_document(pdir)
            kinds = [(b.kind, b.label_title) for b in doc.body_blocks]
            self.assertEqual(kinds, [("theorem", "定理 1"), ("proof", "証明"), ("paragraph", None)])
            tex = render_latex.render_latex_document(doc)
            self.assertNotIn(r"$\square$\end{proof}", tex)
            self.assertIn(r"ゆえに主張が成り立つ．\end{proof}", tex)
        # R7: real theorems starting with `もし`/`とくに` or nested parens still match; spaced inline prose does not
        self.assertIsNotNone(paper_ir.THEOREM_JA.match("定理 1（一意性）もし価格が正ならば均衡は一意である。"))
        self.assertIsNotNone(paper_ir.THEOREM_JA.match("定理 1（一意性）とくに需要が弾力的なとき成立する。"))
        self.assertIsNotNone(paper_ir.THEOREM_JA.match("定理 1（Smith（2020）の結果）。均衡が存在する。"))
        self.assertIsNone(paper_ir.THEOREM_JA.match("例 1 （第4.1節）で導入した需要パターンでは。"))
        self.assertIsNone(paper_ir.THEOREM_JA.match("例1 (Section 4.1) で導入した需要パターンでは。"))

    def test_tex_ingest_align_blank_lines_math_eqref_and_natbib_bbl_macros(self):
        tex = r"""\documentclass{article}
\usepackage{amsmath}
\begin{document}
\title{Dynamic Ride-Sharing}
\author{Wang Chen \and Jintao Ke}
\section{Model}
\begin{align}
    \label{eq:c1}
    x_{kf} &\ge 0, \\
\text{s.t.}
    \label{eq:c2}
    \quad & y_{kf} \le x_{kf}, \\
    & \text{Constraints } \eqref{eq:c1}\text{--}\eqref{eq:c2}.
\end{align}
See \citet{chen2024a} and \eqref{eq:c1}.
\end{document}
"""
        bbl = r"""\begin{thebibliography}{9}
\providecommand{\natexlab}[1]{#1}
\providecommand{\doi}[1]{doi: #1}
\bibitem[Chen et~al.(2024{\natexlab{a}})Chen, Huang, and Ke]{chen2024a}
\bibinfo{author}{W.~Chen}, \bibinfo{author}{G.~Huang}, and \bibinfo{author}{J.~Ke}.
\newblock Ride-sharing pricing.
\newblock \emph{Transportation Research Part B}, 180:102, \bibinfo{year}{2024}{\natexlab{a}}. \urlprefix \doi{10.1016/j.trb.2024.01.001}.
\end{thebibliography}
"""
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "src"
            src_dir.mkdir()
            (src_dir / "main.tex").write_text(tex, encoding="utf-8")
            (src_dir / "main.bbl").write_text(bbl, encoding="utf-8")
            pdir = Path(td) / "paper"
            res = arxiv_tex_ingest.ingest_tex_to_paper(src_dir / "main.tex", pdir)
            self.assertEqual(res["unresolved_refs"], [])
            eqs = json.loads((pdir / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]
            eq_tex = eqs["1-3"]
            self.assertNotIn("\n\n", eq_tex)
            self.assertIn(r"\text{Constraints } (1)\text{--}(2).", eq_tex)
            self.assertNotIn("Equation (1)", eq_tex)
            sec = (pdir / "sections/01-model.txt").read_text(encoding="utf-8")
            self.assertIn("See Chen et al. (2024a) and Equation (1).", sec)
            refs = (pdir / "sections/99-references.txt").read_text(encoding="utf-8")
            self.assertIn("2024a.", refs)
            self.assertIn("W. Chen, G. Huang, and J. Ke.", refs)
            self.assertNotIn("authorW", refs)
            self.assertNotIn("year2024", refs)
            self.assertIn("doi:10.1016/j.trb.2024.01.001", refs)
            self.assertNotIn("natexlab", refs)
            self.assertNotIn(r"\doi", refs)
            self.assertNotIn(r"\urlprefix", refs)

    def test_single_paragraph_robust_angle_quote_and_clause_subfallback(self):
        para = (
            "Proof. Denote ⟦IM:im1⟧ and ⟦IM:im2⟧ to be the sets of profits under strategy 1 as ⟦IM:im3⟧ "
            "and strategy 2 as ⟦IM:im4⟧, respectively. Therefore ⟦IM:im5⟧ holds."
        )

        class DropUnquotedDoubleAppositiveServer:
            def translate_raw(self, user_text, **_kw):
                # Drop eqm_01/eqm_02 unless codes are angle-quoted `«eqm_01»`
                if "eqm_03" in user_text and "«" not in user_text:
                    return "証明。戦略1の利益集合をeqm_03、戦略2をeqm_04とする。", {}
                out = user_text
                out = out.replace("Proof.", "証明。")
                out = out.replace("Denote ", "").replace(" to be the sets of profits under strategy 1 as ", "を戦略1の利益集合")
                out = out.replace(" and strategy 2 as ", "および戦略2の利益集合").replace(", respectively.", "とする。")
                out = out.replace("Therefore ", "したがって").replace(" holds.", "が成り立つ。")
                return out, {}

        ja, ok = plamo_translate._translate_single_paragraph_robust(
            DropUnquotedDoubleAppositiveServer(), para, [], "", "plain", "08-app"
        )
        self.assertTrue(ok)
        for k in ("im1", "im2", "im3", "im4", "im5"):
            self.assertIn(f"⟦IM:{k}⟧", ja)

        # R4: clause sub-fallback must reject empty or untranslated English clauses and stray guillemets
        class DropClauseServer:
            def translate_raw(self, user_text, **_kw):
                if "eqm_" in user_text and ("and" in user_text or "«" in user_text):
                    return "壊れた訳", {}
                if "which is described" in user_text:
                    return "", {}
                return user_text.replace("Consider ", "") + "を考える", {}

        _, ok_bad = plamo_translate._translate_single_paragraph_robust(
            DropClauseServer(),
            "Consider ⟦IM:a⟧, which is described in detail below, and ⟦IM:b⟧.",
            [], "", "plain", "01-intro",
        )
        self.assertFalse(ok_bad)

    def test_range_hyphen_not_negative_number_and_rotated_landscape_page_extracted(self):
        self.assertEqual(verify_v2._extract_signed_numbers("savings of 5%-20% over 10-20 trips"), {"5": 1, "20": 2, "10": 1})
        self.assertEqual(verify_v2._extract_signed_numbers("z = -1.96 and (-20)"), {"-1.96": 1, "-20": 1})
        # R3: negative numbers after `)` or single `%` must remain negative
        self.assertEqual(verify_v2._extract_signed_numbers("0.12(0.03)-0.45 and CI 95%-1.96"), {"0.12": 1, "0.03": 1, "-0.45": 1, "95": 1, "-1.96": 1})

        doc = fitz.open()
        page = doc.new_page(width=595, height=842)
        # Insert sideways text + overbar at 90 degrees in mediabox space, then rotate page 90 so it becomes horizontal landscape
        page.insert_text((140, 680), "x", fontname="tiit", fontsize=10, rotate=90)
        sh = page.new_shape()
        sh.draw_rect(fitz.Rect(131.5, 674.0, 133.0, 681.0))
        sh.finish(fill=(0, 0, 0), color=None)
        sh.commit()
        page.set_rotation(90)
        bars = math_extract_v2.collect_horizontal_bars(page)
        lines = math_extract_v2.read_lines(doc)[0]
        tiles = audit_math.page_tiles(page)
        doc.close()
        self.assertEqual(len(bars), 1)
        self.assertTrue(len(tiles) >= 2)
        horiz = [ln for ln in lines if "rotated_text" not in ln.flags]
        self.assertEqual(len(horiz), 1)
        sig, toks = math_extract_v2.compute_span_signature(horiz[0].glyphs, 10.0, horiz[0].bbox[3], bars)
        self.assertEqual(math_extract_v2.try_auto_resolve_simple_inline(sig, toks), r"\bar{x}")

        # R2b: raster images on 90-degree rotated pages must also transform via rotation_matrix
        img_doc = fitz.open()
        img_page = img_doc.new_page(width=595, height=842)
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40), 0)
        img_page.insert_image(fitz.Rect(100, 600, 220, 760), pixmap=pix)
        img_page.insert_text((150, 700), "Label in figure", rotate=90)
        img_page.insert_text((420, 400), "Body sentence located elsewhere on landscape page.", rotate=90)
        img_page.set_rotation(90)
        raw_p = math_extract_v2.read_lines(img_doc)
        kept_p, _ = math_extract_v2.remove_figures(raw_p, img_doc)
        img_doc.close()
        self.assertEqual([ln.text for ln in kept_p[0]], ["Body sentence located elsewhere on landscape page."])

    def test_daily_quota_429_fails_immediately_without_sleeping(self):
        import email.message
        import io
        from unittest import mock
        import urllib.error

        client = plamo_translate.PlamoApiClient("plamo-3.0-translate-trial")
        client.url = "https://127.0.0.1:9/v1/chat/completions"
        client._key = "dummy_test_key"
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "77500"
        err_quota = urllib.error.HTTPError(client.url, 429, "Too Many Requests", hdrs, io.BytesIO(b""))

        class FakeOpener:
            def open(self, req, timeout=90):
                raise err_quota

        sleeps: list[float] = []
        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()), \
             mock.patch("time.sleep", side_effect=lambda s: sleeps.append(s)):
            with self.assertRaisesRegex(RuntimeError, "quota exhausted.*--backend local"):
                client.translate_raw("Hello")
        self.assertEqual(sleeps, [])

    def test_advent_custom_math_fonts_and_dot_italic_suffix_detection(self):
        # AdvPSMP / AdvGreek / AdvPi / AdvMath ASCII glyph bytes must be masked as math AND marked 'sym'
        # so try_auto_resolve_simple_inline leaves them as None (sent to Vision) instead of emitting raw ASCII.
        for font_name in ("AdvPSMP10", "AdvGreekM", "AdvPi1", "AdvMath-Italic"):
            ln = math_extract_v2.Line(
                page=1,
                glyphs=[{"text": "k", "bbox": [10.0, 10.0, 16.0, 20.0], "font": font_name, "size": 10.0}],
                source=0,
            )
            self.assertEqual(math_extract_v2.math_mask(ln), [True], font_name)
            sig, toks = math_extract_v2.compute_span_signature(ln.glyphs, 10.0, 20.0, [])
            self.assertEqual(toks[0]["style"], "sym", font_name)
            self.assertIsNone(math_extract_v2.try_auto_resolve_simple_inline(sig, toks), font_name)

        # Standard Unicode Latin italic with `.I` suffix (e.g. Taylor & Francis `AdvOTce3d9a73.I`) masks single-letter vars as italic.
        ln_it = math_extract_v2.Line(
            page=1,
            glyphs=[{"text": "r", "bbox": [10.0, 10.0, 15.0, 20.0], "font": "AdvOTce3d9a73.I", "size": 10.0}],
            source=0,
        )
        self.assertEqual(math_extract_v2.math_mask(ln_it), [True])
        # R5: AdvP4C / CMEX / TXEX Greek chars must remain `sym` (not auto-resolved)
        for font_name, ch in (("AdvP4C4E74", "μ"), ("CMEX10", "Σ")):
            ln_g = math_extract_v2.Line(
                page=1,
                glyphs=[{"text": ch, "bbox": [10.0, 10.0, 16.0, 20.0], "font": font_name, "size": 10.0}],
                source=0,
            )
            sig_g, toks_g = math_extract_v2.compute_span_signature(ln_g.glyphs, 10.0, 20.0, [])
            self.assertEqual(toks_g[0]["style"], "sym", font_name)
            self.assertIsNone(math_extract_v2.try_auto_resolve_simple_inline(sig_g, toks_g), font_name)

    def test_structure_hint_footnote_parses_leading_bare_number_and_colon_form(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "meta").mkdir(parents=True)
            (pdir / "sections/01-body.txt").write_text(
                "Claim holds.[^4]\n\n4 This can be shown easily.\n", encoding="utf-8"
            )
            (pdir / "ja/parts/01-body.ja.txt").write_text(
                "主張が成り立つ。[^4]\n\n4 これは容易に示せる。\n", encoding="utf-8"
            )
            (pdir / "meta/structure.json").write_text(
                json.dumps({"version": 2, "paragraphs": {"01-body:2": {"kind": "footnote"}}}),
                encoding="utf-8",
            )
            doc = paper_ir.load_paper_document(pdir)
            self.assertEqual(doc.footnotes, {"4": "これは容易に示せる。"})
            self.assertEqual([b.kind for b in doc.body_blocks], ["paragraph"])
            tex = render_latex.render_latex_document(doc)
            self.assertIn(r"\footnote[4]{これは容易に示せる．}", tex)
            self.assertNotIn("[^4]", tex)
            # R8: explicit `num` in structure_hint must take precedence over leading prose numbers like `100 台...`
            (pdir / "sections/01-body.txt").write_text(
                "Claim holds.[^4]\n\n100 vehicles were used.\n", encoding="utf-8"
            )
            (pdir / "ja/parts/01-body.ja.txt").write_text(
                "主張が成り立つ。[^4]\n\n100 台の車両を用いた。\n", encoding="utf-8"
            )
            (pdir / "meta/structure.json").write_text(
                json.dumps({"version": 2, "paragraphs": {"01-body:2": {"kind": "footnote", "num": "4"}}}),
                encoding="utf-8",
            )
            doc2 = paper_ir.load_paper_document(pdir)
            self.assertEqual(doc2.footnotes, {"4": "100 台の車両を用いた。"})

    def test_audit_math_skips_stale_candidate_occurrence_removed_from_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "_scratch/draft").mkdir(parents=True)
            pdf_path = Path(td) / "src.pdf"
            doc = fitz.open()
            p1 = doc.new_page()
            p1.insert_text((72, 100), "Random pickup time on page one.")
            p2 = doc.new_page()
            p2.insert_text((72, 100), "Expected pickup time for pooling is bounded above.")
            doc.save(str(pdf_path))
            doc.close()
            (pdir / "rebuild/equations.json").write_text(json.dumps({"equations": {}}), encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text(json.dumps({"inline": {"im1": "w_p"}}), encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text(
                "Expected pickup time for pooling ⟦IM:im1⟧ is bounded above.\n", encoding="utf-8"
            )
            # `c001` originally occurred in b001 (page 1), but draft repair replaced it in blocks.json
            (pdir / "_scratch/draft/blocks.json").write_text(
                json.dumps([
                    {"id": "b001", "page": 1, "kind": "paragraph", "text": "Random pickup time ⟦MC:c999⟧ on page one."},
                    {"id": "b002", "page": 2, "kind": "paragraph", "text": "Expected pickup time for pooling ⟦MC:c002⟧ is bounded above."},
                ]),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-candidates.v2.json").write_text(
                json.dumps({
                    "c001": {"raw": "wp", "signature": "w:italic:base|p:italic:sub", "occurrences": [
                        {"block": "b001", "page": 1},
                        {"block": "b_deleted_table", "page": 1},
                    ]},
                }),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-map.json").write_text(
                json.dumps({"c001": {"latex": "w_p"}}), encoding="utf-8"
            )
            with fitz.open(pdf_path) as rdoc:
                info = audit_math.collect_items(pdir, rdoc)
            self.assertEqual(info["unlocated"], [])
            self.assertEqual([(it["ref"], it["page"]) for it in info["items"]], [("im1", 2)])


if __name__ == "__main__":
    unittest.main()
