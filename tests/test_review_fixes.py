#!/usr/bin/env python3
"""Regression tests for the 9 defects and 4 hardening items found by the independent code review."""
from __future__ import annotations

import datetime
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
import audit_math
import audit_paper
import auto_glossary
import common
import doctor
import llm_client
import paper_ir
import paper_ja
import plamo_translate
import platform_config
from render_obsidian import expand_document_macros, render_obsidian_markdown
from test_audit_math import make_paper

spans = common.extract_cell_math_spans
CLAUDE_FREE = {"backends": ["agy"], "vendors": ["google"], "default_mode": "single"}


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class DollarScannerTest(unittest.TestCase):
    def test_digit_initial_math(self):
        for span in ("$1-rp$", "$2xy+1$", "$1/3$", "$0$", "$1,2,3$", "$2m$", r"$2 \text{ if } x>0$", "$2x_{in}$"):
            self.assertEqual(spans(f"値は {span} です"), [span], span)

    def test_currency_and_unit_labels(self):
        for text in ("($) and ($)", "（$）と（$）", "$60-$80", "$60–$80", "$60 and $80", "($60) vs ($80)",
                     "$1、確率.1で$60", "$5 each, then $", "$10,000 (HK$", "$60/h and $", "$5k$", "$1 (())$"):
            self.assertEqual(spans(text), [], text)

    def test_formula_after_currency_survives(self):
        self.assertEqual(spans("$1、確率.1で$k_0$"), ["$k_0$"])
        self.assertEqual(spans("$60\t$k_0$"), ["$k_0$"])
        self.assertEqual(spans("$60 and $x$"), ["$x$"])

    def test_legacy_absorption_uses_the_scanner(self):
        equations, inline, reverse = {}, {}, {}
        out = paper_ir._absorb_legacy_math("($) and ($), $60-$80, $1、確率.1で$k_0$, $1-rp$", equations, inline, reverse)
        self.assertEqual(sorted(inline.values()), ["1-rp", "k_0"])
        self.assertTrue(out.startswith("($) and ($), $60-$80, $1、確率.1で⟦IM:"), out)

    def test_audit_paper_tokens(self):
        self.assertFalse(audit_paper.math_tokens("$60-$80 and $60"))
        self.assertEqual(sorted(audit_paper.math_tokens("$1、確率.1で$k_0$ と $1-rp$")), ["$1-rp$", "$k_0$"])


class AuditMathCellTest(_Tmp):
    def test_table_is_scanned_cell_by_cell(self):
        paper = make_paper(self.root)
        (paper / "rebuild/tables").mkdir()
        (paper / "rebuild/tables/table-1.tsv").write_text("a\tb\n$60\t$k_0$\n", encoding="utf-8")
        with audit_math.fitz.open(paper / "source.pdf") as pdf:
            census = audit_math.collect_items(paper, pdf)
        found = [i["latex"] for i in census["items"] if i.get("table")]
        found += [u for u in census["unlocated"] if "table-1" in u]
        self.assertEqual(len(found), 1, found)
        self.assertIn(found[0], ("k_0", "IM:table-1#1"))


class DoctorAndTexEnvTest(_Tmp):
    def test_required_files(self):
        for name, package in (("texgyretermes-regular.otf", "tex-gyre"), ("float.sty", "float"),
                              ("caption.sty", "caption"), ("enumitem.sty", "enumitem"), ("xcolor.sty", "xcolor"),
                              ("hyperref.sty", "hyperref"), ("graphicx.sty", "graphics")):
            self.assertIn(name, doctor.REQUIRED_TEX_FILES)
            self.assertEqual(doctor.TLMGR_PACKAGE[name], package)
        self.assertIn(r"\setmainfont{TeX Gyre Termes}", doctor.TEST_TEX)

    def test_tex_env(self):
        tex_bin = self.root / "bin" / "lualatex"
        with mock.patch.dict("os.environ", {"PATH": "base", "TEXINPUTS": ""}):
            env = platform_config.tex_env(tex_bin, self.root)
        self.assertEqual(env["PATH"], str(tex_bin.parent) + os.pathsep + "base")
        self.assertEqual(env["TEXINPUTS"], os.pathsep.join([".", self.root.as_posix() + "//", ""]))
        with mock.patch.dict("os.environ", {"TEXINPUTS": "custom"}):
            self.assertTrue(platform_config.tex_env(tex_bin, self.root)["TEXINPUTS"].endswith("custom" + os.pathsep))

    def test_old_tinytex_layout_is_searched(self):
        with mock.patch.dict("os.environ", {"APPDATA": str(self.root)}):
            self.assertIn(self.root / "TinyTeX/bin/win32", platform_config._tex_bin_dirs())


class CrlfPatchTest(_Tmp):
    def test_multiline_patch_on_crlf_file(self):
        (self.root / "ja/parts").mkdir(parents=True)
        (self.root / "sections").mkdir()
        (self.root / "sections/01-a.txt").write_text("One line\ntwo line.\n", encoding="utf-8")
        ja = self.root / "ja/parts/01-a.ja.txt"
        ja.write_bytes("一行目は増加する。\r\n二行目。\r\n".encode("utf-8"))
        item = {"id": "01-a:1", "kind": "para", "stem": "01-a", "index": 1, "ja": "一行目は増加する。\n二行目。"}
        result = {"status": "mismatch", "severity": "major",
                  "patches": [{"old": "増加する。\n二行目", "new": "減少する。\n二行目"}]}
        out = audit_paper.apply_patches(self.root, [item], {"01-a:1": result})
        # The patch is found; line breaks inside `new` are still refused on purpose.
        self.assertIn("line break", out["rejected_patches"][0]["reason"])
        result["patches"] = [{"old": "増加する。\n二行目。", "new": "減少する。二行目。"}]
        out = audit_paper.apply_patches(self.root, [item], {"01-a:1": result})
        self.assertEqual(len(out["applied"]), 1, out)
        self.assertIn("減少する。二行目。", ja.read_text(encoding="utf-8"))


class ObsidianMacroTest(_Tmp):
    def test_comments_raw_math_and_symbol_table(self):
        paper = make_paper(self.root)
        (paper / "rebuild/macros.tex").write_text(
            "\\newcommand{\\FOO}{a}\n% \\renewcommand{\\FOO}{WRONG}\n", encoding="utf-8")
        with open(paper / "ja/parts/01-intro.ja.txt", "a", encoding="utf-8") as handle:
            handle.write("\n生の $\\FOO+1$ です。\n")
        doc = paper_ir.load_paper_document(paper)
        doc.body_blocks.append(paper_ir.Block(kind="paragraph", text=r"手入力 $\FOO+2$ の式"))
        doc.symbols = [paper_ir.SymbolEntry(latex="$\\FOO$", description_ja="絶対値 $|x|$ | 区切り")]
        self.assertEqual(expand_document_macros(doc).body_blocks[-1].text, "手入力 $a+2$ の式")
        md = render_obsidian_markdown(doc, has_pdf_ja=False)
        self.assertNotIn("WRONG", md)
        self.assertNotIn("\\FOO", md)
        row = next(ln for ln in md.splitlines() if "絶対値" in ln)
        self.assertIn("| $a$ |", row)
        self.assertIn(r"$\mid x \mid$", row)
        self.assertIn("｜ 区切り", row)
        self.assertNotIn("$｜", row)


class UmaskTest(_Tmp):
    def test_writes_never_touch_the_process_umask(self):
        with mock.patch("common.os.umask", side_effect=AssertionError("umask changed")):
            common.atomic_write_text(self.root / "new.txt", "x")
        self.assertEqual((self.root / "new.txt").stat().st_mode & 0o777, 0o666 & ~common._PROCESS_UMASK)


class DefaultLlmTest(_Tmp):
    def test_resolve_audit_plan_without_claude(self):
        for backends, vendors, expected in ((["agy"], ["google"], "gemini"), (["codex"], ["openai"], "codex"),
                                            (["claude", "codex"], ["anthropic", "openai"], "claude")):
            found = {"backends": backends, "vendors": vendors}
            with mock.patch("audit_paper.detect_available_llms", return_value=found):
                plan = audit_paper.resolve_audit_plan(None, None, None, None)
            self.assertEqual(plan["llm"], expected)
        found = {"backends": ["gemini", "codex"], "vendors": ["google", "openai"]}
        with mock.patch("audit_paper.detect_available_llms", return_value=found):
            self.assertEqual(audit_paper.resolve_audit_plan("auto", None, None, None)["verifier_llm"], "codex")

    def test_auto_glossary_without_claude(self):
        (self.root / "sections").mkdir()
        (self.root / "sections/01-a.txt").write_text("The departure rate.\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": "none"}), \
                mock.patch("auto_glossary.detect_available_llms", return_value=CLAUDE_FREE), \
                mock.patch("auto_glossary.call_llm_json", return_value={"terms": []}) as call:
            auto_glossary.generate_glossary(self.root, dry_run=True)
        self.assertEqual(call.call_args[0][1], "gemini")
        self.assertIn("codex", llm_client.LLM_BACKENDS)


class HardeningTest(_Tmp):
    def test_bad_request_after_trial(self):
        class After(datetime.date):
            @classmethod
            def today(cls):
                return cls(2027, 2, 2)

        def ended(code, body):
            return plamo_translate._trial_has_ended(
                urllib.error.HTTPError("u", code, "m", {}, io.BytesIO(body)))

        with mock.patch("plamo_translate.datetime.date", After):
            self.assertTrue(ended(400, b'{"error": "Invalid model: x"}'))
            self.assertTrue(ended(400, b"model x does not exist"))
            self.assertFalse(ended(400, b"messages: field required"))
        self.assertFalse(ended(400, b"model not found"))

    def test_post_rejects_control_characters_without_echo(self):
        for headers in ({"Authorization": "Bearer sec\nret"}, {"x-api-key": "secret\n"}):
            with mock.patch("llm_client.urllib.request.urlopen") as opener:
                with self.assertRaises(RuntimeError) as caught:
                    llm_client._post("https://example.invalid", headers, {}, 1)
            opener.assert_not_called()
            self.assertNotIn("ret", str(caught.exception).replace("characters", ""))

    def test_sync_all_updates_index_once(self):
        for name in ("a", "b"):
            (self.root / name / "ja/parts").mkdir(parents=True)
            (self.root / name / "ja/parts/01.ja.txt").write_text("x", encoding="utf-8")
        with mock.patch("paper_ja.cmd_build", return_value={"elapsed_sec": 0}) as build, \
                mock.patch("paper_ja.update_vault_index") as index, \
                mock.patch.object(sys, "argv", ["paper_ja.py", "sync-all", str(self.root),
                                                "--vault-papers", str(self.root / "vault")]):
            self.assertEqual(paper_ja.main(), 0)
        self.assertEqual(build.call_count, 2)
        self.assertFalse(build.call_args.kwargs["update_index"])
        self.assertEqual(index.call_count, 1)


if __name__ == "__main__":
    unittest.main()
