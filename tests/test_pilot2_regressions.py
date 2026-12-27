#!/usr/bin/env python3
"""Regression tests for Round 2 fixes & refactorings discovered on `castillo2016`."""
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
import math_extract_v2  # noqa: E402
import paper_ir  # noqa: E402
import render_latex  # noqa: E402
import verify_v2  # noqa: E402
import pymupdf as fitz  # noqa: E402


class Pilot2RegressionTests(unittest.TestCase):
    def test_math_stamp_stays_valid_after_tables_ja_translation_unless_math_corrupted(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild/tables").mkdir(parents=True)
            pdf_path = Path(td) / "source.pdf"
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((72, 72), "Parameter alpha equals 10 in baseline equilibrium.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text(
                "Parameter alpha equals 10 in baseline equilibrium.\n\n⟦TABLE:1⟧\n", encoding="utf-8"
            )
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text('{"inline": {}}\n', encoding="utf-8")
            (pdir / "rebuild/tables/table-1.tsv").write_text("Parameter\tValue\n$\\alpha$\t10\n", encoding="utf-8")

            def ok_vision(_model, _sys, content):
                items_json = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
                reply = []
                for it in items_json:
                    is_canary = it.get("current_latex") != r"\alpha"
                    reply.append({
                        "id": it["id"],
                        "printed_latex": r"\alpha",
                        "diff_note": "canary" if is_canary else "",
                        "status": "mismatch" if is_canary else "ok",
                        "fixed_latex": r"\alpha" if is_canary else "",
                    })
                return json.dumps(reply), {"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0}

            rep1 = audit_math.audit_math(pdir, model="claude-opus-5-6", vision=ok_vision)
            self.assertTrue(rep1["passed"])
            self.assertEqual(rep1["math_canary_recall"], 1.0)
            self.assertTrue(paper_ir.math_stamp_valid(pdir))

            # Simulate `translate` creating `rebuild/tables-ja/table-1.tsv` with matching math spans
            (pdir / "rebuild/tables-ja").mkdir(parents=True)
            (pdir / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t値\n$\\alpha$\t10\n", encoding="utf-8")
            self.assertTrue(paper_ir.math_stamp_valid(pdir), "math stamp must remain valid after prose table translation")

            # Re-running cached audit-math returns recall=None for 0-call run while preserving 1.0 in stamp
            rep2 = audit_math.audit_math(pdir, model="claude-opus-5-6", vision=ok_vision)
            self.assertTrue(rep2["passed"])
            self.assertIsNone(rep2["math_canary_recall"])
            stamp2 = json.loads((pdir / "meta/math_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(stamp2["math_canary_recall"], 1.0)

            # Corrupting a math span in tables-ja MUST invalidate math_stamp_valid!
            (pdir / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t値\n$\\beta$\t10\n", encoding="utf-8")
            self.assertFalse(paper_ir.math_stamp_valid(pdir))

    def test_leading_cover_pages_skips_double_repository_and_publisher_covers(self):
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((72, 72), "Delft University of Technology Document Version Final published version Citation (APA) de Ruijter (2023)")
        p2 = doc.new_page()
        p2.insert_text((72, 72), "Full Terms & Conditions of access and use can be found at https://www.tandfonline.com/loi/gtpt20")
        p3 = doc.new_page()
        p3.insert_text((72, 72), "Ride-pooling adoption, efficiency and level of service Abstract We study ride-pooling.")
        self.assertEqual(math_extract_v2.leading_cover_pages(doc), [1, 2])
        doc.close()

        # JSTOR cover on p.1 + body p.2 carrying "All use subject to JSTOR Terms and Conditions" footer must only skip [1]
        doc2 = fitz.open()
        jp1 = doc2.new_page()
        jp1.insert_text((72, 72), "JSTOR is a not-for-profit service that helps scholars. Your use of the JSTOR archive indicates acceptance.")
        jp2 = doc2.new_page()
        jp2.insert_text((72, 72), "1. Introduction We analyze congestion pricing. All use subject to JSTOR Terms and Conditions")
        self.assertEqual(math_extract_v2.leading_cover_pages(doc2), [1])
        doc2.close()

    def test_proof_leading_ideographic_period_and_intended_doi_note_and_numeric_units(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "rebuild/STATUS.md").write_text(
                "# Status\nintended_title: Test\nintended_doi: なし（会議版 DOI は 10.1145/3033274.3085098）\nintended_authors_year: Smith (2016)\n",
                encoding="utf-8",
            )
            (pdir / "sections/01-body.txt").write_text("Proof. It holds within 100 m with R2 = .26.\n", encoding="utf-8")
            (pdir / "ja/parts/01-body.ja.txt").write_text("証明。100m以内で決定係数は0.26である。\n", encoding="utf-8")
            doc = paper_ir.load_paper_document(pdir)
            self.assertEqual(doc.doi, "")
            (pdir / "rebuild/STATUS.md").write_text(
                "# Status\nintended_title: Test\nintended_doi: DOI: 10.1016/j.trb.2020.01.001（刊行版）\nintended_authors_year: Smith (2020)\n",
                encoding="utf-8",
            )
            self.assertEqual(paper_ir.load_paper_document(pdir).doi, "10.1016/j.trb.2020.01.001")
            tex = render_latex.render_latex_document(doc)
            self.assertNotIn(r"\begin{proof}[\text{\sffamily\gtfamily\bfseries 証明}]．", tex)
            self.assertIn("100m以内で", tex)
            self.assertEqual(
                verify_v2._drop_comma_only([".26", "100"], "within 100 m with R2 = .26", "100m以内で0.26である"),
                [],
            )


if __name__ == "__main__":
    unittest.main()
