#!/usr/bin/env python3
"""Regression tests for defects discovered during Pilot 1 (`castillo2017`) and Opus diff review."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audit_math  # noqa: E402
import audit_paper  # noqa: E402
import common  # noqa: E402
import math_extract_v2  # noqa: E402
import paper_ir  # noqa: E402
import paper_ja  # noqa: E402
import pymupdf as fitz  # noqa: E402


class Pilot1RegressionTests(unittest.TestCase):
    def test_run_utf8_strips_nested_claudecode_env(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}, clear=False):
            proc = common.run_utf8(
                [sys.executable, "-c", "import os, json; print(json.dumps({'c': os.environ.get('CLAUDECODE'), 'e': os.environ.get('CLAUDE_CODE_ENTRYPOINT')}))"]
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {"c": None, "e": None})

    def test_audit_math_zero_math_and_url_false_candidate_passes(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "paper"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "_scratch/draft").mkdir(parents=True)

            pdf_path = Path(td) / "source.pdf"
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((72, 72), "Full version at https://ssrn.com/sol3/abstract=2890666.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text(
                "Full version at https://ssrn.com/sol3/abstract=2890666.\n", encoding="utf-8"
            )
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text('{"inline": {}}\n', encoding="utf-8")
            (pdir / "_scratch/draft/blocks.json").write_text(
                json.dumps([{"id": "b0001", "page": 1, "kind": "paragraph", "text": "Full version at https://ssrn.com/sol3/abstract⟦MC:c0001⟧."}]),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-candidates.v2.json").write_text(
                json.dumps({"c0001": {"raw": "=2890666", "signature": "=:op|2890666:num", "occurrences": [{"block": "b0001", "page": 1, "bbox": [72, 60, 200, 80]}]}}),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-map.json").write_text(json.dumps({"c0001": False}), encoding="utf-8")

            def fail_vision(*_a, **_kw):
                raise AssertionError("vision should not be called when 0 math items and URL-only false candidate exist")

            report = audit_math.audit_math(pdir, model="claude-opus-5-6", vision=fail_vision)
            self.assertTrue(report["passed"])
            self.assertEqual(report["items"], 0)
            self.assertIsNone(report["math_canary_recall"])
            self.assertTrue(paper_ir.math_stamp_valid(pdir))

    def test_audit_math_rejects_rubber_stamp_on_simple_and_table_formulas_and_checks_non_url_false(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "paper"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild/tables").mkdir(parents=True)
            (pdir / "_scratch/draft").mkdir(parents=True)

            pdf_path = Path(td) / "source.pdf"
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((72, 72), "In equilibrium the decision variable x satisfies the constraint and lambda_i=2 holds. Parameter Value.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text(
                "In equilibrium the decision variable ⟦IM:im1⟧ satisfies the constraint and λi=2 holds.\n\n⟦TABLE:1⟧\n",
                encoding="utf-8",
            )
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text('{"inline": {"im1": "x"}}\n', encoding="utf-8")
            (pdir / "rebuild/tables/table-1.tsv").write_text("Parameter\tValue\n$\\alpha$\t10\n", encoding="utf-8")
            (pdir / "_scratch/draft/blocks.json").write_text(
                json.dumps([{"id": "b0001", "page": 1, "kind": "paragraph", "text": "In equilibrium the decision variable x satisfies the constraint and ⟦MC:c0001⟧ holds."}]),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-candidates.v2.json").write_text(
                json.dumps({"c0001": {"raw": "λi=2", "signature": "λ:base|i:sub|=:op|2:num", "occurrences": [{"block": "b0001", "page": 1, "bbox": [72, 60, 150, 80]}]}}),
                encoding="utf-8",
            )
            (pdir / "_scratch/draft/math-map.json").write_text(json.dumps({"c0001": False}), encoding="utf-8")

            # Non-URL mathy candidate marked False must appear as TEXT_CHECK, and simple/table math must plant canaries!
            with fitz.open(pdf_path) as d_open:
                collected = audit_math.collect_items(pdir, d_open)
            kinds = [it["kind"] for it in collected["items"]]
            self.assertIn("TEXT_CHECK", kinds)
            canaries = audit_math.make_canaries(collected["items"])
            self.assertGreaterEqual(len(canaries), 1)

            # A rubber-stamp reader returning "ok" for everything (including canaries) MUST fail!
            def rubber_stamp(_model, _sys, content):
                prompt_txt = content[-1]["text"]
                items_json = json.loads(prompt_txt.split("Items:\n", 1)[1])
                reply = [{"id": it["id"], "printed_latex": it.get("current_latex", ""), "diff_note": "", "status": "ok", "fixed_latex": ""} for it in items_json]
                return json.dumps(reply), {"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0}

            rep = audit_math.audit_math(pdir, model="claude-opus-5-6", vision=rubber_stamp, use_cache=False)
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["math_canary_recall"], 0.0)

    def test_audit_math_recovers_after_transient_first_call_error(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "paper"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            pdf_path = Path(td) / "source.pdf"
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((72, 72), "We set x_i = 1 in equilibrium.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text("We set ⟦IM:im1⟧ in equilibrium.\n", encoding="utf-8")
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text('{"inline": {"im1": "x_i = 1"}}\n', encoding="utf-8")

            calls = {"n": 0}

            def flaky_vision(_model, _sys, content):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("transient network hiccup")
                prompt_txt = content[-1]["text"]
                items_json = json.loads(prompt_txt.split("Items:\n", 1)[1])
                reply = []
                for it in items_json:
                    is_canary = it.get("current_latex") != "x_i = 1"
                    reply.append({
                        "id": it["id"],
                        "printed_latex": "x_i = 1",
                        "diff_note": "mismatch" if is_canary else "",
                        "status": "mismatch" if is_canary else "ok",
                        "fixed_latex": "x_i = 1" if is_canary else "",
                    })
                return json.dumps(reply), {"input_tokens": 10, "output_tokens": 10, "cost_usd": 0.0}

            rep = audit_math.audit_math(pdir, model="claude-opus-5-6", vision=flaky_vision, use_cache=False)
            self.assertTrue(rep["passed"])
            self.assertEqual(rep["math_canary_recall"], 1.0)

    def test_url_equals_excluded_from_math_mask_and_ligatures_repaired_safely(self):
        text = "Available at https://ssrn.com/sol3/abstract=2890666."
        glyphs = [
            {"text": ch, "bbox": [10.0 + idx * 5.0, 10.0, 15.0 + idx * 5.0, 20.0], "font": "LinLibertineT", "size": 10.0}
            for idx, ch in enumerate(text)
        ]
        line = math_extract_v2.Line(1, glyphs, 0)
        mask = math_extract_v2.math_mask(line)
        self.assertFalse(any(mask))

        broken_word = [
            {"text": ch, "bbox": [10.0 + idx * 5.0, 10.0, 15.0 + idx * 5.0, 20.0], "font": "LinLibertineT", "size": 10.0}
            for idx, ch in enumerate("htps://")
        ]
        repaired = math_extract_v2._repair_broken_ligatures(broken_word, {"https"}, {"https"})
        self.assertEqual("".join(g["text"] for g in repaired), "https://")

        # Short italic variable product `Te` must NOT be expanded to `The`
        italic_te = [
            {"text": ch, "bbox": [10.0 + idx * 5.0, 10.0, 15.0 + idx * 5.0, 20.0], "font": "CMMI10-Italic", "size": 10.0}
            for idx, ch in enumerate("Te")
        ]
        kept = math_extract_v2._repair_broken_ligatures(italic_te, {"The"}, {"The"})
        self.assertEqual("".join(g["text"] for g in kept), "Te")

    def test_bracketed_citation_vs_real_footnote_with_and_without_v2_structure(self):
        # Case A: v2 structure.json + numbered [1] references -> `[1] は...` and `[1] 同様に...` stay body paragraphs!
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p_acm"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "meta").mkdir(parents=True)
            (pdir / "sections/01-body.txt").write_text(
                "1. Introduction\n\nPrior work [1] studied taxis.\n\n[1] dismissed WGCs as implausible.\n", encoding="utf-8"
            )
            (pdir / "sections/99-references.txt").write_text(
                "References\n\n[1] Richard Arnott. 1996. Taxi travel should be subsidized.\n", encoding="utf-8"
            )
            (pdir / "ja/parts/01-body.ja.txt").write_text(
                "1. はじめに\n\n先行研究 [1] はタクシーを分析した。\n\n[1] 同様にWGCを非現実的として退けた。\n", encoding="utf-8"
            )
            (pdir / "ja/parts/99-references.ja.txt").write_text(
                "References\n\n[1] Richard Arnott. 1996. Taxi travel should be subsidized.\n", encoding="utf-8"
            )
            (pdir / "meta/structure.json").write_text(
                json.dumps({"version": 2, "source": "pdf", "paragraphs": {"01-body:1": {"kind": "heading", "level": 2}}}),
                encoding="utf-8",
            )
            doc = paper_ir.load_paper_document(pdir)
            self.assertEqual(doc.footnotes, {})
            self.assertEqual(len([b for b in doc.body_blocks if b.kind == "paragraph"]), 2)

        # Case B: legacy paper without structure.json (`zhong2020`-style URL footnote + `[3] もう一方のケースも同様に...`) -> both preserved!
        with tempfile.TemporaryDirectory() as td:
            pdir2 = Path(td) / "p_legacy"
            (pdir2 / "sections").mkdir(parents=True)
            (pdir2 / "ja/parts").mkdir(parents=True)
            (pdir2 / "sections/04-gp.txt").write_text(
                "See [1] and [3].\n\n[1] https://techcrunch.com/2016/05/10/uber/\n\n[3] The other case can be analyzed similarly.\n",
                encoding="utf-8",
            )
            (pdir2 / "ja/parts/04-gp.ja.txt").write_text(
                "[1] と [3] を参照。\n\n[1] https://techcrunch.com/2016/05/10/uber/\n\n[3] もう一方のケースも同様に分析できる。\n",
                encoding="utf-8",
            )
            doc2 = paper_ir.load_paper_document(pdir2)
            self.assertEqual(sorted(doc2.footnotes.keys()), ["1", "3"])
            self.assertIn("もう一方のケース", doc2.footnotes["3"])

    def test_self_identical_acronym_excluded_from_abbreviation_table(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "rebuild").mkdir(parents=True)
            (pdir / "rebuild/glossary.json").write_text(
                json.dumps({"terms": [
                    {"en": "WGC", "ja": "WGC", "abbr": "WGC", "expansion_en": "wild goose chase", "auto": True},
                    {"en": "VOT", "ja": "VOT", "abbr": "VOT", "label_ja": "時間価値", "expansion_en": "value of time", "auto": True},
                ]}),
                encoding="utf-8",
            )
            rows = paper_ir.abbreviation_entries(pdir)
            self.assertEqual(rows, [("VOT (value of time)", "時間価値")])

    def test_adopt_without_raw_marks_all_paras_and_emit_verify_keeps_three_canaries(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            paras_en = [
                "If demand exceeds capacity, waiting time increases sharply and welfare decreases.",
                "When prices rise, idle drivers increase and pickup duration becomes shorter.",
                "Higher tolls reduce congestion if travelers switch to public transit.",
                "The platform maximizes profit when fleet size is fixed and demand is stationary.",
                "Waiting time and trip duration determine generalized cost for all commuters.",
                "Equilibrium is unique if the dispatch radius is bounded from above.",
            ]
            paras_ja = [
                "もし需要が容量を超えれば、待ち時間が増加し厚生は減少する。",
                "価格が上昇するとき、空車が増加し迎車時間は短くなる。",
                "もし旅行者が公共交通へ転換すれば、高い料金は混雑を減少させる。",
                "車両数が固定され需要が定常であるとき、事業者は利潤を最大化する。",
                "待ち時間と乗車時間はすべての通勤者の一般化費用を決定する。",
                "もし配車半径が上から有界であれば、均衡は一意となる。",
            ]
            (pdir / "sections/01-body.txt").write_text("\n\n".join(paras_en) + "\n", encoding="utf-8")
            (pdir / "ja/parts/01-body.ja.txt").write_text("\n\n".join(paras_ja) + "\n", encoding="utf-8")

            # No ja/raw/ file -> adopt must mark all 6 paragraphs as edited!
            paper_ja.cmd_adopt(pdir, "01-body", "full manual revision")
            meta = json.loads((pdir / "ja/parts/01-body.ja.txt.meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["edited_paragraphs"], [1, 2, 3, 4, 5, 6])

            # Even when ALL 6 paragraphs are manual-edited, emit_verification_pack must reserve 3 canary donors!
            fake_report = {
                "passed": True,
                "applied": [],
                "results": [{"id": f"01-body:{i}", "status": "ok", "severity": "none"} for i in range(1, 7)],
                "metrics": {"canary_recall": 1.0},
                "unresolved": [],
                "missing_ids": [],
            }
            pack = audit_paper.emit_verification_pack(
                pdir, fake_report, seed=42, primary_llm="claude", primary_model="claude-opus-5-6"
            )
            self.assertEqual(pack["planted_canaries"], 3)
            self.assertEqual(pack["selected_items"], 3)
            state = json.loads((pdir / "_scratch/audit-pack/verify_state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(state["deferred_manual_ids"]), 3)

    def test_auto_patch_manual_meta_does_not_bloat_verification_pack(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            en_paras = [
                f"Paragraph {i} analyzes dynamic pricing and fleet dispatch under congestion when demand fluctuates across urban zones."
                for i in range(1, 21)
            ]
            ja_paras = [
                f"段落{i}は都市ゾーン間で需要が変動するときの混雑下の動的価格設定と車両配車を分析する。"
                for i in range(1, 21)
            ]
            (pdir / "sections/01-body.txt").write_text("\n\n".join(en_paras) + "\n", encoding="utf-8")
            (pdir / "ja/parts/01-body.ja.txt").write_text("\n\n".join(ja_paras) + "\n", encoding="utf-8")
            # Simulate `audit_paper auto-patch` writing `result: "manual"` without `edited_paragraphs`
            (pdir / "ja/parts/01-body.ja.txt.meta.json").write_text(
                json.dumps({"version": 2, "backend": "manual", "model": "claude-opus-5-6", "result": "manual", "reason": "audit_paper auto-patch"}),
                encoding="utf-8",
            )
            collected = audit_paper.collect_audit_items(pdir)
            self.assertEqual(audit_paper._manual_edited_ids(pdir, collected["items"]), [])


if __name__ == "__main__":
    unittest.main()
