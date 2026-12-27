#!/usr/bin/env python3
"""Regression tests for Round 3 fixes & refactorings (`fielbaum2023`, `alonsogonzalez2020`, `jacob2021`)."""
from __future__ import annotations

import email.message
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audit_math  # noqa: E402
import auto_glossary  # noqa: E402
import paper_ir  # noqa: E402
import plamo_translate  # noqa: E402
import render_latex  # noqa: E402
import pymupdf as fitz  # noqa: E402


class Pilot3RegressionTests(unittest.TestCase):
    def test_audit_math_locates_short_formula_paragraphs_and_disambiguates_restated_theorems(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "rebuild").mkdir(parents=True)
            pdf_path = Path(td) / "source.pdf"
            doc = fitz.open()
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Section 4 analyzes solo and pooled menus under asymmetric information.")
            p1.insert_text((72, 92), "Assumption 1. V_h > V_l for j in {s, p}.")
            p1.insert_text((72, 112), "Proposition 4. Offering only solo rides with a low price is optimal if x <= y.")
            p2 = doc.new_page()
            p2.insert_text((72, 72), "Section 6 reports numerical calibration across Manhattan demand corridors.")
            p2.insert_text((72, 92), "(a) lambda_A : lambda_B = 1:1. (b) lambda_A : lambda_B = 1:3.")
            p3 = doc.new_page()
            p3.insert_text((72, 72), "Appendix A provides complete proofs of all propositions and lemmas.")
            p3.insert_text((72, 92), "Proposition 4. Offering only solo rides with a low price is optimal if x <= y.")
            doc.save(pdf_path)
            doc.close()

            (pdir / "SOURCE.txt").write_text(str(pdf_path) + "\n", encoding="utf-8")
            (pdir / "sections/04-sec4.txt").write_text(
                "Section 4 analyzes solo and pooled menus under asymmetric information.\n\n"
                "Assumption 1. ⟦IM:60⟧ for ⟦IM:28⟧.\n\n"
                "Proposition 4. Offering only solo rides with a low price is optimal if ⟦IM:137⟧.\n",
                encoding="utf-8",
            )
            # Single-paragraph caption stem relying on cross-stem neighbor page anchoring
            (pdir / "sections/06-sec6.txt").write_text(
                "Section 6 reports numerical calibration across Manhattan demand corridors.\n",
                encoding="utf-8",
            )
            (pdir / "sections/06z-caption.txt").write_text(
                "(a) ⟦IM:452⟧. (b) ⟦IM:453⟧.\n",
                encoding="utf-8",
            )
            (pdir / "sections/10-appA.txt").write_text(
                "Appendix A provides complete proofs of all propositions and lemmas.\n\n"
                "Proposition 4. Offering only solo rides with a low price is optimal if ⟦IM:137⟧.\n",
                encoding="utf-8",
            )
            (pdir / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (pdir / "rebuild/inline-math.json").write_text(
                json.dumps({"inline": {
                    "28": r"j\in\{s,p\}",
                    "60": "V_h > V_l",
                    "137": r"x \le y",
                    "452": r"\lambda^A:\lambda^B=1:1",
                    "453": r"\lambda^A:\lambda^B=1:3",
                }}),
                encoding="utf-8",
            )

            with fitz.open(pdf_path) as d_open:
                res = audit_math.collect_items(pdir, d_open)
            self.assertEqual(res["unlocated"], [])
            by_ref = {}
            for it in res["items"]:
                by_ref.setdefault(it["ref"], []).append(it["page"])
            self.assertEqual(by_ref["60"], [1])
            self.assertEqual(by_ref["452"], [2])
            self.assertEqual(by_ref["453"], [2])
            # `IM:137` has strict/weak inequality risk flag and appears on page 1 (§4) and page 3 (App A)
            self.assertEqual(sorted(by_ref["137"]), [1, 3])

            # Two-pass priority: when `left` hits pages [1, 3] and `right` uniquely hits page 3,
            # `find_with_hint` MUST return page 3 even when `near_page=1`!
            with fitz.open(pdf_path) as d_open:
                pf = audit_math.PageFinder(d_open, [])
                p_hit, h_hit = pf.find_with_hint(
                    "Proposition 4. Offering only solo rides with a low price",
                    "Appendix A provides complete proofs",
                    "",
                    near_page=1,
                )
            self.assertEqual(p_hit, 3)
            self.assertEqual(h_hit, [])

            # Undefined token and completely unrelated PDF must remain in `unlocated`
            p_bad = Path(td) / "p_bad"
            (p_bad / "sections").mkdir(parents=True)
            (p_bad / "rebuild").mkdir(parents=True)
            bad_pdf = Path(td) / "unrelated.pdf"
            bdoc = fitz.open()
            bp = bdoc.new_page()
            bp.insert_text((72, 72), "Completely unrelated biology manuscript about protein folding.")
            bdoc.save(bad_pdf)
            bdoc.close()
            (p_bad / "SOURCE.txt").write_text(str(bad_pdf) + "\n", encoding="utf-8")
            (p_bad / "sections/01.txt").write_text("We solve ⟦IM:defined1⟧ and ⟦IM:undefined99⟧.\n", encoding="utf-8")
            (p_bad / "rebuild/equations.json").write_text('{"equations": {}}\n', encoding="utf-8")
            (p_bad / "rebuild/inline-math.json").write_text('{"inline": {"defined1": "x+y"}}\n', encoding="utf-8")
            with fitz.open(bad_pdf) as bd_open:
                bad_res = audit_math.collect_items(p_bad, bd_open)
            self.assertIn("IM:undefined99", bad_res["unlocated"])
            self.assertIn("IM:defined1", bad_res["unlocated"])

    def test_source_typos_rejects_equation_numbers_acronyms_and_polarity_flips_while_keeping_real_typos(self):
        src = (
            "Substituting Eq. (A5) into the objective yields ODPR equilibrium. "
            "Vehicles run in low streets and WGCs occurs when demand is heavy. "
            "Pooled rides allows higher occupancy and is optimal."
        )
        candidates = {
            "terms": [],
            "source_typos": [
                {"wrong": "Eq. (A5)", "right": "Eq. (A4)", "quote": "Substituting Eq. (A5) into the objective"},
                {"wrong": "A5", "right": "A4", "quote": "Substituting Eq. (A5) into the objective"},
                {"wrong": "ODPR", "right": "ODRP", "quote": "yields ODPR equilibrium."},
                {"wrong": "is optimal", "right": "is not optimal", "quote": "occupancy and is optimal."},
                {"wrong": "low streets", "right": "slow streets", "quote": "Vehicles run in low streets"},
                {"wrong": "WGCs occurs", "right": "WGCs occur", "quote": "WGCs occurs when demand is heavy."},
                {"wrong": "Pooled rides allows", "right": "Pooled rides allow", "quote": "Pooled rides allows higher occupancy"},
            ],
        }
        _, typos, rejected = auto_glossary.filter_candidates(candidates, src)
        self.assertEqual([t["wrong"] for t in typos], ["low streets", "WGCs occurs", "Pooled rides allows"])
        rej_reasons = {r["en"]: r["reason"] for r in rejected}
        self.assertEqual(rej_reasons["Eq. (A5)"], "unsafe_typo")
        self.assertEqual(rej_reasons["A5"], "unsafe_typo")
        self.assertEqual(rej_reasons["ODPR"], "unsafe_typo")
        self.assertEqual(rej_reasons["is optimal"], "unsafe_typo")

        # Reject Roman/lettered labels, contractions/negation prefixes, and directional antonyms
        for bad_w, bad_r in [
            ("Section A", "Section B"),
            ("Table I", "Table II"),
            ("Figure a", "Figure b"),
            ("can", "cannot"),
            ("is optimal", "isn't optimal"),
            ("convex", "nonconvex"),
            ("utility", "disutility"),
            ("increase", "decrease"),
            ("maximum", "minimum"),
            ("upper bound", "lower bound"),
        ]:
            self.assertFalse(auto_glossary.is_safe_spelling_typo(bad_w, bad_r), f"must reject {bad_w!r} -> {bad_r!r}")

        # Manual/legacy file containing unsafe numeric typo must also be filtered out on load/apply
        rewritten, n = auto_glossary.apply_source_typos(
            src,
            [{"wrong": "Eq. (A5)", "right": "Eq. (A4)"}, {"wrong": "WGCs occurs", "right": "WGCs occur"}],
        )
        self.assertEqual(n, 1)
        self.assertIn("Eq. (A5)", rewritten)
        self.assertIn("WGCs occur", rewritten)

    def test_shared_table_cell_cache_deduplicates_across_parallel_tables_and_429_respects_retry_after(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "rebuild/tables").mkdir(parents=True)
            t1 = pdir / "rebuild/tables/table-1.tsv"
            t2 = pdir / "rebuild/tables/table-2.tsv"
            t1.write_text("Attribute\tCommute\nWaiting time\t−0.44\nIn-vehicle time\t−0.22\n", encoding="utf-8")
            t2.write_text("Attribute\tCommute\nWaiting time\t−0.51\nIn-vehicle time\t−0.31\n", encoding="utf-8")

            class FakeServer:
                model_id = "plamo-test"
                backend_kind = "official_api"
                identity = {"api_model": "plamo-test"}

                def __init__(self):
                    self._local = threading.local()
                    self.lock = threading.Lock()
                    self.seen: list[str] = []

                @property
                def calls(self):
                    if not hasattr(self._local, "calls"):
                        self._local.calls = []
                    return self._local.calls

                def translate_raw(self, user_text, **_kw):
                    with self.lock:
                        self.seen.append(user_text)
                    self.calls.append({"model": "plamo-test", "prompt_tokens": 5, "completion_tokens": 5, "elapsed_sec": 0.01})
                    mapping = {
                        "Attribute": "属性",
                        "Commute": "通勤",
                        "Waiting time": "待ち時間",
                        "In-vehicle time": "乗車時間",
                    }
                    return mapping.get(user_text, f"訳:{user_text}"), {}

            srv = FakeServer()
            shared = plamo_translate._SharedCellCache()
            plamo_translate._run_ordered([
                lambda: plamo_translate.translate_tsv_table(
                    srv, t1, pdir / "rebuild/tables-ja/table-1.tsv", [], {}, shared_cell_cache=shared
                ),
                lambda: plamo_translate.translate_tsv_table(
                    srv, t2, pdir / "rebuild/tables-ja/table-2.tsv", [], {}, shared_cell_cache=shared
                ),
            ], workers=2)
            # Identical 4 labels across 2 parallel tables must be sent to PLaMo only ONCE each!
            self.assertEqual(sorted(srv.seen), ["Attribute", "Commute", "In-vehicle time", "Waiting time"])
            self.assertIn("待ち時間\t−0.51", (pdir / "rebuild/tables-ja/table-2.tsv").read_text(encoding="utf-8"))

        # Verify HTTP 429Retry-After handling in PlamoApiClient
        client = plamo_translate.PlamoApiClient("plamo-3.0-translate-trial")
        client.url = "https://127.0.0.1:9/v1/chat/completions"
        client._key = "dummy_test_key"
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "3"
        err_429 = urllib.error.HTTPError(client.url, 429, "Too Many Requests", hdrs, io.BytesIO(b""))
        ok_payload = json.dumps({
            "model": "plamo-3.0-translate-trial",
            "choices": [{"finish_reason": "stop", "message": {"content": "翻訳結果"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        }).encode("utf-8")

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        sleeps: list[float] = []
        calls_n = {"n": 0}

        class FakeOpener:
            def open(self, req, timeout=90):
                calls_n["n"] += 1
                if calls_n["n"] == 1:
                    raise err_429
                return FakeResp(ok_payload)

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()), \
             mock.patch("time.sleep", side_effect=lambda s: sleeps.append(s)):
            out, _ = client.translate_raw("Hello")
        self.assertEqual(out, "翻訳結果")
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 3.2)
        self.assertLessEqual(sleeps[0], 4.3)

        # Verify HTTP 503 without Retry-After uses exponential backoff and _SharedCellCache releases waiters on error
        err_503 = urllib.error.HTTPError(client.url, 503, "Service Unavailable", email.message.Message(), io.BytesIO(b""))
        sleeps_503: list[float] = []
        calls_503 = {"n": 0}

        class FakeOpener503:
            def open(self, req, timeout=90):
                calls_503["n"] += 1
                if calls_503["n"] == 1:
                    raise err_503
                return FakeResp(ok_payload)

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener503()), \
             mock.patch("time.sleep", side_effect=lambda s: sleeps_503.append(s)):
            out503, _ = client.translate_raw("Hello")
        self.assertEqual(out503, "翻訳結果")
        self.assertEqual(len(sleeps_503), 1)
        self.assertGreaterEqual(sleeps_503[0], 2.2)

        err_cache = plamo_translate._SharedCellCache()
        first_entered = threading.Event()
        release_first = threading.Event()
        attempts = {"n": 0}

        def _flaky():
            with threading.Lock():
                attempts["n"] += 1
                cur = attempts["n"]
            if cur == 1:
                first_entered.set()
                release_first.wait(timeout=2.0)
                raise RuntimeError("boom")
            return "回復訳"

        results_t2: list[str] = []

        def _waiter():
            first_entered.wait(timeout=2.0)
            threading.Timer(0.05, release_first.set).start()
            val, _ = err_cache.get_or_compute("cell", _flaky)
            results_t2.append(val)

        t_w = threading.Thread(target=_waiter)
        t_w.start()
        with self.assertRaises(RuntimeError):
            err_cache.get_or_compute("cell", _flaky)
        t_w.join(timeout=3.0)
        self.assertFalse(t_w.is_alive())
        self.assertEqual(results_t2, ["回復訳"])

    def test_duplicate_subsection_group_title_suppressed_while_parent_section_group_title_kept(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "meta").mkdir(parents=True)
            (pdir / "sections/04-sim.txt").write_text("4.1 Setup\n\nWe configure fleet size.\n", encoding="utf-8")
            (pdir / "ja/parts/04-sim.ja.txt").write_text("4.1 設定\n\n車両数を設定する。\n", encoding="utf-8")
            (pdir / "sections/04-scen.txt").write_text("4.2. Scenarios\n\nThree demand levels are tested.\n", encoding="utf-8")
            (pdir / "ja/parts/04-scen.ja.txt").write_text("4.2. シナリオ\n\n3つの需要水準を検証する。\n", encoding="utf-8")
            (pdir / "meta/page_map.json").write_text(
                json.dumps({
                    "hub": {"title": "テスト論文"},
                    "children": [
                        {"key": "04-sim", "title": "4. シミュレーション", "parts": ["04-sim"]},
                        {"key": "04-scen", "title": "4.2. シミュレーションのシナリオ", "parts": ["04-scen"]},
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            doc = paper_ir.load_paper_document(pdir)
            headings = [(b.level, b.text) for b in doc.body_blocks if b.kind == "heading"]
            # Parent section `4.` (level 2) is kept above `4.1` (level 3), while duplicate `4.2.` group_title is suppressed!
            self.assertEqual(headings, [(2, "4. シミュレーション"), (3, "4.1 設定"), (3, "4.2. シナリオ")])

    def test_latex_table_height_bound_and_unicode_minus_rendering(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "p"
            (pdir / "sections").mkdir(parents=True)
            (pdir / "ja/parts").mkdir(parents=True)
            (pdir / "rebuild/tables").mkdir(parents=True)
            (pdir / "rebuild/tables-ja").mkdir(parents=True)
            hdr = "説明パラメータ項目名\t通勤係数推定値\t通勤z値\t余暇係数推定値\t余暇z値"
            row = "乗換待ち時間変動指標\t−0.44\t−1.96\t−0.90\t−0.46"
            tsv = "\n".join([hdr] + [row] * 5) + "\n"
            (pdir / "rebuild/tables/table-6.tsv").write_text(tsv, encoding="utf-8")
            (pdir / "rebuild/tables-ja/table-6.tsv").write_text(tsv, encoding="utf-8")
            long_hdr = "潜在クラス選択モデルの説明変数およびパラメータ名\t第1クラス通勤トリップ推定係数\t第1クラス通勤トリップ漸近z値\t第2クラス余暇トリップ推定係数\t第2クラス余暇トリップ漸近z値"
            tsv7 = "\n".join([long_hdr] + [row] * 5) + "\n"
            (pdir / "rebuild/tables/table-7.tsv").write_text(tsv7, encoding="utf-8")
            (pdir / "rebuild/tables-ja/table-7.tsv").write_text(tsv7, encoding="utf-8")
            (pdir / "sections/01-body.txt").write_text("1. Results −1\n\nTable 6. Estimates.\n\n⟦TABLE:6⟧\n\n⟦TABLE:7⟧\n", encoding="utf-8")
            (pdir / "ja/parts/01-body.ja.txt").write_text("1. 結果 −1\n\n表 6. 推定結果。\n\n⟦TABLE:6⟧\n\n⟦TABLE:7⟧\n", encoding="utf-8")
            doc = paper_ir.load_paper_document(pdir)
            tex = render_latex.render_latex_document(doc)
            self.assertIn(r"\begin{adjustbox}{max size={\linewidth}{0.82\textheight}}", tex)
            self.assertIn(r"\begin{adjustbox}{max totalheight=0.82\textheight}", tex)
            self.assertIn(r"$-$0.44", tex)
            self.assertIn(r"\texorpdfstring{$-$}{-}1", tex)
            if render_latex.find_lualatex():
                rep = render_latex.compile_latex_bundle(doc, Path(td) / "build")
                self.assertTrue(rep.ok, rep.errors)
                self.assertEqual(rep.overfull_boxes, 0)


if __name__ == "__main__":
    unittest.main()
