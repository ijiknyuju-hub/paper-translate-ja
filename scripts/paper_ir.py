#!/usr/bin/env python3
"""Unified Intermediate Representation (Paper IR) loader for paper translation v2.

Supports both:
1. New v2 papers with `meta/structure.json` preserving block kinds (heading, theorem,
   proof, caption, footnote, list, display, paragraph).
2. Existing `papers-ja` manuscripts (34+ papers) including legacy inline `$` / `$`...`$`
   syntax, `fig1.png` / `fig-1.png` naming, Roman numeral headings (`I. はじめに`),
   and provenance-derived `reader_trust` (preventing unaudited v2 translations from
   inheriting stale `high` trust labels).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import csv
import io
import json
from pathlib import Path
import re
from typing import Any

from common import extract_cell_math_spans, find_source_pdf, sha256_file, strip_cell_math_spans, sub_cell_math_spans


EQ_RE = re.compile(r"⟦EQ:([A-Za-z0-9._-]+)⟧")
IM_RE = re.compile(r"⟦IM:([A-Za-z0-9._-]+)⟧")
ASSET_STANDALONE_RE = re.compile(r"^⟦(TABLE|FIG):([A-Za-z0-9._-]+)⟧$")
ASSET_ANY_RE = re.compile(r"⟦(TABLE|FIG):([A-Za-z0-9._-]+)⟧")
REF_STEM_RE = re.compile(r"(?:^|[-_])(?:references?|refs?|bibliography)(?:$|[-_])", re.I)

# Supports Arabic ("1. はじめに", "3.1.2 ..."), Appendix sub ("B.2 ケースII"), Roman ("I. はじめに"), "第1節", "付録A"
HEADING_NUM_JA = re.compile(
    r"^(?:第\s*(\d+)\s*節|((?:\d+(?:\.\d+)*)|(?:[A-Z]\.\d+(?:\.\d+)*))\.?\s+\S|([IVX]{1,5})\.\s+\S|"
    r"付録\s*([A-Z0-9]+)(?:[\s　:：.．]|$)|参考文献(?:（原文）)?$|謝辞$|要旨$|概要$)"
)
INTRO_START_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:1\.?\s*(?:はじめに|序論|緒言|Introduction)|I\.\s*(?:はじめに|序論|Introduction)|第\s*1\s*節)",
    re.I,
)
_THM_PARTICLE_FORBID = (
    r"(?:は|が|に|で|を|と(?!くに|りわけ|きには|きは|き[、，\s　])|の|も(?!し|ちろん|っとも)|や|へ|より|から|まで|では|には|とは|において|における|"
    r"について|による|によって|に関して|に対する|および|及び|または|、|，)"
)
_THM_TITLE_PARENS = r"(?:（(?:[^（）\n]|（[^（）\n]*）){1,160}）|\((?:[^()\n]|\([^()\n]*\)){1,160}\))"
THEOREM_JA = re.compile(
    r"^(命題|定理|補題|系|仮定|定義|注釈|備考|注|例)(?:"
    r"\s*([A-Z](?:[.．]\d+)+[a-z]?|[A-Z]?\d+(?:[.．]\d+)*[a-z]?|(?-i:[IVXL]+))(?![A-Za-z0-9]|[.．]\d)"
    rf"(?:[.．:：](?!\d)|\s*{_THM_TITLE_PARENS}(?![\s　]*{_THM_PARTICLE_FORBID})|\s*$"
    rf"|[\s　]+(?!{_THM_PARTICLE_FORBID}|{_THM_TITLE_PARENS}[\s　]*{_THM_PARTICLE_FORBID}))"
    rf"|(?![\s　]*(?:\d|[A-Z][.．]\d|[A-Z]\d|[A-Z]\b|[IVXL]+\b))(?:[.．:：](?!\d)|\s*{_THM_TITLE_PARENS}(?![\s　]*{_THM_PARTICLE_FORBID})|\s*$)"
    r")"
)
PROOF_JA = re.compile(r"^(証明)(?:[\s　.．。:：（(]| of |\S{0,15}の証明)")
CAPTION_JA = re.compile(
    r"^(?:図|表|Fig(?:ure)?\.?|Table)\s*([A-Z]?\d+(?:\.\d+)?(?!\.?\d)|(?-i:[IVXL]+)(?![A-Za-z]))"
    # untranslated prose such as `Figure 1 shows ...` is not a caption either
    r"(?!\s+(?-i:shows?|illustrates?|characteri[sz]es?|presents?|summari[sz]es?|depicts?|compares?|plots?|lists?|reports?|demonstrates?|gives?|displays?|indicates?|is|are|has|have|provides?|describes?|contains?)\b)"
    # `図 9 は，…` / `図 10 および…` is prose about a figure, not its caption
    r"(?:[.．:：—–-]|\s*$|[\s　]+(?!は|が|に|で|を|と|の|も|や|、|，|および|及び))", re.I
)
FOOTNOTE_JA = re.compile(r"^\[\^?(\d+)\]\s+(.+)$", re.S)
EXPLICIT_FOOTNOTE_JA = re.compile(r"^\[\^(\d+)\]\s+(.+)$", re.S)
BARE_FOOTNOTE_JA = re.compile(r"^\[(\d+)\]\s+(.+)$", re.S)
# In English prose, `[1] dismissed ...` or `[1] and [2] show ...` uses `[1]` as the grammatical subject (citation),
# whereas genuine English footnotes begin a new sentence/clause after `[1]` (capitalized word, quote, symbol, etc.).
_EN_SUBJECT_CITATION_RE = re.compile(r"^\[(\d+)\]\s+(?!https?://|www\.)(?:[a-z]|,\s*\[\d+\])")

_JA_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_EN_TABLE_CAP_PREFIX_RE = re.compile(
    r"^(?:TABLE|Table)\s+([IVXLCDM]+|[A-Z]?\d+(?:\.\d+)?)\s*([:.．：—–-])"
)
_EN_FIG_CAP_PREFIX_RE = re.compile(
    r"^(?:FIGURE|Figure|FIG\.?|Fig\.?)\s+([IVXLCDM]+|[A-Z]?\d+(?:\.\d+)?)\s*([:.．：—–-])"
)
_MODEL_LABEL_ROW_RE = re.compile(r"&?\s*\\text\{[^{}]+\}\s*(?:&\s*(?:\\q?quad)?)?")

LEGACY_BACKTICK_MATH_RE = re.compile(r"\$`([^`\n]+)`\$")
LEGACY_DISPLAY_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
# Inline $...$: require non-space boundaries, disallow crossing blank lines, and filter currency below


@dataclass(frozen=True)
class PaperLayout:
    """Canonical paths inside one paper folder."""
    root: Path

    sections = property(lambda self: self.root / "sections")
    ja_parts = property(lambda self: self.root / "ja/parts")
    figures = property(lambda self: self.root / "figures")
    rebuild = property(lambda self: self.root / "rebuild")
    meta = property(lambda self: self.root / "meta")
    scratch = property(lambda self: self.root / "_scratch")
    tables = property(lambda self: self.rebuild / "tables")
    tables_ja = property(lambda self: self.rebuild / "tables-ja")
    equations_json = property(lambda self: self.rebuild / "equations.json")
    inline_math_json = property(lambda self: self.rebuild / "inline-math.json")
    macros_tex = property(lambda self: self.rebuild / "macros.tex")
    symbols_json = property(lambda self: self.rebuild / "symbols.json")
    glossary_json = property(lambda self: self.rebuild / "glossary.json")
    status_md = property(lambda self: self.rebuild / "STATUS.md")
    page_map_json = property(lambda self: self.meta / "page_map.json")
    structure_json = property(lambda self: self.meta / "structure.json")
    audit_json = property(lambda self: self.meta / "audit.json")
    math_audit_json = property(lambda self: self.meta / "math_audit.json")
    paper_json = property(lambda self: self.meta / "paper.json")
    source_txt = property(lambda self: self.root / "SOURCE.txt")


@dataclass
class TableData:
    key: str
    rows_ja: list[list[str]]
    rows_en: list[list[str]] = field(default_factory=list)
    image: str | None = None
    caption: str | None = None


@dataclass
class FigureData:
    key: str
    rel_path: str
    abs_path: Path
    caption: str | None = None


@dataclass
class SymbolEntry:
    latex: str
    description_ja: str
    description_en: str = ""
    page: int | None = None


@dataclass
class Block:
    kind: str  # heading, paragraph, display_eq, table, figure, caption, footnote, theorem, proof, verbatim_ref
    text: str
    level: int = 2
    eq_num: str | None = None
    asset_key: str | None = None
    footnote_num: str | None = None
    label_title: str | None = None
    part_stem: str = ""
    para_index: int = 0


@dataclass
class PaperDocument:
    paper_id: str
    root: Path
    title_ja: str
    title_en: str
    authors: str
    year: str
    citation: str
    doi: str
    arxiv_id: str
    source_pdf: Path | None
    backend: str
    model: str
    reader_trust: str
    audit_level: str
    front_matter_blocks: list[Block]
    abstract_blocks: list[Block]
    body_blocks: list[Block]
    reference_blocks: list[Block]
    footnotes: dict[str, str]
    equations: dict[str, str]
    inline_math: dict[str, str]
    tables: dict[str, TableData]
    figures: dict[str, FigureData]
    symbols: list[SymbolEntry]
    missing_assets: list[str]
    unreferenced_parts: list[str]
    input_hashes: dict[str, str]
    prose_trust: str = "unverified"  # verified | ai_checked | stale | legacy | unverified
    math_trust: str = "unverified"  # verified | tex_source | stale | unverified
    equation_row_tags: dict[str, list[str]] = field(default_factory=dict)


_CARET_FN_RE = re.compile(r"\[\^(\d{1,3})\]")


def collect_caret_footnote_nums(doc: PaperDocument) -> set[str]:
    """All `[^n]` footnote numbers referenced anywhere in rendered prose, headers, captions, or table cells."""
    texts: list[str] = [doc.title_ja]
    for blk in (*doc.front_matter_blocks, *doc.abstract_blocks, *(b for b in doc.body_blocks if b.kind != "footnote")):
        texts.append(blk.text)
    for tbl in doc.tables.values():
        if tbl.caption:
            texts.append(tbl.caption)
        for row in tbl.rows_ja:
            for cell in row:
                texts.append(strip_cell_math_spans(cell))
    for fig in doc.figures.values():
        if fig.caption:
            texts.append(fig.caption)
    return {m.group(1) for t in texts if t for m in _CARET_FN_RE.finditer(t)}


def _split_top_level_rows(env_body: str) -> list[str]:
    """Split `align`/`gather` rows on `\\\\` outside nested `\\begin{...}...\\end{...}`."""
    rows: list[str] = []
    depth = 0
    i = 0
    start = 0
    while i < len(env_body):
        if env_body.startswith(r"\begin{", i):
            depth += 1
            i += 7
            continue
        if env_body.startswith(r"\end{", i):
            depth = max(0, depth - 1)
            i += 5
            continue
        if depth == 0 and env_body.startswith(r"\\", i):
            rows.append(env_body[start:i])
            i += 2
            if i < len(env_body) and env_body[i] == "*":
                i += 1
            while i < len(env_body) and env_body[i] in " \t":
                i += 1
            if i < len(env_body) and env_body[i] == "[":
                close = env_body.find("]", i)
                if close != -1:
                    i = close + 1
            start = i
            continue
        i += 1
    tail = env_body[start:].strip()
    if tail:
        rows.append(tail)
    return rows


def unwrap_outer_multirow(tex: str) -> tuple[str, list[str]] | None:
    """If `tex` is a single outer `\\begin{aligned|gathered}...\\end{...}`, return (env, top_level_rows)."""
    s = tex.strip()
    m = re.match(r"^\\begin\{(aligned|gathered)\}(?:\[(?:t|b|c)\])?", s)
    if not m:
        return None
    env = m.group(1)
    end_tok = rf"\end{{{env}}}"
    if not s.endswith(end_tok):
        return None
    inner = s[m.end():-len(end_tok)]
    depth = 0
    for tok in re.finditer(rf"\\(begin|end)\{{{env}\}}", inner):
        depth += 1 if tok.group(1) == "begin" else -1
        if depth < 0:
            return None
    if depth != 0:
        return None
    rows = [r.strip() for r in _split_top_level_rows(inner.strip())]
    return env, rows


def normalize_caption_label(text: str) -> str:
    """Normalize leading English `TABLE II:` / `Figure 1.` to `表 II:` / `図 1.` when Japanese text is present."""
    if not text or not _JA_CHAR_RE.search(text):
        return text
    s = text.strip()
    m = _EN_TABLE_CAP_PREFIX_RE.match(s)
    if m:
        return f"表 {m.group(1)}{m.group(2)}" + s[m.end():]
    m = _EN_FIG_CAP_PREFIX_RE.match(s)
    if m:
        return f"図 {m.group(1)}{m.group(2)}" + s[m.end():]
    return text


def _heading_number_and_level(title: str) -> tuple[str, int]:
    """Extract normalized section/appendix number token (e.g. '4.2', 'A', 'I') and heading level (2..4)."""
    s = re.sub(r"^§+\s*", "", title.strip())
    hm = HEADING_NUM_JA.match(s)
    if hm:
        if hm.group(1):
            return hm.group(1), 2
        if hm.group(2):
            num_str = hm.group(2)
            dots = num_str.count(".")
            return num_str, (2 if dots == 0 else (3 if dots == 1 else 4))
        if hm.group(3):
            return hm.group(3), 2
        if hm.group(4):
            return f"app:{hm.group(4)}", 2
    m_num = re.match(r"^((?:\d+(?:\.\d+)*)|(?:[A-Z]\.\d+(?:\.\d+)*))(?:\b|[.．:：\s])", s)
    if m_num:
        num_str = m_num.group(1)
        dots = num_str.count(".")
        return num_str, (2 if dots == 0 else (3 if dots == 1 else 4))
    return "", 2


def _norm_thm_label(s: str) -> str:
    cleaned = re.sub(r"[\s　]+", "", s.replace("．", ".").strip()).rstrip(".:：")
    return re.sub(r"^(?:注釈|備考)", "注", cleaned)


def _para_starts_with_label(para: str, lbl: str) -> bool:
    norm_lbl = _norm_thm_label(lbl)
    if not norm_lbl:
        return False
    m = THEOREM_JA.match(para.strip())
    if m:
        m_lbl = _norm_thm_label(m.group(1) + (m.group(2) or ""))
        if m_lbl == norm_lbl:
            return True
    norm_p = re.sub(r"[\s　]+", "", para.strip().replace("．", "."))
    if norm_p.startswith(norm_lbl):
        rest = norm_p[len(norm_lbl):]
        if not rest or (not rest[0].isalnum() and not (rest[0] == "." and len(rest) > 1 and rest[1].isdigit())):
            return True
    return False


def _is_theorem_heading_only(blk: Block) -> bool:
    if blk.kind != "theorem":
        return False
    rem = strip_theorem_label(blk.label_title or "", blk.text).strip().rstrip(".．:：。")
    if not rem:
        return True
    if (rem.startswith("（") and rem.endswith("）")) or (rem.startswith("(") and rem.endswith(")")):
        open_c, close_c = rem[0], rem[-1]
        depth = 0
        for idx, ch in enumerate(rem):
            if ch == open_c:
                depth += 1
            elif ch == close_c:
                depth -= 1
                if depth == 0:
                    return idx == len(rem) - 1
    return False


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


TABLE_TSV_RE = re.compile(r"^table(?:-|(?=\d))(.+)$")


def list_table_tsvs(directory: Path) -> list[Path]:
    """`table-<k>.tsv` and the legacy hyphenless `table<k>.tsv`."""
    return sorted(p for p in directory.glob("table*.tsv") if TABLE_TSV_RE.match(p.stem))


def table_key(stem: str) -> str:
    m = TABLE_TSV_RE.match(stem)
    return m.group(1) if m else stem


def is_reference_stem(stem: str, verbatim_stems: set[str]) -> bool:
    if stem in verbatim_stems:
        return True
    return REF_STEM_RE.search(stem) is not None


def _unwrap_math_dict(data: Any, wrapper_key: str) -> dict[str, str]:
    if isinstance(data, dict) and wrapper_key in data and isinstance(data[wrapper_key], dict):
        data = data[wrapper_key]
    if not isinstance(data, dict):
        return {}
    skip = {"unresolved", "not_tags", "image_tags", "notes", "meta", "version", "row_tags"}
    out: dict[str, str] = {}
    for k, v in data.items():
        if k in skip:
            continue
        if isinstance(v, str) and v.strip():
            body = v.strip()
            if body.startswith("$") and body.endswith("$") and not body.startswith("$$") and len(body) > 2:
                body = body[1:-1].strip()
            out[str(k)] = body
    return out


def _absorb_legacy_math(
    text: str,
    equations: dict[str, str],
    inline_math: dict[str, str],
    im_reverse: dict[str, str],
) -> str:
    """Normalize legacy `$`...`$`, `$$...$$`, and `$...$` into `⟦IM:...⟧` / `⟦EQ:...⟧`."""
    def reg_im(body: str) -> str:
        clean = body.strip()
        if not clean:
            return ""
        if clean not in im_reverse:
            idx = len(inline_math) + 1
            key = f"leg{idx:04d}"
            while key in inline_math:
                idx += 1
                key = f"leg{idx:04d}"
            inline_math[key] = clean
            im_reverse[clean] = key
        return f"⟦IM:{im_reverse[clean]}⟧"

    # 1. Notion inline math $`...`$
    out = LEGACY_BACKTICK_MATH_RE.sub(lambda m: reg_im(m.group(1)), text)

    # 2. Display $$...$$
    def repl_disp(m: re.Match) -> str:
        body = m.group(1).strip()
        tag_m = re.search(r"\\tag\*?\{([^{}]+)\}", body)
        if tag_m:
            num = tag_m.group(1).strip()
            clean_eq = re.sub(r"\\tag\*?\{[^{}]+\}", "", body).strip()
            equations.setdefault(num, clean_eq)
            return f"\n\n⟦EQ:{num}⟧\n\n"
        return "\n\n" + reg_im(rf"\displaystyle {body}") + "\n\n"

    out = LEGACY_DISPLAY_MATH_RE.sub(repl_disp, out)

    # 3. Standard inline $...$ (same scanner as table cells; a span never crosses a line)
    out = "\n".join(sub_cell_math_spans(line, lambda m: reg_im(m.group(0)[1:-1])) for line in out.split("\n"))
    return out


def _split_paragraphs_and_markers(text: str) -> list[str]:
    """Split text on blank lines and also detach inline-glued `⟦FIG:k⟧Caption...` markers."""
    raw_chunks = [c.strip() for c in re.split(r"\n\s*\n", text.strip()) if c.strip()]
    paras: list[str] = []
    for chunk in raw_chunks:
        if ASSET_STANDALONE_RE.match(chunk):
            paras.append(chunk)
            continue
        if ASSET_ANY_RE.search(chunk):
            parts = ASSET_ANY_RE.split(chunk)
            # split with 2 capture groups produces [before, kind1, key1, after1, kind2, key2, after2...]
            idx = 0
            while idx < len(parts):
                if idx % 3 == 0:
                    seg = parts[idx].strip()
                    if seg:
                        paras.append(seg)
                    idx += 1
                else:
                    kind, key = parts[idx], parts[idx + 1]
                    paras.append(f"⟦{kind}:{key}⟧")
                    idx += 2
        else:
            paras.append(chunk)
    return paras


def _parse_status_fields(status_path: Path) -> dict[str, str]:
    info: dict[str, str] = {}
    if not status_path.is_file():
        return info
    for line in status_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        m = re.match(r"^([a-zA-Z0-9_]+):\s*(.+)$", line.strip())
        if m:
            info[m.group(1).lower()] = m.group(2).strip()
    return info


def _clean_token(raw: str) -> str:
    # Strip trailing parenthetical notes in ASCII or fullwidth Japanese parentheses
    return re.split(r"[\s（(;；,、]", raw.strip())[0].strip()


def _extract_bib_fields(citation: str, status_info: dict[str, str], paper_id: str) -> tuple[str, str, str, str, str]:
    authors = status_info.get("intended_authors_year", "")
    title_en = status_info.get("intended_title", "")
    raw_doi = re.split(r"[（(;；]", status_info.get("intended_doi", ""), maxsplit=1)[0].strip()
    doi = "" if _clean_token(raw_doi).lower() in ("未記載", "なし", "無し", "未確認", "none", "n/a", "-") else raw_doi
    doi_m = re.search(r"(10\.\d{4,9}/[^\s,;）)]+)", doi or citation)
    doi_clean = doi_m.group(1).rstrip(".") if doi_m else ""

    arxiv_src = " ".join([
        status_info.get("intended_doi", ""),
        status_info.get("source_version", ""),
        citation,
    ])
    arxiv_m = re.search(r"arXiv:(\d{4}\.\d{4,5}(?:v\d+)?)", arxiv_src, re.I)
    arxiv_id = arxiv_m.group(1) if arxiv_m else ""

    year_m = re.search(r"(19\d{2}|20\d{2})", authors or citation or paper_id)
    year = year_m.group(1) if year_m else ""

    if authors:
        authors_clean = re.sub(r"\s*[\(（](?:19|20)\d{2}[a-z]?[\)）]\s*$", "", authors).strip()
    elif citation:
        c_m = re.match(r"^(.+?)\s*\((?:19|20)\d{2}[a-z]?\)", citation)
        authors_clean = c_m.group(1).strip().rstrip(".") if c_m else ""
    else:
        authors_clean = paper_id

    if not title_en and citation:
        t_m = re.search(r"\((?:19|20)\d{2}[a-z]?\)\.\s*(.+?)\.\s+[A-Z]", citation)
        if t_m:
            title_en = t_m.group(1).strip()

    return authors_clean, year, doi_clean, arxiv_id, title_en


def _first_text(item: dict, *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, list):
            value = value[0] if value else ""
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _load_symbols(root: Path, glossary_path: Path) -> list[SymbolEntry]:
    entries: list[SymbolEntry] = []
    seen: set[str] = set()
    sym_path = PaperLayout(root).symbols_json
    glossary_map: dict[str, str] = {}
    if glossary_path.is_file():
        try:
            g = _load_json(glossary_path)
            if isinstance(g, dict):
                for item in g.get("terms", []):
                    if isinstance(item, dict) and item.get("en") and item.get("ja"):
                        ja_val = item["ja"][0] if isinstance(item["ja"], list) else str(item["ja"])
                        glossary_map[str(item["en"]).lower()] = ja_val
                syms = g.get("symbols", [])
                if isinstance(syms, dict):
                    for k, v in syms.items():
                        ja_val = v.get("ja", "") if isinstance(v, dict) else v
                        if isinstance(ja_val, list):
                            ja_val = ja_val[0] if ja_val else ""
                        if k and ja_val and k not in seen:
                            entries.append(SymbolEntry(latex=str(k), description_ja=str(ja_val)))
                            seen.add(str(k))
                elif isinstance(syms, list):
                    for item in syms:
                        if isinstance(item, dict):
                            tex = str(item.get("tex") or item.get("symbol") or "").strip()
                            ja_val = item.get("ja") or ""
                            if isinstance(ja_val, list):
                                ja_val = ja_val[0] if ja_val else ""
                            if tex and ja_val and tex not in seen:
                                entries.append(SymbolEntry(latex=tex, description_ja=str(ja_val)))
                                seen.add(tex)
        except Exception:
            pass

    if sym_path.is_file():
        try:
            sdata = _load_json(sym_path)
            items = (sdata.get("items") or sdata.get("symbols")) if isinstance(sdata, dict) else sdata
            if isinstance(items, dict):
                items = [{**v, "tex": k} if isinstance(v, dict) else {"tex": k, "meaning": v} for k, v in items.items()]
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, dict):
                    continue
                tex = str(item.get("latex") or item.get("tex") or item.get("symbol") or "").strip()
                if not tex or tex in seen:
                    continue
                desc_ja = _first_text(item, "ja", "definition_ja", "meaning_ja")
                desc_en = _first_text(item, "source", "definition_en", "meaning_en", "meaning", "definition", "description")
                if not desc_ja and desc_en:
                    desc_ja = glossary_map.get(desc_en.lower(), desc_en)
                page = item.get("page") if isinstance(item.get("page"), int) else None
                entries.append(SymbolEntry(latex=tex, description_ja=desc_ja, description_en=desc_en, page=page))
                seen.add(tex)
        except Exception:
            pass
    return entries


def _classify_paragraph(
    para: str,
    part_stem: str,
    para_idx: int,
    structure_hint: dict[str, Any] | None = None,
    *,
    en_para: str = "",
    allow_bare_footnote: bool = True,
) -> list[Block]:
    """Turn a normalized translated paragraph into typed IR blocks."""
    asset_m = ASSET_STANDALONE_RE.match(para.strip())
    if asset_m:
        akind, akey = asset_m.group(1), asset_m.group(2)
        return [Block(
            kind="table" if akind == "TABLE" else "figure",
            text="",
            asset_key=akey,
            part_stem=part_stem,
            para_index=para_idx,
        )]

    eq_only = EQ_RE.fullmatch(para.strip())
    if eq_only:
        return [Block(kind="display_eq", text=para.strip(), eq_num=eq_only.group(1),
                      part_stem=part_stem, para_index=para_idx)]

    if structure_hint:
        h_kind = structure_hint.get("kind", "")
        if h_kind == "heading":
            clean_h = para.lstrip("#").strip()
            # Guard against shifted structure.json indices turning a prose paragraph into a jlreq heading,
            # while allowing numbered/labeled headings like `A. 命題1の証明`, `Appendix A. Proofs`, `補遺A. 記号`, `1.2. Model Setup`.
            without_num_prefix = re.sub(
                r"^(?:(?:Appendix|Section|Chapter|Part|付録|補遺|第)\s*)?(?:[A-Z]|\d+)(?:\.\d+)*\.?\s+",
                "",
                clean_h,
                flags=re.I,
            )
            looks_like_sentence = bool(
                len(clean_h) > 120
                or "。" in clean_h
                or re.search(r"\.\s+\S", without_num_prefix)
            )
            if not looks_like_sentence:
                return [Block(kind="heading", text=clean_h,
                              level=int(structure_hint.get("level", 2)),
                              part_stem=part_stem, para_index=para_idx)]
        if h_kind == "theorem":
            hint_lbl = str(structure_hint.get("label") or "命題")
            thm_m = THEOREM_JA.match(para.strip())
            if thm_m:
                para_lbl = (thm_m.group(1) + (" " + thm_m.group(2) if thm_m.group(2) else "")).strip()
                if _norm_thm_label(para_lbl) != _norm_thm_label(hint_lbl):
                    hint_lbl = para_lbl
            return [Block(kind="theorem", text=para.strip(),
                          label_title=hint_lbl,
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "proof":
            return [Block(kind="proof", text=para.strip(), label_title="証明",
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "caption":
            return [Block(kind="caption", text=normalize_caption_label(para.strip()),
                          asset_key=structure_hint.get("asset_key"),
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "footnote":
            hint_num = str(structure_hint.get("num") or "").strip()
            fn_m = FOOTNOTE_JA.match(para.strip()) or re.match(r"^\[\^?(\d+)\]:\s*(.+)$", para.strip(), re.S)
            if fn_m is None:
                bare_m = re.match(r"^(\d+)(?:[.)](?!\d))?\s+(.+)$", para.strip(), re.S)
                if bare_m is not None:
                    b_num = bare_m.group(1)
                    en_s = en_para.strip()
                    en_ok = (not en_s) or bool(
                        re.match(rf"^(?:\[\^?{re.escape(b_num)}\]:?|{re.escape(b_num)}(?:[.)](?!\d))?)\s+", en_s)
                    )
                    if (not hint_num or b_num == hint_num) and en_ok:
                        fn_m = bare_m
            fnum = fn_m.group(1) if fn_m else hint_num
            ftxt = fn_m.group(2).strip() if fn_m else para.strip()
            if fnum:
                return [Block(kind="footnote", text=ftxt, footnote_num=fnum,
                              part_stem=part_stem, para_index=para_idx)]

    fn_m = EXPLICIT_FOOTNOTE_JA.match(para.strip())
    if fn_m:
        return [Block(kind="footnote", text=fn_m.group(2).strip(), footnote_num=fn_m.group(1),
                      part_stem=part_stem, para_index=para_idx)]
    if structure_hint is None and allow_bare_footnote:
        bare_fn = BARE_FOOTNOTE_JA.match(para.strip())
        if bare_fn and not _EN_SUBJECT_CITATION_RE.match(en_para.strip()):
            return [Block(kind="footnote", text=bare_fn.group(2).strip(), footnote_num=bare_fn.group(1),
                          part_stem=part_stem, para_index=para_idx)]

    md_h = re.match(r"^(#{1,4})\s+(.+)$", para.strip())
    if md_h and "\n" not in para.strip():
        lvl = min(max(len(md_h.group(1)), 2), 4)
        return [Block(kind="heading", text=md_h.group(2).strip(), level=lvl,
                      part_stem=part_stem, para_index=para_idx)]

    if "\n" not in para.strip() and len(para.strip()) <= 95 and not para.strip().endswith(("。", "．", ".")):
        hm = HEADING_NUM_JA.match(para.strip())
        if hm:
            num_str = hm.group(2) or ""
            dots = num_str.count(".") if num_str else 0
            lvl = 2 if dots == 0 else (3 if dots == 1 else 4)
            return [Block(kind="heading", text=para.strip(), level=lvl,
                          part_stem=part_stem, para_index=para_idx)]

    cap_m = CAPTION_JA.match(para.strip())
    if cap_m and len(para.strip()) < 450:
        return [Block(kind="caption", text=normalize_caption_label(para.strip()), asset_key=cap_m.group(1),
                      part_stem=part_stem, para_index=para_idx)]

    thm_m = THEOREM_JA.match(para.strip())
    if thm_m:
        label = (thm_m.group(1) + (" " + thm_m.group(2) if thm_m.group(2) else "")).strip()
        return [Block(kind="theorem", text=para.strip(), label_title=label,
                      part_stem=part_stem, para_index=para_idx)]

    if PROOF_JA.match(para.strip()):
        return [Block(kind="proof", text=para.strip(), label_title="証明",
                      part_stem=part_stem, para_index=para_idx)]

    if "⟦EQ:" in para:
        pieces: list[Block] = []
        buf: list[str] = []
        for line in para.splitlines():
            em = EQ_RE.fullmatch(line.strip())
            if em:
                if buf:
                    pieces.append(Block(kind="paragraph", text="\n".join(buf).strip(),
                                        part_stem=part_stem, para_index=para_idx))
                    buf = []
                pieces.append(Block(kind="display_eq", text=line.strip(), eq_num=em.group(1),
                                    part_stem=part_stem, para_index=para_idx))
            else:
                buf.append(line)
        if buf:
            pieces.append(Block(kind="paragraph", text="\n".join(buf).strip(),
                                part_stem=part_stem, para_index=para_idx))
        if len(pieces) > 1:
            return pieces

    return [Block(kind="paragraph", text=para.strip(), part_stem=part_stem, para_index=para_idx)]


def strip_theorem_label(title: str, body: str) -> str:
    """Drop a leading copy of the block title (`補題 1.` under a `補題 1` heading)."""
    label = r"\s*".join(re.escape(c) for c in title if not c.isspace())
    if not label:
        return body
    m = re.match(rf"\s*{label}(?![A-Za-z0-9]|[.．]\d)"
                 r"(?:\s*[.．:：。]\s*|(?=\s*[（(])|[ \t　]*\n\s*|\s+(?![\sのはをがにでとも、，])|\s*$)", body)
    return body[m.end():].lstrip() if m else body


def strip_abstract_label(text: str) -> str:
    """Drop `要旨—` / `Abstract—` at the start of the abstract; the renderers print their own heading."""
    return re.sub(r"^\s*(?:要旨|要約|アブストラクト|Abstract)\s*[—―–\-:：]+\s*", "", text, flags=re.I)


def abbreviation_entries(root: Path) -> list[tuple[str, str]]:
    """(English / abbreviation, Japanese) rows from `rebuild/glossary.json` for the reader-facing list."""
    from auto_glossary import is_acronym  # auto_glossary imports this module
    try:
        data = _load_json(Path(root) / "rebuild/glossary.json")
    except (OSError, ValueError):
        return []
    terms = data.get("terms", []) if isinstance(data, dict) else data
    if isinstance(terms, dict):
        terms = [{**v, "en": k} if isinstance(v, dict) else {"en": k, "ja": v} for k, v in terms.items()]
    rows: dict[str, str] = {}
    for item in terms if isinstance(terms, list) else []:
        if not isinstance(item, dict) or not item.get("en"):
            continue
        en = str(item["en"]).strip()
        orig_en = en
        if not (is_acronym(en) or any(item.get(k) for k in ("abbr", "label_ja", "expansion_en"))
                or re.search(r"\([A-Z]{2,8}s?\)", en)):
            continue
        ja = _first_text(item, "label_ja", "ja")
        expansion = _first_text(item, "expansion_en")
        if expansion and expansion.lower() != en.lower():
            en = f"{en} ({expansion})"
        if ja and ja.strip().lower() not in (orig_en.lower(), en.lower()):
            rows.setdefault(en, ja)
    return sorted(rows.items(), key=lambda kv: kv[0].lower())


def auditable_hashes(input_hashes: dict[str, str]) -> dict[str, str]:
    """Inputs bound by the translation audit stamp (`meta/audit.json`)."""
    return {
        k: v
        for k, v in input_hashes.items()
        if k.startswith(("sections/", "ja/parts/", "rebuild/tables/table", "rebuild/tables-ja/table", "figures/"))
        or k in ("rebuild/equations.json", "rebuild/inline-math.json", "rebuild/macros.tex",
                 "rebuild/glossary.json", "rebuild/symbols.json", "rebuild/tables/manifest.json",
                 "meta/page_map.json", "meta/structure.json")
    }


def math_audit_hashes(root: Path) -> dict[str, str]:
    """Files bound by the math audit stamp (`meta/math_audit.json`).

    Excludes `tables-ja/*.tsv` so running `audit-math` before `translate` stays valid after prose
    table translation; `math_stamp_valid` separately checks `tables-ja` math-span parity.
    """
    lay = PaperLayout(root)
    files = [lay.equations_json, lay.inline_math_json, lay.macros_tex, *sorted(lay.sections.glob("*.txt")),
             *sorted(lay.tables.glob("*.tsv"))]
    out = {f.relative_to(root).as_posix(): sha256_file(f) for f in files if f.is_file()}
    pdf = find_source_pdf(root)
    if pdf:
        out["source_pdf"] = sha256_file(pdf)
    return out


def _tables_ja_math_matches(lay: PaperLayout) -> bool:
    if not lay.tables_ja.is_dir():
        return True
    for ja_tsv in sorted(lay.tables_ja.glob("*.tsv")):
        en_tsv = lay.tables / ja_tsv.name
        if not en_tsv.is_file():
            return False
        en_rows = [r for r in csv.reader(io.StringIO(en_tsv.read_text(encoding="utf-8-sig")), delimiter="\t") if any(c.strip() for c in r)]
        ja_rows = [r for r in csv.reader(io.StringIO(ja_tsv.read_text(encoding="utf-8-sig")), delimiter="\t") if any(c.strip() for c in r)]
        if len(en_rows) != len(ja_rows):
            return False
        for er, jr in zip(en_rows, ja_rows):
            if len(er) != len(jr):
                return False
            for ec, jc in zip(er, jr):
                if (Counter(extract_cell_math_spans(ec)) != Counter(extract_cell_math_spans(jc))
                        or Counter(IM_RE.findall(ec)) != Counter(IM_RE.findall(jc))):
                    return False
    return True


def math_stamp_valid(root: Path) -> bool:
    from platform_config import is_lightweight_model

    path = root / "meta/math_audit.json"
    if not path.is_file():
        return False
    try:
        data = _load_json(path)
        if is_lightweight_model(str(data.get("model") or "")):
            return False
        if any(is_lightweight_model(str(m or "")) for m in (data.get("cache_models") or [])):
            return False
        current = math_audit_hashes(root)
        recorded = {
            k: v for k, v in (data.get("hashes") or {}).items()
            if not str(k).startswith("rebuild/tables-ja/")
        }
        return (
            data.get("passed") is True
            and "source_pdf" in current
            and recorded == current
            and _tables_ja_math_matches(PaperLayout(root))
        )
    except Exception:
        return False


def is_tex_source(root: Path) -> bool:
    path = root / "meta/structure.json"
    try:
        return path.is_file() and _load_json(path).get("source") == "tex"
    except Exception:
        return False


UNCONVERTED_RE = re.compile(
    r"\\(?:begin|end)(?:\{[A-Za-z]+\*?\}|[A-Za-z]{3,})|\\(?:makecell|includegraphics)(?![A-Za-z])|\\penalty\s*-?\d|\(\?\)"
    r"|\\(?:eqref|ref|Cref|cref|autoref)\*?\{[^{}]*\}"
)


def has_unconverted_tokens(root: Path) -> bool:
    files = [*(root / "ja/parts").glob("*.ja.txt"), *(root / "rebuild/tables-ja").glob("*.tsv"),
             *(root / "sections").glob("*.txt")]
    return any(
        UNCONVERTED_RE.search(strip_cell_math_spans(f.read_text(encoding="utf-8-sig", errors="replace")))
        for f in files
    )


def load_paper_document(paper_root: Path) -> PaperDocument:
    root = paper_root.resolve()
    paper_id = root.name
    input_hashes: dict[str, str] = {}

    def track(rel: str) -> Path:
        p = root / rel
        if p.is_file():
            input_hashes[rel] = sha256_file(p)
        return p

    status_info = _parse_status_fields(track("rebuild/STATUS.md"))
    page_map_path = track("meta/page_map.json")
    page_map = _load_json(page_map_path) if page_map_path.is_file() else {}

    hub = page_map.get("hub", {}) if isinstance(page_map, dict) else {}
    raw_hub_title = str(hub.get("title") or paper_id).strip()
    citation = str(hub.get("citation") or "").strip()

    title_ja = re.sub(r"^[A-Za-zÀ-ÿ][^\n]*?\((?:19|20)\d{2}[a-z]?\)\s*", "", raw_hub_title).strip() or raw_hub_title
    authors, year, doi, arxiv_id, title_en = _extract_bib_fields(citation, status_info, paper_id)

    title_en = str(hub.get("title_en") or "").strip() or title_en

    track("SOURCE.txt")
    source_pdf = find_source_pdf(root)

    track("rebuild/macros.tex")
    track("meta/math_audit.json")
    eq_path = track("rebuild/equations.json")
    im_path = track("rebuild/inline-math.json")
    eq_raw = _load_json(eq_path) if eq_path.is_file() else {}
    equations = _unwrap_math_dict(eq_raw, "equations") if eq_path.is_file() else {}
    equation_row_tags: dict[str, list[str]] = {}
    if isinstance(eq_raw, dict) and isinstance(eq_raw.get("row_tags"), dict):
        for k, v in eq_raw["row_tags"].items():
            if isinstance(v, list):
                equation_row_tags[str(k)] = [str(x) for x in v]
    for k, eq_tex in equations.items():
        if k in equation_row_tags:
            continue
        a, sep, b = k.partition("-")
        if sep and a.isdigit() and b.isdigit() and int(b) >= int(a):
            unwrapped = unwrap_outer_multirow(eq_tex)
            if unwrapped is not None:
                _, rows = unwrapped
                n_nums = int(b) - int(a) + 1
                if len(rows) == n_nums:
                    equation_row_tags[k] = [str(n) for n in range(int(a), int(b) + 1)]
                elif len(rows) == n_nums + 1 and rows and _MODEL_LABEL_ROW_RE.fullmatch(rows[0].strip()):
                    equation_row_tags[k] = [""] + [str(n) for n in range(int(a), int(b) + 1)]
    inline_math = _unwrap_math_dict(_load_json(im_path), "inline") if im_path.is_file() else {}
    im_reverse: dict[str, str] = {v: k for k, v in inline_math.items()}

    # Load tables
    tables: dict[str, TableData] = {}
    manifest_path = track("rebuild/tables/manifest.json")
    manifest_raw = _load_json(manifest_path) if manifest_path.is_file() else {}
    manifest_tables = manifest_raw.get("tables", manifest_raw) if isinstance(manifest_raw, dict) else {}
    table_keys = set(table_key(k) for k in manifest_tables.keys())
    table_files: dict[str, str] = {}
    for sub in ("rebuild/tables", "rebuild/tables-ja"):
        for tsv in list_table_tsvs(root / sub):
            if sub.endswith("-ja"):
                table_keys.add(table_key(tsv.stem))
            table_files[table_key(tsv.stem)] = tsv.name
    for key in sorted(table_keys):
        fname = table_files.get(key, f"table-{key}.tsv")
        ja_p = track(f"rebuild/tables-ja/{fname}")
        en_p = track(f"rebuild/tables/{fname}")
        rows_ja: list[list[str]] = []
        rows_en: list[list[str]] = []
        src_p = ja_p if ja_p.is_file() else (en_p if en_p.is_file() else None)
        if src_p is not None:
            raw_rows = list(csv.reader(io.StringIO(src_p.read_text(encoding="utf-8-sig")), delimiter="\t"))
            rows_ja = [
                [_absorb_legacy_math(cell, equations, inline_math, im_reverse) for cell in row]
                for row in raw_rows
            ]
        if en_p.is_file():
            rows_en = [list(r) for r in csv.reader(io.StringIO(en_p.read_text(encoding="utf-8-sig")), delimiter="\t")]
        entry = manifest_tables.get(f"table-{key}", manifest_tables.get(key, {}))
        img = entry.get("image") if isinstance(entry, dict) else None
        if rows_ja:
            tables[key] = TableData(key=key, rows_ja=rows_ja, rows_en=rows_en, image=img)

    # Load figures (accept both `fig-1.png` and `fig1.png`, fixing C6)
    figures: dict[str, FigureData] = {}
    fig_dir = root / "figures"
    if fig_dir.is_dir():
        for fp in sorted(fig_dir.iterdir()):
            if not fp.is_file() or fp.suffix.lower() not in (".png", ".jpg", ".jpeg", ".pdf", ".svg", ".webp"):
                continue
            m_fig = re.match(r"^fig[-_]?([A-Za-z0-9._-]+)$", fp.stem, re.I)
            if not m_fig:
                continue
            key = m_fig.group(1)
            rel = fp.relative_to(root).as_posix()
            input_hashes[rel] = sha256_file(fp)
            figures.setdefault(key, FigureData(key=key, rel_path=rel, abs_path=fp))

    struct_path = track("meta/structure.json")
    structure_map: dict[str, dict[str, Any]] = {}
    has_v2_structure = False
    if struct_path.is_file():
        sraw = _load_json(struct_path)
        if isinstance(sraw, dict):
            has_v2_structure = sraw.get("version") == 2 and isinstance(sraw.get("paragraphs"), dict)
            structure_map = sraw.get("paragraphs", sraw)

    verbatim_stems = set(page_map.get("verbatim_parts", [])) if isinstance(page_map, dict) else set()
    has_numbered_refs = False
    for r_cand in sorted((root / "sections").glob("*.txt")) if (root / "sections").is_dir() else []:
        if is_reference_stem(r_cand.stem, verbatim_stems):
            r_txt = r_cand.read_text(encoding="utf-8-sig", errors="replace")
            if re.search(r"(?m)^\s*\[1\]\s+\S", r_txt):
                has_numbered_refs = True
                break
    children = page_map.get("children", []) if isinstance(page_map, dict) else []
    all_ja_stems = {p.name.removesuffix(".ja.txt") for p in (root / "ja/parts").glob("*.ja.txt")} if (root / "ja/parts").is_dir() else set()
    unreferenced_parts: list[str] = []

    ordered_groups: list[tuple[str, str, list[str]]] = []
    if children and all(isinstance(c, dict) and c.get("parts") for c in children):
        listed_stems: set[str] = set()
        for c in children:
            c_parts = [str(p) for p in c["parts"]]
            listed_stems.update(c_parts)
            ordered_groups.append((str(c.get("key", "")), str(c.get("title", "")), c_parts))
        unreferenced_parts = sorted(all_ja_stems - listed_stems)
    else:
        stems = sorted(all_ja_stems)
        ordered_groups = [(s, "", [s]) for s in stems]

    front_matter_blocks: list[Block] = []
    abstract_blocks: list[Block] = []
    body_blocks: list[Block] = []
    reference_blocks: list[Block] = []
    footnotes: dict[str, str] = {}

    observed_backends: list[str] = []
    observed_models: list[str] = []
    has_unaudited_v2_meta = False
    has_v2_meta = False

    FRONT_NOISE_RE = re.compile(
        r"^(?:責任著者|Corresponding author|メールアドレス|E-?mail|https?://doi\.org/|"
        r"\d{4}年\d{1,2}月\d{1,2}日受領|Received\s+\d|\[[a-z0-9*]+\]\s*\S|\[?\*\]?\s*責任著者)",
        re.I,
    )

    for group_key, group_title, stems in ordered_groups:
        group_is_front_only = any(tok in group_key.lower() for tok in ("abstract", "front-matter", "00-"))
        is_ref_group = all(is_reference_stem(s, verbatim_stems) for s in stems)

        group_blocks: list[Block] = []
        for stem in stems:
            track(f"sections/{stem}.txt")
            ja_rel = f"ja/parts/{stem}.ja.txt"
            ja_path = track(ja_rel)
            if not ja_path.is_file():
                continue

            # Provenance inspection (fixes C2: detect v2 / PLaMo meta and verify output_hash)
            meta_p = Path(str(ja_path) + ".meta.json")
            if meta_p.is_file() and not is_reference_stem(stem, verbatim_stems):
                try:
                    mdata = _load_json(meta_p)
                    b_name = str(mdata.get("backend") or "").strip()
                    orig_b = str(mdata.get("original_backend") or "").strip()
                    m_name = str(mdata.get("model") or "").strip()
                    orig_m = str(mdata.get("original_model") or "").strip()
                    if orig_b and orig_b != "verbatim":
                        observed_backends.append(orig_b)
                    if b_name and b_name != "verbatim":
                        observed_backends.append(b_name)
                    if orig_m:
                        observed_models.append(orig_m)
                    if m_name:
                        observed_models.append(m_name)
                    has_v2_meta = has_v2_meta or mdata.get("version") == 2
                    if mdata.get("version") == 2 and mdata.get("result") != "manual":
                        has_unaudited_v2_meta = True
                except Exception:
                    pass

            raw_text = ja_path.read_text(encoding="utf-8-sig")

            if is_reference_stem(stem, verbatim_stems):
                ref_paras = [c.strip() for c in re.split(r"\n\s*\n", raw_text.strip()) if c.strip()]
                for idx, p in enumerate(ref_paras, 1):
                    if idx == 1 and re.match(r"^(?:references|bibliography|参考文献)\b", p.strip(), re.I) and len(p.strip()) < 40:
                        continue
                    reference_blocks.append(Block(kind="verbatim_ref", text=p, part_stem=stem, para_index=idx))
                continue

            norm_text = _absorb_legacy_math(raw_text, equations, inline_math, im_reverse)
            paras = _split_paragraphs_and_markers(norm_text)
            en_sec_path = root / "sections" / f"{stem}.txt"
            en_paras = (
                _split_paragraphs_and_markers(en_sec_path.read_text(encoding="utf-8-sig", errors="replace"))
                if en_sec_path.is_file()
                else []
            )
            en_aligned = len(en_paras) == len(paras)
            allow_bare_fn = not (has_v2_structure and has_numbered_refs)

            # Detect shifted structure.json theorem hints in this stem before classifying
            stem_shifted = False
            dropped_thm_indices: set[int] = set()
            for idx, p in enumerate(paras, 1):
                h = structure_map.get(f"{stem}:{idx}")
                if not h or h.get("kind") != "theorem":
                    continue
                lbl = str(h.get("label") or "").strip()
                if not lbl:
                    continue
                thm_m = THEOREM_JA.match(p.strip())
                if thm_m:
                    p_lbl = (thm_m.group(1) + (" " + thm_m.group(2) if thm_m.group(2) else "")).strip()
                    if _norm_thm_label(p_lbl) != _norm_thm_label(lbl):
                        dropped_thm_indices.add(idx)
                        if any(_para_starts_with_label(paras[j], lbl) for j in range(len(paras)) if j != idx - 1):
                            stem_shifted = True
                elif any(_para_starts_with_label(paras[j], lbl) for j in range(len(paras)) if j != idx - 1):
                    stem_shifted = True
                    dropped_thm_indices.add(idx)

            for idx, p in enumerate(paras, 1):
                hint = structure_map.get(f"{stem}:{idx}")
                if idx in dropped_thm_indices:
                    hint = None
                elif stem_shifted and hint and hint.get("kind") == "heading":
                    hint = None
                en_p = en_paras[idx - 1] if en_aligned else ""
                classified = _classify_paragraph(
                    p, stem, idx, hint, en_para=en_p, allow_bare_footnote=allow_bare_fn
                )
                for blk in classified:
                    if blk.kind == "footnote" and blk.footnote_num:
                        footnotes[blk.footnote_num] = blk.text
                    group_blocks.append(blk)

        if is_ref_group:
            continue

        # Route blocks per stem so single-group page_maps never dump body stems into abstract
        front_candidates: list[Block] = []
        body_candidates: list[Block] = []
        for blk in group_blocks:
            if blk.kind == "footnote":
                continue
            ps_low = blk.part_stem.lower()
            stem_is_front = group_is_front_only or ps_low.startswith("00-") or "abstract" in ps_low or "front-matter" in ps_low
            if stem_is_front:
                front_candidates.append(blk)
            else:
                body_candidates.append(blk)

        if front_candidates:
            reached_body_in_front = False
            for blk in front_candidates:
                txt_s = blk.text.strip()
                if not reached_body_in_front and (
                    INTRO_START_RE.match(txt_s)
                    or (blk.kind == "heading" and re.match(r"^(?:1\b|I\.)", txt_s))
                ):
                    reached_body_in_front = True
                if reached_body_in_front:
                    body_blocks.append(blk)
                    continue
                if blk.kind == "heading" and txt_s in ("要旨", "概要", "Abstract", "表題・要旨"):
                    continue
                txt_no_fn = re.sub(r"(?:\[\^?\d+\])+$", "", txt_s).rstrip()
                is_front_meta = (
                    "front-matter" in blk.part_stem
                    or FRONT_NOISE_RE.match(txt_s) is not None
                    or ("mailto:" in txt_s)
                    or (len(txt_s) < 120 and txt_s == title_ja)
                    or (len(txt_s) < 140 and title_en and title_en[:25].lower() in txt_s.lower())
                    or (
                        len(txt_no_fn) < 120
                        and not txt_no_fn.endswith(("。", "．", "."))
                        and not txt_s.startswith(("キーワード", "Keywords", "JEL"))
                    )
                )
                if is_front_meta:
                    if txt_s != title_ja:
                        front_matter_blocks.append(blk)
                else:
                    abstract_blocks.append(blk)

        if body_candidates:
            g_num, g_lvl = _heading_number_and_level(group_title) if group_title else ("", 2)
            has_leading_heading = any(
                b.kind == "heading"
                and (
                    b.level <= g_lvl
                    or (g_num and _heading_number_and_level(b.text)[0] == g_num)
                )
                for b in body_candidates[:2]
            )
            if not has_leading_heading and group_title and group_title not in ("表題・要旨", paper_id):
                body_blocks.append(Block(kind="heading", text=group_title, level=g_lvl, part_stem=body_candidates[0].part_stem, para_index=0))
            body_blocks.extend(body_candidates)

    # Check missing assets (fixes C6/C7: never silently drop missing figures/tables)
    missing_assets: list[str] = []
    for blk in front_matter_blocks + abstract_blocks + body_blocks:
        if blk.kind == "figure" and blk.asset_key and blk.asset_key not in figures:
            missing_assets.append(f"FIG:{blk.asset_key}")
        elif blk.kind == "table" and blk.asset_key and blk.asset_key not in tables:
            missing_assets.append(f"TABLE:{blk.asset_key}")
        elif blk.kind == "table" and blk.asset_key in tables:
            t_img = tables[blk.asset_key].image
            if t_img and not (root / t_img).is_file():
                missing_assets.append(f"TABLE_IMAGE:{blk.asset_key}:{t_img}")

    # Link adjacent captions to figures/tables and merge heading-only theorems with their body
    merged_body: list[Block] = []
    i = 0
    while i < len(body_blocks):
        cur = body_blocks[i]
        nxt = body_blocks[i + 1] if i + 1 < len(body_blocks) else None
        if cur.kind == "caption" and nxt and nxt.kind in ("figure", "table"):
            if nxt.kind == "figure" and nxt.asset_key in figures and not figures[nxt.asset_key].caption:
                figures[nxt.asset_key].caption = normalize_caption_label(cur.text)
                merged_body.append(nxt)
                i += 2
                continue
            if nxt.kind == "table" and nxt.asset_key in tables and not tables[nxt.asset_key].caption:
                tables[nxt.asset_key].caption = normalize_caption_label(cur.text)
                merged_body.append(nxt)
                i += 2
                continue
        if cur.kind in ("figure", "table") and nxt and nxt.kind == "caption":
            if cur.kind == "figure" and cur.asset_key in figures and not figures[cur.asset_key].caption:
                figures[cur.asset_key].caption = normalize_caption_label(nxt.text)
                merged_body.append(cur)
                i += 2
                continue
            if cur.kind == "table" and cur.asset_key in tables and not tables[cur.asset_key].caption:
                tables[cur.asset_key].caption = normalize_caption_label(nxt.text)
                merged_body.append(cur)
                i += 2
                continue
        if cur.kind == "theorem" and _is_theorem_heading_only(cur) and nxt and nxt.kind == "paragraph":
            merged_body.append(
                Block(
                    kind=cur.kind,
                    text=cur.text.rstrip() + "\n" + nxt.text.lstrip(),
                    level=cur.level,
                    eq_num=cur.eq_num,
                    asset_key=cur.asset_key,
                    footnote_num=cur.footnote_num,
                    label_title=cur.label_title,
                    part_stem=cur.part_stem,
                    para_index=cur.para_index,
                )
            )
            i += 2
            continue
        merged_body.append(cur)
        i += 1

    track("rebuild/symbols.json")
    symbols = _load_symbols(root, track("rebuild/glossary.json"))

    def inline_text(text: str) -> str:  # symbol meanings may carry ⟦IM:k⟧ placeholders
        def math(m: re.Match) -> str:  # a bare `|` would split the Markdown symbol table
            tex = inline_math.get(m.group(1))
            return "$" + re.sub(r"(?<!\\)\|", r"\\vert ", tex) + "$" if tex else m.group(1)

        return IM_RE.sub(math, text)

    for sym in symbols:
        sym.description_ja, sym.description_en = inline_text(sym.description_ja), inline_text(sym.description_en)

    # Resolve backend, model, and honest reader_trust (C2 & M7)
    status_backend = _clean_token(status_info.get("backend", ""))
    if observed_backends:
        # Use actual provenance from .meta.json files
        unique_b = list(dict.fromkeys("luna" if b == "codex" else b for b in observed_backends))
        backend_raw = "+".join(unique_b)
    else:
        backend_raw = status_backend or "plamo"

    default_models = {
        "plamo": "plamo-3-translate-8b",
        "luna": "gpt-6-luna",
        "codex": "gpt-6-luna",
        "agy": "gemini-3.8-flash-low",
    }
    if observed_models:
        model_raw = "+".join(dict.fromkeys(observed_models))
    else:
        model_raw = _clean_token(status_info.get("model", "")) or default_models.get(backend_raw, backend_raw)

    # A7: Hash-verified audit stamp (`meta/audit.json`) guarantees `high` trust auto-invalidates on any edit
    from platform_config import audit_stamp_uses_lightweight as _stamp_uses_lightweight

    audit_json_path = root / "meta/audit.json"
    audit_stamp_valid = False
    ai_stamp_valid = False
    if audit_json_path.is_file():
        try:
            adata = _load_json(audit_json_path)
            current_auditable = auditable_hashes(input_hashes)
            full = bool(current_auditable) and adata.get("hashes") == current_auditable
            ai_only = bool(current_auditable) and adata.get("ai_checked_hashes") == current_auditable
            if adata.get("trust_level") == "ai_checked" or _stamp_uses_lightweight(adata):
                ai_stamp_valid = full or ai_only
            else:
                audit_stamp_valid = full
                ai_stamp_valid = ai_only and not full
        except Exception:
            audit_stamp_valid = ai_stamp_valid = False

    # `high` needs both audits for PDF-derived text (OCR can corrupt math that the translation audit
    # never compares with the page). TeX-derived math is exact, so clean output is enough there.
    math_ok = math_stamp_valid(root)
    if audit_stamp_valid:
        if is_tex_source(root):
            if not math_ok and has_unconverted_tokens(root):
                audit_stamp_valid = False
        elif not math_ok:
            audit_stamp_valid, ai_stamp_valid = False, True
    elif math_ok and not is_tex_source(root):
        ai_stamp_valid = True  # a stale translation stamp does not undo a valid math audit

    raw_trust = _clean_token(status_info.get("reader_trust", "machine_checked"))
    if audit_stamp_valid:
        reader_trust = "high"
        audit_level = "full"
    elif ai_stamp_valid:
        reader_trust = "ai_checked"
        audit_level = "ai_checked"
    elif audit_json_path.is_file() or has_unaudited_v2_meta:
        reader_trust = "machine_checked"
        audit_level = "machine_checked"
    else:
        reader_trust = raw_trust or "machine_checked"
        audit_level = "full" if reader_trust == "high" else _clean_token(status_info.get("audit_level", reader_trust))
        if status_info.get("reader_trust") and not has_v2_meta:
            audit_level = "legacy_v1"

    if audit_level == "full":
        prose_trust = "verified"
    elif audit_json_path.is_file():
        try:
            adata = _load_json(audit_json_path)
            current = auditable_hashes(input_hashes)
            matches = bool(current) and current in (adata.get("hashes"), adata.get("ai_checked_hashes"))
        except Exception:
            matches = False
        if not matches:
            prose_trust = "stale"
        else:  # a full stamp stays "verified" even when unaudited math caps reader_trust
            prose_trust = (
                "ai_checked"
                if adata.get("trust_level") == "ai_checked" or "hashes" not in adata or _stamp_uses_lightweight(adata)
                else "verified"
            )
    else:
        prose_trust = "legacy" if audit_level == "legacy_v1" else "unverified"
    if prose_trust == "stale":  # text changed after its audit: a math audit alone cannot vouch for it
        reader_trust = audit_level = "machine_checked"
    elif reader_trust == "ai_checked" and not audit_json_path.is_file():
        audit_level = "math_only"
    if math_ok:
        math_trust = "verified"
    elif is_tex_source(root) and not has_unconverted_tokens(root):
        math_trust = "tex_source"
    elif (root / "meta/math_audit.json").is_file():
        try:
            m_audit = _load_json(root / "meta/math_audit.json")
            math_trust = "failed" if m_audit.get("passed") is False else "stale"
        except Exception:
            math_trust = "stale"
    else:
        math_trust = "unverified"

    return PaperDocument(
        paper_id=paper_id,
        root=root,
        title_ja=title_ja,
        title_en=title_en,
        authors=authors,
        year=year,
        citation=citation,
        doi=doi,
        arxiv_id=arxiv_id,
        source_pdf=source_pdf,
        backend=backend_raw,
        model=model_raw,
        reader_trust=reader_trust,
        audit_level=audit_level,
        front_matter_blocks=front_matter_blocks,
        abstract_blocks=abstract_blocks,
        body_blocks=merged_body,
        reference_blocks=reference_blocks,
        footnotes=footnotes,
        equations=equations,
        inline_math=inline_math,
        tables=tables,
        figures=figures,
        symbols=symbols,
        missing_assets=missing_assets,
        unreferenced_parts=unreferenced_parts,
        input_hashes=input_hashes,
        prose_trust=prose_trust,
        math_trust=math_trust,
        equation_row_tags=equation_row_tags,
    )
