#!/usr/bin/env python3
"""Domain-refined Japanese academic LaTeX renderer & LuaLaTeX compiler (v2.1).

Implements typesetting principles established in `domain/claims.json` (51 primary sources):
1. `jlreq` class (`fontsize=9.25pt, jafontscale=0.92, line_length=42zw, baselineskip=1.72zw`,
   giving 12Q = 8.51pt Japanese body and 9.25pt Western/Math) replacing Western `article` + `parskip`,
   achieving an exact integer grid (~38 Japanese prose chars + inline math/citations per line),
   1.72x leading, 1-char paragraph indent, zero inter-paragraph drift, and CJK sans-serif matching (`match`).
2. Academic heading hierarchy (`\\setcounter{secnumdepth}{0}` + `\\ModifyHeading`) avoiding
   oversized headings and avoiding `\\addcontentsline` adjacent-heading spacing bugs (W1C28, W2C1).
3. No-indent continuation after display equations (`ここで`, `ただし`, `であり`, etc., or when the
   preceding line ends with `:` / `：`), keeping equation + explanation in one logical paragraph (W1C12).
4. Structural multi-line equation breaking at top-level `=` and `+`/`-` (AMS rules, W2C5-W2C6)
   before falling back to `adjustbox` safety valve, preventing subscript crushing (5.75pt -> ~8pt).
5. `booktabs` tables with explicit `\\belowcaptionskip=0.6\\zw` (W1C34), cell padding, and automatic
   transposition of ultra-wide parameter rows (<=5 rows x >=9 cols -> N rows x <=5 cols, W2C11).
6. Upright Japanese theorem style via `amsthm` (bold gothic header + upright mincho body, W2C12),
   deduplicating trailing QED squares in `proof` blocks, and hanging-indent Western-punctuation
   bibliography formatting (W1C37).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

import platform_config
from common import unsafe_tex
from paper_ir import (EQ_RE, IM_RE, Block, PaperDocument, TableData, abbreviation_entries,
                      collect_caret_footnote_nums, strip_abstract_label, strip_theorem_label,
                      unwrap_outer_multirow)


LATEX_SPECIAL = {
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
    "\\": r"\textbackslash{}",
}
PROSE_MATH_SYMBOLS = {
    "′": r"$^{\prime}$",
    "″": r"$^{\prime\prime}$",
    "¹": r"$^{1}$",
    "²": r"$^{2}$",
    "³": r"$^{3}$",
    "⁴": r"$^{4}$",
    "⁵": r"$^{5}$",
    "⁶": r"$^{6}$",
    "⁷": r"$^{7}$",
    "⁸": r"$^{8}$",
    "⁹": r"$^{9}$",
    "⁰": r"$^{0}$",
    "ₓ": r"$_{x}$",
    "ℎ": r"$h$",
    "ℓ": r"$\ell$",
    "ℝ": r"$\symbb{R}$",
    "∈": r"$\in$",
    "∉": r"$\notin$",
    "⊂": r"$\subset$",
    "⊆": r"$\subseteq$",
    "⊊": r"$\subsetneq$",
    "∪": r"$\cup$",
    "∩": r"$\cap$",
    "≤": r"$\leq$",
    "⩽": r"$\leq$",
    "≥": r"$\geq$",
    "⩾": r"$\geq$",
    "≠": r"$\neq$",
    "≈": r"$\approx$",
    "≡": r"$\equiv$",
    "≺": r"$\prec$",
    "≼": r"$\preceq$",
    "≻": r"$\succ$",
    "≽": r"$\succeq$",
    "∼": r"$\sim$",
    "⇒": r"$\Rightarrow$",
    "⇔": r"$\Leftrightarrow$",
    "→": r"$\to$",
    "←": r"$\leftarrow$",
    "↔": r"$\leftrightarrow$",
    "×": r"$\times$",
    "÷": r"$\div$",
    "±": r"$\pm$",
    "∓": r"$\mp$",
    "∗": r"$*$",
    "⋅": r"$\cdot$",
    "⋯": r"$\cdots$",
    "∧": r"$\wedge$",
    "∨": r"$\vee$",
    "∞": r"$\infty$",
    "∀": r"$\forall$",
    "∃": r"$\exists$",
    "∂": r"$\partial$",
    "∇": r"$\nabla$",
    "∑": r"$\sum$",
    "∏": r"$\prod$",
    "∫": r"$\int$",
    "√": r"$\sqrt{}$",
    "〈": r"$\langle$",
    "〉": r"$\rangle$",
    "□": r"$\mdlgwhtsquare$",
    "■": r"$\mdlgblksquare$",
    "▷": r"$\smwhtlozenge$",
    "◊": r"$\mdlgwhtlozenge$",
    "✓": r"[check]",
    "−": r"$-$",
}
SPECIAL_OR_SYM_RE = re.compile(
    "[" + re.escape("".join(LATEX_SPECIAL.keys()) + "".join(PROSE_MATH_SYMBOLS.keys())) + "]"
)
TOKEN_SPLIT_RE = re.compile(r"(⟦(?:EQ|IM):[A-Za-z0-9._-]+⟧)")
MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^\s()]+|mailto:[^\s()]+)\)")
GREEK_GLUED_UPPER_RE = re.compile(
    r"\\(alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|iota|kappa|"
    r"lambda|mu|nu|xi|pi|rho|sigma|tau|upsilon|phi|varphi|chi|psi|omega|partial)([A-Z])"
)

CONTINUATION_AFTER_EQ_RE = re.compile(
    r"^(?:ここで|ただし|なお|また[、,]|すなわち|特に|さらに|ゆえに|したがって|すると|"
    r"であり|となり|を満たす|と表せる|とおく|と定義|を得る|が成り立つ|[、,，.．a-z]|⟦IM:)"
)
TRAILING_QED_RE = re.compile(r"(?:\s*(?:□|■|\$\\square\$|\$\\mdlgwhtsquare\$|\\square|\\qed))+\s*$")
THEOREM_HEAD_RE = re.compile(
    r"^((?:定理|命題|補題|系|仮定|定義|注釈|備考|例)\s*(?:[0-9A-Za-z]+(?:[.．-][0-9A-Za-z]+)*)?)"
    r"(?![A-Za-z0-9]|[.．]\d)\s*(?:[.．:：](?!\d)|[　]+)\s*(.+)$",
    re.S,
)
TRAILING_MATH_SPACE_RE = re.compile(r"(?:\\(?:quad|qquad|,|;|:|!|\s)|\s)+$")
_DISPLAY_IM_ENV_RE = re.compile(
    r"\\begin\{(?:aligned|gathered|cases|dcases|matrix|pmatrix|bmatrix|vmatrix|Vmatrix|Bmatrix|array)\}"
)
_TEX_MATH_PROTECT_RE = re.compile(
    r"\\\$"
    r"|\\begin\{(equation\*?|align\*?|gather\*?|multline\*?)\}[\s\S]*?\\end\{\1\}"
    r"|\$\$[\s\S]*?\$\$"
    r"|\$(?:\\.|[^$\\])+\$"
)
_THM_ITEM_FOLLOW_FORBID = (
    r"(?![ \t]*(?:と|および|及び|または|や|の|は|が|を|に|で|から|より|まで|"
    r"において|によって|に関して|、|，|。|．|\.|,|;|:|\)|）|]))"
)
_ROMAN_ITEM_RE = re.compile(
    r"(?:^|(?<=[\s。．.:：;；]))(?:-\s+)?\((i|ii|iii|iv|v|vi|vii|viii|ix|x)\)" + _THM_ITEM_FOLLOW_FORBID
)
_ALPHA_ITEM_RE = re.compile(
    r"(?:^|(?<=[\s。．.:：;；]))(?:-\s+)?\(([a-h])\)" + _THM_ITEM_FOLLOW_FORBID
)


def _format_theorem_inline_items(tex: str) -> str:
    """Insert `\\par\\noindent ` before inline `(i)(ii)...` or `(a)(b)...` list items in theorem/proof prose,
    strictly leaving all `$...$` and display math environments untouched."""
    parts: list[tuple[bool, str]] = []
    last = 0
    for m in _TEX_MATH_PROTECT_RE.finditer(tex):
        if m.start() > last:
            parts.append((False, tex[last:m.start()]))
        parts.append((True, m.group(0)))
        last = m.end()
    if last < len(tex):
        parts.append((False, tex[last:]))

    roman_tags: set[str] = set()
    alpha_tags: set[str] = set()
    for is_math, seg in parts:
        if is_math:
            continue
        roman_tags.update(m.group(1) for m in _ROMAN_ITEM_RE.finditer(seg))
        alpha_tags.update(m.group(1) for m in _ALPHA_ITEM_RE.finditer(seg))

    active_patterns = []
    if {"i", "ii"} <= roman_tags:
        active_patterns.append(_ROMAN_ITEM_RE)
    if {"a", "b"} <= alpha_tags:
        active_patterns.append(_ALPHA_ITEM_RE)
    if not active_patterns:
        return tex

    out: list[str] = []
    for is_math, seg in parts:
        if is_math:
            out.append(seg)
            continue
        cur = seg
        for pat in active_patterns:
            def _repl(m: re.Match, src: str = cur) -> str:
                prefix = src[:m.start()]
                if prefix.rstrip().endswith(r"\par\noindent"):
                    return m.group(0)
                return r"\par\noindent " + m.group(0)

            cur = pat.sub(_repl, cur)
            cur = re.sub(r"[ \t]*\n[ \t]*\\par\\noindent ", "\n\\\\par\\\\noindent ", cur)
        out.append(cur)
    return "".join(out)


def _extract_unnum_display_im(text: str, doc: PaperDocument) -> str | None:
    """Return stripped LaTeX body if `text` is a standalone `⟦IM:key⟧` representing a display equation."""
    m = IM_RE.fullmatch(text.strip())
    if not m:
        return None
    body = (doc.inline_math.get(m.group(1)) or "").strip()
    if not body:
        return None
    if body.startswith(r"\displaystyle") or "\n" in body or _DISPLAY_IM_ENV_RE.search(body):
        return re.sub(r"^\\displaystyle(?![A-Za-z])\s*", "", body).strip()
    return None


def _render_display_eq_tex(raw_eq: str, eq_num: str, row_tags: list[str] | None = None) -> str:
    norm_raw = _normalize_math_for_unicode_math(raw_eq)
    if row_tags and any(row_tags):
        unwrapped = unwrap_outer_multirow(norm_raw)
        if unwrapped is not None and len(unwrapped[1]) == len(row_tags):
            return _format_display_equation(norm_raw, eq_num, row_tags=row_tags)
    norm_eq = _structural_break_equation(norm_raw)
    return _format_display_equation(norm_eq, eq_num)


@dataclass
class CompileReport:
    ok: bool
    pdf_path: Path | None
    tex_path: Path
    log_path: Path | None
    errors: list[str]
    missing_chars: list[str]
    overfull_boxes: int
    undefined_refs: int


def find_lualatex() -> Path | None:
    return platform_config.resolve_lualatex_bin()


def maybe_transpose_wide_table(rows: list[list[str]], textwidth_mm: float = 136.9) -> tuple[list[list[str]], bool]:
    """Transpose attribute-by-parameter wide tables (>8 cols, or <20mm/col with Japanese headers) into N x M vertical tables."""
    if not rows:
        return rows, False
    nrow = len(rows)
    ncol = max(len(r) for r in rows)
    has_ja_header = any(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", c) for c in rows[0])
    narrow_ja_cols = has_ja_header and ncol >= 6 and (textwidth_mm / ncol) < 20.0
    if 2 <= nrow <= 5 and (ncol > 8 or narrow_ja_cols):
        padded = [list(r) + [""] * (ncol - len(r)) for r in rows]
        transposed = [[padded[r][c] for r in range(nrow)] for c in range(ncol)]
        return transposed, True
    return rows, False


JA_ACADEMIC_PUNCT = str.maketrans({"、": "，", "。": "．"})


def _escape_segment(seg: str, punctuation: str = "academic") -> str:
    if punctuation == "academic":
        seg = seg.translate(JA_ACADEMIC_PUNCT)
    seg_norm = re.sub(r"([\U0001D400-\U0001D7FF]+)", lambda m: f"@@UMATH:{m.group(1)}@@", seg)

    def _sub(m: re.Match) -> str:
        ch = m.group(0)
        if ch in LATEX_SPECIAL:
            return LATEX_SPECIAL[ch]
        return PROSE_MATH_SYMBOLS[ch]

    escaped = SPECIAL_OR_SYM_RE.sub(_sub, seg_norm)
    return re.sub(r"@@UMATH:([\U0001D400-\U0001D7FF]+)@@", r"$\1$", escaped)


def escape_latex_prose(text: str, western_quotes: bool = False, punctuation: str = "academic") -> str:
    normalized = text.replace(r"\$", "$")
    punct_mode = "ja" if western_quotes else punctuation
    if western_quotes:
        # W1C37: keep English bibliography quotes/apostrophes/dashes in Western TeX Gyre Termes font
        normalized = (
            normalized.replace("’", "'")
            .replace("‘", "`")
            .replace("“", "``")
            .replace("”", "''")
            .replace("–", "--")
            .replace("—", "---")
        )
    out_parts: list[str] = []
    last = 0
    for m in MD_LINK_RE.finditer(normalized):
        out_parts.append(_escape_segment(normalized[last:m.start()], punctuation=punct_mode))
        lbl = _escape_segment(m.group(1), punctuation=punct_mode)
        url = (
            m.group(2)
            .replace("\\", "%5C")
            .replace("{", "%7B")
            .replace("}", "%7D")
            .replace("%", r"\%")
            .replace("#", r"\#")
        )
        out_parts.append(rf"\href{{{url}}}{{{lbl}}}")
        last = m.end()
    out_parts.append(_escape_segment(normalized[last:], punctuation=punct_mode))
    return "".join(out_parts)


_STACKED_MATH_ENV_RE = re.compile(
    r"\\begin\{(cases|dcases\*?|aligned|gathered|array|[pbvBV]?matrix)\}(?:\[[^\]]*\])?(.*?)\\end\{\1\}",
    re.S,
)


def _visual_math_len(s: str) -> int:
    """Approximate visual glyph width of a LaTeX math fragment to trigger structural line breaks."""
    from paper_ir import _split_top_level_rows

    def _collapse_stacked(m: re.Match) -> str:
        rows = _split_top_level_rows(m.group(2).strip())
        w = max((_visual_math_len(r) for r in rows), default=0)
        return "X" * w

    prev = None
    cur = s
    while cur != prev and r"\begin{" in cur:
        prev = cur
        cur = _STACKED_MATH_ENV_RE.sub(_collapse_stacked, cur)
    compact = re.sub(r"\\(?:left|right|displaystyle|textstyle|quad|qquad|,|;|!)\b", " ", cur)
    compact = re.sub(r"\\[A-Za-z]+", "X", compact)
    compact = re.sub(r"[{}^_\s]", "", compact)
    return len(compact)


def _find_top_level_additive_splits(expr: str) -> list[tuple[int, str]]:
    """Return indices of binary `+` or `-` at brace/delimiter depth 0."""
    splits: list[tuple[int, str]] = []
    brace_depth = 0
    paren_depth = 0
    left_right_depth = 0
    i = 0
    n = len(expr)
    while i < n:
        if expr.startswith(r"\left", i) and (i + 5 == n or not expr[i + 5].isalpha()):
            left_right_depth += 1
            i += 5
            continue
        if expr.startswith(r"\right", i) and (i + 6 == n or not expr[i + 6].isalpha()):
            left_right_depth = max(0, left_right_depth - 1)
            i += 6
            continue
        if expr[i] == "\\" and i + 1 < n:
            # Skip escaped delimiter like \{ or \}
            if not expr[i + 1].isalpha():
                i += 2
                continue
        ch = expr[i]
        if ch == "{":
            brace_depth += 1
        elif ch == "}":
            brace_depth = max(0, brace_depth - 1)
        elif ch in "([":
            paren_depth += 1
        elif ch in ")]":
            paren_depth = max(0, paren_depth - 1)
        elif ch in "+-" and brace_depth == 0 and paren_depth == 0 and left_right_depth == 0:
            # Ensure binary operator (never superscript/subscript like t_a^- or t_a^+=, nor unary after =/(/,)
            prev_clean = TRAILING_MATH_SPACE_RE.sub("", expr[:i])
            next_clean = expr[i + 1:].lstrip()
            if (
                prev_clean
                and prev_clean[-1] not in "=(<>[{,;:+-^_/*&|\\"
                and next_clean
                and next_clean[0] not in "=^_})]"
            ):
                splits.append((i, ch))
        i += 1
    return splits


def _wrap_rhs_additive_lines(rhs: str, target_vis_len: int = 52) -> list[str]:
    """Break a long RHS expression at top-level `+`/`-` following AMS continuation rules."""
    splits = _find_top_level_additive_splits(rhs)
    if not splits:
        return [rhs]
    # Segment RHS into terms [t0, "+ t1", "- t2", ...]
    points = [0] + [idx for idx, _ in splits] + [len(rhs)]
    terms = [rhs[points[k]:points[k + 1]].strip() for k in range(len(points) - 1)]
    lines: list[str] = []
    cur = terms[0]
    for term in terms[1:]:
        if _visual_math_len(cur + " " + term) > target_vis_len and _visual_math_len(cur) >= 16:
            lines.append(cur)
            cur = term
        else:
            cur = cur + " " + term
    if cur:
        lines.append(cur)
    return lines


def _find_top_level_equal(expr: str) -> int:
    """Return index of first top-level `=` outside braces, parens, and `\\left.. \\right`, or -1."""
    brace_d = paren_d = lr_d = 0
    i = 0
    n = len(expr)
    while i < n:
        if expr.startswith(r"\left", i) and (i + 5 == n or not expr[i + 5].isalpha()):
            lr_d += 1
            i += 5
            continue
        if expr.startswith(r"\right", i) and (i + 6 == n or not expr[i + 6].isalpha()):
            lr_d = max(0, lr_d - 1)
            i += 6
            continue
        if expr[i] == "\\" and i + 1 < n and not expr[i + 1].isalpha():
            i += 2
            continue
        ch = expr[i]
        if ch == "{":
            brace_d += 1
        elif ch == "}":
            brace_d = max(0, brace_d - 1)
        elif ch in "([":
            paren_d += 1
        elif ch in ")]":
            paren_d = max(0, paren_d - 1)
        elif ch == "=" and brace_d == 0 and paren_d == 0 and lr_d == 0:
            return i
        i += 1
    return -1


def _split_top_level_comma_clauses(expr: str) -> list[str] | None:
    """Split multi-clause equations separated by top-level `, \\quad` / `, \\qquad`."""
    brace_d = paren_d = lr_d = 0
    clauses: list[str] = []
    start = 0
    i = 0
    n = len(expr)
    while i < n:
        if expr.startswith(r"\left", i) and (i + 5 == n or not expr[i + 5].isalpha()):
            lr_d += 1
            i += 5
            continue
        if expr.startswith(r"\right", i) and (i + 6 == n or not expr[i + 6].isalpha()):
            lr_d = max(0, lr_d - 1)
            i += 6
            continue
        if expr[i] == "\\" and i + 1 < n and not expr[i + 1].isalpha():
            i += 2
            continue
        ch = expr[i]
        if ch == "{":
            brace_d += 1
        elif ch == "}":
            brace_d = max(0, brace_d - 1)
        elif ch in "([":
            paren_d += 1
        elif ch in ")]":
            paren_d = max(0, paren_d - 1)
        elif ch == "," and brace_d == 0 and paren_d == 0 and lr_d == 0:
            m_sp = re.match(r",\s*\\q?quad(?![A-Za-z])\s*", expr[i:])
            if m_sp:
                clauses.append(expr[start:i + 1].strip())
                i += m_sp.end()
                start = i
                continue
        i += 1
    if not clauses:
        return None
    tail = expr[start:].strip()
    if tail:
        clauses.append(tail)
    if 2 <= len(clauses) <= 5 and _find_top_level_equal(clauses[0]) != -1:
        return clauses
    return None


def _structural_break_equation(norm_body: str) -> str:
    """Preserve original paper splits first (W1C38); structurally break unsplit overflowing equations (W2C5, W2C6)."""
    # Case A: Already inside `\begin{aligned} ... \end{aligned}` -> preserve original splits unless a single row overflows (>70)
    m_aligned = re.fullmatch(r"\\begin\{aligned\}(\[(?:t|b|c)\])?(.*)\\end\{aligned\}", norm_body, re.S)
    if m_aligned:
        opt = m_aligned.group(1) or ""
        inner = m_aligned.group(2).strip()
        if r"\begin{" not in inner:
            raw_rows = [r.strip() for r in inner.split(r"\\") if r.strip()]
            new_rows: list[str] = []
            changed = False
            for row in raw_rows:
                if "&=" in row and _visual_math_len(row) > 70:
                    lhs, rhs = row.split("&=", 1)
                    rhs_lines = _wrap_rhs_additive_lines(rhs.strip(), target_vis_len=50)
                    if len(rhs_lines) > 1:
                        changed = True
                        new_rows.append(f"{lhs.strip()} &= {rhs_lines[0]}")
                        for cont in rhs_lines[1:]:
                            new_rows.append(rf"&\quad {cont}")
                        continue
                new_rows.append(row)
            if changed:
                return f"\\begin{{aligned}}{opt}\n" + " \\\\\n".join(new_rows) + "\n\\end{aligned}"
        return norm_body

    # Case B: Piecewise `lhs = \begin{cases} ... \end{cases}` where an individual branch expression overflows (>62)
    # Also add vertical row padding (`\\[0.55em]`) when branches contain tall `\dfrac`/`\frac` so stacked fractions never collide.
    m_cases = re.fullmatch(r"(.*?)\\begin\{cases\}(.*)\\end\{cases\}(.*)", norm_body, re.S)
    if m_cases:
        c_pre, c_inner, c_post = m_cases.group(1), m_cases.group(2).strip(), m_cases.group(3)
        if r"\begin{" not in c_inner:
            c_rows = [r.strip() for r in re.split(r"\\\\(?:\[[^\]]*\])?", c_inner) if r.strip()]
            new_c_rows: list[str] = []
            c_changed = False
            has_frac = any(r"\frac" in cr or r"\dfrac" in cr for cr in c_rows)
            for crow in c_rows:
                if "&" in crow:
                    b_expr, b_cond = crow.split("&", 1)
                    if _visual_math_len(b_expr) > 62:
                        b_lines = _wrap_rhs_additive_lines(b_expr.strip(), target_vis_len=46)
                        if len(b_lines) > 1:
                            c_changed = True
                            inner_sep = " \\\\[0.35em] &\\quad " if has_frac else " \\\\ &\\quad "
                            wrapped_branch = (
                                "\\begin{aligned}[t]&"
                                + b_lines[0]
                                + inner_sep
                                + inner_sep.join(b_lines[1:])
                                + "\\end{aligned}"
                            )
                            new_c_rows.append(f"{wrapped_branch} & {b_cond.strip()}")
                            continue
                new_c_rows.append(crow)
            if c_changed or has_frac:
                # Use \noalign{\vskip ...} instead of \\[0.55em], because TeX absorbs \\[dim] after \begin{aligned}[t]
                row_sep = " \\\\ \\noalign{\\vskip 0.45em}\n" if has_frac else " \\\\\n"
                return f"{c_pre}\\begin{{cases}}\n" + row_sep.join(new_c_rows) + f"\n\\end{{cases}}{c_post}"
        return norm_body

    # Preserve other multi-line or matrix environments untouched
    if r"\begin{" in norm_body or r"\\" in norm_body:
        return norm_body

    if _visual_math_len(norm_body) <= 68:
        return norm_body

    # First check multi-clause definitions separated by `, \quad` (e.g. `t_a^- = ..., \quad t_a^+ = ...`)
    comma_clauses = _split_top_level_comma_clauses(norm_body)
    if comma_clauses:
        aligned_rows: list[str] = []
        for cl in comma_clauses:
            ce = _find_top_level_equal(cl)
            if ce != -1:
                c_lhs = cl[:ce].strip()
                c_rhs = cl[ce + 1:].strip()
                c_rhs_lines = _wrap_rhs_additive_lines(c_rhs, target_vis_len=52) if _visual_math_len(cl) > 74 else [c_rhs]
                aligned_rows.append(f"{c_lhs} &= {c_rhs_lines[0]}")
                for cont in c_rhs_lines[1:]:
                    aligned_rows.append(rf"&\quad {cont}")
            else:
                aligned_rows.append(rf"&\quad {cl}")
        return "\\begin{aligned}[b]\n" + " \\\\\n".join(aligned_rows) + "\n\\end{aligned}"

    eq_pos = _find_top_level_equal(norm_body)
    if eq_pos != -1:
        # Keep `:=` together as the relation token rather than leaving `:` attached to lhs
        rel_tok = "="
        lhs_end = eq_pos
        if eq_pos > 0 and norm_body[eq_pos - 1] == ":":
            rel_tok = ":="
            lhs_end = eq_pos - 1
        lhs = norm_body[:lhs_end].strip()
        rhs = norm_body[eq_pos + 1:].strip()
        rhs_lines = _wrap_rhs_additive_lines(rhs, target_vis_len=52)
        if len(rhs_lines) > 1:
            if _visual_math_len(lhs) >= 24 and _visual_math_len(lhs) + _visual_math_len(rhs_lines[0]) > 64:
                out_rows = [f"&{lhs}", rf"&\quad {rel_tok} {rhs_lines[0]}"] + [rf"&\quad\quad {c}" for c in rhs_lines[1:]]
            else:
                out_rows = [f"{lhs} &{rel_tok} {rhs_lines[0]}"] + [rf"&\quad {c}" for c in rhs_lines[1:]]
            return "\\begin{aligned}[b]\n" + " \\\\\n".join(out_rows) + "\n\\end{aligned}"
        if _visual_math_len(lhs) >= 22 and _visual_math_len(rhs) >= 32:
            out_rows = [f"&{lhs}", rf"&\quad {rel_tok} {rhs}"]
            return "\\begin{aligned}[b]\n" + " \\\\\n".join(out_rows) + "\n\\end{aligned}"

    return norm_body


def _normalize_math_for_unicode_math(latex: str) -> str:
    out = latex.strip()
    if out.startswith("$$") and out.endswith("$$") and len(out) > 4:
        out = out[2:-2].strip()
    elif out.startswith("$") and out.endswith("$") and len(out) > 2:
        out = out[1:-1].strip()
    out = re.sub(r"\\tag\*?\{[^{}]*\}", "", out).strip()
    out = GREEK_GLUED_UPPER_RE.sub(r"\\\1 \2", out)
    out = re.sub(r"\n(?:[ \t]*\n)+", "\n", out)
    return out


def _plain_bookmark_math(norm: str) -> str:
    plain = (
        norm.replace(r"\leq", " <= ")
        .replace(r"\le", " <= ")
        .replace(r"\geq", " >= ")
        .replace(r"\ge", " >= ")
        .replace(r"\neq", " != ")
        .replace(r"\in", " in ")
        .replace(r"\times", " x ")
        .replace(r"\to", " -> ")
    )
    plain = re.sub(r"\\[A-Za-z]+", "", plain)
    plain = re.sub(r"[{}^_$\\&%#~]", "", plain)
    return re.sub(r"\s+", " ", plain).strip()


def inject_latex_text(
    text: str,
    doc: PaperDocument,
    allow_display: bool = True,
    in_heading: bool = False,
    punctuation: str = "academic",
) -> str:
    if allow_display and not in_heading and "⟦IM:" in text:
        lines_in = text.splitlines()
        if any(_extract_unnum_display_im(ln, doc) is not None for ln in lines_in):
            rendered_lines: list[str] = []
            for ln in lines_in:
                disp_body = _extract_unnum_display_im(ln, doc)
                if disp_body is not None:
                    rendered_lines.append(_render_display_eq_tex(disp_body, "unnum_"))
                else:
                    rendered_lines.append(
                        inject_latex_text(ln, doc, allow_display=True, in_heading=False, punctuation=punctuation)
                    )
            return "\n".join(rendered_lines)

    parts = TOKEN_SPLIT_RE.split(text)
    out: list[str] = []
    for piece in parts:
        if not piece:
            continue
        em = EQ_RE.fullmatch(piece)
        if em:
            num = em.group(1)
            body = doc.equations.get(num)
            if not body:
                out.append(piece)
            elif allow_display and not in_heading:
                out.append(_render_display_eq_tex(body, num, doc.equation_row_tags.get(num)))
            else:
                norm = _normalize_math_for_unicode_math(body).replace("\n", " ")
                math_tex = f"${norm}\\;({escape_latex_prose(num, punctuation='ja')})$"
                if in_heading:
                    out.append(rf"\texorpdfstring{{{math_tex}}}{{{_plain_bookmark_math(norm)}}}")
                else:
                    out.append(math_tex)
            continue
        im = IM_RE.fullmatch(piece)
        if im:
            key = im.group(1)
            body = doc.inline_math.get(key)
            if not body:
                out.append(piece)
            else:
                norm = _normalize_math_for_unicode_math(body)
                if in_heading:
                    out.append(rf"\texorpdfstring{{${norm}$}}{{{_plain_bookmark_math(norm)}}}")
                else:
                    out.append(f"${norm}$")
            continue
        seg_tex = escape_latex_prose(piece, punctuation=punctuation)
        if in_heading and "$" in seg_tex:
            # Protect any `$math$` emitted by PROSE_MATH_SYMBOLS inside headings from hyperref bookmark expansion
            seg_tex = re.sub(
                r"\$([^$]+)\$",
                lambda m: rf"\texorpdfstring{{${m.group(1)}$}}{{{'-' if m.group(1).strip() == '-' else ''}}}",
                seg_tex,
            )
        out.append(seg_tex)
    return "".join(out)


def _align_row_visual_len(row: str) -> int:
    base = _visual_math_len(row)
    extra = (
        4 * len(re.findall(r"\\begin\{d?cases\*?\}", row))
        + 4 * row.count("&&")
        + 2 * len(re.findall(r"\\quad(?![A-Za-z])", row))
        + 4 * len(re.findall(r"\\qquad(?![A-Za-z])", row))
    )
    return base + extra


def _format_display_equation(norm_body: str, eq_num: str, row_tags: list[str] | None = None) -> str:
    if row_tags and any(row_tags):
        unwrapped = unwrap_outer_multirow(norm_body)
        if unwrapped is not None and len(unwrapped[1]) == len(row_tags):
            inner_env, rows = unwrapped
            outer_env = "gather" if inner_env == "gathered" else "align"
            max_v = max((_align_row_visual_len(r) for r in rows), default=0)
            if max_v <= 84:
                tagged_rows = [
                    f"{row} \\tag{{{escape_latex_prose(tag, punctuation='ja')}}}" if tag else f"{row} \\notag"
                    for row, tag in zip(rows, row_tags)
                ]
                env_tex = f"\\begin{{{outer_env}}}\n" + " \\\\\n".join(tagged_rows) + f"\n\\end{{{outer_env}}}"
                if max_v > 80:
                    return "{\\footnotesize\n" + env_tex + "\n}"
                return "{\\small\n" + env_tex + "\n}" if max_v > 66 else env_tex
            tagged_rows = [
                f"{row} \\qquad \\text{{({escape_latex_prose(tag, punctuation='ja')})}}" if tag else row
                for row, tag in zip(rows, row_tags)
            ]
            inner_tex = f"\\begin{{{inner_env}}}\n" + " \\\\\n".join(tagged_rows) + f"\n\\end{{{inner_env}}}"
            return (
                "\\begin{equation*}\n"
                "\\begin{adjustbox}{max width=0.96\\linewidth}\n"
                "$\\displaystyle " + inner_tex + "$\n"
                "\\end{adjustbox}\n"
                "\\end{equation*}"
            )
    if eq_num.startswith("unnum_"):
        return (
            "\\begin{equation*}\n"
            "\\begin{adjustbox}{max width=0.90\\linewidth}\n"
            "$\\displaystyle " + norm_body + "$\n"
            "\\end{adjustbox}\n"
            "\\end{equation*}"
        )
    tag_escaped = escape_latex_prose(eq_num)
    return (
        "\\begin{equation}\\tag{" + tag_escaped + "}\n"
        "\\begin{adjustbox}{max width=0.90\\linewidth}\n"
        "$\\displaystyle " + norm_body + "$\n"
        "\\end{adjustbox}\n"
        "\\end{equation}"
    )


_CELL_MATH_ONLY_RE = re.compile(
    r"\\begin\{(equation\*?|align\*?|gather\*?|multline\*?)\}[\s\S]*?\\end\{\1\}"
    r"|\$\$[\s\S]*?\$\$"
    r"|(?<!\\)\$(?:\\.|[^$\\])+\$"
)


def _bold_cell(cell: str) -> str:
    """Markdown `**bold**` left in a (already escaped) table cell -> \\textbf{}, leaving `$math$` untouched."""
    saved: list[str] = []

    def _stash(m: re.Match) -> str:
        idx = len(saved)
        saved.append(m.group(0))
        return f"\x00MATH{idx}\x00"

    masked = _CELL_MATH_ONLY_RE.sub(_stash, cell)
    bolded = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", lambda bm: "\\textbf{" + bm.group(1) + "}", masked)
    for idx, orig in enumerate(saved):
        bolded = bolded.replace(f"\x00MATH{idx}\x00", orig)
    return bolded


def _replace_nonbody_fn_markers(rendered_tex: str, doc: PaperDocument, *, in_heading: bool = False) -> str:
    """Turn `[^n]` markers inside floats, headings, or abstract boxes into `\\textsuperscript{[n]}`."""
    def _sub(m: re.Match) -> str:
        num = m.group(1)
        if num not in doc.footnotes:
            return m.group(0)
        sup = rf"\textsuperscript{{[{num}]}}"
        return rf"\texorpdfstring{{{sup}}}{{[{num}]}}" if in_heading else sup

    return re.sub(r"\[(?:\^|\\textasciicircum\{\})(\d{1,3})\]", _sub, rendered_tex)


def _render_latex_table(table: TableData, doc: PaperDocument, two_column: bool, punctuation: str = "academic") -> str:
    orig_rows = table.rows_ja
    if not orig_rows:
        return ""
    rows, was_transposed = maybe_transpose_wide_table(orig_rows)
    ncol = max(len(r) for r in rows)
    env = "table*" if (two_column and ncol >= 5) else "table"
    col_spec = "l" + "l" * (ncol - 1) if ncol <= 4 else ("l" + "c" * (ncol - 1))

    max_cell_len = max((len(c) for r in rows for c in r), default=0)
    header_len = sum(len(c) for c in rows[0]) if rows else 0
    use_tabularx = (2 <= ncol <= 4 and max_cell_len > 34) or (5 <= ncol <= 6 and header_len > 55)

    # W1C19 & W1C34: table text smaller than body, explicit \belowcaptionskip above toprule, generous row padding
    lines: list[str] = [
        f"\\begin{{{env}}}[htbp]",
        "\\centering",
        "\\footnotesize" if (5 <= ncol <= 6 and header_len > 55) else "\\small",
        "\\setlength{\\abovecaptionskip}{0pt}",
        "\\setlength{\\belowcaptionskip}{0.6\\zw}",
        "\\renewcommand{\\arraystretch}{1.18}",
    ]
    if table.caption:
        cap = _replace_nonbody_fn_markers(
            inject_latex_text(table.caption, doc, allow_display=False, punctuation=punctuation).strip(), doc
        )
        lines.append(f"\\caption*{{{cap}}}")
    else:
        lines.append(f"\\caption*{{表 {escape_latex_prose(table.key, punctuation='ja')}}}")

    if use_tabularx:
        if ncol <= 4:
            if ncol == 2:
                x_spec = "lX"
            else:  # give every long column a wrapping X so one column is never squeezed to a few characters
                wide = [max((len(r[i]) for r in rows if i < len(r)), default=0) > 24 for i in range(ncol)]
                wide[-1] = wide[-1] or not any(wide)
                x_spec = "".join(r">{\raggedright\arraybackslash}X" if w else "l" for w in wide)
        else:
            x_spec = r">{\raggedright\arraybackslash}X" + r">{\centering\arraybackslash}X" * (ncol - 1)
        lines.append("\\begin{adjustbox}{max totalheight=0.82\\textheight}")
        lines.append("\\begin{minipage}{\\linewidth}")
        lines.append(f"\\begin{{tabularx}}{{\\linewidth}}{{{x_spec}}}")
    else:
        lines.append("\\begin{adjustbox}{max size={\\linewidth}{0.82\\textheight}}")
        lines.append(f"\\begin{{tabular}}{{{col_spec}}}")

    lines.append("\\toprule")
    for r_idx, row in enumerate(rows):
        padded = list(row) + [""] * (ncol - len(row))
        cells = [
            _replace_nonbody_fn_markers(
                _bold_cell(inject_latex_text(c.strip(), doc, allow_display=False, punctuation=punctuation).replace("\n", " ")),
                doc,
            )
            for c in padded
        ]
        lines.append(" & ".join(cells) + r" \\")
        if r_idx == 0:
            lines.append("\\midrule")
    lines.append("\\bottomrule")

    if use_tabularx:
        lines.append("\\end{tabularx}")
        lines.append("\\end{minipage}")
        lines.append("\\end{adjustbox}")
    else:
        lines.append("\\end{tabular}")
        lines.append("\\end{adjustbox}")

    if table.image:
        img_name = Path(table.image).name
        lines.append("\\vspace{0.5em}")
        lines.append(f"\\includegraphics[max width=0.95\\linewidth]{{figures/{img_name}}}")

    lines.append(f"\\end{{{env}}}")
    return "\n".join(lines)


def validate_rendered_latex(tex_source: str, doc: PaperDocument) -> list[str]:
    problems: list[str] = []
    if doc.missing_assets:
        problems.append(f"missing assets: {doc.missing_assets}")
    if doc.unreferenced_parts:
        problems.append(f"unreferenced ja/parts: {doc.unreferenced_parts}")
    non_ref_part = tex_source.split(r"\section{参考文献}", 1)[0]
    leaked = re.findall(r"⟦[^⟧\n]{1,40}⟧", non_ref_part)
    if leaked:
        problems.append(f"unresolved placeholders in LaTeX: {leaked[:10]}")
    if hit := unsafe_tex(tex_source):
        problems.append(f"unsafe TeX primitive in rendered output: {hit}")
    return problems


def _is_continuation_after_eq(next_blk: Block | None, doc: PaperDocument | None = None) -> bool:
    if next_blk is None or next_blk.kind != "paragraph":
        return False
    if doc is not None and _extract_unnum_display_im(next_blk.text, doc) is not None:
        return False
    return CONTINUATION_AFTER_EQ_RE.match(next_blk.text.strip()) is not None


def _is_display_eq_block(blk: Block | None, doc: PaperDocument) -> bool:
    if blk is None:
        return False
    if blk.kind == "display_eq":
        return True
    return blk.kind == "paragraph" and _extract_unnum_display_im(blk.text, doc) is not None


def _introduces_display_eq(prev_blk: Block | None) -> bool:
    if prev_blk is None or prev_blk.kind != "paragraph":
        return False
    s = prev_blk.text.strip()
    if s.endswith(("：", ":", "、", ",")):
        return True
    if re.search(r"(?:次のとおりである|以下のように|次のように|次式で|以下で|で表される|で与えられる|を満たす)[。．.]?$", s):
        return True
    return False


def render_latex_document(
    doc: PaperDocument,
    columns: int = 1,
    fontsize_pt: float = 9.25,
    punctuation: str = "academic",
) -> str:
    two_col = (columns == 2)
    # At 9.25pt Western * 0.92 = 8.51pt (12Q Japanese academic journal standard), 42zw = 125.6mm (~38 Japanese chars + inline math)
    line_zw = 42 if fontsize_pt <= 9.5 else (40 if fontsize_pt <= 10.0 else 38)
    jlreq_opts = (
        f"lualatex,paper=a4,article,twocolumn,fontsize={min(fontsize_pt, 9.0):.2f}pt,jafontscale=0.92,column_gap=2zw,baselineskip=1.68zw"
        if two_col
        else f"lualatex,paper=a4,article,fontsize={fontsize_pt:.2f}pt,jafontscale=0.92,line_length={line_zw}zw,baselineskip=1.72zw"
    )

    preamble = rf"""\documentclass[{jlreq_opts}]{{jlreq}}
\usepackage{{mathtools}}
\usepackage{{amsthm}}
\usepackage{{unicode-math}}
\setmainfont{{TeX Gyre Termes}}
\setmathfont{{TeX Gyre Termes Math}}
% No OpenType math font here has U+03DD: take digamma from the AMS msbm font.
\AtBeginDocument{{\renewcommand{{\digamma}}{{\mathord{{\text{{\usefont{{U}}{{msb}}{{m}}{{n}}\symbol{{"7A}}}}}}}}}}
\usepackage[haranoaji,deluxe,match]{{luatexja-preset}}
\ltjsetparameter{{jacharrange={{-2}}}}
\usepackage{{booktabs}}
\usepackage{{tabularx}}
\usepackage{{multirow}}
\usepackage[export]{{adjustbox}}
\usepackage{{graphicx}}
\usepackage{{float}}
\usepackage{{caption}}
\usepackage{{enumitem}}
\usepackage[dvipsnames]{{xcolor}}
\usepackage[unicode,hypertexnames=false,colorlinks=true,linkcolor=MidnightBlue,citecolor=MidnightBlue,urlcolor=MidnightBlue]{{hyperref}}

\setcounter{{secnumdepth}}{{0}}
\ModifyHeading{{section}}{{font={{\normalsize\sffamily\gtfamily\bfseries}},lines=2}}
\ModifyHeading{{subsection}}{{font={{\normalsize\sffamily\gtfamily\bfseries}},lines=2}}
\ModifyHeading{{subsubsection}}{{font={{\normalsize\sffamily\gtfamily\bfseries}},lines=1,before_lines=1}}

\newtheoremstyle{{jaacademic}}
  {{0.65\baselineskip}}
  {{0.65\baselineskip}}
  {{\normalfont}}
  {{}}
  {{\sffamily\gtfamily\bfseries}}
  {{}}
  {{0.6\zw}}
  {{}}
\theoremstyle{{jaacademic}}
\newtheorem*{{jathm}}{{}}

\providecommand{{\bm}}[1]{{\symbfit{{#1}}}}
\providecommand{{\boldsymbol}}[1]{{\symbfit{{#1}}}}
\providecommand{{\square}}{{\mdlgwhtsquare}}
\providecommand{{\blacksquare}}{{\mdlgblksquare}}
\providecommand{{\varnothing}}{{\emptyset}}
\providecommand{{\lt}}{{<}}
\providecommand{{\gt}}{{>}}
\providecommand{{\argmax}}{{\operatorname*{{argmax}}}}
\providecommand{{\argmin}}{{\operatorname*{{argmin}}}}

\sloppy
"""

    title_ja = _replace_nonbody_fn_markers(
        inject_latex_text(doc.title_ja, doc, allow_display=False, punctuation=punctuation), doc
    )
    title_en = escape_latex_prose(doc.title_en, western_quotes=True) if doc.title_en else ""
    authors_str = escape_latex_prose(doc.authors + (f" ({doc.year})" if doc.year else ""), western_quotes=True) if doc.authors else ""
    citation_str = escape_latex_prose(doc.citation, western_quotes=True) if doc.citation else ""

    macros_tex = doc.root / "rebuild/macros.tex"
    if macros_tex.is_file():
        preamble += "\n" + macros_tex.read_text(encoding="utf-8-sig")
    header_block = [preamble, r"\begin{document}"]
    if two_col:
        header_block.append(r"\twocolumn[\begin{@twocolumnfalse}")

    header_block.append(r"\begin{center}")
    if citation_str:
        header_block.append(r"{\footnotesize\color{gray} " + citation_str + r"\par}\vspace{0.55\baselineskip}")
    header_block.append(r"{\large\sffamily\gtfamily\bfseries " + title_ja + r"\par}")
    if title_en:
        header_block.append(r"\vspace{0.3\baselineskip}{\small\itshape " + title_en + r"\par}")
    if authors_str:
        header_block.append(r"\vspace{0.4\baselineskip}{\small " + authors_str + r"\par}")
    header_block.append(r"\end{center}")

    if doc.abstract_blocks:
        header_block.append(r"\vspace{0.3\baselineskip}\begin{center}")
        header_block.append(r"\begin{minipage}{0.92\linewidth}")
        header_block.append(r"\hrule height 0.5pt\vspace{0.55\baselineskip}")
        header_block.append(r"{\small\noindent{\sffamily\gtfamily\bfseries 要旨}\hspace{0.75\zw}")
        abs_texts = [b.text for b in doc.abstract_blocks if b.text.strip()]
        abs_texts[:1] = [strip_abstract_label(t) for t in abs_texts[:1]]
        abs_paras = [
            _replace_nonbody_fn_markers(
                inject_latex_text(t, doc, allow_display=False, punctuation=punctuation).strip(), doc
            )
            for t in abs_texts
        ]
        header_block.append("\n\n".join(abs_paras))
        header_block.append(r"\par}\vspace{0.55\baselineskip}\hrule height 0.5pt")
        header_block.append(r"\end{minipage}\end{center}\vspace{0.7\baselineskip}")
    else:
        header_block.append(r"\vspace{0.5\baselineskip}\hrule height 0.5pt\vspace{0.8\baselineskip}")

    if two_col:
        header_block.append(r"\end{@twocolumnfalse}]")

    emitted_fns: set[str] = set()
    visible_blocks = [b for b in doc.body_blocks if b.kind != "footnote"]
    caret_fn_nums = collect_caret_footnote_nums(doc)

    def attach_inline_footnotes(rendered_prose: str) -> str:
        def repl(m: re.Match) -> str:
            has_caret = bool(m.group(1))
            num = m.group(2)
            if not has_caret and num in caret_fn_nums:
                return m.group(0)
            if num in doc.footnotes and num not in emitted_fns:
                emitted_fns.add(num)
                fn_body = inject_latex_text(doc.footnotes[num], doc, allow_display=False, punctuation=punctuation).strip()
                if num.isdigit():
                    return rf"\footnote[{int(num)}]{{{fn_body}}}"
                return rf"\footnote{{[{num}] {fn_body}}}"
            if has_caret and num in doc.footnotes and num.isdigit():
                return rf"\footnotemark[{int(num)}]"
            return m.group(0)
        return re.sub(r"\[(\^|\\textasciicircum\{\})?(\d{1,3})\]", repl, rendered_prose)

    # Filter non-footnote body blocks and assemble with continuation-aware spacing (W1C12, W1C22)
    body_chunks: list[str] = []

    for idx, blk in enumerate(visible_blocks):
        prev_blk = visible_blocks[idx - 1] if idx > 0 else None
        next_blk = visible_blocks[idx + 1] if idx + 1 < len(visible_blocks) else None

        if blk.kind == "heading":
            cmd = {2: "section", 3: "subsection", 4: "subsubsection"}.get(blk.level, "section")
            htxt = _replace_nonbody_fn_markers(
                inject_latex_text(blk.text, doc, allow_display=False, in_heading=True, punctuation=punctuation).strip().replace("\n", " "),
                doc,
                in_heading=True,
            )
            body_chunks.append(f"\n\n\\{cmd}{{{htxt}}}\n\n")
        elif blk.kind == "display_eq" and blk.eq_num:
            raw_eq = doc.equations.get(blk.eq_num)
            if raw_eq:
                eq_tex = _render_display_eq_tex(raw_eq, blk.eq_num, doc.equation_row_tags.get(blk.eq_num))
            else:
                eq_tex = f"⟦EQ:{blk.eq_num}⟧"
            lead_sep = "\n" if _introduces_display_eq(prev_blk) else "\n\n"
            trail_sep = "\n" if _is_continuation_after_eq(next_blk, doc) else "\n\n"
            body_chunks.append(f"{lead_sep}{eq_tex}{trail_sep}")
        elif blk.kind == "paragraph" and (unnum_disp := _extract_unnum_display_im(blk.text, doc)) is not None:
            eq_tex = _render_display_eq_tex(unnum_disp, "unnum_")
            lead_sep = "\n" if _introduces_display_eq(prev_blk) else "\n\n"
            trail_sep = "\n" if _is_continuation_after_eq(next_blk, doc) else "\n\n"
            body_chunks.append(f"{lead_sep}{eq_tex}{trail_sep}")
        elif blk.kind == "table" and blk.asset_key:
            tbl = doc.tables.get(blk.asset_key)
            if tbl:
                body_chunks.append("\n\n" + _render_latex_table(tbl, doc, two_col, punctuation=punctuation) + "\n\n")
        elif blk.kind == "figure" and blk.asset_key:
            fig = doc.figures.get(blk.asset_key)
            if fig:
                f_env = "figure*" if two_col else "figure"
                fig_name = fig.abs_path.name
                flines = [
                    f"\\begin{{{f_env}}}[htbp]",
                    r"\centering",
                    r"\setlength{\abovecaptionskip}{0.6\zw}",
                    r"\setlength{\belowcaptionskip}{0pt}",
                    rf"\includegraphics[max width=0.92\linewidth,max height=0.45\textheight]{{figures/{fig_name}}}",
                ]
                if fig.caption:
                    cap = _replace_nonbody_fn_markers(
                        inject_latex_text(fig.caption, doc, allow_display=False, punctuation=punctuation).strip(), doc
                    )
                    flines.append(rf"{{\small\caption*{{{cap}}}}}")
                flines.append(f"\\end{{{f_env}}}")
                body_chunks.append("\n\n" + "\n".join(flines) + "\n\n")
        elif blk.kind == "caption":
            cap = _replace_nonbody_fn_markers(
                inject_latex_text(blk.text, doc, allow_display=False, punctuation=punctuation).strip(), doc
            )
            body_chunks.append(f"\n\n\\begin{{quote}}\\small {cap}\\end{{quote}}\n\n")
        elif blk.kind == "theorem":
            # Upright Japanese theorem block via amsthm/paragraph header (W2C12)
            raw_t = blk.text.strip()
            head_lbl = ""
            rest = ""
            unlabelled = strip_theorem_label(blk.label_title or "", raw_t)
            if unlabelled != raw_t:
                head_lbl, rest = blk.label_title, unlabelled
            elif blk.label_title and raw_t.startswith(blk.label_title):
                head_lbl = blk.label_title
                rest = raw_t[len(blk.label_title):].lstrip(" .．:：　")
            else:
                mh = THEOREM_HEAD_RE.match(raw_t)
                if mh:
                    head_lbl = mh.group(1).strip()
                    rest = mh.group(2).strip()
            if head_lbl and rest:
                t_body = _format_theorem_inline_items(
                    attach_inline_footnotes(inject_latex_text(rest, doc, allow_display=True, punctuation=punctuation).strip())
                )
                lbl_tex = inject_latex_text(head_lbl, doc, allow_display=False, punctuation=punctuation).strip()
                body_chunks.append(
                    f"\n\n\\par\\vspace{{0.6\\baselineskip}}\\noindent{{\\sffamily\\gtfamily\\bfseries {lbl_tex}}}\\hspace{{0.6\\zw}}{t_body}\\par\\vspace{{0.6\\baselineskip}}\n\n"
                )
            else:
                t_body = _format_theorem_inline_items(
                    attach_inline_footnotes(inject_latex_text(raw_t, doc, allow_display=True, punctuation=punctuation).strip())
                )
                body_chunks.append(f"\n\n\\begin{{jathm}}{t_body}\\end{{jathm}}\n\n")
        elif blk.kind == "proof":
            cleaned_prf = TRAILING_QED_RE.sub("", blk.text.strip())
            cleaned_prf = re.sub(r"^証明\s*[.．:：。]?\s*", "", cleaned_prf)
            rendered_prf = inject_latex_text(cleaned_prf, doc, allow_display=True, punctuation=punctuation).strip()
            rendered_prf = re.sub(
                r"(?:\s*\$(?:\\square|\\mdlgwhtsquare|\\blacksquare|\\mdlgblksquare|\\qed)\$\s*)+([.．。]?)$",
                r"\1",
                rendered_prf,
            ).strip()
            rendered_prf = re.sub(r"([.．。])[.．。]+$", r"\1", rendered_prf)
            p_body = _format_theorem_inline_items(attach_inline_footnotes(rendered_prf))
            body_chunks.append(f"\n\n\\begin{{proof}}[\\text{{\\sffamily\\gtfamily\\bfseries 証明}}]{p_body}\\end{{proof}}\n\n")
        else:
            body = attach_inline_footnotes(inject_latex_text(blk.text, doc, allow_display=True, punctuation=punctuation).strip())
            # If preceded directly by display_eq continuation, do not emit leading blank line
            if _is_display_eq_block(prev_blk, doc) and _is_continuation_after_eq(blk, doc):
                body_chunks.append(body)
            else:
                body_chunks.append("\n\n" + body)

    tail_lines: list[str] = []
    remaining_fns = [
        (k, v) for k, v in sorted(doc.footnotes.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 999)
        if k not in emitted_fns
    ]
    if remaining_fns:
        tail_lines.append(r"\section{注記}")
        tail_lines.append(r"\begin{itemize}[leftmargin=2em]")
        for num, ftext in remaining_fns:
            fbody = inject_latex_text(ftext, doc, allow_display=False, punctuation=punctuation).strip()
            tail_lines.append(rf"\item[{{\sffamily\gtfamily\bfseries [{num}]}}] {fbody}")
        tail_lines.append(r"\end{itemize}")

    abbreviations = abbreviation_entries(doc.root)
    if abbreviations:
        tail_lines.append(r"\section{略語・英語表記一覧}")
        tail_lines.append(r"\begin{itemize}[leftmargin=2em]")
        for en, ja in abbreviations:
            tail_lines.append(rf"\item {escape_latex_prose(en, punctuation=punctuation)}：{escape_latex_prose(ja, punctuation=punctuation)}")
        tail_lines.append(r"\end{itemize}")

    if doc.reference_blocks:
        # Flush trailing floats (e.g., end-of-paper nomenclature tables) before References so they never split the bibliography
        if any(b.kind in ("table", "figure") for b in visible_blocks[-4:]):
            tail_lines.append(r"\clearpage")
        tail_lines.append(r"\section{参考文献}")
        tail_lines.append(r"{\small\begin{list}{}{\setlength{\leftmargin}{1.6em}\setlength{\itemindent}{-1.6em}\setlength{\itemsep}{0.25\baselineskip}\setlength{\parsep}{0pt}}")
        for rblk in doc.reference_blocks:
            rtxt = escape_latex_prose(rblk.text.strip(), western_quotes=True)
            # \relax: a leading "[1]" must be printed, not read as the optional argument of \item
            tail_lines.append(rf"\item\relax {rtxt}")
        tail_lines.append(r"\end{list}}")

    tail_lines.append(r"\end{document}")

    assembled_body = re.sub(r"\n{3,}", "\n\n", "".join(body_chunks)).strip()
    tex_out = "\n\n".join(header_block + [assembled_body] + tail_lines) + "\n"
    problems = validate_rendered_latex(tex_out, doc)
    if problems:
        raise ValueError(f"LaTeX validation failed for {doc.paper_id}: {'; '.join(problems)}")
    return tex_out


def compile_latex_bundle(
    doc: PaperDocument,
    build_dir: Path,
    columns: int = 1,
    fontsize_pt: float = 9.25,
    punctuation: str = "academic",
    timeout_sec: int | None = None,
) -> CompileReport:
    build_dir.mkdir(parents=True, exist_ok=True)
    tex_path = build_dir / "paper.ja.tex"
    tex_source = render_latex_document(doc, columns=columns, fontsize_pt=fontsize_pt, punctuation=punctuation)
    if hit := unsafe_tex(tex_source):
        raise ValueError(f"LaTeX validation failed for {doc.paper_id}: unsafe TeX primitive in rendered output: {hit}")
    tex_path.write_text(tex_source, encoding="utf-8", newline="\n")

    fig_stage = build_dir / "figures"
    if doc.figures or any(t.image for t in doc.tables.values()):
        fig_stage.mkdir(exist_ok=True)
    for fig in doc.figures.values():
        if fig.abs_path.is_file():
            dst = fig_stage / fig.abs_path.name
            if not dst.exists() or dst.resolve() != fig.abs_path.resolve():
                shutil.copy2(fig.abs_path, dst)
    for tbl in doc.tables.values():
        if tbl.image:
            src_img = doc.root / tbl.image
            if src_img.is_file():
                dst = fig_stage / src_img.name
                if not dst.exists() or dst.resolve() != src_img.resolve():
                    shutil.copy2(src_img, dst)

    lualatex = find_lualatex()
    if lualatex is None:
        return CompileReport(
            ok=False,
            pdf_path=None,
            tex_path=tex_path,
            log_path=None,
            errors=["lualatex binary not found (install TinyTeX or set LUALATEX_BIN)"],
            missing_chars=[],
            overfull_boxes=0,
            undefined_refs=0,
        )

    cmd = [
        str(lualatex),
        "--no-shell-escape",
        "--interaction=nonstopmode",
        "--halt-on-error",
        "paper.ja.tex",
    ]
    env = platform_config.tex_env(lualatex)

    if timeout_sec is None:
        try:
            timeout_sec = int(os.environ.get("PAPER_JA_LATEX_TIMEOUT", "") or 300)
        except ValueError:
            timeout_sec = 300
    proc = None
    for _ in range(2):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(build_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            return CompileReport(
                ok=False, pdf_path=None, tex_path=tex_path, log_path=None,
                errors=[f"lualatex timed out after {timeout_sec}s (raise PAPER_JA_LATEX_TIMEOUT)"],
                missing_chars=[], overfull_boxes=0, undefined_refs=0,
            )
        if proc.returncode != 0:
            break

    log_path = build_dir / "paper.ja.log"
    pdf_path = build_dir / "paper.ja.pdf"
    errors: list[str] = []
    missing_chars: list[str] = []
    overfull = 0
    undef_refs = 0

    if log_path.is_file():
        for ln in log_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            if ln.startswith("! "):
                errors.append(ln)
            elif "Missing character: There is no " in ln:
                missing_chars.append(ln.strip())
            elif "Overfull \\hbox" in ln or "Overfull \\vbox" in ln:
                overfull += 1
            elif "Reference `" in ln and " undefined " in ln:
                undef_refs += 1

    for ext in (".aux", ".out", ".toc"):
        aux = build_dir / f"paper.ja{ext}"
        aux.unlink(missing_ok=True)

    ok = (
        proc is not None
        and proc.returncode == 0
        and pdf_path.is_file()
        and not errors
        and not missing_chars
    )
    return CompileReport(
        ok=ok,
        pdf_path=pdf_path if pdf_path.is_file() else None,
        tex_path=tex_path,
        log_path=log_path if log_path.is_file() else None,
        errors=errors + ([f"Missing characters ({len(missing_chars)}): {missing_chars[:3]}"] if missing_chars else []),
        missing_chars=missing_chars,
        overfull_boxes=overfull,
        undefined_refs=undef_refs,
    )
