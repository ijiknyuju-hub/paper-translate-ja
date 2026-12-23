#!/usr/bin/env python3
"""Unit tests for PEP 723 self-contained scripts, lazy imports, doctor [OPT] formatting,
mechanical verification rules, and LaTeX unsafe_tex / href hardening."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent
_SCRIPTS = _REPO_ROOT / "scripts"
for _p in (_HERE, _SCRIPTS):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import common  # noqa: E402
import doctor  # noqa: E402
import paper_ir  # noqa: E402
import platform_config  # noqa: E402
import render_latex  # noqa: E402
import verify_v2  # noqa: E402
from test_audit_math import make_paper  # noqa: E402


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class Pep723AndLazyImportTest(unittest.TestCase):
    def test_entry_scripts_have_pep723_metadata(self):
        for name in ("paper_ja.py", "paper_ja_v2.py", "paper_translate_ja.py"):
            head = (_SCRIPTS / name).read_text(encoding="utf-8")[:400]
            self.assertIn("# /// script", head, name)
            self.assertIn('requires-python = ">=3.11"', head, name)
            self.assertIn("pymupdf", head, name)
            self.assertIn("pillow", head, name)
            self.assertIn("# ///", head, name)

    def test_doctor_runs_without_pymupdf_or_pillow_installed(self):
        # Simulate an environment where pymupdf and PIL are absent; paper_ja.py doctor must not crash on import.
        code = (
            "import builtins, io, json, sys, contextlib\n"
            "real_import = builtins.__import__\n"
            "def blocked(name, *args, **kwargs):\n"
            "    if name == 'pymupdf' or name == 'PIL' or name.startswith('PIL.'):\n"
            "        raise ImportError('blocked for test')\n"
            "    return real_import(name, *args, **kwargs)\n"
            "builtins.__import__ = blocked\n"
            f"sys.path.insert(0, {str(_SCRIPTS)!r})\n"
            "import paper_ja\n"
            "buf = io.StringIO()\n"
            "with contextlib.redirect_stdout(buf):\n"
            "    rc = paper_ja.main(['doctor'])\n"
            "print(json.dumps({'rc': rc, 'out': buf.getvalue()}, ensure_ascii=False))\n"
        )
        res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, check=True)
        data = json.loads(res.stdout)
        self.assertEqual(data["rc"], 1)
        self.assertIn("[NG] Python", data["out"])
        self.assertIn("pymupdf missing", data["out"])
        self.assertIn("pillow missing", data["out"])


class DoctorFormatAndPlatformTest(_Tmp):
    def _sample_report(self, *, api_key_set: bool, local_ok: bool, parent_exists: bool) -> dict:
        return {
            "python": {"version": "3.11.9", "ok": True, "stdout_encoding": "utf-8", "pymupdf": "1.25", "pillow": "11.0"},
            "tex": {"tools": {"lualatex": "/bin/lualatex"}, "missing_files": [], "optional_missing_files": [],
                    "fix": None, "optional_fix": None, "ok": True},
            "translation": {
                "api_key_set": api_key_set,
                "api_model": "plamo-3.0-translate-trial",
                "trial_ends": "2027-01-31",
                "llama_server": "/bin/llama-server" if local_ok else None,
                "gguf": "/models/plamo.gguf" if local_ok else None,
                "local_ok": local_ok,
            },
            "audit": {"cli": {"claude": "/bin/claude"}, "vendors": ["anthropic"], "default_mode": "single",
                      "unauthenticated": []},
            "vault": {"path": "/no/such/Vault/papers", "exists": False, "parent_exists": parent_exists},
            "ok": api_key_set or local_ok,
        }

    def test_doctor_opt_tags_for_optional_items(self):
        # API set, local absent, vault missing -> API [OK], Local [OPT], Vault [OPT]
        out_api = doctor.format_table(self._sample_report(api_key_set=True, local_ok=False, parent_exists=False))
        self.assertIn("[OK] PLaMo API", out_api)
        self.assertIn("[OPT] Local", out_api)
        self.assertIn("[OPT] Vault", out_api)
        self.assertIn("pass --out <dir> or set PAPER_JA_VAULT_DIR", out_api)

        # Local OK, API absent -> API [OPT], Local [OK]
        out_loc = doctor.format_table(self._sample_report(api_key_set=False, local_ok=True, parent_exists=True))
        self.assertIn("[OPT] PLaMo API", out_loc)
        self.assertIn("[OK] Local", out_loc)
        self.assertIn("[OK] Vault", out_loc)

        # Neither API nor Local -> API [NG], Local [OPT] with API guidance
        out_none = doctor.format_table(self._sample_report(api_key_set=False, local_ok=False, parent_exists=False))
        self.assertIn("[NG] PLaMo API", out_none)
        self.assertIn("[OPT] Local", out_none)
        self.assertIn("PLAMO_API_KEY", out_none)

    def test_doctor_json_is_ascii_clean_for_cp932_japanese_username(self):
        rep = self._sample_report(api_key_set=True, local_ok=False, parent_exists=False)
        rep["vault"]["path"] = r"C:\Users\太郎\Documents\Obsidian Vault\papers"
        with mock.patch("doctor.collect", return_value=rep), mock.patch("sys.stdout.write") as w:
            doctor.run(as_json=True)
        emitted = "".join(c.args[0] for c in w.call_args_list)
        # Must survive CP932 round-trip without JSON backslash corruption (`太郎` in CP932 has 0x5c byte).
        raw_bytes = emitted.encode("ascii")
        decoded_cp932 = raw_bytes.decode("cp932")
        parsed = json.loads(decoded_cp932)
        self.assertEqual(parsed["vault"]["path"], r"C:\Users\太郎\Documents\Obsidian Vault\papers")

    def test_windows_tinytex_fallback_dirs_and_api_hint(self):
        with mock.patch.dict("os.environ", {"LOCALAPPDATA": str(self.root)}), \
                mock.patch("platform_config.sys.platform", "win32"):
            dirs = platform_config._tex_bin_dirs()
        self.assertIn(self.root / "TinyTeX/bin/windows", dirs)
        self.assertIn(self.root / "TinyTeX/bin/win32", dirs)
        self.assertIn(Path(r"C:\TinyTeX\bin\windows"), dirs)

        with mock.patch.dict("os.environ", {"PLAMO_LLAMA_SERVER": "", "PLAMO_GGUF_PATH": ""}), \
                mock.patch("platform_config.Path.home", return_value=self.root), \
                mock.patch("platform_config.shutil.which", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "--backend api"):
                platform_config.resolve_llama_server_bin()
            with self.assertRaisesRegex(FileNotFoundError, "PLAMO_BACKEND=api"):
                platform_config.resolve_plamo_gguf("8b")


class MechanicalVerifierHardeningTest(_Tmp):
    def test_raw_tex_and_unconverted_detect_eqref_and_refs(self):
        for tok in (r"\eqref{eq:1}", r"\ref{sec:2}", r"\Cref{thm:1}", r"\cref{fig:1}", r"\autoref{tab:1}"):
            self.assertTrue(verify_v2.RAW_TEX_RE.search(f"式 {tok} より"), tok)
            self.assertTrue(paper_ir.UNCONVERTED_RE.search(f"See {tok}."), tok)

        for cite_tok in (r"\cite{smith2020}", r"\citep{a,b}", r"\citet*{foo}"):
            self.assertTrue(verify_v2.RAW_TEX_RE.search(f"先行研究 {cite_tok} では"), cite_tok)
            # UNCONVERTED_RE also scans sections/*.txt, so \cite must NOT trigger it.
            self.assertIsNone(paper_ir.UNCONVERTED_RE.search(f"See {cite_tok}."), cite_tok)

    def test_verify_flags_japanese_in_math_dictionaries(self):
        paper = make_paper(self.root)
        (paper / "rebuild/equations.json").write_text(
            json.dumps({"equations": {"1": r"x = 1 \text{ のとき}"}}, ensure_ascii=False), encoding="utf-8"
        )
        (paper / "rebuild/inline-math.json").write_text(
            json.dumps({"inline": {"im001": r"\text{それ以外}"}}, ensure_ascii=False), encoding="utf-8"
        )
        res = verify_v2.verify_paper(paper)
        self.assertFalse(res["ok"])
        joined = "\n".join(res["errors"])
        self.assertIn("Japanese characters in equation (1)", joined)
        self.assertIn("Japanese characters in inline math im001", joined)

    def test_verify_flags_structure_theorem_label_conflict(self):
        paper = make_paper(self.root)
        (paper / "sections/01-intro.txt").write_text("Proposition 3.1. Unique equilibrium.\n", encoding="utf-8")
        (paper / "ja/parts/01-intro.ja.txt").write_text("命題 3.1. 均衡は一意である。\n", encoding="utf-8")
        (paper / "meta/structure.json").write_text(
            json.dumps({"version": 2, "source": "tex",
                        "paragraphs": {"01-intro:1": {"kind": "theorem", "label": "命題 3.2"}}}, ensure_ascii=False),
            encoding="utf-8",
        )
        res = verify_v2.verify_paper(paper)
        self.assertFalse(res["ok"])
        self.assertTrue(
            any("01-intro:1: structure.json theorem label '命題 3.2' conflicts with paragraph text '命題 3.1." in e
                for e in res["errors"]),
            res["errors"],
        )

        # Matching label (including spacing/fullwidth period differences) passes without conflict error
        (paper / "meta/structure.json").write_text(
            json.dumps({"version": 2, "source": "tex",
                        "paragraphs": {"01-intro:1": {"kind": "theorem", "label": "命題 3.1"}}}, ensure_ascii=False),
            encoding="utf-8",
        )
        res_ok = verify_v2.verify_paper(paper)
        self.assertFalse(any("conflicts with paragraph text" in e for e in res_ok["errors"]), res_ok["errors"])

        # Prose referencing another theorem ("命題 3.1 は...") does not falsely trigger heading conflict
        (paper / "ja/parts/01-intro.ja.txt").write_text("命題 3.1 は先の節で示した。\n", encoding="utf-8")
        (paper / "meta/structure.json").write_text(
            json.dumps({"version": 2, "source": "tex",
                        "paragraphs": {"01-intro:1": {"kind": "theorem", "label": "命題 3.2"}}}, ensure_ascii=False),
            encoding="utf-8",
        )
        res_prose = verify_v2.verify_paper(paper)
        self.assertFalse(any("conflicts with paragraph text" in e for e in res_prose["errors"]), res_prose["errors"])


class UnsafeTexAndHrefTest(_Tmp):
    def test_unsafe_tex_catches_input_if_file_exists_and_expl3_lua(self):
        self.assertEqual(common.unsafe_tex(r"\InputIfFileExists{/etc/passwd}{}{}"), r"\InputIfFileExists")
        self.assertEqual(
            common.unsafe_tex(r"\ExplSyntaxOn\lua_now:e{local~f=io.open('pwn.txt','w')}\ExplSyntaxOff x"),
            r"\ExplSyntaxOn",
        )
        self.assertEqual(common.unsafe_tex(r"\lua_now:e{os.exit()}"), r"\lua_now:")
        self.assertEqual(common.unsafe_tex(r"\iow_open:Nn \l_tmpa_iow {x}"), r"\iow_open:")
        self.assertEqual(common.unsafe_tex(r"\scantokens{abc}"), r"\scantokens")
        # Legitimate function signatures with Greek commands and colons must NOT false-positive.
        self.assertIsNone(common.unsafe_tex(r"\pi: X \to Y, \quad \sigma_i: \mathcal{I} \to \mathbb{R}"))

    def test_href_escapes_backslash_and_braces(self):
        escaped = render_latex.escape_latex_prose(r"[link](https://example.com/a\input{x}%20#1)")
        self.assertIn(r"\href{https://example.com/a\%5Cinput\%7Bx\%7D\%20\#1}{link}", escaped)
        self.assertIsNone(common.unsafe_tex(escaped))

    def test_clean_rendered_template_never_triggers_unsafe_tex(self):
        paper = make_paper(self.root)
        (paper / "rebuild/glossary.json").write_text(
            json.dumps({"terms": [{"en": "VOT", "ja": "時間価値"}]}, ensure_ascii=False), encoding="utf-8"
        )
        doc = paper_ir.load_paper_document(paper)
        doc.abstract_blocks = [paper_ir.Block(kind="paragraph", text="本研究は均衡を分析する。")]
        doc.body_blocks = [
            paper_ir.Block(kind="heading", text="1. はじめに", level=2),
            paper_ir.Block(kind="theorem", text="命題 1. 均衡は存在する。", label_title="命題 1"),
            paper_ir.Block(kind="proof", text="証明. 自明である。"),
            paper_ir.Block(kind="paragraph", text="詳細は [サイト](https://example.com/a%20b) を参照[1]。"),
        ]
        doc.footnotes = {"1": "注記の内容。"}
        doc.reference_blocks = [paper_ir.Block(kind="verbatim_ref", text="Smith, A. (2024). Paper.")]
        tex = render_latex.render_latex_document(doc)
        self.assertIsNone(common.unsafe_tex(tex))

    def test_validate_and_compile_block_unsafe_tex(self):
        paper = make_paper(self.root)
        (paper / "rebuild/inline-math.json").write_text(
            json.dumps({"inline": {"im001": r"\InputIfFileExists{/etc/passwd}{}{}"}}, ensure_ascii=False),
            encoding="utf-8",
        )
        doc = paper_ir.load_paper_document(paper)
        with self.assertRaisesRegex(ValueError, "unsafe TeX primitive"):
            render_latex.render_latex_document(doc)

        # Direct gate inside compile_latex_bundle blocks unsafe TeX before writing or calling lualatex
        (paper / "rebuild/inline-math.json").write_text(
            json.dumps({"inline": {"im001": "x + 1"}}, ensure_ascii=False), encoding="utf-8"
        )
        clean_doc = paper_ir.load_paper_document(paper)
        out_dir = self.root / "build-out"
        with mock.patch("render_latex.render_latex_document", return_value=r"\directlua{os.execute('id')}"), \
                mock.patch("render_latex.subprocess.run") as run_mock:
            with self.assertRaisesRegex(ValueError, "unsafe TeX primitive"):
                render_latex.compile_latex_bundle(clean_doc, out_dir)
        run_mock.assert_not_called()
        self.assertFalse((out_dir / "paper.ja.tex").exists())


if __name__ == "__main__":
    unittest.main()
