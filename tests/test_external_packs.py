"""Unit tests for external delegated packs in audit_paper (--emit-primary/--apply-primary)
and audit_math (--emit-pack/--apply-pack/--reuse-cache-model).
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import pymupdf as fitz

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import audit_math  # noqa: E402
import audit_paper  # noqa: E402
import paper_ir  # noqa: E402


def _make_pdf(path: Path, pages: list[str]) -> None:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((72, 72), text, fontsize=11)
    doc.save(path)
    doc.close()


def _make_prose_paper(root: Path) -> Path:
    pdir = root / "paper"
    for sub in ("sections", "ja/parts", "rebuild/tables", "rebuild/tables-ja", "meta", "figures"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    pdf = root / "source.pdf"
    _make_pdf(pdf, [
        "We study ride-pooling pricing if passenger demand increases significantly during peak hours in urban networks.\n"
        "Consider the parameter a and the threshold b in equation (1) below.\n"
        "x_i + y_j = z_1 (1)\n"
        "Under this regime, the optimal discount does not reverse the ordering of solo and pooled services.\n"
        "a_1 <= b_2 (2)\n"
    ])
    (pdir / "SOURCE.txt").write_text(str(pdf) + "\n", encoding="utf-8")
    (pdir / "meta/page_map.json").write_text(
        json.dumps({"hub": {"title": "テスト論文", "citation": "Author (2025)"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (pdir / "meta/structure.json").write_text(json.dumps({"version": 2, "paragraphs": {}}), encoding="utf-8")
    (pdir / "rebuild/equations.json").write_text(
        json.dumps({"equations": {"1": "x_i + y_j = z_1", "2": "a_1 \\le b_2"}}), encoding="utf-8"
    )
    (pdir / "rebuild/inline-math.json").write_text(
        json.dumps({"inline": {"im001": "\\alpha_i", "im002": "\\beta_j"}}), encoding="utf-8"
    )
    (pdir / "rebuild/glossary.json").write_text(json.dumps({"terms": []}), encoding="utf-8")
    en_paras = [
        "We study ride-pooling pricing if passenger demand increases significantly during peak hours in urban networks.",
        "The equilibrium fare increases with operating cost while driver supply expands across all service zones.",
        "When the vehicle arrives early, the waiting duration remains short and the schedule delay is bounded.",
        "The platform selects prices to maximize social welfare and ensure that every feasible trip is served.",
        "Consider the parameter ⟦IM:im001⟧ and the threshold ⟦IM:im002⟧ in equation (1) below.",
        "⟦EQ:1⟧",
        "Under this regime, the optimal discount does not reverse the ordering of solo and pooled services.",
        "⟦EQ:2⟧",
    ]
    ja_paras = [
        "本研究では，都市ネットワークのピーク時に旅客需要が大幅に増加する場合，相乗り価格設定を分析する．",
        "均衡運賃は運行費用の増加に伴って増加し，運転手供給は全サービス地域で拡大する．",
        "車両が早着するとき，待ち時間は短く保たれ，スケジュール遅延は有界となる．",
        "プラットフォームは社会的厚生を最大化し，実行可能なすべてのトリップが提供されるよう価格を選択する．",
        "以下の式(1)におけるパラメータ⟦IM:im001⟧と閾値⟦IM:im002⟧を考える．",
        "⟦EQ:1⟧",
        "この体制のもとで，最適割引は単独乗車と相乗りサービスの順序を逆転させることはない．",
        "⟦EQ:2⟧",
    ]
    (pdir / "sections/01-intro.txt").write_text("\n\n".join(en_paras) + "\n", encoding="utf-8")
    (pdir / "ja/parts/01-intro.ja.txt").write_text("\n\n".join(ja_paras) + "\n", encoding="utf-8")
    (pdir / "ja/parts/01-intro.ja.txt.meta.json").write_text(
        json.dumps({"version": 2, "backend": "plamo", "model": "plamo-3.0-translate", "result": "ok"}),
        encoding="utf-8",
    )
    return pdir


class ExternalPrimaryPackTests(unittest.TestCase):
    def test_emit_apply_primary_then_verify_and_stamp_high(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            # Mark math_audit valid so high trust can be verified in paper_ir
            audit_math._write_stamp(pdir, {"mode": "vision", "model": "claude-opus-5-5", "passed": True,
                                           "math_canary_recall": 1.0, "applied": 0, "unresolved": 0, "unlocated": []})

            info = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
            self.assertEqual(len(info["shards"]), 2)
            self.assertGreater(info["planted_canaries"], 0)
            state = json.loads(Path(info["primary_state"]).read_text(encoding="utf-8"))
            canary_ids = {m["id"] for m in state["manifest"]}

            # Ensure no shard contains both a canary and its source
            for sh in state["shards"]:
                reals = set(sh["alias_to_real"].values())
                for m in state["manifest"]:
                    self.assertFalse(m["id"] in reals and m["source_id"] in reals)

            # Build simulated primary replies detecting all canaries and patching one real item
            reply_dir = Path(tmp) / "primary_replies"
            reply_dir.mkdir()
            for sh in state["shards"]:
                rows = []
                for alias, real_id in sh["alias_to_real"].items():
                    if real_id in canary_ids:
                        rows.append({"id": alias, "status": "mismatch", "severity": "critical",
                                     "issue": "canary detected", "patches": []})
                    elif real_id == "01-intro:2":
                        rows.append({"id": alias, "status": "mismatch", "severity": "major",
                                     "issue": "terminology", "patches": [{"old": "運行費用の増加に伴って", "new": "運行費用の上昇に伴って"}]})
                    else:
                        rows.append({"id": alias, "status": "ok", "severity": "none", "issue": "", "patches": []})
                (reply_dir / f"reply_{sh['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "shard": sh["index"], "results": rows}, ensure_ascii=False),
                    encoding="utf-8",
                )

            report, vpack = audit_paper.apply_primary_replies(
                pdir, reply_dir, primary_llm="claude", primary_model="claude-opus-5-5", emit_verify=True
            )
            self.assertTrue(report["passed"])
            self.assertEqual(report["metrics"]["applied_patches"], 1)
            self.assertIsNotNone(vpack)
            self.assertIn("運行費用の上昇に伴って", (pdir / "ja/parts/01-intro.ja.txt").read_text(encoding="utf-8"))
            self.assertFalse(Path(info["primary_state"]).exists())

            # Simulate cross-vendor Gemini verifier reply
            vstate = json.loads(Path(vpack["verify_state"]).read_text(encoding="utf-8"))
            vcanary_ids = {m["id"] for m in vstate["manifest"]}
            vrows = []
            for alias, real_id in vstate["alias_to_real"].items():
                if real_id in vcanary_ids:
                    vrows.append({"id": alias, "status": "mismatch", "severity": "critical", "issue": "canary"})
                else:
                    vrows.append({"id": alias, "status": "ok", "severity": "none", "issue": ""})
            vreply = Path(tmp) / "verify_reply.json"
            vreply.write_text(json.dumps({"pack_id": vstate["pack_id"], "results": vrows}), encoding="utf-8")

            vrep = audit_paper.apply_verification_reply(
                pdir, vreply, verifier_llm="gemini", verifier_model="gemini-4-neon-high", mode="cross", stamp=True
            )
            self.assertTrue(vrep["passed"])
            self.assertEqual(vrep["stamp"]["trust_level"], "high")
            stamp = json.loads((pdir / "meta/audit.json").read_text(encoding="utf-8"))
            self.assertTrue(stamp["external_primary"] and stamp["external_verifier"])
            self.assertEqual(audit_paper._prior_unverified_ids(pdir), [])
            doc = paper_ir.load_paper_document(pdir)
            self.assertEqual(doc.reader_trust, "high")

    def test_apply_primary_rejects_lightweight_tamper_and_wrong_pack_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            info = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
            state = json.loads(Path(info["primary_state"]).read_text(encoding="utf-8"))
            reply_dir = Path(tmp) / "replies"
            reply_dir.mkdir()
            for sh in state["shards"]:
                (reply_dir / f"reply_{sh['index']:02d}.json").write_text(
                    json.dumps({"pack_id": "deadbeef0000", "shard": sh["index"], "results": []}),
                    encoding="utf-8",
                )
            with self.assertRaises(ValueError):
                audit_paper.apply_primary_replies(pdir, reply_dir, primary_llm="claude", primary_model="claude-haiku-5-5")
            with self.assertRaises(RuntimeError):
                audit_paper.apply_primary_replies(pdir, reply_dir, primary_llm="claude", primary_model="claude-opus-5-5")

            # Tamper file hash after emit
            ja_p = pdir / "ja/parts/01-intro.ja.txt"
            ja_p.write_text(ja_p.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                audit_paper.apply_primary_replies(pdir, reply_dir, primary_llm="claude", primary_model="claude-opus-5-5")

    def test_emit_primary_twice_preserves_carry_ids_and_rejects_missing_shard_or_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            # Seed unfinished verify_state with a changed_id, then call emit_primary_pack twice.
            info1 = audit_paper.emit_primary_pack(pdir, shards=2, seed=42, carry_ids=["01-intro:2"])
            st1 = json.loads(Path(info1["primary_state"]).read_text(encoding="utf-8"))
            self.assertEqual(st1["carry_ids"], ["01-intro:2"])

            carry2 = audit_paper._prior_unverified_ids(pdir)
            self.assertEqual(carry2, ["01-intro:2"])
            info2 = audit_paper.emit_primary_pack(pdir, shards=2, seed=42, carry_ids=carry2)
            st2 = json.loads(Path(info2["primary_state"]).read_text(encoding="utf-8"))
            self.assertEqual(st2["carry_ids"], ["01-intro:2"])

            # Shard aliases must be shard-scoped (`s01_u001`, `s02_u001`) and missing `shard` must be rejected.
            self.assertTrue(all(a.startswith("s01_") for a in st2["shards"][0]["alias_to_real"]))
            self.assertTrue(all(a.startswith("s02_") for a in st2["shards"][1]["alias_to_real"]))
            rdir = Path(tmp) / "no_shard"
            rdir.mkdir()
            for sh in st2["shards"]:
                (rdir / f"reply_{sh['index']:02d}.json").write_text(
                    json.dumps({"pack_id": st2["pack_id"], "results": []}),
                    encoding="utf-8",
                )
            with self.assertRaises(RuntimeError):
                audit_paper.apply_primary_replies(pdir, rdir, primary_llm="claude", primary_model="claude-opus-5-5")

            # Failed canary must invalidate primary_state.json so the same pack_id cannot be replayed.
            for sh in st2["shards"]:
                rows = [{"id": a, "status": "ok", "severity": "none", "issue": "", "patches": []}
                        for a in sh["alias_to_real"]]
                (rdir / f"reply_{sh['index']:02d}.json").write_text(
                    json.dumps({"pack_id": st2["pack_id"], "shard": sh["index"], "results": rows}),
                    encoding="utf-8",
                )
            rep, vpack = audit_paper.apply_primary_replies(
                pdir, rdir, primary_llm="claude", primary_model="claude-opus-5-5", emit_verify=True
            )
            self.assertFalse(rep["passed"])
            self.assertIsNone(vpack)
            self.assertFalse(Path(info2["primary_state"]).exists())
            # carry_ids still survives in audit_report_v2.json for the next emit.
            self.assertEqual(audit_paper._prior_unverified_ids(pdir), ["01-intro:2"])

    def test_apply_primary_without_emit_verify_preserves_carry_ids_for_next_emit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            info = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
            state = json.loads(Path(info["primary_state"]).read_text(encoding="utf-8"))
            canary_ids = {m["id"] for m in state["manifest"]}
            rdir = Path(tmp) / "replies"
            rdir.mkdir()
            for sh in state["shards"]:
                rows = []
                for alias, real_id in sh["alias_to_real"].items():
                    if real_id in canary_ids:
                        rows.append({"id": alias, "status": "mismatch", "severity": "critical", "issue": "c", "patches": []})
                    elif real_id == "01-intro:2":
                        rows.append({"id": alias, "status": "mismatch", "severity": "major", "issue": "t",
                                     "patches": [{"old": "運行費用の増加に伴って", "new": "運行費用の上昇に伴って"}]})
                    else:
                        rows.append({"id": alias, "status": "ok", "severity": "none", "issue": "", "patches": []})
                (rdir / f"reply_{sh['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "shard": sh["index"], "results": rows}, ensure_ascii=False),
                    encoding="utf-8",
                )
            # Call apply_primary_replies WITHOUT emit_verify=True: passed=True but verification.ran=False.
            rep, vpack = audit_paper.apply_primary_replies(
                pdir, rdir, primary_llm="claude", primary_model="claude-opus-5-5", emit_verify=False
            )
            self.assertTrue(rep["passed"])
            self.assertIsNone(vpack)
            self.assertIn("01-intro:2", audit_paper._prior_unverified_ids(pdir))

    def _primary_rows(self, state: dict, *, patch: bool = True, unresolved: bool = False) -> dict[int, list[dict]]:
        canary_ids = {m["id"] for m in state["manifest"]}
        out: dict[int, list[dict]] = {}
        for sh in state["shards"]:
            rows = out.setdefault(sh["index"], [])
            for alias, real_id in sh["alias_to_real"].items():
                row = {"id": alias, "status": "ok", "severity": "none", "issue": "", "patches": []}
                if real_id in canary_ids:
                    row.update(status="mismatch", severity="critical", issue="canary")
                elif real_id == "01-intro:2" and (patch or unresolved):
                    row.update(status="mismatch", severity="major", issue="t")
                    if patch:
                        row["patches"] = [{"old": "運行費用の増加に伴って", "new": "運行費用の上昇に伴って"}]
                rows.append(row)
        return out

    def _apply_primary(self, pdir: Path, rdir: Path, **kw) -> dict:
        info = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
        state = json.loads(Path(info["primary_state"]).read_text(encoding="utf-8"))
        rdir.mkdir(exist_ok=True)
        for idx, rows in self._primary_rows(state, **kw).items():
            (rdir / f"reply_{idx:02d}.json").write_text(
                json.dumps({"pack_id": state["pack_id"], "shard": idx, "results": rows}, ensure_ascii=False),
                encoding="utf-8")
        rep, _ = audit_paper.apply_primary_replies(
            pdir, rdir, primary_llm="claude", primary_model="claude-opus-5-5")
        return rep

    def test_direct_cross_audit_verifies_paragraphs_carried_from_external_primary(self) -> None:
        target = "01-intro:2"
        for verifier_llm, verifier_model, resolved, cleared in (
            ("gemini", "gemini-4-neon-high", None, True),
            ("gemini", "gemini-4-neon-high", "gemini-3.8-flash", False),  # silently served by a lightweight model
            ("gemini", None, None, False),  # concrete model never identified
            ("claude", "claude-sonnet-5-6", None, False),
        ):
            with self.subTest(verifier=verifier_model, resolved=resolved), tempfile.TemporaryDirectory() as tmp:
                pdir = _make_prose_paper(Path(tmp))
                self.assertTrue(self._apply_primary(pdir, Path(tmp) / "r")["passed"])
                self.assertIn(target, audit_paper._prior_unverified_ids(pdir))
                primary = {"results": {}, "missing": [], "shards": []}
                seen: list[list[str]] = []

                def fake_groups(groups, llm, glossary=None, max_workers=4):
                    res = {it["id"]: {"id": it["id"], "status": "ok", "severity": "none", "issue": "", "patches": []}
                           for g in groups for it in g}
                    return {**primary, "results": res}

                def fake_cross(items, results, changed_ids, llm, glossary=None, seed=42, priority_ids=None):
                    seen.append(list(changed_ids))
                    return {"ran": True, "checked_ids": list(changed_ids), "residual_blocking": [], "missing": [],
                            "calls": [{"resolved_model": resolved}] if resolved else [], "canary": {"canary_recall": 1.0, "planted": 1, "detail": []},
                            "canary_recall": 1.0}

                perfect = {"canary_recall": 1.0, "planted": 1, "detail": []}
                with mock.patch.object(audit_paper, "_run_shard_groups", fake_groups), \
                        mock.patch.object(audit_paper, "run_cross_verification", fake_cross), \
                        mock.patch.object(audit_paper, "score_canaries", lambda *a: perfect):
                    rep = audit_paper.audit_paper(
                        pdir, lambda s, u: "", lambda s, u: "",
                        identities={"llm": "claude", "model": "claude-opus-5-5",
                                    "verifier_llm": verifier_llm, "verifier_model": verifier_model,
                                    "require_resolved_models": True})
                self.assertTrue(rep["passed"])
                self.assertIn(target, seen[0])
                self.assertEqual(target not in audit_paper._prior_unverified_ids(pdir), cleared)

    def test_failed_verify_pack_emission_still_invalidates_primary_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            with mock.patch.object(audit_paper, "emit_verification_pack", side_effect=RuntimeError("no items")):
                info = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
                state = json.loads(Path(info["primary_state"]).read_text(encoding="utf-8"))
                rdir = Path(tmp) / "r"
                rdir.mkdir()
                for idx, rows in self._primary_rows(state).items():
                    (rdir / f"reply_{idx:02d}.json").write_text(
                        json.dumps({"pack_id": state["pack_id"], "shard": idx, "results": rows}, ensure_ascii=False),
                        encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    audit_paper.apply_primary_replies(
                        pdir, rdir, primary_llm="claude", primary_model="claude-opus-5-5", emit_verify=True)
            self.assertFalse(Path(info["primary_state"]).exists())
            # Omitting carry_ids must pick up the edited paragraph from the report.
            again = audit_paper.emit_primary_pack(pdir, shards=2, seed=42)
            self.assertIn("01-intro:2", json.loads(Path(again["primary_state"]).read_text(encoding="utf-8"))["carry_ids"])

    def test_direct_audit_without_verifier_keeps_carried_paragraphs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            self._apply_primary(pdir, Path(tmp) / "r")
            audit_paper.audit_paper(pdir, lambda s, u: '{"results":[]}', None)
            self.assertIn("01-intro:2", audit_paper._prior_unverified_ids(pdir))

    def test_reports_do_not_share_mutable_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            first = audit_paper.audit_paper(pdir, lambda s, u: '{"results":[]}', None)["verification"]
            for key in ("calls", "missing", "residual_blocking"):
                first[key].append("leaked")
            first["canary"]["detail"].append("leaked")
            second = audit_paper.audit_paper(pdir, lambda s, u: '{"results":[]}', None)["verification"]
            self.assertNotIn("leaked", json.dumps(second))

    def test_unresolved_primary_pack_cannot_be_resubmitted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            rep = self._apply_primary(pdir, Path(tmp) / "r", patch=False, unresolved=True)
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["metrics"]["canary_recall"], 1.0)
            with self.assertRaises(FileNotFoundError):
                audit_paper.apply_primary_replies(
                    pdir, Path(tmp) / "r", primary_llm="claude", primary_model="claude-opus-5-5")



class ExternalMathPackTests(unittest.TestCase):
    def test_emit_apply_math_pack_with_cache_reuse_and_confirm_erratum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)

            # Seed cache with claude-opus-5-6 OK for EQ:2 and IM:im002
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            cache = {}
            for it in col["items"]:
                if it["ref"] in ("2", "im002"):
                    ck = audit_math._cache_key(pdf_sha, "claude-opus-5-6", it)
                    cache[ck] = {"printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""}
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            # Lightweight reuse-cache-model must fail
            with self.assertRaises(ValueError):
                audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=["claude-haiku-5-5"])

            audit_math._write_stamp(pdir, {"mode": "vision", "model": "claude-opus-5-6", "passed": True})
            self.assertTrue(paper_ir.math_stamp_valid(pdir))
            pack = audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=["claude-opus-5-6"])
            self.assertTrue(pack["pack_emitted"])
            self.assertEqual(pack["cached_hits"], 2)
            self.assertEqual(pack["pending_items"], 2)

            state = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            canary_ids = {c["id"] for c in state["canaries"]}
            item_by_id = {it["id"]: it for it in state["items"]}

            # Round 1: detect all canaries, flag EQ:1 as mismatch -> triggers confirm round
            rdir = Path(pack["pack_dir"])
            for bm in state["batches"]:
                rows = []
                for iid in bm["item_ids"]:
                    if iid in canary_ids:
                        rows.append({"id": iid, "printed_latex": "x", "diff_note": "canary",
                                     "status": "mismatch", "fixed_latex": "x"})
                    elif iid in item_by_id and item_by_id[iid]["ref"] == "1":
                        rows.append({"id": iid, "printed_latex": "x_i + y_j = z_2", "diff_note": "z_1 vs z_2",
                                     "status": "mismatch", "fixed_latex": "x_i + y_j = z_2"})
                    else:
                        tex = item_by_id[iid]["latex"] if iid in item_by_id else "x"
                        rows.append({"id": iid, "printed_latex": tex, "diff_note": "", "status": "ok", "fixed_latex": ""})
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "batch": bm["index"], "results": rows}),
                    encoding="utf-8",
                )

            r1 = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertTrue(r1.get("needs_next_round"))
            self.assertEqual(r1.get("round"), "confirm")
            self.assertFalse(paper_ir.math_stamp_valid(pdir))  # older pass must not survive an open round

            # Round 2 (confirm): return source_erratum_suspect -> should confirm printed-form replacement and record erratum
            state2 = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            for bm in state2["batches"]:
                rows = [{"id": iid, "printed_latex": "x_i + y_j = z_2",
                         "diff_note": "matches print, print has typo",
                         "status": "source_erratum_suspect", "fixed_latex": ""} for iid in bm["item_ids"]]
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state2["pack_id"], "batch": bm["index"], "results": rows}),
                    encoding="utf-8",
                )
            r2 = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertTrue(r2["passed"])
            self.assertEqual(len(r2["applied"]), 1)
            self.assertEqual(len(r2["source_erratum_suspects"]), 1)
            eq_after = json.loads((pdir / "rebuild/equations.json").read_text(encoding="utf-8"))
            self.assertEqual(eq_after["equations"]["1"], "x_i + y_j = z_2")
            self.assertTrue(paper_ir.math_stamp_valid(pdir))
            self.assertFalse(Path(pack["pack_state"]).exists())

            # Verify paper_ir rejects lightweight model in cache_models
            ma_p = pdir / "meta/math_audit.json"
            ma = json.loads(ma_p.read_text(encoding="utf-8"))
            ma["cache_models"] = ["claude-opus-5-5", "claude-haiku-5-5"]
            ma_p.write_text(json.dumps(ma), encoding="utf-8")
            self.assertFalse(paper_ir.math_stamp_valid(pdir))

    def test_low_canary_recall_blocks_writes_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            pack = audit_math.emit_math_pack(pdir, model="claude-opus-5-5")
            state = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            rdir = Path(pack["pack_dir"])
            for bm in state["batches"]:
                rows = [{"id": iid, "printed_latex": "x", "diff_note": "", "status": "ok", "fixed_latex": ""}
                        for iid in bm["item_ids"]]
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "batch": bm["index"], "results": rows}),
                    encoding="utf-8",
                )
            res = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertFalse(res["passed"])
            self.assertEqual(res["math_canary_recall"], 0.0)
            self.assertFalse((pdir / "_scratch/math-audit/cache.json").exists())
            # Pack state must be invalidated on failed canary so it cannot be replayed.
            self.assertFalse(Path(pack["pack_state"]).exists())

    def test_math_pack_retry_preserves_canary_separation_and_blocks_out_of_batch_ids_and_empty_sweep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            pack = audit_math.emit_math_pack(pdir, model="claude-opus-5-5")
            state = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            rdir = Path(pack["pack_dir"])
            self.assertGreaterEqual(len(state["batches"]), 2)

            # Out-of-batch id injection must be rejected.
            bm0, bm1 = state["batches"][0], state["batches"][1]
            (rdir / f"reply_{bm0['index']:02d}.json").write_text(
                json.dumps({"pack_id": state["pack_id"], "batch": bm0["index"],
                            "results": [{"id": bm1["item_ids"][0], "printed_latex": "x", "diff_note": "", "status": "ok", "fixed_latex": ""}]}),
                encoding="utf-8",
            )
            (rdir / f"reply_{bm1['index']:02d}.json").write_text(
                json.dumps({"pack_id": state["pack_id"], "batch": bm1["index"], "results": []}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())

            # Missing batch field must be rejected.
            (rdir / f"reply_{bm0['index']:02d}.json").write_text(
                json.dumps({"pack_id": state["pack_id"], "results": []}),
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())

            # Unreadable items across formula batch + canary batch must stay separated in retry_neighbors (exit code 10).
            for bm in state["batches"]:
                rows = [{"id": iid, "printed_latex": "", "diff_note": "unreadable", "status": "unreadable", "fixed_latex": ""}
                        for iid in bm["item_ids"]]
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "batch": bm["index"], "results": rows}),
                    encoding="utf-8",
                )
            rc = audit_math.main([str(pdir), "--model", "claude-opus-5-5", "--apply-pack", str(rdir)])
            self.assertEqual(rc, 10)
            st_retry = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            self.assertEqual(st_retry["round"], "retry_neighbors")
            self.assertEqual(len(st_retry["batches"]), len(state["batches"]))
            canary_ids = {c["id"] for c in st_retry["canaries"]}
            real_ids = {it["id"] for it in st_retry["items"]}
            # Original batch separation preserved: formula-only batch contains no canaries.
            self.assertFalse(set(st_retry["batches"][0]["item_ids"]) & canary_ids)
            self.assertTrue(set(st_retry["batches"][-1]["item_ids"]) & canary_ids)
            self.assertTrue(real_ids)

    def test_math_pack_cache_reuse_does_not_rekey_and_empty_symbol_sweep_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            cache = {
                audit_math._cache_key(pdf_sha, "claude-opus-5-6", it): {
                    "printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""
                }
                for it in col["items"]
            }
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            # Reusing claude-opus-5-6 cache under claude-opus-5-5 must record cache_models and NOT re-key under 5-5.
            res1 = audit_math.audit_math(pdir, model="claude-opus-5-5", reuse_cache_models=["claude-opus-5-6"])
            self.assertTrue(res1["passed"])
            st1 = json.loads((pdir / "meta/math_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(st1.get("cache_models"), ["claude-opus-5-5", "claude-opus-5-6"])
            # Without --reuse-cache-model, claude-opus-5-5 must NOT get fake cache hits on the 2nd run.
            pack2 = audit_math.emit_math_pack(pdir, model="claude-opus-5-5")
            self.assertTrue(pack2["pack_emitted"])
            self.assertEqual(pack2["cached_hits"], 0)

            # Empty symbol_sweep reply must NOT pass.
            state = json.loads(Path(pack2["pack_state"]).read_text(encoding="utf-8"))
            canary_ids = {c["id"] for c in state["canaries"]}
            item_by_id = {it["id"]: it for it in state["items"]}
            rdir = Path(pack2["pack_dir"])
            # Force a symbol swap on \alpha_i -> \beta_i and leave another \alpha_i item ok? Make im001 swap \alpha -> \gamma
            # Add a second item containing \alpha? Instead, trigger symbol_sweep directly by seeding state in symbol_sweep round.
            for bm in state["batches"]:
                rows = []
                for iid in bm["item_ids"]:
                    if iid in canary_ids:
                        rows.append({"id": iid, "printed_latex": "x", "diff_note": "c", "status": "mismatch", "fixed_latex": "x"})
                    else:
                        tex = item_by_id[iid]["latex"] if iid in item_by_id else "x"
                        rows.append({"id": iid, "printed_latex": tex, "diff_note": "", "status": "ok", "fixed_latex": ""})
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": state["pack_id"], "batch": bm["index"], "results": rows}),
                    encoding="utf-8",
                )
            # Directly set up a symbol_sweep round for im001 and feed empty results: []
            im_item = next(it for it in state["items"] if it["ref"] == "im001")
            state["round"] = "symbol_sweep"
            state["replies"] = {
                **{it["id"]: {"id": it["id"], "printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""}
                   for it in state["items"]},
                **{c["id"]: {"id": c["id"], "printed_latex": "x", "diff_note": "c", "status": "mismatch", "fixed_latex": "x"}
                   for c in state["canaries"]},
            }
            state["batches"] = [{"index": 1, "file": str(rdir / "batch_01.json"), "item_ids": [im_item["id"]]}]
            Path(pack2["pack_state"]).write_text(json.dumps(state), encoding="utf-8")
            (rdir / "reply_01.json").write_text(
                json.dumps({"pack_id": state["pack_id"], "batch": 1, "results": []}),
                encoding="utf-8",
            )
            res_sw = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertFalse(res_sw["passed"])
            self.assertEqual(res_sw["math_canary_recall"], 1.0)
            # Unresolved result with passing canaries: the same pack must not be accepted again.
            self.assertFalse(list(rdir.glob("batch_*.json")))
            with self.assertRaises(FileNotFoundError):
                audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertEqual(len(res_sw["unresolved"]), 1)
            self.assertEqual(res_sw["unresolved"][0]["ref"], "im001")

    def test_symbol_sweep_mismatch_invalidates_reused_other_model_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            # Give EQ:1 and EQ:2 the same swappable symbol \phi so EQ:1 mismatch triggers sweep on EQ:2.
            (pdir / "rebuild/equations.json").write_text(
                json.dumps({"equations": {"1": "\\phi + y = z", "2": "\\phi + b = c"}}),
                encoding="utf-8",
            )
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            # Seed cache: EQ:2, im001, im002 are cached as `ok` under claude-opus-5-6; only EQ:1 is uncached.
            cache = {}
            for it in col["items"]:
                if it["ref"] != "1":
                    ck = audit_math._cache_key(pdf_sha, "claude-opus-5-6", it)
                    cache[ck] = {"printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""}
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            # Run 1 (direct audit_math with reused cache): EQ:1 swaps \phi -> \psi (confirmed),
            # symbol_sweep re-reads EQ:2 and finds mismatch (unconfirmed -> unresolved).
            def fake_vision(model, sys_p, content):
                txt = content[-1]["text"]
                items = json.loads(txt.split("Items:\n", 1)[1])
                out = []
                for it in items:
                    cur = it["current_latex"]
                    flags = it.get("risk_flags") or []
                    if any("wrong symbol" in fl for fl in flags):
                        # Sweep re-read: EQ:2 mismatches with unconfirmed replacement
                        out.append({"id": it["id"], "printed_latex": "\\psi + b = c", "diff_note": "mismatch",
                                    "status": "mismatch", "fixed_latex": "\\psi + b = c"})
                    elif cur == "\\phi + y = z":
                        out.append({"id": it["id"], "printed_latex": "\\psi + y = z", "diff_note": "phi vs psi",
                                    "status": "mismatch", "fixed_latex": "\\psi + y = z"})
                    elif cur == "\\psi + y = z":
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "", "status": "ok", "fixed_latex": ""})
                    elif cur == "\\psi + b = c":
                        out.append({"id": it["id"], "printed_latex": "\\theta + b = c", "diff_note": "disagree",
                                    "status": "mismatch", "fixed_latex": "\\theta + b = c"})
                    else:
                        # Canary items -> flag mismatch
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "canary",
                                    "status": "mismatch", "fixed_latex": cur})
                return json.dumps(out), {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

            r1 = audit_math.audit_math(
                pdir, model="claude-opus-5-5", vision=fake_vision,
                compiler=lambda f, m="": set(), reuse_cache_models=["claude-opus-5-6"],
            )
            self.assertFalse(r1["passed"])
            # EQ:2's stale claude-opus-5-6 cache entry MUST have been evicted!
            cache_after = json.loads(cp.read_text(encoding="utf-8"))
            eq2_item = next(it for it in col["items"] if it["ref"] == "2")
            self.assertNotIn(audit_math._cache_key(pdf_sha, "claude-opus-5-6", eq2_item), cache_after)
            # Re-running with --reuse-cache-model claude-opus-5-6 must still see EQ:2 as uncached (pending).
            pack2 = audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=["claude-opus-5-6"])
            self.assertTrue(pack2["pack_emitted"])
            st2 = json.loads(Path(pack2["pack_state"]).read_text(encoding="utf-8"))
            pending_refs = {it["ref"] for it in st2["items"] if it["id"] not in st2["replies"]}
            self.assertIn("2", pending_refs)

    def test_symbol_sweep_mismatch_evicts_all_lookup_models_caches(self) -> None:
        # Case A (direct): EQ:2 has `ok` under BOTH current model (opus-5-5) and reused model (opus-5-6).
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            (pdir / "rebuild/equations.json").write_text(
                json.dumps({"equations": {"1": "\\phi + y = z", "2": "\\phi + b = c"}}),
                encoding="utf-8",
            )
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            cache = {}
            for it in col["items"]:
                if it["ref"] != "1":
                    for m in ("claude-opus-5-5", "claude-opus-5-6"):
                        cache[audit_math._cache_key(pdf_sha, m, it)] = {
                            "printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""
                        }
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            def fake_vision(model, sys_p, content):
                items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
                out = []
                for it in items:
                    cur = it["current_latex"]
                    flags = it.get("risk_flags") or []
                    if any("wrong symbol" in fl for fl in flags):
                        out.append({"id": it["id"], "printed_latex": "\\psi + b = c", "diff_note": "mismatch",
                                    "status": "mismatch", "fixed_latex": "\\psi + b = c"})
                    elif cur == "\\phi + y = z":
                        out.append({"id": it["id"], "printed_latex": "\\psi + y = z", "diff_note": "phi vs psi",
                                    "status": "mismatch", "fixed_latex": "\\psi + y = z"})
                    elif cur == "\\psi + y = z":
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "", "status": "ok", "fixed_latex": ""})
                    elif cur == "\\psi + b = c":
                        out.append({"id": it["id"], "printed_latex": "\\theta + b = c", "diff_note": "disagree",
                                    "status": "mismatch", "fixed_latex": "\\theta + b = c"})
                    else:
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "canary",
                                    "status": "mismatch", "fixed_latex": cur})
                return json.dumps(out), {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

            r1 = audit_math.audit_math(
                pdir, model="claude-opus-5-5", vision=fake_vision,
                compiler=lambda f, m="": set(), reuse_cache_models=["claude-opus-5-6"],
            )
            self.assertFalse(r1["passed"])
            cache_after = json.loads(cp.read_text(encoding="utf-8"))
            eq2 = next(it for it in col["items"] if it["ref"] == "2")
            for m in ("claude-opus-5-5", "claude-opus-5-6"):
                self.assertNotIn(audit_math._cache_key(pdf_sha, m, eq2), cache_after)
            pack2 = audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=["claude-opus-5-6"])
            self.assertTrue(pack2["pack_emitted"])
            st2 = json.loads(Path(pack2["pack_state"]).read_text(encoding="utf-8"))
            self.assertIn("2", {it["ref"] for it in st2["items"] if it["id"] not in st2["replies"]})

        # Case B (external pack): EQ:2 has `ok` under TWO reused models (opus-5-6 and sonnet-5-6).
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            (pdir / "rebuild/equations.json").write_text(
                json.dumps({"equations": {"1": "\\phi + y = z", "2": "\\phi + b = c"}}),
                encoding="utf-8",
            )
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            cache = {}
            for it in col["items"]:
                if it["ref"] != "1":
                    for m in ("claude-opus-5-6", "claude-sonnet-5-6"):
                        cache[audit_math._cache_key(pdf_sha, m, it)] = {
                            "printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""
                        }
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            reuse = ["claude-opus-5-6", "claude-sonnet-5-6"]
            pack = audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=reuse)
            self.assertTrue(pack["pack_emitted"])
            st = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            rdir = Path(pack["pack_dir"])
            canary_ids = {c["id"] for c in st["canaries"]}
            item_by_id = {it["id"]: it for it in st["items"]}
            # Round 1 (initial): EQ:1 swaps \phi -> \psi, canaries mismatch.
            for bm in st["batches"]:
                rows = []
                for iid in bm["item_ids"]:
                    if iid in canary_ids:
                        rows.append({"id": iid, "printed_latex": "x", "diff_note": "c", "status": "mismatch", "fixed_latex": "x"})
                    elif iid in item_by_id and item_by_id[iid]["ref"] == "1":
                        rows.append({"id": iid, "printed_latex": "\\psi + y = z", "diff_note": "swap",
                                     "status": "mismatch", "fixed_latex": "\\psi + y = z"})
                    else:
                        tex = item_by_id[iid]["latex"] if iid in item_by_id else "x"
                        rows.append({"id": iid, "printed_latex": tex, "diff_note": "",
                                     "status": "ok", "fixed_latex": ""})
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": st["pack_id"], "batch": bm["index"], "results": rows}), encoding="utf-8"
                )
            res_init = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertTrue(res_init.get("needs_next_round"))
            self.assertEqual(res_init.get("round"), "symbol_sweep")

            # Round 2 (symbol_sweep): EQ:2 mismatches -> goes to confirm.
            st_sw = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            for bm in st_sw["batches"]:
                rows = [{"id": iid, "printed_latex": "\\psi + b = c", "diff_note": "swap",
                         "status": "mismatch", "fixed_latex": "\\psi + b = c"} for iid in bm["item_ids"]]
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": st_sw["pack_id"], "batch": bm["index"], "results": rows}), encoding="utf-8"
                )
            res_sw = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertTrue(res_sw.get("needs_next_round"))
            self.assertEqual(res_sw.get("round"), "confirm")

            # Round 3 (confirm): EQ:1 confirms ok, EQ:2 disagrees -> unresolved & both reused caches evicted.
            st_cf = json.loads(Path(pack["pack_state"]).read_text(encoding="utf-8"))
            again_by_id = {a["id"]: a for a in st_cf["again"]}
            for bm in st_cf["batches"]:
                rows = []
                for iid in bm["item_ids"]:
                    if again_by_id[iid]["ref"] == "1":
                        rows.append({"id": iid, "printed_latex": again_by_id[iid]["latex"], "diff_note": "",
                                     "status": "ok", "fixed_latex": ""})
                    else:
                        rows.append({"id": iid, "printed_latex": "\\theta + b = c", "diff_note": "disagree",
                                     "status": "mismatch", "fixed_latex": "\\theta + b = c"})
                (rdir / f"reply_{bm['index']:02d}.json").write_text(
                    json.dumps({"pack_id": st_cf["pack_id"], "batch": bm["index"], "results": rows}), encoding="utf-8"
                )
            res_cf = audit_math.apply_math_pack(pdir, rdir, model="claude-opus-5-5", compiler=lambda f, m="": set())
            self.assertFalse(res_cf["passed"])
            cache_after = json.loads(cp.read_text(encoding="utf-8"))
            eq2 = next(it for it in col["items"] if it["ref"] == "2")
            for m in ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"):
                self.assertNotIn(audit_math._cache_key(pdf_sha, m, eq2), cache_after)
            pack_next = audit_math.emit_math_pack(pdir, model="claude-opus-5-5", reuse_cache_models=reuse)
            self.assertTrue(pack_next["pack_emitted"])
            st_next = json.loads(Path(pack_next["pack_state"]).read_text(encoding="utf-8"))
            self.assertIn("2", {it["ref"] for it in st_next["items"] if it["id"] not in st_next["replies"]})

    def test_direct_symbol_sweep_call_failure_becomes_unresolved_and_does_not_rekey(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _make_prose_paper(Path(tmp))
            (pdir / "rebuild/equations.json").write_text(
                json.dumps({"equations": {"1": "\\phi + y = z", "2": "\\phi + b = c"}}),
                encoding="utf-8",
            )
            pdf = Path((pdir / "SOURCE.txt").read_text(encoding="utf-8").strip())
            pdf_sha = audit_math.sha256_file(pdf)
            with fitz.open(pdf) as doc:
                col = audit_math.collect_items(pdir, doc)
            cache = {
                audit_math._cache_key(pdf_sha, "claude-opus-5-6", it): {
                    "printed_latex": it["latex"], "diff_note": "", "status": "ok", "fixed_latex": ""
                }
                for it in col["items"] if it["ref"] != "1"
            }
            cp = pdir / "_scratch/math-audit/cache.json"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(cache), encoding="utf-8")

            def fake_vision(model, sys_p, content):
                items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
                if any(any("wrong symbol" in fl for fl in (it.get("risk_flags") or [])) for it in items):
                    raise RuntimeError("simulated symbol_sweep timeout")
                out = []
                for it in items:
                    cur = it["current_latex"]
                    if cur == "\\phi + y = z":
                        out.append({"id": it["id"], "printed_latex": "\\psi + y = z", "diff_note": "phi vs psi",
                                    "status": "mismatch", "fixed_latex": "\\psi + y = z"})
                    elif cur == "\\psi + y = z":
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "", "status": "ok", "fixed_latex": ""})
                    else:
                        out.append({"id": it["id"], "printed_latex": cur, "diff_note": "canary",
                                    "status": "mismatch", "fixed_latex": cur})
                return json.dumps(out), {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0}

            res = audit_math.audit_math(
                pdir, model="claude-opus-5-5", vision=fake_vision,
                compiler=lambda f, m="": set(), reuse_cache_models=["claude-opus-5-6"],
            )
            self.assertFalse(res["passed"])
            self.assertTrue(res["call_errors"])
            self.assertIn("2", {u["ref"] for u in res["unresolved"]})
            self.assertFalse(paper_ir.math_stamp_valid(pdir))
            cache_after = json.loads(cp.read_text(encoding="utf-8"))
            eq2 = next(it for it in col["items"] if it["ref"] == "2")
            self.assertNotIn(audit_math._cache_key(pdf_sha, "claude-opus-5-5", eq2), cache_after)
            self.assertNotIn(audit_math._cache_key(pdf_sha, "claude-opus-5-6", eq2), cache_after)


if __name__ == "__main__":
    unittest.main()
