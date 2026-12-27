#!/usr/bin/env python3
"""Standalone v2 PDF Math & Structure Extractor + Draft Applier (`extract` / `apply`).

Zero dependency on legacy `notion-paper-ja` scripts:
1. Extracts reading-order blocks (1- or 2-column), strips running heads/folios/figure text,
   detects right-margin equation numbers, and classifies headings, captions, footnotes,
   theorems, proofs, paragraphs, and references.
2. Groups inline/unnumbered math by geometry + font-style signature (`italic`, `bold`, `cal`,
   `bb`, `sym`, `roman`) + horizontal overbar/fraction bar (`Q^n` != `Q_n`, `N` != `\\mathcal{N}`).
3. Deterministically resolves unambiguous single italic/Greek variables & simple scripts (0 tokens)
   into `math-map.template.json`, and packs ONLY unresolved inline math (14/sheet) and numbered
   display equations (5/sheet) into Vision contact sheets (`sheets/inline-*.png`, `sheets/display-*.png`).
4. `apply` validates completed `math-map.json` + `equations.json` + `split.json`, cross-checks
   Greek symbols against raw PDF glyphs, and atomically writes `sections/*.txt`, `full.txt`,
   `rebuild/inline-math.json`, `rebuild/equations.json`, `meta/structure.json`, and `meta/page_map.json`.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import shutil
import statistics
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import pymupdf as fitz

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import configure_utf8_stdio
from verify_v2 import pdf_quality_errors


EQ_NUM = r"(?:(?:[A-Za-z]+|\d+)\.\d+|[A-Z]\d+|\d+)[a-z]?"
MC_RE = re.compile(r"⟦MC:(c\d+)⟧")
TAG_END_RE = re.compile(r"\((" + EQ_NUM + r")\)$")
TAG_FULL_RE = re.compile(rf"^\(({EQ_NUM})\)$")
PAREN_MAP = str.maketrans({"ð": "(", "Þ": ")"})

# Arabic or (upper-case) Roman numbers; "Figure 1 shows ..." (no delimiter, lower-case verb) is body prose.
CAPTION_EN = re.compile(
    r"^(?:fig(?:ure)?\.?|table)\s*(?:[A-Z]?\d+(?:\.\d+)*(?!\.?\d)|(?-i:[IVXL]+))\b"
    r"(?!\s+(?-i:shows?|illustrates?|characteri[sz]es?|presents?|summari[sz]es?|depicts?|compares?|plots?|lists?|reports?|demonstrates?|gives?|displays?|indicates?|is|are|has|have|provides?|describes?|contains?)\b)", re.I)
HEADING_EN = re.compile(
    r"^(?:(?:\d+|[A-Z])(?:\.\d+)*\.?\s+[A-Z]|[IVX]{1,5}\.\s+[A-Z]|abstract\b|references\b|"
    r"bibliography\b|acknowledg\w*\b|appendix\b)",
    re.I,
)
LIST_ITEM_RE = re.compile(r"^\s*(?:[•◦▪‣]|\(?[ivxlcdm]+\)|\d+[.)])\s+(?=\S)", re.I)

MATH_FONT_V2 = re.compile(
    r"math|cmmi|cmsy|cmex|msam|msbm|mtsy|mtex|mtmi|mtsyn|rtxmi|txsy|txex|symbol|stix|"
    r"advp4c|advmath|advsymbol|advpsmp|advpsmsam|advpsmsbm|advgreek|advpi|"
    r"euex|eufm|eurm|eusm|universalmath|lucidamath|fourier",
    re.I,
)
CUSTOM_SYM_FONT_RE = re.compile(
    r"advp4c|advmath|advsymbol|advpsmp|advpsmsam|advgreek|advpi|cmex|txex",
    re.I,
)
ITALIC_V2 = re.compile(
    r"italic|ital$|gulliv-i|(?:^|[-_.])(?:ti|it|i)$|oblique|slanted|cmmi|mtmi|rtxmi",
    re.I,
)
CAL_FONT_RE = re.compile(r"cmsy|txsy|mtsy|mtsyn|eusm|callig|rsfso|mathscr", re.I)
BB_FONT_RE = re.compile(r"msbm|advpsmsbm|bbm|dsrom|blackboard", re.I)
BOLD_FONT_RE = re.compile(r"bold|cmb|cmbx|[-_]b(?:x|it)?$|demi|heavy", re.I)

ADVP4C_CHAR_MAP = str.maketrans({"¼": "=", "þ": "+", "ð": "(", "Þ": ")", "À": "−"})

GREEK_TO_LATEX = {
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta",
    "ε": r"\varepsilon", "ϵ": r"\epsilon", "ζ": r"\zeta", "η": r"\eta",
    "θ": r"\theta", "ϑ": r"\vartheta", "ι": r"\iota", "κ": r"\kappa",
    "λ": r"\lambda", "μ": r"\mu", "ν": r"\nu", "ξ": r"\xi",
    "π": r"\pi", "ρ": r"\rho", "σ": r"\sigma", "ς": r"\varsigma",
    "τ": r"\tau", "υ": r"\upsilon", "φ": r"\varphi", "ϕ": r"\phi",
    "χ": r"\chi", "ψ": r"\psi", "ω": r"\omega",
    "Γ": r"\Gamma", "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda",
    "Ξ": r"\Xi", "Π": r"\Pi", "Σ": r"\Sigma", "Υ": r"\Upsilon",
    "Φ": r"\Phi", "Ψ": r"\Psi", "Ω": r"\Omega",
}

UNICODE_CHAR_AND_STYLE: dict[str, tuple[str, str]] = {"ℎ": ("h", "italic")}
for _offset, _base, _style in [
    (0x1D400, ord("A"), "bold"),
    (0x1D41A, ord("a"), "bold"),
    (0x1D434, ord("A"), "italic"),
    (0x1D44E, ord("a"), "italic"),
    (0x1D468, ord("A"), "bold"),
    (0x1D482, ord("a"), "bold"),
    (0x1D49C, ord("A"), "cal"),
    (0x1D4B6, ord("a"), "cal"),
    (0x1D538, ord("A"), "bb"),
    (0x1D552, ord("a"), "bb"),
]:
    for _i in range(26):
        UNICODE_CHAR_AND_STYLE[chr(_offset + _i)] = (chr(_base + _i), _style)

for _ch, _asc in [("ℬ", "B"), ("ℰ", "E"), ("ℱ", "F"), ("ℋ", "H"), ("ℐ", "I"), ("ℒ", "L"), ("ℳ", "M"), ("ℛ", "R")]:
    UNICODE_CHAR_AND_STYLE[_ch] = (_asc, "cal")
for _ch, _asc in [("ℂ", "C"), ("ℍ", "H"), ("ℕ", "N"), ("ℙ", "P"), ("ℚ", "Q"), ("ℝ", "R"), ("ℤ", "Z")]:
    UNICODE_CHAR_AND_STYLE[_ch] = (_asc, "bb")

for _offset, _gseq, _gstyle in [
    (0x1D6A8, "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΘΣΤΥΦΧΨΩ", "bold"),
    (0x1D6C2, "αβγδεζηθικλμνξοπρςστυφχψω", "bold"),
    (0x1D6E2, "ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΘΣΤΥΦΧΨΩ", "italic"),
    (0x1D6FC, "αβγδεζηθικλμνξοπρςστυφχψω", "italic"),
]:
    for _i, _ch in enumerate(_gseq):
        UNICODE_CHAR_AND_STYLE[chr(_offset + _i)] = (_ch, _gstyle)


def union_boxes(boxes) -> list[float]:
    b_list = list(boxes)
    return [
        min(b[0] for b in b_list),
        min(b[1] for b in b_list),
        max(b[2] for b in b_list),
        max(b[3] for b in b_list),
    ]


def _dump_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


@dataclass
class Line:
    page: int
    glyphs: list[dict]
    source: int
    column: int | None = None
    edge: tuple[float, float] = (0.0, 0.0)
    eq_number: str | None = None
    kind: str = "paragraph"
    flags: list[str] = field(default_factory=list)

    @property
    def bbox(self) -> list[float]:
        return union_boxes(g["bbox"] for g in self.glyphs)

    @property
    def text(self) -> str:
        return "".join(g["text"] for g in self.glyphs).strip()

    @property
    def size(self) -> float:
        return statistics.median(g["size"] for g in self.glyphs if g["text"].strip())


def is_glyph_code(char: str) -> bool:
    """Non-whitespace ASCII controls / PUA: font-private glyph codes that must never reach prose."""
    return ("\x01" <= char <= "\x08") or char in "\x0b\x0c" or ("\x0e" <= char <= "\x1f") or ("\ue000" <= char <= "\uf8ff")


ABSTRACT_RUN_RE = re.compile(r"^abstract\s*[—–:.\-]\s*\S+(?:\s+\S+){2,}", re.I)
# All-caps section titles can be set smaller than body text and land low on the page.
CAPS_HEADING_RE = re.compile(
    r"^(?:(?:\d+|[IVX]{1,5})\.\s+[A-Z]{2,}[A-Z &:,\-]*|REFERENCES|BIBLIOGRAPHY|ACKNOWLEDGE?MENTS?|APPENDIX(?:\s+[A-Z])?)$"
)
ALGORITHM_RE = re.compile(r"^Algorithm\s+\d+\b")
REGION_HEADING_RE = re.compile(r"^\s*(?:Algorithm\s+\d|(?:TABLE|Table)\s+[IVX\d])")


def is_algorithm_title(line: "Line") -> bool:
    m = ALGORITHM_RE.match(line.text)
    if not m:
        return False
    rest = line.text[m.end():].lstrip()
    return rest.startswith(":") or bool(re.search(r"bold|medi|cmbx", line.glyphs[0]["font"], re.I))


def _is_wrapper_cover_text(text: str) -> bool:
    return (
        ("JSTOR" in text and any(k in text for k in ("not-for-profit service", "Your use of the JSTOR archive")))
        or ("Full Terms & Conditions of access and use can be found at" in text and "tandfonline.com" in text)
        or ("Delft University of Technology" in text and "Document Version" in text and "Citation (APA)" in text)
        or ("Munich Personal RePEc Archive" in text and "MPRA Paper No." in text)
    )


def leading_cover_pages(doc: fitz.Document) -> list[int]:
    """1-based page numbers of leading institutional-repository or publisher wrapper cover sheets."""
    skipped: list[int] = []
    for idx in range(min(2, max(0, len(doc) - 1))):
        text = re.sub(r"\s+", " ", doc[idx].get_text())
        if _is_wrapper_cover_text(text):
            skipped.append(idx + 1)
        else:
            break
    return skipped


def is_math_symbol(char: str) -> bool:
    n = ord(char)
    return (
        char in "=+<>^_±×÷−·"
        or 0x370 <= n <= 0x3FF
        or 0x2032 <= n <= 0x2037
        or 0x2061 <= n <= 0x209F
        or 0x2100 <= n <= 0x22FF
        or 0x2308 <= n <= 0x230B
        or 0x27C0 <= n <= 0x27EF
        or 0x2980 <= n <= 0x2AFF
        or 0x1D400 <= n <= 0x1D7FF
    )


def math_mask(line: Line) -> list[bool]:
    glyphs = line.glyphs
    text = "".join(g["text"] for g in glyphs)
    words: dict[int, str] = {}
    for m in re.finditer(r"[A-Za-z]+", text):
        for idx in range(m.start(), m.end()):
            words[idx] = m.group()
    emphasis: set[int] = set()
    start = 0
    while start < len(glyphs):
        end = start + 1
        while end < len(glyphs) and glyphs[end]["font"] == glyphs[start]["font"]:
            end += 1
        run = "".join(g["text"] for g in glyphs[start:end])
        toks = re.findall(r"[A-Za-z]+", run)
        if (
            ITALIC_V2.search(glyphs[start]["font"])
            and len(toks) >= 2
            and any(len(t) > 1 for t in toks)
            and not any(is_math_symbol(c) for c in run)
        ):
            emphasis.update(range(start, end))
        start = end

    literal_chars: set[int] = set()
    for m in re.finditer(r"(?:https?://\S+|www\.\S+|\S+@\S+)", text, re.I):
        end_pos = m.end()
        while end_pos > m.start() and text[end_pos - 1] in ".,;:)]}>'\"":
            end_pos -= 1
        literal_chars.update(range(m.start(), end_pos))

    mask: list[bool] = []
    neutral: list[bool] = []
    for i, g in enumerate(glyphs):
        if i in literal_chars:
            mask.append(False)
            neutral.append(False)
            continue
        ch, font = g["text"], g["font"]
        word = words.get(i, "")
        m_font = bool(MATH_FONT_V2.search(font)) and not ("stix" in font.lower() and "general" in font.lower())
        italic_var = bool(ITALIC_V2.search(font)) and len(word) == 1 and i not in emphasis
        mask.append(is_glyph_code(ch) or bool(ch.strip() and (m_font or italic_var or is_math_symbol(ch))))
        neutral.append(
            ch.isspace()
            or ch.isdigit()
            or ch in "()[]{}|,.;:'!/-"
            or (len(word) == 1 and ch.isascii() and ch.isalpha())
        )

    changed = True
    while changed:
        changed = False
        for i, g in enumerate(glyphs):
            if mask[i] or not neutral[i]:
                continue
            for j in (i - 1, i + 1):
                if 0 <= j < len(glyphs) and mask[j]:
                    a, b = sorted((g, glyphs[j]), key=lambda x: x["bbox"][0])
                    if b["bbox"][0] - a["bbox"][2] <= max(g["size"], glyphs[j]["size"]) * 0.65:
                        mask[i] = True
                        changed = True
                        break
    return mask


_BROKEN_LIGATURES: tuple[tuple[str, str], ...] = (
    ("T", "Th"),
    ("t", "tt"),
    ("f", "ft"),
    ("f", "ff"),
    ("f", "fi"),
    ("f", "fl"),
    ("f", "ffi"),
    ("f", "ffl"),
)


def _pdftotext_vocabs(pdf_path: Path | None) -> tuple[dict[int, set[str]], set[str]]:
    """Extract per-page and document alphabetic word sets via `pdftotext` to repair broken ToUnicode ligatures."""
    if not pdf_path or not shutil.which("pdftotext"):
        return {}, set()
    try:
        import subprocess
        proc = subprocess.run(
            ["pdftotext", "-layout", str(pdf_path), "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except Exception:
        return {}, set()
    if proc.returncode != 0 or not proc.stdout:
        return {}, set()
    by_page: dict[int, set[str]] = {}
    all_words: set[str] = set()
    for p_idx, chunk in enumerate(proc.stdout.split("\f"), 1):
        words = {w for w in re.findall(r"[A-Za-z]{2,}", chunk)}
        if words:
            by_page[p_idx] = words
            all_words |= words
    return by_page, all_words


def _repair_broken_ligatures(glyphs: list[dict], page_vocab: set[str], doc_vocab: set[str]) -> list[dict]:
    """Expand 1-char broken ligature glyphs (`Tis`->`This`, `htp`->`http`, `Lyf`->`Lyft`) into 1-char glyph dicts."""
    if not doc_vocab:
        return glyphs
    out: list[dict] = []
    n = len(glyphs)
    i = 0
    while i < n:
        g = glyphs[i]
        if not (len(g["text"]) == 1 and g["text"].isascii() and g["text"].isalpha() and not MATH_FONT_V2.search(g["font"])):
            out.append(g)
            i += 1
            continue
        j = i + 1
        while j < n and len(glyphs[j]["text"]) == 1 and glyphs[j]["text"].isascii() and glyphs[j]["text"].isalpha() and not MATH_FONT_V2.search(glyphs[j]["font"]):
            j += 1
        word = "".join(x["text"] for x in glyphs[i:j])
        is_short_italic = len(word) <= 3 and any(ITALIC_V2.search(x["font"]) for x in glyphs[i:j])
        if len(word) < 2 or is_short_italic or word in page_vocab or word in doc_vocab:
            out.extend(glyphs[i:j])
            i = j
            continue
        repl_plan: dict[int, str] | None = None
        for vocab in (page_vocab, doc_vocab):
            if not vocab:
                continue
            hits: dict[str, dict[int, str]] = {}
            for pos, ch in enumerate(word):
                for src_ch, lig in _BROKEN_LIGATURES:
                    if ch == src_ch:
                        cand = word[:pos] + lig + word[pos + 1 :]
                        if cand in vocab:
                            hits.setdefault(cand, {pos: lig})
            if len(hits) == 1:
                repl_plan = next(iter(hits.values()))
                break
        if not repl_plan:
            out.extend(glyphs[i:j])
            i = j
            continue
        for offset, orig_g in enumerate(glyphs[i:j]):
            lig = repl_plan.get(offset)
            if not lig:
                out.append(orig_g)
                continue
            x0, y0, x1, y1 = orig_g["bbox"]
            step = (x1 - x0) / len(lig)
            for k, ch in enumerate(lig):
                out.append({
                    **orig_g,
                    "text": ch,
                    "bbox": [x0 + step * k, y0, x0 + step * (k + 1), y1],
                })
        i = j
    return out


def read_lines(doc: fitz.Document, pdf_path: Path | None = None) -> list[list[Line]]:
    pages: list[list[Line]] = []
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_LIGATURES
    page_vocabs, doc_vocab = _pdftotext_vocabs(pdf_path)
    for p_num, page in enumerate(doc, 1):
        lines: list[Line] = []
        p_vocab = page_vocabs.get(p_num, set())
        has_rot = bool(page.rotation)
        rot_mat = page.rotation_matrix if has_rot else None
        lin_rot = fitz.Matrix(rot_mat.a, rot_mat.b, rot_mat.c, rot_mat.d, 0.0, 0.0) if rot_mat is not None else None
        for bi, block in enumerate(page.get_text("rawdict", flags=flags)["blocks"]):
            if block["type"] != 0:
                continue
            for line in block["lines"]:
                glyphs: list[dict] = []
                boundaries: list[int] = []
                for span in line["spans"]:
                    boundaries.append(len(glyphs))
                    for ch in span["chars"]:
                        if rot_mat is not None:
                            rb = fitz.Rect(ch["bbox"]) * rot_mat
                            cbbox = [rb.x0, rb.y0, rb.x1, rb.y1]
                        else:
                            cbbox = list(ch["bbox"])
                        glyphs.append({
                            "text": ch["c"],
                            "bbox": cbbox,
                            "font": span["font"],
                            "size": span["size"],
                        })
                if glyphs and any(g["text"].strip() for g in glyphs):
                    if doc_vocab:
                        # Repair broken ToUnicode ligatures per span so span boundary indices stay aligned.
                        repaired_glyphs: list[dict] = []
                        repaired_bounds: list[int] = []
                        b_ends = boundaries[1:] + [len(glyphs)]
                        for b_start, b_end in zip(boundaries, b_ends):
                            repaired_bounds.append(len(repaired_glyphs))
                            repaired_glyphs.extend(_repair_broken_ligatures(glyphs[b_start:b_end], p_vocab, doc_vocab))
                        glyphs = repaired_glyphs
                        boundaries = repaired_bounds
                    item = Line(p_num, glyphs, bi)
                    msk = math_mask(item)
                    for idx in reversed(boundaries):
                        if not 0 < idx < len(msk):
                            continue
                        prev, first = glyphs[idx - 1], glyphs[idx]
                        gap = first["bbox"][0] - prev["bbox"][2]
                        small_caps = (  # IEEE "R" + smaller "EFERENCES": one word, not two
                            prev["text"].isupper()
                            and first["text"].isupper()
                            and first["size"] < prev["size"] * 0.9
                            and gap < first["size"] * 0.15
                            and (idx < 2 or not glyphs[idx - 2]["text"].isalpha())
                        )
                        note_marker = (
                            prev["text"].isalnum()
                            and prev["size"] < first["size"] * 0.85
                            and prev["bbox"][3] < first["bbox"][3] - first["size"] * 0.2
                        )
                        if (
                            gap > max(0.25, min(prev["size"], first["size"]) * 0.05)
                            and not prev["text"].isspace()
                            and not first["text"].isspace()
                            and not (msk[idx - 1] and msk[idx])
                            and not note_marker
                            and not small_caps
                        ):
                            glyphs.insert(
                                idx,
                                dict(prev, text=" ", bbox=[prev["bbox"][2], first["bbox"][1], first["bbox"][0], first["bbox"][3]]),
                            )
                    raw_dir = line.get("dir", (1, 0))
                    if lin_rot is not None:
                        dp = fitz.Point(raw_dir[0], raw_dir[1]) * lin_rot
                        is_horiz = abs(dp.x - 1.0) < 0.05 and abs(dp.y) < 0.05
                    else:
                        is_horiz = raw_dir == (1, 0)
                    if not is_horiz:
                        item.flags.append("rotated_text")
                    lines.append(item)
        pages.append(lines)
    return pages


def remove_furniture(pages: list[list[Line]], doc: fitz.Document):
    repeated = defaultdict(set)

    def _sig(ln: Line):
        b = ln.bbox
        rect = doc[ln.page - 1].rect
        if b[1] > rect.height * 0.08 and b[3] < rect.height * 0.92:
            return None
        return (re.sub(r"\s+", " ", ln.text), round(b[0] / 12), round(b[1] / rect.height * 100))

    for lines in pages:
        for ln in lines:
            k = _sig(ln)
            if k:
                repeated[k].add(ln.page)

    kept, dropped = [], []
    for lines in pages:
        local = []
        for ln in lines:
            k = _sig(ln)
            rect = doc[ln.page - 1].rect
            margin_num = (ln.bbox[1] < rect.height * 0.10 or ln.bbox[3] > rect.height * 0.85) and re.fullmatch(
                r"(?:page\s+)?(?:\d+(?:\s*(?:of|/)\s*\d+)?|[ivxlcdmIVXLCDM]+)", ln.text, re.I
            )
            reason = "page_number" if margin_num else ("repeated_margin" if k and len(repeated[k]) >= 2 else None)
            if reason:
                dropped.append({"page": ln.page, "text": ln.text, "reason": reason})
            else:
                local.append(ln)
        kept.append(local)
    return kept, dropped


def _is_text_box(inside: list[Line]) -> bool:
    """A framed table / algorithm / theorem box or backdrop, not a figure."""
    if any(REGION_HEADING_RE.match(ln.text) for ln in inside):
        return True
    letters = [len(re.findall(r"[A-Za-z]", ln.text)) for ln in inside]
    long_lines = sum(n >= 20 for n in letters)
    # many short labels alone add up to 180 letters inside real figures
    return long_lines >= 3 or (long_lines >= 2 and sum(letters) >= 180)


def remove_figures(pages: list[list[Line]], doc: fitz.Document):
    kept, dropped = [], []
    for lines, page in zip(pages, doc):
        rot_mat = page.rotation_matrix if page.rotation else None
        regions = []
        for img in page.get_images():
            for raw_rect in page.get_image_rects(img):
                rect = raw_rect * rot_mat if rot_mat is not None else raw_rect
                vis = rect & page.rect
                w, h = vis.width / page.rect.width, vis.height / page.rect.height
                if w * h < 0.5 and not (w >= 0.8 and h >= 0.5):  # else: scanned-page background layer
                    regions.append(rect)
        clusters: list[tuple[fitz.Rect, int]] = []
        for d in page.get_drawings():
            rect = fitz.Rect(d["rect"]) * rot_mat if rot_mat is not None else fitz.Rect(d["rect"])
            cnt = sum(4 if it[0] == "re" else 1 for it in d["items"])
            if rect.width > page.rect.width * 0.95 and rect.height > page.rect.height * 0.95:
                continue
            pending = True
            while pending:
                pending = False
                for idx, (other, items) in enumerate(clusters):
                    if fitz.Rect(rect.x0 - 3, rect.y0 - 3, rect.x1 + 3, rect.y1 + 3).intersects(
                        fitz.Rect(other.x0 - 1, other.y0 - 1, other.x1 + 1, other.y1 + 1)
                    ):
                        rect |= other
                        cnt += items
                        clusters.pop(idx)
                        pending = True
                        break
            clusters.append((rect, cnt))
        regions.extend(r for r, c in clusters if c >= 8 and r.width >= 40 and r.height >= 30)
        centers = [fitz.Point((ln.bbox[0] + ln.bbox[2]) / 2, (ln.bbox[1] + ln.bbox[3]) / 2) for ln in lines]
        regions = [r for r in regions if not _is_text_box([ln for ln, c in zip(lines, centers) if c in r])]
        local = []
        for ln, ctr in zip(lines, centers):
            if not CAPTION_EN.match(ln.text) and any(ctr in r for r in regions):
                dropped.append({"page": ln.page, "text": ln.text, "reason": "figure"})
            else:
                local.append(ln)
        kept.append(local)
    return kept, dropped


def coalesce_lines(lines: list[Line]) -> list[Line]:
    merged: list[Line] = []
    for ln in lines:
        b = ln.bbox
        prev = next(
            (
                l for l in reversed(merged[-12:])
                if l.column == ln.column
                and abs(l.bbox[3] - b[3]) < max(3, l.size * 0.38, ln.size * 0.38)
                and min(l.bbox[2], b[2]) - max(l.bbox[0], b[0]) < max(l.size, ln.size) * 1.5
                and "rotated_text" not in (l.flags + ln.flags)
            ),
            None,
        )
        if prev is None:
            merged.append(ln)
            continue
        parts = sorted([prev.glyphs, ln.glyphs], key=lambda gs: min(g["bbox"][0] for g in gs))
        if parts[1][0]["bbox"][0] - parts[0][-1]["bbox"][2] > ln.size * 0.2:
            parts[0] = parts[0] + [dict(parts[0][-1], text=" ")]
        prev.glyphs = parts[0] + parts[1]
    return merged


def _merge_inline_math_fragments(lines: list[Line]) -> list[Line]:
    """Absorb floating primes, accents, and inline fraction numerators back into their host prose line."""
    if len(lines) < 2:
        return lines
    absorbed: set[int] = set()
    for idx, ln in enumerate(lines):
        if _prose_dominates(ln) or "rotated_text" in ln.flags or CAPTION_EN.match(ln.text):
            continue
        # Never absorb lines containing real prose/reference words (e.g., "[CrossRef]", "et al.")
        if re.search(r"[A-Za-z]{3,}", ln.text):
            continue
        msk = math_mask(ln)
        non_ws = [m for g, m in zip(ln.glyphs, msk) if g["text"].strip()]
        if not non_ws or (sum(non_ws) / len(non_ws)) < 0.7:
            continue
        b = ln.bbox
        w = b[2] - b[0]
        if len(ln.text) > 36:
            continue
        # Search nearby prose lines in the same column whose horizontal span encloses this fragment
        best_host: int | None = None
        best_dist = 999.0
        for cand_idx in range(max(0, idx - 2), min(len(lines), idx + 3)):
            if cand_idx == idx or cand_idx in absorbed:
                continue
            host = lines[cand_idx]
            if host.column != ln.column or host.page != ln.page or not _prose_dominates(host):
                continue
            hb = host.bbox
            hw = hb[2] - hb[0]
            if w > hw * 0.55:
                continue
            # Fragment must lie horizontally within the host prose line
            if b[0] < hb[0] - 4.0 or b[2] > hb[2] + 4.0:
                continue
            # Must vertically overlap or sit immediately adjacent (<= 1.5pt) to host line
            v_gap = max(hb[1] - b[3], b[1] - hb[3], 0.0)
            if v_gap <= 1.5:
                dist = abs(((b[1] + b[3]) / 2.0) - ((hb[1] + hb[3]) / 2.0))
                if dist < best_dist:
                    best_dist = dist
                    best_host = cand_idx
        if best_host is not None:
            host = lines[best_host]
            # Insert fragment glyphs into host sorted by x0 so inline math stays unified
            host.glyphs = sorted(host.glyphs + ln.glyphs, key=lambda g: (g["bbox"][0], g["bbox"][1]))
            absorbed.add(idx)
    return [ln for i, ln in enumerate(lines) if i not in absorbed]


def _band_gutter(prose: list[Line], width: float) -> float | None:
    """Gutter x if some vertical band free of full-width lines holds side-by-side text columns.

    Tolerates full-width abstracts / tables above or below and deeply indented references or pseudocode.
    """
    left = [l for l in prose if l.bbox[2] < width * 0.53]
    right = [l for l in prose if l.bbox[0] > width * 0.47]
    cuts = sorted((l.bbox[1], l.bbox[3]) for l in prose if l.bbox[0] <= width * 0.47 and l.bbox[2] >= width * 0.53)
    edges = [(float("-inf"), float("-inf")), *cuts, (float("inf"), float("inf"))]
    for (_, top), (bottom, _) in zip(edges, edges[1:]):
        lb = [l for l in left if top - 2 <= l.bbox[1] and l.bbox[3] <= bottom + 2]
        rb = [l for l in right if top - 2 <= l.bbox[1] and l.bbox[3] <= bottom + 2]
        if len(lb) < 3 or len(rb) < 3:
            continue
        y0 = max(min(l.bbox[1] for l in lb), min(l.bbox[1] for l in rb))
        y1 = min(max(l.bbox[3] for l in lb), max(l.bbox[3] for l in rb))
        lb = [l for l in lb if l.bbox[3] > y0 and l.bbox[1] < y1]
        rb = [l for l in rb if l.bbox[3] > y0 and l.bbox[1] < y1]
        if len(lb) < 3 or len(rb) < 3:
            continue
        # narrow cells are a table, not running text
        if any(statistics.median(l.bbox[2] - l.bbox[0] for l in col) < width * 0.25 for col in (lb, rb)):
            continue
        left_end, right_start = max(l.bbox[2] for l in lb), min(l.bbox[0] for l in rb)
        if left_end <= right_start + 4:
            return (left_end + right_start) / 2
    return None


def order_page(lines: list[Line], rect: fitz.Rect) -> tuple[list[Line], int]:
    prose = [l for l in lines if len(re.sub(r"[^a-zA-Z]", "", l.text)) >= 18 and "rotated_text" not in l.flags]
    left = [l for l in prose if l.bbox[0] < rect.width * 0.35 and l.bbox[2] < rect.width * 0.59]
    right = [l for l in prose if rect.width * 0.43 < l.bbox[0] < rect.width * 0.75]
    two = len(left) >= 3 and len(right) >= 3
    if two:
        wide = [l for l in prose if l.bbox[0] < rect.width * 0.35 and l.bbox[2] > rect.width * 0.75]
        two = len(wide) < min(len(left), len(right))
        for col in (left, right):
            st = statistics.median(l.bbox[0] for l in col)
            ind = max(12, statistics.median(l.size for l in col) * 1.6)
            ws = [l.bbox[2] - l.bbox[0] for l in col]
            two = (
                two
                and sum(abs(l.bbox[0] - st) <= ind for l in col) >= len(col) * 0.75
                and statistics.median(ws) >= rect.width * 0.23
            )
    right_start = statistics.median(l.bbox[0] for l in right) if two else 0.0
    gutter = (max(l.bbox[2] for l in left) + right_start) / 2 if two else 0.0
    if two and max(l.bbox[2] for l in left) > right_start + 4:
        two = False
    if not two:
        band_gutter = _band_gutter(prose, rect.width)
        if band_gutter is not None:
            two, gutter = True, band_gutter

    # Detect asymmetric narrow left metadata sidebar ONLY on page 1 with bibliographic/Elsevier keywords
    # (prevents misfiring on single-column nomenclature tables on later pages)
    SIDEBAR_META_RE = re.compile(
        r"(?:\b(?:citation:|received\b|accepted\b|published\b|copyright:|doi:|issn|license|"
        r"academic\s+editor:|publisher['’]s\s+note|keywords?:|available\s+online|article\s+history)|"
        r"a\s*r\s*t\s*i\s*c\s*l\s*e\s+i\s*n\s*f\s*o)",
        re.I,
    )
    is_page_one = bool(lines) and all(l.page == 1 for l in lines)
    sidebar_x = 0.0
    if not two and is_page_one:
        side_cands = [
            l for l in lines
            if l.bbox[1] > rect.height * 0.15
            and l.bbox[2] < rect.width * 0.28
            and (l.bbox[2] - l.bbox[0]) < rect.width * 0.25
        ]
        side_text = " ".join(l.text for l in side_cands)
        if len(side_cands) >= 6 and SIDEBAR_META_RE.search(side_text):
            s_right = max(l.bbox[2] for l in side_cands)
            s_ymin = min(l.bbox[1] for l in side_cands)
            s_ymax = max(l.bbox[3] for l in side_cands)
            main_overlap = [
                l for l in prose
                if l.bbox[0] >= s_right + 5.0 and l.bbox[3] >= s_ymin and l.bbox[1] <= s_ymax
            ]
            if len(main_overlap) >= 6:
                sidebar_x = s_right + 2.5

    for ln in lines:
        b = ln.bbox
        if two:
            ln.column = 0 if b[2] <= gutter + 3 else 1 if b[0] >= gutter - 3 else None
        elif sidebar_x > 0.0:
            if b[1] <= rect.height * 0.20:
                ln.column = None
            else:
                ln.column = -1 if b[2] <= sidebar_x else (1 if b[0] >= sidebar_x else None)
        else:
            ln.column = None

    lines = coalesce_lines(lines)
    groups = defaultdict(list)
    for ln in lines:
        groups[ln.column].append(ln)
    for _, grp in groups.items():
        loc = [l for l in grp if len(l.text) >= 30] or grp
        ed = (min(l.bbox[0] for l in loc), max(l.bbox[2] for l in loc))
        for l in grp:
            l.edge = ed
    if two:
        wide_l = sorted(groups[None], key=lambda l: (l.bbox[1], l.bbox[0]))
        ordered, rem = [], groups[0] + groups[1]
        for ln in wide_l:
            before = [l for l in rem if (l.bbox[1] + l.bbox[3]) / 2 < ln.bbox[1]]
            ordered.extend(sorted(before, key=lambda l: (l.column, l.bbox[1], l.bbox[0])))
            b_ids = {id(l) for l in before}
            rem = [l for l in rem if id(l) not in b_ids]
            ordered.append(ln)
        ordered.extend(sorted(rem, key=lambda l: (l.column, l.bbox[1], l.bbox[0])))
    elif sidebar_x > 0.0:
        # Place top full-width title/authors, then left sidebar metadata (front matter), then main body column
        ordered = (
            sorted(groups[None], key=lambda l: (l.bbox[1], l.bbox[0]))
            + sorted(groups[-1], key=lambda l: (l.bbox[1], l.bbox[0]))
            + sorted(groups[1], key=lambda l: (l.bbox[1], l.bbox[0]))
        )
    else:
        ordered = sorted(lines, key=lambda l: (l.bbox[1], l.bbox[0]))
    ordered = _merge_inline_math_fragments(ordered)
    return ordered, (2 if two else 1)


def _column_right_edges(spans: list[tuple], page_width: float) -> list[float]:
    local = [s for s in spans if (s[4][2] - s[1]) < page_width * 0.48]
    left = [s for s in local if s[1] < page_width * 0.22]
    right = [s for s in local if page_width * 0.40 < s[1] < page_width * 0.62]
    edges: list[float] = []
    page_right = max((s[4][2] for s in spans), default=0.0)
    if len(left) >= 5:
        le = max(s[4][2] for s in left)
        if page_width * 0.42 <= le <= page_width * 0.58 and page_right - le > page_width * 0.25:
            edges.append(le)
    if len(right) >= 5:
        re_edge = max(s[4][2] for s in right)
        if abs(re_edge - page_right) <= 8:
            edges.append(re_edge)
    if spans and not any(abs(page_right - e) <= 8 for e in edges):
        edges.append(page_right)
    return edges


def _adjacent_prose(spans: list[tuple], y: float, x0: float, text: str) -> bool:
    for y2, x2, text2, font2, bbox2 in spans:
        if abs(y2 - y) > 3 or text2 == text or "STIX" in font2 or x2 >= x0:
            continue
        if re.fullmatch(r"\(?[A-Za-z](?:[-+*/^][A-Za-z0-9])+\)?", text2):
            continue
        if len(re.sub(r"[^A-Za-z]", "", text2)) < 2:
            if re.fullmatch(r"[A-Z]\.", text2) and 0 <= x0 - bbox2[2] <= 12 and _adjacent_prose(spans, y2, x2, text2):
                return True
            continue
        if x0 - bbox2[2] <= 12:
            return True
    return False


def pdf_tag_hits(doc: fitz.Document) -> list[dict]:
    candidates: list[tuple[dict, bool]] = []
    standalone_tags: set[tuple] = set()
    for page_idx, page in enumerate(doc):
        top, bottom = 46, page.rect.height - 50
        spans = []
        col_lines = []
        for block in page.get_text("dict")["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                lx0, ly0, lx1, ly1 = line["bbox"]
                if top <= ly0 <= bottom and line.get("dir", (1, 0)) == (1, 0):
                    col_lines.append((ly0, lx0, "", "", (lx0, ly0, lx1, ly1)))
                parts = [sp for sp in line["spans"] if sp["text"].strip()]
                joined_t = "".join(sp["text"].strip() for sp in parts).translate(PAREN_MAP)
                merged = None
                if len(parts) >= 2 and TAG_FULL_RE.match(joined_t):
                    xs0, ys0, xs1, ys1 = zip(*(sp["bbox"] for sp in parts))
                    merged = {"text": joined_t, "font": parts[0]["font"], "bbox": (min(xs0), min(ys0), max(xs1), max(ys1))}
                tag_only = TAG_FULL_RE.fullmatch(joined_t) is not None
                for sp in ([merged] if merged else line["spans"]):
                    txt = sp["text"].strip()
                    if not txt:
                        continue
                    x0, y0, x1, y1 = sp["bbox"]
                    if y0 < top or y0 > bottom:
                        continue
                    if tag_only:
                        standalone_tags.add((page_idx, (x0, y0, x1, y1)))
                    spans.append((y0, x0, txt, sp["font"], (x0, y0, x1, y1)))
        spans.sort()
        edges = _column_right_edges(col_lines, page.rect.width)
        for y, x, txt, _, bbox in spans:
            m = TAG_FULL_RE.match(txt.translate(PAREN_MAP))
            if not m or _adjacent_prose(spans, y, x, txt):
                continue
            on_edge = any(abs(bbox[2] - e) <= 8 for e in edges)
            candidates.append(({"num": m.group(1), "page": page_idx, "bbox": bbox}, on_edge))

    shared = [round(h["bbox"][2]) for h, on_e in candidates if on_e]
    tag_edge = max(set(shared), key=shared.count) if len(shared) >= 3 else None
    accepted = [h for h, on_e in candidates if on_e or (tag_edge is not None and abs(h["bbox"][2] - tag_edge) <= 2)]

    def _est_edges(hs: list[dict], side: int) -> list[int]:
        nums: dict[int, set[str]] = {}
        for h in hs:
            nums.setdefault(round(h["bbox"][side]), set()).add(h["num"])
        return [e for e, ns in nums.items() if len(ns) >= 3]

    left_edges = _est_edges(accepted, 0)
    # Journals that number on the LEFT margin never pass the right-edge test above, so also take the
    # edge from stand-alone tags that share one x position in the left part of the page (±6 pt: scans).
    margin = sorted(
        (h for h, _ in candidates
         if (h["page"], h["bbox"]) in standalone_tags and h["bbox"][0] < doc[h["page"]].rect.width * 0.25),
        key=lambda h: h["bbox"][0],
    )
    for anchor in margin:
        if len({h["num"] for h in margin if 0 <= h["bbox"][0] - anchor["bbox"][0] <= 6}) >= 3:
            left_edges.append(round(anchor["bbox"][0]))
    left_aligned = [
        h for h, _ in candidates
        if (h["page"], h["bbox"]) in standalone_tags and any(abs(h["bbox"][0] - e) <= 6 for e in left_edges)
    ]
    right_edges = _est_edges(accepted + left_aligned, 2)
    return [
        h for h, on_e in candidates
        if on_e
        or (tag_edge is not None and abs(h["bbox"][2] - tag_edge) <= 2)
        or (
            (h["page"], h["bbox"]) in standalone_tags
            and (any(abs(h["bbox"][0] - e) <= 6 for e in left_edges) or any(abs(h["bbox"][2] - e) <= 2 for e in right_edges))
        )
    ]


def _prose_dominates(line: Line) -> bool:
    msk = math_mask(line)
    plain = "".join(g["text"] if not m else " " for g, m in zip(line.glyphs, msk))
    words = [w for w in re.findall(r"[A-Za-z]+", plain) if re.fullmatch(r"[A-Z]?[a-z]{2,}", w)]
    return sum(map(len, words)) > sum(c.isalpha() for c in line.text) / 2


def _is_sentence(txt: str) -> bool:
    n = len(re.findall(r"[A-Za-z]{2,}", txt))
    return n >= 14 or (n >= 8 and txt.endswith(".") and not HEADING_EN.match(txt))


def _is_running_prose(txt: str) -> bool:
    """A body line whose OCR font size jittered upward (starts mid-sentence, hyphenated or sentence-like)."""
    if len(re.findall(r"[A-Za-z]{2,}", txt)) < 6:
        return False
    if txt[0].islower():
        return True
    return not HEADING_EN.match(txt) and (txt.endswith(("-", ",", ".")) or bool(re.search(r"[a-z]{2}\. [A-Z][a-z]", txt)))


def mark_abstract_runs(lines: list[Line]) -> None:
    """Keep a bold/italic `Abstract—...` paragraph together instead of one heading per line."""
    head: Line | None = None
    prev: Line | None = None
    for ln in lines:
        if ABSTRACT_RUN_RE.match(ln.text):
            head = prev = ln
            continue
        if head is None:
            continue
        if (
            ln.page != head.page
            or ln.column != head.column
            or abs(ln.size - head.size) > 0.6
            or ln.bbox[1] - prev.bbox[3] > ln.size * 0.9
            or ln.kind not in ("heading", "paragraph")
            or HEADING_EN.match(ln.text) and len(ln.text) < 60
            or re.match(r"^(?:index\s+terms|key\s*words)\b", ln.text, re.I)
        ):
            head = None
            continue
        ln.kind = "paragraph"
        prev = ln


def classify_line(
    line: Line,
    body_size: float,
    height: float,
    hits: list[dict],
    bold_body: bool = False,
    page_bars: list[tuple[float, float, float, float]] | tuple = (),
    page_width: float | None = None,
) -> None:
    txt = line.text
    b = line.bbox
    if "rotated_text" in line.flags:
        line.kind = "other"
        line.flags.append("unknown_kind")
        return
    msk = math_mask(line)
    cnt = sum(bool(g["text"].strip()) for g in line.glyphs)
    ratio = sum(bool(g["text"].strip()) and m for g, m in zip(line.glyphs, msk)) / max(1, cnt)
    prose = re.findall(r"[A-Za-z]{2,}", "".join(g["text"] if not m else " " for g, m in zip(line.glyphs, msk)))
    has_op = any(c in "=+<>±×÷−∈∉≤≥∑∫∏∪∩⇒⇔" for c in txt)
    for h in hits:
        hb = h["bbox"]
        if abs(b[3] - hb[3]) <= max(4, line.size * 0.5) and b[0] <= hb[0] <= b[2] + 1 and (ratio > 0.4 or len(prose) <= 3 or has_op):
            line.eq_number = h["num"]
    m_tag = TAG_END_RE.search(txt.translate(PAREN_MAP))
    if m_tag and b[2] >= line.edge[1] - 8:
        pref = txt[:m_tag.start()].strip()
        p_words = re.findall(r"[A-Za-z]{2,}", pref)
        if pref and (ratio > 0.4 or not p_words or has_op):
            line.eq_number = m_tag.group(1)
    has_fn_bar_above = False
    if page_bars and not CAPS_HEADING_RE.match(txt) and line.size < body_size * 0.93:
        eff_w = page_width if page_width is not None else max(line.edge[1], b[2], 595.0)
        col_left, col_right = line.edge
        for bx0, by0, bx1, _ in page_bars:
            bw = bx1 - bx0
            if by0 <= height * 0.55 or not (18.0 <= bw <= eff_w * 0.60):
                continue
            if col_right > col_left:
                near_left = (col_left - 20.0) <= bx0 <= col_left + max(24.0, (col_right - col_left) * 0.15)
            else:
                near_left = bx0 <= eff_w * 0.35
            if near_left and b[1] >= by0 - 2.0:
                has_fn_bar_above = True
                break
    if line.eq_number or (ratio >= 0.55 and not CAPTION_EN.match(txt) and not _prose_dominates(line)):
        line.kind = "display"
    elif CAPTION_EN.match(txt):
        line.kind = "caption"
    elif has_fn_bar_above or (
        line.size < body_size * 0.85 and not CAPS_HEADING_RE.match(txt) and (
            b[1] > height * 0.75 or (b[1] > height * 0.70 and line.glyphs[0]["text"].isdigit() and line.glyphs[0]["size"] < line.size * 0.85)
        )
    ):
        line.kind = "footnote"
        line.flags.append("small_font")
    elif is_algorithm_title(line):
        line.kind = "paragraph"  # a "caption" here has no figure/table to attach to and fails verify
    elif line.size < body_size * 1.17 and ABSTRACT_RUN_RE.match(txt):
        line.kind = "paragraph"
    elif (
        (line.size >= body_size * 1.17 and not (line.size < body_size * 1.45 and _is_running_prose(txt)))
        or (len(txt) < 160 and not txt[0].islower() and not re.match(r"^[A-Z]\s+[a-z]", txt) and HEADING_EN.match(txt))
        or (
            len(txt) < 120
            and not bold_body  # e.g. JSTOR OCR layers set every glyph in Times-Bold
            and not _is_sentence(txt)
            and any(g["text"].isalpha() for g in line.glyphs)
            and all(re.search(r"bold|medi", g["font"], re.I) for g in line.glyphs if g["text"].isalpha())
        )
    ):
        line.kind = "heading"
    elif not re.search(r"\w", txt) or line.size < body_size * 0.6:
        line.kind = "other"
        line.flags.append("unknown_kind")


def group_numbered_displays(lines: list[Line]) -> None:
    """Merge stacked limits/pieces (`i=1`, `K`) within the vertical scope of a numbered display equation (fixes A4)."""
    for i, anchor in enumerate(lines):
        if not anchor.eq_number:
            continue
        number = anchor.eq_number
        scope = anchor.bbox
        members = [anchor]
        for direction in (-1, 1):
            j = i + direction
            while 0 <= j < len(lines):
                ln = lines[j]
                b = ln.bbox
                gap = max(b[1] - scope[3], scope[1] - b[3], 0.0)
                if (
                    ln.page != anchor.page
                    or ln.column != anchor.column
                    or (ln.eq_number and ln.eq_number != number)
                    or ln.kind in ("caption", "heading")
                    or _prose_dominates(ln)
                    or "rotated_text" in ln.flags
                    or gap > max(anchor.size, ln.size) * 0.8
                ):
                    break
                members.append(ln)
                scope = union_boxes([scope, b])
                j += direction
        for ln in members:
            ln.kind = "display"
            ln.eq_number = number
            ln.flags = [f for f in ln.flags if f not in ("small_font", "unknown_kind")]


def can_join_lines(prev: Line, line: Line) -> bool:
    if prev.kind == line.kind == "display" and prev.eq_number and prev.eq_number == line.eq_number and prev.page == line.page and prev.column == line.column:
        return True
    if prev.kind != line.kind or line.kind not in ("paragraph", "reference", "caption", "footnote"):
        return False
    a, b = prev.bbox, line.bbox
    if is_algorithm_title(line) or re.match(r"^(?:Index\s+Terms|Keywords)\s*[—–:]", line.text):
        return False
    if is_algorithm_title(prev):
        return False
    if line.kind == "caption" and CAPTION_EN.match(line.text):
        return False
    if line.kind == "caption" and prev.page == line.page and prev.column == line.column and abs(prev.size - line.size) < 0.5 and -line.size * 0.4 <= b[1] - a[3] <= line.size * 0.9:
        return True
    if prev.kind == line.kind == "reference":
        txt = line.text
        cross = prev.page != line.page or prev.column != line.column
        if (prev.column == -1) != (line.column == -1):
            return False
        if not cross and (b[1] - a[3] > line.size * 0.9 or b[1] < a[1]):
            return False
        at_left_edge = b[0] <= line.edge[0] + line.size * 0.55
        has_year = bool(re.search(r"\b(?:18|19|20)\d{2}[a-z]?\b", txt))
        if (
            re.match(r"^\[\d+\]", txt)
            or re.match(r"^\d+\.\s+[A-Z]", txt)
            or re.match(r"^[—―–\-]{2,}", txt)
            or re.match(r"^[^\W\d_][^():;]{0,160},\s*(?:18|19|20)\d{2}[a-z]?\.(?:\s|$)", txt)
            or (
                re.match(r"^(?:[A-ZÀ-Ý][A-Za-zÀ-ÿ'’-]+,\s+[A-Z]\.|[A-ZÀ-Ý]{2,}[,\s]+)", txt)
                and (has_year or at_left_edge)
            )
        ):
            return False
        hanging = b[0] > line.edge[0] + line.size * 0.55
        if hanging:
            return True
        unfinished = not re.search(r"[.!?:][\"'’”)]?$", prev.text)
        if cross:
            return unfinished
        cont = bool(re.match(r"[a-z(,;]|(?:and|or|of|to|the|that|which)\b", txt))
        full = a[2] >= prev.edge[1] - prev.size * 2.5
        return full or (unfinished and cont)
    marker = line.glyphs[0]
    if LIST_ITEM_RE.match(line.text) or (marker["text"].isalnum() and marker["size"] < line.size * 0.85 and marker["bbox"][3] < b[3] - line.size * 0.2):
        return False
    if line.kind in ("paragraph", "reference") and re.match(r"^[^\W\d_][^():;]{0,160},\s*(?:18|19|20)\d{2}[a-z]?\.(?:\s|$)", line.text):
        return False
    cross = prev.page != line.page or prev.column != line.column
    if prev.column == -1 and line.column != -1:
        return False
    if line.column == -1 and prev.column != -1:
        return False
    left = line.edge[0] if cross else max(line.edge[0], a[0])
    item = LIST_ITEM_RE.match("".join(g["text"] for g in prev.glyphs))
    if item and not cross:
        left = max(left, prev.glyphs[item.end()]["bbox"][0])
    if b[0] > left + line.size * 0.55:
        return False
    if not cross and (b[1] - a[3] > line.size * 0.9 or b[1] < a[1]):
        return False
    unfinished = not re.search(r"[.!?:][\"'’”)]?$", prev.text)
    cont = bool(re.match(r"[a-z(,;]|(?:and|or|of|to|the|that|which)\b", line.text))
    if cross:
        if line.kind == "footnote":
            return line.page == prev.page + 1 and abs(line.size - prev.size) < 0.5 and unfinished and cont
        return line.kind in ("paragraph", "reference") and unfinished and (cont or prev.text.endswith(("-", "\u00ad")))
    full = a[2] >= prev.edge[1] - prev.size * 2.5
    return full or (unfinished and cont)


def save_crop(doc: fitz.Document, page_num: int, bbox: list[float], target: Path, display: bool = False) -> None:
    pg = doc[page_num - 1]
    rect = fitz.Rect(bbox)
    vert = max(12.0, rect.height * 0.6) if display else 6.0
    horiz = 5.0 if display else 18.0
    rect = fitz.Rect(rect.x0 - horiz, rect.y0 - vert, rect.x1 + horiz, rect.y1 + vert) & pg.rect
    pix = pg.get_pixmap(matrix=fitz.Matrix(300 / 72, 300 / 72), clip=rect, alpha=False)
    pix.save(str(target))


def classify_glyph_char_and_style(raw_ch: str, font: str) -> tuple[str, str]:
    if raw_ch in UNICODE_CHAR_AND_STYLE:
        ch, u_style = UNICODE_CHAR_AND_STYLE[raw_ch]
    else:
        ch = raw_ch.translate(ADVP4C_CHAR_MAP) if "advp4c" in font.lower() else raw_ch
        u_style = ""

    if BB_FONT_RE.search(font):
        style = "bb"
    elif CAL_FONT_RE.search(font) and ch.isascii() and ch.isalpha():
        style = "cal"
    elif u_style:
        style = u_style
    elif CUSTOM_SYM_FONT_RE.search(font):
        # Custom-encoded 3B2/Advent/TeX-extension symbol & math fonts map codepoints to non-standard glyphs;
        # keep style='sym' unconditionally so auto-resolve sends them to Vision sheets instead of guessing.
        style = "sym"
    elif BOLD_FONT_RE.search(font):
        style = "bold"
    elif ITALIC_V2.search(font):
        style = "italic"
    else:
        style = "roman"
    return ch, style


def collect_horizontal_bars(page: fitz.Page) -> list[tuple[float, float, float, float]]:
    bars: list[tuple[float, float, float, float]] = []
    rot_mat = page.rotation_matrix if page.rotation else None
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None:
            continue
        vr = fitz.Rect(r) * rot_mat if rot_mat is not None else fitz.Rect(r)
        if (vr.x1 - vr.x0) >= 1.8 and (vr.y1 - vr.y0) <= 3.2:
            bars.append((vr.x0, vr.y0, vr.x1, vr.y1))
    return bars


def glyph_has_top_bar(gbbox: list[float], gsize: float, page_bars: list[tuple[float, float, float, float]]) -> bool:
    gx0, gy0, gx1, gy1 = gbbox
    gw = max(1.0, gx1 - gx0)
    for bx0, by0, bx1, by1 in page_bars:
        if min(gx1, bx1) - max(gx0, bx0) < gw * 0.35:
            continue
        if (gy0 - gsize * 0.45) <= by1 <= (gy0 + gsize * 0.28) and (bx1 - bx0) <= gw * 2.4:
            return True
    return False


def glyph_has_mid_fraction_bar(span_bbox: list[float], page_bars: list[tuple[float, float, float, float]]) -> bool:
    sx0, sy0, sx1, sy1 = span_bbox
    return any(min(sx1, bx1) - max(sx0, bx0) >= 2.0 and sy0 <= by0 <= sy1 for bx0, by0, bx1, _ in page_bars)


def compute_span_signature(
    glyphs: list[dict],
    line_size: float,
    line_baseline: float,
    page_bars: list[tuple[float, float, float, float]],
) -> tuple[str, list[dict]]:
    tokens: list[dict] = []
    sig_parts: list[str] = []
    full_glyphs = [g for g in glyphs if g["text"].strip() and g["size"] >= line_size * 0.86]
    ref_base = statistics.median(g["bbox"][3] for g in full_glyphs) if full_glyphs else line_baseline
    ref_top = statistics.median(g["bbox"][1] for g in full_glyphs) if full_glyphs else (ref_base - line_size)

    for g in glyphs:
        raw_c = g["text"]
        if not raw_c.strip():
            sig_parts.append(" ")
            continue
        ch, style = classify_glyph_char_and_style(raw_c, g["font"])
        rel_size = g["size"] / max(1.0, line_size)
        dy_bottom = g["bbox"][3] - ref_base
        dy_top = g["bbox"][1] - ref_top

        role = "base"
        if rel_size < 0.86:
            if dy_bottom < -line_size * 0.11 or dy_top < -line_size * 0.08:
                role = "sup"
            elif dy_bottom > line_size * 0.06:
                role = "sub"
            else:
                ref_mid = (ref_top + ref_base) / 2.0
                g_mid = (g["bbox"][1] + g["bbox"][3]) / 2.0
                role = "sup" if g_mid < ref_mid - line_size * 0.06 else ("sub" if g_mid > ref_mid + line_size * 0.06 else "base")
        else:
            if dy_bottom < -line_size * 0.22:
                role = "sup"
            elif dy_bottom > line_size * 0.18:
                role = "sub"

        top_bar = glyph_has_top_bar(g["bbox"], g["size"], page_bars)
        sig_parts.append(f"{ch}:{style}:{role}{'+bar' if top_bar else ''}")
        tokens.append({"ch": ch, "style": style, "role": role, "top_bar": top_bar, "bbox": g["bbox"], "font": g["font"]})

    span_bbox = union_boxes(g["bbox"] for g in glyphs)
    if glyph_has_mid_fraction_bar(span_bbox, page_bars) and not any(t["top_bar"] for t in tokens):
        sig_parts.append("||hbar")

    return "|".join(sig_parts), tokens


def _is_safe_auto_style(token: dict, is_script: bool = False) -> bool:
    style = token.get("style", "italic")
    ch = token["ch"]
    if style in ("cal", "bb", "bold", "sym"):
        return False
    if ch in GREEK_TO_LATEX:
        return True
    if ch.isascii() and ch.isalpha():
        return style == "italic" or is_script
    if is_script and ch in set("0123456789+-*′,"):
        return True
    return False


def try_auto_resolve_simple_inline(sig: str, tokens: list[dict]) -> str | None:
    if "||hbar" in sig or not tokens or len(tokens) > 5:
        return None
    roles = [t["role"] for t in tokens]
    if roles[0] != "base" or ("sup" in roles and "sub" in roles):
        return None
    if all(r == "base" for r in roles) and len(tokens) == 1:
        t0 = tokens[0]
        if not _is_safe_auto_style(t0, is_script=False):
            return None
        c = t0["ch"]
        core = GREEK_TO_LATEX[c] if c in GREEK_TO_LATEX else c
        return rf"\bar{{{core}}}" if t0["top_bar"] else core
    if roles[0] == "base" and all(r == roles[1] for r in roles[1:]) and roles[1] in ("sup", "sub"):
        if not _is_safe_auto_style(tokens[0], is_script=False):
            return None
        if any(t["top_bar"] or not _is_safe_auto_style(t, is_script=True) for t in tokens[1:]):
            return None
        t0 = tokens[0]
        c0 = t0["ch"]
        base_tex = GREEK_TO_LATEX[c0] if c0 in GREEK_TO_LATEX else c0
        if t0["top_bar"]:
            base_tex = rf"\bar{{{base_tex}}}"
        script_parts: list[str] = []
        for st in tokens[1:]:
            sc = st["ch"]
            if sc == "′":
                if roles[1] == "sup" and len(tokens) == 2:
                    return f"{base_tex}'"
                return None
            script_parts.append(GREEK_TO_LATEX[sc] if sc in GREEK_TO_LATEX else sc)
        op = "^" if roles[1] == "sup" else "_"
        joined = " ".join(script_parts) if any(s.startswith("\\") for s in script_parts) else "".join(script_parts)
        return f"{base_tex}{op}{{{joined}}}" if len(joined) > 1 else f"{base_tex}{op}{joined}"
    return None


def _build_pdf_structure_hints(blocks: list[dict]) -> dict[str, dict]:
    hints: dict[str, dict] = {}
    thm_re = re.compile(r"^(Proposition|Theorem|Lemma|Corollary|Assumption|Definition|Remark|Example)\s*([A-Z]?\d*(?:\.\d+)*)", re.I)
    thm_ja = {
        "proposition": "命題", "theorem": "定理", "lemma": "補題", "corollary": "系",
        "assumption": "仮定", "definition": "定義", "remark": "注", "example": "例",
    }
    for b in blocks:
        bid, kind, txt = b["id"], b["kind"], b["text"].strip()
        if kind == "heading":
            m_num = re.match(r"^((?:\d+|[A-Z])(?:\.\d+)*)", txt)
            dots = m_num.group(1).count(".") if m_num else 0
            hints[bid] = {"kind": "heading", "level": 2 if dots == 0 else (3 if dots == 1 else 4)}
        elif kind == "caption":
            hints[bid] = {"kind": "caption"}
        elif kind == "footnote":
            hints[bid] = {"kind": "footnote"}
        elif kind == "paragraph":
            tm = thm_re.match(txt)
            if tm:
                lbl = thm_ja.get(tm.group(1).lower(), "命題") + (f" {tm.group(2)}" if tm.group(2) else "")
                hints[bid] = {"kind": "theorem", "label": lbl}
            elif re.match(r"^Proof\b", txt, re.I):
                hints[bid] = {"kind": "proof"}
    return hints


def _propose_section_splits(blocks: list[dict]) -> list[dict]:
    starts = [b for i, b in enumerate(blocks) if i == 0 or (b["kind"] == "heading" and _build_pdf_structure_hints([b]).get(b["id"], {}).get("level", 2) == 2)]
    out = []
    for idx, b in enumerate(starts):
        slug = re.sub(r"[^a-z0-9]+", "-", b["text"].lower()).strip("-")[:42].rstrip("-")
        if re.match(r"references|bibliography", b["text"].strip(), re.I):
            name = "99-references"
        elif idx == 0 and b["kind"] != "heading":
            name = "00-front"
        else:
            name = f"{idx:02d}-{slug or 'section'}"
        out.append({"name": name, "from_block": b["id"]})
    return out


def _render_contact_sheets(items: list[tuple[str, str, Path]], sheets_dir: Path, prefix: str, per_sheet: int) -> list[Path]:
    created: list[Path] = []
    if not items:
        return created
    font = ImageFont.load_default()
    for s_idx in range(0, len(items), per_sheet):
        batch = items[s_idx : s_idx + per_sheet]
        opened = [(lbl, hnt, Image.open(p).convert("RGB")) for lbl, hnt, p in batch if p.is_file()]
        if not opened:
            continue
        pad = 16
        label_col_w = 240
        max_img_w = max(im.width for _, _, im in opened)
        canvas_w = max(720, label_col_w + max_img_w + pad * 3)
        row_heights = [max(46, im.height + 16) for _, _, im in opened]
        canvas_h = sum(row_heights) + pad * (len(opened) + 1)
        sheet = Image.new("RGB", (canvas_w, canvas_h), (255, 255, 255))
        draw = ImageDraw.Draw(sheet)
        y = pad
        for (lbl, hnt, im), rh in zip(opened, row_heights):
            draw.rectangle([pad // 2, y - 4, canvas_w - pad // 2, y + rh - 4], outline=(210, 210, 210), width=1)
            safe_hint = "".join(c if ord(c) < 128 else "?" for c in hnt[:22])
            draw.text((pad, y + 4), f"[{lbl}]", fill=(15, 40, 140), font=font)
            draw.text((pad, y + 22), f"hint: {safe_hint}", fill=(100, 100, 100), font=font)
            sheet.paste(im, (label_col_w + pad, y + 4))
            y += rh + pad
        out_p = sheets_dir / f"{prefix}-{(s_idx // per_sheet) + 1:02d}.png"
        sheet.save(out_p)
        created.append(out_p)
    return created


# ---------------------------------------------------------------- arXiv source hint (opt-in, sends the title)

ARXIV_API = "https://export.arxiv.org/api/query"
MIN_SIMILARITY = 0.88
ATOM = "{http://www.w3.org/2005/Atom}"


def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def title_candidates(pdf_path: Path) -> list[str]:
    """Largest-type runs of lines on each of the first two pages."""
    out: list[str] = []
    with fitz.open(pdf_path) as doc:
        for page in list(doc)[:2]:
            lines = []
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    text = "".join(s["text"] for s in line["spans"]).strip()
                    # skip rotated margin text such as the arXiv stamp, which is often the largest type
                    if (line.get("dir", (1, 0))[0] > 0.9 and not text.startswith("arXiv:")
                            and len(re.findall(r"[A-Za-z]{2,}", text)) >= 2):
                        lines.append((max(s["size"] for s in line["spans"]), line["bbox"][1], text))
            if not lines:
                continue
            top = max(size for size, _, _ in lines)
            title = " ".join(t for size, _, t in sorted(lines, key=lambda x: x[1]) if size >= top - 0.5)
            if len(title) > 250:  # uniform type (e.g. a JSTOR cover sheet): the title is the first line
                title = min((x for x in lines if x[0] >= top - 0.5), key=lambda x: x[1])[2]
            if 15 <= len(title) <= 250 and title not in out:
                out.append(title)
    return out


def stamped_id(pdf_path: Path) -> str | None:
    """arXiv's own margin stamp on page 1 (the PDF came from arXiv)."""
    with fitz.open(pdf_path) as doc:
        m = re.search(r"arXiv:(\d{4}\.\d{4,5}(?:v\d+)?)\s*\[", doc[0].get_text())
    return m.group(1) if m else None


def find_arxiv_candidate(pdf_path: Path, timeout: float = 3.0) -> dict | None:
    """{"id", "title"} of a near-identical arXiv title, else None (silently when offline)."""
    try:
        titles = title_candidates(pdf_path)
        if ident := stamped_id(pdf_path):
            return {"id": ident, "title": titles[0] if titles else ""}
        for title in titles:
            query = urllib.parse.urlencode({"search_query": f'ti:"{_norm(title)}"', "max_results": 3})
            with urllib.request.urlopen(f"{ARXIV_API}?{query}", timeout=timeout) as resp:
                feed = ET.fromstring(resp.read())
            for entry in feed.findall(ATOM + "entry"):
                found = " ".join((entry.findtext(ATOM + "title") or "").split())
                if SequenceMatcher(None, _norm(title), _norm(found)).ratio() >= MIN_SIMILARITY:
                    ident = (entry.findtext(ATOM + "id") or "").rsplit("/abs/", 1)[-1]
                    return {"id": ident, "title": found}
    except Exception:  # offline, rate-limited or odd PDF: the hint is optional
        return None
    return None


def arxiv_tip(candidate: dict) -> str:
    return (f"[TIP] Public arXiv source candidate found: arXiv:{candidate['id']} — "
            "verify version and use 'ingest-tex' for zero-OCR math")


def check_arxiv_source(pdf_path: Path) -> dict | None:
    """Sends the title to export.arxiv.org; only run when the user asks."""
    return find_arxiv_candidate(pdf_path)


# ---------------------------------------------------------------- PDF adapter: extract -> draft directory
# Draft contract: any extractor may write these files; `apply_v2_draft` reads only them.
DRAFT_REQUIRED = ("blocks.json", "math-candidates.v2.json", "structure.blocks.json")


def write_draft(out_dir: Path, *, blocks: list, block_structure: dict, candidates: dict, math_map_template: dict,
                eq_template: dict, split_template: list) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    _dump_json(out_dir / "blocks.json", blocks)
    _dump_json(out_dir / "structure.blocks.json", {"version": 1, "source": "pdf", "blocks": block_structure})
    _dump_json(out_dir / "math-candidates.v2.json", candidates)
    _dump_json(out_dir / "math-map.template.json", math_map_template)
    _dump_json(out_dir / "equations.template.json", {"equations": eq_template})
    _dump_json(out_dir / "split.template.json", split_template)


def validate_draft_dir(draft_dir: Path) -> None:
    """Raise when a draft directory does not satisfy the contract `apply_v2_draft` relies on."""
    for name, kind in zip(DRAFT_REQUIRED, (list, dict, dict)):
        path = Path(draft_dir) / name
        if not path.is_file():
            raise FileNotFoundError(f"draft is missing {name}: {draft_dir}")
        if not isinstance(json.loads(path.read_text(encoding="utf-8-sig")), kind):
            raise ValueError(f"draft file {name} must hold a JSON {kind.__name__}")


def extract_v2_candidates(pdf_path: Path, out_dir: Path, *, requires_text_layer: bool = True,
                          check_arxiv: bool = False) -> dict:
    with fitz.open(pdf_path) as doc:
        quality_errors = pdf_quality_errors(doc, Path(pdf_path).name) if requires_text_layer else []
    if quality_errors:
        raise RuntimeError("PDF quality gate failed: " + "; ".join(quality_errors))
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = out_dir / "crops"
    sheets_dir = out_dir / "sheets"
    crops_dir.mkdir(exist_ok=True)
    sheets_dir.mkdir(exist_ok=True)

    candidates: dict[str, dict] = {}
    sig_to_cid: dict[str, str] = {}
    auto_resolved: dict[str, str] = {}

    with fitz.open(pdf_path) as doc:
        page_bars_map = {p_idx + 1: collect_horizontal_bars(page) for p_idx, page in enumerate(doc)}
        raw_pages = read_lines(doc, pdf_path=Path(pdf_path))
        skipped_cover_pages = leading_cover_pages(doc)
        for cp in skipped_cover_pages:
            raw_pages[cp - 1] = []
        pages, dropped = remove_furniture(raw_pages, doc)
        pages, fig_dropped = remove_figures(pages, doc)
        dropped.extend(fig_dropped)

        ordered: list[Line] = []
        col_counts: list[int] = []
        for lines, page in zip(pages, doc):
            local, ncol = order_page(lines, page.rect)
            ordered.extend(local)
            if page.number + 1 not in skipped_cover_pages:
                col_counts.append(ncol)

        hits = pdf_tag_hits(doc)
        prose_sizes = [l.size for l in ordered if len(l.text) >= 25]
        body_size = statistics.median(prose_sizes) if prose_sizes else 10.0
        hits_by_page: dict[int, list[dict]] = {}
        for h in hits:
            hits_by_page.setdefault(h["page"] + 1, []).append(h)

        fonts = [g["font"] for l in ordered for g in l.glyphs if g["text"].isalpha()]
        bold_body = sum(bool(re.search(r"bold|medi", f, re.I)) for f in fonts) > len(fonts) / 2
        in_refs_cls = False
        for ln in ordered:
            pg_rect = doc[ln.page - 1].rect
            classify_line(
                ln,
                body_size,
                pg_rect.height,
                hits_by_page.get(ln.page, []),
                bold_body,
                page_bars=page_bars_map.get(ln.page, ()),
                page_width=pg_rect.width,
            )
            s_txt = ln.text.strip()
            if ln.kind == "heading" and re.match(r"^(?:references|bibliography)\b", s_txt, re.I):
                in_refs_cls = True
            elif in_refs_cls and ln.kind == "heading":
                has_year = bool(re.search(r"\b(?:18|19|20)\d{2}[a-z]?\b", s_txt))
                # Explicit "Appendix ..." exits references even when the title mentions a year (e.g. "Appendix A. Data for 2019")
                is_explicit_appendix = bool(re.match(r"^appendix\b", s_txt, re.I))
                # Lettered heading "A. Proofs" exits only when it has no digits, no extra abbreviation periods, no commas, and no "and X."
                is_letter_appendix = (
                    bool(re.match(r"^[A-Z]\.\s+[A-Z][a-z]{2,}", s_txt))
                    and not re.search(r"\d", s_txt)
                    and s_txt.count(".") == 1
                    and "," not in s_txt
                    and not re.search(r"\band\s+[A-Z]\.", s_txt)
                )
                is_backmatter = bool(re.match(r"^(?:about\s+the\s+authors?|author\s+biograph|biograph|supplementary\s+material|acknowledg\w*)\b", s_txt, re.I)) and not has_year
                if is_explicit_appendix or is_letter_appendix or is_backmatter:
                    in_refs_cls = False
                else:
                    ln.kind = "reference"
        mark_abstract_runs(ordered)
        group_numbered_displays(ordered)

        blocks: list[dict] = []
        flows: dict[str, tuple] = {"body": (None, None), "footnote": (None, None)}
        in_refs = False

        def _extract_line(line: Line, block_id: str) -> str:
            if line.kind == "display":
                if line.eq_number:
                    return line.text
                sig, _ = compute_span_signature(line.glyphs, line.size, line.bbox[3], page_bars_map[line.page])
                key = f"DISPLAY||{sig}"
                if key not in sig_to_cid:
                    cid = f"c{len(sig_to_cid) + 1:04d}"
                    sig_to_cid[key] = cid
                    raw_norm = "".join(classify_glyph_char_and_style(g["text"], g["font"])[0] for g in line.glyphs).strip()
                    candidates[cid] = {"raw": raw_norm, "signature": sig, "auto_latex": None, "is_display": True, "occurrences": [], "crop": f"crops/{cid}.png"}
                cid = sig_to_cid[key]
                candidates[cid]["occurrences"].append({"block": block_id, "page": line.page, "bbox": line.bbox})
                return f"⟦MC:{cid}⟧"

            msk = math_mask(line)
            full_g = [g for g in line.glyphs if g["text"].strip() and g["size"] >= line.size * 0.86]
            line_base = statistics.median(g["bbox"][3] for g in full_g) if full_g else line.bbox[3]
            parts: list[str] = []
            i = 0
            while i < len(msk):
                if not msk[i]:
                    parts.append(line.glyphs[i]["text"])
                    i += 1
                    continue
                end = i + 1
                while end < len(msk) and msk[end]:
                    end += 1
                start, stop = i, end
                # Trim leading/trailing prose punctuation and unmatched outer delimiters so prose stays intact,
                # while preserving half-open math intervals like `[0, T)` or `t \in [t_q, t^*)`.
                _pairs = {"(": ")", "[": "]", "{": "}"}
                _rev_pairs = {v: k for k, v in _pairs.items()}
                _half_open_re = re.compile(r"(?:\[[^\[\]()]+,[^\[\]()]+\)|\([^\[\]()]+,[^\[\]()]+\])$")
                trimmed = True
                while trimmed and start < stop:
                    trimmed = False
                    while start < stop and not is_glyph_code(line.glyphs[start]["text"]) and (line.glyphs[start]["text"].isspace() or line.glyphs[start]["text"] in ",.;:"):
                        start += 1
                        trimmed = True
                    while stop > start and not is_glyph_code(line.glyphs[stop - 1]["text"]) and (line.glyphs[stop - 1]["text"].isspace() or line.glyphs[stop - 1]["text"] in ",.;:"):
                        stop -= 1
                        trimmed = True
                    if start >= stop:
                        break
                    span_txt = "".join(g["text"] for g in line.glyphs[start:stop])
                    first_ch, last_ch = span_txt[0], span_txt[-1]
                    is_half_open = bool(_half_open_re.search(span_txt))
                    if first_ch in _rev_pairs:
                        start += 1
                        trimmed = True
                    elif first_ch in _pairs and span_txt.count(first_ch) > span_txt.count(_pairs[first_ch]):
                        if not (is_half_open and first_ch in "(["):
                            start += 1
                            trimmed = True
                    elif last_ch in _rev_pairs and span_txt.count(last_ch) > span_txt.count(_rev_pairs[last_ch]):
                        if not (is_half_open and last_ch in ")]"):
                            stop -= 1
                            trimmed = True
                    elif last_ch in _pairs and span_txt.count(last_ch) > span_txt.count(_pairs[last_ch]):
                        stop -= 1
                        trimmed = True
                if start == stop:
                    parts.extend(g["text"] for g in line.glyphs[i:end])
                else:
                    parts.extend(g["text"] for g in line.glyphs[i:start])
                    span_glyphs = line.glyphs[start:stop]
                    sig, toks = compute_span_signature(span_glyphs, line.size, line_base, page_bars_map[line.page])
                    if sig not in sig_to_cid:
                        cid = f"c{len(sig_to_cid) + 1:04d}"
                        sig_to_cid[sig] = cid
                        raw_norm = "".join(classify_glyph_char_and_style(g["text"], g["font"])[0] for g in span_glyphs)
                        auto_tex = try_auto_resolve_simple_inline(sig, toks)
                        if auto_tex:
                            auto_resolved[cid] = auto_tex
                        candidates[cid] = {
                            "raw": raw_norm,
                            "signature": sig,
                            "auto_latex": auto_tex,
                            "is_display": False,
                            "occurrences": [],
                            "crop": f"crops/{cid}.png",
                        }
                    cid = sig_to_cid[sig]
                    candidates[cid]["occurrences"].append({"block": block_id, "page": line.page, "bbox": union_boxes(g["bbox"] for g in span_glyphs)})
                    parts.append(f"⟦MC:{cid}⟧")
                    parts.extend(g["text"] for g in line.glyphs[stop:end])
                i = end
            return "".join(parts).strip()

        for line in ordered:
            if line.kind == "other":
                continue
            note_prev, _ = flows["footnote"]
            if note_prev is not None and line.kind == "paragraph" and line.page == note_prev.page and line.column == note_prev.column and line.source == note_prev.source and abs(line.size - note_prev.size) < 1:
                line.kind = "footnote"
            flow = "footnote" if line.kind == "footnote" else "body"
            prev, blk = flows[flow]
            if line.kind == "heading":
                in_refs = bool(re.match(r"references|bibliography", line.text, re.I))
            elif in_refs and line.kind == "paragraph":
                line.kind = "reference"
            join = prev is not None and can_join_lines(prev, line)
            if not join:
                blk = {"id": f"b{len(blocks) + 1:04d}", "page": line.page, "kind": line.kind, "text": "", "bbox": line.bbox, "column": line.column, "fragments": []}
                if line.eq_number:
                    blk["eq_number"] = line.eq_number
                blocks.append(blk)
            txt = _extract_line(line, blk["id"])
            if join:
                hyphen = prev.text.endswith(("-", "\u00ad")) and re.match(r"[a-z]", line.text)
                blk["text"] = (blk["text"][:-1] + txt) if (hyphen and blk["text"].endswith(("-", "\u00ad"))) else (blk["text"] + " " + txt)
            else:
                blk["text"] = txt
            blk["fragments"].append({"page": line.page, "bbox": line.bbox})
            if all(f["page"] == line.page for f in blk["fragments"]):
                blk["bbox"] = union_boxes(f["bbox"] for f in blk["fragments"])
            flows[flow] = (line, blk)

        unresolved_inline_items: list[tuple[str, str, Path]] = []
        display_eq_items: list[tuple[str, str, Path]] = []
        eq_template: dict[str, str | None] = {}

        for cid, item in candidates.items():
            occ = item["occurrences"][0]
            crop_p = out_dir / item["crop"]
            save_crop(doc, occ["page"], occ["bbox"], crop_p, display=item["is_display"])
            if not item.get("auto_latex"):
                unresolved_inline_items.append((cid, item["raw"], crop_p))

        for blk in blocks:
            if blk["kind"] == "display" and "eq_number" in blk:
                eq_n = blk["eq_number"]
                crop_p = crops_dir / f"eq-{eq_n.replace('/', '_')}.png"
                save_crop(doc, blk["page"], blk["bbox"], crop_p, display=True)
                display_eq_items.append((f"EQ:{eq_n}", blk["text"][:60], crop_p))
                eq_template.setdefault(eq_n, None)

        n_pages = len(doc)

    inline_sheets = _render_contact_sheets(unresolved_inline_items, sheets_dir, "inline", per_sheet=14)
    display_sheets = _render_contact_sheets(display_eq_items, sheets_dir, "display", per_sheet=5)
    block_structure = _build_pdf_structure_hints(blocks)
    low_density_warn = n_pages >= 8 and len(candidates) < n_pages * 2

    math_map_template = {
        cid: {"latex": item.get("auto_latex"), "raw": item["raw"], "auto": bool(item.get("auto_latex"))}
        for cid, item in candidates.items()
    }

    write_draft(out_dir, blocks=blocks, block_structure=block_structure, candidates=candidates,
                math_map_template=math_map_template, eq_template=eq_template,
                split_template=_propose_section_splits(blocks))

    summary = {
        "pdf": str(pdf_path),
        "source_pdf": str(Path(pdf_path).resolve()),
        "pages": n_pages,
        "skipped_cover_pages": skipped_cover_pages,
        "dominant_columns": Counter(col_counts).most_common(1)[0][0] if col_counts else 1,
        "total_blocks": len(blocks),
        "structured_blocks": len(block_structure),
        "unique_candidates": len(candidates),
        "total_occurrences": sum(len(c["occurrences"]) for c in candidates.values()),
        "auto_resolved_candidates": len(auto_resolved),
        "vision_needed_inline": len(unresolved_inline_items),
        "vision_needed_display": len(display_eq_items),
        "inline_contact_sheets": [str(p) for p in inline_sheets],
        "display_contact_sheets": [str(p) for p in display_sheets],
        "suspicious_low_math_density": low_density_warn,
    }
    if check_arxiv and (candidate := find_arxiv_candidate(pdf_path)):
        summary["arxiv_candidate"] = candidate
        print(arxiv_tip(candidate), file=sys.stderr)
    _dump_json(out_dir / "summary.v2.json", summary)
    return summary


def crosscheck_latex_against_raw(raw_hint: str, latex_str: str) -> list[str]:
    warnings: list[str] = []
    variants = {
        r"\phi": r"\varphi", r"\varphi": r"\phi",
        r"\epsilon": r"\varepsilon", r"\varepsilon": r"\epsilon",
        r"\theta": r"\vartheta", r"\vartheta": r"\theta",
    }
    for ch, expected_cmd in GREEK_TO_LATEX.items():
        if ch in raw_hint and expected_cmd not in latex_str:
            alt = variants.get(expected_cmd)
            if not (alt and alt in latex_str):
                warnings.append(f"raw contains '{ch}' ({expected_cmd}) but LaTeX lacks it: {latex_str}")
    return warnings


def apply_v2_draft(
    draft_dir: Path,
    paper_dir: Path,
    map_path: Path,
    equations_path: Path | None = None,
    sections_path: Path | None = None,
    title_ja: str = "",
    citation: str = "",
    force: bool = False,
) -> dict:
    """Apply resolved math-map + equations + section splits into a v2 paper directory."""
    validate_draft_dir(draft_dir)
    blocks = json.loads((draft_dir / "blocks.json").read_text(encoding="utf-8-sig"))
    candidates = json.loads((draft_dir / "math-candidates.v2.json").read_text(encoding="utf-8-sig"))
    block_struct = json.loads((draft_dir / "structure.blocks.json").read_text(encoding="utf-8-sig")).get("blocks", {})
    mapping = json.loads(map_path.read_text(encoding="utf-8-sig"))
    sec_file = sections_path or (draft_dir / "split.template.json")
    sec_entries = json.loads(sec_file.read_text(encoding="utf-8-sig"))

    # A1: Validate numbered equations up front so unfilled null entries never slip past apply
    numbered_eq_ids = sorted({b["eq_number"] for b in blocks if b.get("kind") == "display" and b.get("eq_number")})
    eq_dict: dict[str, str] = {}
    if numbered_eq_ids:
        if equations_path is None or not equations_path.is_file():
            raise ValueError(f"Paper has {len(numbered_eq_ids)} numbered equations; pass --equations <equations.json>")
        raw_eq = json.loads(equations_path.read_text(encoding="utf-8-sig"))
        eq_map = raw_eq.get("equations", raw_eq) if isinstance(raw_eq, dict) else {}
        missing_eqs = [eid for eid in numbered_eq_ids if not isinstance(eq_map.get(eid), str) or not eq_map[eid].strip()]
        if missing_eqs:
            raise ValueError(f"Unfilled numbered equations ({len(missing_eqs)}): {', '.join(missing_eqs[:20])}")
        for k, v in eq_map.items():
            if isinstance(v, str) and v.strip():
                eq_dict[str(k)] = v.strip()
    elif equations_path and equations_path.is_file():
        raw_eq = json.loads(equations_path.read_text(encoding="utf-8-sig"))
        eq_map = raw_eq.get("equations", raw_eq) if isinstance(raw_eq, dict) else {}
        for k, v in eq_map.items():
            if isinstance(v, str) and v.strip():
                eq_dict[str(k)] = v.strip()

    missing_cids: list[str] = []
    resolved_map: dict[str, str | bool] = {}
    greek_warnings: list[str] = []
    for cid, item in candidates.items():
        entry = mapping.get(cid)
        val = entry.get("latex") if isinstance(entry, dict) else entry
        if val is False:
            resolved_map[cid] = False
        elif val == "drop":
            resolved_map[cid] = "drop"
        elif isinstance(val, str) and val.strip():
            tex = val.strip()
            resolved_map[cid] = tex
            for w in crosscheck_latex_against_raw(item.get("raw", ""), tex):
                greek_warnings.append(f"{cid}: {w}")
        else:
            missing_cids.append(cid)
    if missing_cids:
        raise ValueError(f"Unfilled math candidates ({len(missing_cids)}): {', '.join(missing_cids[:20])}")

    idx_by_id = {b["id"]: i for i, b in enumerate(blocks)}
    boundaries: list[tuple[str, int]] = []
    seen_names: set[str] = set()
    for ent in sec_entries:
        nm = str(ent["name"])
        fname = nm if nm.endswith(".txt") else nm + ".txt"
        if fname.lower() in seen_names:
            raise ValueError(f"Duplicate section filename: {fname}")
        seen_names.add(fname.lower())
        b_idx = idx_by_id[ent["from_block"]]
        if boundaries and b_idx <= boundaries[-1][1]:
            raise ValueError(f"Section starts out of order at {fname}")
        boundaries.append((fname, b_idx))
    if not boundaries or boundaries[0][1] != 0:
        raise ValueError("First section must start at b0001")

    inline_dict: dict[str, str] = {}
    by_latex: dict[str, str] = {}
    unnum_counter = 0

    def _im_tok(tex: str) -> str:
        if tex not in by_latex:
            key = f"im{len(inline_dict) + 1:03d}"
            inline_dict[key] = tex
            by_latex[tex] = key
        return f"⟦IM:{by_latex[tex]}⟧"

    def _unnum_display_tok(tex: str) -> str:
        nonlocal unnum_counter
        unnum_counter += 1
        ekey = f"unnum_{unnum_counter:03d}"
        eq_dict[ekey] = tex
        return f"⟦EQ:{ekey}⟧"

    # Keep block indices aligned with boundaries while filtering dropped noise paragraphs inside each section
    block_rendered: list[str | None] = []
    for blk in blocks:
        if blk["kind"] == "display" and "eq_number" in blk:
            block_rendered.append(f"⟦EQ:{blk['eq_number']}⟧")
        else:
            def _sub_mc(m: re.Match) -> str:
                c = m.group(1)
                v = resolved_map[c]
                if v == "drop":
                    return ""
                if v is False:
                    return candidates[c]["raw"]
                if candidates[c].get("is_display"):
                    return _unnum_display_tok(str(v))
                return _im_tok(str(v))

            txt = MC_RE.sub(_sub_mc, blk["text"]).strip()
            if "⟦MC:" in txt:
                raise ValueError(f"Unresolved ⟦MC:⟧ in block {blk['id']}")
            block_rendered.append(txt if txt else None)

    targets = [paper_dir / "sections", paper_dir / "rebuild/inline-math.json"]
    conflicts = [str(p) for p in targets if p.exists()]
    if conflicts and not force:
        raise RuntimeError(f"Target files exist (pass --force to overwrite): {conflicts}")

    backed_up_to: Path | None = None
    if force:
        to_backup: list[Path] = []
        sec_existing = paper_dir / "sections"
        if sec_existing.is_dir():
            to_backup.extend(sorted(p for p in sec_existing.rglob("*") if p.is_file()))
        for rel in (
            "full.txt",
            "rebuild/equations.json",
            "rebuild/inline-math.json",
            "meta/structure.json",
            "meta/page_map.json",
        ):
            cand = paper_dir / rel
            if cand.is_file():
                to_backup.append(cand)
        if to_backup:
            base_backup = paper_dir / "_scratch" / "backup-before-apply"
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_dir = base_backup / stamp
            suffix = 1
            while backup_dir.exists():
                suffix += 1
                backup_dir = base_backup / f"{stamp}-{suffix}"
            for src_file in to_backup:
                rel_path = src_file.relative_to(paper_dir)
                dst_file = backup_dir / rel_path
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dst_file)
            backed_up_to = backup_dir

    # A3: Unified 1-indexed `paragraphs["stem:1"]` structure map matching TeX ingest & paper_ir.py
    para_struct_flat: dict[str, dict] = {}
    front_stems: list[str] = []
    body_stems: list[str] = []
    verbatim_stems: list[str] = []
    all_nonempty_paras: list[str] = []

    paper_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".apply-v2-", dir=str(paper_dir)) as tmp_s:
        stage = Path(tmp_s)
        (stage / "sections").mkdir()
        for i, (fname, st) in enumerate(boundaries):
            en = boundaries[i + 1][1] if i + 1 < len(boundaries) else len(blocks)
            stem = fname[:-4]
            if re.search(r"(?:^|[-_])(?:references?|bibliography)(?:$|[-_])", stem, re.I):
                verbatim_stems.append(stem)
            elif stem.startswith("00-") or "front" in stem.lower() or "abstract" in stem.lower():
                front_stems.append(stem)
            else:
                body_stems.append(stem)

            sec_paras: list[str] = []
            for blk, rendered in zip(blocks[st:en], block_rendered[st:en]):
                if rendered is None:
                    continue
                sec_paras.append(rendered)
                all_nonempty_paras.append(rendered)
                if blk["id"] in block_struct:
                    para_struct_flat[f"{stem}:{len(sec_paras)}"] = block_struct[blk["id"]]

            (stage / "sections" / fname).write_text("\n\n".join(sec_paras) + "\n", encoding="utf-8", newline="\n")

        (paper_dir / "rebuild").mkdir(exist_ok=True)
        (paper_dir / "meta").mkdir(exist_ok=True)
        sec_dst = paper_dir / "sections"
        if sec_dst.exists():
            sec_dst.rename(stage / "old-sections")
        (stage / "sections").rename(sec_dst)
        (paper_dir / "full.txt").write_text("\n\n".join(all_nonempty_paras) + "\n", encoding="utf-8", newline="\n")
        _dump_json(paper_dir / "rebuild/inline-math.json", {"inline": inline_dict})
        _dump_json(paper_dir / "rebuild/equations.json", {"equations": eq_dict})
        _dump_json(paper_dir / "meta/structure.json", {"version": 2, "source": "pdf", "paragraphs": para_struct_flat})

        pm_file = paper_dir / "meta/page_map.json"
        existing_hub = {}
        if pm_file.is_file():
            existing_hub = json.loads(pm_file.read_text(encoding="utf-8-sig")).get("hub", {})
        hub_obj = {
            "title": title_ja.strip() or existing_hub.get("title", ""),
            "citation": citation.strip() or existing_hub.get("citation", ""),
        }
        children = []
        if front_stems:
            children.append({"key": "00-front", "title": "表題・要旨", "file": "00-front.md", "parts": front_stems})
        if body_stems:
            children.append({"key": "01-body", "title": "", "file": "01-body.md", "parts": body_stems})
        if verbatim_stems:
            children.append({"key": "99-references", "title": "参考文献", "file": "99-references.md", "parts": verbatim_stems})
        _dump_json(
            pm_file,
            {
                "hub": hub_obj,
                "verbatim_parts": verbatim_stems,
                "children": children,
            },
        )

    summary_file = draft_dir / "summary.v2.json"
    if not (paper_dir / "SOURCE.txt").exists() and summary_file.is_file():
        source = str(json.loads(summary_file.read_text(encoding="utf-8-sig")).get("source_pdf") or "")
        if source.lower().endswith(".pdf") and Path(source).is_file():
            (paper_dir / "SOURCE.txt").write_text(source + "\n", encoding="utf-8", newline="\n")

    result = {
        "paragraphs": len(all_nonempty_paras),
        "sections": len(boundaries),
        "equations": len(eq_dict),
        "inline_entries": len(inline_dict),
        "verbatim_parts": verbatim_stems,
        "greek_crosscheck_warnings": greek_warnings,
    }
    if backed_up_to is not None:
        result["backed_up_to"] = str(backed_up_to)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd")

    p_ex = sub.add_parser("extract", help="Extract blocks, auto-resolved math, and Vision contact sheets")
    p_ex.add_argument("pdf", type=Path)
    p_ex.add_argument("out_dir", type=Path)

    p_ap = sub.add_parser("apply", help="Apply resolved math-map and section splits to paper dir")
    p_ap.add_argument("draft_dir", type=Path)
    p_ap.add_argument("paper_dir", type=Path)
    p_ap.add_argument("--map", required=True, type=Path)
    p_ap.add_argument("--equations", type=Path, default=None)
    p_ap.add_argument("--sections", type=Path, default=None)
    p_ap.add_argument("--force", action="store_true")

    # Backwards-compatible positional `math_extract_v2.py <pdf> <out_dir>`
    raw_args = sys.argv[1:] if argv is None else argv
    if raw_args and raw_args[0] not in ("extract", "apply", "-h", "--help"):
        raw_args = ["extract"] + list(raw_args)

    configure_utf8_stdio()
    args = ap.parse_args(raw_args)
    if args.cmd == "extract":
        res = extract_v2_candidates(args.pdf, args.out_dir)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "apply":
        res = apply_v2_draft(
            args.draft_dir,
            args.paper_dir,
            map_path=args.map,
            equations_path=args.equations,
            sections_path=args.sections,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
