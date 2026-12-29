#!/usr/bin/env python3
"""audit_math with a mock vision model (no network); the syntax gate uses the real LuaLaTeX."""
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

import audit_math as am
import paper_ja
import platform_config
from paper_ir import load_paper_document, math_audit_hashes, math_stamp_valid

LEAD = ["Alpha passengers board the vehicle with value", "Bravo drivers then report another quantity"]
FORMULAS = {
    "1": r"y = \bar{a} + b_{1}",
    "2": r"p \le q + r'_{i}",
    "3": r"w = \frac{c}{d + e}",
}


def stamp_math(paper: Path) -> None:
    """Give a synthetic PDF-derived paper a source PDF and a passing math audit stamp (shared with other tests)."""
    src = paper / "SOURCE.txt"
    if not src.is_file():
        pdf = paper / "source.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_textbox(fitz.Rect(40, 40, 550, 700), "Plain synthetic source text. " * 20)
            doc.save(pdf)
        src.write_text(str(pdf) + "\n", encoding="utf-8")
    (paper / "meta").mkdir(exist_ok=True)
    (paper / "meta/math_audit.json").write_text(
        json.dumps({"passed": True, "hashes": math_audit_hashes(paper.resolve())}), encoding="utf-8")


def make_paper(root: Path) -> Path:
    paper = root / "p"
    for d in ("sections", "ja/parts", "rebuild", "meta"):
        (paper / d).mkdir(parents=True)
    pdf = paper / "source.pdf"
    with fitz.open() as doc:
        for i, lead in enumerate(LEAD):
            page = doc.new_page()
            page.insert_text((60, 100), f"{lead} x and continue with ordinary words {i}.")
            page.insert_text((60, 140), "Plain filler sentence so that the page has a real text layer.")
        doc.save(pdf)
    (paper / "SOURCE.txt").write_text(f"{pdf}\n", encoding="utf-8")
    body = [f"{lead} ⟦IM:im001⟧ and continue with ordinary words {i}." for i, lead in enumerate(LEAD)]
    body += [f"⟦EQ:{n}⟧" for n in FORMULAS]
    (paper / "sections/01-intro.txt").write_text("\n\n".join(body) + "\n", encoding="utf-8")
    (paper / "ja/parts/01-intro.ja.txt").write_text(
        "\n\n".join(["値は ⟦IM:im001⟧ です。", "量は ⟦IM:im001⟧ です。"] + body[2:]) + "\n", encoding="utf-8")
    (paper / "rebuild/inline-math.json").write_text(json.dumps({"inline": {"im001": "x_i"}}), encoding="utf-8")
    (paper / "rebuild/equations.json").write_text(json.dumps({"equations": FORMULAS}), encoding="utf-8")
    return paper


def mock_vision(printed_on_page_2: str = "x^i", blind: bool = False):
    """Knows what each page prints; `blind` answers ok to everything."""
    correct = {1: {"x_i", *FORMULAS.values()}, 2: {printed_on_page_2, *FORMULAS.values()}}
    fixes = {(2, "x_i"): printed_on_page_2}

    def vision(model, system, content):
        items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
        out = []
        for it in items:
            good = blind or it["current_latex"] in correct[it["page"]]
            out.append({"id": it["id"], "printed_latex": "", "diff_note": "" if good else "differs",
                        "status": "ok" if good else "mismatch",
                        "fixed_latex": "" if good else fixes.get((it["page"], it["current_latex"]), "")})
        return json.dumps(out), {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

    return vision


needs_lualatex = unittest.skipIf(platform_config.resolve_lualatex_bin() is None, "no LaTeX engine")


class AuditMathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.paper = make_paper(Path(self.tmp.name)).resolve()
        self._env = mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": "none"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_seven_canary_types(self):
        latex = [r"x_{i} = y", r"\bar{a} + 1", r"f'(t)", r"a \le b", r"\frac{c}{d+e}", r"q_{1}", r"u = v + w"]
        items = [{"kind": "EQ", "ref": str(n), "latex": t, "page": 1, "context": "", "flags": []}
                 for n, t in enumerate(latex)]
        canaries = am.make_canaries(items)
        self.assertEqual({c["mutation"] for c in canaries}, set(am.MUTATIONS))
        self.assertTrue(all(c["latex"] != c["original"] for c in canaries))

    @needs_lualatex
    def test_split_one_page_then_stamp(self):
        report = am.audit_math(self.paper, vision=mock_vision())
        self.assertTrue(report["passed"], report["unresolved"])
        self.assertEqual(report["math_canary_recall"], 1.0)
        self.assertEqual(report["applied"][0]["split_id"], "im_split_01")
        for rel in ("sections/01-intro.txt", "ja/parts/01-intro.ja.txt"):
            text = (self.paper / rel).read_text(encoding="utf-8")
            self.assertEqual((text.count("⟦IM:im001⟧"), text.count("⟦IM:im_split_01⟧")), (1, 1), rel)
        inline = load_paper_document(self.paper).inline_math
        self.assertEqual((inline["im001"], inline["im_split_01"]), ("x_i", "x^i"))
        self.assertTrue(math_stamp_valid(self.paper))
        with (self.paper / "sections/01-intro.txt").open("a", encoding="utf-8") as f:
            f.write("\nLater edit.\n")
        self.assertFalse(math_stamp_valid(self.paper))

    @needs_lualatex
    def test_lualatex_and_safety_reject(self):
        for bad, reason in ((r"\frac{x", "does not compile"), (r"\directlua{os.exit()}", "unsafe")):
            report = am.audit_math(self.paper, vision=mock_vision(bad))
            self.assertFalse(report["passed"])
            self.assertTrue(any(reason in u["reason"] for u in report["unresolved"]), report["unresolved"])
            self.assertNotIn(bad, (self.paper / "rebuild/inline-math.json").read_text(encoding="utf-8"))
            self.assertFalse(math_stamp_valid(self.paper))

    def test_blind_reader_cannot_stamp(self):
        report = am.audit_math(self.paper, vision=mock_vision(blind=True))
        self.assertEqual((report["math_canary_recall"], report["passed"], report["applied"]), (0.0, False, []))

    @needs_lualatex
    def test_replaced_symbol_is_swept(self):
        eqs = {"1": r"s \in \mathcal{F}_1", "2": r"t \in \mathcal{F}_2", "3": r"p \le q + r'_{i}"}
        (self.paper / "rebuild/equations.json").write_text(json.dumps({"equations": eqs}), encoding="utf-8")
        truth = {"x_i", r"s \in \digamma_1", r"t \in \digamma_2", eqs["3"]}

        def vision(model, system, content):
            out = []
            for it in json.loads(content[-1]["text"].split("Items:\n", 1)[1]):
                tex = it["current_latex"]
                lazy = tex == eqs["2"] and not any("wrong symbol" in f for f in it["risk_flags"])
                good = tex in truth or lazy
                out.append({"id": it["id"], "diff_note": "" if good else "glyph", "status": "ok" if good else "mismatch",
                            "fixed_latex": "" if good else tex.replace(r"\mathcal{F}", r"\digamma")})
            return json.dumps(out), {}

        report = am.audit_math(self.paper, vision=vision)
        self.assertEqual(sorted(a["ref"] for a in report["applied"]), ["1", "2"], report["unresolved"])
        self.assertEqual(report["symbol_sweep"]["symbols"], [r"\mathcal{F}"])

    def test_reply_parsing(self):
        rows = am.parse_reply(r'x [{"id": "m001", "fixed_latex": "\beta + \\frac{a}{b}", "status": "ok"}] y')
        self.assertEqual(rows[0]["fixed_latex"], r"\beta + \frac{a}{b}")
        self.assertEqual(am.verdict({"status": "ok", "diff_note": "prime missing"}), "mismatch")
        self.assertEqual(am.verdict(None), "unreadable")

    def test_census_dots_underline_and_negated_relations(self):
        flags = am.census({
            "a": r"\dot{x}",
            "b": r"\ddot{y}",
            "c": r"\underline{z}",
            "d": r"x \notin S",
            "e": r"a \neq b",
            "f": r"a \ne b",
            "g": r"A \not\subset B",
            "h": "x ∉ S",
            "i": "a ≠ b",
            "j": r"x + y",
        })
        for k in ("a", "b", "c"):
            self.assertIn("accent or prime", flags[k], k)
        for k in ("d", "e", "f", "g", "h", "i"):
            self.assertIn("negated relation", flags[k], k)
        self.assertEqual(flags["j"], [])
        self.assertIn(r"dots above or lines below letters (\dot, \ddot, \underline)", am.SYSTEM_PROMPT)
        self.assertIn(r"negation slashes through relations (\notin versus \in, \neq versus =)", am.SYSTEM_PROMPT)

    def test_cache_skip_zero_calls_and_no_cache(self):
        # All items pass on page 1 and page 2 (EQ:3 returns source_erratum_suspect to verify caching both statuses).
        seen_batches = []
        base_vision = mock_vision(printed_on_page_2="x_i")

        def counting_vision(model, system, content):
            items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
            seen_batches.append(items)
            text, usage = base_vision(model, system, content)
            parsed = json.loads(text)
            for row, it in zip(parsed, items):
                if it["current_latex"] == FORMULAS["3"] and row["status"] == "ok":
                    row["status"] = "source_erratum_suspect"
                    row["diff_note"] = "printed erratum"
            return json.dumps(parsed), usage

        r1 = am.audit_math(self.paper, vision=counting_vision)
        self.assertTrue(r1["passed"], r1)
        self.assertEqual(r1["cached_hits"], 0)
        self.assertGreater(r1["calls"], 0)
        self.assertTrue((self.paper / "_scratch/math-audit/cache.json").is_file())
        self.assertEqual(len(r1["source_erratum_suspects"]), 1)

        # Second run: 100% cache hit -> 0 vision calls, still passes and writes valid stamp.
        seen_batches.clear()
        r2 = am.audit_math(self.paper, vision=counting_vision)
        self.assertTrue(r2["passed"], r2)
        self.assertEqual(r2["calls"], 0)
        self.assertEqual(r2["cached_hits"], r2["items"])
        self.assertIsNone(r2["math_canary_recall"])
        self.assertEqual(seen_batches, [])
        self.assertEqual(len(r2["source_erratum_suspects"]), 1)
        self.assertTrue(math_stamp_valid(self.paper))

        # Third run with use_cache=False: ignores cache and calls vision again.
        seen_batches.clear()
        r3 = am.audit_math(self.paper, vision=counting_vision, use_cache=False)
        self.assertTrue(r3["passed"])
        self.assertEqual(r3["cached_hits"], 0)
        self.assertGreater(r3["calls"], 0)

        # Partial cache hit: edit EQ:1 -> only EQ:1 (+ canary batch) sent to vision.
        eqs = dict(FORMULAS)
        eqs["1"] = r"y = \bar{a} + b_{2}"
        (self.paper / "rebuild/equations.json").write_text(json.dumps({"equations": eqs}), encoding="utf-8")
        seen_batches.clear()

        def partial_vision(model, system, content):
            items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
            seen_batches.append(items)
            out = []
            for it in items:
                good = it["current_latex"] in {"x_i", *eqs.values()}
                out.append({"id": it["id"], "printed_latex": "", "diff_note": "" if good else "diff",
                            "status": "ok" if good else "mismatch", "fixed_latex": ""})
            return json.dumps(out), {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

        r4 = am.audit_math(self.paper, vision=partial_vision)
        self.assertTrue(r4["passed"], r4)
        self.assertEqual(r4["cached_hits"], r4["items"] - 1)
        # First batch should contain only the single uncached formula (EQ:1).
        non_canary_counts = sorted(len(b) for b in seen_batches)
        self.assertEqual(non_canary_counts[0], 1)

    @needs_lualatex
    def test_cache_integrates_with_symbol_sweep(self):
        eqs = {"1": r"s \in \mathcal{F}_1", "2": r"t \in \mathcal{F}_2", "3": r"p \le q + r'_{i}"}
        (self.paper / "rebuild/equations.json").write_text(json.dumps({"equations": eqs}), encoding="utf-8")

        # Pre-seed cache with EQ:2 as ok (simulating an earlier run that missed \mathcal{F} on EQ:2).
        with fitz.open(self.paper / "source.pdf") as doc:
            items = am.collect_items(self.paper, doc)["items"]
        pdf_hash = am.sha256_file(self.paper / "source.pdf")
        eq2_item = next(it for it in items if it["kind"] == "EQ" and it["ref"] == "2")
        eq2_key = am._cache_key(pdf_hash, am.resolve_audit_math_model(None), eq2_item)
        cache_path = self.paper / "_scratch/math-audit/cache.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({eq2_key: {"status": "ok", "diff_note": "", "printed_latex": "", "fixed_latex": ""}}),
                              encoding="utf-8")

        truth = {"x_i", r"s \in \digamma_1", r"t \in \digamma_2", eqs["3"]}
        swept_seen = []

        def vision(model, system, content):
            batch = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
            out = []
            for it in batch:
                tex = it["current_latex"]
                if tex == eqs["2"] and any("wrong symbol" in f for f in it["risk_flags"]):
                    swept_seen.append(it)
                lazy = tex == eqs["2"] and not any("wrong symbol" in f for f in it["risk_flags"])
                good = tex in truth or lazy
                out.append({"id": it["id"], "diff_note": "" if good else "glyph", "status": "ok" if good else "mismatch",
                            "fixed_latex": "" if good else tex.replace(r"\mathcal{F}", r"\digamma")})
            return json.dumps(out), {}

        report = am.audit_math(self.paper, vision=vision)
        self.assertEqual(report["cached_hits"], 1)
        self.assertTrue(swept_seen)
        self.assertEqual(sorted(a["ref"] for a in report["applied"]), ["1", "2"], report["unresolved"])
        self.assertEqual(report["symbol_sweep"]["symbols"], [r"\mathcal{F}"])
        saved_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        self.assertNotIn(eq2_key, saved_cache)

    def test_auto_fill_draft_and_cli_wiring(self):
        draft = Path(self.tmp.name) / "draft"
        draft.mkdir()
        pdf = self.paper / "source.pdf"
        (draft / "summary.v2.json").write_text(json.dumps({"source_pdf": str(pdf)}), encoding="utf-8")
        blocks = [
            {"id": "b0001", "page": 1, "kind": "paragraph",
             "text": "Let ⟦MC:c0001⟧ and ⟦MC:c0002⟧ with ⟦MC:c0003⟧ and ⟦MC:c0004⟧ and ⟦MC:c0005⟧."},
            {"id": "b0002", "page": 1, "kind": "display", "eq_number": "1", "text": "y = x (1)"},
            {"id": "b0003", "page": 1, "kind": "paragraph",
             "text": "Existing ⟦MC:c0006⟧ ⟦MC:c0007⟧ ⟦MC:c0008⟧ stay untouched."},
            {"id": "b0004", "page": 1, "kind": "display", "eq_number": "2", "text": "a = b (2)"},
            {"id": "b0005", "page": 1, "kind": "display", "eq_number": "3", "text": "bad (3)"},
        ]
        (draft / "blocks.json").write_text(json.dumps(blocks), encoding="utf-8")
        (draft / "structure.blocks.json").write_text(json.dumps({"version": 1, "blocks": {}}), encoding="utf-8")
        candidates = {
            f"c000{i}": {
                "raw": f"raw{i}",
                "signature": f"sig{i}",
                "auto_latex": None,
                "is_display": False,
                "occurrences": [{"block": "b0001" if i <= 5 else "b0003", "page": 1, "bbox": [0, 0, 10, 10]}],
            }
            for i in range(1, 9)
        }
        (draft / "math-candidates.v2.json").write_text(json.dumps(candidates), encoding="utf-8")
        map_template = {
            "c0001": {"latex": None, "raw": "raw1", "auto": False},
            "c0002": {"latex": None, "raw": "raw2", "auto": False},
            "c0003": {"latex": None, "raw": "raw3", "auto": False},
            "c0004": {"latex": None, "raw": "raw4", "auto": False},
            "c0005": {"latex": "", "raw": "raw5", "auto": False},
            "c0006": {"latex": "x_0", "raw": "raw6", "auto": True},
            "c0007": {"latex": False, "raw": "raw7", "auto": False},
            "c0008": {"latex": "drop", "raw": "raw8", "auto": False},
        }
        (draft / "math-map.template.json").write_text(json.dumps(map_template), encoding="utf-8")
        (draft / "equations.template.json").write_text(
            json.dumps({"equations": {"1": None, "2": "a = b", "3": None}}), encoding="utf-8")

        seen_ids = []

        def fake_vision(model, system, content):
            self.assertEqual(model, "claude-sonnet-5-6")
            items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
            seen_ids.extend(it["id"] for it in items)
            responses = {
                "MC:c0001": {"id": "MC:c0001", "action": "math", "latex": r"$\alpha + \beta$ \tag{9}"},
                "MC:c0002": {"id": "MC:c0002", "action": "text", "latex": ""},
                "MC:c0003": {"id": "MC:c0003", "action": "drop", "latex": ""},
                "MC:c0004": {"id": "MC:c0004", "action": "unreadable", "latex": ""},
                "MC:c0005": {"id": "MC:c0005", "action": "math", "latex": r"\directlua{os.exit()}"},
                "EQ:1": {"id": "EQ:1", "action": "math", "latex": r"$$y = \dot{x} \tag{1}$$"},
                "EQ:3": {"id": "EQ:3", "action": "math", "latex": r"\input{/etc/passwd}"},
            }
            out = [responses[it["id"]] for it in items if it["id"] in responses]
            return json.dumps(out), {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01}

        res = am.auto_fill_draft(draft, vision=fake_vision)
        self.assertEqual(sorted(seen_ids), ["EQ:1", "EQ:3", "MC:c0001", "MC:c0002", "MC:c0003", "MC:c0004", "MC:c0005"])
        self.assertEqual(res, {
            "filled_inline": 3,
            "remaining_inline": 2,
            "filled_equations": 1,
            "remaining_equations": 1,
            "calls": 1,
            "input_tokens": 10,
            "output_tokens": 5,
            "cost_usd": 0.01,
        })
        saved_map = json.loads((draft / "math-map.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_map["c0001"]["latex"], r"\alpha + \beta")
        self.assertIs(saved_map["c0002"]["latex"], False)
        self.assertEqual(saved_map["c0003"]["latex"], "drop")
        self.assertIsNone(saved_map["c0004"]["latex"])
        self.assertEqual(saved_map["c0005"]["latex"], "")
        self.assertEqual(saved_map["c0006"]["latex"], "x_0")
        self.assertIs(saved_map["c0007"]["latex"], False)
        self.assertEqual(saved_map["c0008"]["latex"], "drop")
        saved_eq = json.loads((draft / "equations.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_eq["equations"], {"1": r"y = \dot{x}", "2": "a = b", "3": None})

        # Fill remaining items manually and confirm next run makes 0 calls.
        saved_map["c0004"]["latex"] = "z"
        saved_map["c0005"]["latex"] = "w"
        saved_eq["equations"]["3"] = "c = d"
        (draft / "math-map.json").write_text(json.dumps(saved_map), encoding="utf-8")
        (draft / "equations.json").write_text(json.dumps(saved_eq), encoding="utf-8")
        res2 = am.auto_fill_draft(draft, vision=lambda *a: (_ for _ in ()).throw(AssertionError("should not call")))
        self.assertEqual((res2["calls"], res2["remaining_inline"], res2["remaining_equations"]), (0, 0, 0))

        # CLI wiring checks for `paper_ja auto-fill` and `paper_ja audit-math --no-cache`.
        with mock.patch("audit_math.auto_fill_draft", return_value={"calls": 0}) as af_mock, \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("sys.stdout"):
            rc = paper_ja.main(["auto-fill", str(draft), "--model", "claude-sonnet-5-6", "--workers", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual(af_mock.call_args.kwargs, {"model": "claude-sonnet-5-6", "workers": 2})

        with mock.patch("audit_math.audit_math", return_value={"passed": True}) as am_mock, \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_math.configure_utf8_stdio"), \
                mock.patch("sys.stdout"):
            rc = paper_ja.main(["audit-math", str(self.paper), "--no-cache"])
        self.assertEqual(rc, 0)
        self.assertFalse(am_mock.call_args.kwargs["use_cache"])

    def test_duplicate_equation_tag_disambiguation_and_range_tail(self):
        # Regression test for wang2024 EQ:45: tag (45) cited near right edge on page 1 AND printed as display on page 5;
        # also tests page-break equation (2) at top of page 3 with preceding prose on page 2, and range (10-12).
        pdir = Path(self.tmp.name) / "dup_tags"
        for d in ("sections", "ja/parts", "rebuild", "meta"):
            (pdir / d).mkdir(parents=True)
        pdf = pdir / "dup.pdf"
        page_leads = [
            "Page one introduces the overview and cites earlier system equations in passing.",
            "Page two ends right before a page-break display formula appears at the top of the next page.",
            "Page three continues after the display formula with uniqueness analysis of the equilibrium.",
            "Page four starts a multi-line range of display equations continuing onto page five.",
            "Page five in Appendix B defines the transition arrival rates for the tandem queue system.",
        ]
        with fitz.open() as doc:
            for idx, lead in enumerate(page_leads, 1):
                pg = doc.new_page(width=595, height=842)
                pg.insert_text((60, 120), lead)
                pg.insert_text((60, 160), f" Additional body text establishing right column margin on page {idx} here.")
            doc.save(pdf)
        (pdir / "SOURCE.txt").write_text(f"{pdf}\n", encoding="utf-8")
        sec_paras = [
            page_leads[0],
            page_leads[1],
            "⟦EQ:2⟧",
            page_leads[2],
            page_leads[3],
            "⟦EQ:10-12⟧",
            page_leads[4],
            "⟦EQ:45⟧",
        ]
        (pdir / "sections/01-body.txt").write_text("\n\n".join(sec_paras) + "\n", encoding="utf-8")
        (pdir / "rebuild/inline-math.json").write_text(json.dumps({"inline": {}}), encoding="utf-8")
        (pdir / "rebuild/equations.json").write_text(
            json.dumps({"equations": {"2": "a=b", "10-12": "c=d", "45": "x=y"}}), encoding="utf-8"
        )

        fake_hits = [
            {"num": "45", "page": 0, "bbox": (490, 200, 505, 210)},  # bogus early margin hit on p.1
            {"num": "2", "page": 2, "bbox": (490, 100, 505, 110)},   # true display tag at top of p.3 (occ_page=2)
            {"num": "10", "page": 3, "bbox": (490, 500, 505, 510)},  # start of range 10-12 on p.4
            {"num": "12", "page": 0, "bbox": (490, 220, 505, 230)},  # bogus early (12) on p.1
            {"num": "12", "page": 4, "bbox": (490, 110, 505, 120)},  # true end of range 10-12 on p.5
            {"num": "45", "page": 4, "bbox": (490, 440, 505, 450)},  # true display tag (45) on p.5
        ]
        with fitz.open(pdf) as doc, mock.patch("audit_math.pdf_tag_hits", return_value=fake_hits):
            collected = am.collect_items(pdir, doc)

        eq_items = [(it["ref"], it["page"]) for it in collected["items"] if it["kind"] == "EQ"]
        self.assertEqual(collected["unlocated"], [])
        # EQ:2 picks p.3 (does not regress to occ_page=2); EQ:10-12 picks p.4 + tail p.5; EQ:45 picks p.5 (single item!).
        self.assertEqual(eq_items, [("2", 3), ("10-12", 4), ("10-12", 5), ("45", 5)])

    def test_math_settings_lightweight_rejection_and_autofill_error_exit(self):
        settings = {
            "models": {
                "auto_fill": {"llm": "claude", "model": "claude-opus-5-6"},
                "audit_math": {"llm": "claude", "model": "claude-sonnet-5-6"},
            }
        }
        self.assertEqual(am.resolve_auto_fill_model(None, settings=settings), "claude-opus-5-6")
        self.assertEqual(am.resolve_auto_fill_model("claude-sonnet-5-6", settings=settings), "claude-sonnet-5-6")
        self.assertEqual(am.resolve_audit_math_model(None, settings=settings), "claude-sonnet-5-6")
        self.assertEqual(am.resolve_audit_math_model("claude-opus-5-6", settings=settings), "claude-opus-5-6")

        with self.assertRaisesRegex(ValueError, "lightweight model"):
            am.audit_math(self.paper, model="claude-haiku-5-5", dry_run=True)

        # C5: A math_audit.json stamped with a lightweight model is rejected by math_stamp_valid.
        stamp_math(self.paper)
        self.assertTrue(math_stamp_valid(self.paper))
        m_path = self.paper / "meta/math_audit.json"
        m_data = json.loads(m_path.read_text(encoding="utf-8"))
        m_data["model"] = "claude-haiku-5-5"
        m_path.write_text(json.dumps(m_data), encoding="utf-8")
        self.assertFalse(math_stamp_valid(self.paper))

        # auto-fill CLI exits 1 when vision batch errors occur.
        with mock.patch("audit_math.auto_fill_draft", return_value={"calls": 0, "call_errors": ["RuntimeError: boom"]}), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("sys.stdout"):
            rc_err = paper_ja.main(["auto-fill", str(self.paper)])
        self.assertEqual(rc_err, 1)

    def test_paragraph_spanning_full_page_float_keeps_span_near_hint(self):
        pdir = Path(self.tmp.name) / "float_span"
        for d in ("sections", "ja/parts", "rebuild", "meta"):
            (pdir / d).mkdir(parents=True)
        pdf = pdir / "source.pdf"
        with fitz.open() as doc:
            p1 = doc.new_page()
            p1.insert_text((60, 100), "First unique opening sentence anchored clearly on page one before float.")
            p2 = doc.new_page()
            p2.insert_text((60, 100), "Table 9 full page floating table content only.")
            p3 = doc.new_page()
            p3.insert_text((60, 100), "Continuation tail after the full page float with x and y.")
            p3.insert_text((60, 140), "Next unique anchored paragraph starting cleanly on page three.")
            p4 = doc.new_page()
            p4.insert_text((60, 100), "Adjacent page four anchored paragraph right after page three.")
            for idx in range(5, 8):
                doc.new_page().insert_text((60, 100), f"Filler float page {idx}.")
            p8 = doc.new_page()
            p8.insert_text((60, 100), "Far anchored paragraph four pages later on page eight.")
            doc.save(pdf)
        (pdir / "SOURCE.txt").write_text(f"{pdf}\n", encoding="utf-8")
        paras = [
            "First unique opening sentence anchored clearly on page one before float and ⟦IM:im001⟧.",
            "Next unique anchored paragraph starting cleanly on page three with ⟦IM:im002⟧.",
            "Adjacent page four anchored paragraph right after page three with ⟦IM:im003⟧.",
            "Far anchored paragraph four pages later on page eight.",
        ]
        (pdir / "sections/01-body.txt").write_text("\n\n".join(paras) + "\n", encoding="utf-8")
        (pdir / "rebuild/inline-math.json").write_text(
            json.dumps({"inline": {"im001": "x + y", "im002": "a + b", "im003": "u + v"}}), encoding="utf-8"
        )
        (pdir / "rebuild/equations.json").write_text(json.dumps({"equations": {}}), encoding="utf-8")
        with fitz.open(pdf) as doc:
            col = am.collect_items(pdir, doc)
        by_ref = {it["ref"]: it for it in col["items"]}
        self.assertEqual(by_ref["im001"]["page"], 1)
        self.assertIn(3, by_ref["im001"].get("near_hint", []))
        self.assertEqual(by_ref["im002"]["page"], 3)
        self.assertEqual(by_ref["im002"].get("near_hint", []), [])
        self.assertEqual(by_ref["im003"]["page"], 4)
        self.assertEqual(by_ref["im003"].get("near_hint", []), [])


if __name__ == "__main__":
    unittest.main()
