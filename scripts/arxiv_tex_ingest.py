#!/usr/bin/env python3
"""Path T (Phase 1): Direct LaTeX (.tex) source ingestion into Paper IR.

Fixes incorporated from Opus 5.6 code review (M9):
- Preserves any body text appearing before the first `\\section` command instead of dropping it.
- Counts numbered rows accurately inside multi-line `align` / `gather` / `eqnarray` environments
  (respecting `\\nonumber` / `\\notag` / `\\tag{...}`) so subsequent equation numbers never drift.
- Protects theorem/proof environments before splitting paragraphs so display equations inside a
  theorem stay inside the theorem block instead of splitting it apart.
- Converts `\\cite` / `\\citet` / `\\citep` and `itemize` / `enumerate` lists cleanly.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys


COMMENT_RE = re.compile(r"(?<!\\)%[^\n]*")
INPUT_RE = re.compile(r"\\(?:input|include)\s*\{([^{}]+)\}")
DISPLAY_ENVS = (
    "equation", "equation*", "align", "align*", "gather", "gather*",
    "multline", "multline*", "eqnarray", "eqnarray*",
)
MULTIROW_NUMBERED_ENVS = ("align", "gather", "eqnarray")
THM_ENVS = {
    "theorem": "定理",
    "proposition": "命題",
    "lemma": "補題",
    "corollary": "系",
    "assumption": "仮定",
    "definition": "定義",
    "remark": "注",
    "example": "例",
}


def strip_comments(tex: str) -> str:
    return COMMENT_RE.sub("", tex)


def expand_inputs(main_tex: Path, max_depth: int = 8) -> str:
    root_dir = main_tex.parent.resolve()

    def _read_rec(path: Path, depth: int) -> str:
        if depth > max_depth:
            return ""
        content = strip_comments(path.read_text(encoding="utf-8", errors="replace"))

        def _repl(m: re.Match) -> str:
            rel = m.group(1).strip()
            cand = root_dir / rel
            if not cand.suffix:
                cand = cand.with_suffix(".tex")
            cand_resolved = cand.resolve()
            if not str(cand_resolved).startswith(str(root_dir)) or not cand_resolved.is_file():
                return m.group(0)
            return _read_rec(cand_resolved, depth + 1)

        return INPUT_RE.sub(_repl, content)

    return _read_rec(main_tex.resolve(), 0)


def extract_document_body(tex: str) -> tuple[str, str]:
    m_begin = re.search(r"\\begin\{document\}", tex)
    m_end = re.search(r"\\end\{document\}", tex)
    if not m_begin:
        return "", tex
    preamble = tex[:m_begin.start()]
    body = tex[m_begin.end(): m_end.start() if m_end else len(tex)]
    return preamble, body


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
            # Skip optional spacing like \\[4pt]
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


def ingest_tex_to_paper(main_tex: Path, paper_dir: Path) -> dict:
    expanded = expand_inputs(main_tex)
    _, body = extract_document_body(expanded)

    title_m = re.search(r"\\title(?:\[[^\]]*\])?\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", expanded, re.S)
    raw_title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else paper_dir.name

    abs_m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", body, re.S)
    abstract_tex = abs_m.group(1).strip() if abs_m else ""
    if abs_m:
        body = body[:abs_m.start()] + body[abs_m.end():]

    equations: dict[str, str] = {}
    inline_math: dict[str, str] = {}
    im_by_tex: dict[str, str] = {}
    label_to_eqnum: dict[str, str] = {}
    eq_counter = 0

    def reg_im(latex_str: str) -> str:
        clean = latex_str.strip()
        if not clean:
            return ""
        if clean not in im_by_tex:
            key = f"{len(im_by_tex) + 1:04d}"
            im_by_tex[clean] = key
            inline_math[key] = clean
        return f"⟦IM:{im_by_tex[clean]}⟧"

    def reg_eq(env_name: str, inner: str, inline_context: bool = False) -> str:
        nonlocal eq_counter
        clean = inner.strip()
        if env_name.endswith("*"):
            clean_no_lbl = re.sub(r"\\label\{[^{}]+\}", "", clean).strip()
            tok = reg_im(rf"\displaystyle {clean_no_lbl}")
            return f" {tok} " if inline_context else f"\n\n{tok}\n\n"

        # Multi-row numbered align/gather: assign numbers to every non-\nonumber row (fixes M9)
        if env_name in MULTIROW_NUMBERED_ENVS:
            rows = _split_top_level_rows(clean)
            if len(rows) > 1:
                row_nums: list[str] = []
                cleaned_rows: list[str] = []
                for r in rows:
                    r_labels = re.findall(r"\\label\{([^{}]+)\}", r)
                    has_nonum = bool(re.search(r"\\(?:nonumber|notag)\b", r))
                    r_clean = re.sub(r"\\(?:label\{[^{}]+\}|nonumber\b|notag\b)", "", r).strip()
                    t_m = re.search(r"\\tag\*?\{([^{}]+)\}", r_clean)
                    if t_m:
                        num = t_m.group(1).strip()
                        r_clean = re.sub(r"\\tag\*?\{[^{}]+\}", "", r_clean).strip()
                        row_nums.append(num)
                    elif not has_nonum and r_clean:
                        eq_counter += 1
                        num = str(eq_counter)
                        row_nums.append(num)
                    else:
                        num = ""
                    for lb in r_labels:
                        if num:
                            label_to_eqnum[lb] = num
                    cleaned_rows.append(r_clean)

                wrap = "aligned" if env_name in ("align", "eqnarray") else "gathered"
                combined_tex = f"\\begin{{{wrap}}}\n" + " \\\\\n".join(cleaned_rows) + f"\n\\end{{{wrap}}}"
                tag_key = f"{row_nums[0]}-{row_nums[-1]}" if len(row_nums) > 1 else (row_nums[0] if row_nums else f"u{len(equations)+1}")
                equations[tag_key] = combined_tex
                tok = f"⟦EQ:{tag_key}⟧"
                return f"\n{tok}\n" if inline_context else f"\n\n{tok}\n\n"

        labels = re.findall(r"\\label\{([^{}]+)\}", clean)
        clean_no_lbl = re.sub(r"\\(?:label\{[^{}]+\}|nonumber\b|notag\b)", "", clean).strip()
        tag_m = re.search(r"\\tag\*?\{([^{}]+)\}", clean_no_lbl)
        if tag_m:
            num = tag_m.group(1).strip()
            clean_no_lbl = re.sub(r"\\tag\*?\{[^{}]+\}", "", clean_no_lbl).strip()
        else:
            eq_counter += 1
            num = str(eq_counter)
        if env_name.startswith("align") or env_name.startswith("eqnarray"):
            clean_no_lbl = f"\\begin{{aligned}}\n{clean_no_lbl}\n\\end{{aligned}}"
        elif env_name.startswith("gather"):
            clean_no_lbl = f"\\begin{{gathered}}\n{clean_no_lbl}\n\\end{{gathered}}"
        equations[num] = clean_no_lbl
        for lb in labels:
            label_to_eqnum[lb] = num
        tok = f"⟦EQ:{num}⟧"
        return f"\n{tok}\n" if inline_context else f"\n\n{tok}\n\n"

    # Protect theorem/proof blocks first so internal equations don't fracture them (fixes M9)
    protected_blocks: list[tuple[str, str, str]] = []

    def _protect_thm_blocks(src: str) -> str:
        out = src
        for env_en, label_ja in THM_ENVS.items():
            def _sub_thm(tm: re.Match, lj: str = label_ja) -> str:
                opt = f"（{tm.group(1).strip()}） " if tm.group(1) else ""
                idx = len(protected_blocks)
                protected_blocks.append(("theorem", lj, opt + tm.group(2).strip()))
                return f"\n\n@@PROTBLOCK:{idx}@@\n\n"
            out = re.sub(rf"\\begin\{{{env_en}\}}(?:\[([^\]]*)\])?(.*?)\\end\{{{env_en}\}}", _sub_thm, out, flags=re.S)

        def _sub_prf(pm: re.Match) -> str:
            opt = f"（{pm.group(1).strip()}）" if pm.group(1) else ""
            idx = len(protected_blocks)
            protected_blocks.append(("proof", "証明", f"証明{opt}. " + pm.group(2).strip()))
            return f"\n\n@@PROTBLOCK:{idx}@@\n\n"
        out = re.sub(r"\\begin\{proof\}(?:\[([^\]]*)\])?(.*?)\\end\{proof\}", _sub_prf, out, flags=re.S)
        return out

    def process_math_and_macros(chunk: str, inside_block: bool = False) -> str:
        env_pat = re.compile(
            r"\\begin\{(" + "|".join(re.escape(e) for e in DISPLAY_ENVS) + r")\}(.*?)\\end\{\1\}",
            re.S,
        )
        out = env_pat.sub(lambda m: reg_eq(m.group(1), m.group(2), inline_context=inside_block), chunk)
        sep = "\n" if inside_block else "\n\n"
        out = re.sub(r"\\\[(.*?)\\\]", lambda m: sep + reg_im(rf"\displaystyle {m.group(1)}") + sep, out, flags=re.S)
        out = re.sub(r"\$\$(.+?)\$\$", lambda m: sep + reg_im(rf"\displaystyle {m.group(1)}") + sep, out, flags=re.S)
        out = re.sub(r"\\\((.+?)\\\)", lambda m: reg_im(m.group(1)), out, flags=re.S)
        out = re.sub(r"(?<!\\)\$(?!\$)(.+?)(?<!\\)\$", lambda m: reg_im(m.group(1)), out, flags=re.S)

        # Lists: itemize / enumerate -> bullet lines
        out = re.sub(r"\\begin\{(?:itemize|enumerate)\}(?:\[[^\]]*\])?", "\n", out)
        out = re.sub(r"\\end\{(?:itemize|enumerate)\}", "\n", out)
        out = re.sub(r"\\item(?:\[([^\]]+)\])?\s*", lambda m: f"\n- {m.group(1)} " if m.group(1) else "\n- ", out)

        # Citations & equation references
        out = re.sub(
            r"\\cite[a-zA-Z*]*\s*(?:\[[^\]]*\])?\{([^{}]+)\}",
            lambda m: "[" + ", ".join(s.strip() for s in m.group(1).split(",")) + "]",
            out,
        )
        for _ in range(2):
            out = re.sub(r"\\(?:emph|textit|textbf|textrm|textsf)\{([^{}]*)\}", r"\1", out)
        out = re.sub(r"\\(?:maketitle|newpage|clearpage|noindent|centering)\b\s*", "", out)
        if inside_block:
            # Collapse blank lines inside a single theorem/proof so it stays one coherent paragraph
            out = re.sub(r"\n\s*\n+", "\n", out.strip())
        return out

    body_with_prot = _protect_thm_blocks(body)
    abs_processed = process_math_and_macros(abstract_tex) if abstract_tex else ""
    body_processed = process_math_and_macros(body_with_prot, inside_block=False)

    # Second pass: process math inside protected theorem/proof blocks and resolve \eqref across all blocks
    processed_prot: list[tuple[str, str, str]] = []
    for pkind, plabel, praw in protected_blocks:
        pbody = process_math_and_macros(praw, inside_block=True)
        processed_prot.append((pkind, plabel, pbody))

    def _resolve_refs(s: str) -> str:
        s = re.sub(
            r"\\eqref\{([^{}]+)\}",
            lambda m: f"({label_to_eqnum[m.group(1)]})" if m.group(1) in label_to_eqnum else m.group(0),
            s,
        )
        s = re.sub(
            r"\\ref\{([^{}]+)\}",
            lambda m: label_to_eqnum[m.group(1)] if m.group(1) in label_to_eqnum else m.group(0),
            s,
        )
        return s

    abs_processed = _resolve_refs(abs_processed)
    body_processed = _resolve_refs(body_processed)
    processed_prot = [(k, l, _resolve_refs(t)) for (k, l, t) in processed_prot]

    sections_dir = paper_dir / "sections"
    rebuild_dir = paper_dir / "rebuild"
    meta_dir = paper_dir / "meta"
    sections_dir.mkdir(parents=True, exist_ok=True)
    rebuild_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    structure_paragraphs: dict[str, dict] = {}
    children_spec = []

    if abs_processed.strip():
        stem = "00-abstract"
        (sections_dir / f"{stem}.txt").write_text(abs_processed.strip() + "\n", encoding="utf-8")
        children_spec.append({"key": stem, "title": "表題・要旨", "file": f"{stem}.md", "parts": [stem]})

    def _write_section_chunk(stem: str, sec_title: str, chunk_str: str) -> None:
        def _hdr_repl(hm: re.Match) -> str:
            lvl = {"section": 2, "subsection": 3, "subsubsection": 4}[hm.group(1)]
            t = re.sub(r"\s+", " ", hm.group(2)).strip()
            return f"\n\n@@HEADING:{lvl}@@{t}\n\n"

        marked = re.sub(
            r"\\(section|subsection|subsubsection)\*?\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}",
            _hdr_repl,
            chunk_str,
        )
        raw_paras = [p.strip() for p in re.split(r"\n\s*\n", marked.strip()) if p.strip()]
        clean_paras: list[str] = []
        for rp in raw_paras:
            p_i = len(clean_paras) + 1
            if rp.startswith("@@HEADING:"):
                lvl_s, h_body = rp.removeprefix("@@HEADING:").split("@@", 1)
                clean_paras.append(h_body.strip())
                structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "heading", "level": int(lvl_s)}
            elif rp.startswith("@@PROTBLOCK:") and rp.endswith("@@"):
                b_idx = int(rp.removeprefix("@@PROTBLOCK:").removesuffix("@@"))
                pkind, plabel, pbody = processed_prot[b_idx]
                if pkind == "theorem":
                    clean_paras.append(f"{plabel}. {pbody}")
                    structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "theorem", "label": plabel}
                else:
                    clean_paras.append(pbody)
                    structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "proof"}
            else:
                clean_paras.append(rp)
        if clean_paras:
            (sections_dir / f"{stem}.txt").write_text("\n\n".join(clean_paras) + "\n", encoding="utf-8")
            children_spec.append({"key": stem, "title": sec_title, "file": f"{stem}.md", "parts": [stem]})

    sec_splits = list(re.finditer(r"\\(section|subsection|subsubsection)\*?\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}", body_processed))
    top_indices = [idx for idx, m in enumerate(sec_splits) if m.group(1) == "section"]

    if not top_indices:
        _write_section_chunk("01-body", "本文", body_processed)
    else:
        # M9 fix: preserve any body prose appearing BEFORE the first \section!
        first_start = sec_splits[top_indices[0]].start()
        if body_processed[:first_start].strip():
            _write_section_chunk("01-intro-lead", "導入", body_processed[:first_start])
        for pos_idx, split_idx in enumerate(top_indices):
            m_top = sec_splits[split_idx]
            start_char = m_top.start()
            end_char = sec_splits[top_indices[pos_idx + 1]].start() if pos_idx + 1 < len(top_indices) else len(body_processed)
            sec_num = pos_idx + 1
            sec_title = re.sub(r"\s+", " ", m_top.group(2)).strip()
            slug = re.sub(r"[^a-z0-9]+", "-", sec_title.lower()).strip("-")[:24] or f"sec{sec_num}"
            stem = f"{sec_num:02d}-{slug}"
            _write_section_chunk(stem, sec_title, body_processed[start_char:end_char])

    (rebuild_dir / "equations.json").write_text(
        json.dumps({"equations": equations, "unresolved": []}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (rebuild_dir / "inline-math.json").write_text(
        json.dumps({"inline": inline_math, "unresolved": []}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (meta_dir / "structure.json").write_text(
        json.dumps({"version": 1, "source": "tex", "paragraphs": structure_paragraphs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if not (meta_dir / "page_map.json").is_file():
        (meta_dir / "page_map.json").write_text(
            json.dumps(
                {
                    "hub": {"title": raw_title, "citation": ""},
                    "verbatim_parts": [],
                    "children": children_spec,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    if not (rebuild_dir / "glossary.json").is_file():
        (rebuild_dir / "glossary.json").write_text(
            json.dumps({"terms": [], "symbols": []}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return {
        "paper_dir": str(paper_dir),
        "sections": len(children_spec),
        "equations": len(equations),
        "inline_math": len(inline_math),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("main_tex", type=Path)
    ap.add_argument("paper_dir", type=Path)
    args = ap.parse_args()
    res = ingest_tex_to_paper(args.main_tex, args.paper_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
