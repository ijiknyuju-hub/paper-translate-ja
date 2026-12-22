#!/usr/bin/env python3
"""Unified mechanical verifier (`verify`) for paper translation v2."""
from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
import re

import pymupdf as fitz

from paper_ir import is_reference_stem, load_paper_document
from render_latex import render_latex_document
from render_obsidian import render_obsidian_markdown


PLACEHOLDER_RE = re.compile(r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧")
INLINE_DOLLAR_RE = re.compile(r"\$(?!\s)(?:\\.|[^$\\])+(?<!\s)\$")
# ASCII alphanumeric boundary so Japanese `2021年` matches cleanly (fixes A6)


def _is_math_dollar_span(match: re.Match) -> bool:
    inner = match.group(0)[1:-1]
    if not inner or inner[0] in "/0123456789":
        if not re.search(r"\\|[=<>^_±×÷−]", inner):
            return False
        if inner.startswith("/"):
            return False
    return True


def _extract_cell_math_spans(text: str) -> list[str]:
    return [m.group(0) for m in INLINE_DOLLAR_RE.finditer(text) if _is_math_dollar_span(m)]


def _strip_cell_math_spans(text: str) -> str:
    return INLINE_DOLLAR_RE.sub(lambda m: "" if _is_math_dollar_span(m) else m.group(0), text)
YEAR_RE = re.compile(r"(?<![0-9A-Za-z])(?:19|20)\d{2}[a-z]?(?![0-9A-Za-z])")
NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_])")
MATH_DAMAGE_RE = re.compile(r"\\tilde\{\s*\}|\\hat\{\s*\}|\\bar\{\s*\}|\\frac\{\s*,|⟦MC:")


def _split_paras(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def _read_tsv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8", newline="") as f:
        return [row for row in csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]


def check_pdf_source(paper_dir: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    src_txt = paper_dir / "SOURCE.txt"
    if not src_txt.is_file():
        warnings.append("SOURCE.txt missing")
        return errors, warnings
    pdf_path: Path | None = None
    for ln in src_txt.read_text(encoding="utf-8", errors="replace").splitlines():
        s = ln.strip()
        if s and not s.startswith("#") and ":" not in s.split("/")[0]:
            cand = Path(s).expanduser()
            if cand.is_file():
                pdf_path = cand
                break
    if pdf_path is None:
        warnings.append("SOURCE.txt does not point to a readable local PDF")
        return errors, warnings

    with fitz.open(pdf_path) as doc:
        sample_pages = [doc[i] for i in range(min(5, len(doc)))]
        texts = [pg.get_text() for pg in sample_pages]
        avg_chars = sum(len(t.strip()) for t in texts) / max(1, len(texts))
        if avg_chars < 40:
            errors.append(f"PDF text layer too sparse (avg {avg_chars:.1f} chars/page): {pdf_path.name}")
        joined = "\n".join(texts)
        dup_hits = len(re.findall(r"\b[vk](?:NN|RR)\b", joined))
        if dup_hits >= 3:
            errors.append(f"Suspected doubled math glyph corruption ({dup_hits} hits) in {pdf_path.name}")
    return errors, warnings


def verify_paper(paper_dir: Path, strict: bool = False) -> dict:
    paper_dir = paper_dir.resolve()
    errors: list[str] = []
    warnings: list[str] = []

    pdf_errs, pdf_warns = check_pdf_source(paper_dir)
    errors.extend(pdf_errs)
    warnings.extend(pdf_warns)

    doc = load_paper_document(paper_dir)

    # A5: Check bibliography title presence
    if not doc.title_ja.strip() or doc.title_ja.strip() == doc.paper_id:
        msg = f"Missing Japanese paper title (meta/page_map.json hub.title is empty or defaults to '{doc.paper_id}')"
        (errors if strict else warnings).append(msg)

    # 1. Math dictionaries check
    for eq_k, eq_v in doc.equations.items():
        if not eq_v.strip():
            errors.append(f"Empty equation LaTeX for ({eq_k})")
        elif MATH_DAMAGE_RE.search(eq_v):
            errors.append(f"Damaged LaTeX pattern in equation ({eq_k}): {eq_v[:60]}")
    for im_k, im_v in doc.inline_math.items():
        if not im_v.strip():
            errors.append(f"Empty inline math LaTeX for {im_k}")
        elif MATH_DAMAGE_RE.search(im_v):
            errors.append(f"Damaged LaTeX pattern in inline math {im_k}: {im_v[:60]}")

    eq_json_path = paper_dir / "rebuild/equations.json"
    if eq_json_path.is_file():
        raw_eq_json = json.loads(eq_json_path.read_text(encoding="utf-8"))
        if isinstance(raw_eq_json, dict) and raw_eq_json.get("unresolved"):
            errors.append(f"Unresolved equations remain in equations.json: {raw_eq_json['unresolved']}")

    # 2. Glossary rules
    glossary_terms: list[dict] = []
    g_path = paper_dir / "rebuild/glossary.json"
    if g_path.is_file():
        g_data = json.loads(g_path.read_text(encoding="utf-8"))
        if isinstance(g_data, dict) and isinstance(g_data.get("terms"), list):
            glossary_terms = [t for t in g_data["terms"] if isinstance(t, dict)]

    # 3. Section pair alignment, placeholders, anti-compression, years, glossary, meta numeric warnings
    sec_dir = paper_dir / "sections"
    ja_dir = paper_dir / "ja/parts"
    pm_path = paper_dir / "meta/page_map.json"
    verbatim_stems: set[str] = set()
    if pm_path.is_file():
        pm = json.loads(pm_path.read_text(encoding="utf-8"))
        verbatim_stems = set(pm.get("verbatim_parts", []))

    checked_pairs = 0
    if sec_dir.is_dir() and ja_dir.is_dir():
        for en_file in sorted(sec_dir.glob("*.txt")):
            stem = en_file.stem
            ja_file = ja_dir / f"{stem}.ja.txt"
            if not ja_file.is_file():
                msg = f"Missing translation ja/parts/{stem}.ja.txt for sections/{en_file.name}"
                (errors if strict else warnings).append(msg)
                continue
            if is_reference_stem(stem, verbatim_stems):
                continue

            checked_pairs += 1
            en_txt = en_file.read_text(encoding="utf-8")
            ja_txt = ja_file.read_text(encoding="utf-8")
            en_paras = _split_paras(en_txt)
            ja_paras = _split_paras(ja_txt)

            meta_p = Path(str(ja_file) + ".meta.json")
            if meta_p.is_file():
                try:
                    mdata = json.loads(meta_p.read_text(encoding="utf-8"))
                    miss_nums = mdata.get("missing_numeric_literals")
                    if isinstance(miss_nums, dict) and miss_nums:
                        warnings.append(f"{stem}: missing numeric literals in translation: {dict(list(miss_nums.items())[:8])}")
                    elif isinstance(miss_nums, list) and miss_nums:
                        warnings.append(f"{stem}: missing numeric literals in translation: {miss_nums[:8]}")
                except (json.JSONDecodeError, OSError):
                    pass

            if en_paras:
                ratio = len(ja_paras) / len(en_paras)
                if strict and len(ja_paras) != len(en_paras):
                    errors.append(f"{stem}: paragraph count mismatch EN={len(en_paras)} vs JA={len(ja_paras)}")
                elif ratio < 0.90:
                    errors.append(f"{stem}: paragraph ratio {ratio:.2f} < 0.90 (EN={len(en_paras)}, JA={len(ja_paras)})")

            en_ph = Counter(PLACEHOLDER_RE.findall(en_txt))
            ja_ph = Counter(PLACEHOLDER_RE.findall(ja_txt))
            if en_ph != ja_ph:
                diff_missing = en_ph - ja_ph
                diff_extra = ja_ph - en_ph
                msg = f"{stem}: placeholder mismatch missing={dict(diff_missing)} extra={dict(diff_extra)}"
                (errors if strict else warnings).append(msg)

            if len(en_paras) == len(ja_paras):
                eligible = 0
                ok_len = 0
                for p_idx, (ep, jp) in enumerate(zip(en_paras, ja_paras), 1):
                    ep_toks = PLACEHOLDER_RE.findall(ep)
                    jp_toks = PLACEHOLDER_RE.findall(jp)
                    if Counter(ep_toks) != Counter(jp_toks):
                        msg = (
                            f"{stem}:{p_idx}: paragraph placeholder mismatch "
                            f"missing={dict(Counter(ep_toks) - Counter(jp_toks))} "
                            f"extra={dict(Counter(jp_toks) - Counter(ep_toks))}"
                        )
                        (errors if strict else warnings).append(msg)
                    elif len(ep_toks) >= 2 and ep_toks != jp_toks:
                        warnings.append(f"{stem}:{p_idx}: placeholder order changed EN={ep_toks} vs JA={jp_toks}")

                    ep_plain = PLACEHOLDER_RE.sub("", ep).strip()
                    words = ep_plain.split()
                    if len(words) < 30:
                        continue
                    eligible += 1
                    jp_chars = len(re.sub(r"\s+", "", PLACEHOLDER_RE.sub("", jp)))
                    if (jp_chars / len(words)) >= 1.5:
                        ok_len += 1
                if eligible >= 2 and (ok_len / eligible) < 0.90:
                    errors.append(f"{stem}: anti-compression FAIL ({ok_len}/{eligible} long paragraphs >= 1.5 JA chars/word)")

            missing_years = set(YEAR_RE.findall(en_txt)) - set(YEAR_RE.findall(ja_txt))
            if missing_years:
                msg = f"{stem}: citation years in EN missing in JA: {sorted(missing_years)[:6]}"
                (errors if strict else warnings).append(msg)

            for term in glossary_terms:
                en_term = str(term.get("en") or "").strip()
                if not en_term or en_term.lower() not in en_txt.lower():
                    continue
                for fb in term.get("forbid", []) or []:
                    if fb and fb in ja_txt:
                        warnings.append(f"{stem}: forbidden translation '{fb}' used for '{en_term}'")

    # 4. A2: Asset placement & Table TSV parity (detect unplaced TSVs/figures or orphan captions)
    placed_tables = {b.asset_key for b in doc.body_blocks if b.kind == "table" and b.asset_key}
    placed_figs = {b.asset_key for b in doc.body_blocks if b.kind == "figure" and b.asset_key}
    unplaced_tables = sorted(set(doc.tables.keys()) - placed_tables)
    if unplaced_tables:
        errors.append(f"Tables exist in rebuild/tables but lack ⟦TABLE:k⟧ marker in body: {unplaced_tables}")
    unplaced_figs = sorted(set(doc.figures.keys()) - placed_figs)
    if unplaced_figs:
        msg = f"Figures exist in figures/ but lack ⟦FIG:k⟧ marker in body: {unplaced_figs}"
        (errors if strict else warnings).append(msg)
    orphan_captions = [b.text[:60] for b in doc.body_blocks if b.kind == "caption"]
    if orphan_captions:
        msg = f"Standalone captions without adjacent ⟦FIG:k⟧ or ⟦TABLE:k⟧ ({len(orphan_captions)}): {orphan_captions[:3]}"
        (errors if strict else warnings).append(msg)

    t_en_dir = paper_dir / "rebuild/tables"
    t_ja_dir = paper_dir / "rebuild/tables-ja"
    if t_en_dir.is_dir() and t_ja_dir.is_dir():
        for en_tsv in sorted(t_en_dir.glob("*.tsv")):
            ja_tsv = t_ja_dir / en_tsv.name
            if not ja_tsv.is_file():
                errors.append(f"Missing translated table rebuild/tables-ja/{en_tsv.name}")
                continue
            r_en = _read_tsv(en_tsv)
            r_ja = _read_tsv(ja_tsv)
            if len(r_en) != len(r_ja):
                errors.append(f"{en_tsv.name}: row count mismatch EN={len(r_en)} vs JA={len(r_ja)}")
                continue
            for r_idx, (row_e, row_j) in enumerate(zip(r_en, r_ja), 1):
                if len(row_e) != len(row_j):
                    errors.append(f"{en_tsv.name} row {r_idx}: col count mismatch EN={len(row_e)} vs JA={len(row_j)}")
                    break
                for c_idx, (ce, cj) in enumerate(zip(row_e, row_j), 1):
                    # Cell-level numeric check so adjacent currency cells (`$/h | 12.5 | $`) never mask numbers
                    nums_e = Counter(NUM_RE.findall(_strip_cell_math_spans(PLACEHOLDER_RE.sub("", ce))))
                    nums_j = Counter(NUM_RE.findall(_strip_cell_math_spans(PLACEHOLDER_RE.sub("", cj))))
                    missing_nums = nums_e - nums_j
                    if missing_nums:
                        warnings.append(f"{en_tsv.name} r{r_idx}c{c_idx}: numbers missing in JA: {dict(missing_nums)}")
                    em_c = Counter(_extract_cell_math_spans(ce))
                    jm_c = Counter(_extract_cell_math_spans(cj))
                    if em_c != jm_c:
                        errors.append(
                            f"{en_tsv.name} r{r_idx}c{c_idx}: table inline math mismatch "
                            f"EN={dict(em_c)} vs JA={dict(jm_c)}"
                        )
                    ep_c = Counter(PLACEHOLDER_RE.findall(ce))
                    jp_c = Counter(PLACEHOLDER_RE.findall(cj))
                    if ep_c != jp_c:
                        errors.append(
                            f"{en_tsv.name} r{r_idx}c{c_idx}: table placeholder mismatch "
                            f"EN={dict(ep_c)} vs JA={dict(jp_c)}"
                        )

    # 5. Render validation
    try:
        render_obsidian_markdown(doc, has_pdf_ja=True)
        render_latex_document(doc, columns=1)
    except Exception as exc:
        errors.append(str(exc))

    ok = len(errors) == 0
    return {
        "paper_id": doc.paper_id,
        "ok": ok,
        "reader_trust": doc.reader_trust,
        "checked_section_pairs": checked_pairs,
        "equations": len(doc.equations),
        "inline_math": len(doc.inline_math),
        "tables": len(doc.tables),
        "figures": len(doc.figures),
        "errors": errors,
        "warnings": warnings,
    }
