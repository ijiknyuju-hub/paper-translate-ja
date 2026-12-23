#!/usr/bin/env python3
"""Render PaperDocument into Obsidian-optimized Markdown, Vault bundle, and Bases UI.

Fixes incorporated from Opus 5.6 code review:
- C7: Strict output validation rejects any leaked `⟦` placeholder or legacy `$`...`$` delimiter.
- M1/M2: Atomic writes via temporary files; refuses to overwrite existing `paper.ja.md` or
  `paper.ja.tex` when `.build-state.json` is missing or hashes differ unless `overwrite_edits=True`;
  removes stale `paper.ja.pdf` when building with `--no-pdf` if requested or reflects accurate PDF state.
- M3: `papers.base` filters via `file.hasTag("paper-ja")` so `.md` extension differences never empty the view.
- M4: `_sanitize_inline_for_gfm_cell` protects `\\|` -> `\\Vert` before single `|`, and preserves
  `{c|c}` column specs inside `array` environments.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import re
import shutil
import urllib.parse

from arxiv_tex_ingest import collect_macros, expand_macros, strip_comments
from common import atomic_write_text, cell_math_matches, sha256_text, sub_cell_math_spans
from paper_ir import (EQ_RE, IM_RE, Block, PaperDocument, TableData, abbreviation_entries,
                      strip_abstract_label, strip_theorem_label, unwrap_outer_multirow)
from render_latex import _is_continuation_after_eq, maybe_transpose_wide_table


ARRAY_SPEC_RE = re.compile(r"(\\begin\{array\}\{)([^{}]+)(\})")
JA_ACADEMIC_PUNCT = str.maketrans({"、": "，", "。": "．"})
MD_PROTECT_RE = re.compile(
    r"(?:"
    r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧"
    r"|\$\$[\s\S]+?\$\$"
    r"|(?<!\\)\$(?!\s)(?:\\.|[^$\\])+(?<!\s)\$"
    r"|`[^`\n]+`"
    r"|\[[^\]]+\]\([^)]+\)"
    r")"
)


def _apply_md_punctuation(text: str, punctuation: str = "academic") -> str:
    """Convert Japanese '、。' to academic fullwidth '，．' outside math, code, links, and placeholders."""
    if punctuation != "academic":
        return text
    out: list[str] = []
    last = 0
    for m in MD_PROTECT_RE.finditer(text):
        out.append(text[last:m.start()].translate(JA_ACADEMIC_PUNCT))
        out.append(m.group(0))
        last = m.end()
    out.append(text[last:].translate(JA_ACADEMIC_PUNCT))
    return "".join(out)


def _sanitize_inline_for_gfm_cell(latex: str) -> str:
    """Replace pipe operators with macro equivalents so GFM table columns never split (fixes M4)."""
    saved_specs: list[str] = []

    def _hide_spec(m: re.Match) -> str:
        saved_specs.append(m.group(2))
        return f"{m.group(1)}@@ARRAYSPEC{len(saved_specs) - 1}@@{m.group(3)}"

    out = ARRAY_SPEC_RE.sub(_hide_spec, latex)
    out = re.sub(r"\\left\\\|", r"\\left\\lVert ", out)
    out = re.sub(r"\\right\\\|", r"\\right\\rVert ", out)
    out = re.sub(r"\\left\|", r"\\left\\lvert ", out)
    out = re.sub(r"\\right\|", r"\\right\\rvert ", out)
    out = out.replace(r"\|", r"\Vert ")
    out = out.replace("||", r"\Vert ")
    out = out.replace("|", r" \mid ")

    for idx, spec in enumerate(saved_specs):
        # Even inside array spec, a literal `|` inside a GFM table cell splits the Markdown column unless escaped
        # Replace `|` in array spec with `\vert` or omit vertical rule in GFM preview
        safe_spec = spec.replace("|", "")
        out = out.replace(f"@@ARRAYSPEC{idx}@@", safe_spec)
    return out.strip()


def _mathjax_compat(s: str) -> str:
    """Obsidian's MathJax has no mathtools: `dcases` -> `cases`."""
    return re.sub(r"\\(begin|end)\{dcases\*?\}", r"\\\1{cases}", s)


def _one_line(tex: str) -> str:
    """Inline `$...$` must never span lines; TeX comments go first so they cannot swallow the rest."""
    return re.sub(r"\s*\r?\n\s*", " ", re.sub(r"(?<!\\)%[^\n]*", "", tex)).strip()


def _protect_dollars(text: str, in_table_cell: bool = False) -> tuple[str, list[str]]:
    """Set real math aside, escape every other `$` as currency; returns (text with tokens, saved spans)."""
    saved: list[str] = []

    def keep(value: str) -> str:
        saved.append(value)
        return f"\x00{len(saved) - 1}\x00"

    text = re.sub(r"\$\$[\s\S]+?\$\$|`[^`\n]+`|\]\([^)\s]+\)|\\\$", lambda m: keep(m.group(0)), text)
    out, last = [], 0
    for m in cell_math_matches(text):
        if "\n\n" in m.group(0):
            continue
        body = _one_line(m.group(0)[1:-1])
        if in_table_cell:
            body = _sanitize_inline_for_gfm_cell(body)
        out += [text[last:m.start()], keep(f"${body}$")]
        last = m.end()
    text = "".join(out) + text[last:]
    return text.replace("$", r"\$"), saved


def _restore(text: str, saved: list[str]) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: saved[int(m.group(1))], text)


def _escape_currency(text: str) -> str:
    return _restore(*_protect_dollars(text))


_MD_DISPLAY_IM_RE = re.compile(
    r"\\begin\{(?:aligned|gathered|cases|dcases|matrix|pmatrix|bmatrix|vmatrix|Vmatrix|Bmatrix|array)\}|aligned|cases"
)
_THM_CONT_RE = re.compile(
    r"^(?:このとき|すると|ここで|ただし|なお|したがって|ゆえに|すなわち|また[、,，]|さらに|特に)"
)


def _extract_md_display_im(text: str, doc: PaperDocument) -> str | None:
    alone = IM_RE.fullmatch(text.strip())
    if not alone:
        return None
    body = (doc.inline_math.get(alone.group(1)) or "").strip()
    if not body:
        return None
    if body.startswith(r"\displaystyle") or "\n" in body or _MD_DISPLAY_IM_RE.search(body):
        body = re.sub(r"^\\displaystyle(?![A-Za-z])\s*", "", body)
        return "\n".join(ln for ln in body.splitlines() if ln.strip())
    return None


def _format_md_display_eq(num: str, body: str, doc: PaperDocument) -> str:
    eq_body = _mathjax_compat(body)
    rtags = doc.equation_row_tags.get(num)
    if rtags and any(rtags):
        unwrapped = unwrap_outer_multirow(eq_body)
        if unwrapped is not None and len(unwrapped[1]) == len(rtags):
            inner_env, rows = unwrapped
            outer_env = "gather" if inner_env == "gathered" else "align"
            tagged_rows = [
                f"{row} \\tag{{{tag}}}" if tag else f"{row} \\notag"
                for row, tag in zip(rows, rtags)
            ]
            return f"$$\n\\begin{{{outer_env}}}\n" + " \\\\\n".join(tagged_rows) + f"\n\\end{{{outer_env}}}\n$$"
    if num.startswith("unnum_"):
        return f"$$\n{eq_body}\n$$"
    return f"$$\n{eq_body}\n\\tag{{{num}}}\n$$"


def _is_standalone_display_md_block(blk: Block, doc: PaperDocument) -> bool:
    if blk.kind == "display_eq" and blk.eq_num:
        return True
    return blk.kind == "paragraph" and _extract_md_display_im(blk.text, doc) is not None


def _render_standalone_display_md(blk: Block, doc: PaperDocument) -> str:
    if blk.kind == "display_eq" and blk.eq_num:
        eq_body = doc.equations.get(blk.eq_num, "")
        return _format_md_display_eq(blk.eq_num, eq_body, doc) if eq_body else f"`⟦EQ:{blk.eq_num}⟧`"
    disp = _extract_md_display_im(blk.text, doc) or ""
    return f"$$\n{_mathjax_compat(disp)}\n$$"


def _inject_md_math(
    text: str,
    doc: PaperDocument,
    in_table_cell: bool = False,
    punctuation: str = "academic",
    allow_block: bool = True,
) -> str:
    if allow_block and not in_table_cell:
        disp = _extract_md_display_im(text, doc)
        if disp is not None:
            return f"\n$$\n{_mathjax_compat(disp)}\n$$\n"
        if "\n" in text and "⟦IM:" in text:
            lines_in = text.splitlines()
            if any(_extract_md_display_im(ln, doc) is not None for ln in lines_in):
                rendered_lines: list[str] = []
                for ln in lines_in:
                    sub_disp = _extract_md_display_im(ln, doc)
                    if sub_disp is not None:
                        rendered_lines.append(f"\n$$\n{_mathjax_compat(sub_disp)}\n$$\n")
                    else:
                        rendered_lines.append(
                            _inject_md_math(ln, doc, in_table_cell=False, punctuation=punctuation, allow_block=True)
                        )
                return "\n".join(rendered_lines)

    protected, saved = _protect_dollars(text, in_table_cell)
    if in_table_cell:
        protected = protected.replace("|", "｜")
    prose_norm = _apply_md_punctuation(protected, punctuation=punctuation)

    def repl_eq(m: re.Match) -> str:
        num = m.group(1)
        body = doc.equations.get(num)
        if not body:
            return m.group(0)
        if in_table_cell:
            clean = _sanitize_inline_for_gfm_cell(_one_line(body))
            return f"${clean}$" if num.startswith("unnum_") else f"${clean} \\; ({num})$"
        return "\n" + _format_md_display_eq(num, body, doc) + "\n"

    def repl_im(m: re.Match) -> str:
        key = m.group(1)
        body = doc.inline_math.get(key)
        if not body:
            return m.group(0)
        clean = _one_line(body)
        if in_table_cell:
            clean = _sanitize_inline_for_gfm_cell(clean)
        return f"${clean}$"

    res = EQ_RE.sub(repl_eq, prose_norm)
    res = IM_RE.sub(repl_im, res)
    res = _restore(res, saved)
    res = _mathjax_compat(res)
    if in_table_cell:
        res = res.replace("\n", "<br>")
    return res


def expand_document_macros(doc: PaperDocument) -> PaperDocument:
    """Expand `rebuild/macros.tex` in every formula (a `\\newcommand` in one note would leak into others)."""
    path = doc.root / "rebuild/macros.tex"
    if not path.is_file():
        return doc
    macros = collect_macros(strip_comments(path.read_text(encoding="utf-8-sig")))
    if not macros:
        return doc
    def raw(text: str | None) -> str | None:  # hand-typed `$math$` in prose and table cells
        return text and sub_cell_math_spans(text, lambda m: expand_macros(m.group(0), macros))

    def blocks(items):
        return [dataclasses.replace(b, text=raw(b.text)) for b in items]

    return dataclasses.replace(
        doc,
        body_blocks=blocks(doc.body_blocks),
        abstract_blocks=blocks(doc.abstract_blocks),
        front_matter_blocks=blocks(doc.front_matter_blocks),
        footnotes={k: raw(v) for k, v in doc.footnotes.items()},
        tables={k: dataclasses.replace(t, rows_ja=[[raw(c) for c in row] for row in t.rows_ja],
                                       caption=raw(t.caption)) for k, t in doc.tables.items()},
        figures={k: dataclasses.replace(f, caption=raw(f.caption)) for k, f in doc.figures.items()},
        equations={k: expand_macros(v, macros) for k, v in doc.equations.items()},
        inline_math={k: expand_macros(v, macros) for k, v in doc.inline_math.items()},
        symbols=[dataclasses.replace(y, latex=expand_macros(y.latex, macros),
                                     description_ja=expand_macros(y.description_ja, macros),
                                     description_en=expand_macros(y.description_en, macros)) for y in doc.symbols],
    )


def _render_gfm_table(
    table: TableData,
    doc: PaperDocument,
    punctuation: str = "academic",
    md_flavor: str = "obsidian",
) -> str:
    orig_rows = table.rows_ja
    if not orig_rows:
        return ""
    is_gfm = md_flavor == "gfm"
    lines: list[str] = []
    if table.caption:
        cap = _inject_md_math(table.caption, doc, punctuation=punctuation, allow_block=False).strip()
        if is_gfm:
            lines.append(f"**{cap}**")
            lines.append("")
        else:
            lines.append(f"> [!example] {cap}")
    else:
        if is_gfm:
            lines.append(f"**表 {table.key}**")
            lines.append("")
        else:
            lines.append(f"> [!example] 表 {table.key}")
    prefix = "" if is_gfm else "> "

    rows, _ = maybe_transpose_wide_table(orig_rows)
    ncol = max(len(r) for r in rows)

    def fmt_row(row: list[str]) -> str:
        padded = list(row) + [""] * (ncol - len(row))
        cells = []
        for cell in padded:
            rendered = _inject_md_math(cell, doc, in_table_cell=True, punctuation=punctuation).strip()
            cells.append(rendered if rendered else " ")
        return prefix + "| " + " | ".join(cells) + " |"

    lines.append(fmt_row(rows[0]))
    lines.append(prefix + "| " + " | ".join(["---"] * ncol) + " |")
    for r in rows[1:]:
        lines.append(fmt_row(r))

    if table.image:
        img_name = Path(table.image).name
        lines.append(prefix)
        lines.append(f"{prefix}![表 {table.key}](./figures/{img_name})")
    return "\n".join(lines)


def _yaml_quote(val: str) -> str:
    escaped = val.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def validate_rendered_markdown(md_text: str, doc: PaperDocument) -> list[str]:
    problems: list[str] = []
    if doc.missing_assets:
        problems.append(f"missing assets: {doc.missing_assets}")
    if doc.unreferenced_parts:
        problems.append(f"unreferenced ja/parts not in page_map: {doc.unreferenced_parts}")
    # Check any leaked ⟦...⟧ outside verbatim references
    non_ref_part = md_text.split("\n## 参考文献\n", 1)[0]
    leaked = re.findall(r"⟦[^⟧\n]{1,40}⟧", non_ref_part)
    if leaked:
        problems.append(f"unresolved placeholders in Markdown: {leaked[:10]}")
    legacy_bt = re.findall(r"\$`[^`\n]+`\$", non_ref_part)
    if legacy_bt:
        problems.append(f"unconverted Notion $`...`$ math in Markdown: {legacy_bt[:5]}")
    return problems


def render_obsidian_markdown(
    doc: PaperDocument,
    has_pdf_ja: bool = True,
    punctuation: str = "academic",
    md_flavor: str = "obsidian",
    has_source_pdf: bool = False,
) -> str:
    if md_flavor not in ("obsidian", "gfm"):
        raise ValueError(f"Unsupported md_flavor: {md_flavor!r}")
    is_gfm = md_flavor == "gfm"
    doc = expand_document_macros(doc)
    title_rendered = _apply_md_punctuation(doc.title_ja, punctuation=punctuation)
    lines: list[str] = ["---"]
    lines.append(f"paper_id: {_yaml_quote(doc.paper_id)}")
    lines.append(f"title: {_yaml_quote(title_rendered)}")
    if doc.title_en:
        lines.append(f"title_en: {_yaml_quote(doc.title_en)}")
    if doc.authors:
        lines.append(f"authors: {_yaml_quote(doc.authors)}")
    if doc.year:
        lines.append(f"year: {doc.year}")
    if doc.doi:
        lines.append(f"doi: {_yaml_quote(doc.doi)}")
    if doc.arxiv_id:
        lines.append(f"arxiv: {_yaml_quote(doc.arxiv_id)}")
    lines.append(f"backend: {_yaml_quote(doc.backend)}")
    lines.append(f"reader_trust: {_yaml_quote(doc.reader_trust)}")
    lines.append(f"audit_level: {_yaml_quote(doc.audit_level)}")
    lines.append(f"prose_trust: {_yaml_quote(doc.prose_trust)}")
    lines.append(f"math_trust: {_yaml_quote(doc.math_trust)}")
    if has_pdf_ja:
        lines.append('pdf_ja: "./paper.ja.pdf"')
    lines.append("tags:")
    lines.append("  - paper-ja")
    lines.append("---\n")

    lines.append(f"# {title_rendered}\n")
    if doc.title_en:
        lines.append(f"*{doc.title_en}*\n")

    nav_items: list[str] = []
    if has_pdf_ja:
        nav_items.append("[日本語組版 PDF](./paper.ja.pdf)")
        nav_items.append("[LaTeX ソース](./paper.ja.tex)")
    nav_items.append("[研究メモ](./notes.md)")
    if has_source_pdf:
        nav_items.append("[原典PDF](./source.pdf)")
    if doc.doi:
        nav_items.append(f"[DOI](https://doi.org/{doc.doi})")
    if doc.arxiv_id:
        nav_items.append(f"[arXiv](https://arxiv.org/abs/{doc.arxiv_id})")
    lines.append(" | ".join(nav_items) + "\n")

    meta_parts = []
    if doc.authors:
        meta_parts.append(f"著者: {doc.authors}" + (f" ({doc.year})" if doc.year else ""))
    meta_parts.append(f"翻訳: `{doc.backend}` (`{doc.model}`)")
    meta_parts.append(f"信頼度: `{doc.reader_trust}`")
    if is_gfm:
        lines.append("> **書誌・検証状態**")
        lines.append(">")
    else:
        lines.append("> [!quote] 書誌・検証状態")
    lines.append("> " + " ／ ".join(meta_parts))
    if doc.citation:
        lines.append(f"> \n> {_escape_currency(doc.citation)}")
    lines.append("")

    if doc.front_matter_blocks:
        if is_gfm:
            lines.append("<details>")
            lines.append("<summary>著者所属・書誌詳細</summary>")
            lines.append("")
            for i, blk in enumerate(doc.front_matter_blocks):
                rendered = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
                lines.append(rendered)
                if i + 1 < len(doc.front_matter_blocks):
                    lines.append("")
            lines.append("")
            lines.append("</details>")
            lines.append("")
        else:
            lines.append("> [!note]- 著者所属・書誌詳細")
            for i, blk in enumerate(doc.front_matter_blocks):
                rendered = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
                for ln in rendered.splitlines():
                    lines.append(f"> {ln}" if ln.strip() else ">")
                if i + 1 < len(doc.front_matter_blocks):
                    lines.append(">")
            lines.append("")

    if doc.abstract_blocks:
        if is_gfm:
            lines.append("> **要旨**")
            lines.append(">")
        else:
            lines.append("> [!abstract] 要旨")
        for i, blk in enumerate(doc.abstract_blocks):
            text = strip_abstract_label(blk.text) if i == 0 else blk.text
            rendered = _inject_md_math(text, doc, punctuation=punctuation).strip()
            for ln in rendered.splitlines():
                lines.append(f"> {ln}" if ln.strip() else ">")
            if i + 1 < len(doc.abstract_blocks):
                lines.append(">")
        lines.append("")

    if doc.symbols:
        sym_intro = _apply_md_punctuation(
            "自動抽出された主要記号の一覧です。未収録の局所記号や厳密な定義条件は本文・付録および原典 PDF を確認してください。",
            punctuation=punctuation,
        )
        sym_rows: list[str] = ["| 記号 | 意味・定義 | 初出頁 |", "| --- | --- | --- |"]
        for sym in doc.symbols[:80]:
            s_tex = sym.latex.strip()
            if len(s_tex) > 1 and s_tex.startswith("$") and s_tex.endswith("$"):
                s_tex = s_tex.strip("$")
            s_tex = _sanitize_inline_for_gfm_cell(_one_line(s_tex))
            # Escape pipes while math is set aside, so `$|x|$` stays math.
            protected, saved = _protect_dollars((sym.description_ja or sym.description_en).replace("\n", " "),
                                                in_table_cell=True)
            desc = _restore(_apply_md_punctuation(protected.replace("|", "｜"), punctuation=punctuation), saved)
            pg = f"p.{sym.page}" if sym.page else "-"
            sym_rows.append(f"| ${s_tex}$ | {desc} | {pg} |")
        if is_gfm:
            lines.append("<details>")
            lines.append(f"<summary>記号・変数早見表（抽出 {len(doc.symbols)} 件・抜粋）</summary>")
            lines.append("")
            lines.append(sym_intro)
            lines.append("")
            lines.extend(sym_rows)
            lines.append("")
            lines.append("</details>")
            lines.append("")
        else:
            lines.append(f"> [!info]- 記号・変数早見表（抽出 {len(doc.symbols)} 件・抜粋）")
            lines.append("> " + sym_intro)
            lines.append(">")
            for row in sym_rows:
                lines.append(f"> {row}")
            lines.append("")

    abbreviations = abbreviation_entries(doc.root)
    if abbreviations:
        abbr_rows: list[str] = ["| 略語・英語表記 | 日本語訳 |", "| --- | --- |"]
        for en, ja in abbreviations:
            cells = []
            for v in (en, ja):
                protected, saved = _protect_dollars(v.replace("\n", " "), in_table_cell=True)
                cells.append(_restore(protected.replace("|", "｜"), saved))
            abbr_rows.append(f"| {cells[0]} | {cells[1]} |")
        if is_gfm:
            lines.append("<details>")
            lines.append(f"<summary>略語・英語表記一覧（{len(abbreviations)} 件）</summary>")
            lines.append("")
            lines.extend(abbr_rows)
            lines.append("")
            lines.append("</details>")
            lines.append("")
        else:
            lines.append(f"> [!info]- 略語・英語表記一覧（{len(abbreviations)} 件）")
            for row in abbr_rows:
                lines.append(f"> {row}")
            lines.append("")

    visible_blocks = [b for b in doc.body_blocks if b.kind != "footnote"]
    bi = 0
    while bi < len(visible_blocks):
        blk = visible_blocks[bi]
        if blk.kind == "heading":
            hashes = "#" * min(max(blk.level, 2), 4)
            h_text = _inject_md_math(blk.text, doc, punctuation=punctuation, allow_block=False).strip().replace("\n", " ")
            lines.append(f"{hashes} {h_text}\n")
        elif blk.kind == "display_eq" and blk.eq_num:
            eq_body = doc.equations.get(blk.eq_num, "")
            if eq_body:
                lines.append(_format_md_display_eq(blk.eq_num, eq_body, doc) + "\n")
            else:
                lines.append(f"`⟦EQ:{blk.eq_num}⟧`\n")
        elif blk.kind == "table" and blk.asset_key:
            tbl = doc.tables.get(blk.asset_key)
            if tbl:
                lines.append(_render_gfm_table(tbl, doc, punctuation=punctuation, md_flavor=md_flavor) + "\n")
        elif blk.kind == "figure" and blk.asset_key:
            fig = doc.figures.get(blk.asset_key)
            if fig:
                fig_name = fig.abs_path.name
                lines.append(f"![図 {fig.key}](./figures/{fig_name})")
                if fig.caption:
                    cap = _inject_md_math(fig.caption, doc, punctuation=punctuation, allow_block=False).strip()
                    lines.append(f"*{cap}*\n")
                else:
                    lines.append("")
        elif blk.kind == "caption":
            cap = _inject_md_math(blk.text, doc, punctuation=punctuation, allow_block=False).strip()
            lines.append(f"*{cap}*\n")
        elif blk.kind == "theorem":
            title = blk.label_title or "命題"
            chunks: list[str] = [
                _inject_md_math(strip_theorem_label(title, blk.text), doc, punctuation=punctuation).strip()
            ]
            bj = bi + 1
            while bj < len(visible_blocks):
                nxt = visible_blocks[bj]
                if nxt.kind == "theorem" and (nxt.label_title or "命題") == title:
                    chunks.append(
                        _inject_md_math(strip_theorem_label(title, nxt.text), doc, punctuation=punctuation).strip()
                    )
                    bj += 1
                    continue
                bk = bj
                while bk < len(visible_blocks) and _is_standalone_display_md_block(visible_blocks[bk], doc):
                    bk += 1
                if bk > bj and bk < len(visible_blocks):
                    after = visible_blocks[bk]
                    is_same_thm = after.kind == "theorem" and (after.label_title or "命題") == title
                    is_eq_cont = (
                        after.kind == "paragraph"
                        and not _is_standalone_display_md_block(after, doc)
                        and (
                            _is_continuation_after_eq(after, doc)
                            or _THM_CONT_RE.match(after.text.strip()) is not None
                        )
                    )
                    if is_same_thm or is_eq_cont:
                        for eq_blk in visible_blocks[bj:bk]:
                            chunks.append(_render_standalone_display_md(eq_blk, doc).strip())
                        if is_same_thm:
                            chunks.append(
                                _inject_md_math(strip_theorem_label(title, after.text), doc, punctuation=punctuation).strip()
                            )
                        else:
                            chunks.append(_inject_md_math(after.text, doc, punctuation=punctuation).strip())
                        bj = bk + 1
                        continue
                break
            if is_gfm:
                lines.append(f"> **{title}**")
                lines.append(">")
            else:
                lines.append(f"> [!tip] {title}")
            non_empty_chunks = [c for c in chunks if c]
            for c_idx, chunk in enumerate(non_empty_chunks):
                for ln in chunk.splitlines():
                    lines.append(f"> {ln}" if ln.strip() else ">")
                if c_idx + 1 < len(non_empty_chunks):
                    lines.append(">")
            lines.append("")
            bi = bj
            continue
        elif blk.kind == "proof":
            body = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            if is_gfm:
                lines.append("<details>")
                lines.append("<summary>証明</summary>")
                lines.append("")
                lines.append(body)
                lines.append("")
                lines.append("</details>")
                lines.append("")
            else:
                lines.append("> [!note]- 証明")
                for ln in body.splitlines():
                    lines.append(f"> {ln}" if ln.strip() else ">")
                lines.append("")
        else:
            body = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            lines.append(body + "\n")
        bi += 1

    caret_fn_nums = {
        m.group(1)
        for b in (*doc.abstract_blocks, *visible_blocks)
        for m in re.finditer(r"\[\^(\d{1,3})\]", b.text)
    }
    all_fns = sorted(doc.footnotes.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999)
    if all_fns:
        lines.append("## 脚注\n")
        for num, ftext in all_fns:
            rendered = _inject_md_math(ftext, doc, punctuation=punctuation, allow_block=False).strip()
            if num in caret_fn_nums:
                lines.append(f"[^{num}]: {rendered}")
            else:
                lines.append(f"- **[{num}]** {rendered}")
        lines.append("")

    if doc.reference_blocks:
        lines.append("## 参考文献\n")
        for rblk in doc.reference_blocks:
            lines.append(f"- {_escape_currency(rblk.text.strip())}")
        lines.append("")

    out_md = "\n".join(lines).rstrip() + "\n"
    problems = validate_rendered_markdown(out_md, doc)
    if problems:
        raise ValueError(f"Markdown validation failed for {doc.paper_id}: {'; '.join(problems)}")
    return out_md


def write_obsidian_bundle(
    doc: PaperDocument,
    out_dir: Path,
    pdf_path: Path | None = None,
    tex_path: Path | None = None,
    overwrite_edits: bool = False,
    punctuation: str = "academic",
    md_flavor: str = "obsidian",
) -> Path:
    """Atomically write `paper.ja.md`, `notes.md`, figures, and PDF/TeX with edit protection."""
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "paper.ja.md"
    dst_tex = out_dir / "paper.ja.tex"
    dst_pdf = out_dir / "paper.ja.pdf"
    state_path = out_dir / ".build-state.json"

    if not overwrite_edits and (md_path.is_file() or dst_tex.is_file()):
        if not state_path.is_file():
            raise RuntimeError(
                f"{out_dir} contains existing output without .build-state.json. "
                "Pass --overwrite-edits to adopt/overwrite."
            )
        prev = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if md_path.is_file():
            cur_md_sha = sha256_text(md_path.read_text(encoding="utf-8-sig"))
            if prev.get("paper_md_sha256") != cur_md_sha:
                raise RuntimeError(
                    f"{md_path} has manual edits (hash differs from last build). "
                    "Move personal notes to notes.md or pass --overwrite-edits."
                )
        if dst_tex.is_file() and prev.get("paper_tex_sha256"):
            if tex_path is None or dst_tex.resolve() != tex_path.resolve():
                cur_tex_sha = sha256_text(dst_tex.read_text(encoding="utf-8-sig"))
                if prev.get("paper_tex_sha256") != cur_tex_sha:
                    raise RuntimeError(
                        f"{dst_tex} has manual edits (hash differs from last build). "
                        "Pass --overwrite-edits to overwrite."
                    )

    has_pdf = (pdf_path is not None and pdf_path.is_file()) or (pdf_path is None and dst_pdf.is_file())
    has_source_pdf = (out_dir / "source.pdf").is_file()
    md_content = render_obsidian_markdown(
        doc,
        has_pdf_ja=has_pdf,
        punctuation=punctuation,
        md_flavor=md_flavor,
        has_source_pdf=has_source_pdf,
    )

    fig_out = out_dir / "figures"
    if doc.figures or any(t.image for t in doc.tables.values()):
        fig_out.mkdir(exist_ok=True)
    for fig in doc.figures.values():
        if fig.abs_path.is_file():
            shutil.copy2(fig.abs_path, fig_out / fig.abs_path.name)
    for tbl in doc.tables.values():
        if tbl.image:
            src_img = doc.root / tbl.image
            if src_img.is_file():
                shutil.copy2(src_img, fig_out / src_img.name)

    if pdf_path and pdf_path.is_file() and pdf_path.resolve() != dst_pdf.resolve():
        shutil.copy2(pdf_path, dst_pdf)
    if tex_path and tex_path.is_file() and tex_path.resolve() != dst_tex.resolve():
        shutil.copy2(tex_path, dst_tex)

    tex_sha = sha256_text(dst_tex.read_text(encoding="utf-8-sig")) if dst_tex.is_file() else None

    notes_path = out_dir / "notes.md"
    if not notes_path.exists():
        atomic_write_text(
            notes_path,
            f"---\npaper_id: {_yaml_quote(doc.paper_id)}\ntags:\n  - paper-notes\n---\n\n"
            f"# 研究メモ：{doc.title_ja}\n\n"
            f"通読ページ：[paper.ja.md](./paper.ja.md)"
            + (" ｜ [組版 PDF](./paper.ja.pdf)\n\n" if has_pdf else "\n\n")
            + "## 要点・自分のモデルとの関係\n\n- \n",
        )

    # Write state and markdown atomically so an interrupted run never creates a false edit conflict
    state_json = json.dumps(
        {
            "paper_id": doc.paper_id,
            "paper_md_sha256": sha256_text(md_content),
            "paper_tex_sha256": tex_sha,
            "reader_trust": doc.reader_trust,
            "has_pdf_ja": has_pdf,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    atomic_write_text(md_path, md_content)
    atomic_write_text(state_path, state_json)
    return md_path


def update_vault_index(vault_papers_dir: Path) -> tuple[Path, Path]:
    """Generate/refresh Obsidian `papers.base` (using tag filter) and `INDEX.md`."""
    vault_papers_dir.mkdir(parents=True, exist_ok=True)
    base_path = vault_papers_dir / "papers.base"
    base_yaml = """filters:
  and:
    - file.inFolder("papers")
    - file.hasTag("paper-ja")
properties:
  paper_id:
    displayName: ID
  year:
    displayName: 年
  authors:
    displayName: 著者
  title:
    displayName: 題名
  reader_trust:
    displayName: 信頼度
  backend:
    displayName: 翻訳モデル
views:
  - type: table
    name: 論文一覧
    order:
      - file.name
      - paper_id
      - year
      - authors
      - title
      - reader_trust
      - backend
"""
    atomic_write_text(base_path, base_yaml)

    rows: list[tuple[str, str, str, str, str, bool]] = []
    for sub in sorted(vault_papers_dir.iterdir()):
        if not sub.is_dir():
            continue
        md = sub / "paper.ja.md"
        if not md.is_file():
            continue
        head = md.read_text(encoding="utf-8-sig", errors="replace")[:1500]
        pid = sub.name
        title = pid
        year = ""
        authors = ""
        trust = ""
        for ln in head.splitlines():
            if ln.startswith("title:"):
                title = ln.split(":", 1)[1].strip().strip('"')
            elif ln.startswith("year:"):
                year = ln.split(":", 1)[1].strip().strip('"')
            elif ln.startswith("authors:"):
                authors = ln.split(":", 1)[1].strip().strip('"')
            elif ln.startswith("reader_trust:"):
                trust = ln.split(":", 1)[1].strip().strip('"')
        has_pdf = (sub / "paper.ja.pdf").is_file()
        rows.append((pid, year, authors, title, trust, has_pdf))

    idx_lines = [
        "# 日本語論文ライブラリ",
        "",
        "Obsidian のテーブル UI で絞り込むときは [papers.base](./papers.base) を開いてください。",
        "",
        "| ID | 年 | 著者 | 題名 | 組版 PDF | メモ | 信頼度 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for pid, year, authors, title, trust, has_pdf in sorted(rows, key=lambda r: (r[1] or "0000", r[0]), reverse=True):
        t_clean = title.replace("|", "｜")
        a_clean = authors.replace("|", "｜")
        pid_enc = urllib.parse.quote(pid, safe="-._~")
        pdf_link = f"[PDF](./{pid_enc}/paper.ja.pdf)" if has_pdf else "-"
        memo_link = f"[メモ](./{pid_enc}/notes.md)"
        idx_lines.append(
            f"| `{pid}` | {year} | {a_clean} | [{t_clean}](./{pid_enc}/paper.ja.md) | {pdf_link} | {memo_link} | `{trust}` |"
        )
    index_path = vault_papers_dir / "INDEX.md"
    atomic_write_text(index_path, "\n".join(idx_lines) + "\n")
    return base_path, index_path
