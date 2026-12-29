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
        self._env = mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": "none"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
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
            valid_ja = (set(JA) - {JA[4]}) | {"記号 | 意味", "$x$ | 待ち行列長", "総移動費用は小さい定数である。"}
            out = []
            for i in items_of(user):
                bad = "一定値" in i["ja"] or i["ja"] not in valid_ja
                out.append({
                    "id": i["id"],
                    "status": "mismatch" if bad else "ok",
                    "severity": "major" if bad else "none",
                    "issue": "wrong term" if "一定値" in i["ja"] else ("canary" if bad else ""),
                })
            return reply(out)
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
        base = mock_llm()

        def ok(system, user):
            sizes.append(len(items_of(user)))
            return base(system, user)

        out = ap.run_cross_verification(items, {}, [i["id"] for i in items], ok)
        self.assertGreaterEqual(len(items), 6)
        self.assertGreater(out["canary"]["planted"], 0)
        self.assertEqual((len(sizes), sum(sizes), out["missing"]),
                         (2, len(items) + out["canary"]["planted"], []))
        self.assertEqual(len(out["checked_ids"]), len(items))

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

    def test_lightweight_model_regex_and_vendor_router_prefix(self):
        import llm_client
        import platform_config

        for light in ("gpt-6-luna", "gpt-5.6-luna", "claude-haiku-5-5", "gemini-3.8-flash",
                      "gemini-2.5-flash-lite", "o4-mini", "gpt5mini", "gpt-5-nano",
                      "gemini-helium", "mistral-small-latest"):
            self.assertTrue(platform_config.is_lightweight_model(light), light)
        for strong in ("gemini-4-neon-high", "gemini-4-carbon", "minimax-m3", "claude-sonnet-5-6",
                       "claude-opus-5-6", "gpt-6.1-sol", "gpt-5.6-terra", "grok-4.7", None, ""):
            self.assertFalse(platform_config.is_lightweight_model(strong), strong)

        self.assertEqual(llm_client.vendor_of("openai", "anthropic/claude-haiku-5-5"), "anthropic")
        self.assertEqual(llm_client.vendor_of("openai", "us.anthropic.claude-opus-5-6"), "anthropic")
        self.assertEqual(llm_client.vendor_of("openai", "google/gemini-4-neon"), "google")
        self.assertEqual(llm_client.vendor_of("claude", "claude-opus-5-6"), "anthropic")

    def test_settings_models_validation_resolution_and_doctor(self):
        import auto_glossary
        import doctor
        import platform_config

        cfg_path = self.root / "settings.json"
        cfg_data = {
            "default_audit_mode": "cross",
            "models": {
                "auto_fill": "claude-sonnet-5-6",
                "audit_math": {"llm": "claude", "model": "claude-opus-5-6"},
                "auto_glossary": {"llm": "claude", "model": "claude-sonnet-5-6"},
                "audit_primary": {"llm": "claude", "model": "claude-opus-5-6"},
                "audit_verifier": {"llm": "gemini", "model": "gemini-4-neon-high"},
            },
        }
        cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": str(cfg_path)}):
            loaded = platform_config.load_user_settings(strict=True)
            only = {"llm": "claude", "model": "claude-sonnet-5-6", "effort": None}
            self.assertEqual(loaded["models"]["auto_fill"], {**only, "candidates": [only]})
            # Configured verifier stays pinned even when agy is currently unauthenticated (no silent degradation).
            with mock.patch("audit_paper.detect_available_llms",
                            return_value={"vendors": ["anthropic"], "backends": ["claude"],
                                          "unauthenticated": [{"cli": "agy", "hint": "agy login"}]}):
                plan = ap.resolve_audit_plan(None, None, None, None, settings=loaded)
                self.assertEqual(
                    plan,
                    {"mode": "cross", "llm": "claude", "model": "claude-opus-5-6",
                     "verifier_llm": "gemini", "verifier_model": "gemini-4-neon-high"},
                )
                # Explicit --mode single ignores cross audit_verifier without raising ValueError.
                single_plan = ap.resolve_audit_plan(None, None, None, None, "single", settings=loaded)
                self.assertEqual(single_plan["mode"], "single")
                self.assertEqual(single_plan["verifier_llm"], "claude")
                # Overriding --llm to a different backend drops settings' incompatible model name.
                override_plan = ap.resolve_audit_plan("gemini", None, "claude", None, "cross", settings=loaded)
                self.assertIsNone(override_plan["model"])
                self.assertIsNone(override_plan["verifier_model"])

            self.assertEqual(auto_glossary.resolve_glossary_llm(None, None, settings=loaded),
                             ("claude", "claude-sonnet-5-6"))
            self.assertEqual(auto_glossary.resolve_glossary_llm("gemini", None, settings=loaded),
                             ("gemini", None))

            llms = {"backends": ["claude"], "vendors": ["anthropic"], "default_mode": "single",
                    "unauthenticated": [{"cli": "agy", "hint": "agy login"}]}
            with mock.patch("doctor.platform_config.detect_available_llms", return_value=llms), \
                    mock.patch("doctor.shutil.which", side_effect=lambda n: f"/bin/{n}" if n in ("claude", "agy") else None):
                rep = doctor.collect()
                self.assertTrue(rep["models"]["pinned"])
                self.assertTrue(any("audit_verifier" in w and "not logged in" in w for w in rep["models"]["warnings"]))
                table = doctor.format_table(rep)
                self.assertIn("[WARN] Models", table)

        # Invalid settings files (and missing PAPER_JA_CONFIG path) fail fast under strict=True and mark doctor [NG].
        llms_stub = {"backends": ["claude"], "vendors": ["anthropic"], "default_mode": "single", "unauthenticated": []}
        tex_stub = {"tools": {"lualatex": "/bin/lualatex"}, "missing_files": [], "optional_missing_files": [],
                    "fix": None, "optional_fix": None, "ok": True}
        tr_stub = {"api_key_set": True, "api_model": "plamo", "trial_ends": "2027-01-31",
                   "llama_server": None, "gguf": None, "local_ok": False}
        for bad_obj in (
            "{broken json",
            json.dumps({"models": {"audit_math": {"llm": "gemini", "model": "gemini-4-neon"}}}),
            json.dumps({"models": {"audit_verifier": {"model": "claude-sonnet-5-6"}}}),
            json.dumps({"models": {"unknown_stage": {"llm": "claude", "model": "claude-sonnet-5-6"}}}),
            json.dumps({"models": {"audit_primary": {"llm": "claude", "api_key": "secret"}}}),
        ):
            cfg_path.write_text(bad_obj, encoding="utf-8")
            with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": str(cfg_path)}), \
                    mock.patch("doctor.platform_config.detect_available_llms", return_value=llms_stub), \
                    mock.patch("doctor._tex_info", return_value=tex_stub), \
                    mock.patch("doctor._translation_info", return_value=tr_stub):
                with self.assertRaises(ValueError):
                    platform_config.load_user_settings(strict=True)
                rep_bad = doctor.collect()
                self.assertFalse(rep_bad["ok"])
                self.assertFalse(rep_bad["settings"]["ok"])

        with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": str(self.root / "typo-missing.json")}), \
                mock.patch("doctor.platform_config.detect_available_llms", return_value=llms_stub), \
                mock.patch("doctor._tex_info", return_value=tex_stub), \
                mock.patch("doctor._translation_info", return_value=tr_stub):
            with self.assertRaisesRegex(ValueError, "non-existent file"):
                platform_config.load_user_settings(strict=True)
            self.assertFalse(doctor.collect()["ok"])

        # Same-vendor audit_verifier in settings.json works for single/auto and warns/errors for cross (R2).
        same_vendor_cfg = {
            "models": {
                "audit_primary": {"llm": "claude", "model": "claude-sonnet-5-6"},
                "audit_verifier": {"llm": "claude", "model": "claude-opus-5-6"},
            }
        }
        cfg_path.write_text(json.dumps(same_vendor_cfg), encoding="utf-8")
        with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": str(cfg_path)}), \
                mock.patch("audit_paper.detect_available_llms", return_value=llms_stub):
            loaded_same = platform_config.load_user_settings(strict=True)
            auto_p = ap.resolve_audit_plan(None, None, None, None, "auto", settings=loaded_same)
            self.assertEqual(auto_p, {"mode": "single", "llm": "claude", "model": "claude-sonnet-5-6",
                                      "verifier_llm": "claude", "verifier_model": "claude-opus-5-6"})
            single_p = ap.resolve_audit_plan(None, None, None, None, "single", settings=loaded_same)
            self.assertEqual(single_p["verifier_model"], "claude-opus-5-6")
            with self.assertRaisesRegex(ValueError, "same vendor"):
                ap.resolve_audit_plan(None, None, None, None, "cross", settings=loaded_same)

    def test_lightweight_blocked_in_cross_preflight_stamp_and_paper_ir(self):
        from test_audit_math import stamp_math

        stamp_math(self.root)
        with self.assertRaisesRegex(ValueError, "lightweight verifier model"):
            ap.resolve_audit_plan("claude", "claude-opus-5-6", "codex", "gpt-6-luna", "cross")

        # Preflight catches unconfigured default resolving to lightweight (e.g. codex -> gpt-6-luna) before shards run.
        calls_seen = []

        def preflight_luna(backend, system, user, model=None, timeout=600):
            calls_seen.append((backend, user))
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6" if backend == "claude" else "gpt-6-luna"
            return res

        before_ja = self.ja.read_text(encoding="utf-8")
        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "openai"], "backends": ["claude", "codex"]}), \
                mock.patch("audit_paper.call_llm", side_effect=preflight_luna), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc = ap.main([str(self.root), "--mode", "cross", "--stamp"])
        self.assertEqual(rc, 1)
        # Only the 2 empty preflight probes ran; zero paper shards executed and no stamp written.
        self.assertEqual(calls_seen, [("claude", "Items:\n[]"), ("codex", "Items:\n[]")])
        self.assertEqual(self.ja.read_text(encoding="utf-8"), before_ja)
        self.assertFalse((self.root / "meta/audit.json").exists())

        # Preflight error on verifier fails fast before primary runs or edits files.
        def preflight_auth_fail(backend, system, user, model=None, timeout=600):
            if backend == "gemini":
                raise RuntimeError("agy CLI is not logged in")
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6"
            return res

        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "google"], "backends": ["claude", "agy"]}), \
                mock.patch("audit_paper.call_llm", side_effect=preflight_auth_fail), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_fail = ap.main([str(self.root), "--llm", "claude", "--verifier-llm", "gemini", "--stamp"])
        self.assertEqual(rc_fail, 1)
        self.assertFalse((self.root / "meta/audit.json").exists())

        # R1 + C1: CLI alias resolving to lightweight model (or None) fails fast in preflight despite non-lightweight alias.
        def alias_to_luna(backend, system, user, model=None, timeout=600):
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6" if backend == "claude" else "gpt-6-luna"
            return res

        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "openai"], "backends": ["claude", "codex"]}), \
                mock.patch("audit_paper.call_llm", side_effect=alias_to_luna), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_alias = ap.main([str(self.root), "--mode", "cross", "--llm", "claude", "--model", "opus",
                                "--verifier-llm", "codex", "--verifier-model", "team-default", "--stamp"])
        self.assertEqual(rc_alias, 1)
        self.assertFalse((self.root / "meta/audit.json").exists())

        def unknown_codex_model(backend, system, user, model=None, timeout=600):
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6" if backend == "claude" else None
            return res

        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "openai"], "backends": ["claude", "codex"]}), \
                mock.patch("audit_paper.call_llm", side_effect=unknown_codex_model), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_unk = ap.main([str(self.root), "--mode", "cross", "--stamp"])
        self.assertEqual(rc_unk, 1)

        # C4: Human mark-audited with a name like "Luna Smith" is NOT misclassified as a lightweight LLM stamp.
        import paper_ja

        paper_ja.cmd_mark_audited(self.root, reviewer="Luna Smith", note="human review")
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "high")

        # Legacy meta/audit.json stamped with gpt-6-luna is downgraded to ai_checked by paper_ir and not protected.
        doc = ap.load_paper_document(self.root)
        legacy_stamp = {
            "version": 2,
            "reviewer": "claude:default + codex:gpt-6-luna",
            "date": "2026-12-25",
            "note": "audit_paper",
            "trust_level": "high",
            "hashes": ap.auditable_hashes(doc.input_hashes),
        }
        audit_path = self.root / "meta/audit.json"
        audit_path.write_text(json.dumps(legacy_stamp), encoding="utf-8")
        reloaded = ap.load_paper_document(self.root)
        self.assertEqual((reloaded.reader_trust, reloaded.prose_trust), ("ai_checked", "ai_checked"))
        res_overwrite = ap.write_stamp(self.root, False, ["claude:claude-sonnet-5-6"], llm="claude",
                                       model="claude-sonnet-5-6", verifier_llm="same")
        self.assertFalse(res_overwrite.get("kept_existing", False))

    def test_verifier_canaries_and_resolved_model_recording(self):
        # Blind rubber-stamp verifier fails verifier canaries and blocks passing/stamping.
        def blind_verifier(system, user):
            return reply([{"id": i["id"], "status": "ok", "severity": "none"} for i in items_of(user)])

        rep_blind = ap.audit_paper(self.root, mock_llm(), blind_verifier, stamp=True,
                                   identities={"llm": "claude", "model": "claude-opus-5-6",
                                               "verifier_llm": "gemini", "verifier_model": "gemini-4-neon-high"})
        self.assertEqual(rep_blind["metrics"]["verifier_canary_recall"], 0.0)
        self.assertFalse(rep_blind["passed"])
        self.assertIsNone(rep_blind["stamp"])
        self.assertFalse((self.root / "meta/audit.json").exists())

        # Flaky verifier missing 1 canary on first pass recovers on single retry and records resolved model IDs.
        v_calls = 0

        def resolving_llm(backend, system, user, model=None, timeout=600):
            nonlocal v_calls
            sent = items_of(user)
            if backend == "gemini" and sent:
                v_calls += 1
                if v_calls == 1:
                    # Miss any mutated item on the first verifier shard call only.
                    res = reply([{"id": i["id"], "status": "ok", "severity": "none"} for i in sent])
                    res["resolved_model"] = "gemini-4-neon-high"
                    return res
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6" if backend == "claude" else "gemini-4-neon-high"
            return res

        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic", "google"], "backends": ["claude", "agy"]}), \
                mock.patch("audit_paper.call_llm", side_effect=resolving_llm), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc = ap.main([str(self.root), "--mode", "cross", "--llm", "claude", "--model", "opus",
                          "--verifier-llm", "gemini", "--stamp"])
        self.assertEqual(rc, 0)
        saved_stamp = json.loads((self.root / "meta/audit.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_stamp["trust_level"], "high")
        # Concrete resolved_model ('claude-opus-5-6') wins over CLI alias ('opus').
        self.assertEqual(saved_stamp["reviewer"], "claude:claude-opus-5-6 + gemini:gemini-4-neon-high")
        self.assertEqual(saved_stamp["primary_model"], "claude-opus-5-6")
        self.assertEqual(saved_stamp["verifier_model"], "gemini-4-neon-high")
        self.assertEqual(saved_stamp["gate_version"], ap.STAMP_GATE_VERSION)

        # C3: Sampled verification items carry context_en/context_ja even when changed_ids is empty.
        items = self.items()["items"]
        ok_map = {it["id"]: {"status": "ok", "severity": "none"} for it in items}
        sel = ap.select_verification_items(items, ok_map, changed_ids=[], seed=42)
        self.assertTrue(any("context_en" in it and "context_ja" in it for it in sel))

    def test_llm_client_extracts_resolved_model_for_claude_and_codex(self):
        import llm_client

        claude_payload = {
            "result": '{"results":[]}',
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "modelUsage": {
                "claude-haiku-5-5": {"inputTokens": 40, "outputTokens": 12},
                "claude-opus-5-6": {"inputTokens": 10, "outputTokens": 3},
            },
        }
        with mock.patch("llm_client._run", return_value=json.dumps(claude_payload)):
            c_out = llm_client.call_llm("claude", "sys", "usr", model=None)
        self.assertEqual(c_out["resolved_model"], "claude-opus-5-6")

        haiku_only = {"result": '{"results":[]}', "modelUsage": {"claude-haiku-5-5": {"inputTokens": 10, "outputTokens": 3}}}
        with mock.patch("llm_client._run", return_value=json.dumps(haiku_only)):
            h_out = llm_client.call_llm("claude", "sys", "usr", model=None)
        self.assertEqual(h_out["resolved_model"], "claude-haiku-5-5")

        codex_jsonl = '\n'.join([
            json.dumps({"type": "session.configured", "model": "gpt-6.1-sol"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 120, "output_tokens": 30}}),
        ])

        def fake_codex_run(cmd, stdin, timeout):
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text('{"results":[]}', encoding="utf-8")
            return codex_jsonl

        with mock.patch("llm_client._run", side_effect=fake_codex_run):
            x_out = llm_client.call_llm("codex", "sys", "usr", model=None)
        self.assertEqual(x_out["resolved_model"], "gpt-6.1-sol")
        self.assertEqual((x_out["input_tokens"], x_out["output_tokens"], x_out["tokens_estimated"]), (120, 30, False))

    def test_emit_verify_and_apply_verify_end_to_end_via_paper_ja(self):
        import paper_ja
        from test_audit_math import stamp_math

        stamp_math(self.root)
        called_backends = []

        def primary_only_llm(backend, system, user, model=None, timeout=600):
            called_backends.append(backend)
            res = mock_llm()(system, user)
            res["resolved_model"] = "claude-opus-5-6"
            return res

        with mock.patch("audit_paper.detect_available_llms",
                        return_value={"vendors": ["anthropic"], "backends": ["claude"],
                                      "unauthenticated": [{"cli": "agy", "hint": "agy login"}]}), \
                mock.patch("audit_paper.call_llm", side_effect=primary_only_llm), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_emit = paper_ja.main(["audit", str(self.root), "--emit-verify"])
        self.assertEqual(rc_emit, 0)
        self.assertEqual(set(called_backends), {"claude"})

        pack_dir = self.root / "_scratch/audit-pack"
        payload_path = pack_dir / "verify_payload.txt"
        state_path = pack_dir / "verify_state.json"
        self.assertTrue(payload_path.is_file())
        self.assertTrue(state_path.is_file())
        payload_text = payload_path.read_text(encoding="utf-8")
        self.assertNotIn("source_id", payload_text)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["primary_model"], "claude-opus-5-6")
        self.assertFalse((self.root / "meta/audit.json").exists())

        # Blind rubber-stamp verifier reply fails canary gate and preserves verify_state.json for retry.
        blind_reply = pack_dir / "blind_reply.json"
        blind_reply.write_text(
            json.dumps({
                "pack_id": state["pack_id"],
                "results": [{"id": k, "status": "ok", "severity": "none"} for k in state["alias_to_real"]],
            }),
            encoding="utf-8",
        )
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_blind = paper_ja.main([
                "audit", str(self.root), "--apply-verify", str(blind_reply),
                "--verifier-llm", "gemini", "--verifier-model", "gemini-4-neon-high", "--stamp",
            ])
        self.assertEqual(rc_blind, 1)
        self.assertTrue(state_path.is_file())
        self.assertFalse((self.root / "meta/audit.json").exists())

        # Lightweight or vendor-mismatched verifier model is rejected on --apply-verify.
        for bad_vllm, bad_vmod in (("codex", "gpt-6-luna"), ("codex", "claude-opus-5-6"), ("gemini", "unknown")):
            with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                    mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
                with self.assertRaises(SystemExit) as ctx_bad:
                    paper_ja.main([
                        "audit", str(self.root), "--apply-verify", str(blind_reply),
                        "--verifier-llm", bad_vllm, "--verifier-model", bad_vmod, "--stamp",
                    ])
            self.assertEqual(ctx_bad.exception.code, 2, (bad_vllm, bad_vmod))

        def build_pack_reply(p_text: str, p_id: str) -> str:
            parsed_mock = ap.parse_results(mock_llm()(ap.VERIFY_PROMPT, p_text)["text"])
            return json.dumps({"pack_id": p_id, "results": list(parsed_mock.values())}, ensure_ascii=False)

        # R1: Wrong pack_id (replaying an old reply) is rejected.
        wrong_pack_reply = pack_dir / "wrong_pack.json"
        wrong_pack_reply.write_text(build_pack_reply(payload_text, "000000dead00"), encoding="utf-8")
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_wrong_pack = paper_ja.main([
                "audit", str(self.root), "--apply-verify", str(wrong_pack_reply),
                "--verifier-llm", "gemini", "--verifier-model", "gemini-4-neon-high", "--stamp",
            ])
        self.assertEqual(rc_wrong_pack, 1)

        # File modification after --emit-verify invalidates verify_state.json hashes.
        orig_ja = self.ja.read_text(encoding="utf-8")
        self.ja.write_text(orig_ja.replace("定数", "一定"), encoding="utf-8")
        good_reply = pack_dir / "good_reply.json"
        good_reply.write_text(build_pack_reply(payload_text, state["pack_id"]), encoding="utf-8")
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_stale = paper_ja.main([
                "audit", str(self.root), "--apply-verify", str(good_reply),
                "--verifier-llm", "gemini", "--verifier-model", "gemini-4-neon-high", "--stamp",
            ])
        self.assertEqual(rc_stale, 1)
        self.ja.write_text(orig_ja, encoding="utf-8")

        # R4: Passing --apply-verify WITHOUT --stamp preserves verify_state.json so --stamp can be run next.
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_nostamp = paper_ja.main([
                "audit", str(self.root), "--apply-verify", str(good_reply),
                "--verifier-llm", "gemini", "--verifier-model", "gemini-4-neon-high",
            ])
        self.assertEqual(rc_nostamp, 0)
        self.assertTrue(state_path.is_file())
        self.assertFalse((self.root / "meta/audit.json").exists())

        # Valid cross-vendor reply WITH --stamp writes high stamp (recording external_verifier) and cleans up pack.
        with mock.patch("sys.stderr"), mock.patch("sys.stdout"), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_paper.configure_utf8_stdio"):
            rc_ok = paper_ja.main([
                "audit", str(self.root), "--apply-verify", str(good_reply),
                "--verifier-llm", "gemini", "--verifier-model", "gemini-4-neon-high", "--stamp",
            ])
        self.assertEqual(rc_ok, 0)
        self.assertFalse(payload_path.is_file())
        self.assertFalse(state_path.is_file())
        stamp_data = json.loads((self.root / "meta/audit.json").read_text(encoding="utf-8"))
        self.assertEqual(stamp_data["trust_level"], "high")
        self.assertTrue(stamp_data["external_verifier"])
        self.assertEqual(stamp_data["reviewer"], "claude:claude-opus-5-6 + gemini:gemini-4-neon-high")
        self.assertEqual(ap.load_paper_document(self.root).reader_trust, "high")

        # R5: parse_results rejects contradictory ok+critical and keeps the worse duplicate entry.
        parsed_r5 = ap.parse_results(json.dumps({"results": [
            {"id": "u001", "status": "ok", "severity": "critical", "issue": "contradiction"},
            {"id": "u002", "status": "mismatch", "severity": "critical", "issue": "real bug"},
            {"id": "u002", "status": "ok", "severity": "none", "issue": ""},
            {"id": "u003", "status": "ok", "severity": "minor", "issue": "nuance"},
        ]}))
        self.assertNotIn("u001", parsed_r5)
        self.assertEqual((parsed_r5["u002"]["status"], parsed_r5["u002"]["severity"]), ("mismatch", "critical"))
        self.assertEqual((parsed_r5["u003"]["status"], parsed_r5["u003"]["severity"]), ("ok", "minor"))

        # R3: Prior residual_blocking IDs are carried into the next --emit-verify selection.
        (pack_dir / "audit_report_v2.json").write_text(json.dumps({
            "passed": False,
            "verification": {"residual_blocking": [{"id": "01-intro:4", "severity": "major", "issue": "fix me"}]},
        }), encoding="utf-8")
        self.assertIn("01-intro:4", ap._prior_unverified_ids(self.root))


if __name__ == "__main__":
    unittest.main()
