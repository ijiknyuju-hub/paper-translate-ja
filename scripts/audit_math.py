#!/usr/bin/env python3
"""Check transcribed math against page images of the source PDF (`audit-math`).

M0  symbol census (no model): risk flags for rare subscripts, sub/sup mixing, ambiguous `/`, accents.
M1  map every EQ / IM / table math span, plus a sample of dropped glyph runs, to a physical PDF page.
M2  `claude -p` reads 220 dpi page tiles and reports the printed formula; seven planted mutations go in
    their own batch and measure whether the run can be trusted.
M3  proposed fixes must be safe, compile with LuaLaTeX and survive a second reading before they are
    written; `meta/math_audit.json` binds the result to the current files.

TeX-derived papers skip the model: equation numbers are compared with the tags in the source PDF.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import unicodedata

import pymupdf as fitz

import platform_config
from audit_paper import read_tsv
from common import (atomic_write_text, configure_utf8_stdio, extract_cell_math_spans, sha256_file,
                    sha256_text, strip_cell_math_spans, unsafe_tex, update_translation_meta)
from llm_client import call_claude_vision, is_quota_or_auth_error, report_fallback
from math_extract_v2 import pdf_tag_hits, validate_draft_dir
from paper_ir import (find_source_pdf, has_unconverted_tokens, is_reference_stem, is_tex_source, list_table_tsvs,
                      math_audit_hashes)

DEFAULT_MODEL = platform_config.AUDIT_MATH_DEFAULT_MODEL
SINGLE_VENDOR_MODEL = platform_config.SINGLE_CLAUDE_MODEL
AUTO_FILL_DEFAULT_MODEL = platform_config.AUTO_FILL_DEFAULT_MODEL
MIN_CANARY_RECALL = 0.85


def _vision_attempts(stage: str, model: str | None, effort: str | None, settings: dict | None) -> list[dict]:
    """Claude Vision candidates of `stage` after CLI overrides; `model` None means "use the stage default"."""
    pinned = (model.strip() if isinstance(model, str) else "") or None
    if pinned and pinned.lower() == "auto":
        pinned = None
    return [{**c, "llm": "claude"} for c in
            platform_config.stage_attempts(stage, None, pinned, effort, settings=settings)]


def resolve_auto_fill_candidates(model: str | None = None, effort: str | None = None, *,
                                 settings: dict | None = None) -> list[dict]:
    """`{llm, model, effort}` to try in order: CLI > settings.models.auto_fill > claude-sonnet-5-6."""
    return [{**c, "model": c["model"] or AUTO_FILL_DEFAULT_MODEL}
            for c in _vision_attempts("auto_fill", model, effort, settings)]


def resolve_auto_fill_model(model: str | None = None, *, settings: dict | None = None) -> str:
    """Model of the first auto-fill candidate."""
    return resolve_auto_fill_candidates(model, settings=settings)[0]["model"]


def resolve_audit_math_candidates(model: str | None = None, effort: str | None = None, *,
                                  settings: dict | None = None) -> list[dict]:
    """`{llm, model, effort}` to try in order: CLI > settings.models.audit_math > auto (Sonnet for <=1 vendor, else Opus).
    Lightweight candidates are dropped; when nothing else is left the first one is returned for the caller to refuse."""
    attempts = _vision_attempts("audit_math", model, effort, settings)
    if any(c["model"] is None for c in attempts):
        vendors = platform_config.detect_available_llms().get("vendors", [])
        default = SINGLE_VENDOR_MODEL if len(vendors) <= 1 else DEFAULT_MODEL
        attempts = [{**c, "model": c["model"] or default} for c in attempts]
    return [c for c in attempts if not platform_config.is_lightweight_model(c["model"])] or attempts[:1]


def resolve_audit_math_model(model: str | None = None, *, settings: dict | None = None) -> str:
    """Model of the first audit-math candidate."""
    return resolve_audit_math_candidates(model, settings=settings)[0]["model"]


MAX_DROP_CHECKS = 15
BATCH_ITEMS = 30
IM_TOKEN = re.compile(r"⟦IM:([A-Za-z0-9._-]+)⟧")
ANY_TOKEN = re.compile(r"⟦(?:EQ|IM|TABLE|FIG|MC):[A-Za-z0-9._-]+⟧")

SYSTEM_PROMPT = r"""You proofread LaTeX transcriptions of mathematics against images of the printed page.
The images are overlapping tiles of the listed PDF pages, each preceded by a label.
For every item find the printed formula on that page (surrounding_en_context shows where; >>><<< marks it),
read it glyph by glyph from the IMAGE, and only then compare it with current_latex. Do not trust current_latex.

Real differences: a subscript versus superscript, a different letter or digit, accents (bar, tilde, hat),
dots above or lines below letters (\dot, \ddot, \underline), negation slashes through relations (\notin versus \in, \neq versus =),
primes, relations (< versus \le), signs, what lies inside a fraction or root, missing or extra terms,
bold / calligraphic / blackboard variables.
Not differences: italic versus upright words, spacing, \displaystyle, aligned/gathered wrappers, line breaks,
equation numbers, trailing punctuation, equivalent commands.
kind DROP_CHECK: these glyphs were removed from the text. status "ok" if nothing mathematical is lost (running
head, page or footnote number, table or figure content, or already present in the context); else "mismatch".
kind TEXT_CHECK: these glyphs were kept as plain non-mathematical text. status "ok" if the printed text is ordinary
prose, URL, or identifier with no lost subscripts, superscripts, accents, or formula structure; else "mismatch".

Answer with ONLY a JSON array, one object per item, keys in exactly this order:
{"id": "...", "printed_latex": "what the page prints", "diff_note": "the difference, or empty if identical",
 "status": "ok" | "mismatch" | "source_erratum_suspect" | "unreadable", "fixed_latex": "..."}
status "ok" requires an empty diff_note. For "mismatch", fixed_latex is the complete replacement for current_latex
in the same style (no $ delimiters, no equation number). Use "source_erratum_suspect" only when current_latex
matches the print but the print itself looks wrong. Escape every backslash for JSON."""


# ---------------------------------------------------------------- M0: symbol census

_ARG = r"(?:\{(?:[^{}]|\{[^{}]*\})*\}|\\[A-Za-z]+|[^\s{}\\])"
_BASE = (r"(?:\\(?:mathit|mathrm|mathbf|boldsymbol|mathcal|mathbb|bar|tilde|hat)\{(?:[^{}]|\{[^{}]*\})*\}"
         r"|\\(?!sum|prod|int|max|min|lim|arg|under|over|left|right)[A-Za-z]+|[A-Za-z])")
SCRIPTED = re.compile(rf"({_BASE})'*((?:\s*[_^]\s*{_ARG})+)")
SCRIPT = re.compile(rf"([_^])\s*({_ARG})")


def census(formulas: dict[str, str]) -> dict[str, list[str]]:
    """key -> risk flags."""
    pairs: dict[str, list[tuple[str, str, str]]] = {}
    count: Counter = Counter()
    kinds: dict[str, set] = defaultdict(set)
    for key, tex in formulas.items():
        found = []
        for m in SCRIPTED.finditer(tex):
            for mark, arg in SCRIPT.findall(m.group(2)):
                item = (m.group(1), mark, arg.strip("{}"))
                found.append(item)
                count[item] += 1
                kinds[item[0]].add(mark)
        pairs[key] = found
    base_total: Counter = Counter()
    for (base, _, _), n in count.items():
        base_total[base] += n
    flags: dict[str, list[str]] = {}
    for key, tex in formulas.items():
        f = []
        for item in pairs[key]:
            if count[item] == 1 and base_total[item[0]] - 1 >= 3:
                f.append(f"rare script {item[0]}{item[1]}{{{item[2]}}}")
            if len(kinds[item[0]]) > 1:
                f.append(f"{item[0]} appears with both sub- and superscripts")
        if "\\displaystyle" not in tex and re.search(r"/\s*[^\s{(]+\s*(?:[+\-]|[A-Za-z\\])", tex):
            f.append("inline '/' with unclear denominator")
        if re.search(r"\\(?:bar|tilde|hat|widehat|widetilde|overline|underline|ddot|dot)(?![A-Za-z])|'|\\prime", tex):
            f.append("accent or prime")
        if re.search(r"<|>|\\(?:le|ge|leq|geq|prec|succ)(?![A-Za-z])", tex):
            f.append("strict/weak inequality")
        if re.search(r"\\(?:notin|neq|ne|not)(?![A-Za-z])|[∉≠]", tex):
            f.append("negated relation")
        flags[key] = list(dict.fromkeys(f))[:4]
    return flags


# ---------------------------------------------------------------- M1: items and pages

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKC", s).lower())


def _paras(path: Path) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", path.read_text(encoding="utf-8-sig").strip()) if p.strip()]


def _json_dict(path: Path, key: str) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
    return data.get(key, data)


class PageFinder:
    def __init__(self, doc, blocks: list[dict]):
        self.pages = {i + 1: _norm(p.get_text()) for i, p in enumerate(doc)}
        self.blocks = [(b["page"], _norm(ANY_TOKEN.sub("", b.get("text", "")))) for b in blocks]

    def find(self, left: str, right: str, whole: str = "") -> int | None:
        page, _ = self.find_with_hint(left, right, whole, near_page=None, allow_fallback=False)
        return page

    def find_with_hint(
        self,
        left: str,
        right: str,
        whole: str = "",
        near_page: int | None = None,
        *,
        allow_fallback: bool = True,
    ) -> tuple[int | None, list[int]]:
        keys: list[str] = []
        for n in (50, 35, 24, 16, 12):
            keys += [k for k in (_norm(left)[-n:], _norm(right)[:n]) if len(k) >= min(n, 12)]
        chunks = sorted((_norm(c) for c in ANY_TOKEN.split(whole)), key=len, reverse=True)
        keys += [c[i:i + 30] for c in chunks[:3] if len(c) >= 20 for i in (0, max(0, len(c) // 2 - 15))]
        keys += [c[:30] for c in chunks[:3] if 12 <= len(c) < 20]
        narrowest_multi: list[int] | None = None
        multi_list: list[list[int]] = []
        for key in dict.fromkeys(keys):
            hits = sorted({p for p, t in self.blocks if key in t} or {p for p, t in self.pages.items() if key in t})
            if len(hits) == 1:
                return hits[0], []
            if len(hits) > 1:
                multi_list.append(hits)
                if narrowest_multi is None or len(hits) < len(narrowest_multi):
                    narrowest_multi = hits
        if not allow_fallback:
            return None, []
        if near_page is not None:
            for hits in multi_list:
                close = [p for p in hits if abs(p - near_page) <= 2]
                if close:
                    best = min(close, key=lambda p: (abs(p - near_page), p))
                    return best, [p for p in hits if p != best]
            local_pages = [p for p in (near_page - 1, near_page, near_page + 1) if p in self.pages]
            short_keys = [
                k for n in (10, 7, 5)
                for k in (_norm(left)[-n:], _norm(right)[:n], *(_norm(c)[:n] for c in ANY_TOKEN.split(whole)))
                if len(k) >= 5
            ]
            for sk in dict.fromkeys(short_keys):
                lhits = [p for p in local_pages if sk in self.pages[p]]
                if len(lhits) == 1:
                    return lhits[0], [p for p in (narrowest_multi or []) if p != lhits[0]]
            return near_page, [p for p in (narrowest_multi or []) if p != near_page]
        if narrowest_multi and len(narrowest_multi) <= 4:
            return narrowest_multi[0], narrowest_multi[1:]
        return None, []


def _context(text: str, start: int, end: int, latex: dict[str, str]) -> str:
    def plain(s: str) -> str:
        return IM_TOKEN.sub(lambda m: f"${latex.get(m.group(1), '?')}$", s)

    return f"{plain(text[:start])[-60:]}>>>{plain(text[start:end])}<<<{plain(text[end:])[:60]}"


def build_pdf_tag_pages(doc) -> dict[str, list[int]]:
    """Map every printed equation tag number to all 1-based PDF pages where it appears."""
    by_num: dict[str, set[int]] = defaultdict(set)
    for h in pdf_tag_hits(doc):
        key = str(h["num"]).strip("()")
        if key:
            by_num[key].add(int(h["page"]) + 1)
    return {k: sorted(v) for k, v in by_num.items()}


def pick_equation_pages(
    tag_pages: dict[str, list[int]],
    num: str,
    occ_page: int | None = None,
) -> tuple[int | None, int | None, list[int]]:
    """Pick `(primary_page, tail_page_for_ranges, extra_near_pages)` for equation `num`.

    When the same tag number appears on multiple pages (e.g. an early prose citation at a column margin
    and the real display equation later), pick the tag hit closest to `occ_page` (tie-breaking toward
    the later page because `near()` probes preceding paragraphs first). If every tag hit is >3 pages
    away from `occ_page`, fall back to `occ_page` and keep the tag hit as a retry `near` hint.
    """
    clean = str(num).strip("()")
    head, sep, tail = clean.partition("-")
    cands = tag_pages.get(clean) or tag_pages.get(head) or []
    extra_near: list[int] = []
    if cands and occ_page is not None:
        best = min(cands, key=lambda p: (abs(p - occ_page), -p))
        if abs(best - occ_page) <= 3:
            page: int | None = best
            extra_near = [p for p in cands if p != page and abs(p - occ_page) <= 3]
        else:
            page = occ_page
            extra_near.append(best)
    elif cands:
        page = cands[0]
    else:
        page = occ_page

    tail_page: int | None = None
    if page is not None and sep and tail:
        after = [p for p in tag_pages.get(tail, []) if p >= page]
        if after and after[0] != page:
            tail_page = after[0]
    return page, tail_page, extra_near


def collect_items(paper_dir: Path, doc) -> dict:
    """Items to check, each bound to a page; `unlocated` lists formulas with no page."""
    equations = _json_dict(paper_dir / "rebuild/equations.json", "equations")
    inline = _json_dict(paper_dir / "rebuild/inline-math.json", "inline")
    draft = paper_dir / "_scratch/draft"
    load = lambda n, d: json.loads((draft / n).read_text(encoding="utf-8-sig")) if (draft / n).is_file() else d
    blocks = load("blocks.json", [])
    candidates, mapping = load("math-candidates.v2.json", {}), load("math-map.json", {})
    finder = PageFinder(doc, blocks)
    block_text = {b["id"]: b.get("text", "") for b in blocks}

    resolved: dict[str, object] = {}
    for cid, cand in candidates.items():
        entry = mapping.get(cid)
        value = entry.get("latex") if isinstance(entry, dict) else entry
        resolved[cid] = value if value is not None else cand.get("auto_latex")

    def _fill_mc(cid_key: str) -> str:
        val = resolved.get(cid_key)
        if val == "drop":
            return ""
        if val in (False, "false"):
            return str((candidates.get(cid_key) or {}).get("raw") or "")
        return f"${val or '?'}$"

    def cid_context(cid: str, occ: dict) -> str:
        text = block_text.get(occ.get("block"), "")
        token = f"⟦MC:{cid}⟧"
        at = text.find(token)
        if at < 0:
            return ""
        fill = lambda s: re.sub(r"⟦MC:(\w+)⟧", lambda m: _fill_mc(m.group(1)), s)
        return f"{fill(text[:at])[-60:]}>>>{fill(token)}<<<{fill(text[at + len(token):])[:60]}"

    stems = [p.stem for p in sorted((paper_dir / "sections").glob("*.txt")) if not is_reference_stem(p.stem, set())]
    uses: dict[str, list[dict]] = defaultdict(list)  # IM id -> section occurrences
    eq_uses: dict[str, dict] = {}
    table_pages: dict[str, int | None] = {}
    unlocated: list[str] = []
    flat_paras: list[tuple[str, int, str]] = [
        (stem, p_i, para)
        for stem in stems
        for p_i, para in enumerate(_paras(paper_dir / "sections" / f"{stem}.txt"))
    ]
    direct_pages: list[int | None] = [finder.find("", "", para) for _, _, para in flat_paras]

    def near_global(g_idx: int) -> tuple[int | None, list[int]]:
        """Closest anchored paragraph page across stem boundaries, plus bracketed pages across a page break."""
        prev_p = next((direct_pages[j] for j in range(g_idx - 1, max(-1, g_idx - 31), -1) if direct_pages[j] is not None), None)
        next_p = next((direct_pages[j] for j in range(g_idx + 1, min(len(flat_paras), g_idx + 31)) if direct_pages[j] is not None), None)
        near_hit: int | None = None
        for d in range(1, 31):
            for s in (-1, 1):
                j = g_idx + s * d
                if 0 <= j < len(flat_paras) and direct_pages[j] is not None:
                    near_hit = direct_pages[j]
                    break
            if near_hit is not None:
                break
        span: list[int] = []
        if prev_p is not None and next_p is not None and 0 < abs(next_p - prev_p) <= 3:
            lo, hi = min(prev_p, next_p), max(prev_p, next_p)
            span = [p for p in range(lo, hi + 1) if p != near_hit]
        return near_hit, span

    for g_idx, (stem, p_i, para) in enumerate(flat_paras):
        if direct_pages[g_idx] is not None:
            near_p = direct_pages[g_idx]
            next_p = next(
                (direct_pages[j] for j in range(g_idx + 1, min(len(flat_paras), g_idx + 31)) if direct_pages[j] is not None),
                None,
            )
            span_hint = (
                [p for p in range(near_p + 1, next_p + 1)]
                if next_p is not None and 1 < next_p - near_p <= 3
                else []
            )
        else:
            near_p, span_hint = near_global(g_idx)
        for t_key in re.findall(r"⟦TABLE:([A-Za-z0-9._-]+)⟧", para):
            table_pages[t_key] = near_p
        for m in re.finditer(r"⟦(IM|EQ):([A-Za-z0-9._-]+)⟧", para):
            left = ANY_TOKEN.split(para[: m.start()])[-1]
            right = ANY_TOKEN.split(para[m.end():])[0]
            page, near_hint = finder.find_with_hint(left, right, para, near_page=near_p)
            merged_hint = sorted({p for p in (*near_hint, *span_hint) if p != page})
            occ = {
                "stem": stem,
                "para": p_i,
                "page": page,
                "near_hint": merged_hint,
                "context": _context(para, m.start(), m.end(), inline),
            }
            if m.group(1) == "IM":
                if m.group(2) not in inline:
                    unlocated.append(f"IM:{m.group(2)}")
                uses[m.group(2)].append(occ)
            else:
                if m.group(2) not in equations:
                    unlocated.append(f"EQ:{m.group(2)}")
                eq_uses.setdefault(m.group(2), occ)

    unlocated = list(dict.fromkeys(unlocated))
    flags = census({**{f"EQ:{k}": v for k, v in equations.items()}, **{f"IM:{k}": v for k, v in inline.items()}})
    items: list[dict] = []

    def add(kind: str, ref: str, latex: str, page: int, context: str, **extra) -> None:
        items.append({"kind": kind, "ref": ref, "latex": latex, "page": page, "context": context,
                      "flags": flags.get(f"{kind}:{ref}", []), **extra})

    tag_pages = build_pdf_tag_pages(doc)
    for num, latex in equations.items():
        occ = eq_uses.get(num, {})
        page, tail_page, extra_near = pick_equation_pages(tag_pages, num, occ.get("page"))
        if page is None:
            unlocated.append(f"EQ:{num}")
            continue
        extra = {"near_hint": extra_near} if extra_near else {}
        add("EQ", num, latex, page, f"display equation numbered ({num}); {occ.get('context', '')}", **extra)
        if tail_page and tail_page != page:
            add("EQ", num, latex, tail_page, f"last row of the display numbered ({num})")

    squash = lambda s: re.sub(r"\s+|\\displaystyle", "", s or "")
    cids_by_latex: dict[str, list[str]] = defaultdict(list)
    for cid, value in resolved.items():
        if isinstance(value, str) and value not in ("drop", "false"):
            cids_by_latex[squash(value)].append(cid)
    def _occ_alive(cid: str, occ: dict) -> bool:
        b_id = occ.get("block")
        if not block_text or not b_id:
            return True
        return b_id in block_text and f"⟦MC:{cid}⟧" in block_text[b_id]

    for key, latex in inline.items():
        occs = uses.get(key, [])
        if not occs:
            continue
        risky = bool(flags.get(f"IM:{key}"))
        covered: set[int] = set()
        cid_page_counts: Counter[int] = Counter()
        cids = cids_by_latex.get(squash(latex), [])
        for cid in cids:
            occ_list = [o for o in candidates[cid].get("occurrences", []) if _occ_alive(cid, o)]
            for occ in occ_list:
                cid_page_counts[occ["page"]] += 1
            for occ in occ_list if risky else occ_list[:1]:
                if occ["page"] in covered:
                    continue
                covered.add(occ["page"])
                add("IM", key, latex, occ["page"], cid_context(cid, occ), cid=cid)
        remaining_cid = Counter(cid_page_counts)
        total_cid_occs = sum(cid_page_counts.values())
        for occ in occs:
            p_direct = occ.get("page")
            if p_direct is not None and remaining_cid[p_direct] > 0:
                remaining_cid[p_direct] -= 1
        pending_occs = [
            occ for occ in occs
            if occ["page"] is not None and occ["page"] not in covered and (not cids or not covered or risky)
        ]
        suppressed_idx: set[int] = set()
        if len(occs) <= total_cid_occs and pending_occs:
            # Order-independent check: only suppress ambiguous `near_hint` duplicates when total prose
            # uses do not exceed extracted `cid` occurrences and competing matches fit `remaining_cid[h]`.
            by_cov_hint: dict[int, list[int]] = defaultdict(list)
            for idx, occ in enumerate(pending_occs):
                cov_hints = [h for h in occ.get("near_hint", []) if h in covered and remaining_cid[h] > 0]
                if len(cov_hints) == 1:
                    by_cov_hint[cov_hints[0]].append(idx)
            for h, idxs in by_cov_hint.items():
                if len(idxs) <= remaining_cid[h]:
                    suppressed_idx.update(idxs)
        for idx, occ in enumerate(pending_occs):  # hand-typed math and occurrences the extractor never saw
            if idx in suppressed_idx:
                continue
            if occ["page"] not in covered:
                covered.add(occ["page"])
                extra_im = {"near_hint": occ["near_hint"]} if occ.get("near_hint") else {}
                add("IM", key, latex, occ["page"], occ["context"], **extra_im)
        if not covered:
            unlocated.append(f"IM:{key}")

    for tsv in list_table_tsvs(paper_dir / "rebuild/tables"):
        rows = read_tsv(tsv)
        inners = [s[1:-1] for row in rows for cell in row for s in extract_cell_math_spans(cell)]
        spans = list(dict.fromkeys(s for s in inners if re.search(r"\\|[_^=<>{}]|^[A-Za-z]$", s)))
        if not spans:
            continue
        cells = {k for row in rows for c in row if len(k := _norm(strip_cell_math_spans(c))) >= 6}
        hits = Counter(p for c in cells for p, text in finder.pages.items() if c in text)
        best = hits.most_common(2)
        page = best[0][0] if best and best[0][1] >= 2 and (len(best) == 1 or best[0][1] > best[1][1]) else None
        page = page or table_pages.get(tsv.stem.removeprefix("table").lstrip("-"))
        for i, span in enumerate(spans, 1):
            ref = f"{tsv.stem}#{i}"
            if page is None:
                unlocated.append(f"IM:{ref}")
            else:
                items.append({"kind": "IM", "ref": ref, "latex": span.strip("`"), "span": span, "page": page,
                              "table": tsv.name,
                              "context": f"cell of {tsv.stem}", "flags": []})

    def _occ_inside_url(cid: str, occ: dict) -> bool:
        raw_b = block_text.get(occ.get("block"), "")
        token = f"⟦MC:{cid}⟧"
        at = raw_b.find(token)
        if at < 0:
            return False
        expanded_left = re.sub(r"⟦MC:(\w+)⟧", lambda m: str((candidates.get(m.group(1)) or {}).get("raw") or ""), raw_b[:at])
        tail = expanded_left.rsplit(None, 1)[-1] if expanded_left and not expanded_left[-1].isspace() else ""
        return bool(re.search(r"(?:https?://|www\.)", tail, re.I))

    mathy = lambda c: bool(re.search(r":(?:sub|sup)\b|[\u0370-\u03ff]|[=≤≥∑∈]", c.get("signature", "") + c.get("raw", "")))
    all_dropped_mathy = [cid for cid, c in candidates.items() if resolved.get(cid) == "drop" and mathy(c) and c.get("occurrences")]
    dropped = [(cid, c, live_occs) for cid, c in candidates.items()
               if resolved.get(cid) == "drop" and mathy(c)
               and (live_occs := [o for o in c.get("occurrences", []) if _occ_alive(cid, o)])]
    for cid, cand, live_occs in dropped[:MAX_DROP_CHECKS]:
        occ = live_occs[0]
        add("DROP_CHECK", cid, f"(removed glyphs: {cand.get('raw', '')})", occ["page"], cid_context(cid, occ))
    all_kept_mathy = [cid for cid, c in candidates.items()
                      if resolved.get(cid) in (False, "false") and mathy(c) and c.get("occurrences")]
    kept_text = [(cid, c, non_url) for cid, c in candidates.items()
                 if resolved.get(cid) in (False, "false") and mathy(c)
                 and (live_occs := [o for o in c.get("occurrences", []) if _occ_alive(cid, o)])
                 and (non_url := [o for o in live_occs if not _occ_inside_url(cid, o)])]
    for cid, cand, non_url in kept_text[:MAX_DROP_CHECKS]:
        occ = non_url[0]
        add("TEXT_CHECK", cid, f"(kept as plain text: {cand.get('raw', '')})", occ["page"], cid_context(cid, occ))
    return {"items": items, "unlocated": unlocated, "uses": uses, "equations": equations, "inline": inline,
            "census_flagged": sum(bool(v) for v in flags.values()),
            "superseded_drop_skipped": len(all_dropped_mathy) - len(dropped),
            "superseded_text_skipped": len(all_kept_mathy) - len(kept_text)}


# ---------------------------------------------------------------- M2: page tiles and vision calls

def page_tiles(page) -> list[tuple[str, bytes]]:
    """Overlapping halves (quarters on two-column pages) of the printed area at up to 220 dpi."""
    rot_mat = page.rotation_matrix if page.rotation else None
    boxes = [
        (fitz.Rect(b[:4]) * rot_mat if rot_mat is not None else fitz.Rect(b[:4]))
        for b in page.get_text("blocks")
        if b[4].strip()
    ]
    area = fitz.Rect(page.rect)
    if boxes:
        union = fitz.Rect(boxes[0])
        for b in boxes[1:]:
            union |= b
        area = (union + (-14, -14, 14, 14)) & page.rect
    mid_x, mid_y, width = page.rect.width / 2, (area.y0 + area.y1) / 2, page.rect.width
    right = sum(b.x0 >= mid_x - 10 and b.width < width * 0.55 for b in boxes)
    left = sum(b.x1 <= mid_x + 10 and b.width < width * 0.55 for b in boxes)
    columns = ([("left ", area.x0, mid_x + 8), ("right ", mid_x - 8, area.x1)] if min(left, right) >= 4
               else [("", area.x0, area.x1)])
    out = []
    for col, x0, x1 in columns:
        for row, y0, y1 in (("top", area.y0, mid_y + 22), ("bottom", mid_y - 22, area.y1)):
            clip = fitz.Rect(x0, y0, x1, y1)
            dpi = min(220, int(1568 * 72 / max(clip.width, clip.height)))
            out.append((col + row, page.get_pixmap(dpi=dpi, clip=clip).tobytes("png")))
    return out


_JSON_STRING_RE = re.compile(r'"((?:\\.|[^"\\])*)"')
_INNER_TOKEN_RE = re.compile(r'\\\\|\\"|\\/|\\u[0-9a-fA-F]{4}|\\r(?=\\n)|\\n([A-Za-z]*)|\\t([A-Za-z]*)|\\')
_BEGIN_ENV_PREFIX_RE = re.compile(r'\\{1,2}begin\{[A-Za-z*]+\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?[ \t]*(?:\\r)?$')
_LINE_BREAK_PREFIX_RE = re.compile(
    r'(?:\\{1,2}begin\{[A-Za-z*]+\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?|\\\\\\\\(?:\[[^\]]*\])?|\\{1,2}hline)[ \t]*(?:\\r)?$'
)
_BARE_N_TEX_RE = re.compile(
    r'^(?:neq|ne|nu|ni|nabla|notin|not|neg|negthinspace|natural|newline|nonumber|nobreak|noindent|'
    r'nolimits|newcommand|normalsize|normalfont|nmid|nshortmid|nparallel|nshortparallel|nsim|ncong|'
    r'nless|ngtr|nleq|ngeq|nleqslant|ngeqslant|nleqq|ngeqq|nprec|nsucc|npreceq|nsucceq|'
    r'nsubset|nsupset|nsubseteq|nsupseteq|nsubseteqq|nsupseteqq|nexists|'
    r'nleftarrow|nrightarrow|nLeftarrow|nRightarrow|nleftrightarrow|nLeftrightarrow|'
    r'nwarrow|nearrow|nvdash|nvDash|nVdash|nVDash|ntriangleleft(?:eq)?|ntriangleright(?:eq)?)$'
)
_BARE_T_TEX_RE = re.compile(
    r'^(?:tag|tbinom|text\w*|theta|times|tilde|tau|to|top|tan|tanh|tfrac|therefore|thick\w*|thin\w*|tiny|'
    r'triangle\w*|tt)$'
)


def parse_reply(text: str) -> list[dict]:
    body = text[text.find("["): text.rfind("]") + 1]

    def _is_bare_tab(inner: str, pos: int, letters: str) -> bool:
        if not letters:
            return False
        after_nl = pos >= 2 and inner[pos - 2:pos] in ("\\n", "\\t")
        return (not after_nl) or bool(_BARE_T_TEX_RE.match("t" + letters))

    def _has_bare_escape(inner: str) -> bool:
        for m in _INNER_TOKEN_RE.finditer(inner):
            tok = m.group(0)
            if tok in ("\\\\", '\\"', "\\/", "\\r") or tok.startswith("\\u"):
                continue
            if m.group(1) is not None:
                letters = m.group(1)
                if letters and _BARE_N_TEX_RE.match("n" + letters) and not _LINE_BREAK_PREFIX_RE.search(inner[: m.start()]):
                    return True
                continue
            if m.group(2) is not None:
                if _is_bare_tab(inner, m.start(), m.group(2)):
                    return True
                continue
            return True
        return False

    def _fix_string(sm: re.Match[str]) -> str:
        inner = sm.group(1)
        if "\\" not in inner or not _has_bare_escape(inner):
            return sm.group(0)

        def _fix_inner(m: re.Match[str]) -> str:
            tok = m.group(0)
            if tok in ("\\\\", '\\"', "\\/", "\\r") or tok.startswith("\\u"):
                return tok
            if m.group(1) is not None:
                letters = m.group(1)
                # Once mixed bare escapes are detected in this string, treat `\\\\\nu` as `\\` + bare `\nu`
                # while still preserving newlines right after `\begin{...}` (e.g. `\begin{aligned}\ne^x`).
                if letters and _BARE_N_TEX_RE.match("n" + letters) and not _BEGIN_ENV_PREFIX_RE.search(inner[: m.start()]):
                    return "\\\\n" + letters
                return tok
            if m.group(2) is not None:
                letters = m.group(2)
                return ("\\\\t" + letters) if _is_bare_tab(inner, m.start(), letters) else tok
            return "\\\\"

        return '"' + _INNER_TOKEN_RE.sub(_fix_inner, inner) + '"'

    # LaTeX backslashes are often left unescaped (`\beta` would silently become a backspace).
    body = _JSON_STRING_RE.sub(_fix_string, body)
    data = json.loads(body)
    return [d for d in data if isinstance(d, dict) and "id" in d]


def verdict(reply: dict | None) -> str:
    if not reply or reply.get("status") not in ("ok", "mismatch", "source_erratum_suspect"):
        return "unreadable"
    if reply["status"] == "ok" and str(reply.get("diff_note") or "").strip():
        return "mismatch"
    return reply["status"]


_TOKEN = re.compile(r"\\(?:mathcal|mathbb|mathbf|mathrm|mathfrak|mathscr|boldsymbol)\{[^{}]*\}|\\[A-Za-z]+|\S")
_SYMBOL = re.compile(r"\\(?:math(?:cal|bb|bf|frak|scr)\{|boldsymbol\{|(?:var)?(?:epsilon|phi|theta|sigma|rho|pi)\b|"
                     r"digamma|Delta|Lambda|Gamma|Omega|Sigma|Pi|Phi|ell\b)")


def symbol_swaps(old: str, new: str) -> set[str]:
    """Letter-like tokens of `old` that the reading replaced by another symbol (e.g. `\\mathcal{F}`)."""
    a, b = _TOKEN.findall(old), _TOKEN.findall(new)
    return {a[i] for tag, i, i2, j, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
            if tag == "replace" and i2 - i == j2 - j == 1 and (_SYMBOL.match(a[i]) or _SYMBOL.match(b[j]))}


def make_batches(items: list[dict]) -> list[list[dict]]:
    by_page: dict[int, list[dict]] = defaultdict(list)
    for it in items:
        by_page[it["page"]].append(it)
    return [group[i:i + BATCH_ITEMS] for _, group in sorted(by_page.items()) for i in range(0, len(group), BATCH_ITEMS)]


class ModelUnavailable(Exception):
    """The model refused its first call (quota or login) and another candidate can still take over."""


class Reader:
    def __init__(self, doc, model: str, vision, workers: int, *, effort: str | None = None, has_fallback: bool = False):
        self.doc, self.model, self.vision, self.workers = doc, model, vision, workers
        self.options = {"effort": effort} if effort else {}
        self.has_fallback = has_fallback
        self.tiles: dict[int, list] = {}
        self.calls: list[dict] = []
        self.errors: list[str] = []
        self.n = 0

    def _content(self, batch: list[dict]) -> list[dict]:
        content: list[dict] = []
        for page in self._pages(batch):
            for label, png in self.tiles[page]:
                content.append({"type": "text", "text": f"[PDF page {page}, {label}]"})
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}})
        listing = [{"id": it["id"], "kind": it["kind"], "page": it["page"], "current_latex": it["latex"],
                    "surrounding_en_context": it["context"], "risk_flags": it["flags"]} for it in batch]
        content.append({"type": "text", "text": "Items:\n" + json.dumps(listing, ensure_ascii=False, indent=1)})
        return content

    def _pages(self, batch: list[dict]) -> list[int]:
        return sorted({p for it in batch for p in [it["page"], *it.get("near", [])]})

    def _render(self, batches: list[list[dict]]) -> None:
        for page in sorted({p for b in batches for p in self._pages(b)} - set(self.tiles)):
            self.tiles[page] = page_tiles(self.doc[page - 1])  # PyMuPDF is not thread-safe: render here

    def read(self, batches: list[list[dict]]) -> dict[str, dict]:
        """Assign opaque ids and read every batch; unanswered items are asked once more, with the
        neighbouring pages (paragraphs and tables run across page breaks)."""
        for batch in batches:
            for it in batch:
                if "id" not in it:
                    self.n += 1
                    it["id"] = f"m{self.n:03d}"
        self._render(batches)

        def one(batch: list[dict]) -> list[dict]:
            try:
                text, usage = self.vision(self.model, SYSTEM_PROMPT, self._content(batch), **self.options)
                self.calls.append(usage)
                return parse_reply(text)
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                if self.has_fallback and not self.calls and is_quota_or_auth_error(exc):
                    raise ModelUnavailable(str(exc)) from exc
                self.errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
                return []

        replies: dict[str, dict] = {}
        pending = batches
        for _ in range(2):
            queue = pending
            if self.has_fallback and not self.calls and queue:  # one call decides whether this model is usable
                replies.update({str(r["id"]): r for r in one(queue[0])})
                queue = queue[1:]
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                for out in ex.map(one, queue):
                    replies.update({str(r["id"]): r for r in out})
            pending = [rest for b in pending if (rest := [it for it in b if verdict(replies.get(it["id"])) == "unreadable"])]
            if not pending:
                break
            for it in (it for b in pending for it in b):
                cand_near = [it["page"] - 1, it["page"] + 1, *it.get("near_hint", [])]
                it["near"] = sorted({p for p in cand_near if 1 <= p <= len(self.doc) and p != it["page"]})
            self._render(pending)
        return replies


# ---------------------------------------------------------------- canaries

def _swap_index(tex: str) -> str | None:
    table = {"i": "j", "j": "i", "r": "v", "v": "r", "1": "2", "2": "1", "t": "s", "n": "m", "s": "t", "k": "l"}
    m = re.search(r"_\{?([ijrvtnsk12])(?![A-Za-z])", tex)
    return tex[: m.start(1)] + table[m.group(1)] + tex[m.end(1):] if m else None


def _first_sub(pattern: str, repl, tex: str) -> str | None:
    out, n = re.subn(pattern, repl, tex, count=1)
    return out if n and out != tex else None


def _fallback_symbol_mutation(tex: str) -> str | None:
    """Fallback mutation for short formulas (`x`, `\\alpha`, `p=c`, `\\mathcal{F}`) where structural mutations do not apply."""
    greek_swaps = {
        r"\alpha": r"\beta", r"\beta": r"\alpha", r"\gamma": r"\delta", r"\delta": r"\gamma",
        r"\varepsilon": r"\delta", r"\epsilon": r"\delta", r"\zeta": r"\eta", r"\eta": r"\zeta",
        r"\lambda": r"\mu", r"\mu": r"\lambda", r"\theta": r"\phi", r"\phi": r"\theta", r"\varphi": r"\theta",
        r"\sigma": r"\tau", r"\tau": r"\sigma", r"\pi": r"\rho", r"\rho": r"\pi", r"\omega": r"\theta",
        r"\Delta": r"\Omega", r"\Omega": r"\Delta", r"\Gamma": r"\Lambda", r"\Lambda": r"\Gamma",
        r"\infty": "0", r"\emptyset": r"\{0\}", r"\varnothing": r"\{0\}",
    }
    for g_src, g_dst in greek_swaps.items():
        pat = re.escape(g_src) + r"(?![A-Za-z])"
        if re.search(pat, tex):
            return re.sub(pat, lambda _m: g_dst, tex, count=1)
    if "=" in tex and r"\neq" not in tex:
        return tex.replace("=", r"\neq ", 1)
    for m in re.finditer(r"(?<!\\)[A-Za-z]", tex):
        idx = m.start()
        # Skip letters that belong to a LaTeX command name (`\mathcal`, `\mathrm`, etc.)
        k = idx - 1
        while k >= 0 and tex[k].isalpha():
            k -= 1
        if k >= 0 and tex[k] == "\\":
            continue
        ch = m.group(0)
        rep = ("y" if ch == "x" else "x") if ch.islower() else ("G" if ch == "F" else "F")
        return tex[:idx] + rep + tex[idx + 1 :]
    m_num = re.search(r"\d", tex)
    if m_num:
        d = m_num.group(0)
        rep_d = "2" if d == "1" else "1"
        return tex[: m_num.start()] + rep_d + tex[m_num.end() :]
    return None


MUTATIONS = {
    "sub<->sup": lambda t: _first_sub(r"(?<=[A-Za-z}])_(?=\{?[A-Za-z0-9])(?<!sum_)(?<!prod_)(?<!max_)(?<!min_)", "^", t)
    if not re.search(r"\\(?:sum|prod|max|min|lim|int)_", t) and "^" not in t else None,
    "accent": lambda t: _first_sub(r"\\(bar|tilde|hat)(?![A-Za-z])",
                                   lambda m: "\\" + {"bar": "tilde", "tilde": "hat", "hat": "bar"}[m.group(1)], t),
    "prime": lambda t: t.replace("'", "", 1) if "'" in t else _first_sub(r"(?<![\\A-Za-z])([A-Za-z])(?=_)", r"\1'", t),
    "inequality": lambda t: _first_sub(r"\\leq?(?![A-Za-z])|\\geq?(?![A-Za-z])|<|>",
                                       lambda m: {"<": r"\le ", ">": r"\ge "}.get(
                                           m.group(0), "<" if m.group(0).startswith(r"\l") else ">"), t),
    "fraction scope": lambda t: _first_sub(r"\\frac(\{(?:[^{}]|\{[^{}]*\})*\})\{((?:[^{}+\-]|\{[^{}]*\})+)([+\-])([^{}]+)\}",
                                           r"\\frac\1{\2}\3\4", t),
    "index": _swap_index,
    "sign": lambda t: _first_sub(r"(?<=[A-Za-z0-9})\]])(\s*)([+\-])(?=\s*[\\A-Za-z0-9(])",
                                 lambda m: m.group(1) + ("-" if m.group(2) == "+" else "+"), t),
}


def make_canaries(items: list[dict]) -> list[dict]:
    """One planted error per mutation type, on real formulas (including table math and symbol fallback when needed)."""
    pool = [it for it in items if it["kind"] in ("EQ", "IM")]
    weight = Counter(it["page"] for it in pool for fn in MUTATIONS.values() if fn(it["latex"]))
    used: set[str] = set()
    pages: set[int] = set()
    out = []
    for name, fn in MUTATIONS.items():
        options = [it for it in pool if it["ref"] not in used and fn(it["latex"])]
        options.sort(key=lambda it: ("table" in it, it["page"] not in pages, -weight[it["page"]], it["kind"] != "EQ", it["ref"]))
        if not options:
            continue
        it = options[0]
        used.add(it["ref"])
        pages.add(it["page"])
        out.append({**{k: v for k, v in it.items() if k != "id"}, "latex": fn(it["latex"]),
                    "context": it["context"].split(">>>")[0] + ">>> (formula) <<<" + it["context"].split("<<<")[-1]
                    if ">>>" in it["context"] else it["context"], "mutation": name, "original": it["latex"]})
    if not out:
        for it in sorted(pool, key=lambda it: ("table" in it, it["kind"] != "EQ", it["ref"])):
            mut = _fallback_symbol_mutation(it["latex"])
            if mut:
                out.append({**{k: v for k, v in it.items() if k != "id"}, "latex": mut,
                            "context": it["context"].split(">>>")[0] + ">>> (formula) <<<" + it["context"].split("<<<")[-1]
                            if ">>>" in it["context"] else it["context"], "mutation": "symbol", "original": it["latex"]})
                break
    return out


# ---------------------------------------------------------------- M3: compile gate and apply

# Same math setup as `render_latex`, so a formula that passes here also passes `build`.
GATE_PREAMBLE = r"""\documentclass{article}
\usepackage{mathtools}
\usepackage{unicode-math}
\setmathfont{TeX Gyre Termes Math}
\AtBeginDocument{\renewcommand{\digamma}{\mathord{\text{\usefont{U}{msb}{m}{n}\symbol{"7A}}}}}
\providecommand{\bm}[1]{\symbfit{#1}}
\providecommand{\boldsymbol}[1]{\symbfit{#1}}
\providecommand{\square}{\mdlgwhtsquare}
\providecommand{\blacksquare}{\mdlgblksquare}
\providecommand{\varnothing}{\emptyset}
\providecommand{\lt}{<}
\providecommand{\gt}{>}
\providecommand{\argmax}{\operatorname*{argmax}}
\providecommand{\argmin}{\operatorname*{argmin}}
"""

def compile_check(formulas: dict[str, str], macros: str = "") -> set[str]:
    """Keys whose formula LuaLaTeX rejects (one batch run; bisected only on failure)."""
    lua = platform_config.resolve_lualatex_bin()
    if not lua:
        raise RuntimeError("LuaLaTeX not found; cannot validate proposed formulas")

    def ok(keys: list[str]) -> bool:
        body = "\n".join(f"\\[ {formulas[k]} \\]" for k in keys)
        tex = f"{GATE_PREAMBLE}{macros}\n\\begin{{document}}\n{body}\n\\end{{document}}\n"
        with tempfile.TemporaryDirectory(prefix="audit-math-tex-") as tmp:
            (Path(tmp) / "c.tex").write_text(tex, encoding="utf-8", newline="\n")
            res = subprocess.run([str(lua), "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "c.tex"],
                                 cwd=tmp, env=platform_config.tex_env(Path(lua)), capture_output=True, timeout=240)
            log = Path(tmp) / "c.log"
            missing = log.is_file() and "Missing character" in log.read_text(encoding="utf-8-sig", errors="replace")
        return res.returncode == 0 and not missing

    def bisect(keys: list[str]) -> set[str]:
        if not keys or ok(keys):
            return set()
        if len(keys) == 1:
            return set(keys)
        h = len(keys) // 2
        return bisect(keys[:h]) | bisect(keys[h:])

    if not ok([]):
        raise RuntimeError("LuaLaTeX cannot compile an empty document with the math preamble")
    return bisect(list(formulas))


def _update_meta(path: Path, source: Path) -> None:
    update_translation_meta(
        path, source, reason="audit_math fix", create_if_missing=False, refresh_source_hash=True
    )


def _split_token(paper_dir: Path, stem: str, para_index: int, old: str, new: str) -> bool:
    """Swap every `old` IM token of one paragraph in the source and, if present, the translation."""
    source = paper_dir / "sections" / f"{stem}.txt"
    targets = [source] + [p for p in [paper_dir / "ja/parts" / f"{stem}.ja.txt"] if p.is_file()]
    planned = []
    for path in targets:
        pieces = re.split(r"(\n\s*\n)", path.read_text(encoding="utf-8-sig"))
        slots = [i for i in range(0, len(pieces), 2) if pieces[i].strip()]
        if para_index >= len(slots) or f"⟦IM:{old}⟧" not in pieces[slots[para_index]]:
            return False
        pieces[slots[para_index]] = pieces[slots[para_index]].replace(f"⟦IM:{old}⟧", f"⟦IM:{new}⟧")
        planned.append((path, "".join(pieces)))
    for path, text in planned:
        atomic_write_text(path, text)
    if len(planned) > 1:
        _update_meta(planned[1][0], source)
    return True


def apply_fixes(paper_dir: Path, data: dict, fixes: list[dict], items: list[dict]) -> tuple[list[dict], list[dict]]:
    """Write confirmed fixes. Returns (applied, not_applied)."""
    equations, inline = data["equations"], data["inline"]
    applied, failed = [], []
    by_ref: dict[tuple, list[dict]] = defaultdict(list)
    for f in fixes:
        by_ref[(f["kind"], f["ref"])].append(f)
    n_split = max([int(k.rsplit("_", 1)[1]) for k in inline if re.fullmatch(r"im_split_\d+", k)] or [0])
    for (kind, ref), group in by_ref.items():
        record = lambda f, **kw: {"kind": kind, "ref": ref, "page": f["page"], "old": f["latex"], "new": f["new"],
                                  "note": f["note"], **kw}
        same_fix = len({f["new"] for f in group}) == 1
        total = sum(it["kind"] == kind and it["ref"] == ref for it in items)
        if kind == "EQ":
            if not same_fix:
                failed += [record(f, reason="conflicting fixes for one equation") for f in group]
                continue
            equations[ref] = group[0]["new"]
            applied.append(record(group[0]))
        elif "table" in group[0]:
            for sub in ("tables", "tables-ja"):
                path = paper_dir / "rebuild" / sub / group[0]["table"]
                if path.is_file():
                    span = group[0]["span"]  # keep the legacy `$`...`$` backticks around the new formula
                    new = f"`{group[0]['new']}`" if span.startswith("`") else group[0]["new"]
                    atomic_write_text(path, path.read_text(encoding="utf-8-sig").replace(f"${span}$", f"${new}$"))
            ja = paper_dir / "rebuild/tables-ja" / group[0]["table"]
            if ja.is_file():
                _update_meta(ja, paper_dir / "rebuild/tables" / group[0]["table"])
            applied.append(record(group[0]))
        elif same_fix and len(group) == total:
            inline[ref] = group[0]["new"]
            applied.append(record(group[0]))
        else:  # only some readings differ: give those paragraphs their own IM id
            for f in group:
                occs = [o for o in data["uses"].get(ref, []) if o["page"] == f["page"]]
                new_id = f"im_split_{n_split + 1:02d}"
                done = [o for o in {(o["stem"], o["para"]) for o in occs}
                        if _split_token(paper_dir, o[0], o[1], ref, new_id)]
                if done:
                    n_split += 1
                    inline[new_id] = f["new"]
                    applied.append(record(f, split_id=new_id, paragraphs=len(done)))
                else:
                    failed.append(record(f, reason="could not isolate the occurrence safely"))
    for name, key, store in (("equations.json", "equations", equations), ("inline-math.json", "inline", inline)):
        path = paper_dir / "rebuild" / name
        if not path.is_file():
            continue
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        target = raw[key] if key in raw else raw
        if target != store:
            target.update(store)
            atomic_write_text(path, json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
    return applied, failed


def _write_stamp(paper_dir: Path, payload: dict) -> None:
    payload = {"version": 1, "date": str(date.today()), **payload, "hashes": math_audit_hashes(paper_dir)}
    path = paper_dir / "meta/math_audit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _write_pending_stamp(paper_dir: Path, model: str, round_name: str) -> None:
    """A formula is in doubt until the next round is read, so an older passing stamp must stop counting now."""
    _write_stamp(paper_dir, {"mode": "vision", "model": model, "external_pack": True, "passed": False,
                             "pending_round": round_name})


def verify_tex_tags(paper_dir: Path, dry_run: bool = False) -> dict:
    """Zero-token check for TeX-derived papers."""
    pdf = find_source_pdf(paper_dir)
    if pdf is None:
        return {"mode": "tex-tags", "passed": False, "error": "SOURCE.txt does not point to a local PDF"}
    eq_path = paper_dir / "rebuild/equations.json"
    raw_eq = json.loads(eq_path.read_text(encoding="utf-8-sig")) if eq_path.is_file() else {}
    equations = raw_eq.get("equations", raw_eq) if isinstance(raw_eq, dict) else {}
    row_tags = raw_eq.get("row_tags", {}) if isinstance(raw_eq, dict) and isinstance(raw_eq.get("row_tags"), dict) else {}
    ours: set[str] = set()
    for key in equations:
        if key in row_tags and isinstance(row_tags[key], list):
            ours.update(str(t) for t in row_tags[key] if str(t).strip())
            continue
        a, _, b = key.partition("-")
        ours.update(str(i) for i in range(int(a), int(b) + 1)) if a.isdigit() and b.isdigit() else ours.add(key)
    with fitz.open(pdf) as doc:
        printed = {str(h["num"]).strip("()") for h in pdf_tag_hits(doc)}
    leftover = has_unconverted_tokens(paper_dir)
    report = {"mode": "tex-tags", "equation_numbers": len(ours), "pdf_numbers": len(printed),
              "only_in_json": sorted(ours - printed), "only_in_pdf": sorted(printed - ours),
              "unconverted_tokens": leftover}
    report["passed"] = not (ours ^ printed) and not leftover
    if not dry_run:
        _write_stamp(paper_dir, {"mode": "tex-tags", "passed": report["passed"], "report": report})
    return report


_PROMPT_DIGEST = sha256_text(SYSTEM_PROMPT)[:12]


def _cache_key(pdf_sha256: str, model: str, it: dict) -> str:
    return sha256_text(f"{_PROMPT_DIGEST}\0{pdf_sha256}\0{model}\0{it['kind']}\0{it['page']}\0{it['latex']}\0{it['context']}")


def _normalize_reuse_cache_models(reuse_cache_models: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in reuse_cache_models or []:
        m = str(raw or "").strip()
        if not m:
            continue
        if platform_config.is_lightweight_model(m):
            raise ValueError(f"audit-math refuses lightweight --reuse-cache-model {m!r}")
        if m not in out:
            out.append(m)
    return out


def _resolve_models(model: str | None, reuse_cache_models: list[str] | None,
                    settings: dict | None) -> tuple[str, list[str], list[str]]:
    """(model that reads, models whose cache may be reused, cache lookup order); lightweight models are refused."""
    resolved = resolve_audit_math_model(model, settings=settings)
    if platform_config.is_lightweight_model(resolved):
        raise ValueError(f"audit-math refuses lightweight model {resolved!r}; configure Sonnet or Opus")
    reuse = _normalize_reuse_cache_models(reuse_cache_models)
    return resolved, reuse, [resolved, *(m for m in reuse if m != resolved)]


def _lookup_cache(cache_store: dict[str, dict], pdf_sha256: str, models: list[str], it: dict) -> tuple[dict, str] | None:
    for m in models:
        cached = cache_store.get(_cache_key(pdf_sha256, m, it))
        if isinstance(cached, dict) and verdict(cached) in ("ok", "source_erratum_suspect"):
            return cached, m
    return None


def _load_cache_store(paper_dir: Path) -> tuple[Path, dict[str, dict]]:
    cache_path = paper_dir / "_scratch/math-audit/cache.json"
    cache_store: dict[str, dict] = {}
    if cache_path.is_file():
        try:
            raw_cache = json.loads(cache_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_cache, dict):
                cache_store = raw_cache
        except ValueError:
            cache_store = {}
    return cache_path, cache_store


def _update_cache_after_run(
    paper_dir: Path,
    pdf_sha256: str,
    model: str,
    items: list[dict],
    replies: dict[str, dict],
    cached_model_by_id: dict[str, str],
    swept_ids: set[str],
    lookup_models: list[str] | None = None,
    cache_store: dict[str, dict] | None = None,
) -> None:
    cache_path, store = _load_cache_store(paper_dir)
    if cache_store is not None:
        store = cache_store
    evict_models = list(dict.fromkeys([model, *(lookup_models or ())]))
    for it in items:
        iid = it["id"]
        prev_m = cached_model_by_id.get(iid)
        r = replies.get(iid)
        if prev_m not in (None, model):
            if iid not in swept_ids:
                continue  # Never re-key untouched reused cache hits from another model.
            if verdict(r) in ("ok", "source_erratum_suspect"):
                store[_cache_key(pdf_sha256, model, it)] = {k: val for k, val in r.items() if k != "id"}
            else:
                for m in list(dict.fromkeys([*evict_models, prev_m])):
                    store.pop(_cache_key(pdf_sha256, m, it), None)
            cached_model_by_id.pop(iid, None)
            continue
        ck = _cache_key(pdf_sha256, model, it)
        if verdict(r) in ("ok", "source_erratum_suspect"):
            store[ck] = {k: val for k, val in r.items() if k != "id"}
        else:
            for m in evict_models:
                store.pop(_cache_key(pdf_sha256, m, it), None)
            cached_model_by_id.pop(iid, None)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(cache_path, json.dumps(store, ensure_ascii=False, indent=2) + "\n")


def _evaluate_replies(
    paper_dir: Path,
    items: list[dict],
    replies: dict[str, dict],
    compiler,
) -> tuple[list[dict], list[dict], list[dict]]:
    erratum, unresolved, proposed = [], [], []
    for it in items:
        r = replies.get(it["id"]) or {}
        v = verdict(replies.get(it["id"]))
        base = {"kind": it["kind"], "ref": it["ref"], "page": it["page"], "old": it["latex"],
                "printed": r.get("printed_latex"), "note": r.get("diff_note")}
        if v == "source_erratum_suspect":
            erratum.append(base)
        elif v == "unreadable":
            unresolved.append({**base, "reason": "unreadable or unanswered"})
        elif v == "mismatch":
            new = str(r.get("fixed_latex") or "").strip().strip("$").strip()
            if it["kind"] == "DROP_CHECK":
                unresolved.append({**base, "reason": "dropped math; restore it by hand"})
            elif it["kind"] == "TEXT_CHECK":
                unresolved.append({**base, "reason": "math kept as plain text; transcribe as LaTeX"})
            elif not new or new == it["latex"]:
                unresolved.append({**base, "reason": "no replacement offered"})
            elif hit := unsafe_tex(new):
                unresolved.append({**base, "reason": f"unsafe TeX primitive {hit!r}"})
            else:
                proposed.append({**it, "new": new, "note": str(r.get("diff_note") or "")})

    macro_file = paper_dir / "rebuild/macros.tex"
    macros = macro_file.read_text(encoding="utf-8-sig") if macro_file.is_file() else ""
    if macros and unsafe_tex(macros):
        raise RuntimeError("rebuild/macros.tex contains unsafe TeX primitives")
    broken = compiler({str(i): f["new"] for i, f in enumerate(proposed)}, macros) if proposed else set()
    unresolved += [{"kind": f["kind"], "ref": f["ref"], "page": f["page"], "old": f["latex"], "new": f["new"],
                    "reason": "replacement does not compile"} for i, f in enumerate(proposed) if str(i) in broken]
    proposed = [f for i, f in enumerate(proposed) if str(i) not in broken]
    return erratum, unresolved, proposed


def _confirm_proposed(
    proposed: list[dict],
    again: list[dict],
    second: dict[str, dict],
    erratum: list[dict],
    unresolved: list[dict],
) -> list[dict]:
    confirmed_ids: set[str] = set()
    for a in again:
        r2 = second.get(a["id"])
        v2 = verdict(r2)
        if v2 in ("ok", "source_erratum_suspect"):
            confirmed_ids.add(a["from"])
            if v2 == "source_erratum_suspect":
                erratum.append({
                    "kind": a["kind"], "ref": a["ref"], "page": a["page"], "old": a["latex"],
                    "printed": (r2 or {}).get("printed_latex"), "note": (r2 or {}).get("diff_note"),
                })
    for f in proposed:
        if f["id"] not in confirmed_ids:
            a = next(a for a in again if a["from"] == f["id"])
            unresolved.append({"kind": f["kind"], "ref": f["ref"], "page": f["page"], "old": f["latex"],
                               "new": f["new"], "note": f["note"], "reason": "second reading disagrees",
                               "second_note": (second.get(a["id"]) or {}).get("diff_note")})
    return [f for f in proposed if f["id"] in confirmed_ids]


def _split_cached(items: list[dict], cache_store: dict, pdf_sha256: str, lookup_models: list[str],
                  use_cache: bool) -> tuple[dict[str, dict], dict[str, str], list[dict]]:
    """Number the items m001.. and return (cached replies, model that produced each, items still to read)."""
    replies: dict[str, dict] = {}
    model_by_id: dict[str, str] = {}
    pending: list[dict] = []
    for n, it in enumerate(items, 1):
        it["id"] = f"m{n:03d}"
        hit = _lookup_cache(cache_store, pdf_sha256, lookup_models, it) if use_cache else None
        if hit is None:
            pending.append(it)
        else:
            replies[it["id"]] = {**hit[0], "id": it["id"]}
            model_by_id[it["id"]] = hit[1]
    return replies, model_by_id, pending


def _with_canary_batch(items: list[dict], pending: list[dict]) -> tuple[list[dict], list[list[dict]]]:
    """Canaries are read in their own batch (mixed with a few real items) so they never share a call
    with the originals they were copied from."""
    canaries = make_canaries(items)
    refs = {c["ref"] for c in canaries}
    pages = {c["page"] for c in canaries}
    fillers = [{k: v for k, v in it.items() if k != "id"} for it in items
               if it["page"] in pages and it["ref"] not in refs][:5]
    canary_batch = sorted(canaries + fillers, key=lambda it: (it["page"], it["ref"]))
    return canaries, make_batches(pending) + ([canary_batch] if canary_batch else [])


def _score_canaries(items: list[dict], canaries: list[dict], replies: dict[str, dict]) -> tuple[list, float | None, bool]:
    """(detail, recall, trusted). Without canaries a paper that has formulas is not trusted."""
    detail = [{"mutation": c["mutation"], "page": c["page"], "original": c["original"], "planted": c["latex"],
               "detected": verdict(replies.get(c["id"])) == "mismatch",
               "note": (replies.get(c["id"]) or {}).get("diff_note", "")} for c in canaries]
    recall = (sum(d["detected"] for d in detail) / len(detail)) if detail else None
    has_formulas = any(it["kind"] in ("EQ", "IM") for it in items)
    return detail, recall, (not has_formulas) or (recall is not None and recall >= MIN_CANARY_RECALL)


def _symbol_suspects(items: list[dict], replies: dict[str, dict]) -> tuple[set[str], list[dict]]:
    """A glyph misread once by the transcriber tends to recur, and the reader tends to wave the
    repeats through: re-read every other use of a replaced symbol with that fact as a hint."""
    swaps: set[str] = set()
    for it in items:
        r = replies.get(it["id"]) or {}
        if verdict(r or None) == "mismatch" and r.get("fixed_latex"):
            swaps |= symbol_swaps(it["latex"], str(r["fixed_latex"]))
    suspects = []
    for it in items:
        shared = swaps & set(_TOKEN.findall(it["latex"]))
        if it["kind"] in ("EQ", "IM") and verdict(replies.get(it["id"])) == "ok" and shared:
            hint = f"elsewhere in this paper {', '.join(sorted(shared))} was a wrong symbol; compare that glyph shape"
            suspects.append({**it, "flags": [*it["flags"], hint]})
    return swaps, suspects


def _merge_reread(replies: dict[str, dict], ids, reread: dict[str, dict]) -> None:
    """An item that was sent back but not answered becomes unresolved instead of keeping its earlier `ok`."""
    for iid in ids:
        if iid in reread:
            replies[iid] = reread[iid]
        else:
            replies.pop(iid, None)


def _second_reading(proposed: list[dict]) -> list[dict]:
    """Items for a second, independent reading of every replacement before it is written."""
    return [{**{k: v for k, v in f.items() if k not in ("id", "new", "note", "latex")},
             "latex": f["new"], "from": f["id"]} for f in proposed]


def _report_head(model: str, data: dict) -> dict:
    items = data["items"]
    return {"mode": "vision", "model": model, "items": len(items),
            "item_kinds": dict(Counter(it["kind"] for it in items)), "pages": sorted({it["page"] for it in items}),
            "census_flagged": data["census_flagged"], "unlocated": data["unlocated"]}


def _finish_audit(paper_dir: Path, data: dict, items: list[dict], *, model: str, trusted: bool, recall: float | None,
                  stamp_recall: float | None, detail: list[dict], confirmed: list[dict], unresolved: list[dict],
                  erratum: list[dict], swaps, suspect_refs: list[str], cached_hits: int,
                  cached_model_by_id: dict[str, str], started: float, calls: list[dict], call_errors: list,
                  external_pack: bool = False) -> dict:
    """Write confirmed fixes, the stamp and the report. The only place that decides whether an audit passed."""
    applied: list[dict] = []
    if trusted and confirmed:
        applied, failed = apply_fixes(paper_dir, data, confirmed, items)
        unresolved = unresolved + failed
    elif confirmed:
        unresolved = unresolved + [
            {"kind": f["kind"], "ref": f["ref"], "page": f["page"], "old": f["latex"], "new": f["new"],
             "reason": "not written: canary recall too low"} for f in confirmed]
    passed = trusted and not unresolved and not data["unlocated"]
    external = {"external_pack": True} if external_pack else {}
    costs = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
    report = {**_report_head(model, {**data, "items": items}), **external, "passed": passed,
              "seconds": round(time.time() - started, 1), "calls": len(calls), "cached_hits": cached_hits,
              "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
              "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
              "cost_usd": round(sum(costs), 4) if costs else None,
              "math_canary_recall": round(recall, 3) if recall is not None else None, "canaries": detail,
              "symbol_sweep": {"symbols": sorted(swaps), "reread": suspect_refs}, "applied": applied,
              "unresolved": unresolved, "source_erratum_suspects": erratum, "call_errors": call_errors}
    stamp = {"mode": "vision", "model": model, **external, "passed": passed,
             "math_canary_recall": recall if recall is not None else stamp_recall,
             "applied": len(applied), "unresolved": len(unresolved), "unlocated": data["unlocated"]}
    reused = sorted({m for m in cached_model_by_id.values() if m != model})
    if reused:
        stamp["cache_models"] = [model, *reused]
    _write_stamp(paper_dir, stamp)
    out = paper_dir / "_scratch/math-audit/report.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    report["report_file"] = str(out)
    return report


def audit_math(paper_dir: Path, model: str | None = None, vision=None, dry_run: bool = False,
               workers: int = 3, compiler=None, use_cache: bool = True, *, effort: str | None = None,
               settings: dict | None = None, reuse_cache_models: list[str] | None = None) -> dict:
    """Audit with the first usable candidate. A model is replaced only before its first successful call, so one
    model reads the whole paper together with its canaries."""
    paper_dir = Path(paper_dir).resolve()
    if is_tex_source(paper_dir):
        return verify_tex_tags(paper_dir, dry_run)
    attempts = resolve_audit_math_candidates(model, effort, settings=settings)
    for cand, following in zip(attempts, [*attempts[1:], None]):
        try:
            return _audit_math_with(paper_dir, cand["model"], vision, dry_run, workers, compiler, use_cache,
                                    effort=cand["effort"], has_fallback=following is not None, settings=settings,
                                    reuse_cache_models=reuse_cache_models)
        except ModelUnavailable as exc:
            report_fallback("audit-math", cand, exc, following)
    raise AssertionError("the last candidate never raises ModelUnavailable")


def _audit_math_with(paper_dir: Path, model: str, vision, dry_run: bool, workers: int, compiler, use_cache: bool, *,
                     effort: str | None, has_fallback: bool, settings: dict | None,
                     reuse_cache_models: list[str] | None) -> dict:
    t0 = time.time()
    model, _, lookup_models = _resolve_models(model, reuse_cache_models, settings)
    pdf = find_source_pdf(paper_dir)
    if pdf is None:
        raise RuntimeError("SOURCE.txt does not point to a readable local PDF")
    compiler = compiler or compile_check
    with fitz.open(pdf) as doc:
        data = collect_items(paper_dir, doc)
        items = data["items"]
        if dry_run:
            return {**_report_head(model, data), "passed": False, "dry_run": True}
        if vision is None:
            vision = call_claude_vision
        pdf_sha256 = sha256_file(pdf)
        _, cache_store = _load_cache_store(paper_dir)

        reader = Reader(doc, model, vision, workers, effort=effort, has_fallback=has_fallback)
        replies, cached_model_by_id, pending_items = _split_cached(
            items, cache_store, pdf_sha256, lookup_models, use_cache)
        cached_hits = len(replies)
        reader.n = len(items)

        all_cached = bool(items) and not pending_items
        stamp_recall = None
        if all_cached:
            prev_stamp_path = paper_dir / "meta/math_audit.json"
            if prev_stamp_path.is_file():
                try:
                    prev_s = json.loads(prev_stamp_path.read_text(encoding="utf-8-sig"))
                    if (isinstance(prev_s, dict) and prev_s.get("passed") is True
                            and prev_s.get("model") in lookup_models
                            and isinstance(prev_s.get("math_canary_recall"), (int, float))):
                        stamp_recall = float(prev_s["math_canary_recall"])
                except ValueError:
                    pass
            detail, recall, trusted = [], None, True
        else:
            canaries, batches = _with_canary_batch(items, pending_items)
            if batches:
                replies.update(reader.read(batches))
            detail, recall, trusted = _score_canaries(items, canaries, replies)

        swaps, suspects = _symbol_suspects(items, replies)
        swept_ids = {it["id"] for it in suspects}
        if suspects:
            _merge_reread(replies, swept_ids, reader.read(make_batches(suspects)))

        if trusted and items:
            _update_cache_after_run(
                paper_dir, pdf_sha256, model, items, replies, cached_model_by_id, swept_ids,
                lookup_models=lookup_models, cache_store=cache_store,
            )

        erratum, unresolved, proposed = _evaluate_replies(paper_dir, items, replies, compiler)

        again = _second_reading(proposed)
        second = reader.read(make_batches(again)) if again else {}
        confirmed = _confirm_proposed(proposed, again, second, erratum, unresolved)

    return _finish_audit(
        paper_dir, data, items, model=model, trusted=trusted, recall=recall, stamp_recall=stamp_recall, detail=detail,
        confirmed=confirmed, unresolved=unresolved, erratum=erratum, swaps=swaps,
        suspect_refs=[f"{x['kind']}:{x['ref']}" for x in suspects], cached_hits=cached_hits,
        cached_model_by_id=cached_model_by_id, started=t0, calls=reader.calls, call_errors=reader.errors,
    )


# ---------------------------------------------------------------- external delegated Vision pack

_PACK_ID_RE = re.compile(r'"pack_id"\s*:\s*"([^"]+)"')
_PACK_BATCH_RE = re.compile(r'"batch"\s*:\s*(\d+)')
_PACK_RESULTS_RE = re.compile(r'"results"\s*:\s*\[')


def _parse_pack_reply(text: str) -> tuple[str | None, int | None, list[dict]]:
    """Parse `{"pack_id":"...","batch":N,"results":[...]}` tolerating bare LaTeX backslashes in results."""
    m_pid = _PACK_ID_RE.search(text)
    pack_id = m_pid.group(1).strip() if m_pid else None
    m_batch = _PACK_BATCH_RE.search(text)
    batch_idx = int(m_batch.group(1)) if m_batch else None
    m_res = _PACK_RESULTS_RE.search(text)
    if m_res:
        slice_text = text[m_res.end() - 1:]
        end = slice_text.rfind("]")
        if end != -1:
            return pack_id, batch_idx, parse_reply(slice_text[:end + 1])
    return pack_id, batch_idx, parse_reply(text)


def _write_pack_batches(
    paper_dir: Path,
    doc,
    batches: list[list[dict]],
    *,
    pack_id: str,
    round_name: str,
) -> tuple[Path, list[dict]]:
    pack_dir = paper_dir / "_scratch/math-audit/pack"
    tiles_dir = pack_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    for old_b in pack_dir.glob("batch_*.json"):
        old_b.unlink()
    for old_r in pack_dir.glob("reply_*.json"):
        old_r.unlink()

    rendered: dict[int, list[dict]] = {}
    batch_meta: list[dict] = []
    pack_prompt = SYSTEM_PROMPT.replace(
        "Answer with ONLY a JSON array, one object per item, keys in exactly this order:\n",
        f'Answer with ONLY this JSON object: {{"pack_id":"{pack_id}","batch":<batch_number>,"results":[...]}} '
        "where each element of results has keys in exactly this order:\n",
    )
    for idx, batch in enumerate(batches, 1):
        pages = sorted({p for it in batch for p in [it["page"], *it.get("near", [])]})
        tile_refs: list[dict] = []
        for page in pages:
            if page not in rendered:
                rendered[page] = []
                for t_idx, (label, png) in enumerate(page_tiles(doc[page - 1]), 1):
                    tpath = tiles_dir / f"p{page:03d}_t{t_idx}.png"
                    tpath.write_bytes(png)
                    rendered[page].append({"page": page, "label": f"[PDF page {page}, {label}]", "path": str(tpath)})
            tile_refs.extend(rendered[page])
        listing = [{
            "id": it["id"],
            "kind": it["kind"],
            "page": it["page"],
            "current_latex": it["latex"],
            "surrounding_en_context": it["context"],
            "risk_flags": it["flags"],
        } for it in batch]
        bpath = pack_dir / f"batch_{idx:02d}.json"
        bpayload = {
            "pack_id": pack_id,
            "round": round_name,
            "batch": idx,
            "pages": pages,
            "tiles": tile_refs,
            "system_prompt": pack_prompt,
            "items": listing,
        }
        atomic_write_text(bpath, json.dumps(bpayload, ensure_ascii=False, indent=2) + "\n")
        batch_meta.append({
            "index": idx,
            "file": str(bpath),
            "pages": pages,
            "item_ids": [it["id"] for it in batch],
        })
    return pack_dir, batch_meta


def emit_math_pack(
    paper_dir: Path,
    *,
    model: str | None = None,
    use_cache: bool = True,
    settings: dict | None = None,
    reuse_cache_models: list[str] | None = None,
) -> dict:
    """Emit rendered 220dpi tile images + batch prompts (`_scratch/math-audit/pack/batch_*.json`)
    for external delegated vision proofreading, keeping canary ground truth in `pack_state.json`."""
    paper_dir = Path(paper_dir).resolve()
    if is_tex_source(paper_dir):
        raise ValueError("--emit-pack only applies to PDF-derived papers")
    eff_model, reuse_models, lookup_models = _resolve_models(model, reuse_cache_models, settings)
    pdf = find_source_pdf(paper_dir)
    if pdf is None:
        raise RuntimeError("SOURCE.txt does not point to a readable local PDF")

    with fitz.open(pdf) as doc:
        data = collect_items(paper_dir, doc)
        items = data["items"]
        pdf_sha256 = sha256_file(pdf)
        _, cache_store = _load_cache_store(paper_dir)

        cached_replies, cached_model_by_id, pending_items = _split_cached(
            items, cache_store, pdf_sha256, lookup_models, use_cache)
        n = len(items)

        all_cached = bool(items) and not pending_items
        if all_cached or not items:
            res = audit_math(paper_dir, model=eff_model, use_cache=use_cache, settings=settings,
                             reuse_cache_models=reuse_models)
            return {"pack_emitted": False, "all_cached": all_cached, "report": res}

        canaries, batches = _with_canary_batch(items, pending_items)
        for b in batches:
            for it in b:
                if "id" not in it:
                    n += 1
                    it["id"] = f"m{n:03d}"

        pack_id = secrets.token_hex(6)
        pack_dir, batch_meta = _write_pack_batches(paper_dir, doc, batches, pack_id=pack_id, round_name="initial")

    state_path = paper_dir / "_scratch/math-audit/pack_state.json"
    state = {
        "version": 1,
        "pack_id": pack_id,
        "round": "initial",
        "model": eff_model,
        "reuse_cache_models": reuse_models,
        "pdf_sha256": pdf_sha256,
        "hashes": math_audit_hashes(paper_dir),
        "next_id": n,
        "items": items,
        "canaries": canaries,
        "batches": batch_meta,
        "replies": cached_replies,
        "cached_model_by_id": cached_model_by_id,
        "cached_hits": len(cached_replies),
        "retried_neighbors": False,
        "swaps": [],
        "suspect_refs": [],
        "proposed": [],
        "again": [],
    }
    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return {
        "pack_emitted": True,
        "round": "initial",
        "pack_id": pack_id,
        "model": eff_model,
        "pack_dir": str(pack_dir),
        "pack_state": str(state_path),
        "batches": [b["file"] for b in batch_meta],
        "pending_items": len(pending_items),
        "cached_hits": len(cached_replies),
        "canaries": len(canaries),
    }


def apply_math_pack(
    paper_dir: Path,
    replies_dir: Path,
    *,
    model: str | None = None,
    compiler=None,
    settings: dict | None = None,
) -> dict:
    """Ingest delegated vision replies (`reply_01.json`..), run canary/sweep/confirm gates, and stamp on pass."""
    t0 = time.time()
    paper_dir = Path(paper_dir).resolve()
    state_path = paper_dir / "_scratch/math-audit/pack_state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"pack_state.json not found in {state_path.parent}; run 'audit-math --emit-pack' first")
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))

    eff_model, _, lookup_models = _resolve_models(
        model or state.get("model"), state.get("reuse_cache_models"), settings)
    if state.get("model") and eff_model != state["model"]:
        raise ValueError(f"--model {eff_model!r} does not match pack_state.json model {state['model']!r}")

    if state.get("hashes") != math_audit_hashes(paper_dir):
        raise RuntimeError("paper math inputs changed since --emit-pack; re-run 'audit-math --emit-pack'")
    pdf = find_source_pdf(paper_dir)
    if pdf is None or sha256_file(pdf) != state.get("pdf_sha256"):
        raise RuntimeError("SOURCE.txt PDF changed since --emit-pack; re-run 'audit-math --emit-pack'")

    rtarget = Path(replies_dir).expanduser().resolve()
    batches_meta: list[dict] = state.get("batches") or []
    expected_pack_id = state.get("pack_id")
    round_replies: dict[str, dict] = {}
    for bm in batches_meta:
        idx = int(bm["index"])
        if rtarget.is_dir():
            rfile = rtarget / f"reply_{idx:02d}.json"
        elif rtarget.is_file() and len(batches_meta) == 1:
            rfile = rtarget
        else:
            raise FileNotFoundError(
                f"expected a directory with reply_01.json..reply_{len(batches_meta):02d}.json: {rtarget}"
            )
        if not rfile.is_file():
            raise FileNotFoundError(f"missing math-audit batch reply file: {rfile}")
        raw = rfile.read_text(encoding="utf-8-sig")
        r_pid, r_batch, parsed = _parse_pack_reply(raw)
        if expected_pack_id and r_pid != expected_pack_id:
            raise RuntimeError(f"reply {rfile.name} pack_id {r_pid!r} does not match pack_state.json ({expected_pack_id!r})")
        if r_batch != idx:
            raise RuntimeError(f"reply {rfile.name} batch {r_batch!r} does not match expected batch {idx}")
        allowed_ids = set(bm.get("item_ids") or [])
        for r in parsed:
            rid = str(r["id"])
            if rid not in allowed_ids:
                raise RuntimeError(
                    f"reply {rfile.name} contains unexpected id {rid!r} outside batch {idx} item_ids"
                )
            round_replies[rid] = r

    compiler = compiler or compile_check
    round_name = state.get("round", "initial")
    items: list[dict] = state["items"]
    canaries: list[dict] = state.get("canaries") or []
    replies: dict[str, dict] = dict(state.get("replies") or {})
    n = int(state.get("next_id") or len(items))

    with fitz.open(pdf) as doc:
        data = collect_items(paper_dir, doc)
        if round_name in ("initial", "retry_neighbors"):
            replies.update(round_replies)
            if round_name == "initial" and not state.get("retried_neighbors"):
                # Mirror Reader.read(): retry unreadable items once with neighbouring pages while
                # preserving original batch boundaries so canaries never share a batch with their sources.
                next_groups: list[list[dict]] = []
                by_id = {it["id"]: it for it in items}
                canary_by_id = {c["id"]: c for c in canaries}
                for bm in batches_meta:
                    grp: list[dict] = []
                    for item_id in bm["item_ids"]:
                        if verdict(replies.get(item_id)) == "unreadable":
                            src = by_id.get(item_id) or canary_by_id.get(item_id)
                            if src is not None:
                                copy_it = dict(src)
                                cand_near = [copy_it["page"] - 1, copy_it["page"] + 1, *copy_it.get("near_hint", [])]
                                copy_it["near"] = sorted({p for p in cand_near if 1 <= p <= len(doc) and p != copy_it["page"]})
                                grp.append(copy_it)
                    if grp:
                        next_groups.append(grp)
                if next_groups:
                    next_pid = secrets.token_hex(6)
                    pack_dir, next_batches = _write_pack_batches(
                        paper_dir, doc, next_groups, pack_id=next_pid, round_name="retry_neighbors"
                    )
                    state.update(pack_id=next_pid, round="retry_neighbors", batches=next_batches,
                                 replies=replies, retried_neighbors=True)
                    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                    _write_pending_stamp(paper_dir, eff_model, state["round"])
                    return {
                        "passed": False,
                        "needs_next_round": True,
                        "round": "retry_neighbors",
                        "pack_id": next_pid,
                        "pack_dir": str(pack_dir),
                        "batches": [b["file"] for b in next_batches],
                        "items": sum(len(g) for g in next_groups),
                    }

            # Score canaries before any symbol sweep or confirm round.
            _, _, trusted = _score_canaries(items, canaries, replies)
            swaps, suspects = _symbol_suspects(items, replies)
            if trusted and suspects:
                next_pid = secrets.token_hex(6)
                pack_dir, next_batches = _write_pack_batches(
                    paper_dir, doc, make_batches(suspects), pack_id=next_pid, round_name="symbol_sweep"
                )
                state.update(
                    pack_id=next_pid, round="symbol_sweep", batches=next_batches, replies=replies,
                    swaps=sorted(swaps), suspect_refs=[f"{s['kind']}:{s['ref']}" for s in suspects],
                    swept_ids=[s["id"] for s in suspects],
                )
                atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                _write_pending_stamp(paper_dir, eff_model, state["round"])
                return {
                    "passed": False,
                    "needs_next_round": True,
                    "round": "symbol_sweep",
                    "pack_id": next_pid,
                    "pack_dir": str(pack_dir),
                    "batches": [b["file"] for b in next_batches],
                    "items": len(suspects),
                }
            state["swaps"] = sorted(swaps)
            state["suspect_refs"] = [f"{s['kind']}:{s['ref']}" for s in suspects]

        elif round_name == "symbol_sweep":
            swept_list = list(state.get("swept_ids") or [])
            sent = [iid for bm in batches_meta for iid in bm.get("item_ids") or []]
            _merge_reread(replies, sent, round_replies)
            swept_list = list(dict.fromkeys([*swept_list, *sent]))
            state["swept_ids"] = swept_list

        elif round_name != "confirm":
            raise RuntimeError(f"unknown pack round in pack_state.json: {round_name!r}")

        detail, recall, trusted = _score_canaries(items, canaries, replies)

        if round_name != "confirm":
            erratum, unresolved, proposed = _evaluate_replies(paper_dir, items, replies, compiler)
            if trusted and proposed:
                again = _second_reading(proposed)
                for a in again:
                    n += 1
                    a["id"] = f"m{n:03d}"
                next_pid = secrets.token_hex(6)
                pack_dir, next_batches = _write_pack_batches(
                    paper_dir, doc, make_batches(again), pack_id=next_pid, round_name="confirm"
                )
                state.update(
                    pack_id=next_pid, round="confirm", batches=next_batches, replies=replies,
                    next_id=n, proposed=proposed, again=again,
                )
                atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
                _write_pending_stamp(paper_dir, eff_model, state["round"])
                return {
                    "passed": False,
                    "needs_next_round": True,
                    "round": "confirm",
                    "pack_id": next_pid,
                    "pack_dir": str(pack_dir),
                    "batches": [b["file"] for b in next_batches],
                    "items": len(again),
                }
            confirmed = proposed  # empty here unless the canaries failed, and then nothing is written
        else:
            erratum, unresolved, _ = _evaluate_replies(paper_dir, items, replies, compiler)
            proposed = state.get("proposed") or []
            again = state.get("again") or []
            confirmed = _confirm_proposed(proposed, again, round_replies, erratum, unresolved)

    cached_model_by_id: dict[str, str] = state.get("cached_model_by_id") or {}
    swept_ids = set(state.get("swept_ids") or [])
    if trusted and items:
        _update_cache_after_run(
            paper_dir, state["pdf_sha256"], eff_model, items, replies, cached_model_by_id, swept_ids,
            lookup_models=lookup_models,
        )

    report = _finish_audit(
        paper_dir, data, items, model=eff_model, trusted=trusted, recall=recall, stamp_recall=None, detail=detail,
        confirmed=confirmed, unresolved=unresolved, erratum=erratum, swaps=state.get("swaps") or [],
        suspect_refs=state.get("suspect_refs") or [], cached_hits=int(state.get("cached_hits") or 0),
        cached_model_by_id=cached_model_by_id, started=t0, calls=[], call_errors=[], external_pack=True,
    )
    # The report just written reveals the canaries, so the same pack must never be answered again.
    state_path.unlink(missing_ok=True)
    for p in (paper_dir / "_scratch/math-audit/pack").glob("batch_*.json"):
        p.unlink()
    return report


# ---------------------------------------------------------------- draft auto-fill (1-pass Vision)

AUTO_FILL_SYSTEM_PROMPT = r"""You transcribe mathematical expressions from images of a printed academic PDF page.
The images are overlapping tiles of the listed PDF page, each preceded by a label.
For every item, locate the target on the page using `context` (>>>...<<< marks the spot; for kind "equation",
find the display equation numbered with its equation number) and `raw_hint` as a rough hint only.
Read the printed glyphs directly from the IMAGE.

Rules:
- action "math": return LaTeX in `latex` WITHOUT outer $ delimiters and WITHOUT \tag{...} or equation numbers.
  Keep short English condition words inside math as English (e.g. \text{if }, \text{otherwise}, \text{for all }).
  Use \mathrm{...} for clearly upright multi-letter subscript/superscript labels and upright transpose T.
- action "text" (inline candidates only): ordinary prose words or plain numbers, not mathematics.
- action "drop" (inline candidates only): running head, line number, or extraction debris to drop from prose.
- action "unreadable": cannot read reliably from the image.

Answer with ONLY a JSON array, one object per item:
[{"id": "...", "action": "math" | "text" | "drop" | "unreadable", "latex": "..."}]
Escape every backslash for JSON."""


def _is_unresolved_draft_val(val) -> bool:
    return val is None or (isinstance(val, str) and not val.strip())


def _clean_autofill_latex(raw: str) -> str:
    tex = raw.strip().strip("$").strip()
    tex = re.sub(r"\s*\\tag\*?\{[^{}]*\}\s*", " ", tex).strip()
    return tex.strip("$").strip()


def auto_fill_draft(
    draft_dir: Path,
    *,
    model: str | None = None,
    effort: str | None = None,
    workers: int = 3,
    vision=None,
    settings: dict | None = None,
) -> dict:
    """One-pass Vision auto-drafting of unresolved math-map candidates and numbered equations."""
    attempts = resolve_auto_fill_candidates(model, effort, settings=settings)
    draft_dir = Path(draft_dir).resolve()
    validate_draft_dir(draft_dir)
    summary_path = draft_dir / "summary.v2.json"
    if not summary_path.is_file():
        raise FileNotFoundError(f"draft is missing summary.v2.json: {draft_dir}")
    summary = json.loads(summary_path.read_text(encoding="utf-8-sig"))
    pdf_raw = summary.get("source_pdf") or summary.get("pdf") or ""
    if not pdf_raw:
        raise FileNotFoundError(f"summary.v2.json does not specify source_pdf/pdf: {summary_path}")
    pdf_path = Path(str(pdf_raw)).expanduser()
    if not pdf_path.is_absolute() and not pdf_path.is_file():
        pdf_path = draft_dir / pdf_path
    if not pdf_path.is_file():
        raise FileNotFoundError(f"Source PDF not found: {pdf_path}")

    blocks = json.loads((draft_dir / "blocks.json").read_text(encoding="utf-8-sig"))
    candidates = json.loads((draft_dir / "math-candidates.v2.json").read_text(encoding="utf-8-sig"))

    map_file = draft_dir / "math-map.json"
    map_tpl = draft_dir / "math-map.template.json"
    if map_file.is_file():
        math_map = json.loads(map_file.read_text(encoding="utf-8-sig"))
    elif map_tpl.is_file():
        math_map = json.loads(map_tpl.read_text(encoding="utf-8-sig"))
    else:
        math_map = {
            cid: {"latex": cand.get("auto_latex"), "raw": cand.get("raw", ""), "auto": bool(cand.get("auto_latex"))}
            for cid, cand in candidates.items()
        }

    eq_file = draft_dir / "equations.json"
    eq_tpl = draft_dir / "equations.template.json"
    if eq_file.is_file():
        raw_eq = json.loads(eq_file.read_text(encoding="utf-8-sig"))
        eq_map = dict(raw_eq.get("equations", raw_eq)) if isinstance(raw_eq, dict) else {}
    elif eq_tpl.is_file():
        raw_eq = json.loads(eq_tpl.read_text(encoding="utf-8-sig"))
        eq_map = dict(raw_eq.get("equations", raw_eq)) if isinstance(raw_eq, dict) else {}
    else:
        eq_map = {
            blk["eq_number"]: None
            for blk in blocks
            if blk.get("kind") == "display" and blk.get("eq_number")
        }

    block_by_id = {b["id"]: b for b in blocks}
    eq_block_idx: dict[str, int] = {}
    for bi, blk in enumerate(blocks):
        if blk.get("eq_number") is not None:
            eq_key = str(blk["eq_number"])
            if eq_key not in eq_block_idx or blk.get("kind") == "display":
                eq_block_idx[eq_key] = bi

    work_items: list[dict] = []
    for cid, cand in candidates.items():
        entry = math_map.get(cid)
        val = entry.get("latex") if isinstance(entry, dict) else entry
        if not _is_unresolved_draft_val(val):
            continue
        occs = cand.get("occurrences") or []
        if not occs:
            continue
        occ = occs[0]
        token = f"⟦MC:{cid}⟧"
        text = block_by_id.get(occ.get("block"), {}).get("text", "")
        at = text.find(token)
        if at >= 0:
            ctx = f"{text[max(0, at - 80):at]}>>>{token}<<<{text[at + len(token):at + len(token) + 80]}"
        else:
            ctx = text[:160]
        work_items.append({
            "id": f"MC:{cid}",
            "kind": "display" if cand.get("is_display") else "inline",
            "cid": cid,
            "page": occ["page"],
            "raw": cand.get("raw", ""),
            "is_display": bool(cand.get("is_display")),
            "context": ctx,
        })

    calls: list[dict] = []
    call_errors: list[str] = []
    filled_inline = 0
    filled_equations = 0

    with fitz.open(pdf_path) as doc:
        tag_pages: dict[str, list[int]] | None = None
        for eq_num, eq_val in eq_map.items():
            if not _is_unresolved_draft_val(eq_val):
                continue
            eq_key = str(eq_num)
            bi = eq_block_idx.get(eq_key)
            if bi is not None:
                blk = blocks[bi]
                page = blk.get("page")
                prev_txt = blocks[bi - 1].get("text", "")[-120:] if bi > 0 else ""
                next_txt = blocks[bi + 1].get("text", "")[:120] if bi + 1 < len(blocks) else ""
                ctx = f"{prev_txt} >>> ({eq_key}) {blk.get('text', '')} <<< {next_txt}".strip()
                raw_hint = blk.get("text", "")
            else:
                if tag_pages is None:
                    tag_pages = build_pdf_tag_pages(doc)
                page, _, _ = pick_equation_pages(tag_pages, eq_key, occ_page=None)
                ctx = f"display equation numbered ({eq_key})"
                raw_hint = ""
            if page is None or not (1 <= int(page) <= len(doc)):
                continue
            work_items.append({
                "id": f"EQ:{eq_key}",
                "kind": "equation",
                "eq_num": eq_num,
                "page": int(page),
                "raw": raw_hint,
                "is_display": True,
                "context": ctx,
            })

        if work_items:
            vision = vision or call_claude_vision
            batches = make_batches(work_items)
            tiles = {p: page_tiles(doc[p - 1]) for p in sorted({it["page"] for it in work_items})}

            def _run_batch(batch: list[dict], cand: dict) -> tuple[list[dict], dict | None, Exception | None]:
                content: list[dict] = []
                for page in sorted({it["page"] for it in batch}):
                    for label, png in tiles[page]:
                        content.append({"type": "text", "text": f"[PDF page {page}, {label}]"})
                        content.append({"type": "image", "source": {
                            "type": "base64", "media_type": "image/png",
                            "data": base64.b64encode(png).decode()}})
                listing = [{
                    "id": it["id"],
                    "kind": it["kind"],
                    "page": it["page"],
                    "is_display": it["is_display"],
                    "raw_hint": it["raw"],
                    "context": it["context"],
                } for it in batch]
                content.append({"type": "text", "text": "Items:\n" + json.dumps(listing, ensure_ascii=False, indent=1)})
                try:
                    text, usage = vision(cand["model"], AUTO_FILL_SYSTEM_PROMPT, content,
                                         **({"effort": cand["effort"]} if cand["effort"] else {}))
                    return parse_reply(text), usage if isinstance(usage, dict) else None, None
                except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    return [], None, exc

            done: list[tuple] = []
            for cand, following in zip(attempts, attempts[1:]):  # the first batch decides whether a model is usable
                first = _run_batch(batches[0], cand)
                if first[2] is None or not is_quota_or_auth_error(first[2]):
                    done.append(first)
                    break
                report_fallback("auto-fill", cand, first[2], following)
            else:
                cand = attempts[-1]
            with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
                done += ex.map(lambda b: _run_batch(b, cand), batches[len(done):])

            replies: dict[str, dict] = {}
            for out, usage, exc in done:
                if usage is not None:
                    calls.append(usage)
                if exc is not None:
                    call_errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
                replies.update({str(r["id"]): r for r in out})

            for it in work_items:
                r = replies.get(it["id"])
                if not r:
                    continue
                action = str(r.get("action") or "").strip().lower()
                if it["kind"] == "equation":
                    if action == "math":
                        tex = _clean_autofill_latex(str(r.get("latex") or ""))
                        if tex and not unsafe_tex(tex):
                            eq_map[it["eq_num"]] = tex
                            filled_equations += 1
                    continue
                cid = it["cid"]
                new_val = None
                if action == "math":
                    tex = _clean_autofill_latex(str(r.get("latex") or ""))
                    if tex and not unsafe_tex(tex):
                        new_val = tex
                elif action == "text":
                    new_val = False
                elif action == "drop":
                    new_val = "drop"
                if new_val is not None:
                    if isinstance(math_map.get(cid), dict):
                        math_map[cid] = {**math_map[cid], "latex": new_val, "auto": False}
                    elif cid in math_map:
                        math_map[cid] = new_val
                    else:
                        math_map[cid] = {"latex": new_val, "raw": candidates[cid].get("raw", ""), "auto": False}
                    filled_inline += 1

    atomic_write_text(map_file, json.dumps(math_map, ensure_ascii=False, indent=2) + "\n")
    atomic_write_text(eq_file, json.dumps({"equations": eq_map}, ensure_ascii=False, indent=2) + "\n")

    remaining_inline = sum(
        _is_unresolved_draft_val(
            math_map[cid].get("latex") if isinstance(math_map.get(cid), dict) else math_map.get(cid)
        )
        for cid in candidates
    )
    remaining_equations = sum(_is_unresolved_draft_val(v) for v in eq_map.values())
    costs = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
    out_summary = {
        "filled_inline": filled_inline,
        "remaining_inline": remaining_inline,
        "filled_equations": filled_equations,
        "remaining_equations": remaining_equations,
        "calls": len(calls),
        "input_tokens": sum(c.get("input_tokens", 0) for c in calls),
        "output_tokens": sum(c.get("output_tokens", 0) for c in calls),
        "cost_usd": round(sum(costs), 4) if costs else None,
    }
    if call_errors:
        out_summary["call_errors"] = call_errors
    return out_summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paper_dir", type=Path)
    ap.add_argument(
        "--model",
        default=None,
        help="Vision model (default: settings.models.audit_math, else claude-sonnet-5-6 with <=1 vendor / claude-opus-5-6 with >=2)",
    )
    ap.add_argument("--effort", choices=platform_config.EFFORT_LEVELS, default=None,
                    help="reasoning effort (default: settings.models.audit_math, else the CLI's own)")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true", help="census and page mapping only; no model calls")
    ap.add_argument("--verify-tex-tags", action="store_true", help="zero-token check for TeX-derived papers")
    ap.add_argument("--no-cache", action="store_true", help="ignore cached passed formulas and re-read all items")
    ap.add_argument("--reuse-cache-model", action="append", default=[],
                    help="additional non-lightweight model ID whose cached OK entries may be reused")
    ap.add_argument("--emit-pack", action="store_true",
                    help="render 220dpi tile packs and batch prompts for delegated external vision auditing")
    ap.add_argument("--apply-pack", type=Path, default=None, metavar="REPLIES_DIR_OR_JSON",
                    help="ingest delegated vision batch replies against pack_state.json")
    configure_utf8_stdio()
    a = ap.parse_args(argv)
    if a.verify_tex_tags and not is_tex_source(a.paper_dir):
        ap.error("--verify-tex-tags only applies to TeX-derived papers")
    if a.emit_pack and (a.apply_pack is not None or a.dry_run or a.verify_tex_tags):
        ap.error("--emit-pack cannot be combined with --apply-pack, --dry-run, or --verify-tex-tags")
    if a.apply_pack is not None and (a.dry_run or a.verify_tex_tags):
        ap.error("--apply-pack cannot be combined with --dry-run or --verify-tex-tags")
    try:
        settings = platform_config.load_user_settings(strict=True)
        attempts = resolve_audit_math_candidates(a.model, a.effort, settings=settings)
        resolved_model = attempts[0]["model"]
        if not is_tex_source(a.paper_dir) and platform_config.is_lightweight_model(resolved_model):
            raise ValueError(f"audit-math refuses lightweight model {resolved_model!r}; configure Sonnet or Opus")
        _normalize_reuse_cache_models(a.reuse_cache_model)
    except ValueError as exc:
        ap.error(str(exc))
    if a.emit_pack:
        try:
            res = emit_math_pack(a.paper_dir, model=resolved_model, use_cache=not a.no_cache,
                                 settings=settings, reuse_cache_models=a.reuse_cache_model)
        except (ValueError, RuntimeError) as exc:
            print(f"[audit-math] emit-pack error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("pack_emitted"):
            return 0 if (res.get("report") or {}).get("passed") else 1
        return 0
    if a.apply_pack is not None:
        try:
            res = apply_math_pack(a.paper_dir, a.apply_pack, model=a.model, settings=settings)
        except ValueError as exc:
            ap.error(str(exc))
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"[audit-math] apply-pack error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({k: v for k, v in res.items() if k not in ("canaries", "source_erratum_suspects")},
                         ensure_ascii=False, indent=2))
        if res.get("needs_next_round"):
            return 10
        return 0 if res.get("passed") else 1
    # Naming the model pins it, so it is passed on only when there is nothing to fall back to.
    report = audit_math(a.paper_dir, model=resolved_model if len(attempts) == 1 else None, effort=a.effort,
                        dry_run=a.dry_run, workers=a.workers, use_cache=not a.no_cache, settings=settings,
                        reuse_cache_models=a.reuse_cache_model)
    print(json.dumps({k: v for k, v in report.items() if k not in ("canaries", "source_erratum_suspects")},
                     ensure_ascii=False, indent=2))
    return 0 if report["passed"] or a.dry_run else 1


if __name__ == "__main__":
    sys.exit(main())
