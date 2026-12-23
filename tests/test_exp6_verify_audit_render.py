#!/usr/bin/env python3
"""Unit tests for exp6 verify/audit/paper_ir/render hardening (A3, A4, A5-verify, B3, B4, B5, B7)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import audit_paper as ap  # noqa: E402
import paper_ir  # noqa: E402
import paper_ja  # noqa: E402
import render_latex  # noqa: E402
import render_obsidian  # noqa: E402
import verify_v2  # noqa: E402
from common import sha256_bytes, sha256_text  # noqa: E402


def _make_base_paper(root: Path) -> Path:
    for d in ("sections", "ja/parts", "rebuild/tables", "rebuild/tables-ja", "meta", "figures"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "meta/page_map.json").write_text(
        json.dumps(
            {
                "hub": {
                    "title": "テスト論文の日本語題名",
                    "title_en": "English Title of Test Paper",
                    "citation": "Author (2025)",
                },
                "verbatim_parts": [],
                "children": [{"key": "01-body", "title": "", "file": "01.md", "parts": ["01-sec"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "meta/structure.json").write_text(
        json.dumps({"version": 2, "source": "tex", "paragraphs": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (root / "rebuild/equations.json").write_text(json.dumps({"equations": {}}), encoding="utf-8")
    (root / "rebuild/inline-math.json").write_text(json.dumps({"inline": {}}), encoding="utf-8")
    en = "1. Introduction\n\nWe consider a model with parameter 0.2 and threshold -1.84 for 199 commuters.\n"
    ja = "1. はじめに\n\n我々はパラメータ 0.2 と閾値 -1.84 をもつ 199 人の通勤者モデルを検討する。\n"
    (root / "sections/01-sec.txt").write_text(en, encoding="utf-8")
    (root / "ja/parts/01-sec.ja.txt").write_text(ja, encoding="utf-8")
    (root / "ja/parts/01-sec.ja.txt.meta.json").write_text(
        json.dumps({"version": 2, "backend": "plamo", "model": "test", "source_hash": sha256_text(en)}),
        encoding="utf-8",
    )
    return root


class VerifyHardeningTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = _make_base_paper(Path(self._tmp.name) / "paper")

    def tearDown(self):
        self._tmp.cleanup()

    def test_a3_untranslated_english_full_section_and_single_paragraph(self):
        # Baseline clean
        base = verify_v2.verify_paper(self.root, strict=False)
        self.assertTrue(base["ok"], base["errors"])

        # Whole section left in English -> strict=False MUST fail
        en_text = (
            "1. Introduction\n\n"
            "We study a stochastic choice model where agents maximize expected utility across risky lotteries.\n\n"
            "Our main theorem shows that the equilibrium exists and is unique under mild regularity conditions.\n"
        )
        (self.root / "sections/01-sec.txt").write_text(en_text, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt").write_text(en_text, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt.meta.json").write_text(
            json.dumps({"version": 2, "source_hash": sha256_text(en_text)}), encoding="utf-8"
        )
        res_all = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_all["ok"], res_all)
        self.assertTrue(any("untranslated English" in e for e in res_all["errors"]), res_all["errors"])

        # Single untranslated English paragraph in otherwise Japanese section -> strict=False MUST fail
        ja_one_en = (
            "1. はじめに\n\n"
            "我々は主体が期待効用を最大化する確率的選択モデルを研究する。\n\n"
            "Our main theorem shows that the equilibrium exists and is unique under mild regularity conditions.\n"
        )
        (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_one_en, encoding="utf-8")
        res_one = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_one["ok"], res_one)
        self.assertTrue(any("01-sec:3: untranslated English" in e for e in res_one["errors"]), res_one["errors"])

    def test_a3_bibliographic_meta_not_false_positive_and_truncation_detected(self):
        en_meta = (
            "Title of Study\n\n"
            "Cheng Li, David Parker and Qi Hao\n\n"
            "Dept. Economics, University of California, Irvine, CA 92697-5100, U.S.A.; ksmall@uci.edu\n"
        )
        ja_meta = (
            "研究題名\n\n"
            "Cheng Li, David Parker and Qi Hao\n\n"
            "Dept. Economics, University of California, Irvine, CA 92697-5100, U.S.A.; ksmall@uci.edu\n"
        )
        (self.root / "sections/00-front.txt").write_text(en_meta, encoding="utf-8")
        (self.root / "ja/parts/00-front.ja.txt").write_text(ja_meta, encoding="utf-8")
        pm = json.loads((self.root / "meta/page_map.json").read_text(encoding="utf-8"))
        pm["children"].insert(0, {"key": "00-front", "title": "", "file": "00.md", "parts": ["00-front"]})
        (self.root / "meta/page_map.json").write_text(json.dumps(pm, ensure_ascii=False), encoding="utf-8")
        res_meta = verify_v2.verify_paper(self.root, strict=True)
        self.assertTrue(res_meta["ok"], res_meta["errors"])

        # Severe truncation on a >=30 word paragraph
        long_en = " ".join(["The commuter chooses a departure time to minimize travel cost in equilibrium."] * 4)
        (self.root / "sections/01-sec.txt").write_text(long_en + "\n", encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt").write_text("通勤者は時刻を選ぶ。\n", encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt.meta.json").write_text(
            json.dumps({"version": 2, "source_hash": sha256_text(long_en + "\n")}), encoding="utf-8"
        )
        res_trunc = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_trunc["ok"], res_trunc)
        self.assertTrue(any("truncation" in e for e in res_trunc["errors"]), res_trunc["errors"])

    def test_a2_lowercase_begin_and_beginalgorithm_detected(self):
        for bad_tok in (r"\begin{algorithm}", r"\end{algorithm}", r"\beginalgorithm", r"\endalgorithm"):
            self.assertIsNotNone(verify_v2.RAW_TEX_RE.search(f"手順 {bad_tok} を示す"), bad_tok)
            self.assertIsNotNone(paper_ir.UNCONVERTED_RE.search(f"Step {bad_tok} here"), bad_tok)

        (self.root / "ja/parts/01-sec.ja.txt").write_text(
            "1. はじめに\n\n\\beginalgorithm 手順を示す。0.2 と -1.84 と 199。\n",
            encoding="utf-8",
        )
        res = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res["ok"])
        self.assertTrue(any("unconverted LaTeX" in e for e in res["errors"]), res["errors"])
        self.assertTrue(paper_ir.has_unconverted_tokens(self.root))

    def test_a5_unplaced_figure_is_error_even_non_strict(self):
        (self.root / "figures/fig-1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        res = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res["ok"])
        self.assertTrue(any("lack ⟦FIG:k⟧" in e for e in res["errors"]), res["errors"])

    def test_b3_source_hash_duplicate_year_and_live_numbers(self):
        # 1. Source hash mismatch when EN section is edited after translation
        (self.root / "sections/01-sec.txt").write_text(
            "1. Introduction\n\nWe consider a modified model with parameter 0.2 and threshold -1.84 for 199 commuters.\n",
            encoding="utf-8",
        )
        res_hash = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_hash["ok"])
        self.assertTrue(any("source_hash mismatch" in e for e in res_hash["errors"]), res_hash["errors"])

        # 2. Duplicate year in same section: altering one of two `2011` -> `2012` MUST be caught
        en_y = (
            "1. Introduction\n\n"
            "Wilcox (2011) proposed a model with 0.2 and 0.1.\n\n"
            "Later, Wilcox (2011) also analyzed threshold −1.84 and 199 samples.\n"
        )
        ja_y = (
            "1. はじめに\n\n"
            "Wilcox (2012) は 0.2 と 0.1 をもつモデルを提案した。\n\n"
            "後に Wilcox (2011) は閾値 -1.84 と 199 標本も分析した。\n"
        )
        (self.root / "sections/01-sec.txt").write_text(en_y, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_y, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt.meta.json").write_text(
            json.dumps({"version": 2, "source_hash": sha256_text(en_y)}), encoding="utf-8"
        )
        res_y = verify_v2.verify_paper(self.root, strict=True)
        self.assertFalse(res_y["ok"])
        self.assertTrue(any("2011" in e and "01-sec:2" in e for e in res_y["errors"]), res_y["errors"])

        # Fix year back -> clean (also proves Unicode minus `−1.84` matches ASCII `-1.84`)
        ja_clean = ja_y.replace("2012", "2011")
        (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_clean, encoding="utf-8")
        self.assertTrue(verify_v2.verify_paper(self.root, strict=True)["ok"])

        # 3. Hand-edited numbers: 0.2->0.5, -1.84->1.84, 0.2->0.1 (duplicate 0.1), 199->19
        for old, new, must_fail_strict in (
            ("0.2", "0.5", True),
            ("-1.84", "1.84", True),
            ("0.2", "0.1", True),
            ("199", "19", False),
        ):
            (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_clean.replace(old, new, 1), encoding="utf-8")
            res_n = verify_v2.verify_paper(self.root, strict=True)
            self.assertTrue(res_n["numeric_mismatches"], (old, new, res_n))
            self.assertTrue(any(old in w for w in res_n["warnings"]), (old, new, res_n["warnings"]))
            if must_fail_strict:
                self.assertFalse(res_n["ok"], (old, new, res_n))

    def test_validate_obsidian_math_ignores_yaml_frontmatter(self):
        md_ok = '---\ntitle: "Cost of $100 Study"\n---\n\n本文の式 $x + 1$ は正しい。\n'
        self.assertEqual(verify_v2.validate_obsidian_math(md_ok, {}), [])
        md_bad = '---\ntitle: "Cost of $100 Study"\n---\n\n本文の壊れた式 $x + 1\n'
        self.assertTrue(verify_v2.validate_obsidian_math(md_bad, {}))

    def test_r3_concise_math_heavy_translation_ok_while_english_and_truncation_caught(self):
        # 1. Faithful concise Japanese translation (like sakai2024_v2 02-model:17: 34 JA chars, 43 non-ws chars / 38 EN words)
        normal_en = (
            "The short-term equilibrium model represents the within-day dynamic traffic flow across all freeway links, "
            "which consists of the commuter conservation condition, queueing condition, and preferred and actual "
            "arrival times choice condition during the morning peak period."
        )  # 37 EN words
        normal_ja = (
            "短期均衡モデルは、すべての高速道路リンクにおける一日内の動的交通流を表現しており、"
            "通勤者保存条件、待ち行列条件、および朝のピーク時間帯における希望到着時刻と実際の到着時刻の選択条件から構成される。"
        )
        en_many = [
            "2. Model",
            "The first term on the right-hand side of Equation (6) denotes the utility associated with office work days, "
            "the second term represents the utility associated with remote work days and the third term correspond to the land rent.",
        ] + [normal_en] * 10
        ja_many = [
            "2. モデル",
            "式(6)の右辺第1項は出社日の効用を、第2項は在宅勤務日の効用を、第3項は地代を表す。",
        ] + [normal_ja] * 10
        en_many_txt = "\n\n".join(en_many) + "\n"
        ja_many_txt = "\n\n".join(ja_many) + "\n"
        (self.root / "sections/01-sec.txt").write_text(en_many_txt, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_many_txt, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt.meta.json").write_text(
            json.dumps({"version": 2, "source_hash": sha256_text(en_many_txt)}), encoding="utf-8"
        )
        res_ok = verify_v2.verify_paper(self.root, strict=False)
        self.assertTrue(res_ok["ok"], res_ok["errors"])
        self.assertFalse(any("truncation" in w for w in res_ok["warnings"]), res_ok["warnings"])

        # 2. Mostly untranslated English paragraph (token JA prefix + English prose) MUST fail
        ja_mostly_en = list(ja_many)
        ja_mostly_en[2] = "注: " + en_many[2]
        (self.root / "ja/parts/01-sec.ja.txt").write_text("\n\n".join(ja_mostly_en) + "\n", encoding="utf-8")
        res_en = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_en["ok"])
        self.assertTrue(any("mostly untranslated" in e for e in res_en["errors"]), res_en["errors"])

        # 3. Severe truncation (<= 1/3) MUST fail as error; moderate truncation (0.45..0.70) triggers warning
        ja_sev = list(ja_many)
        ja_sev[2] = "短期均衡を示す。"
        (self.root / "ja/parts/01-sec.ja.txt").write_text("\n\n".join(ja_sev) + "\n", encoding="utf-8")
        res_sev = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_sev["ok"])
        self.assertTrue(any("severe paragraph truncation" in e for e in res_sev["errors"]), res_sev["errors"])

        ja_mod = list(ja_many)
        ja_mod[2] = "短期均衡モデルは交通流と待ち行列を表現する。"  # 21 chars / 37 EN words = 0.57
        (self.root / "ja/parts/01-sec.ja.txt").write_text("\n\n".join(ja_mod) + "\n", encoding="utf-8")
        res_mod = verify_v2.verify_paper(self.root, strict=False)
        self.assertTrue(any("possible paragraph truncation" in w for w in res_mod["warnings"]), res_mod["warnings"])

    def test_r5_crlf_bom_adopt_and_audit_meta_no_source_hash_mismatch(self):
        en_lf = "1. Introduction\n\nWe consider a model with parameter 0.2 and threshold -1.84 for 199 commuters.\n"
        en_bom_crlf_bytes = b"\xef\xbb\xbf" + en_lf.replace("\n", "\r\n").encode("utf-8")
        en_path = self.root / "sections/01-sec.txt"
        ja_path = self.root / "ja/parts/01-sec.ja.txt"
        meta_path = Path(str(ja_path) + ".meta.json")
        en_path.write_bytes(en_bom_crlf_bytes)

        # 1. cmd_adopt on CRLF + BOM English source produces normalized source_hash and passes verify_paper
        paper_ja.cmd_adopt(self.root, "01-sec", reason="manual check")
        m_adopt = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(m_adopt["source_hash"], sha256_text(en_lf))
        res_adopt = verify_v2.verify_paper(self.root, strict=True)
        self.assertTrue(res_adopt["ok"], res_adopt["errors"])

        # 2. audit_paper._update_meta on CRLF + BOM English source (without existing meta) passes verify_paper
        meta_path.unlink()
        ap._update_meta(ja_path, en_path)
        m_audit = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(m_audit["source_hash"], sha256_text(en_lf))
        res_audit = verify_v2.verify_paper(self.root, strict=True)
        self.assertTrue(res_audit["ok"], res_audit["errors"])

        # 3. Backward compatibility: legacy raw-bytes source_hash in .meta.json also passes verify_paper
        m_audit["source_hash"] = sha256_bytes(en_bom_crlf_bytes)
        meta_path.write_text(json.dumps(m_audit), encoding="utf-8")
        res_legacy = verify_v2.verify_paper(self.root, strict=True)
        self.assertTrue(res_legacy["ok"], res_legacy["errors"])

        # 4. Real edit to the English source STILL triggers source_hash mismatch
        en_path.write_bytes(en_bom_crlf_bytes + b"\r\nExtra edited sentence.\r\n")
        res_changed = verify_v2.verify_paper(self.root, strict=False)
        self.assertFalse(res_changed["ok"])
        self.assertTrue(any("source_hash mismatch" in e for e in res_changed["errors"]), res_changed["errors"])


class AuditPaperA4Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = _make_base_paper(Path(self._tmp.name) / "paper")
        (self.root / "rebuild/equations.json").write_text(
            json.dumps({"equations": {"5": r"\rho_\theta(X) = \frac{1}{1 + e^{-\theta}}"}}),
            encoding="utf-8",
        )
        en_sec = "\n\n".join([
            "1. Introduction",
            "A. Proofs",
            "Consider the choice probability given by",
            "⟦EQ:5⟧",
            "for any parameter value in the domain.",
            "This concludes the derivation cleanly.",
        ]) + "\n"
        ja_sec = "\n\n".join([
            "1. はじめに",
            "A. 証明",
            "次式で与えられる選択確率を考える。",
            "⟦EQ:5⟧",
            "定義域内の任意のパラメータ値に対して。",
            "以上で導出を完了する。",
        ]) + "\n"
        (self.root / "sections/01-sec.txt").write_text(en_sec, encoding="utf-8")
        (self.root / "ja/parts/01-sec.ja.txt").write_text(ja_sec, encoding="utf-8")
        (self.root / "meta/structure.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "source": "tex",
                    "paragraphs": {"01-sec:1": {"kind": "heading", "level": 2}},
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_short_headings_meta_title_and_equation_spanning_context(self):
        collected = ap.collect_audit_items(self.root)
        by_id = {it["id"]: it for it in collected["items"]}

        # Short headings and meta:title are collected
        self.assertIn("01-sec:1", by_id)
        self.assertIn("01-sec:2", by_id)
        self.assertIn("meta:title", by_id)
        self.assertEqual(by_id["meta:title"]["en"], "English Title of Test Paper")
        self.assertEqual(by_id["meta:title"]["ja"], "テスト論文の日本語題名")

        # Display equation itself is skipped, while spanning pair gets expanded context & risk_questions
        self.assertIn("01-sec:4", collected["skipped_non_prose"])
        prev_it = by_id["01-sec:3"]
        next_it = by_id["01-sec:5"]
        self.assertIn(r"\rho_\theta(X)", prev_it.get("context_after", ""))
        self.assertIn("for any parameter", prev_it.get("context_after", ""))
        self.assertLessEqual(len(prev_it["context_after"]), 240)
        self.assertIn(r"\rho_\theta(X)", next_it.get("context_before", ""))
        self.assertIn("choice probability", next_it.get("context_before", ""))
        self.assertLessEqual(len(next_it["context_before"]), 240)
        self.assertIn(ap.SPANNING_EQ_RISK_Q, prev_it["risk_questions"])
        self.assertIn(ap.SPANNING_EQ_RISK_Q, next_it["risk_questions"])

        # Payload includes context_before / context_after
        payload_txt = ap._payload([prev_it, next_it], [])
        self.assertIn("context_after", payload_txt)
        self.assertIn("context_before", payload_txt)

        # Second-stage _with_context steps across the skipped display equation paragraph
        ctx_after = ap._with_context(next_it, by_id)
        self.assertIn("Consider the choice probability", ctx_after.get("context_en", ""))
        self.assertIn("次式で与えられる選択確率を考える。", ctx_after.get("context_ja", ""))

        # Patching meta:title updates hub["title"] in meta/page_map.json
        res = {
            "meta:title": {
                "status": "mismatch",
                "severity": "major",
                "issue": "title mismatch",
                "patches": [{"old": "日本語題名", "new": "正確な題名"}],
            }
        }
        patched = ap.apply_patches(self.root, collected["items"], res)
        self.assertEqual(len(patched["applied"]), 1)
        pm = json.loads((self.root / "meta/page_map.json").read_text(encoding="utf-8"))
        self.assertEqual(pm["hub"]["title"], "テスト論文の正確な題名")


class PaperIrB4StampTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = _make_base_paper(Path(self._tmp.name) / "paper")
        (self.root / "rebuild/glossary.json").write_text(
            json.dumps({"terms": [{"en": "model", "ja": "モデル"}], "symbols": []}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.root / "rebuild/symbols.json").write_text(
            json.dumps({"symbols": [{"latex": "x", "ja": "変数"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.root / "rebuild/tables/manifest.json").write_text(
            json.dumps({"tables": {}}, ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _stamp_high(self):
        doc = paper_ir.load_paper_document(self.root)
        hashes = paper_ir.auditable_hashes(doc.input_hashes)
        self.assertIn("rebuild/glossary.json", hashes)
        self.assertIn("rebuild/symbols.json", hashes)
        self.assertIn("rebuild/tables/manifest.json", hashes)
        (self.root / "meta/audit.json").write_text(
            json.dumps({"version": 2, "trust_level": "high", "hashes": hashes}),
            encoding="utf-8",
        )
        stamped = paper_ir.load_paper_document(self.root)
        self.assertEqual((stamped.reader_trust, stamped.prose_trust), ("high", "verified"))

    def test_b4_glossary_symbols_and_manifest_invalidate_high_stamp(self):
        targets = [
            (
                "rebuild/glossary.json",
                json.dumps({"terms": [{"en": "model", "ja": "偽訳"}], "symbols": []}, ensure_ascii=False),
            ),
            (
                "rebuild/symbols.json",
                json.dumps({"symbols": [{"latex": "x", "ja": "偽の記号説明"}]}, ensure_ascii=False),
            ),
            (
                "rebuild/tables/manifest.json",
                json.dumps({"tables": {"table-1": {"image": "figures/fig-1.png"}}}, ensure_ascii=False),
            ),
        ]
        for rel, mutated in targets:
            self._stamp_high()
            orig = (self.root / rel).read_text(encoding="utf-8")
            (self.root / rel).write_text(mutated, encoding="utf-8")
            doc = paper_ir.load_paper_document(self.root)
            self.assertEqual((doc.reader_trust, doc.prose_trust), ("machine_checked", "stale"), rel)
            (self.root / rel).write_text(orig, encoding="utf-8")


class RenderB5AndB7Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_b5_theorem_inline_item_breaks_and_math_safety(self):
        doc = paper_ir.PaperDocument(
            paper_id="thm_test",
            root=self.root,
            title_ja="定理テスト",
            title_en="Theorem Test",
            authors="Author",
            year="2025",
            citation="Author (2025)",
            doi="",
            arxiv_id="",
            source_pdf=None,
            backend="plamo",
            model="test",
            reader_trust="machine_checked",
            audit_level="machine_checked",
            front_matter_blocks=[],
            abstract_blocks=[],
            body_blocks=[
                paper_ir.Block(
                    kind="theorem",
                    label_title="定理 1",
                    text="定理 1. 次が成り立つ。(i) ⟦IM:m1⟧ は正である。(ii) 均衡は一意である。",
                ),
                paper_ir.Block(
                    kind="theorem",
                    label_title="定理 2",
                    text="定理 2. 任意の関数に対し ⟦IM:m1⟧ が成り立つ。",
                ),
                paper_ir.Block(
                    kind="proof",
                    label_title="証明",
                    text="証明. (a) 存在を示す。(b) 一意性を示す。なお (i) および (ii) より従う。",
                ),
            ],
            reference_blocks=[],
            footnotes={},
            equations={},
            inline_math={"m1": r"f^{(i)}(x) + f^{(ii)}(x)"},
            tables={},
            figures={},
            symbols=[],
            missing_assets=[],
            unreferenced_parts=[],
            input_hashes={},
        )
        tex = render_latex.render_latex_document(doc)
        self.assertIn(r"\par\noindent (i) $f^{(i)}(x) + f^{(ii)}(x)$ は正である．", tex)
        self.assertIn(r"\par\noindent (ii) 均衡は一意である．", tex)
        # Math-only (i)/(ii) superscripts MUST NOT be broken
        self.assertIn(r"任意の関数に対し $f^{(i)}(x) + f^{(ii)}(x)$ が成り立つ．", tex)
        self.assertNotIn(r"f^{\par\noindent", tex)
        # Proof (a)/(b) broken, while cross-reference `(i) および (ii) より` stays unbroken
        self.assertIn(r"\par\noindent (a) 存在を示す．", tex)
        self.assertIn(r"\par\noindent (b) 一意性を示す．", tex)
        self.assertIn("なお (i) および (ii) より従う．", tex)

    def test_b7_no_file_uri_and_vault_index_encoding(self):
        paper = _make_base_paper(self.root / "paper")
        src_pdf = self.root / "secret user dir/orig.pdf"
        src_pdf.parent.mkdir(parents=True, exist_ok=True)
        src_pdf.write_bytes(b"%PDF-1.4\n")
        (paper / "SOURCE.txt").write_text(str(src_pdf) + "\n", encoding="utf-8")

        doc = paper_ir.load_paper_document(paper)
        self.assertIsNotNone(doc.source_pdf)

        md_default = render_obsidian.render_obsidian_markdown(doc)
        self.assertNotIn("file://", md_default)
        self.assertNotIn("secret", md_default)
        self.assertNotIn("./source.pdf", md_default)

        md_with_src = render_obsidian.render_obsidian_markdown(doc, has_source_pdf=True)
        self.assertNotIn("file://", md_with_src)
        self.assertIn("[原典PDF](./source.pdf)", md_with_src)

        out_no_src = self.root / "bundle_no_src"
        render_obsidian.write_obsidian_bundle(doc, out_no_src)
        self.assertNotIn("./source.pdf", (out_no_src / "paper.ja.md").read_text(encoding="utf-8"))
        self.assertNotIn("file://", (out_no_src / "paper.ja.md").read_text(encoding="utf-8"))

        out_with_src = self.root / "bundle_with_src"
        out_with_src.mkdir(parents=True, exist_ok=True)
        (out_with_src / "source.pdf").write_bytes(b"%PDF-1.4\n")
        render_obsidian.write_obsidian_bundle(doc, out_with_src)
        self.assertIn("[原典PDF](./source.pdf)", (out_with_src / "paper.ja.md").read_text(encoding="utf-8"))

        vault_dir = self.root / "vault/papers"
        special_dir = vault_dir / "paper #1 (v2)"
        special_dir.mkdir(parents=True)
        (special_dir / "paper.ja.md").write_text(
            '---\ntitle: "テスト"\nyear: 2025\nauthors: "A"\nreader_trust: "high"\n---\n',
            encoding="utf-8",
        )
        (special_dir / "paper.ja.pdf").write_bytes(b"%PDF")
        _, idx_path = render_obsidian.update_vault_index(vault_dir)
        idx_txt = idx_path.read_text(encoding="utf-8")
        self.assertIn("./paper%20%231%20%28v2%29/paper.ja.md", idx_txt)
        self.assertIn("./paper%20%231%20%28v2%29/paper.ja.pdf", idx_txt)
        self.assertIn("./paper%20%231%20%28v2%29/notes.md", idx_txt)


if __name__ == "__main__":
    unittest.main()
