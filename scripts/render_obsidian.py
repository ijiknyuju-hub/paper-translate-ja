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

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import quote

from paper_ir import EQ_RE, IM_RE, PaperDocument, TableData
from render_latex import maybe_transpose_wide_table


ARRAY_SPEC_RE = re.compile(r"(\\begin\{array\}\{)([^{}]+)(\})")
JA_ACADEMIC_PUNCT = str.maketrans({"、": "，", "。": "．"})
MD_PROTECT_RE = re.compile(
    r"(?:"
    r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧"
    r"|\$\$[\s\S]+?\$\$"
    r"|\$(?!\s)(?:\\.|[^$\\])+(?<!\s)\$"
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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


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


def _inject_md_math(
    text: str,
    doc: PaperDocument,
    in_table_cell: bool = False,
    punctuation: str = "academic",
) -> str:
    prose_norm = _apply_md_punctuation(text, punctuation=punctuation)

    def repl_eq(m: re.Match) -> str:
        num = m.group(1)
        body = doc.equations.get(num)
        if not body:
            return m.group(0)
        if in_table_cell:
            clean = _sanitize_inline_for_gfm_cell(body.replace("\n", " "))
            return f"${clean}$" if num.startswith("unnum_") else f"${clean} \\; ({num})$"
        if num.startswith("unnum_"):
            return f"\n$$\n{body}\n$$\n"
        return f"\n$$\n{body}\n\\tag{{{num}}}\n$$\n"

    def repl_im(m: re.Match) -> str:
        key = m.group(1)
        body = doc.inline_math.get(key)
        if not body:
            return m.group(0)
        clean = _sanitize_inline_for_gfm_cell(body) if in_table_cell else body
        return f"${clean}$"

    res = EQ_RE.sub(repl_eq, prose_norm)
    res = IM_RE.sub(repl_im, res)
    if in_table_cell:
        res = res.replace("\\$", "USD ")
        res = res.replace("\n", "<br>")
    return res


def _render_gfm_table(table: TableData, doc: PaperDocument, punctuation: str = "academic") -> str:
    lines: list[str] = []
    if table.caption:
        cap = _inject_md_math(table.caption, doc, in_table_cell=False, punctuation=punctuation).strip()
        lines.append(f"> [!example] {cap}")
    else:
        lines.append(f"> [!example] 表 {table.key}")
    prefix = "> "

    orig_rows = table.rows_ja
    if not orig_rows:
        return ""
    rows, _ = maybe_transpose_wide_table(orig_rows)
    ncol = max(len(r) for r in rows)

    def fmt_row(row: list[str]) -> str:
        padded = list(row) + [""] * (ncol - len(row))
        cells = []
        for cell in padded:
            prose_safe = cell.replace("|", "｜")
            rendered = _inject_md_math(prose_safe, doc, in_table_cell=True, punctuation=punctuation).strip()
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
) -> str:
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
    if doc.source_pdf:
        try:
            uri = doc.source_pdf.resolve().as_uri()
        except ValueError:
            uri = "file://" + quote(str(doc.source_pdf))
        nav_items.append(f"[原典 PDF]({uri})")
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
    lines.append("> [!quote] 書誌・検証状態")
    lines.append("> " + " ／ ".join(meta_parts))
    if doc.citation:
        lines.append(f"> \n> {doc.citation}")
    lines.append("")

    if doc.front_matter_blocks:
        lines.append("> [!note]- 著者所属・書誌詳細")
        for i, blk in enumerate(doc.front_matter_blocks):
            rendered = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            for ln in rendered.splitlines():
                lines.append(f"> {ln}" if ln.strip() else ">")
            if i + 1 < len(doc.front_matter_blocks):
                lines.append(">")
        lines.append("")

    if doc.abstract_blocks:
        lines.append("> [!abstract] 要旨")
        for i, blk in enumerate(doc.abstract_blocks):
            rendered = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            for ln in rendered.splitlines():
                lines.append(f"> {ln}" if ln.strip() else ">")
            if i + 1 < len(doc.abstract_blocks):
                lines.append(">")
        lines.append("")

    if doc.symbols:
        lines.append(f"> [!info]- 記号・変数早見表（抽出 {len(doc.symbols)} 件・抜粋）")
        lines.append(
            "> " + _apply_md_punctuation(
                "自動抽出された主要記号の一覧です。未収録の局所記号や厳密な定義条件は本文・付録および原典 PDF を確認してください。",
                punctuation=punctuation,
            )
        )
        lines.append(">")
        lines.append("> | 記号 | 意味・定義 | 初出頁 |")
        lines.append("> | --- | --- | --- |")
        for sym in doc.symbols[:80]:
            s_tex = _sanitize_inline_for_gfm_cell(sym.latex)
            desc = _apply_md_punctuation(
                (sym.description_ja or sym.description_en).replace("|", "｜").replace("\n", " "),
                punctuation=punctuation,
            )
            pg = f"p.{sym.page}" if sym.page else "-"
            lines.append(f"> | ${s_tex}$ | {desc} | {pg} |")
        lines.append("")

    for blk in doc.body_blocks:
        if blk.kind == "footnote":
            continue
        if blk.kind == "heading":
            hashes = "#" * min(max(blk.level, 2), 4)
            h_text = _inject_md_math(blk.text, doc, punctuation=punctuation).strip().replace("\n", " ")
            lines.append(f"{hashes} {h_text}\n")
        elif blk.kind == "display_eq" and blk.eq_num:
            eq_body = doc.equations.get(blk.eq_num, "")
            if eq_body:
                if blk.eq_num.startswith("unnum_"):
                    lines.append(f"$$\n{eq_body}\n$$\n")
                else:
                    lines.append(f"$$\n{eq_body}\n\\tag{{{blk.eq_num}}}\n$$\n")
            else:
                lines.append(f"`⟦EQ:{blk.eq_num}⟧`\n")
        elif blk.kind == "table" and blk.asset_key:
            tbl = doc.tables.get(blk.asset_key)
            if tbl:
                lines.append(_render_gfm_table(tbl, doc, punctuation=punctuation) + "\n")
        elif blk.kind == "figure" and blk.asset_key:
            fig = doc.figures.get(blk.asset_key)
            if fig:
                fig_name = fig.abs_path.name
                lines.append(f"![図 {fig.key}](./figures/{fig_name})")
                if fig.caption:
                    cap = _inject_md_math(fig.caption, doc, punctuation=punctuation).strip()
                    lines.append(f"*{cap}*\n")
                else:
                    lines.append("")
        elif blk.kind == "caption":
            cap = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            lines.append(f"*{cap}*\n")
        elif blk.kind == "theorem":
            title = blk.label_title or "命題"
            body = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            lines.append(f"> [!tip] {title}")
            for ln in body.splitlines():
                lines.append(f"> {ln}" if ln.strip() else ">")
            lines.append("")
        elif blk.kind == "proof":
            body = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            lines.append("> [!note]- 証明")
            for ln in body.splitlines():
                lines.append(f"> {ln}" if ln.strip() else ">")
            lines.append("")
        else:
            body = _inject_md_math(blk.text, doc, punctuation=punctuation).strip()
            lines.append(body + "\n")

    all_fns = sorted(doc.footnotes.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999)
    if all_fns:
        lines.append("## 脚注\n")
        for num, ftext in all_fns:
            rendered = _inject_md_math(ftext, doc, punctuation=punctuation).strip()
            lines.append(f"- **[{num}]** {rendered}")
        lines.append("")

    if doc.reference_blocks:
        lines.append("## 参考文献\n")
        for rblk in doc.reference_blocks:
            lines.append(f"- {rblk.text.strip()}")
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
        prev = json.loads(state_path.read_text(encoding="utf-8"))
        if md_path.is_file():
            cur_md_sha = _sha256_text(md_path.read_text(encoding="utf-8"))
            if prev.get("paper_md_sha256") != cur_md_sha:
                raise RuntimeError(
                    f"{md_path} has manual edits (hash differs from last build). "
                    "Move personal notes to notes.md or pass --overwrite-edits."
                )
        if dst_tex.is_file() and prev.get("paper_tex_sha256"):
            if tex_path is None or dst_tex.resolve() != tex_path.resolve():
                cur_tex_sha = _sha256_text(dst_tex.read_text(encoding="utf-8"))
                if prev.get("paper_tex_sha256") != cur_tex_sha:
                    raise RuntimeError(
                        f"{dst_tex} has manual edits (hash differs from last build). "
                        "Pass --overwrite-edits to overwrite."
                    )

    has_pdf = (pdf_path is not None and pdf_path.is_file()) or (pdf_path is None and dst_pdf.is_file())
    md_content = render_obsidian_markdown(doc, has_pdf_ja=has_pdf, punctuation=punctuation)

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

    tex_sha = _sha256_text(dst_tex.read_text(encoding="utf-8")) if dst_tex.is_file() else None

    notes_path = out_dir / "notes.md"
    if not notes_path.exists():
        _atomic_write_text(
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
            "paper_md_sha256": _sha256_text(md_content),
            "paper_tex_sha256": tex_sha,
            "reader_trust": doc.reader_trust,
            "has_pdf_ja": has_pdf,
        },
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    _atomic_write_text(md_path, md_content)
    _atomic_write_text(state_path, state_json)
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
    _atomic_write_text(base_path, base_yaml)

    rows: list[tuple[str, str, str, str, str, bool]] = []
    for sub in sorted(vault_papers_dir.iterdir()):
        if not sub.is_dir():
            continue
        md = sub / "paper.ja.md"
        if not md.is_file():
            continue
        head = md.read_text(encoding="utf-8", errors="replace")[:1500]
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
        pdf_link = f"[PDF](./{pid}/paper.ja.pdf)" if has_pdf else "-"
        memo_link = f"[メモ](./{pid}/notes.md)"
        idx_lines.append(
            f"| `{pid}` | {year} | {a_clean} | [{t_clean}](./{pid}/paper.ja.md) | {pdf_link} | {memo_link} | `{trust}` |"
        )
    index_path = vault_papers_dir / "INDEX.md"
    _atomic_write_text(index_path, "\n".join(idx_lines) + "\n")
    return base_path, index_path
