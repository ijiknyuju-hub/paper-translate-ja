#!/usr/bin/env python3
"""Tests for CLI compatibility aliases, --out handling, doctor pillow check, and skill sync."""
from __future__ import annotations

import importlib.util
from pathlib import Path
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

import doctor  # noqa: E402
import paper_ja  # noqa: E402
import paper_translate_ja  # noqa: E402


def _load_install_skill():
    spec = importlib.util.spec_from_file_location("install_skill", _REPO_ROOT / "setup/install_skill.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class CompatAndInstallTest(unittest.TestCase):
    def test_paper_translate_ja_shim_points_to_paper_ja(self):
        self.assertIs(paper_translate_ja.main, paper_ja.main)

    def test_cli_compat_aliases(self):
        cases = [
            (["build", "p", "--obsidian-vault", "/tmp/v"], "vault_papers", Path("/tmp/v")),
            (["translate", "p", "--obsidian-vault", "/tmp/v"], "vault_papers", Path("/tmp/v")),
            (["sync-all", "p", "--obsidian-vault", "/tmp/v"], "vault_papers", Path("/tmp/v")),
            (["build", "p", "--out", "/tmp/out"], "out", Path("/tmp/out")),
            (["doctor", "--smoke-pdf"], "compile_check", True),
        ]
        for argv, attr, expected in cases:
            seen = []
            real = paper_ja.argparse.ArgumentParser.parse_args

            def capture(parser, args=None, namespace=None):
                seen.append(real(parser, args, namespace))
                raise SystemExit(0)

            with mock.patch.object(paper_ja.argparse.ArgumentParser, "parse_args", capture), \
                    mock.patch("paper_ja.configure_utf8_stdio"), self.assertRaises(SystemExit):
                paper_ja.main(argv)
            self.assertEqual(getattr(seen[0], attr), expected, argv)

    def test_build_out_skips_default_vault_unless_explicit(self):
        with mock.patch("paper_ja.cmd_build", return_value={"ok": True}) as build, \
                mock.patch("paper_ja.configure_utf8_stdio"):
            rc = paper_ja.main(["build", "p", "--out", "/tmp/custom-out"])
        self.assertEqual(rc, 0)
        self.assertIsNone(build.call_args.args[1])
        self.assertEqual(build.call_args.kwargs["out_dir"], Path("/tmp/custom-out"))

    def test_doctor_reports_pillow(self):
        py = doctor._python_info()
        self.assertIn("pillow", py)
        self.assertTrue(py["pillow"])

    def test_install_skill_sync_and_clean(self):
        mod = _load_install_skill()
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "paper-ja"
            (dest / "scripts").mkdir(parents=True)
            stale = dest / "scripts/obsolete_old.py"
            stale.write_text("# stale\n", encoding="utf-8")

            res = mod.sync_skill(dest, clean=True)
            self.assertGreaterEqual(res["files"], 18)
            self.assertFalse(stale.exists())
            self.assertTrue((dest / "SKILL.md").is_file())
            self.assertTrue((dest / "references/audit-and-errata.md").is_file())
            self.assertTrue((dest / "scripts/paper_ja.py").is_file())
            self.assertTrue((dest / "scripts/paper_translate_ja.py").is_file())
            self.assertEqual(list((dest / "scripts").glob("test_*.py")), [])


if __name__ == "__main__":
    unittest.main()
