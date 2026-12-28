#!/usr/bin/env python3
"""Regression tests for Round 5 fixes & refactorings discovered on `wang2025`."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audit_math  # noqa: E402
import common  # noqa: E402
import paper_ir  # noqa: E402
import render_latex  # noqa: E402
import render_obsidian  # noqa: E402
import pymupdf as fitz  # noqa: E402


class Pilot5RegressionTests(unittest.TestCase):
    def test_parse_reply_preserves_multiline_json_newlines_and_escapes_all_bare_latex(self):
        # Proper RFC JSON multi-line environments, CRLF, tab indentation, multi-letter line starts, and multi-line notes
        cases = [
            "\\begin{aligned}\nh_{1}(0)=\\frac{D}{A(\\beta)^{\\alpha_r}}>0 \\\\\nh_{2}(0)=0\n\\end{aligned}",
            "\\begin{aligned}\ne^{x}&=1\n\\end{aligned}",
            "\\begin{gathered}\nu = 1 \\\\\nv = 2\n\\end{gathered}",
            "\\begin{aligned}\ni &= 1\n\\end{aligned}",
            "\\begin{aligned}\n  e^{x} &= \\nu + 1\r\n\\end{aligned}",
            "\\begin{aligned}\nx &= 1 \\\\\nu &= 2\n\\end{aligned}",
            "\\begin{aligned}\nx &= 1 \\\\\ne^x &= 2\n\\end{aligned}",
            "\\begin{aligned}\nx &= 1 \\\\\ni &= 2\n\\end{aligned}",
            "\\begin{aligned}\nOD_{1} &= a \\\\\nEU^* &= b\n\\end{aligned}",
            "\\begin{aligned}\r\ne^x &= 1\r\n\\end{aligned}",
            "\\begin{aligned}\n\tx &= 1\n\\end{aligned}",
            "\\begin{aligned}\nx &= 1 \\\\[4pt]\nu &= 2\n\\end{aligned}",
            "First line.\nSecond line differs.",
        ]
        for idx, formula in enumerate(cases):
            payload = json.dumps([{"id": f"m{idx:03d}", "status": "mismatch", "fixed_latex": formula, "diff_note": formula}])
            parsed = audit_math.parse_reply(payload)
            self.assertEqual(parsed[0]["fixed_latex"], formula)
            self.assertEqual(parsed[0]["diff_note"], formula)

        # Bare unescaped LaTeX backslashes including known `\n`/`\t` macros (`\nolimits`, `\nRightarrow`, `\tag`)
        bare_cases = [
            r"\beta + \nu \neq \nabla x \notin S \times T \tilde{P}",
            r"\theta = 1",
            r"\nu_0",
            r"\tau + \times 3 + \text{if}",
            r"\neq 0",
            r"\nabla f",
            r"a \textcolor{red}{x} + \nwarrow b + \trianglelefteq c",
            r"\sum\nolimits_{i} x_i + \nRightarrow y + \nsubset z",
        ]
        for idx, expected in enumerate(bare_cases):
            raw_single = f'[{{"id": "b{idx:02d}", "status": "mismatch", "fixed_latex": "{expected}"}}]'
            self.assertEqual(audit_math.parse_reply(raw_single)[0]["fixed_latex"], expected)

        # Mixed escaping (`\\begin` escaped, `\beta`/`\frac`/`\nu`/`\tag` bare) and fully unescaped multi-line environments
        mixed_cases = [
            ('[{"id":"m100","fixed_latex":"\\\\begin{aligned}\\ne^{x}&=\\beta\\n\\\\end{aligned}"}]', "\\begin{aligned}\ne^{x}&=\\beta\n\\end{aligned}"),
            ('[{"id":"m101","fixed_latex":"\\\\begin{aligned}\\ne^{x}&=\\frac{1}{2}\\n\\\\end{aligned}"}]', "\\begin{aligned}\ne^{x}&=\\frac{1}{2}\n\\end{aligned}"),
            ('[{"id":"m102","fixed_latex":"\\begin{aligned}\\ne^{x}&=1\\n\\end{aligned}"}]', "\\begin{aligned}\ne^{x}&=1\n\\end{aligned}"),
            ('[{"id":"m103","fixed_latex":"\\\\begin{aligned}\\ne^{x}&=\\beta \\\\\\\\\\nu &= \\nu_0\\n\\\\end{aligned}"}]', "\\begin{aligned}\ne^{x}&=\\beta \\\\\\nu &= \\nu_0\n\\end{aligned}"),
            ('[{"id":"m104","fixed_latex":"\\\\alpha &= \\nu_0"}]', r"\alpha &= \nu_0"),
            ('[{"id":"m105","fixed_latex":"x \\neq y \\\\in S"}]', r"x \neq y \in S"),
            ('[{"id":"m106","fixed_latex":"2 \\times 3 + \\\\alpha"}]', r"2 \times 3 + \alpha"),
            ('[{"id":"m107","fixed_latex":"\\\\left( x \\right)"}]', r"\left( x \right)"),
            ('[{"id":"m108","fixed_latex":"x \\ne y + \\\\alpha"}]', r"x \ne y + \alpha"),
            ('[{"id":"m109","fixed_latex":"\\\\begin{aligned} \\ne^{x}&=\\beta\\n\\\\end{aligned}"}]', "\\begin{aligned} \ne^{x}&=\\beta\n\\end{aligned}"),
            ('[{"id":"m110","fixed_latex":"\\\\ \\nu_0"}]', r"\ \nu_0"),
            (
                '[{"id":"m111","fixed_latex":"\\\\begin{aligned}\\n\\\\frac{1}{2} + \\theta \\times \\rho \\neq 0\\n\\\\end{aligned}"}]',
                "\\begin{aligned}\n\\frac{1}{2} + \\theta \\times \\rho \\neq 0\n\\end{aligned}",
            ),
            (
                '[{"id":"m112","fixed_latex":"\\\\begin{aligned}\\n\\frac{1}{2}=x\\n\\tag{3}\\n\\\\end{aligned}"}]',
                "\\begin{aligned}\n\\frac{1}{2}=x\n\\tag{3}\n\\end{aligned}",
            ),
        ]
        for raw_json, expected in mixed_cases:
            self.assertEqual(audit_math.parse_reply(raw_json)[0]["fixed_latex"], expected)

    def test_collect_items_skips_phantom_duplicate_page_and_preserves_extra_uses_in_any_order(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "_scratch/draft").mkdir(parents=True)
            pdf_path = Path(td) / "source.pdf"

            doc = fitz.open()
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Lemma 3. First case holds if:")
            p1.insert_text((72, 100), "(the middle curve in Fig. 3) and P >= Pv.")
            p1.insert_text((72, 130), "Upper curve anchor on page one.")
            p2 = doc.new_page()
            p2.insert_text((72, 72), "Fig. 3. Critical values with respect to Pe.")
            p2.insert_text((72, 100), "(the middle curve in Fig. 3) and P <= Pv.")
            p3 = doc.new_page()
            p3.insert_text((72, 72), "Unique anchor text located exclusively on page three.")
            p3.insert_text((72, 100), "(the middle curve in Fig. 3) and P <= Pv.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text(
                "Lemma 3. First case holds if:\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im1⟧.\n\n"
                "Upper curve anchor on page one.\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im2⟧.\n\n"
                "⟦FIG:3⟧\n\n"
                "Fig. 3. Critical values with respect to Pe.\n",
                encoding="utf-8",
            )
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text(
                json.dumps({"inline": {"im1": r"\tilde{P}_e \ge \tilde{P}_e^v", "im2": r"\tilde{P}_e \le \tilde{P}_e^v"}}) + "\n",
                encoding="utf-8",
            )
            blocks = [
                {"id": "b1", "page": 1, "text": "(the middle curve in Fig. 3) and ⟦MC:c0001⟧."},
                {"id": "b2", "page": 1, "text": "Upper curve anchor on page one."},
                {"id": "b3", "page": 2, "text": "Fig. 3. Critical values with respect to Pe."},
                {"id": "b4", "page": 2, "text": "(the middle curve in Fig. 3) and ⟦MC:c0002⟧."},
                {"id": "b5", "page": 3, "text": "Unique anchor text located exclusively on page three."},
                {"id": "b6", "page": 3, "text": "(the middle curve in Fig. 3) and P <= Pv."},
            ]
            cands = {
                "c0001": {"raw": "Pe >= Pv", "occurrences": [{"page": 1, "block": "b1"}]},
                "c0002": {"raw": "Pe <= Pv", "occurrences": [{"page": 2, "block": "b4"}]},
            }
            mmap = {
                "c0001": {"latex": r"\tilde{P}_e \ge \tilde{P}_e^v"},
                "c0002": {"latex": r"\tilde{P}_e \le \tilde{P}_e^v"},
            }
            (pdir / "_scratch/draft/blocks.json").write_text(json.dumps(blocks), encoding="utf-8")
            (pdir / "_scratch/draft/math-candidates.v2.json").write_text(json.dumps(cands), encoding="utf-8")
            (pdir / "_scratch/draft/math-map.json").write_text(json.dumps(mmap), encoding="utf-8")

            with fitz.open(pdf_path) as d:
                collected = audit_math.collect_items(pdir, d)
            im2_pages = [it["page"] for it in collected["items"] if it["kind"] == "IM" and it["ref"] == "im2"]
            self.assertEqual(im2_pages, [2], "1-occurrence im2 on page 2 must not get a phantom duplicate check on page 1")

            # Extra hand-typed occurrence on page 3 with overlapping context MUST NOT be dropped even when placed FIRST!
            (pdir / "sections/01-body.txt").write_text(
                "Unique anchor text located exclusively on page three.\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im2⟧.\n\n"
                "Upper curve anchor on page one.\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im2⟧.\n\n"
                "⟦FIG:3⟧\n\n"
                "Fig. 3. Critical values with respect to Pe.\n",
                encoding="utf-8",
            )
            with fitz.open(pdf_path) as d2:
                collected_first = audit_math.collect_items(pdir, d2)
            pages_first = sorted(it["page"] for it in collected_first["items"] if it["kind"] == "IM" and it["ref"] == "im2")
            self.assertIn(3, pages_first)
            self.assertIn(2, pages_first)

            # Reversing the order must yield the exact same set of checked pages!
            (pdir / "sections/01-body.txt").write_text(
                "Upper curve anchor on page one.\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im2⟧.\n\n"
                "⟦FIG:3⟧\n\n"
                "Fig. 3. Critical values with respect to Pe.\n\n"
                "Unique anchor text located exclusively on page three.\n\n"
                "(the middle curve in Fig. 3) and ⟦IM:im2⟧.\n",
                encoding="utf-8",
            )
            with fitz.open(pdf_path) as d3:
                collected_second = audit_math.collect_items(pdir, d3)
            pages_second = sorted(it["page"] for it in collected_second["items"] if it["kind"] == "IM" and it["ref"] == "im2")
            self.assertEqual(pages_first, pages_second)

    def test_update_translation_meta_preserves_stale_source_hash_for_auto_patch(self):
        self.assertEqual(
            common.normalize_pct_ranges("5%-20% and 0.12(0.03)-0.45 and 95%-1.96"),
            "5%–20% and 0.12(0.03)-0.45 and 95%-1.96",
        )
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "01.txt"
            ja = Path(td) / "01.ja.txt"
            meta_p = Path(str(ja) + ".meta.json")
            src.write_bytes(b"\xef\xbb\xbfHello\r\n")
            ja.write_text("こんにちは\n", encoding="utf-8")

            common.update_translation_meta(ja, src, reason="audit_math fix", create_if_missing=False)
            self.assertFalse(meta_p.exists())

            common.update_translation_meta(
                ja, src, reason="audit_paper auto-patch", create_if_missing=True, refresh_source_hash=False
            )
            self.assertTrue(meta_p.exists())
            old_src_hash = common.sha256_text("Hello\n")
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            self.assertEqual(meta["source_hash"], old_src_hash)

            # Out-of-band source edit must stay visible after `audit_paper auto-patch` (`refresh_source_hash=False`),
            # while `audit_math fix` (`refresh_source_hash=True`) updates both hashes.
            src.write_text("Hello changed\n", encoding="utf-8")
            common.update_translation_meta(
                ja, src, reason="audit_paper auto-patch", create_if_missing=True, refresh_source_hash=False
            )
            self.assertEqual(json.loads(meta_p.read_text(encoding="utf-8"))["source_hash"], old_src_hash)

            common.update_translation_meta(
                ja, src, reason="audit_math fix", create_if_missing=False, refresh_source_hash=True
            )
            self.assertEqual(
                json.loads(meta_p.read_text(encoding="utf-8"))["source_hash"],
                common.sha256_text("Hello changed\n"),
            )

    def test_front_matter_and_table_caret_footnotes_do_not_hijack_bracket_citations(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "meta").mkdir(parents=True)
            (pdir / "rebuild/tables").mkdir(parents=True)
            (pdir / "rebuild/tables-ja").mkdir(parents=True)
            (pdir / "meta/page_map.json").write_text(
                json.dumps({"hub": {"title": "サンプル題名[^3]"}}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            (pdir / "sections/00-front.txt").write_text(
                "Sample Title[^3]\n\nAlice[^1] and Bob[^2]\n\nAbstract: We study coherent risk.\n\n"
                "[^1] Univ A\n\n[^2] Univ B\n\n[^3] Grant note\n",
                encoding="utf-8",
            )
            (pdir / "ja/parts/00-front.ja.txt").write_text(
                "サンプル題名[^3]\n\nAlice[^1] および Bob[^2]\n\n要旨：コヒーレントリスクを研究する。\n\n"
                "[^1] A大学\n\n[^2] B大学\n\n[^3] 助成注記\n",
                encoding="utf-8",
            )
            (pdir / "sections/01-intro.txt").write_text(
                "1. Introduction\n\nPrior works [1] and [2] and tC[3] show convexity.\n\n"
                "Table 1: Parameters[^4]\n\n⟦TABLE:1⟧\n\n[^4] Table caption note\n\n[^5] Cell note\n",
                encoding="utf-8",
            )
            (pdir / "ja/parts/01-intro.ja.txt").write_text(
                "1. はじめに\n\n先行研究 [1] および [2] ならびに tC[3] は凸性を示す。\n\n"
                "表1：パラメータ[^4]\n\n⟦TABLE:1⟧\n\n[^4] 表キャプション注記\n\n[^5] セル注記\n",
                encoding="utf-8",
            )
            (pdir / "rebuild/tables/table-1.tsv").write_text("Item\tValue\nAlpha[^5]\t10\n", encoding="utf-8")
            (pdir / "rebuild/tables-ja/table-1.tsv").write_text("項目\t値\nアルファ[^5]\t10\n", encoding="utf-8")
            (pdir / "sections/99-references.txt").write_text("[1] Artzner (1999)\n\n[2] Pflug (2000)\n", encoding="utf-8")
            (pdir / "ja/parts/99-references.ja.txt").write_text("[1] Artzner (1999)\n\n[2] Pflug (2000)\n", encoding="utf-8")

            doc = paper_ir.load_paper_document(pdir)
            tex = render_latex.render_latex_document(doc)
            md = render_obsidian.render_obsidian_markdown(doc)
            self.assertIn("先行研究 [1] および [2] ならびに tC[3] は凸性を示す", tex)
            self.assertNotIn(r"\footnote[1]{A大学}", tex)
            self.assertNotIn(r"\textasciicircum{}3", tex)
            self.assertNotIn(r"\textasciicircum{}4", tex)
            self.assertNotIn(r"\textasciicircum{}5", tex)
            self.assertIn(r"\textsuperscript{[3]}", tex)
            self.assertIn(r"\textsuperscript{[4]}", tex)
            self.assertIn(r"\textsuperscript{[5]}", tex)
            self.assertIn(r"\section{注記}", tex)
            for n, txt in (("1", "A大学"), ("2", "B大学"), ("3", "助成注記"), ("4", "表キャプション注記"), ("5", "セル注記")):
                self.assertIn(f"[^{n}]: {txt}", md)
                self.assertNotIn(f"- **[{n}]**", md)


if __name__ == "__main__":
    unittest.main()
