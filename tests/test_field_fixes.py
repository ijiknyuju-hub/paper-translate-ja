#!/usr/bin/env python3
"""Regression tests for the six defects found by the Mac and Windows end-to-end runs."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import audit_paper
import common
import doctor
import llm_client
import paper_ir
import paper_ja
import platform_config
import render_latex
import render_obsidian
import verify_v2
from test_audit_math import make_paper

BOM = "\ufeff"


def proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class BomTest(_Tmp):
    def test_hash_ignores_bom(self):
        self.assertEqual(common.sha256_text(BOM + "a\r\nb"), common.sha256_text("a\nb"))
        plain, bom = self.root / "a.md", self.root / "b.md"
        plain.write_bytes(b"## x\n")
        bom.write_bytes(b"\xef\xbb\xbf## x\r\n")
        self.assertEqual(common.sha256_file(plain), common.sha256_file(bom))
        self.assertEqual(common.sha256_file(plain), common.sha256_bytes(b"## x\n"))

    def test_bom_files_load_like_plain_ones(self):
        make_paper(self.root)
        before_doc = paper_ir.load_paper_document(self.root)
        before_items = audit_paper.collect_audit_items(self.root)
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix in (".json", ".txt", ".tsv", ".md"):
                path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
        after_doc = paper_ir.load_paper_document(self.root)
        self.assertEqual([(b.kind, b.text) for b in after_doc.body_blocks],
                         [(b.kind, b.text) for b in before_doc.body_blocks])
        self.assertEqual(audit_paper.collect_audit_items(self.root), before_items)
        tsv = self.root / "t.tsv"
        tsv.write_text(BOM + "a\tb\n", encoding="utf-8")
        self.assertEqual(audit_paper.read_tsv(tsv), [["a", "b"]])


class AgyTest(unittest.TestCase):
    def call(self, result, prompt="x" * 300000):
        with mock.patch("llm_client.run_utf8", return_value=result) as run, mock.patch("sys.platform", "darwin"):
            return llm_client._agy(prompt, "m", 5), run

    def test_stream_json_protocol(self):
        event = {"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 3}}}
        (text, usage), run = self.call(proc(out=json.dumps(event) + "\n"))
        self.assertEqual((text, usage), ("ok", {"input_tokens": 3}))
        sent = json.loads(run.call_args.kwargs["stdin"])
        self.assertEqual((sent["event"], sent["message"]["role"]), ("user", "user"))
        self.assertNotIn("type", sent)

    def test_long_posix_prompt_stays_on_argv(self):
        _, run = self.call(proc(out=json.dumps({"status": "SUCCESS", "response": "ok"})), prompt="x" * 30000)
        self.assertIn("json", run.call_args.args[0])
        self.assertIsNone(run.call_args.kwargs["stdin"])

    def test_auth_errors_are_explained(self):
        for result in (proc(1, err="Error: authentication failed"), proc(1, out="Please sign in", err="noise"),
                       proc(out=json.dumps({"event": "result",
                                            "result": {"status": "ERROR", "error": "authentication failed"}}))):
            with self.assertRaisesRegex(RuntimeError, "agy CLI is not logged in"):
                self.call(result)


class AuthTest(unittest.TestCase):
    def test_check_cli_auth(self):
        with mock.patch("platform_config.shutil.which", return_value="/bin/x"):
            for name, result, expected in (
                    ("claude", proc(out='{"loggedIn": true}'), True), ("claude", proc(0, '{"loggedIn": false}'), False),
                    ("agy", proc(1, err="Please sign in"), False), ("agy", proc(out="Please sign in"), False),
                    ("agy", proc(out="model-a"), True), ("codex", proc(1), False), ("codex", proc(), True)):
                with mock.patch("platform_config.run_utf8", return_value=result):
                    self.assertEqual(platform_config.check_cli_auth(name)[0], expected, (name, result))
            with mock.patch("platform_config.run_utf8", side_effect=subprocess.TimeoutExpired("agy", 5)):
                self.assertFalse(platform_config.check_cli_auth("agy")[0])
            self.assertTrue(platform_config.check_cli_auth("gemini")[0])

    def test_logged_out_clis_leave_auto_selection(self):
        with mock.patch("platform_config.shutil.which", side_effect=lambda n: f"/bin/{n}"), \
                mock.patch("platform_config.check_cli_auth", side_effect=lambda n: (n in ("claude", "gemini"), "")), \
                mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": ""}):
            found = platform_config.detect_available_llms()
            self.assertEqual((found["backends"], found["default_mode"]), (["claude"], "single"))
            self.assertEqual([u["cli"] for u in found["unauthenticated"]], ["agy", "codex"])
            self.assertEqual(platform_config.detect_available_llms(check_auth=False)["default_mode"], "cross")
            self.assertEqual(audit_paper.resolve_audit_plan(None, None, None, None)["mode"], "single")
            explicit = audit_paper.resolve_audit_plan("claude", None, "gemini", None)
            self.assertEqual((explicit["mode"], explicit["verifier_llm"]), ("cross", "gemini"))
            primary = audit_paper.resolve_audit_plan("gemini", None, None, None)
            self.assertEqual((primary["mode"], primary["verifier_llm"]), ("cross", "claude"))

    def test_doctor_line(self):
        llms = {"backends": [], "vendors": [], "default_mode": "none",
                "unauthenticated": [{"cli": "agy", "hint": "agy login"}]}
        with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": "none"}), \
                mock.patch("doctor.platform_config.detect_available_llms", return_value=llms):
            self.assertIn("unauthenticated: agy (run 'agy login')", doctor.format_table(doctor.collect()))


class CliAndCanaryTest(unittest.TestCase):
    def test_vault_dir_alias(self):
        for argv in (["translate", "p"], ["build", "p"], ["sync-all", "p"]):
            for flag in ("--vault-dir", "--vault-papers"):
                seen = []
                real = paper_ja.argparse.ArgumentParser.parse_args

                def capture(parser, args=None, namespace=None):
                    seen.append(real(parser, args, namespace))
                    raise SystemExit(0)

                with mock.patch.object(paper_ja.argparse.ArgumentParser, "parse_args", capture), \
                        mock.patch("paper_ja.configure_utf8_stdio"), self.assertRaises(SystemExit):
                    paper_ja.main(argv + [flag, "/tmp/v"])
                self.assertEqual(seen[0].vault_papers, Path("/tmp/v"), (argv, flag))

    def test_mutate_iff_skips_existing_equivalence(self):
        ja = "成り立つ場合、均衡である。"
        self.assertIsNotNone(audit_paper._mutate_iff("It holds when x.", ja))
        for en in ("It is equivalent when x.", "Only if x, when y.", "A necessary and sufficient condition when x."):
            self.assertIsNone(audit_paper._mutate_iff(en, ja), en)
        for marked in ("かつそのときに限り", "必要十分", "同値"):
            self.assertIsNone(audit_paper._mutate_iff("It holds when x.", ja + marked), marked)


class RenderDetailTest(_Tmp):
    def test_identity_abbreviations_are_dropped(self):
        (self.root / "rebuild").mkdir()
        (self.root / "rebuild/glossary.json").write_text(
            json.dumps({"terms": {"RUM": "RUM", "RPM": "rpm ", "VOT": "時間価値"}}, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(paper_ir.abbreviation_entries(self.root), [("VOT", "時間価値")])

    def test_labels(self):
        strip = paper_ir.strip_theorem_label
        for title, body in (("補題 1", "補題 1. 本文"), ("補題 1", "補題1．本文"), ("定理 2", "定理 2：本文"),
                            ("補題 1", "補題  1 本文")):
            self.assertEqual(strip(title, body), "本文", body)
        for title, body in (("補題 1", "補題 10. 本文"), ("補題 1", "補題 1.2 本文"), ("定理 1", "定理 1 の仮定"),
                            ("命題", "命題として本文")):
            self.assertEqual(strip(title, body), body)
        for label in ("要旨—", "Abstract— ", "要約：", "アブストラクト - "):
            self.assertEqual(paper_ir.strip_abstract_label(label + "本研究は"), "本研究は", label)
        self.assertEqual(paper_ir.strip_abstract_label("要旨を述べる"), "要旨を述べる")

    def test_renderers_print_labels_once(self):
        make_paper(self.root)
        doc = paper_ir.load_paper_document(self.root)
        doc.abstract_blocks = [paper_ir.Block(kind="paragraph", text="要旨—本研究は扱う。", part_stem="00", para_index=1)]
        doc.body_blocks = [paper_ir.Block(kind="theorem", text="補題 1. 解は一意である。", label_title="補題 1",
                                          part_stem="01", para_index=1)]
        md = render_obsidian.render_obsidian_markdown(doc)
        self.assertIn("> [!abstract] 要旨\n> 本研究は扱う", md)
        self.assertIn("> [!tip] 補題 1\n> 解は一意である", md)
        tex = render_latex.render_latex_document(doc)
        self.assertEqual(tex.count("補題 1"), 1)
        self.assertNotIn("要旨—", tex)

    def test_thousands_separator_is_not_a_missing_number(self):
        self.assertEqual(common.strip_digit_commas("3,000,000 と 1,2"), "3000000 と 1,2")
        self.assertEqual(verify_v2._drop_comma_only({"3,000": 1, "7": 1}, "3,000 and 7", "3000"), {"7": 1})
        self.assertEqual(verify_v2._drop_comma_only(["3000"], "3000 cars", "3,000台"), [])


if __name__ == "__main__":
    unittest.main()
