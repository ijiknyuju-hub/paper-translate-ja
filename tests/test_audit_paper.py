#!/usr/bin/env python3
"""Unit tests for audit_paper.py with a mock LLM (no network, temporary paper directory)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.dont_write_bytecode = True
_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import audit_paper as ap  # noqa: E402

LONG_EN = " ".join(["The commuters choose departure times in equilibrium."] * 6)
EN = [
    "1. Introduction",
    "2.1. Model",
    "If the cost is high, the flow ⟦IM:im001⟧ increases.",
    "The departure time of each commuter is fixed.",
    "The total travel cost is a small constant.",
    LONG_EN,
    "⟦TABLE:1⟧",
]
JA = [
    "1. はじめに",
    "2.1. モデル",
    "費用が高い場合、交通量⟦IM:im001⟧は増加する。",
    "各通勤者の出発時刻は固定されている。",
    "総旅行費用は小さい定数である。",
    "通勤者は均衡において出発時刻を選択する。" * 6,
    "⟦TABLE:1⟧",
]


def make_paper(root: Path) -> Path:
    for d in ("sections", "ja/parts", "rebuild/tables", "rebuild/tables-ja"):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "sections/01-intro.txt").write_text("\n\n".join(EN) + "\n", encoding="utf-8")
    (root / "ja/parts/01-intro.ja.txt").write_text("\n\n".join(JA) + "\n", encoding="utf-8")
    (root / "sections/99-references.txt").write_text("Smith, J. A long reference title here.\n", encoding="utf-8")
    # --stamp requires a strict-clean paper: Japanese title and a verbatim references copy
    (root / "ja/parts/99-references.ja.txt").write_text("Smith, J. A long reference title here.\n", encoding="utf-8")
    (root / "meta").mkdir(exist_ok=True)
    (root / "meta/page_map.json").write_text(json.dumps({"hub": {"title": "テスト論文"}}), encoding="utf-8")
    (root / "rebuild/tables/table-1.tsv").write_text("Symbol\tMeaning\n$x$\tqueue length\n1\t2\n", encoding="utf-8")
    (root / "rebuild/tables-ja/table-1.tsv").write_text("記号\t意味\n$x$\t待ち行列長\n1\t2\n", encoding="utf-8")
    (root / "rebuild/inline-math.json").write_text(json.dumps({"inline": {"im001": "q" * 200}}), encoding="utf-8")
    return root


def reply(results):
    return {"text": "```json\n" + json.dumps({"results": results}, ensure_ascii=False) + "\n```", "seconds": 0.1,
            "input_tokens": 1, "output_tokens": 1, "cost_usd": None, "tokens_estimated": False}


def items_of(user: str) -> list[dict]:
    return json.loads(user.split("Items:\n", 1)[1])


def mock_llm(flag=None, patches=None):
    """Flags every text that differs from the pristine JA (i.e. canaries), plus ids in `patches`."""
    patches = patches or {}
    pristine = set(JA) | {"記号 | 意味", "$x$ | 待ち行列長"}

    def llm(system, user):
        out = []
        for it in items_of(user):
            bad = it["ja"] not in pristine or it["id"] in patches
            out.append({"id": it["id"], "status": "mismatch" if bad else "ok",
                        "severity": "major" if bad else "none", "issue": "x" if bad else "",
                        "patches": patches.get(it["id"], [{"old": "は", "new": "が"}] if bad else [])})
        return reply(out)
    return llm


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_paper(Path(self.tmp.name))
        self.ja = self.root / "ja/parts/01-intro.ja.txt"
        self.table = self.root / "rebuild/tables-ja/table-1.tsv"

    def tearDown(self):
        self.tmp.cleanup()

    def items(self):
        return ap.collect_audit_items(self.root)

    def patch(self, item_id, old, new, severity="major", **kw):
        res = {item_id: {"status": "mismatch", "severity": severity, "issue": "", "patches": [{"old": old, "new": new}]}}
        return ap.apply_patches(self.root, self.items()["items"], res, **kw)

    def test_skip_table_rows_and_legend(self):
        c = self.items()
        ids = [i["id"] for i in c["items"]]
        self.assertIn("01-intro:1", ids)
        self.assertIn("01-intro:2", ids)
        self.assertIn("01-intro:7", c["skipped_non_prose"])
        self.assertIn("table-1:r2", ids)
        self.assertIn("table-1:r3", c["skipped_non_prose"])
        self.assertFalse(any("references" in i for i in ids))
        item = next(i for i in c["items"] if i["id"] == "01-intro:3")
        self.assertEqual(len(item["math_legend"]["⟦IM:im001⟧"]), 120)
        self.assertEqual(c["mechanical_errors"], [])

    def test_risk_questions(self):
        q = " ".join(ap.detect_risk_questions("If and only if the dis-utility is not lower, respectively, at that time."))
        for key in ("respectively", "iff", "time-instant", "polarity", "negation"):
            self.assertIn(key, q)
        self.assertEqual(ap.detect_risk_questions("We study a network."), [])

    def test_canaries_are_copies(self):
        items = self.items()["items"]
        before = json.dumps(items, ensure_ascii=False)
        batch, manifest = ap.inject_canaries(items, seed=42, count=4)
        self.assertEqual({m["mutation_type"] for m in manifest}, set(ap.CANARY_TYPES))
        self.assertEqual(json.dumps(items, ensure_ascii=False), before)
        self.assertEqual(len(batch), len(items) + 4)
        by_id = {i["id"]: i for i in batch}
        for m in manifest:
            self.assertNotEqual(by_id[m["id"]]["ja"], by_id[m["source_id"]]["ja"])
        shards = ap.make_shards(batch, 4)
        for m in manifest:
            self.assertFalse(any({m["id"], m["source_id"]} <= {i["id"] for i in s} for s in shards))

    def test_end_to_end_excludes_canaries(self):
        before = self.ja.read_text(encoding="utf-8")
        report = ap.audit_paper(self.root, mock_llm(), mock_llm(), stamp=False)
        self.assertEqual(report["metrics"]["canary_recall"], 1.0)
        self.assertEqual(report["applied"], [])
        self.assertEqual(self.ja.read_text(encoding="utf-8"), before)
        self.assertTrue(report["verification"]["ran"])
        self.assertTrue(report["passed"], report["unresolved"])
        self.assertTrue(Path(report["report_file"]).is_file())

    def test_stamp_trust_levels(self):
        for verifier, level, key in ((mock_llm(), "high", "hashes"), (None, "ai_checked", "ai_checked_hashes")):
            report = ap.audit_paper(self.root, mock_llm(), verifier, stamp=True,
                                    identities={"llm": "claude", "verifier_llm": "gemini"})
            data = json.loads((self.root / "meta/audit.json").read_text(encoding="utf-8"))
            self.assertEqual((report["stamp"]["trust_level"], data["trust_level"]), (level, level))
            self.assertIn("ja/parts/01-intro.ja.txt", data[key])
            (self.root / "meta/audit.json").unlink()
        ap.audit_paper(self.root, mock_llm(), mock_llm(), stamp=True, identities={"llm": "claude", "verifier_llm": "gemini"})
        kept = ap.audit_paper(self.root, mock_llm(), stamp=True)
        self.assertTrue(kept["stamp"]["kept_existing"])

    def test_no_stamp_when_canary_missed(self):
        def blind(system, user):
            return reply([{"id": i["id"], "status": "ok", "severity": "none"} for i in items_of(user)])
        report = ap.audit_paper(self.root, blind, stamp=True)
        self.assertEqual(report["metrics"]["canary_recall"], 0.0)
        self.assertFalse(report["passed"])
        self.assertFalse((self.root / "meta/audit.json").exists())

    def test_apply_paragraph_and_meta(self):
        out = self.patch("01-intro:5", "定数である", "一定値である")
        self.assertEqual(len(out["applied"]), 1)
        self.assertIn("総旅行費用は小さい一定値である。", self.ja.read_text(encoding="utf-8"))
        meta = json.loads(Path(str(self.ja) + ".meta.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["result"], meta["reason"]), ("manual", "audit_paper auto-patch"))

    def test_reject_placeholder_damage_and_ambiguity(self):
        before = self.ja.read_text(encoding="utf-8")
        for old, new in (("交通量⟦IM:im001⟧は", "交通量は"), ("⟦IM:im001⟧", "⟦IM:im002⟧"),
                         ("は増加", "は⟦IM:im001⟧増加"), ("im001", "im009"), ("交通量⟦IM:", "量"),
                         ("存在しない", "x")):
            out = self.patch("01-intro:3", old, new)
            self.assertEqual((len(out["applied"]), len(out["rejected_patches"])), (0, 1), (old, new))
            self.assertTrue(out["rejected_patches"][0]["reason"])
        repeated = self.patch("01-intro:6", "通勤者", "利用者")
        self.assertIn("6 times", repeated["rejected_patches"][0]["reason"])
        self.assertEqual(self.ja.read_text(encoding="utf-8"), before)

    def test_table_minor_and_dry_run(self):
        before = self.table.read_text(encoding="utf-8")
        self.assertEqual(self.patch("table-1:r2", "待ち行列長", "行列長", severity="minor")["applied"], [])
        self.assertEqual(len(self.patch("table-1:r2", "$x$", "$y$")["rejected_patches"]), 1)
        self.assertEqual(len(self.patch("table-1:r2", "待ち行列長", "行列長", dry_run=True)["applied"]), 1)
        self.assertEqual(self.table.read_text(encoding="utf-8"), before)
        self.patch("table-1:r2", "待ち行列長", "行列長", severity="minor", apply_minor=True)
        self.assertIn("$x$\t行列長\n", self.table.read_text(encoding="utf-8"))

    def test_missing_id_retried_once(self):
        calls = []

        def flaky(system, user):
            sent = items_of(user)
            self.assertTrue(all(i["id"].startswith("u") and len(i["id"]) == 4 for i in sent))
            ens = [i["en"] for i in sent]
            calls.append(ens)
            give = sent[1:] if len(calls) == 1 else sent
            return reply([{"id": i["id"], "status": "ok", "severity": "none"} for i in give])

        items = self.items()["items"]
        out = ap.run_primary_audit(items, flaky, shards=1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], calls[0][:1])
        self.assertEqual(out["missing"], [])
        calls.clear()
        out = ap.run_primary_audit(items, lambda s, u: calls.append(1) or reply([]), shards=1)
        self.assertEqual((len(calls), len(out["missing"])), (2, len(items)))

    def repair_mocks(self, fixed: bool):
        """Primary patches paragraph 5 badly once; the verifier keeps rejecting `一定値` until it is repaired."""
        seen = []

        def primary(system, user):
            sent = items_of(user)
            if system.startswith(ap.REPAIR_PROMPT[:40]):
                seen.append(sent)
                patches = [{"old": "総旅行費用は小さい一定値である。", "new": "総移動費用は小さい定数である。"}] if fixed else []
                return reply([{"id": i["id"], "status": "mismatch", "severity": "major", "patches": patches}
                              for i in sent])
            out = []
            pristine = set(JA) | {"記号 | 意味", "$x$ | 待ち行列長"}
            for i in sent:
                if i["ja"] == JA[4]:
                    out.append({"id": i["id"], "status": "mismatch", "severity": "major",
                                "patches": [{"old": "定数である", "new": "一定値である"}]})
                else:
                    bad = i["ja"] not in pristine
                    out.append({"id": i["id"], "status": "mismatch" if bad else "ok",
                                "severity": "major" if bad else "none"})
            return reply(out)

        def verifier(system, user):
            return reply([{"id": i["id"], "status": "mismatch" if "一定値" in i["ja"] else "ok",
                           "severity": "major" if "一定値" in i["ja"] else "none", "issue": "wrong term"}
                          for i in items_of(user)])
        return primary, verifier, seen

    def test_repair_round_clears_residual(self):
        primary, verifier, seen = self.repair_mocks(fixed=True)
        report = ap.audit_paper(self.root, primary, verifier, stamp=True,
                                identities={"llm": "claude", "verifier_llm": "gemini"})
        self.assertEqual(len(seen), 1)
        self.assertEqual([i["verifier_issue"] for i in seen[0]], ["wrong term"])
        self.assertEqual(report["repair_rounds"][0]["cleared_ids"], ["01-intro:5"])
        self.assertEqual(report["verification"]["residual_blocking"], [])
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["stamp"]["trust_level"], "high")
        self.assertIn("総移動費用は小さい定数である。", self.ja.read_text(encoding="utf-8"))

    def test_repair_failure_and_disabled(self):
        for rounds, expected in ((1, 1), (0, 0)):
            make_paper(self.root)
            primary, verifier, seen = self.repair_mocks(fixed=False)
            report = ap.audit_paper(self.root, primary, verifier, stamp=True, max_repair_rounds=rounds)
            self.assertEqual((len(seen), len(report["repair_rounds"])), (expected, expected))
            self.assertFalse(report["passed"])
            self.assertIsNone(report["stamp"])

    def test_verification_uses_two_shards(self):
        items = self.items()["items"]
        sizes = []

        def ok(system, user):
            sizes.append(len(items_of(user)))
            return reply([{"id": i["id"], "status": "ok", "severity": "none"} for i in items_of(user)])

        out = ap.run_cross_verification(items, {}, [i["id"] for i in items], ok)
        self.assertGreaterEqual(len(items), 6)
        self.assertEqual((len(sizes), sum(sizes), out["missing"]), (2, len(items), []))

    def test_stamp_needs_mechanical_verify(self):
        (self.root / "sections/01-intro.txt").write_text("\n\n".join(EN[:-1]) + "\n", encoding="utf-8")
        (self.root / "ja/parts/01-intro.ja.txt").write_text("\n\n".join(JA[:-1]) + "\n", encoding="utf-8")
        report = ap.audit_paper(self.root, mock_llm(), mock_llm(), stamp=True, identities={"llm": "claude", "verifier_llm": "gemini"})
        self.assertEqual(report["stamp"]["skipped"], "mechanical verify failed")
        self.assertFalse((self.root / "meta/audit.json").exists())

    def test_reader_trust_from_stamp(self):
        from test_audit_math import stamp_math
        ap.audit_paper(self.root, mock_llm(), stamp=True)
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "ai_checked")
        path = self.root / "meta/audit.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["hashes"] = data.pop("ai_checked_hashes")
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "ai_checked")
        data["trust_level"] = "high"
        path.write_text(json.dumps(data), encoding="utf-8")
        # PDF-derived: a translation audit alone is not enough for `high`.
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "ai_checked")
        stamp_math(self.root)
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "high")
        self.ja.write_text(self.ja.read_text(encoding="utf-8").replace("定数", "一定"), encoding="utf-8")
        doc = ap.load_paper_document(self.root)  # stale translation stamp, math audit still valid
        self.assertEqual((doc.reader_trust, doc.prose_trust, doc.math_trust), ("machine_checked", "stale", "verified"))

    def test_single_mode_never_reaches_high(self):
        with mock.patch("audit_paper.detect_available_llms", return_value={"vendors": ["anthropic"], "backends": ["claude"]}):
            plan = ap.resolve_audit_plan("claude", None, None, None)
        self.assertEqual((plan["mode"], plan["model"], plan["verifier_llm"], plan["verifier_model"]),
                         ("single", "claude-sonnet-5-6", "claude", "claude-sonnet-5-6"))
        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "openai"], "backends": ["claude", "codex"]}):
            cross = ap.resolve_audit_plan("claude", None, None, None)
        self.assertEqual((cross["mode"], cross["model"], cross["verifier_llm"]), ("cross", None, "codex"))
        calls = []

        def fake(backend, system, user, model=None, timeout=600):
            calls.append((backend, model, system == ap.VERIFY_PROMPT))
            return mock_llm()(system, user)

        with mock.patch("audit_paper.call_llm", side_effect=fake), mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("audit_paper.configure_utf8_stdio"):
            ap.main([str(self.root), "--mode", "single", "--stamp"])
        self.assertIn(("claude", "claude-sonnet-5-6", True), calls)
        stamp = json.loads((self.root / "meta/audit.json").read_text(encoding="utf-8"))
        self.assertEqual(stamp["trust_level"], "ai_checked")
        self.assertNotIn("hashes", stamp)
        for verifier in ("same", "none", None, "claude"):
            res = ap.write_stamp(self.root, True, ["x"], llm="claude", verifier_llm=verifier)
            self.assertEqual(res["trust_level"], "ai_checked", verifier)

    def test_canary_missed_shard_retried_once_and_recovers(self):
        items = self.items()["items"]
        batch, manifest = ap.inject_canaries(items, seed=42)
        groups = ap.make_shards(batch, 4)
        target_canary = next(it for it in batch if it["id"] == manifest[0]["id"])
        pristine = set(JA) | {"記号 | 意味", "$x$ | 待ち行列長"}
        seen_target = 0
        total_calls = 0

        def flaky_canary(system, user):
            nonlocal seen_target, total_calls
            total_calls += 1
            out = []
            for it in items_of(user):
                if it["ja"] == target_canary["ja"]:
                    seen_target += 1
                    miss = seen_target == 1
                    out.append({"id": it["id"], "status": "ok" if miss else "mismatch",
                                "severity": "none" if miss else "major", "issue": "" if miss else "x", "patches": []})
                else:
                    bad = it["ja"] not in pristine
                    out.append({"id": it["id"], "status": "mismatch" if bad else "ok",
                                "severity": "major" if bad else "none", "issue": "x" if bad else "", "patches": []})
            resp = reply(out)
            resp["cost_usd"] = 0.05
            return resp

        report = ap.audit_paper(self.root, flaky_canary, shards=4, seed=42)
        self.assertEqual(total_calls, len(groups) + 1)
        self.assertEqual(seen_target, 2)
        self.assertEqual(report["metrics"]["canary_recall"], 1.0)
        self.assertTrue(report["passed"], report)
        self.assertFalse(report["patches_withheld"])
        retried_shards = [s for s in report["shards"] if s.get("canary_retried")]
        self.assertEqual(len(retried_shards), 1)
        self.assertEqual(len(retried_shards[0]["calls"]), 2)
        self.assertEqual(report["metrics"]["cost_usd"], round(0.05 * (len(groups) + 1), 4))

    def test_canary_missed_shard_retried_at_most_once_and_blocks_write(self):
        items = self.items()["items"]
        batch, manifest = ap.inject_canaries(items, seed=42)
        groups = ap.make_shards(batch, 4)
        target_canary = next(it for it in batch if it["id"] == manifest[0]["id"])
        pristine = set(JA) | {"記号 | 意味", "$x$ | 待ち行列長"}
        total_calls = 0
        before = self.ja.read_text(encoding="utf-8")

        def always_miss_one(system, user):
            nonlocal total_calls
            total_calls += 1
            out = []
            for it in items_of(user):
                if it["ja"] == target_canary["ja"]:
                    out.append({"id": it["id"], "status": "ok", "severity": "none", "issue": "", "patches": []})
                elif it["ja"] == JA[4]:
                    out.append({"id": it["id"], "status": "mismatch", "severity": "major", "issue": "x",
                                "patches": [{"old": "定数である", "new": "一定値である"}]})
                else:
                    bad = it["ja"] not in pristine
                    out.append({"id": it["id"], "status": "mismatch" if bad else "ok",
                                "severity": "major" if bad else "none", "issue": "x" if bad else "", "patches": []})
            return reply(out)

        report = ap.audit_paper(self.root, always_miss_one, shards=4, seed=42, stamp=True)
        self.assertEqual(total_calls, len(groups) + 1)
        self.assertLess(report["metrics"]["canary_recall"], 1.0)
        self.assertFalse(report["passed"])
        self.assertTrue(report["patches_withheld"])
        self.assertEqual(self.ja.read_text(encoding="utf-8"), before)
        self.assertFalse((self.root / "meta/audit.json").exists())


if __name__ == "__main__":
    unittest.main()
