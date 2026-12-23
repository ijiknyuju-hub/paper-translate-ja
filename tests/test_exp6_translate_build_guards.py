#!/usr/bin/env python3
"""Unit tests for exp6 guards: A3 English echo rejection, B2 edit/backup protection,
A5 build verify gate & placed asset counts, B1 empty auto-glossary guard, and B6 audit-math model selection.
"""
from __future__ import annotations

import contextlib
import io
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

import pymupdf as fitz  # noqa: E402

import audit_math as am  # noqa: E402
import math_extract_v2 as me  # noqa: E402
import paper_ja  # noqa: E402
import plamo_translate as pt  # noqa: E402


class _MockServer:
    backend_kind = "official_api"

    def __init__(self, fn, model_id: str = "mock-plamo"):
        self._fn = fn
        self.model_id = model_id
        self.identity = {"api_model": model_id}
        self.calls: list[dict] = []
        self.seen: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None

    def translate_raw(self, user_text: str, **kwargs):
        self.seen.append(user_text)
        out = self._fn(user_text, **kwargs)
        self.calls.append({"model": self.model_id, "prompt_tokens": 1, "completion_tokens": 1, "elapsed_sec": 0.0})
        return out, {"model": self.model_id}


def _make_valid_pdf(path: Path) -> None:
    with fitz.open() as doc:
        doc.new_page().insert_textbox(
            fitz.Rect(40, 40, 550, 700),
            "Synthetic academic paper source text for verification gate testing. " * 10,
        )
        doc.save(path)


def _make_buildable_paper(root: Path, *, include_table_marker: bool = True, include_figure: bool = False) -> Path:
    paper = root / "paper_a5"
    for d in ("sections", "ja/parts", "rebuild/tables", "rebuild/tables-ja", "meta"):
        (paper / d).mkdir(parents=True)
    pdf = paper / "source.pdf"
    _make_valid_pdf(pdf)
    (paper / "SOURCE.txt").write_text(f"{pdf}\n", encoding="utf-8")
    (paper / "meta/page_map.json").write_text(
        json.dumps(
            {
                "hub": {"title": "テスト論文", "citation": "Doe (2025). Test Journal."},
                "children": [{"key": "01-intro", "title": "1. はじめに", "parts": ["01-intro"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (paper / "rebuild/tables/table-1.tsv").write_text("Parameter\tValue\nAlpha\t1.0\n", encoding="utf-8")
    (paper / "rebuild/tables-ja/table-1.tsv").write_text("パラメータ\t値\nアルファ\t1.0\n", encoding="utf-8")

    en_paras = ["1. Introduction", "This study analyzes equilibrium travel choices across morning peak corridors."]
    ja_paras = ["1. はじめに", "本研究は朝のピーク時間帯における均衡交通選択を分析する。"]
    if include_table_marker:
        en_paras.extend(["Table 1: Parameters", "⟦TABLE:1⟧"])
        ja_paras.extend(["表 1: パラメータ", "⟦TABLE:1⟧"])
    if include_figure:
        (paper / "figures").mkdir(exist_ok=True)
        # Write a minimal valid 1x1 PNG
        with fitz.open() as d:
            pix = d.new_page(width=10, height=10).get_pixmap()
            pix.save(str(paper / "figures/fig-1.png"))
        en_paras.extend(["Figure 1: Flow", "⟦FIG:1⟧"])
        ja_paras.extend(["図 1: 交通量", "⟦FIG:1⟧"])

    (paper / "sections/01-intro.txt").write_text("\n\n".join(en_paras) + "\n", encoding="utf-8")
    (paper / "ja/parts/01-intro.ja.txt").write_text("\n\n".join(ja_paras) + "\n", encoding="utf-8")
    return paper


class TranslateAndExtractGuardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a3_untranslated_english_echo_rejected_and_cleaned_on_success(self):
        src = self.root / "sections/01-intro.txt"
        src.parent.mkdir(parents=True)
        en_para = (
            "Efficient congestion pricing is rarely implemented in practice despite strong theoretical support "
            "for improving urban network welfare."
        )
        src.write_text(en_para + "\n", encoding="utf-8")
        out = self.root / "ja/parts/01-intro.ja.txt"
        rejected = Path(str(out) + ".rejected")

        # Echoing English must trigger retry, write .rejected, raise RuntimeError, and NOT create .ja.txt.
        echo_server = _MockServer(lambda text, **kw: text)
        with self.assertRaises(RuntimeError) as ctx:
            pt.translate_section_with_guard(echo_server, src, out, [])
        self.assertIn("untranslated", str(ctx.exception).lower())
        self.assertGreaterEqual(len(echo_server.seen), 2)
        self.assertTrue(rejected.is_file())
        self.assertFalse(out.exists())

        # Subsequent successful translation must clean up the stale .rejected file.
        ja_server = _MockServer(lambda text, **kw: "効率的な混雑課金は理論的支持があるにもかかわらず実践されることは稀である。")
        res = pt.translate_section_with_guard(ja_server, src, out, [])
        self.assertEqual(res["status"], "translated")
        self.assertTrue(out.is_file())
        self.assertFalse(rejected.exists())

    def test_a3_echo_on_chunk_recovers_on_single_paragraph_retry(self):
        src = self.root / "sections/01-intro.txt"
        src.parent.mkdir(parents=True)
        src.write_text(
            "This first paragraph has more than eight ordinary English words for translation testing ⟦IM:im001⟧.\n\n"
            "This second paragraph also contains enough English words to require real Japanese output.\n",
            encoding="utf-8",
        )
        out = self.root / "ja/parts/01-intro.ja.txt"
        calls = {"n": 0}

        def flaky(text, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return text  # chunk echoes English
            if "⟦IM:im001⟧" in text:
                return "第1段落の日本語訳 ⟦IM:im001⟧ です。"
            return "第2段落の日本語訳です。"

        res = pt.translate_section_with_guard(_MockServer(flaky), src, out, [])
        self.assertEqual(res["status"], "translated")
        self.assertIn("第1段落の日本語訳 ⟦IM:im001⟧", out.read_text(encoding="utf-8"))
        self.assertFalse(Path(str(out) + ".rejected").exists())

    def test_r2_bibliographic_affiliation_echo_allowed_while_prose_echo_rejected(self):
        src = self.root / "sections/06-conclusion.txt"
        src.parent.mkdir(parents=True)
        affil_paras = [
            "6. CONCLUSION",
            "Our empirical findings highlight significant preference heterogeneity across urban commuters in congested corridors.",
            "Dept. Economics, University of California, Irvine, CA 92697-5100, U.S.A.; ksmall@uci. edu; http://www.socsci. uci. edu/-ksmall/,",
            "Brookings Institution, 1775 Massachusetts Avenue, NW., Washington, DC 20036, U.S.A.; cwinston@brook.edu,",
            "Dept. of Logistics, Hong Kong Polytechnic University, Hung Horn, Kowloon, Hong Kong; lgtjiay@polyu.edu.hk.",
        ]
        src.write_text("\n\n".join(affil_paras) + "\n", encoding="utf-8")
        out = self.root / "ja/parts/06-conclusion.ja.txt"

        def translate_affil_echo(text, **kw):
            parts = [p.strip() for p in text.split("\n\n") if p.strip()]
            out_parts = []
            for p in parts:
                if p.startswith("6."):
                    out_parts.append("6. 結論")
                elif "empirical findings" in p:
                    out_parts.append("我々の実証結果は、混雑した回廊における都市通勤者の選好の顕著な異質性を示している。")
                else:
                    # Echo affiliation/address metadata verbatim in English
                    out_parts.append(p)
            return "\n\n".join(out_parts)

        res = pt.translate_section_with_guard(_MockServer(translate_affil_echo), src, out, [])
        self.assertEqual(res["status"], "translated")
        ja_text = out.read_text(encoding="utf-8")
        self.assertIn("Brookings Institution, 1775 Massachusetts Avenue", ja_text)
        self.assertIn("Hong Kong Polytechnic University", ja_text)

        # Regular English body paragraph echoed verbatim MUST still fail
        prose_src = self.root / "sections/06-conclusion-prose.txt"
        prose_src.write_text(
            "Researchers at the University of California show that congestion pricing improves urban network welfare substantially.\n",
            encoding="utf-8",
        )
        prose_out = self.root / "ja/parts/06-conclusion-prose.ja.txt"
        with self.assertRaises(RuntimeError) as ctx:
            pt.translate_section_with_guard(_MockServer(lambda t, **kw: t), prose_src, prose_out, [])
        self.assertIn("untranslated", str(ctx.exception).lower())

    def test_b2_double_retranslate_preserves_manual_bak(self):
        src = self.root / "sections/01-intro.txt"
        src.parent.mkdir(parents=True)
        src.write_text("Traffic flow increases during morning peak hours across urban corridors.\n", encoding="utf-8")
        out = self.root / "ja/parts/01-intro.ja.txt"

        pt.translate_section_with_guard(_MockServer(lambda t, **kw: "機械訳0。"), src, out, [])
        # User manually edits the translation.
        out.write_text("利用者の大切な手直し訳。\n", encoding="utf-8")

        # 1st --retranslate: saves manual edit to both .bak and .manual.bak.
        pt.translate_section_with_guard(_MockServer(lambda t, **kw: "機械訳1。"), src, out, [], retranslate=True)
        bak = Path(str(out) + ".bak")
        manual_bak = Path(str(out) + ".manual.bak")
        self.assertEqual(bak.read_text(encoding="utf-8"), "利用者の大切な手直し訳。\n")
        self.assertEqual(manual_bak.read_text(encoding="utf-8"), "利用者の大切な手直し訳。\n")
        self.assertEqual(out.read_text(encoding="utf-8"), "機械訳1。\n")

        # 2nd --retranslate (current file is unedited machine訳1): .bak updates, .manual.bak stays intact!
        pt.translate_section_with_guard(_MockServer(lambda t, **kw: "機械訳2。"), src, out, [], retranslate=True)
        self.assertEqual(bak.read_text(encoding="utf-8"), "機械訳1。\n")
        self.assertEqual(manual_bak.read_text(encoding="utf-8"), "利用者の大切な手直し訳。\n")
        self.assertEqual(out.read_text(encoding="utf-8"), "機械訳2。\n")

        # New manual edit + 3rd --retranslate: .manual.bak updates to the newer manual edit.
        out.write_text("新しい手直し訳。\n", encoding="utf-8")
        pt.translate_section_with_guard(_MockServer(lambda t, **kw: "機械訳3。"), src, out, [], retranslate=True)
        self.assertEqual(manual_bak.read_text(encoding="utf-8"), "新しい手直し訳。\n")

    def test_b2_reference_section_manual_edit_and_adopt_protected(self):
        pdir = self.root / "ref_paper"
        (pdir / "sections").mkdir(parents=True)
        (pdir / "sections/01-intro.txt").write_text("Short intro.\n", encoding="utf-8")
        (pdir / "sections/99-references.txt").write_text("Smith (2020). Traffic.\n", encoding="utf-8")
        server = _MockServer(lambda t, **kw: "短い序論。")

        with mock.patch("plamo_translate.make_backend", return_value=server):
            r1 = pt.translate_paper(pdir, retranslate=False)
        self.assertEqual({s["stem"]: s["status"] for s in r1["sections"]}["99-references"], "verbatim")

        ref_out = pdir / "ja/parts/99-references.ja.txt"
        ref_meta = Path(str(ref_out) + ".meta.json")

        # Case 1: direct manual edit (output_hash differs) -> skipped_manual without overwrite.
        ref_out.write_text("Smith (2020). Traffic [日本語注記].\n", encoding="utf-8")
        with mock.patch("plamo_translate.make_backend", return_value=server):
            r2 = pt.translate_paper(pdir, retranslate=False)
        self.assertEqual({s["stem"]: s["status"] for s in r2["sections"]}["99-references"], "skipped_manual")
        self.assertIn("日本語注記", ref_out.read_text(encoding="utf-8"))

        # Case 2: adopted reference (cmd_adopt sets result="manual", backend="manual", reason="fixed").
        paper_ja.cmd_adopt(pdir, "99-references", reason="fixed")
        with mock.patch("plamo_translate.make_backend", return_value=server):
            r3 = pt.translate_paper(pdir, retranslate=False)
        self.assertEqual({s["stem"]: s["status"] for s in r3["sections"]}["99-references"], "skipped_manual")
        self.assertIn("日本語注記", ref_out.read_text(encoding="utf-8"))

        # Case 3: missing meta.json while content differs from English source -> skipped_manual.
        ref_meta.unlink()
        with mock.patch("plamo_translate.make_backend", return_value=server):
            r4 = pt.translate_paper(pdir, retranslate=False)
        self.assertEqual({s["stem"]: s["status"] for s in r4["sections"]}["99-references"], "skipped_manual")
        self.assertIn("日本語注記", ref_out.read_text(encoding="utf-8"))

        # Case 4: retranslate=True backs up to .manual.bak and .bak, then refreshes verbatim.
        with mock.patch("plamo_translate.make_backend", return_value=server):
            r5 = pt.translate_paper(pdir, retranslate=True)
        self.assertEqual({s["stem"]: s["status"] for s in r5["sections"]}["99-references"], "verbatim")
        self.assertIn("日本語注記", Path(str(ref_out) + ".manual.bak").read_text(encoding="utf-8"))
        self.assertIn("日本語注記", Path(str(ref_out) + ".bak").read_text(encoding="utf-8"))
        self.assertEqual(ref_out.read_text(encoding="utf-8"), "Smith (2020). Traffic.\n")

    def test_b2_corrupt_meta_json_error_and_retranslate_recovery(self):
        pdir = self.root / "corrupt_paper"
        (pdir / "sections").mkdir(parents=True)
        (pdir / "ja/parts").mkdir(parents=True)
        (pdir / "sections/01-intro.txt").write_text("A simple model of route choice.\n", encoding="utf-8")
        out = pdir / "ja/parts/01-intro.ja.txt"
        meta = Path(str(out) + ".meta.json")
        out.write_text("既存の訳文。\n", encoding="utf-8")

        for bad_payload in ("", "{truncated", "[]"):
            meta.write_text(bad_payload, encoding="utf-8")
            with mock.patch("plamo_translate.make_backend") as mk:
                with self.assertRaises(RuntimeError) as ctx:
                    pt.translate_paper(pdir, retranslate=False)
            self.assertIn(str(meta), str(ctx.exception))
            mk.assert_not_called()

        # Recovery with retranslate=True: backs up existing translation and regenerates valid meta.json.
        meta.write_text("{truncated", encoding="utf-8")
        server = _MockServer(lambda t, **kw: "経路選択の単純なモデル。")
        with mock.patch("plamo_translate.make_backend", return_value=server):
            res = pt.translate_paper(pdir, retranslate=True)
        self.assertEqual(res["sections"][0]["status"], "translated")
        self.assertEqual(Path(str(out) + ".bak").read_text(encoding="utf-8"), "既存の訳文。\n")
        self.assertEqual(Path(str(out) + ".manual.bak").read_text(encoding="utf-8"), "既存の訳文。\n")
        recovered_meta = json.loads(meta.read_text(encoding="utf-8"))
        self.assertEqual(recovered_meta["version"], 2)
        self.assertEqual(recovered_meta["result"], "ok")

    def test_b2_apply_force_backs_up_existing_files(self):
        draft = self.root / "draft"
        draft.mkdir()
        paper = self.root / "paper_apply"
        (draft / "blocks.json").write_text(
            json.dumps([{"id": "b0001", "page": 1, "kind": "paragraph", "text": "New body text."}]),
            encoding="utf-8",
        )
        (draft / "math-candidates.v2.json").write_text(json.dumps({}), encoding="utf-8")
        (draft / "structure.blocks.json").write_text(json.dumps({"version": 1, "blocks": {}}), encoding="utf-8")
        (draft / "split.template.json").write_text(
            json.dumps([{"name": "01-intro.txt", "from_block": "b0001"}]),
            encoding="utf-8",
        )
        map_p = draft / "math-map.json"
        map_p.write_text(json.dumps({}), encoding="utf-8")

        # Initial apply: no prior files -> no backed_up_to key.
        r1 = me.apply_v2_draft(draft, paper, map_path=map_p, title_ja="旧タイトル")
        self.assertNotIn("backed_up_to", r1)

        # Customize existing files before force re-apply.
        (paper / "sections/01-intro.txt").write_text("OLD SECTION CONTENT\n", encoding="utf-8")
        (paper / "rebuild/equations.json").write_text(json.dumps({"equations": {"1": "x=1"}}), encoding="utf-8")
        (paper / "rebuild/inline-math.json").write_text(json.dumps({"inline": {"im001": "a"}}), encoding="utf-8")

        r2 = me.apply_v2_draft(draft, paper, map_path=map_p, title_ja="新タイトル", force=True)
        self.assertIn("backed_up_to", r2)
        backup_dir = Path(r2["backed_up_to"])
        self.assertTrue(str(backup_dir).startswith(str(paper / "_scratch" / "backup-before-apply")))
        self.assertEqual((backup_dir / "sections/01-intro.txt").read_text(encoding="utf-8"), "OLD SECTION CONTENT\n")
        self.assertEqual(
            json.loads((backup_dir / "rebuild/equations.json").read_text(encoding="utf-8"))["equations"]["1"],
            "x=1",
        )
        self.assertEqual(
            json.loads((backup_dir / "rebuild/inline-math.json").read_text(encoding="utf-8"))["inline"]["im001"],
            "a",
        )
        self.assertTrue((backup_dir / "meta/page_map.json").is_file())


class PaperJaBuildAndGlossaryGuardsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_glossary_skips_when_empty_glossary_file_already_exists(self):
        paper = _make_buildable_paper(self.root, include_table_marker=True)
        gloss = paper / "rebuild/glossary.json"
        gloss.write_text(json.dumps({"terms": []}), encoding="utf-8")

        with mock.patch("auto_glossary.generate_glossary") as gen_gloss, \
                mock.patch("plamo_translate.translate_paper", return_value={"sections": [], "tables": []}), \
                mock.patch("verify_v2.verify_paper", return_value={"ok": True, "errors": [], "warnings": []}), \
                mock.patch("paper_ja.cmd_build", return_value={"ok": True}), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("sys.stdout"):
            rc = paper_ja.main(["translate", str(paper), "--auto-glossary", "--no-pdf", "--no-vault"])
        self.assertEqual(rc, 0)
        gen_gloss.assert_not_called()

        # When glossary.json does NOT exist, --auto-glossary must call generate_glossary.
        gloss.unlink()
        with mock.patch("auto_glossary.generate_glossary", return_value={"accepted": [], "glossary": str(gloss)}) as gen_gloss, \
                mock.patch("plamo_translate.translate_paper", return_value={"sections": [], "tables": []}), \
                mock.patch("verify_v2.verify_paper", return_value={"ok": True, "errors": [], "warnings": []}), \
                mock.patch("paper_ja.cmd_build", return_value={"ok": True}), \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("sys.stdout"):
            rc = paper_ja.main(["translate", str(paper), "--auto-glossary", "--no-pdf", "--no-vault"])
        self.assertEqual(rc, 0)
        gen_gloss.assert_called_once_with(paper)

    def test_b2_cmd_build_protects_out_dir_and_checks_vault_before_writing(self):
        paper = _make_buildable_paper(self.root, include_table_marker=True)
        out_dir = self.root / "custom-out"
        vault = self.root / "vault"

        res = paper_ja.cmd_build(paper, vault, no_pdf=True, out_dir=out_dir)
        self.assertTrue(res["verify_ok"])
        out_md = out_dir / "paper.ja.md"
        vault_md = vault / paper.name / "paper.ja.md"

        # 1. Manual edit in --out is protected without overwrite_edits.
        out_md.write_text(out_md.read_text(encoding="utf-8") + "\n<!-- OUT-EDIT -->\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            paper_ja.cmd_build(paper, None, no_pdf=True, out_dir=out_dir, overwrite_edits=False)
        self.assertIn("manual edits", str(ctx.exception))
        self.assertIn("OUT-EDIT", out_md.read_text(encoding="utf-8"))

        # 2. Existing user paper.ja.md in --out without .build-state.json is also protected.
        fresh_out = self.root / "user-folder"
        fresh_out.mkdir()
        (fresh_out / "paper.ja.md").write_text("USER OWN CONTENT\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx:
            paper_ja.cmd_build(paper, None, no_pdf=True, out_dir=fresh_out, overwrite_edits=False)
        self.assertIn(".build-state.json", str(ctx.exception))
        self.assertEqual((fresh_out / "paper.ja.md").read_text(encoding="utf-8"), "USER OWN CONTENT\n")

        # 3. Vault edit conflict must abort BEFORE overwriting clean --out!
        paper_ja.cmd_build(paper, vault, no_pdf=True, out_dir=out_dir, overwrite_edits=True)
        orig_out_text = out_md.read_text(encoding="utf-8")
        vault_md.write_text(vault_md.read_text(encoding="utf-8") + "\n<!-- VAULT-EDIT -->\n", encoding="utf-8")
        # Change paper title so a write to out_dir would be detectable.
        pm_path = paper / "meta/page_map.json"
        pm = json.loads(pm_path.read_text(encoding="utf-8"))
        pm["hub"]["title"] = "変更後タイトル"
        pm_path.write_text(json.dumps(pm, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(RuntimeError) as ctx:
            paper_ja.cmd_build(paper, vault, no_pdf=True, out_dir=out_dir, overwrite_edits=False)
        self.assertIn("manual edits", str(ctx.exception))
        self.assertEqual(out_md.read_text(encoding="utf-8"), orig_out_text)
        self.assertNotIn("変更後タイトル", out_md.read_text(encoding="utf-8"))

    def test_r4_cmd_build_out_dir_with_pdf_first_second_retry_and_edit_guard(self):
        from types import SimpleNamespace

        paper = _make_buildable_paper(self.root, include_table_marker=True)
        out_dir = self.root / "pdf-out"
        staging_dir = paper.resolve() / "rebuild/v2"
        compile_calls: list[Path] = []
        should_fail = {"flag": False}

        def fake_compile(doc, build_dir, **kwargs):
            compile_calls.append(Path(build_dir))
            tex_p = Path(build_dir) / "paper.ja.tex"
            pdf_p = Path(build_dir) / "paper.ja.pdf"
            aux_p = Path(build_dir) / "paper.ja.aux"
            log_p = Path(build_dir) / "paper.ja.log"
            tex_p.write_text("% compiled tex\n", encoding="utf-8")
            aux_p.write_text("aux clutter\n", encoding="utf-8")
            log_p.write_text("log clutter\n", encoding="utf-8")
            if should_fail["flag"]:
                return SimpleNamespace(
                    ok=False,
                    tex_path=tex_p,
                    pdf_path=None,
                    errors=["! Undefined control sequence."],
                    missing_chars=[],
                    overfull_boxes=0,
                    undefined_refs=0,
                )
            pdf_p.write_bytes(b"%PDF-1.4\n")
            return SimpleNamespace(
                ok=True,
                tex_path=tex_p,
                pdf_path=pdf_p,
                errors=[],
                missing_chars=[],
                overfull_boxes=0,
                undefined_refs=0,
            )

        with mock.patch("render_latex.compile_latex_bundle", side_effect=fake_compile):
            # 1. First run into a new --out directory with no_pdf=False succeeds cleanly
            res1 = paper_ja.cmd_build(paper, None, no_pdf=False, out_dir=out_dir, overwrite_edits=False)
            self.assertTrue(res1["latex"]["ok"])
            self.assertEqual(compile_calls[-1], staging_dir)
            self.assertTrue((out_dir / "paper.ja.md").is_file())
            self.assertTrue((out_dir / "paper.ja.pdf").is_file())
            self.assertTrue((out_dir / "paper.ja.tex").is_file())
            self.assertTrue((out_dir / ".build-state.json").is_file())
            self.assertFalse((out_dir / "paper.ja.aux").exists())
            self.assertFalse((out_dir / "paper.ja.log").exists())

            # 2. Second run into the same unmodified --out succeeds without overwrite_edits
            res2 = paper_ja.cmd_build(paper, None, no_pdf=False, out_dir=out_dir, overwrite_edits=False)
            self.assertTrue(res2["latex"]["ok"])

            # 3. Failed LuaLaTeX compile into a fresh --out leaves it clean so retry succeeds
            retry_out = self.root / "retry-out"
            should_fail["flag"] = True
            with self.assertRaises(RuntimeError) as fail_ctx:
                paper_ja.cmd_build(paper, None, no_pdf=False, out_dir=retry_out, overwrite_edits=False)
            self.assertIn("LuaLaTeX", str(fail_ctx.exception))
            self.assertFalse((retry_out / "paper.ja.tex").exists())

            should_fail["flag"] = False
            res3 = paper_ja.cmd_build(paper, None, no_pdf=False, out_dir=retry_out, overwrite_edits=False)
            self.assertTrue(res3["latex"]["ok"])
            self.assertTrue((retry_out / "paper.ja.pdf").is_file())

            # 4. Manual edit to out_dir/paper.ja.md is rejected BEFORE compile_latex_bundle runs
            calls_before = len(compile_calls)
            (out_dir / "paper.ja.md").write_text(
                (out_dir / "paper.ja.md").read_text(encoding="utf-8") + "\n<!-- MANUAL NOTE -->\n",
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError) as edit_ctx:
                paper_ja.cmd_build(paper, None, no_pdf=False, out_dir=out_dir, overwrite_edits=False)
            self.assertIn("manual edits", str(edit_ctx.exception))
            self.assertEqual(len(compile_calls), calls_before)

    def test_a5_cmd_build_verify_gate_and_placed_counts(self):
        # Unplaced table triggers verify error.
        broken = _make_buildable_paper(self.root, include_table_marker=False)
        out_dir = self.root / "out-broken"
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            with self.assertRaises(RuntimeError) as ctx:
                paper_ja.cmd_build(broken, None, no_pdf=True, out_dir=out_dir)
        self.assertIn("verify failed", str(ctx.exception))
        self.assertIn("--allow-verify-errors", str(ctx.exception))
        self.assertIn("⟦TABLE:k⟧", stderr_buf.getvalue())
        self.assertFalse((out_dir / "paper.ja.md").exists())

        # With allow_verify_errors=True: builds, reports placed_tables=0, verify_ok=False, downgrades trust.
        stderr_buf2 = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf2):
            res = paper_ja.cmd_build(broken, None, no_pdf=True, out_dir=out_dir, allow_verify_errors=True)
        self.assertFalse(res["verify_ok"])
        self.assertGreaterEqual(len(res["verify_errors"]), 1)
        self.assertEqual(res["tables"], 1)
        self.assertEqual(res["placed_tables"], 0)
        self.assertEqual(res["placed_figures"], 0)
        self.assertEqual(res["reader_trust"], "unverified")
        md_text = (out_dir / "paper.ja.md").read_text(encoding="utf-8")
        self.assertIn('reader_trust: "unverified"', md_text)
        self.assertIn('prose_trust: "verify_failed"', md_text)

        # Healthy paper with 1 placed table and 1 placed figure reports accurate counts.
        ok_root = self.root / "ok_case"
        ok_root.mkdir()
        healthy = _make_buildable_paper(ok_root, include_table_marker=True, include_figure=True)
        res_ok = paper_ja.cmd_build(healthy, None, no_pdf=True, out_dir=self.root / "out-ok")
        self.assertTrue(res_ok["verify_ok"])
        self.assertEqual(res_ok["verify_errors"], [])
        self.assertEqual(res_ok["placed_tables"], 1)
        self.assertEqual(res_ok["placed_figures"], 1)
        self.assertIsInstance(res_ok["verify_warnings_count"], int)

    def test_a5_cli_allow_verify_errors_wiring(self):
        for argv in (["build", "p"], ["translate", "p"], ["sync-all", "p"]):
            seen = []
            real = paper_ja.argparse.ArgumentParser.parse_args

            def capture(parser, args=None, namespace=None):
                seen.append(real(parser, args, namespace))
                raise SystemExit(0)

            with mock.patch.object(paper_ja.argparse.ArgumentParser, "parse_args", capture), \
                    mock.patch("paper_ja.configure_utf8_stdio"), self.assertRaises(SystemExit):
                paper_ja.main(argv + ["--allow-verify-errors"])
            self.assertTrue(seen[0].allow_verify_errors, argv)


class AuditMathModelSelectionTest(unittest.TestCase):
    def test_b6_resolve_audit_math_model(self):
        with mock.patch("platform_config.detect_available_llms", return_value={"vendors": ["anthropic"]}):
            self.assertEqual(am.resolve_audit_math_model(None), "claude-sonnet-5-6")
            self.assertEqual(am.resolve_audit_math_model(""), "claude-sonnet-5-6")
            self.assertEqual(am.resolve_audit_math_model("auto"), "claude-sonnet-5-6")

        with mock.patch("platform_config.detect_available_llms", return_value={"vendors": []}):
            self.assertEqual(am.resolve_audit_math_model(None), "claude-sonnet-5-6")

        with mock.patch("platform_config.detect_available_llms", return_value={"vendors": ["anthropic", "openai"]}):
            self.assertEqual(am.resolve_audit_math_model(None), "claude-opus-5-6")
            self.assertEqual(am.resolve_audit_math_model("auto"), "claude-opus-5-6")

        with mock.patch("platform_config.detect_available_llms") as det:
            self.assertEqual(am.resolve_audit_math_model("claude-opus-5-6"), "claude-opus-5-6")
            self.assertEqual(am.resolve_audit_math_model("claude-sonnet-5-6"), "claude-sonnet-5-6")
        det.assert_not_called()

    def test_b6_audit_math_uses_resolved_model_when_none(self):
        with tempfile.TemporaryDirectory() as td:
            paper = _make_buildable_paper(Path(td), include_table_marker=True)
            with mock.patch("platform_config.detect_available_llms", return_value={"vendors": ["anthropic"]}):
                rep1 = am.audit_math(paper, model=None, dry_run=True)
            self.assertEqual(rep1["model"], "claude-sonnet-5-6")

            with mock.patch("platform_config.detect_available_llms", return_value={"vendors": ["anthropic", "google"]}):
                rep2 = am.audit_math(paper, model=None, dry_run=True)
            self.assertEqual(rep2["model"], "claude-opus-5-6")

            rep3 = am.audit_math(paper, model="claude-opus-5-6", dry_run=True)
            self.assertEqual(rep3["model"], "claude-opus-5-6")


if __name__ == "__main__":
    unittest.main()
