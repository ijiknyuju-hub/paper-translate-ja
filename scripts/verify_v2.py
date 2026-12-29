#!/usr/bin/env python3
"""Unified mechanical verifier (`verify`) for paper translation v2."""
from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
import re

import pymupdf as fitz

from arxiv_tex_ingest import collect_macros, strip_comments

from auto_glossary import apply_source_typos, load_glossary_data, term_matches, term_pattern
from common import (INLINE_DOLLAR_RE, extract_cell_math_spans, find_source_pdf,
                    normalize_pct_ranges, sha256_bytes, sha256_file, sha256_text,
                    strip_cell_math_spans, strip_digit_commas)
from paper_ir import is_reference_stem, load_paper_document
from render_latex import render_latex_document
from render_obsidian import render_obsidian_markdown


PLACEHOLDER_RE = re.compile(r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧")
# ASCII alphanumeric boundary so Japanese `2021年` matches cleanly (fixes A6)


RAW_TEX_RE = re.compile(
    r"\\(?:begin|end)(?:\{[A-Za-z]+\*?\}|[A-Za-z]{3,})"
    r"|\\includegraphics(?![A-Za-z])|\\makecell(?![A-Za-z])|\\penalty\s*-?\d+|\(\?\)"
    r"|\\(?:eqref|ref|Cref|cref|autoref|cite[a-z]*)\*?\{[^{}]*\}"
)
# Leftovers that must not survive even in verbatim reference lists.
REF_LEAK_RE = re.compile(r"\\(?:begin|end)(?=[A-Z])[A-Za-z]+|\\makecell(?![A-Za-z])|\\penalty\s*-?\d+|\(\?\)")
YEAR_RE = re.compile(r"(?<![0-9A-Za-z])(?:19|20)\d{2}[a-z]?(?![0-9A-Za-z])")


def _extract_years(text: str) -> Counter[str]:
    """Extract citation years, normalizing English decade plurals (`1940s` -> `1940`) to match Japanese `1940年代`."""
    return Counter(y[:-1] if len(y) == 5 and y.endswith("0s") else y for y in YEAR_RE.findall(text))
NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_])")
SIGNED_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[-−]?\d+(?:\.\d+)?(?![A-Za-z0-9_])")
MATH_DAMAGE_RE = re.compile(r"\\tilde\{\s*\}|\\hat\{\s*\}|\\bar\{\s*\}|\\frac\{\s*,|⟦MC:")
JA_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_ENGLISH_PROSE_VERB_RE = re.compile(
    r"\b(?:is|are|was|were|be|been|being|have|has|had|do|does|did|can|could|may|might|must|shall|should|will|would|"
    r"show|shows|shown|prove|proves|proved|assume|assumes|consider|considers|define|defines|obtain|obtains|"
    r"find|finds|found|use|uses|used|study|studies|present|presents|compare|compares|suggest|suggests|"
    r"imply|implies|hold|holds|satisfy|satisfies|follow|follows|denote|denotes|let|suppose|observe|note|see|"
    r"that|which|where|when|because|although|however|therefore|thus)\b",
    re.I,
)
_AFFIL_META_RE = re.compile(
    r"(?:@|https?://|www\.|\b(?:University|Univ\.?|Department|Dept\.?|Institute|Institution|School\s+of|"
    r"Faculty\s+of|College\s+of|Center\s+for|Centre\s+for|Laboratory|Avenue|Street|Road|Boulevard|"
    r"U\.?S\.?A\.?|U\.?K\.?|Hong\s+Kong|California|Washington|Massachusetts|Corresponding\s+author|"
    r"E-?mail|JEL|Keywords?)\b)",
    re.I,
)
_NAME_CONNECTORS = frozenset({"and", "of", "de", "van", "von", "la", "le", "da", "del", "al", "et"})
FRONTMATTER_RE = re.compile(r"\A---\r?\n[\s\S]*?\r?\n---(?:\r?\n|\Z)")
_THM_KIND_CANON = {"注釈": "注", "備考": "注"}
_NUMBERED_THM_HEAD_RE = re.compile(
    r"^(定理|命題|補題|系|仮定|定義|注釈|備考|注|例|主張|事実|予想|仮説|性質|条件|観察)\s*"
    r"((?:[A-Z][.．-]?)?\d+(?:[.．-]\d+)*[a-z]?)(?![A-Za-z0-9]|[.．]\d)"
    r"(?:[.．:：](?!\d)|[（(]|\s*$|[\s　]+(?!(?:は|が|に|で|を|と|の|も|や|より|から|では|において|および|及び|または|、|，)))"
)
_LABEL_THM_RE = re.compile(
    r"^(定理|命題|補題|系|仮定|定義|注釈|備考|注|例|主張|事実|予想|仮説|性質|条件|観察)\s*"
    r"((?:[A-Z][.．-]?)?\d+(?:[.．-]\d+)*[a-z]?)?$"
)


def _norm_thm_pair(kind: str, num: str) -> tuple[str, str]:
    return _THM_KIND_CANON.get(kind, kind), num.replace("．", ".").strip()


def _theorem_label_conflicts(label: str, jp: str) -> bool:
    """True when `jp` begins with a numbered theorem heading that disagrees with `structure.json`'s `label`."""
    m_jp = _NUMBERED_THM_HEAD_RE.match(jp.strip())
    if not m_jp:
        return False
    jp_pair = _norm_thm_pair(m_jp.group(1), m_jp.group(2))
    clean_lbl = label.strip().rstrip(".．:：")
    m_lbl = _LABEL_THM_RE.match(clean_lbl)
    if not m_lbl:
        norm_lbl = re.sub(r"\s+", "", clean_lbl.replace("．", "."))
        return norm_lbl != f"{m_jp.group(1)}{jp_pair[1]}"
    return _norm_thm_pair(m_lbl.group(1), m_lbl.group(2) or "") != jp_pair


CHINESE_TERMS = ("排隊", "擁堵", "瓶頸", "魯棒", "隨機")
# Joyo / JIS X 0213 forms that are legitimate Japanese but absent from CP932.
JA_NON_CP932 = frozenset("剝頰塡")
RELATION_RE = re.compile(r"[=<>]|\\(?:le|ge|leq|geq|neq|ne|in)(?![A-Za-z])")


_UNIT_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])(?:\d+(?:\.\d+)?|\.\d+)(?=(?:[A-Za-z]{1,4}(?![A-Za-z0-9_])|[^A-Za-z0-9_]|$))")


def _canon_num_token(tok: str) -> str:
    s = str(tok).replace(",", "").lstrip("+-−").strip()
    if s.startswith("."):
        s = "0" + s
    return s


def _drop_comma_only(missing, en_text: str, ja_text: str):
    """Drop stored `missing_numeric_literals` that differ only by thousands separators (`3,000` / `3000`),
    leading-dot decimals (`.26` / `0.26`), or unit attachment (`100 m` / `100m`)."""
    if not isinstance(missing, (dict, list)):
        return missing
    en, ja = (
        Counter(_canon_num_token(x) for x in _UNIT_NUM_RE.findall(strip_digit_commas(PLACEHOLDER_RE.sub("", t))))
        for t in (en_text, ja_text)
    )

    def comma_only(token) -> bool:
        key = _canon_num_token(token)
        return en[key] > 0 and ja[key] >= en[key]

    if isinstance(missing, dict):
        return {k: v for k, v in missing.items() if not comma_only(k)}
    return [k for k in missing if not comma_only(k)]


def find_chinese_leakage(text: str) -> list[str]:
    plain = INLINE_DOLLAR_RE.sub("", PLACEHOLDER_RE.sub("", text))
    hits = [w for w in CHINESE_TERMS if w in plain]
    for ch in plain:
        if "\u4e00" <= ch <= "\u9fff" and ch not in JA_NON_CP932 and ch not in hits:
            try:
                ch.encode("cp932")
            except UnicodeEncodeError:
                hits.append(ch)
    return hits


def _split_top_level(tex: str) -> list[str]:
    tex = re.sub(r"\\[,;:!]", " ", tex)
    parts, cur, depth = [], "", 0
    for ch in tex:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch in ",;" and depth <= 0:
            parts.append(cur.strip())
            cur = ""
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


FUNC_APPLY_RE = re.compile(
    r"^(?:[A-Za-z]|\\(?!forall|exists|left|big)[A-Za-z]+)(?:\s*[_^](?:\{[^{}]*\}|\\[A-Za-z]+|[^\s{}]))*'*\s*(?:\\left\s*)?\("
)


def has_relation_comma_run(tex: str) -> bool:
    """True for `<relation>, f(...)`: a second formula with no relation of its own, likely fused into one token.

    Condition lists (`a = 1, b = 2`), index lists and quantifiers are normal notation and stay quiet.
    """
    parts = _split_top_level(tex)
    first = next(
        (i for i, p in enumerate(parts) if RELATION_RE.search(p) and not p.startswith(r"\forall")), None
    )
    if first is None:
        return False
    return any(FUNC_APPLY_RE.match(p) and not RELATION_RE.search(p) for p in parts[first + 1 :])


def _split_paras(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def _read_tsv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return [row for row in csv.reader(f, delimiter="\t") if any(c.strip() for c in row)]


def _required_ja_covers(term: dict, en_text: str, ja_text: str) -> bool:
    """True when the required rendering appears at least as often as the English term does.

    Then a `forbid` hit belongs to another English term of the same paragraph (departure rate / departure time).
    """
    ja_term = term["ja"]
    if not ja_term:
        return False
    for fb in term["forbid"]:
        if fb not in ja_term:  # `不効用` must not count as an occurrence of `効用`
            ja_text = ja_text.replace(fb, "\0")
    expected = len(term_pattern(term["en"]).findall(en_text))
    return expected > 0 and ja_text.count(ja_term) >= expected


# Symbol debris that legacy OCR leaves where figures and equations were.
OCR_NOISE_RE = re.compile(
    r"~|[•■][^\s]*['•■]|[A-Za-z\]\)][:;|^]{1,2}[;:_~\]\)\[\(a-z]|[-=]{3,}\S*[\"'+,]|\S[\"']{2,}[-=]"
)
OCR_MIN_HITS, OCR_SCAN_HITS, OCR_MAX_RATE = 5, 15, 0.015


def ocr_damage(text: str) -> tuple[int, int, int, int]:
    """(word-internal hits, English words, symbol-noise tokens, all tokens), ignoring URLs / DOIs / e-mails.

    `!` is not a marker: `di!erent` is a broken ff ligature in an otherwise sound born-digital PDF.
    """
    clean = re.sub(r"(?:https?://|www\.|doi:|urn:|arxiv:|mailto:)\S+|\S+@\S+|\S+://\S+", " ", text, flags=re.I)
    hits = re.findall(r"(?<![A-Za-z])[A-Za-z]{1,8}[:;|][a-z]{2,}", clean)
    tokens = clean.split()
    noise = sum(bool(OCR_NOISE_RE.search(t)) for t in tokens)
    return len(hits), len(re.findall(r"[A-Za-z]{2,}", clean)), noise, len(tokens)


def _is_scanned(doc) -> bool:
    """Most pages are covered by a page-sized raster (so any text is an OCR layer)."""
    covered = 0
    for page in doc:
        for im in page.get_image_info():
            r = fitz.Rect(im["bbox"]) & page.rect
            if r.width * r.height >= 0.5 * page.rect.width * page.rect.height:
                covered += 1
                break
    return covered >= 0.5 * len(doc)


def pdf_quality_errors(doc, name: str) -> list[str]:
    """Reject PDFs whose text layer is missing or is damaged OCR (fail before extraction)."""
    texts = [pg.get_text() for pg in doc]
    avg_chars = sum(len(t.strip()) for t in texts) / max(1, len(texts))
    if avg_chars < 40:
        return [f"PDF text layer too sparse (avg {avg_chars:.1f} chars/page): {name}"]
    hits, words, noise, tokens = ocr_damage("\n".join(texts))
    if hits >= OCR_MIN_HITS and hits >= words * OCR_MAX_RATE:
        return [f"Broken OCR text layer ({hits} damaged words in {words}): {name}"]
    if noise >= OCR_SCAN_HITS and noise >= tokens * OCR_MAX_RATE and _is_scanned(doc):
        return [f"Broken OCR text layer in scanned PDF ({noise} noise tokens in {tokens}): {name}"]
    return []


DISPLAY_BLOCK_RE = re.compile(r"\$\$[\s\S]*?\$\$")
ACRONYM_DEF_RE = re.compile(r"\(([A-Z]{2,8}?)s?\)")
ROMAN_RE = re.compile(r"[IVX]+")


def _extract_signed_numbers(text: str) -> Counter:
    cleaned = normalize_pct_ranges(strip_digit_commas(strip_cell_math_spans(PLACEHOLDER_RE.sub("", text))))
    return Counter(tok.replace("−", "-") for tok in SIGNED_NUM_RE.findall(cleaned))


def is_bibliographic_meta_para(en_text: str, stem: str = "") -> bool:
    """True for legitimate untranslated English author/affiliation/contact metadata lines."""
    plain = strip_cell_math_spans(PLACEHOLDER_RE.sub("", en_text)).strip()
    no_urls = re.sub(r"(?:https?://|www\.)\S+|\S+@\S+", " ", plain, flags=re.I)
    words = re.findall(r"[A-Za-z]{2,}", no_urls)
    if _ENGLISH_PROSE_VERB_RE.search(no_urls):
        return False
    low_stem = stem.lower()
    if (low_stem.startswith("00-") or "front" in low_stem or "abstract" in low_stem) and len(words) <= 25:
        return True
    if _AFFIL_META_RE.search(plain) and len(words) <= 35:
        return True
    if words and len(words) <= 20:
        non_conn = [w for w in words if w.lower() not in _NAME_CONNECTORS]
        if non_conn and all(w[0].isupper() for w in non_conn):
            return True
    return False


_is_bibliographic_meta_para = is_bibliographic_meta_para


def validate_obsidian_math(md_text: str, macros: dict) -> list[str]:
    """Inline `$...$` split across lines, and `macros.tex` commands that were left unexpanded in math."""
    problems: list[str] = []
    body = FRONTMATTER_RE.sub("", md_text, count=1)
    bare = re.sub(r"`[^`\n]*`|\\\$", "¤", body)  # `$\$$` must not turn into `$$`
    display = DISPLAY_BLOCK_RE.findall(bare)
    inline_only = DISPLAY_BLOCK_RE.sub("", bare)
    split = [ln.strip()[:60] for ln in inline_only.splitlines() if ln.count("$") % 2]
    if split:
        problems.append(f"inline $...$ split across lines or unbalanced ({len(split)}): {split[:3]}")
    math = "\n".join(display + re.findall(r"\$[^$\n]+\$", inline_only))
    left = sorted(n for n in macros if re.search(r"\\" + n + r"(?![A-Za-z])", math))
    if left:
        problems.append(f"unexpanded macros.tex commands in Markdown math: {left[:8]}")
    return problems


def missing_acronyms(en_text: str, ja_text: str) -> list[str]:
    """Acronyms defined as `(VOT)` in the source that never appear in the translation."""
    return sorted(a for a in set(ACRONYM_DEF_RE.findall(en_text)) if not ROMAN_RE.fullmatch(a)
                  and not re.search(rf"(?<![A-Za-z]){a}s?(?![A-Za-z])", ja_text))


def check_pdf_source(paper_dir: Path) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        structure = json.loads((paper_dir / "meta/structure.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        structure = {}
    if isinstance(structure, dict) and structure.get("requires_text_layer") is False:
        return errors, warnings  # OCR adapters do not rely on the PDF text layer
    src_txt = paper_dir / "SOURCE.txt"
    if not src_txt.is_file():
        warnings.append("SOURCE.txt missing")
        return errors, warnings
    pdf_path = find_source_pdf(paper_dir)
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
            continue
        if MATH_DAMAGE_RE.search(eq_v):
            errors.append(f"Damaged LaTeX pattern in equation ({eq_k}): {eq_v[:60]}")
        if JA_CHAR_RE.search(eq_v):
            errors.append(f"Japanese characters in equation ({eq_k}): {eq_v[:60]}")
    for im_k, im_v in doc.inline_math.items():
        if not im_v.strip():
            errors.append(f"Empty inline math LaTeX for {im_k}")
            continue
        if MATH_DAMAGE_RE.search(im_v):
            errors.append(f"Damaged LaTeX pattern in inline math {im_k}: {im_v[:60]}")
        if JA_CHAR_RE.search(im_v):
            errors.append(f"Japanese characters in inline math {im_k}: {im_v[:60]}")

    eq_json_path = paper_dir / "rebuild/equations.json"
    if eq_json_path.is_file():
        raw_eq_json = json.loads(eq_json_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw_eq_json, dict) and raw_eq_json.get("unresolved"):
            errors.append(f"Unresolved equations remain in equations.json: {raw_eq_json['unresolved']}")

    for im_k, im_v in doc.inline_math.items():
        if has_relation_comma_run(im_v):
            warnings.append(f"inline math {im_k}: relation followed by ','/';' and another formula: {im_v[:60]}")

    # 2. Glossary rules
    glossary_terms, source_typos = load_glossary_data(paper_dir / "rebuild/glossary.json")

    # 3. Section pair alignment, placeholders, anti-compression, years, glossary, meta numeric warnings
    sec_dir = paper_dir / "sections"
    ja_dir = paper_dir / "ja/parts"
    pm_path = paper_dir / "meta/page_map.json"
    verbatim_stems: set[str] = set()
    if pm_path.is_file():
        pm = json.loads(pm_path.read_text(encoding="utf-8-sig"))
        verbatim_stems = set(pm.get("verbatim_parts", []))

    checked_pairs = 0
    numeric_mismatches: list[dict] = []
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
            en_txt = en_file.read_text(encoding="utf-8-sig")
            ja_txt = ja_file.read_text(encoding="utf-8-sig")
            en_paras = _split_paras(en_txt)
            ja_paras = _split_paras(ja_txt)

            meta_p = Path(str(ja_file) + ".meta.json")
            if meta_p.is_file():
                try:
                    mdata = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                    if isinstance(mdata, dict):
                        src_hash = mdata.get("source_hash")
                        if isinstance(src_hash, str) and src_hash:
                            valid_hashes = {
                                sha256_text(en_txt),
                                sha256_file(en_file),
                                sha256_bytes(en_file.read_bytes()),
                            }
                            if src_hash not in valid_hashes:
                                errors.append(
                                    f"{stem}: sections/{en_file.name} modified after translation (source_hash mismatch)"
                                )
                        miss_nums = _drop_comma_only(mdata.get("missing_numeric_literals"), en_txt, ja_txt)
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

            # A3: Untranslated English paragraph / whole-section check (always errors, even when strict=False)
            untranslated_para_count = 0
            for p_idx, jp in enumerate(ja_paras, 1):
                jp_plain = strip_cell_math_spans(PLACEHOLDER_RE.sub("", jp)).strip()
                if not jp_plain or JA_CHAR_RE.search(jp_plain):
                    continue
                no_urls = re.sub(r"(?:https?://|www\.)\S+|\S+@\S+", " ", jp_plain, flags=re.I)
                en_words = re.findall(r"[A-Za-z]{2,}", no_urls)
                if len(en_words) >= 4 and not _is_bibliographic_meta_para(jp, stem):
                    untranslated_para_count += 1
                    errors.append(
                        f"{stem}:{p_idx}: untranslated English paragraph ({len(en_words)} English words, 0 Japanese chars)"
                    )
            en_sec_words = re.findall(
                r"[A-Za-z]{2,}",
                re.sub(r"(?:https?://|www\.)\S+|\S+@\S+", " ", strip_cell_math_spans(PLACEHOLDER_RE.sub("", en_txt)), flags=re.I),
            )
            ja_sec_chars = len(JA_CHAR_RE.findall(strip_cell_math_spans(PLACEHOLDER_RE.sub("", ja_txt))))
            if len(en_sec_words) >= 20 and ja_sec_chars == 0 and untranslated_para_count == 0:
                if any(not _is_bibliographic_meta_para(jp, stem) for jp in ja_paras):
                    errors.append(f"{stem}: untranslated English section ({len(en_sec_words)} EN words, 0 Japanese chars)")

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

                    # B3: Paragraph-level Counter citation year check
                    e_no_ph = strip_cell_math_spans(PLACEHOLDER_RE.sub("", ep))
                    j_no_ph = strip_cell_math_spans(PLACEHOLDER_RE.sub("", jp))
                    en_years = _extract_years(e_no_ph)
                    ja_years = _extract_years(j_no_ph)
                    miss_years = en_years - ja_years
                    extra_years = ja_years - en_years
                    if miss_years:
                        msg = f"{stem}:{p_idx}: citation years in EN missing in JA: {dict(miss_years)}"
                        (errors if strict else warnings).append(msg)
                    if extra_years:
                        msg = f"{stem}:{p_idx}: unexpected citation years in JA: {dict(extra_years)}"
                        (errors if strict else warnings).append(msg)

                    # B3: Live paragraph-level numeric & sign Counter check
                    en_nums = _extract_signed_numbers(ep)
                    ja_nums = _extract_signed_numbers(jp)
                    miss_n = en_nums - ja_nums
                    extra_n = ja_nums - en_nums
                    if miss_n:
                        numeric_mismatches.append({
                            "location": f"{stem}:{p_idx}",
                            "missing": dict(miss_n),
                            "extra": dict(extra_n),
                        })
                        warnings.append(
                            f"{stem}:{p_idx}: live numeric mismatch missing={dict(miss_n)} extra={dict(extra_n)}"
                        )
                        crit_miss = {k: v for k, v in miss_n.items() if "." in k or k.startswith("-")}
                        if crit_miss and strict:
                            errors.append(
                                f"{stem}:{p_idx}: decimal/signed numeric literal missing in JA: {crit_miss}"
                            )

                    ep_plain = strip_cell_math_spans(PLACEHOLDER_RE.sub("", ep)).strip()
                    words = ep_plain.split()
                    if len(words) < 30:
                        continue
                    en_words = len(words)
                    eligible += 1
                    jp_no_ph = PLACEHOLDER_RE.sub("", jp)
                    non_ws_chars = len(re.sub(r"\s+", "", jp_no_ph))
                    ja_cjk_chars = len(JA_CHAR_RE.findall(strip_cell_math_spans(jp_no_ph)))
                    p_ratio = non_ws_chars / en_words
                    ja_cjk_ratio = ja_cjk_chars / en_words
                    if p_ratio >= 1.5 and ja_cjk_ratio >= 0.20:
                        ok_len += 1
                    if not is_bibliographic_meta_para(jp, stem):
                        if p_ratio < 0.45:
                            errors.append(
                                f"{stem}:{p_idx}: severe paragraph truncation "
                                f"({non_ws_chars} chars / {en_words} EN words = {p_ratio:.2f} < 0.45)"
                            )
                        elif ja_cjk_chars > 0 and ja_cjk_ratio < 0.20:
                            errors.append(
                                f"{stem}:{p_idx}: mostly untranslated English paragraph "
                                f"({ja_cjk_chars} JA chars / {en_words} EN words = {ja_cjk_ratio:.2f} < 0.20)"
                            )
                        elif ja_cjk_chars > 0 and p_ratio < 0.70:
                            warnings.append(
                                f"{stem}:{p_idx}: possible paragraph truncation "
                                f"({non_ws_chars} chars / {en_words} EN words = {p_ratio:.2f} < 0.70)"
                            )
                if eligible >= 2 and (ok_len / eligible) < 0.90:
                    errors.append(f"{stem}: anti-compression FAIL ({ok_len}/{eligible} long paragraphs >= 1.5 chars/word)")
            else:
                en_years = _extract_years(strip_cell_math_spans(PLACEHOLDER_RE.sub("", en_txt)))
                ja_years = _extract_years(strip_cell_math_spans(PLACEHOLDER_RE.sub("", ja_txt)))
                miss_years = en_years - ja_years
                extra_years = ja_years - en_years
                if miss_years:
                    msg = f"{stem}: citation years in EN missing in JA: {dict(miss_years)}"
                    (errors if strict else warnings).append(msg)
                if extra_years:
                    msg = f"{stem}: unexpected citation years in JA: {dict(extra_years)}"
                    (errors if strict else warnings).append(msg)

            aligned = len(en_paras) == len(ja_paras)
            units = list(zip(en_paras, ja_paras)) if aligned else [(en_txt, ja_txt)]
            for u_idx, (en_u, ja_u) in enumerate(units, 1):
                where = f"{stem}:{u_idx}" if aligned else stem
                en_norm = apply_source_typos(en_u, source_typos)[0]
                for term in glossary_terms:
                    bad = [fb for fb in term["forbid"] if fb in ja_u]
                    if bad and term_matches(term["en"], en_norm) and not (
                        aligned and _required_ja_covers(term, en_norm, ja_u)
                    ):
                        for fb in bad:
                            warnings.append(f"{where}: forbidden translation '{fb}' used for '{term['en']}'")

            for acronym in missing_acronyms(en_txt, ja_txt):
                warnings.append(f"{stem}: acronym ({acronym}) defined in EN never appears in JA")

            for p_idx, jp in enumerate(ja_paras, 1):
                leaked = find_chinese_leakage(jp)
                if leaked:
                    warnings.append(f"chinese_leakage: {stem}:{p_idx}: {leaked[:8]}")

    # 3b. Structure.json theorem label consistency check
    struct_path = paper_dir / "meta/structure.json"
    if struct_path.is_file() and ja_dir.is_dir():
        try:
            sraw = json.loads(struct_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            sraw = {}
        struct_paras = sraw.get("paragraphs", {}) if isinstance(sraw, dict) else {}
        if isinstance(struct_paras, dict):
            ja_cache: dict[str, list[str]] = {}
            for key, hint in struct_paras.items():
                if not isinstance(hint, dict) or hint.get("kind") != "theorem":
                    continue
                lbl = str(hint.get("label") or "").strip()
                if not lbl or ":" not in str(key):
                    continue
                stem, idx_s = str(key).rsplit(":", 1)
                if not idx_s.isdigit():
                    continue
                idx = int(idx_s)
                if stem not in ja_cache:
                    ja_file = ja_dir / f"{stem}.ja.txt"
                    ja_cache[stem] = _split_paras(ja_file.read_text(encoding="utf-8-sig")) if ja_file.is_file() else []
                paras = ja_cache[stem]
                if 1 <= idx <= len(paras):
                    jp = paras[idx - 1]
                    if _theorem_label_conflicts(lbl, jp):
                        errors.append(
                            f"{stem}:{idx}: structure.json theorem label '{lbl}' conflicts with paragraph text '{jp[:40]}'"
                        )

    # 4. A2: Asset placement & Table TSV parity (detect unplaced TSVs/figures or orphan captions)
    placed_tables = {b.asset_key for b in doc.body_blocks if b.kind == "table" and b.asset_key}
    placed_figs = {b.asset_key for b in doc.body_blocks if b.kind == "figure" and b.asset_key}
    unplaced_tables = sorted(set(doc.tables.keys()) - placed_tables)
    if unplaced_tables:
        errors.append(f"Tables exist in rebuild/tables but lack ⟦TABLE:k⟧ marker in body: {unplaced_tables}")
    unplaced_figs = sorted(set(doc.figures.keys()) - placed_figs)
    if unplaced_figs:
        errors.append(f"Figures exist in figures/ but lack ⟦FIG:k⟧ marker in body: {unplaced_figs}")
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
            leaked = find_chinese_leakage("\n".join("\t".join(row) for row in r_ja))
            if leaked:
                warnings.append(f"chinese_leakage: {ja_tsv.name}: {leaked[:8]}")
            if len(r_en) != len(r_ja):
                errors.append(f"{en_tsv.name}: row count mismatch EN={len(r_en)} vs JA={len(r_ja)}")
                continue
            for r_idx, (row_e, row_j) in enumerate(zip(r_en, r_ja), 1):
                if len(row_e) != len(row_j):
                    errors.append(f"{en_tsv.name} row {r_idx}: col count mismatch EN={len(row_e)} vs JA={len(row_j)}")
                    break
                for c_idx, (ce, cj) in enumerate(zip(row_e, row_j), 1):
                    # Cell-level numeric & sign check so adjacent currency cells (`$/h | 12.5 | $`) never mask numbers
                    nums_e = _extract_signed_numbers(ce)
                    nums_j = _extract_signed_numbers(cj)
                    missing_nums = nums_e - nums_j
                    extra_nums = nums_j - nums_e
                    if missing_nums:
                        loc = f"{en_tsv.name} r{r_idx}c{c_idx}"
                        numeric_mismatches.append({
                            "location": loc,
                            "missing": dict(missing_nums),
                            "extra": dict(extra_nums),
                        })
                        warnings.append(f"{loc}: numbers missing in JA: {dict(missing_nums)}")
                        crit_tbl = {k: v for k, v in missing_nums.items() if "." in k or k.startswith("-")}
                        if crit_tbl and strict:
                            errors.append(f"{loc}: decimal/signed numeric literal missing in JA: {crit_tbl}")
                    em_c = Counter(extract_cell_math_spans(ce))
                    jm_c = Counter(extract_cell_math_spans(cj))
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

    # 4b. Unconverted LaTeX must never reach the reader (references are verbatim and exempt)
    leak_files = [p for p in sorted((paper_dir / "ja/parts").glob("*.ja.txt"))
                  if not is_reference_stem(p.name.removesuffix(".ja.txt"), verbatim_stems)]
    leak_files += sorted((paper_dir / "rebuild/tables-ja").glob("*.tsv"))
    for path in leak_files:
        hits = RAW_TEX_RE.findall(strip_cell_math_spans(path.read_text(encoding="utf-8-sig")))
        if hits:
            errors.append(f"{path.name}: unconverted LaTeX left in text: {sorted(set(hits))} ({len(hits)})")
    ref_files = [p for p in sorted((paper_dir / "ja/parts").glob("*.ja.txt")) if p not in leak_files]
    ref_files += [p for p in sorted((paper_dir / "sections").glob("*.txt"))
                  if is_reference_stem(p.stem, verbatim_stems)]
    for path in ref_files:
        hits = REF_LEAK_RE.findall(path.read_text(encoding="utf-8-sig"))
        if hits:
            errors.append(f"{path.name}: unconverted LaTeX left in references: {sorted(set(hits))} ({len(hits)})")
    for store_name, store in (("equation", doc.equations), ("inline math", doc.inline_math)):
        bad = [k for k, v in store.items() if "(?)" in v]
        if bad:
            errors.append(f"Unresolved reference (?) in {store_name}: {bad[:8]}")

    # 5. Render validation
    try:
        rendered = render_obsidian_markdown(doc, has_pdf_ja=True)
        macro_file = paper_dir / "rebuild/macros.tex"
        macros = collect_macros(strip_comments(macro_file.read_text(encoding="utf-8-sig"))) if macro_file.is_file() else {}
        errors.extend(validate_obsidian_math(rendered, macros))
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
        "numeric_mismatches": numeric_mismatches,
    }
