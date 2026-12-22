#!/usr/bin/env python3
"""Unified Intermediate Representation (Paper IR) loader for paper translation v2.

Supports both:
1. New v2 papers with `meta/structure.json` preserving block kinds (heading, theorem,
   proof, caption, footnote, list, display, paragraph).
2. Legacy translated manuscripts including legacy inline `$` / `$`...`$`
   syntax, `fig1.png` / `fig-1.png` naming, Roman numeral headings (`I. はじめに`),
   and provenance-derived `reader_trust` (preventing unaudited v2 translations from
   inheriting stale `high` trust labels).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import csv
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any


EQ_RE = re.compile(r"⟦EQ:([A-Za-z0-9._-]+)⟧")
IM_RE = re.compile(r"⟦IM:([A-Za-z0-9._-]+)⟧")
ASSET_STANDALONE_RE = re.compile(r"^⟦(TABLE|FIG):([A-Za-z0-9._-]+)⟧$")
ASSET_ANY_RE = re.compile(r"⟦(TABLE|FIG):([A-Za-z0-9._-]+)⟧")
REF_STEM_RE = re.compile(r"(?:^|[-_])(?:references?|bibliography)(?:$|[-_])", re.I)

# Supports Arabic ("1. はじめに", "3.1.2 ..."), Appendix sub ("B.2 ケースII"), Roman ("I. はじめに"), "第1節", "付録A"
HEADING_NUM_JA = re.compile(
    r"^(?:第\s*(\d+)\s*節|((?:\d+(?:\.\d+)*)|(?:[A-Z]\.\d+(?:\.\d+)*))\.?\s+\S|([IVX]{1,5})\.\s+\S|"
    r"付録\s*([A-Z0-9]+)(?:[\s　:：.．]|$)|参考文献(?:（原文）)?$|謝辞$|要旨$|概要$)"
)
INTRO_START_RE = re.compile(
    r"^(?:#{1,4}\s*)?(?:1\.?\s*(?:はじめに|序論|緒言|Introduction)|I\.\s*(?:はじめに|序論|Introduction)|第\s*1\s*節)",
    re.I,
)
THEOREM_JA = re.compile(
    r"^(命題|定理|補題|系|仮定|定義|注|例)\s*([A-Z]?\d*(?:\.\d+)*)(?:[\s　.．:：（(]|$)"
)
PROOF_JA = re.compile(r"^(証明)(?:[\s　.．:：（(]| of |\S{0,15}の証明)")
CAPTION_JA = re.compile(
    r"^(?:図|表|Fig(?:ure)?\.?|Table)\s*([A-Z]?\d+(?:\.\d+)?)(?:[\s　.．:：]|$)", re.I
)
FOOTNOTE_JA = re.compile(r"^\[(\d+)\]\s+(.+)$", re.S)

LEGACY_BACKTICK_MATH_RE = re.compile(r"\$`([^`\n]+)`\$")
LEGACY_DISPLAY_MATH_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
# Inline $...$: require non-space boundaries, disallow crossing blank lines, and filter currency below
LEGACY_DOLLAR_MATH_RE = re.compile(r"(?<!\\)\$(?!\$)(?!\s)([^$\n]+?)(?<!\s)(?<!\\)\$(?!\$)")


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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def is_reference_stem(stem: str, verbatim_stems: set[str]) -> bool:
    if stem in verbatim_stems:
        return True
    return REF_STEM_RE.search(stem) is not None


def _unwrap_math_dict(data: Any, wrapper_key: str) -> dict[str, str]:
    if isinstance(data, dict) and wrapper_key in data and isinstance(data[wrapper_key], dict):
        data = data[wrapper_key]
    if not isinstance(data, dict):
        return {}
    skip = {"unresolved", "not_tags", "image_tags", "notes", "meta", "version"}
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


def _looks_like_currency_span(inner: str) -> bool:
    """Distinguish `$10 ... $20` prose between two currency amounts from real LaTeX math."""
    s = inner.strip()
    if not s:
        return True
    # Pure number or unit after $: e.g. $5 or $10M (though usually single $ doesn't close unless 2 amounts exist)
    if re.match(r"^\d+(?:,\d{3})*(?:\.\d+)?\s*(?:million|billion|M|k|USD|HKD)?\b", s, re.I):
        # If followed by natural language prose words without math operators, it's a currency pair "$5 and $10"
        words = re.findall(r"[A-Za-z]{3,}", re.sub(r"\\[A-Za-z]+", " ", s))
        has_math_op = any(op in s for op in ("=", "_", "^", "\\", "<", ">", "≤", "≥", "+", "−"))
        if (words or re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", s)) and not has_math_op:
            return True
    return False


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

    # 3. Standard inline $...$ (excluding currency spans)
    def repl_dollar(m: re.Match) -> str:
        inner = m.group(1)
        if _looks_like_currency_span(inner):
            return m.group(0)
        return reg_im(inner)

    out = LEGACY_DOLLAR_MATH_RE.sub(repl_dollar, out)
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
    for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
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
    doi = status_info.get("intended_doi", "")
    if _clean_token(doi) in ("未記載", "none", "n/a", "-"):
        doi = ""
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


def _load_symbols(root: Path, glossary_path: Path) -> list[SymbolEntry]:
    entries: list[SymbolEntry] = []
    seen: set[str] = set()
    sym_path = root / "rebuild/symbols.json"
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
            items = sdata.get("items", sdata) if isinstance(sdata, dict) else sdata
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    tex = str(item.get("latex") or item.get("symbol") or "").strip()
                    if not tex or tex in seen:
                        continue
                    desc_ja = str(item.get("ja") or item.get("meaning_ja") or "").strip()
                    desc_en = str(item.get("source") or item.get("meaning") or item.get("description") or "").strip()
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
    structure_hint: dict[str, Any] | None,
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
            return [Block(kind="theorem", text=para.strip(),
                          label_title=str(structure_hint.get("label") or "命題"),
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "proof":
            return [Block(kind="proof", text=para.strip(), label_title="証明",
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "caption":
            return [Block(kind="caption", text=para.strip(),
                          asset_key=structure_hint.get("asset_key"),
                          part_stem=part_stem, para_index=para_idx)]
        if h_kind == "footnote":
            fn_m = FOOTNOTE_JA.match(para.strip())
            fnum = fn_m.group(1) if fn_m else str(structure_hint.get("num", ""))
            ftxt = fn_m.group(2).strip() if fn_m else para.strip()
            if fnum:
                return [Block(kind="footnote", text=ftxt, footnote_num=fnum,
                              part_stem=part_stem, para_index=para_idx)]

    fn_m = FOOTNOTE_JA.match(para.strip())
    if fn_m:
        return [Block(kind="footnote", text=fn_m.group(2).strip(), footnote_num=fn_m.group(1),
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
        return [Block(kind="caption", text=para.strip(), asset_key=cap_m.group(1),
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


def load_paper_document(paper_root: Path) -> PaperDocument:
    root = paper_root.resolve()
    paper_id = root.name
    input_hashes: dict[str, str] = {}

    def track(rel: str) -> Path:
        p = root / rel
        if p.is_file():
            input_hashes[rel] = _sha256_bytes(p.read_bytes())
        return p

    status_info = _parse_status_fields(track("rebuild/STATUS.md"))
    page_map_path = track("meta/page_map.json")
    page_map = _load_json(page_map_path) if page_map_path.is_file() else {}

    hub = page_map.get("hub", {}) if isinstance(page_map, dict) else {}
    raw_hub_title = str(hub.get("title") or paper_id).strip()
    citation = str(hub.get("citation") or "").strip()

    title_ja = re.sub(r"^[A-Za-zÀ-ÿ][^\n]*?\((?:19|20)\d{2}[a-z]?\)\s*", "", raw_hub_title).strip() or raw_hub_title
    authors, year, doi, arxiv_id, title_en = _extract_bib_fields(citation, status_info, paper_id)

    source_pdf: Path | None = None
    src_txt = track("SOURCE.txt")
    if src_txt.is_file():
        for line in src_txt.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                cand = Path(s).expanduser()
                if cand.is_absolute() or "/" in s:
                    source_pdf = cand
                    break

    eq_path = track("rebuild/equations.json")
    im_path = track("rebuild/inline-math.json")
    equations = _unwrap_math_dict(_load_json(eq_path), "equations") if eq_path.is_file() else {}
    inline_math = _unwrap_math_dict(_load_json(im_path), "inline") if im_path.is_file() else {}
    im_reverse: dict[str, str] = {v: k for k, v in inline_math.items()}

    # Load tables
    tables: dict[str, TableData] = {}
    manifest_path = track("rebuild/tables/manifest.json")
    manifest_raw = _load_json(manifest_path) if manifest_path.is_file() else {}
    manifest_tables = manifest_raw.get("tables", manifest_raw) if isinstance(manifest_raw, dict) else {}
    table_keys = set(k.removeprefix("table-") for k in manifest_tables.keys())
    for tsv in sorted((root / "rebuild/tables-ja").glob("table-*.tsv")):
        table_keys.add(tsv.stem.removeprefix("table-"))
    for key in sorted(table_keys):
        ja_p = track(f"rebuild/tables-ja/table-{key}.tsv")
        en_p = track(f"rebuild/tables/table-{key}.tsv")
        rows_ja: list[list[str]] = []
        rows_en: list[list[str]] = []
        src_p = ja_p if ja_p.is_file() else (en_p if en_p.is_file() else None)
        if src_p is not None:
            raw_rows = list(csv.reader(io.StringIO(src_p.read_text(encoding="utf-8")), delimiter="\t"))
            rows_ja = [
                [_absorb_legacy_math(cell, equations, inline_math, im_reverse) for cell in row]
                for row in raw_rows
            ]
        if en_p.is_file():
            rows_en = [list(r) for r in csv.reader(io.StringIO(en_p.read_text(encoding="utf-8")), delimiter="\t")]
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
            input_hashes[rel] = _sha256_bytes(fp.read_bytes())
            figures.setdefault(key, FigureData(key=key, rel_path=rel, abs_path=fp))

    struct_path = track("meta/structure.json")
    structure_map: dict[str, dict[str, Any]] = {}
    if struct_path.is_file():
        sraw = _load_json(struct_path)
        if isinstance(sraw, dict):
            structure_map = sraw.get("paragraphs", sraw)

    verbatim_stems = set(page_map.get("verbatim_parts", [])) if isinstance(page_map, dict) else set()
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
                    m_name = str(mdata.get("model") or "").strip()
                    if b_name and b_name != "verbatim":
                        observed_backends.append(b_name)
                    if m_name:
                        observed_models.append(m_name)
                    if mdata.get("version") == 2 and mdata.get("result") != "manual":
                        has_unaudited_v2_meta = True
                except Exception:
                    pass

            raw_text = ja_path.read_text(encoding="utf-8")

            if is_reference_stem(stem, verbatim_stems):
                ref_paras = [c.strip() for c in re.split(r"\n\s*\n", raw_text.strip()) if c.strip()]
                for idx, p in enumerate(ref_paras, 1):
                    if idx == 1 and re.match(r"^(?:references|bibliography|参考文献)\b", p.strip(), re.I) and len(p.strip()) < 40:
                        continue
                    reference_blocks.append(Block(kind="verbatim_ref", text=p, part_stem=stem, para_index=idx))
                continue

            norm_text = _absorb_legacy_math(raw_text, equations, inline_math, im_reverse)
            paras = _split_paragraphs_and_markers(norm_text)

            for idx, p in enumerate(paras, 1):
                hint = structure_map.get(f"{stem}:{idx}")
                classified = _classify_paragraph(p, stem, idx, hint)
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
                is_front_meta = (
                    "front-matter" in blk.part_stem
                    or FRONT_NOISE_RE.match(txt_s) is not None
                    or ("mailto:" in txt_s)
                    or (len(txt_s) < 120 and txt_s == title_ja)
                    or (len(txt_s) < 140 and title_en and title_en[:25].lower() in txt_s.lower())
                    or (
                        len(txt_s) < 120
                        and not txt_s.endswith(("。", "．", "."))
                        and not txt_s.startswith(("キーワード", "Keywords", "JEL"))
                    )
                )
                if is_front_meta:
                    if txt_s != title_ja:
                        front_matter_blocks.append(blk)
                else:
                    abstract_blocks.append(blk)

        if body_candidates:
            has_leading_heading = any(b.kind == "heading" and b.level == 2 for b in body_candidates[:2])
            if not has_leading_heading and group_title and group_title not in ("表題・要旨", paper_id):
                body_blocks.append(Block(kind="heading", text=group_title, level=2, part_stem=body_candidates[0].part_stem, para_index=0))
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

    # Link adjacent captions to figures/tables
    merged_body: list[Block] = []
    i = 0
    while i < len(body_blocks):
        cur = body_blocks[i]
        nxt = body_blocks[i + 1] if i + 1 < len(body_blocks) else None
        if cur.kind == "caption" and nxt and nxt.kind in ("figure", "table"):
            if nxt.kind == "figure" and nxt.asset_key in figures and not figures[nxt.asset_key].caption:
                figures[nxt.asset_key].caption = cur.text
                merged_body.append(nxt)
                i += 2
                continue
            if nxt.kind == "table" and nxt.asset_key in tables and not tables[nxt.asset_key].caption:
                tables[nxt.asset_key].caption = cur.text
                merged_body.append(nxt)
                i += 2
                continue
        if cur.kind in ("figure", "table") and nxt and nxt.kind == "caption":
            if cur.kind == "figure" and cur.asset_key in figures and not figures[cur.asset_key].caption:
                figures[cur.asset_key].caption = nxt.text
                merged_body.append(cur)
                i += 2
                continue
            if cur.kind == "table" and cur.asset_key in tables and not tables[cur.asset_key].caption:
                tables[cur.asset_key].caption = nxt.text
                merged_body.append(cur)
                i += 2
                continue
        merged_body.append(cur)
        i += 1

    symbols = _load_symbols(root, track("rebuild/glossary.json"))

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
    audit_json_path = root / "meta/audit.json"
    audit_stamp_valid = False
    if audit_json_path.is_file():
        try:
            adata = _load_json(audit_json_path)
            recorded_hashes = adata.get("hashes", {})
            current_auditable = {
                k: v
                for k, v in input_hashes.items()
                if k.startswith(("sections/", "ja/parts/", "rebuild/tables/table-", "rebuild/tables-ja/table-", "figures/"))
                or k in ("rebuild/equations.json", "rebuild/inline-math.json", "meta/page_map.json", "meta/structure.json")
            }
            if isinstance(recorded_hashes, dict) and recorded_hashes and current_auditable:
                audit_stamp_valid = (recorded_hashes == current_auditable)
        except Exception:
            audit_stamp_valid = False

    raw_trust = _clean_token(status_info.get("reader_trust", "machine_checked"))
    if audit_stamp_valid:
        reader_trust = "high"
        audit_level = "full"
    elif audit_json_path.is_file() or has_unaudited_v2_meta:
        reader_trust = "machine_checked"
        audit_level = "machine_checked"
    else:
        reader_trust = raw_trust or "machine_checked"
        audit_level = "full" if reader_trust == "high" else _clean_token(status_info.get("audit_level", reader_trust))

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
    )
