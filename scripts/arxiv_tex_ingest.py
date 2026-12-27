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
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata

import pymupdf as fitz

import platform_config
from common import UNSAFE_TEX_RE, configure_utf8_stdio, unsafe_tex
from paper_ir import _split_top_level_rows


# ================================================================ TeX helpers

def read_group(s: str, i: int, open_ch: str = "{", close_ch: str = "}") -> tuple[str | None, int]:
    """Read a balanced group starting at `s[i:]` (leading whitespace allowed) -> (inner, end)."""
    j = i
    while j < len(s) and s[j].isspace():
        j += 1
    if j >= len(s) or s[j] != open_ch:
        return None, i
    depth, k, braces = 0, j, 0
    while k < len(s):
        c = s[k]
        if c == "\\":
            k += 2
            continue
        if open_ch != "{":
            braces += (c == "{") - (c == "}")
        if braces == 0 or open_ch == "{":
            if c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    return s[j + 1 : k], k + 1
        k += 1
    return None, i


def replace_command(s: str, name: str, fn) -> str:
    """Replace every `\\name[opt]{arg}` (brace balanced) with `fn(arg)`."""
    pat = re.compile(r"\\" + name + r"(?![A-Za-z])\*?")
    pos = 0
    while True:
        m = pat.search(s, pos)
        if not m:
            return s
        j = m.end()
        opt, j2 = read_group(s, j, "[", "]")
        if opt is not None:
            j = j2
        arg, end = read_group(s, j)
        if arg is None:
            pos = m.end()
            continue
        rep = fn(arg)
        s = s[: m.start()] + rep + s[end:]
        pos = m.start()


NO_EXPAND = {
    "abstract", "keyword", "title", "author", "date", "section", "subsection", "subsubsection", "paragraph",
    "item", "label", "ref", "eqref", "cite", "citet", "citep", "parencite", "textcite", "autocite", "footcite",
    "parencites", "textcites", "autocites", "footcites", "cites", "nocite", "subfile", "footnote", "begin",
    "end", "caption", "includegraphics", "Halmos", "qed", "maketitle", "par", "hline", "cline",
}


LAYOUT_RE = re.compile(r"\\(?:rule|setlength|footnotetext|pagestyle|begin\{(?:center|minipage|figure|table)\})")


def collect_macros(tex: str) -> dict[str, tuple[int, str | None, str]]:
    """`\\newcommand` family, `\\DeclareMathOperator` and simple `\\def` -> {name: (nargs, default, body)}."""
    macros: dict[str, tuple[int, str | None, str]] = {}
    pat = re.compile(r"\\(newcommand|renewcommand|providecommand|DeclareMathOperator|def)(?![A-Za-z])(\*?)")
    for m in pat.finditer(tex):
        kind, star, j = m.group(1), m.group(2), m.end()
        braced, j2 = read_group(tex, j)
        if braced is not None and kind != "def":
            nm, j = re.fullmatch(r"\s*\\([A-Za-z]+)\s*", braced), j2
        else:
            nm = re.compile(r"\s*\\([A-Za-z]+)").match(tex, j)
            j = nm.end() if nm else j
        if not nm:
            continue
        name = nm.group(1)
        nargs, default = 0, None
        if kind == "def":
            pm = re.compile(r"\s*((?:#[1-4])*)\s*(?=\{)").match(tex, j)
            if not pm:
                continue
            nargs, j = len(pm.group(1)) // 2, pm.end()
        elif kind != "DeclareMathOperator":
            n_s, j2 = read_group(tex, j, "[", "]")
            if n_s is not None and n_s.strip().isdigit():
                nargs, j = int(n_s), j2
                default, j2 = read_group(tex, j, "[", "]")
                if default is not None:
                    j = j2
        body, _ = read_group(tex, j)
        if body is None or name in NO_EXPAND or nargs > 4 or "@" in body or LAYOUT_RE.search(body):
            continue
        if kind == "DeclareMathOperator":
            body = rf"\operatorname{star}{{{body}}}"
        if re.search(r"\\" + name + r"(?![A-Za-z])", body) or (kind == "providecommand" and name in macros):
            continue
        macros[name] = (nargs, default, body)
    return macros


def expand_macros(s: str, macros: dict, passes: int = 6) -> str:
    cs = re.compile(r"\\([A-Za-z]+|.)", re.S)
    for _ in range(passes):
        out, pos, changed = [], 0, False
        for m in cs.finditer(s):
            if m.start() < pos or m.group(1) not in macros:
                continue
            nargs, default, body = macros[m.group(1)]
            j, args = m.end(), []
            if default is not None:
                opt, j2 = read_group(s, j, "[", "]")
                args.append(default if opt is None else opt)
                j = j2 if opt is not None else j
            while len(args) < nargs:
                grp, j2 = read_group(s, j)
                if grp is None:
                    tm = re.compile(r"\s*(\\[A-Za-z]+|[^\s\\{}])").match(s, j)
                    if not tm:
                        break
                    grp, j2 = tm.group(1), tm.end()
                args.append(grp)
                j = j2
            if len(args) < nargs:
                continue
            rep = body
            for k, a in enumerate(args, 1):
                rep = rep.replace(f"#{k}", f"{{{a}}}" if re.search(r"[\^_]", a) else a)
            if s[: m.start()].rstrip().endswith(("^", "_")):
                rep = f"{{{rep}}}"
            elif re.search(r"\\[A-Za-z]+$", rep) and s[j : j + 1].isalpha():
                rep += " "
            out.append(s[pos : m.start()])
            out.append(rep)
            pos, changed = j, True
        if not changed:
            return s
        s = "".join(out) + s[pos:]
    return s


# ---------------------------------------------------------------- figures

IMG_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".eps")


def find_image(root: Path, rel: str) -> Path | None:
    cands = [rel] if Path(rel).suffix.lower() in IMG_EXTS else [rel + e for e in IMG_EXTS]
    root = root.resolve()
    by_lower = {p.relative_to(root).as_posix().lower(): p for p in root.rglob("*") if p.is_file()}
    for c in cands:
        p = (root / c).resolve()
        if p.is_file() and p.is_relative_to(root):
            return p
        hit = by_lower.get(c.removeprefix("./").lower())
        if hit and hit.resolve().is_relative_to(root):
            return hit
    return None


def render_figure(images: list[Path], out: Path, dpi: int = 200) -> None:
    """Render one or several source images (grid, 2 columns) into a single PNG."""
    docs = []
    for p in images:
        d = fitz.open(p)
        if not d.is_pdf:
            d = fitz.open("pdf", d.convert_to_pdf())
        docs.append(d)
    ncol = 1 if len(docs) == 1 else 2
    cw = max(d[0].rect.width for d in docs)
    ch = max(d[0].rect.height for d in docs)
    canvas = fitz.open()
    page = canvas.new_page(width=cw * ncol, height=ch * ((len(docs) + ncol - 1) // ncol))
    for i, d in enumerate(docs):
        x, y = (i % ncol) * cw, (i // ncol) * ch
        page.show_pdf_page(fitz.Rect(x, y, x + cw, y + ch), d, 0)
    out.parent.mkdir(parents=True, exist_ok=True)
    page.get_pixmap(dpi=dpi).save(out)
    for d in docs:
        d.close()
    canvas.close()


# ---------------------------------------------------------------- TikZ drawn in the source

TIKZ_TOKEN = re.compile(r"\\(begin|end)\{tikzpicture\}")
TIKZ_PACKAGES = re.compile(r"tikz.*|pgf.*|amsmath|amssymb|amsfonts|mathtools|bm|xcolor|graphicx|mathrsfs|dsfont|bbm")
TIKZ_SETUP = ("usetikzlibrary", "usepgfplotslibrary", "usepgflibrary", "pgfplotsset", "tikzset", "tikzstyle",
              "definecolor", "colorlet", "pgfdeclarelayer", "pgfsetlayers")


def find_tikzpictures(env: str) -> list[str]:
    """Outermost `tikzpicture` environments, each including its \\begin / \\end."""
    found, depth, start = [], 0, 0
    for m in TIKZ_TOKEN.finditer(env):
        if m.group(1) == "begin":
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                found.append(env[start : m.end()])
    return found


def _tikz_setup(preamble: str) -> str:
    """Only drawing-related packages and definitions are carried over from the manuscript preamble."""
    lines: list[str] = []
    for m in re.finditer(r"\\usepackage\s*(\[[^\]]*\])?\s*\{([^{}]+)\}", preamble):
        names = [n.strip() for n in m.group(2).split(",") if TIKZ_PACKAGES.fullmatch(n.strip())]
        if names:
            lines.append(f"\\usepackage{m.group(1) or ''}{{{','.join(names)}}}")
    if not any("{tikz" in ln or ",tikz" in ln for ln in lines):
        lines.append(r"\usepackage{tikz}")
    pat = re.compile(r"\\(" + "|".join(TIKZ_SETUP) + r")(?![A-Za-z])")
    pos = 0
    while m := pat.search(preamble, pos):
        end = m.end()
        if m.group(1) == "tikzstyle":
            _, end = read_group(preamble, end)
            eq = re.compile(r"\s*=\s*\+?").match(preamble, end)
            if eq:
                _, end = read_group(preamble, eq.end(), "[", "]")
        else:
            if m.group(1) == "definecolor":
                _, end = read_group(preamble, end, "[", "]")
            for _ in range({"definecolor": 3, "colorlet": 2}.get(m.group(1), 1)):
                _, end = read_group(preamble, end)
        lines.append(preamble[m.start() : end])
        pos = max(end, m.end())
    return "\n".join(lines)


def render_tikz(blocks: list[str], preamble: str, macros: dict, img_root: Path, out: Path, dpi: int = 200) -> None:
    """Compile the pictures on a large blank page, trim the margins and save one PNG."""
    pictures = [expand_macros(b, macros) for b in blocks]
    setup = _tikz_setup(preamble)
    if UNSAFE_TEX_RE.search("\n".join([*pictures, setup])):
        raise RuntimeError("picture uses file or shell primitives; not compiled")
    tex = "\n".join([
        r"\documentclass{article}", setup,
        r"\pagestyle{empty}",
        r"\begin{document}",
        r"\setbox0=\vbox{\hbox{" + "\\hspace{2em}\n".join(pictures) + "}}",
        r"\ifdefined\pdfpagewidth\else\let\pdfpagewidth\pagewidth\let\pdfpageheight\pageheight\fi",
        r"\pdfpagewidth=\dimexpr\wd0+40pt\relax \pdfpageheight=\dimexpr\ht0+\dp0+40pt\relax",
        r"\hoffset=-1in \voffset=-1in \oddsidemargin=20pt \topmargin=20pt \headheight=0pt \headsep=0pt",
        r"\topskip=0pt \parindent=0pt \textwidth=\wd0 \textheight=\dimexpr\ht0+\dp0+2pt\relax \hsize=\wd0",
        r"\noindent\box0",
        r"\end{document}",
    ])
    # pdfTeX from the same distribution first; LuaTeX only when pdfTeX is absent.
    engine_bin = platform_config.resolve_pdflatex_bin() or platform_config.resolve_lualatex_bin()
    engines = [str(engine_bin)] if engine_bin else []
    if not engines:
        raise RuntimeError("no LaTeX engine found")
    env = platform_config.tex_env(engine_bin, img_root)
    env["openout_any"] = "p"
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="paper-ja-tikz-") as tmp:
        (Path(tmp) / "tikz.tex").write_text(tex, encoding="utf-8", newline="\n")
        for engine in engines:
            res = subprocess.run(
                [engine, "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error", "tikz.tex"],
                cwd=tmp, env=env, capture_output=True, timeout=180,
            )
            pdf = Path(tmp) / "tikz.pdf"
            if res.returncode == 0 and pdf.is_file():
                break
            log = res.stdout.decode("utf-8", errors="replace")
            errors.append(f"{Path(engine).stem}: " + next((ln for ln in log.splitlines() if ln.startswith("!")), "failed"))
            pdf.unlink(missing_ok=True)
        else:
            raise RuntimeError("; ".join(errors))
        with fitz.open(pdf) as doc:
            page = doc[0]
            boxes = [fitz.Rect(b[1]) for b in page.get_bboxlog()]
            if not boxes:
                raise RuntimeError("compiled picture is empty")
            clip = fitz.Rect(boxes[0])
            for box in boxes[1:]:
                clip |= box
            clip = (clip + (-4, -4, 4, 4)) & page.rect
            out.parent.mkdir(parents=True, exist_ok=True)
            page.get_pixmap(dpi=dpi, clip=clip).save(out)


# ---------------------------------------------------------------- tables

TAB_ENV = r"(?:tabular\*|tabularx|tabulary|tabular|longtable)"
TAB_TOKEN = re.compile(r"\\(begin|end)\{(" + TAB_ENV + r")\}")


def find_tabulars(s: str) -> list[tuple[int, int, str]]:
    """Outermost tabular environments as (start, end, body without column spec)."""
    found, depth, start, env, body_at = [], 0, 0, "", 0
    for m in TAB_TOKEN.finditer(s):
        if m.group(1) == "begin":
            if depth == 0:
                start, env, body_at = m.start(), m.group(2), m.end()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                j = body_at
                _, j = read_group(s, j, "[", "]")
                if env in ("tabularx", "tabular*", "tabulary"):
                    _, j = read_group(s, j)
                _, j = read_group(s, j)
                found.append((start, m.end(), s[j : m.start()]))
    return found


def split_cells(body: str) -> list[list[str]]:
    rows, row, cur, depth, i = [], [], [], 0, 0
    while i < len(body):
        if body.startswith("\\\\", i) and depth == 0:
            row.append("".join(cur))
            rows.append(row)
            row, cur, i = [], [], i + 2
            sm = re.compile(r"\*?\[[^\]\n]*\]").match(body, i)
            i = sm.end() if sm else i
            continue
        if body[i] == "\\" and i + 1 < len(body):
            word = re.compile(r"\\(begin|end)\{").match(body, i)
            if word:
                depth += 1 if word.group(1) == "begin" else -1
            cur.append(body[i : i + 2])
            i += 2
            continue
        c = body[i]
        depth += (c == "{") - (c == "}")
        if c == "&" and depth == 0:
            row.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    row.append("".join(cur))
    rows.append(row)
    return rows


def parse_tabular(body: str, clean_cell) -> list[list[str]]:
    for start, end, inner in reversed(find_tabulars(body)):
        flat = " ".join(c.strip() for r in split_cells(inner) for c in r if c.strip())
        body = body[:start] + flat + body[end:]
    body = re.sub(r"\\(?:hline|toprule|midrule|bottomrule|addlinespace|endhead|endfoot)(?![A-Za-z])(?:\[[^\]]*\])?", " ", body)
    body = re.sub(r"\\(?:cline|cmidrule)(?:\([^)]*\))?\{[^{}]*\}", " ", body)
    rows = []
    for raw in split_cells(body):
        cells: list[str] = []
        for cell in raw:
            span = 1
            mc = re.search(r"\\multicolumn(?![A-Za-z])", cell)
            if mc:
                n, j = read_group(cell, mc.end())
                _, j = read_group(cell, j)
                content, end = read_group(cell, j)
                if content is not None:
                    span, cell = int(n), cell[: mc.start()] + content + cell[end:]
            mr = re.search(r"\\multirow(?![A-Za-z])", cell)
            if mr:
                _, j = read_group(cell, mr.end())
                _, j = read_group(cell, j)
                content, end = read_group(cell, j)
                if content is not None:
                    cell = cell[: mr.start()] + content + cell[end:]
            cells.append(clean_cell(cell))
            cells.extend([""] * (span - 1))
        if any(cells):
            rows.append(cells)
    width = max((len(r) for r in rows), default=0)
    return [r + [""] * (width - len(r)) for r in rows]


def write_tsv(path: Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f, delimiter="\t", lineterminator="\n").writerows(rows)


# ---------------------------------------------------------------- text & bibliography

ACCENTS = {
    "'": "\u0301", "`": "\u0300", '"': "\u0308", "^": "\u0302", "~": "\u0303",
    "c": "\u0327", "v": "\u030c", "=": "\u0304", "u": "\u0306", "H": "\u030b", "r": "\u030a",
}
SPECIAL_LETTERS = {
    "o": "ø", "O": "Ø",
    "l": "ł", "L": "Ł",
    "ss": "ß",
    "ae": "æ", "AE": "Æ",
    "oe": "œ", "OE": "Œ",
    "aa": "å", "AA": "Å",
}
VERB_RE = re.compile(r"\\verb\*?([^A-Za-z*\s])([^\n]*?)\1")


def _stash_verb(s: str, store: list[str], tag: str = "VERB") -> str:
    def _repl(m: re.Match) -> str:
        idx = len(store)
        store.append(m.group(2))
        return f"@@{tag}:{idx}@@"

    return VERB_RE.sub(_repl, s)


def plain_text(s: str, unknown_envs: list[str] | None = None) -> str:
    """Strip text-mode markup from prose outside math."""
    verbs: list[str] = []
    s = _stash_verb(s, verbs, "PTVERB")
    s = re.sub(
        r"""\\(['`"^~=]|[cvuHr](?=[\s{]))\s*\{?\\?([A-Za-z])\}?""",
        lambda m: unicodedata.normalize("NFC", m.group(2) + ACCENTS[m.group(1)]),
        s,
    )
    s = re.sub(
        r"\{\\(ss|ae|AE|oe|OE|aa|AA|[oOlL])\}",
        lambda m: SPECIAL_LETTERS[m.group(1)],
        s,
    )
    s = re.sub(
        r"\\(ss|ae|AE|oe|OE|aa|AA|[oOlL])(?![A-Za-z])(?:\{\}|[ \t]+)?",
        lambda m: SPECIAL_LETTERS[m.group(1)],
        s,
    )
    s = re.sub(r"\\penalty\s*-?\d+[ \t]?", "", s)  # natbib .bbl line-break hints
    s = replace_command(s, "makecell", lambda a: a.replace("\\\\", " "))
    s = replace_command(s, "href", lambda a: "")
    s = replace_command(s, "textcolor", lambda a: "")
    for cmd in ("bibinfo", "bibfield"):
        s = replace_command(s, cmd, lambda a: "")
    s = replace_command(
        s,
        "doi",
        lambda a: (f"doi:{a.strip()}" if a.strip() and not a.strip().lower().startswith(("doi", "http")) else a.strip()),
    )
    for cmd in (
        "emph", "textit", "textbf", "textrm", "textsf", "texttt", "textsc", "mbox", "url", "underline", "text",
        "natexlab", "enquote", "bibnamefont", "bibfnamefont", "citenamefont", "path", "eprint",
    ):
        s = replace_command(s, cmd, lambda a: a)
    s = re.sub(r"\\urlprefix(?![A-Za-z])\s*", "", s)
    s = re.sub(r"\\(?:hspace|vspace)\*?\{[^{}]*\}", " ", s)
    s = re.sub(r"\\(?:it|bf|em|rm|sf|tt|sc|itshape|bfseries|small|footnotesize|normalsize|scriptsize|large)(?![A-Za-z])\s*", "", s)
    s = re.sub(
        r"\\(?:maketitle|newpage|clearpage|noindent|centering|center|raggedright|bigskip|medskip|smallskip|hfill|vfill|protect|indent|newline|linebreak|qquad|quad)(?![A-Za-z])",
        " ", s,
    )
    s = s.replace("``", "“").replace("''", "”").replace("---", "—").replace("--", "–")
    s = re.sub(r"\\([%&#_])", r"\1", s)
    s = re.sub(r"\\[ ,;:!]|(?<!\\)~", " ", s)
    s = s.replace("\\\\", " ")

    def _strip_unknown_env(m: re.Match) -> str:
        env_name = m.group(2).strip()
        if unknown_envs is not None and env_name and env_name not in unknown_envs:
            unknown_envs.append(env_name)
        return "\n"

    s = re.sub(r"\\(begin|end)\{([^{}]+)\}(?:\[[^\]]*\])?", _strip_unknown_env, s)
    s = re.sub(r"(?<!\\)[{}]", "", s)
    s = re.sub(r"(?<=\S)[ \t]{2,}", " ", s)
    if verbs:
        s = re.sub(r"@@PTVERB:(\d+)@@", lambda m: f"`{verbs[int(m.group(1))]}`", s)
    return s


def _command_args(tex: str, name: str) -> list[str]:
    """Brace-balanced arguments of every `\\name[opt]{arg}`."""
    found: list[str] = []

    def keep(arg: str) -> str:
        found.append(arg)
        return ""

    replace_command(tex, name, keep)
    return found


def extract_title(tex: str) -> str:
    """Argument of `\title[...]{...}` at any brace depth, without `\thanks` / `\footnote` and line breaks."""
    args = _command_args(re.sub(r"(?<!\\)((?:\\\\)*)%.*", r"\1", tex), "title")
    if not args:
        return ""
    title = args[0]
    for cmd in ("thanks", "footnote", "thanksref", "footnotemark", "titlenote"):
        title = replace_command(title, cmd, lambda _a: "")
    title = re.sub(r"\\footnotemark(?:\[[^\]]*\])?|\\\\\*?(?:\[[^\]]*\])?", " ", title)
    title = re.sub(r"(?<!\\)\$\s*\$", " ", title)  # spacer `$ $`, visible only after `\\` is gone
    return re.sub(r"\s+", " ", title).strip()


AFFILIATION_RE = re.compile(
    r"universit|institut|school|department|dept\.|faculty|laborator|college|cent(?:er|re)\b|corporation|@|"
    r"\\(?:small|footnotesize|normalsize|texttt|url)\b|大学|研究", re.I,
)


def extract_authors(tex: str) -> list[str]:
    """Plain-text author names from `\\author{}` or INFORMS `\\ARTICLEAUTHORS{\\AUTHOR{}}`."""
    tex = re.sub(r"(?<!\\)((?:\\\\)*)%.*", r"\1", tex)
    tex = re.sub(r"\\(?:re)?newcommand[^\n]*", "", tex)
    blocks = _command_args(tex, "AUTHOR") or _command_args(tex, "author") or _command_args(tex, "IEEEauthorblockN")
    names: list[str] = []
    for block in blocks:
        inner = _command_args(block, "IEEEauthorblockN")
        block = ", ".join(inner) if inner else block
        for cmd in ("thanks", "footnote", "footnotemark", "inst", "affil", "IEEEauthorblockA", "IEEEauthorrefmark",
                    "textsuperscript", "orcidlink", "email", "href", "thanksref", "fnref", "corref", "AFF", "EMAIL"):
            block = replace_command(block, cmd, lambda _a: "")
        block = re.sub(r"\$[^$]*\$|\\footnotemark(?:\[[^\]]*\])?", "", block)
        parts = re.split(r"\\and(?![A-Za-z])|\\And(?![A-Za-z])|\\AND(?![A-Za-z])", block)
        for part in parts:
            # names may wrap over `\\\\` lines; everything from the first affiliation line on is dropped
            lines: list[str] = []
            for line in re.split(r"\\\\(?:\[[^\]]*\])?", part.strip()):
                if AFFILIATION_RE.search(line):
                    break
                lines.append(line)
            part = plain_text(", ".join(lines))
            for name in re.split(r"\s*(?:,|;|&|\band\b)\s*", part):
                name = re.sub(r"[*†‡§\d{}\\]+", "", name).strip(" .~")
                if re.search(r"[^\W\d_]{2,}", name) and "@" not in name and name not in names:
                    names.append(name)
    return names


def build_citation(tex: str, fallback_year_from: str = "") -> str:
    """`"A, B, C (2024)"` from the TeX front matter; year from `\\date`, else from the file / folder name."""
    names = extract_authors(tex)
    if not names:
        return ""
    year = None
    for arg in _command_args(re.sub(r"(?<!\\)((?:\\\\)*)%.*", r"\1", tex), "date"):
        year = year or re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", arg)
    year = year or re.search(r"(?<!\d)(?:19|20)\d{2}(?![\d.])", fallback_year_from)
    return ", ".join(names) + (f" ({year.group(0)})" if year else "")


def parse_bibliography(bbl: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """`thebibliography` source -> ({key: (authors, year)}, plain reference entries)."""
    body = re.sub(r"\\end\{thebibliography\}.*", "", bbl, flags=re.S)
    cites: dict[str, tuple[str, str]] = {}
    refs: list[str] = []
    for chunk in re.split(r"\\bibitem(?![A-Za-z])", body)[1:]:
        label, j = read_group(chunk, 0, "[", "]")
        key, j = read_group(chunk, j)
        if key is None:
            continue
        entry = plain_text(chunk[j:].replace("\\newblock", " ").replace("$", ""))
        refs.append(re.sub(r"\s+", " ", entry).strip())
        lab = re.sub(r"\s+", " ", plain_text(label or "")).strip()
        lm = re.match(r"^(.*?)(?:,\s*|\()((?:19|20)\d{2}[a-z]?)\)?", lab)
        if lm:
            cites[key.strip()] = (lm.group(1).strip(), lm.group(2))
    return cites, refs


# ================================================================ ingest

COMMENT_RE = re.compile(r"(?<!\\)((?:\\\\)*)%[^\n]*")  # `%` after an even run of backslashes
INPUT_RE = re.compile(r"\\(input|include|subfile)\s*\{([^{}]+)\}")
DISPLAY_ENVS = (
    "equation", "equation*", "align", "align*", "gather", "gather*",
    "multline", "multline*", "eqnarray", "eqnarray*", "alignat", "alignat*", "flalign", "flalign*",
    "IEEEeqnarray", "IEEEeqnarray*", "displaymath",
)
ENV_AS = {"alignat": "align", "flalign": "align", "IEEEeqnarray": "eqnarray", "displaymath": "equation*"}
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
    "claim": "主張",
    "fact": "事実",
    "conjecture": "予想",
    "hypothesis": "仮説",
    "property": "性質",
    "condition": "条件",
    "observation": "観察",
}
THM_ALIASES = {
    "thm": "theorem", "theo": "theorem", "prop": "proposition", "propn": "proposition", "lem": "lemma",
    "lemm": "lemma", "cor": "corollary", "coro": "corollary", "corol": "corollary", "assump": "assumption",
    "assum": "assumption", "asm": "assumption", "defn": "definition", "defi": "definition", "dfn": "definition",
    "def": "definition", "rem": "remark", "rmk": "remark", "exa": "example", "exmp": "example", "conj": "conjecture",
}
NEWTHEOREM_RE = re.compile(
    r"\\newtheorem(\*?)\s*\{([A-Za-z0-9*]+)\}\s*(?:\[([A-Za-z0-9*]+)\])?\s*\{([^{}]*)\}(?:\s*\[([A-Za-z]+)\])?"
)


def theorem_specs(preamble: str, body: str) -> dict[str, dict]:
    """env name -> {ja, en, counter, within, numbered}, from `\\newtheorem` plus conventional names."""
    specs: dict[str, dict] = {}

    def spec(kind: str, env: str, numbered: bool = True) -> dict:
        return {"ja": THM_ENVS.get(kind, kind.capitalize()), "en": kind.capitalize(), "counter": env,
                "within": None, "numbered": numbered}

    for env in set(re.findall(r"\\begin\{([A-Za-z0-9]+)(\*?)\}", body)):
        name, star = env
        kind = THM_ALIASES.get(name.lower(), name.lower())
        if kind in THM_ENVS:
            specs[name + star] = spec(kind, name + star, not star)
    declared = list(NEWTHEOREM_RE.finditer(preamble + "\n" + body))
    for m in declared:
        star, env, shared, title, within = m.groups()
        word = title.strip().lower()
        kind = word if word in THM_ENVS else THM_ALIASES.get(env.rstrip("*").lower(), env.rstrip("*").lower())
        if kind not in THM_ENVS:
            kind = word or env
        item = spec(kind, env, not star)
        item["within"] = within
        item["shared"] = shared
        specs[env] = item
    for env, item in specs.items():
        root, seen = env, set()
        while specs.get(root, {}).get("shared") and root not in seen:
            seen.add(root)
            root = specs[root]["shared"]
        item["counter"] = root
        item["within"] = specs.get(root, {}).get("within")
    for env, within in re.findall(r"\\numberwithin\{([A-Za-z]+)\}\{([A-Za-z]+)\}", preamble):
        for item in specs.values():
            if item["counter"] == env:
                item["within"] = within
    return specs


_TEX_NESTED_IF_PRIMITIVES = tuple(
    sorted(
        (
            "if", "iftrue", "ifnum", "ifdim", "ifodd", "ifvmode", "ifhmode", "ifmmode",
            "ifinner", "ifcat", "ifx", "ifeof", "ifhbox", "ifvbox", "ifvoid", "ifcase",
            "ifdefined", "ifcsname", "iffontchar", "ifpdf", "ifluatex", "ifxetex",
        ),
        key=len,
        reverse=True,
    )
)
_IFFALSE_TOK_RE = re.compile(
    r"\\\\"
    r"|\\newif\s*\\[A-Za-z@]+"
    r"|\\let\s*\\[A-Za-z@]+\s*=?\s*\\(?:[A-Za-z@]+|.)"
    r"|\\(def|gdef|edef|xdef|newcommand|renewcommand|providecommand)(?![A-Za-z@])"
    r"|\\(iffalse)(?![A-Za-z@])"
    r"|\\(else)(?![A-Za-z@])"
    r"|\\(fi)(?![A-Za-z@])"
    r"|\\(" + "|".join(_TEX_NESTED_IF_PRIMITIVES) + r")(?![A-Za-z@])"
)


def _skip_macro_def(tex: str, j: int, kind: str, *, in_iffalse: bool) -> int:
    """Advance past a macro definition's body so `\\iffalse` inside it is not treated as a conditional."""
    if kind in ("def", "gdef", "edef", "xdef"):
        nm = re.match(r"\s*\\(?:[A-Za-z@]+|.)", tex[j:])
        if not nm:
            return j
        k = j + nm.end()
        pm = re.match(r"[^{}\n]*", tex[k:])
        k2 = k + (pm.end() if pm else 0)
        body, end = read_group(tex, k2)
        if body is not None:
            return end
    else:
        k = j
        if k < len(tex) and tex[k] == "*":
            k += 1
        braced, k2 = read_group(tex, k)
        if braced is not None:
            k = k2
        else:
            nm = re.match(r"\s*\\[A-Za-z@]+", tex[k:])
            if not nm:
                return j
            k += nm.end()
        for _ in range(2):
            opt, k2 = read_group(tex, k, "[", "]")
            if opt is not None:
                k = k2
            else:
                break
        body, end = read_group(tex, k)
        if body is not None:
            return end
    if not in_iffalse:
        nl = tex.find("\n", j)
        return len(tex) if nl == -1 else nl + 1
    return j


def _strip_iffalse(tex: str) -> str:
    """Remove `\\iffalse ... \\fi` blocks respecting nested TeX conditionals and top-level `\\else`.

    Failsafe: if an `\\iffalse` is not closed by `\\fi` before EOF, preserve the original trailing text.
    """
    out: list[str] = []
    pos = 0
    scan = 0
    depth = 0
    block_start = 0
    else_end: int | None = None
    while m := _IFFALSE_TOK_RE.search(tex, scan):
        scan = m.end()
        if m.group(1):  # \def / \gdef / \edef / \xdef / \newcommand / \renewcommand / \providecommand
            scan = _skip_macro_def(tex, m.end(), m.group(1), in_iffalse=(depth > 0))
        elif m.group(2):  # \iffalse
            if depth == 0:
                block_start = m.start()
                depth = 1
                else_end = None
            else:
                depth += 1
        elif m.group(5):  # nested TeX \if... primitive
            if depth > 0:
                depth += 1
        elif m.group(3):  # \else
            if depth == 1 and else_end is None:
                else_end = m.end()
        elif m.group(4):  # \fi
            if depth > 0:
                depth -= 1
                if depth == 0:
                    out.append(tex[pos:block_start])
                    if else_end is not None:
                        out.append(_strip_iffalse(tex[else_end : m.start()]))
                    pos = m.end()
                    else_end = None
    # Whether depth == 0 (normal) or depth > 0 (unclosed \iffalse failsafe), keep tex[pos:].
    out.append(tex[pos:])
    return "".join(out)


def strip_comments(tex: str) -> str:
    verbs: list[str] = []

    def _keep_verb(m: re.Match) -> str:
        idx = len(verbs)
        verbs.append(m.group(0))
        return f"\x00STRIPVERB{idx}\x00"

    tex = VERB_RE.sub(_keep_verb, tex)
    tex = COMMENT_RE.sub(r"\1", tex)
    tex = re.sub(r"\\begin\{(comment\*?)\}.*?\\end\{\1\}", "", tex, flags=re.S)
    tex = _strip_iffalse(tex)
    if verbs:
        tex = re.sub(r"\x00STRIPVERB(\d+)\x00", lambda m: verbs[int(m.group(1))], tex)
    return tex


def expand_inputs(main_tex: Path, max_depth: int = 8) -> str:
    root_dir = main_tex.parent.resolve()

    def _read_rec(path: Path, depth: int, is_subfile: bool = False) -> str:
        if depth > max_depth:
            return ""
        content = strip_comments(path.read_text(encoding="utf-8-sig", errors="replace"))
        if is_subfile and re.search(r"\\begin\{document\}", content):
            _, content = extract_document_body(content)

        def _repl(m: re.Match) -> str:
            cmd, rel = m.group(1), m.group(2).strip()
            for base in (path.parent, root_dir):
                cand = base / rel
                if not cand.suffix:
                    cand = cand.with_suffix(".tex")
                cand_resolved = cand.resolve()
                if cand_resolved.is_relative_to(root_dir) and cand_resolved.is_file():
                    return _read_rec(cand_resolved, depth + 1, is_subfile=(cmd == "subfile"))
            return m.group(0)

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


SEC_CMDS = ("section", "subsection", "subsubsection")


def extract_abstract(tex: str, body: str) -> tuple[str, str]:
    m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", body, re.S)
    if m:
        return m.group(1).strip(), body[: m.start()] + body[m.end():]
    for pat in (r"\\ABSTRACT(?![A-Za-z])", r"\\abstract(?![A-Za-z])", r"\\def\s*\\abstract(?![A-Za-z])"):
        for src in (body, tex):
            for m in re.finditer(pat, src):
                inner, end = read_group(src, m.end())
                if inner and len(inner.split()) > 10:
                    if src is body:
                        body = body[: m.start()] + body[end:]
                    return inner.strip(), body
    return "", body


def number_structure(body: str, specs: dict[str, dict], labels: dict[str, str]) -> str:
    """Record section/theorem labels and tag theorem environments with their printed number."""
    token = re.compile(
        r"\\(appendix)(?![A-Za-z])|\\(section|subsection|subsubsection)(\*?)\s*(?=\{)|"
        r"\\begin\{([A-Za-z0-9*]+)\}|\\end\{([A-Za-z0-9*]+)\}|\\label\{([^{}]+)\}"
    )
    sec, counts, envs, appendix = [0, 0, 0], {}, [], False
    cur_sec = ""
    inserts: list[tuple[int, str]] = []

    def sec_name() -> str:
        return chr(64 + sec[0]) if appendix else str(sec[0])

    for m in token.finditer(body):
        if m.group(1):
            appendix, sec = True, [0, 0, 0]
        elif m.group(2) and not m.group(3):
            d = SEC_CMDS.index(m.group(2))
            sec[d] += 1
            sec[d + 1:] = [0] * (2 - d)
            for item in specs.values():
                if item["within"] and item["within"] in SEC_CMDS and d <= SEC_CMDS.index(item["within"]):
                    counts[item["counter"]] = 0
            cur_sec = ".".join([sec_name()] + [str(x) for x in sec[1: d + 1]])
            inserts.append((body.index("{", m.end()) + 1, f"{cur_sec}. "))
            cur_sec = f"{'Appendix' if appendix else 'Section'} {cur_sec}"
        elif m.group(4):
            env = m.group(4)
            num = ""
            item = specs.get(env)
            if item and item["numbered"]:
                key = item["counter"]
                counts[key] = counts.get(key, 0) + 1
                num = str(counts[key])
                if item["within"] == "section":
                    num = f"{sec_name()}.{num}"
                elif item["within"] == "subsection":
                    num = f"{sec_name()}.{sec[1]}.{num}"
                inserts.append((m.end(), f"<<NUM:{num}>>"))
            envs.append((env, num))
        elif m.group(5):
            if envs:
                envs.pop()
        elif m.group(6):
            if envs and envs[-1][0] in specs:
                labels[m.group(6)] = f"{specs[envs[-1][0]]['en']} {envs[-1][1]}"
            elif not envs or envs[-1][0] in ("appendix", "appendices", "APPENDICES"):
                if cur_sec:
                    labels[m.group(6)] = cur_sec
    for pos, text in reversed(inserts):
        body = body[:pos] + text + body[pos:]
    return body


def resolve_references(s: str, labels: dict[str, str], missing: set[str], *, in_math: bool = False) -> str:
    def one(lb: str, number_only: bool) -> str:
        v = labels.get(lb.strip())
        if v is None:
            missing.add(lb.strip())
            return "(?)"
        return v.split(" ", 1)[1] if number_only else v

    def repl(m: re.Match) -> str:
        cmd, keys = m.group(1), m.group(2).split(",")
        before = m.string[max(0, m.start() - 24): m.start()]
        named = bool(re.search(
            r"(?:Section|Sect?\.|Figure|Fig\.|Table|Algorithm|Theorem|Lemma|Proposition|Corollary|Definition|Assumption|"
            r"Appendix|Equation|Eq\.|Eqs\.|Condition)s?[\s~]*(?:\([^()]*\)\s*(?:and|,|-|–)\s*)?$", before, re.I))
        if cmd.lower() == "cref" or cmd == "autoref":
            vals = [one(k, False) for k in keys]
        else:
            vals = []
            for k in keys:
                is_eq = labels.get(k.strip(), "").startswith("Equation")
                if cmd == "eqref":
                    v = one(k, in_math or named or not is_eq)
                    vals.append(v if v.startswith(("(", "Equation")) else f"({v})")
                else:
                    vals.append(one(k, in_math or named or is_eq))
        joined = vals[0] if len(vals) == 1 else ", ".join(vals[:-1]) + " and " + vals[-1]
        if in_math and re.search(r"[A-Za-z]", joined):
            open_br = before.count("{") - before.count("}")
            if open_br <= 0:
                return rf"\text{{{joined}}}"
        return joined

    return re.sub(r"\\(Cref|cref|autoref|eqref|ref)\*?\{([^{}]+)\}", repl, s)


def ingest_tex_to_paper(main_tex: Path, paper_dir: Path) -> dict:
    expanded = expand_inputs(main_tex)
    preamble, body = extract_document_body(expanded)
    macros = collect_macros(expanded)
    img_root = main_tex.resolve().parent
    fig_warnings: list[str] = []
    missing_refs: set[str] = set()

    raw_title = extract_title(expanded) or paper_dir.name

    abstract_tex, body = extract_abstract(expanded, body)
    body = re.sub(r"\\(?:pagestyle|thispagestyle|pagenumbering|setcounter|setlength|addtocounter)\{[^{}]*\}(?:\{[^{}]*\})?", "", body)
    body = re.sub(
        r"(?m)^[ \t]*\\(?:titlepageext|maketitle|linenumbers|nolinenumbers|onehalfspacing|doublespacing|singlespacing|frontmatter|mainmatter|newpage|clearpage)[ \t]*$",
        "", body)

    bbl_text = ""
    bib_m = re.search(r"\\begin\{thebibliography\}.*?\\end\{thebibliography\}", body, re.S)
    if bib_m:
        bbl_text, body = bib_m.group(0), body[: bib_m.start()] + body[bib_m.end():]
    else:
        bbl = main_tex.with_suffix(".bbl")
        cands = [bbl] if bbl.is_file() else sorted(main_tex.parent.glob("*.bbl"))[:1]
        if cands:
            bbl_text = strip_comments(cands[0].read_text(encoding="utf-8-sig", errors="replace"))
    cites, references = parse_bibliography(bbl_text) if bbl_text else ({}, [])

    body = replace_command(body, "ECHead", lambda a: f"\\section*{{{a}}}")
    body = re.sub(r"\\(?:ECSwitch|Halmos|qed|bibliographystyle\{[^{}]*\}|bibliography\{[^{}]*\}|nocite\s*\*?\s*\{[^{}]*\})(?![A-Za-z])", "", body)
    body = re.sub(r"\\(?:begin|end)\{(?:center|appendices|APPENDICES|APPENDIX|minipage\*?)\}(?:\[[^\]]*\])?(?:\{[^{}]*\\(?:columnwidth|textwidth|linewidth)\})?", "", body) if "\\begin{figure" not in body else body
    body = re.sub(r"\\(?:begin|end)\{(?:appendices|APPENDICES|APPENDIX)\}", "", body)

    label_to_eqnum: dict[str, str] = {}
    thm_specs = theorem_specs(preamble, body)
    body = number_structure(body, thm_specs, label_to_eqnum)
    body = body.replace(r"\begin{subequations}", "@@SUBEQB@@").replace(r"\end{subequations}", "@@SUBEQE@@")
    body = re.sub(r"\\IEEEnonumber(?![A-Za-z])", r"\\nonumber", body)
    body = re.sub(r"\\appendix(?![A-Za-z])", "", body)

    # ---- figures, tables and algorithms -> standalone markers / structured blocks
    counters = {"figure": 0, "table": 0, "algorithm": 0}
    asset_captions: dict[str, str] = {}
    unknown_envs: list[str] = []

    def _captions(env: str) -> list[tuple[str, list[str]]]:
        out = []
        for m in re.finditer(r"\\caption(?![A-Za-z])\*?", env):
            j = m.end()
            _, j = read_group(env, j, "[", "]")
            cap, end = read_group(env, j)
            if cap is None:
                continue
            inner = re.findall(r"\\label\{([^{}]+)\}", cap)
            after = re.compile(r"\s*\\label\{([^{}]+)\}").match(env, end)
            cap = re.sub(r"\\label\{[^{}]+\}", "", cap)
            cap = re.sub(r"\\\\|\\hspace\*?\{[^{}]*\}", " ", cap)
            out.append((re.sub(r"\s+", " ", cap).strip(), inner + ([after.group(1)] if after else [])))
        return out

    def _caption_para(kind: str, caption: str, labels_: list[str]) -> str:
        counters[kind] += 1
        k = str(counters[kind])
        word = kind.capitalize()
        for lb in labels_:
            label_to_eqnum[lb] = f"{word} {k}"
        return f"{word} {k}: {caption}" if caption else f"{word} {k}."

    def _figure(m: re.Match) -> str:
        env = m.group(2)
        tikz = find_tikzpictures(env)
        outside = env
        for block in tikz:
            outside = outside.replace(block, "")
        rels = re.findall(r"\\includegraphics\*?\s*(?:\[[^\]]*\])?\s*\{([^{}]+)\}", outside if tikz else env)
        drawn = tikz if not rels else []  # hand-written TikZ without an image file: compile it
        caps = _captions(env) or [("", re.findall(r"\\label\{([^{}]+)\}", env))]
        items = drawn or rels
        groups = [[r] for r in items] if len(caps) == len(items) > 1 else [items]
        if len(groups) == 1 and len(caps) > 1:
            caps = [(" ".join(c for c, _ in caps), [l for _, ls in caps for l in ls])]
        out = []
        for (cap, lbs), group in zip(caps, groups):
            para = _caption_para("figure", cap, lbs)
            k = str(counters["figure"])
            paths = [] if drawn else [find_image(img_root, r.strip()) for r in group]
            if drawn:
                try:
                    render_tikz(group, preamble, macros, img_root, paper_dir / "figures" / f"fig-{k}.png")
                except Exception as exc:
                    source = paper_dir / "SOURCE.txt"
                    hint = f" (compare with the source PDF listed in {source})" if source.is_file() else ""
                    fig_warnings.append(f"figure {k}: TikZ render failed: {exc}{hint}")
            elif paths and all(paths):
                try:
                    render_figure(paths, paper_dir / "figures" / f"fig-{k}.png")
                except Exception as exc:  # unreadable source (e.g. EPS): verify reports the missing asset
                    fig_warnings.append(f"figure {k}: {type(exc).__name__}: {exc}")
            else:
                fig_warnings.append(f"figure {k}: image not found: {group}")
            asset_captions[para] = k
            out.append(f"\n\n⟦FIG:{k}⟧\n\n@@CAPTION:{k}@@{para}\n\n")
        return "".join(out)

    def _clean_cell(cell: str) -> str:
        verbs: list[str] = []
        cell = _stash_verb(cell, verbs, "CVERB")
        spans: list[str] = []

        def keep(mm: re.Match) -> str:
            spans.append("$" + re.sub(r"\s+", " ", _math(mm.group(1) or mm.group(2))) + "$")
            return f"@@C{len(spans) - 1}@@"

        cell = re.sub(r"(?<!\\)\$(.+?)(?<!\\)\$|\\\((.+?)\\\)", keep, cell, flags=re.S)
        cell = _prose(expand_macros(cell, macros))
        cell = re.sub(r"\s+", " ", cell).strip()
        cell = re.sub(r"@@C(\d+)@@", lambda mm: spans[int(mm.group(1))], cell)
        if verbs:
            cell = re.sub(r"@@CVERB:(\d+)@@", lambda mm: f"`{verbs[int(mm.group(1))]}`", cell)
        return cell

    def _table(m: re.Match) -> str:
        env = m.group(2)
        caps = _captions(env)
        cap = " ".join(c for c, _ in caps)
        lbs = [l for _, ls in caps for l in ls] or re.findall(r"\\label\{([^{}]+)\}", env)
        tabs = find_tabulars(env)
        if not tabs:
            fig_warnings.append(f"table without tabular left unconverted: {cap[:60]}")
            return m.group(0)
        para = _caption_para("table", cap, lbs)
        k = str(counters["table"])
        rows: list[list[str]] = []
        for _, _, tb in tabs:
            rows += parse_tabular(tb, _clean_cell)
        width = max(len(r) for r in rows)
        write_tsv(paper_dir / "rebuild/tables" / f"table-{k}.tsv", [r + [""] * (width - len(r)) for r in rows])
        notes: list[str] = []
        rest = env
        rest = replace_command(rest, "NOTES", lambda a: (notes.append(a), "")[1])

        def _take_tablenotes(tm: re.Match) -> str:
            opt = tm.group(1) or ""
            inner = tm.group(2)
            item_pat = re.compile(r"\\item(?![A-Za-z])")
            matches = list(item_pat.finditer(inner))
            if not matches:
                cleaned = inner.strip()
                if cleaned:
                    notes.append(cleaned)
                return ""
            parts: list[str] = []
            lead = re.sub(
                r"\\(?:small|footnotesize|normalsize|scriptsize|tiny)(?![A-Za-z])\s*",
                "",
                inner[: matches[0].start()],
            ).strip()
            if lead:
                parts.append(lead)
            for idx, im in enumerate(matches):
                lbl, j = read_group(inner, im.end(), "[", "]")
                seg_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(inner)
                seg = inner[j:seg_end].strip()
                piece = f"{lbl.strip()} {seg}".strip() if (lbl is not None and lbl.strip()) else seg
                if piece:
                    parts.append(piece)
            if parts:
                joiner = " " if "para" in opt.lower() else "\n"
                notes.append(joiner.join(parts))
            return ""

        rest = re.sub(
            r"\\begin\{tablenotes\}(?:\[([^\]]*)\])?(.*?)\\end\{tablenotes\}",
            _take_tablenotes,
            rest,
            flags=re.S,
        )
        for start, end, _ in reversed(find_tabulars(rest)):
            tail = rest[end:]
            fm = re.search(r"\\footnotesize(?![A-Za-z])(.*?)(?=\}|\\end\{|$)", tail, re.S)
            if fm and fm.group(1).strip():
                notes.append(fm.group(1).strip())
        note = "".join(f"{n}\n\n" for n in notes)
        return f"\n\n@@CAPTION:{k}@@{para}\n\n⟦TABLE:{k}⟧\n\n{note}"

    _ALG_CMD_RE = re.compile(
        r"\\(KwIn|KwData|KwOut|KwResult|REQUIRE|Require|ENSURE|Ensure|STATE|Statex|State|"
        r"RETURN|Return|PRINT|Print|COMMENT|Comment|tcc|tcp|"
        r"WHILE|While|ENDWHILE|EndWhile|FORALL|ForAll|FOREACH|ForEach|FOR|For|ENDFOR|EndFor|"
        r"ELSIF|ElsIf|ElseIf|uElseIf|lElseIf|IF|If|uIf|lIf|ELSE|Else|lElse|ENDIF|EndIf|"
        r"REPEAT|Repeat|UNTIL|Until|LOOP|Loop|ENDLOOP|EndLoop|"
        r"Function|EndFunction|Procedure|EndProcedure)(?![A-Za-z])"
    )

    def _format_algorithm_body(src: str) -> str:
        s = re.sub(r"\\begin\{algorithmic\}(?:\[[^\]]*\])?|\\end\{algorithmic\}", "\n", src)
        s = re.sub(r"\\(?:DontPrintSemicolon|SetAlgoLined|LinesNumbered|BlankLine)(?![A-Za-z])", "\n", s)
        s = re.sub(r"\\SetKwInOut(?![A-Za-z])\s*\{[^{}]*\}\s*\{[^{}]*\}", "", s)
        s = s.replace(r"\;", "\n")
        out_parts: list[str] = []
        pos = 0
        while True:
            m = _ALG_CMD_RE.search(s, pos)
            if not m:
                out_parts.append(s[pos:])
                break
            out_parts.append(s[pos : m.start()])
            cmd = m.group(1)
            j = m.end()
            cl = cmd.lower()
            if cl in ("kwin", "kwdata", "kwout", "kwresult"):
                arg, j2 = read_group(s, j)
                lbl = {"kwin": "Input", "kwdata": "Input", "kwout": "Output", "kwresult": "Result"}[cl]
                if arg is not None:
                    out_parts.append(f"\n{lbl}: {arg.strip()}\n")
                    pos = j2
                else:
                    out_parts.append(f"\n{lbl}: ")
                    pos = j
            elif cl in ("require", "ensure"):
                out_parts.append(f"\n{cl.capitalize()}: ")
                pos = j
            elif cl in ("state", "statex"):
                out_parts.append("\n- ")
                pos = j
            elif cl in ("return", "print"):
                arg, j2 = read_group(s, j)
                if arg is not None:
                    out_parts.append(f"\n{cl.capitalize()} {arg.strip()}\n")
                    pos = j2
                else:
                    out_parts.append(f"\n{cl.capitalize()} ")
                    pos = j
            elif cl in ("comment", "tcc", "tcp"):
                _, j = read_group(s, j, "[", "]")
                arg, j2 = read_group(s, j)
                if arg is not None:
                    out_parts.append(f" // {arg.strip()}")
                    pos = j2
                else:
                    pos = j
            elif cl in ("while", "for", "forall", "foreach", "if", "uif", "lif", "elsif", "elseif", "uelseif", "lelseif"):
                cond, j2 = read_group(s, j)
                if cond is None:
                    out_parts.append(f"\n{cl} ")
                    pos = j
                else:
                    kw_map = {
                        "while": ("while", "do", "end while"),
                        "for": ("for", "do", "end for"),
                        "forall": ("for all", "do", "end for"),
                        "foreach": ("for each", "do", "end for"),
                        "if": ("if", "then", "end if"),
                        "uif": ("if", "then", ""),
                        "lif": ("if", "then", "end if"),
                        "elsif": ("else if", "then", ""),
                        "elseif": ("else if", "then", ""),
                        "uelseif": ("else if", "then", ""),
                        "lelseif": ("else if", "then", ""),
                    }
                    head, tail_kw, end_kw = kw_map[cl]
                    body_arg, j3 = read_group(s, j2)
                    if body_arg is not None:
                        inner_fmt = _format_algorithm_body(body_arg)
                        follows_else = bool(re.match(r"\s*\\(?:Else|ElsIf|uElse|lElse)(?![A-Za-z])", s[j3:]))
                        closer = f"\n{end_kw}\n" if (end_kw and not follows_else) else "\n"
                        out_parts.append(f"\n{head} {cond.strip()} {tail_kw}\n{inner_fmt}{closer}")
                        pos = j3
                    else:
                        out_parts.append(f"\n{head} {cond.strip()} {tail_kw}\n")
                        pos = j2
            elif cl in ("else", "lelse"):
                body_arg, j2 = read_group(s, j)
                if body_arg is not None:
                    inner_fmt = _format_algorithm_body(body_arg)
                    out_parts.append(f"\nelse\n{inner_fmt}\nend if\n")
                    pos = j2
                else:
                    out_parts.append("\nelse\n")
                    pos = j
            elif cl == "until":
                cond, j2 = read_group(s, j)
                if cond is not None:
                    out_parts.append(f"\nuntil {cond.strip()}\n")
                    pos = j2
                else:
                    out_parts.append("\nuntil ")
                    pos = j
            elif cl in ("function", "procedure"):
                fn_name, j2 = read_group(s, j)
                fn_args, j3 = read_group(s, j2) if fn_name is not None else (None, j)
                if fn_name is not None and fn_args is not None:
                    out_parts.append(f"\n{cl} {fn_name.strip()}({fn_args.strip()})\n")
                    pos = j3
                elif fn_name is not None:
                    out_parts.append(f"\n{cl} {fn_name.strip()}\n")
                    pos = j2
                else:
                    out_parts.append(f"\n{cl} ")
                    pos = j
            else:
                end_map = {
                    "endwhile": "end while",
                    "endfor": "end for",
                    "endif": "end if",
                    "repeat": "repeat",
                    "loop": "loop",
                    "endloop": "end loop",
                    "endfunction": "end function",
                    "endprocedure": "end procedure",
                }
                out_parts.append(f"\n{end_map.get(cl, cl)}\n")
                pos = j
        lines = [ln.strip() for ln in "".join(out_parts).splitlines() if ln.strip()]
        return "\n".join(lines)

    def _algorithm(m: re.Match) -> str:
        env = m.group(2)
        caps = _captions(env)
        cap = " ".join(c for c, _ in caps)
        lbs = [l for _, ls in caps for l in ls] or re.findall(r"\\label\{([^{}]+)\}", env)
        counters["algorithm"] += 1
        k = str(counters["algorithm"])
        for lb in lbs:
            label_to_eqnum[lb] = f"Algorithm {k}"
        header = f"Algorithm {k}: {cap}" if cap else f"Algorithm {k}"
        body_src = replace_command(env, "caption", lambda _a: "")
        body_src = re.sub(r"\\label\{[^{}]+\}", "", body_src)
        steps = _format_algorithm_body(body_src)
        lines = [header] + ([steps] if steps else [])
        return "\n\n" + "\n".join(lines) + "\n\n"

    equations: dict[str, str] = {}
    eq_row_tags: dict[str, list[str]] = {}
    inline_math: dict[str, str] = {}
    im_by_tex: dict[str, str] = {}
    eq_counter = 0
    subeq: dict | None = None
    fn_counter = 0
    raw_footnotes: dict[int, str] = {}

    def _take_footnote(arg: str) -> str:
        nonlocal fn_counter
        fn_counter += 1
        num = fn_counter
        raw_footnotes[num] = arg
        return f"[^{num}]"

    def next_num() -> str:
        nonlocal eq_counter
        if subeq is None:
            eq_counter += 1
            return str(eq_counter)
        if not subeq["i"]:
            eq_counter += 1
        subeq["i"] += 1
        return f"{eq_counter}{chr(96 + subeq['i'])}"

    def _math(latex_str: str) -> str:
        out = expand_macros(latex_str, macros)
        out = re.sub(r"\\bm(?![A-Za-z])", r"\\boldsymbol", out)
        out = re.sub(r"\\(?:hfill|Halmos|qed)(?![A-Za-z])", "", out)
        return re.sub(r"\n\s*\n+", "\n", out).strip()

    def reg_im(latex_str: str) -> str:
        clean = _math(latex_str)
        if not clean:
            return ""
        if clean not in im_by_tex:
            key = f"{len(im_by_tex) + 1:04d}"
            im_by_tex[clean] = key
            inline_math[key] = clean
        return f"⟦IM:{im_by_tex[clean]}⟧"

    def _extract_tag(s: str) -> tuple[str | None, str]:
        tm = re.search(r"\\tag\*?(?![A-Za-z])", s)
        if not tm:
            return None, s
        arg, end = read_group(s, tm.end())
        if arg is None:
            return None, s
        return arg.strip(), (s[: tm.start()] + " " + s[end:]).strip()

    def _normalize_eq_tag(raw: str) -> str:
        s = raw.strip()
        for _ in range(4):
            prev = s
            if len(s) >= 2 and s[0] == "$" and s[-1] == "$":
                s = s[1:-1].strip()
            elif s.startswith(r"\(") and s.endswith(r"\)"):
                s = s[2:-2].strip()
            elif s.startswith(r"\ensuremath"):
                inner, end = read_group(s, len(r"\ensuremath"))
                if inner is not None and not s[end:].strip():
                    s = inner.strip()
            if s == prev:
                break
        for cmd in ("text", "textrm", "mathrm", "mathbf", "textbf", "mathit", "textit", "mathsf", "mathcal", "boldsymbol", "operatorname"):
            s = replace_command(s, cmd, lambda a: a)
        sym_map = {
            "star": "star", "ast": "ast", "dagger": "dagger", "ddagger": "ddagger",
            "prime": "prime", "diamond": "diamond", "circ": "circ", "bullet": "bullet",
            "sharp": "sharp", "flat": "flat",
        }
        s = re.sub(r"\\([A-Za-z]+)", lambda m: sym_map.get(m.group(1), m.group(1)), s)
        s = s.replace("'", "p").replace("*", "star")
        s = re.sub(r"\s+", "-", s)
        s = re.sub(r"[^A-Za-z0-9._-]+", "", s)
        s = re.sub(r"-{2,}", "-", s).strip(".-_")
        return s

    def _unique_eq_key(candidate: str) -> str:
        if candidate not in equations:
            return candidate
        idx = 2
        while f"{candidate}-{idx}" in equations:
            idx += 1
        return f"{candidate}-{idx}"

    def reg_eq(env_name: str, inner: str, inline_context: bool = False) -> str:
        nonlocal eq_counter
        clean = _math(inner)
        numberless = bool(re.search(r"\\(?:nonumber|notag)\b", clean)) and len(_split_top_level_rows(clean)) <= 1
        if env_name.endswith("*") or numberless:
            if env_name.startswith(("align", "eqnarray", "gather")):
                wrap0 = "gathered" if env_name.startswith("gather") else "aligned"
                clean = f"\\begin{{{wrap0}}}\n{clean}\n\\end{{{wrap0}}}"
            clean_no_lbl = re.sub(r"\\(?:label\{[^{}]+\}|nonumber\b|notag\b)", "", clean).strip()
            tok = reg_im(rf"\displaystyle {clean_no_lbl}")
            return f" {tok} " if inline_context else f"\n\n{tok}\n\n"

        # Multi-row numbered align/gather: assign numbers to every non-\nonumber row (fixes M9)
        if env_name in MULTIROW_NUMBERED_ENVS:
            rows = _split_top_level_rows(clean)
            if len(rows) > 1:
                row_nums: list[str] = []
                cleaned_rows: list[str] = []
                per_row_tags: list[str] = []
                pending: list[str] = []
                for r in rows:
                    r_labels = re.findall(r"\\label\{([^{}]+)\}", r)
                    has_nonum = bool(re.search(r"\\(?:nonumber|notag)\b", r))
                    r_clean = re.sub(r"\\(?:label\{[^{}]+\}|nonumber\b|notag\b)", "", r).strip()
                    raw_tag, r_clean = _extract_tag(r_clean)
                    if raw_tag is not None:
                        num = _normalize_eq_tag(raw_tag) or next_num()
                        row_nums.append(num)
                    elif not has_nonum and r_clean:
                        num = next_num()
                        row_nums.append(num)
                    else:
                        num = ""
                    pending += r_labels  # a label on a \nonumber row belongs to the next numbered one
                    if num:
                        for lb in pending:
                            label_to_eqnum[lb] = f"Equation ({num})"
                        pending = []
                    if r_clean or num:
                        cleaned_rows.append(r_clean)
                        per_row_tags.append(num)

                for lb in pending if row_nums else []:
                    label_to_eqnum[lb] = f"Equation ({row_nums[-1]})"
                wrap = "aligned" if env_name in ("align", "eqnarray") else "gathered"
                combined_tex = f"\\begin{{{wrap}}}\n" + " \\\\\n".join(cleaned_rows) + f"\n\\end{{{wrap}}}"
                if not row_nums:
                    tok = reg_im(rf"\displaystyle {combined_tex}")
                    return f" {tok} " if inline_context else f"\n\n{tok}\n\n"
                tag_key = _unique_eq_key(f"{row_nums[0]}-{row_nums[-1]}" if len(row_nums) > 1 else row_nums[0])
                equations[tag_key] = combined_tex
                if len(cleaned_rows) > 1:
                    eq_row_tags[tag_key] = per_row_tags
                tok = f"⟦EQ:{tag_key}⟧"
                return f"\n{tok}\n" if inline_context else f"\n\n{tok}\n\n"

        labels = re.findall(r"\\label\{([^{}]+)\}", clean)
        clean_no_lbl = re.sub(r"\\(?:label\{[^{}]+\}|nonumber\b|notag\b)", "", clean).strip()
        raw_tag, clean_no_lbl = _extract_tag(clean_no_lbl)
        if raw_tag is not None:
            num = _unique_eq_key(_normalize_eq_tag(raw_tag) or next_num())
        else:
            num = next_num()
        if env_name.startswith("align") or env_name.startswith("eqnarray"):
            clean_no_lbl = f"\\begin{{aligned}}\n{clean_no_lbl}\n\\end{{aligned}}"
        elif env_name.startswith("gather"):
            clean_no_lbl = f"\\begin{{gathered}}\n{clean_no_lbl}\n\\end{{gathered}}"
        equations[num] = clean_no_lbl
        for lb in labels:
            label_to_eqnum[lb] = f"Equation ({num})"
        tok = f"⟦EQ:{num}⟧"
        return f"\n{tok}\n" if inline_context else f"\n\n{tok}\n\n"

    # Protect theorem/proof blocks first so internal equations don't fracture them (fixes M9)
    protected_blocks: list[tuple[str, str, str]] = []

    def _protect_thm_blocks(src: str) -> str:
        out = src
        for env_en, label_ja in ((e, i["ja"]) for e, i in thm_specs.items()):
            def _sub_thm(tm: re.Match, lj: str = label_ja) -> str:
                opt = f"（{tm.group(2).strip()}） " if tm.group(2) else ""
                idx = len(protected_blocks)
                num = f" {tm.group(1)}" if tm.group(1) else ""
                protected_blocks.append(("theorem", lj + num, opt + tm.group(3).strip()))
                return f"\n\n@@PROTBLOCK:{idx}@@\n\n"
            out = re.sub(rf"\\begin\{{{re.escape(env_en)}\}}(?:<<NUM:([^<>]*)>>)?\s*(?:\[([^\]]*)\])?(.*?)\\end\{{{re.escape(env_en)}\}}", _sub_thm, out, flags=re.S)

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
        processed: dict[int, str] = {}

        def _dispatch(m: re.Match) -> str:
            nonlocal subeq, eq_counter
            if m.group(4) is not None:
                subeq = {"i": 0}
                for lb in re.findall(r"\\label\{([^{}]+)\}", m.group(4)):
                    label_to_eqnum[lb] = f"Equation ({eq_counter + 1})"
                return ""
            if m.group(5) is not None:
                subeq = None
                return ""
            if m.group(3) is not None:
                i = int(m.group(3))
                processed_prot[i] = (protected_blocks[i][0], protected_blocks[i][1],
                                     process_math_and_macros(protected_blocks[i][2], inside_block=True))
                return m.group(0)
            env, inner = m.group(1), m.group(2)
            base = env.rstrip("*")
            if base in ("alignat", "IEEEeqnarray"):  # drop the mandatory column argument
                _, k = read_group(inner, 0, "[", "]")
                _, k = read_group(inner, k)
                inner = inner[k:]
            if base in ENV_AS:
                env = ENV_AS[base] + ("*" if env.endswith("*") else "")
            return reg_eq(env, inner, inline_context=inside_block)

        both = re.compile(env_pat.pattern + r"|@@PROTBLOCK:(\d+)@@|@@SUBEQB@@((?:\s*\\label\{[^{}]+\})*)|(@@SUBEQE@@)", re.S)
        out = both.sub(_dispatch, chunk)
        verbs: list[str] = []
        out = _stash_verb(out, verbs, "PMVERB")
        sep = "\n" if inside_block else "\n\n"
        out = re.sub(r"(?<!\\)\\\[(.*?)\\\]", lambda m: sep + reg_im(rf"\displaystyle {m.group(1)}") + sep, out, flags=re.S)
        out = re.sub(r"\$\$(.+?)\$\$", lambda m: sep + reg_im(rf"\displaystyle {m.group(1)}") + sep, out, flags=re.S)
        out = re.sub(r"\\\((.+?)\\\)", lambda m: reg_im(m.group(1)), out, flags=re.S)
        out = re.sub(r"(?<!\\)\$(?!\$)(.+?)(?<!\\)\$", lambda m: reg_im(m.group(1)), out, flags=re.S)
        out = _prose(expand_macros(out, macros))
        if verbs:
            out = re.sub(r"@@PMVERB:(\d+)@@", lambda m: f"`{verbs[int(m.group(1))]}`", out)
        if inside_block:
            # Collapse blank lines inside a single theorem/proof so it stays one coherent paragraph
            out = re.sub(r"\n\s*\n+", "\n", out.strip())
        return out

    def _format_cite(cmd: str, keys: list[str]) -> str:
        if not all(k in cites for k in keys):
            return "[" + ", ".join(keys) + "]"
        if cmd in ("citet", "textcite", "textcites"):
            return "; ".join(f"{cites[k][0]} ({cites[k][1]})" for k in keys)
        joined = "; ".join(f"{cites[k][0]}, {cites[k][1]}" for k in keys)
        return joined if cmd == "citealp" else f"({joined})"

    def _cite(m: re.Match) -> str:
        cmd, keys = m.group(1), [k.strip() for k in m.group(2).split(",") if k.strip()]
        return _format_cite(cmd, keys)

    def _cites_multi(m: re.Match) -> str:
        cmd = m.group(1)
        keys = [k.strip() for grp in re.findall(r"\{([^{}]+)\}", m.group(2)) for k in grp.split(",") if k.strip()]
        return _format_cite(cmd, keys)

    def _to_roman(n: int) -> str:
        vals = [(1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")]
        res = []
        for v, sym in vals:
            while n >= v:
                res.append(sym)
                n -= v
        return "".join(res) or str(n)

    def _to_alpha(n: int) -> str:
        res = []
        while n > 0:
            n, r = divmod(n - 1, 26)
            res.append(chr(ord("a") + r))
        return "".join(reversed(res)) or "a"

    def _format_enum_label(opt: str, n: int) -> str:
        pat = opt.strip()
        if "label=" in pat:
            idx = pat.index("label=") + len("label=")
            braced, _ = read_group(pat, idx)
            if braced is not None:
                pat = braced.strip()
            else:
                pat = pat[idx:].split(",", 1)[0].strip()
        if r"\roman*" in pat:
            return pat.replace(r"\roman*", _to_roman(n))
        if r"\Roman*" in pat:
            return pat.replace(r"\Roman*", _to_roman(n).upper())
        if r"\alph*" in pat:
            return pat.replace(r"\alph*", _to_alpha(n))
        if r"\Alph*" in pat:
            return pat.replace(r"\Alph*", _to_alpha(n).upper())
        if r"\arabic*" in pat:
            return pat.replace(r"\arabic*", str(n))
        if pat:
            if re.search(r"(?<![A-Za-z])i(?![A-Za-z])", pat) and not re.search(r"[a-hj-zA-Z]", pat):
                return re.sub(r"(?<![A-Za-z])i(?![A-Za-z])", _to_roman(n), pat, count=1)
            if re.search(r"(?<![A-Za-z])I(?![A-Za-z])", pat) and not re.search(r"[a-zA-HJ-Z]", pat):
                return re.sub(r"(?<![A-Za-z])I(?![A-Za-z])", _to_roman(n).upper(), pat, count=1)
            if re.search(r"(?<![A-Za-z])a(?![A-Za-z])", pat) and not re.search(r"[b-zA-Z]", pat):
                return re.sub(r"(?<![A-Za-z])a(?![A-Za-z])", _to_alpha(n), pat, count=1)
            if re.search(r"(?<![A-Za-z])A(?![A-Za-z])", pat) and not re.search(r"[a-zB-Z]", pat):
                return re.sub(r"(?<![A-Za-z])A(?![A-Za-z])", _to_alpha(n).upper(), pat, count=1)
            if re.search(r"(?<!\d)1(?!\d)", pat):
                return re.sub(r"(?<!\d)1(?!\d)", str(n), pat, count=1)
        return f"{n}."

    _LIST_TOK_RE = re.compile(r"\\(begin|end)\{(itemize|enumerate|description)\}|\\(item)(?![A-Za-z])")

    def _convert_lists(s: str) -> str:
        out_parts: list[str] = []
        stack: list[dict] = []
        pos = 0
        while True:
            m = _LIST_TOK_RE.search(s, pos)
            if not m:
                out_parts.append(s[pos:])
                break
            seg = s[pos : m.start()]
            if stack:
                seg = seg.rstrip(" \t\n")
            out_parts.append(seg)
            j = m.end()
            if m.group(1) == "begin":
                opt, j2 = read_group(s, j, "[", "]")
                if not stack:
                    out_parts.append("\n\n")
                stack.append({"env": m.group(2), "opt": opt or "", "count": 0})
                while j2 < len(s) and s[j2] in " \t\n":
                    j2 += 1
                pos = j2
            elif m.group(1) == "end":
                if stack:
                    stack.pop()
                if not stack:
                    out_parts.append("\n\n")
                while stack and j < len(s) and s[j] in " \t\n":
                    j += 1
                pos = j
            else:  # \item
                opt, j2 = read_group(s, j, "[", "]")
                while j2 < len(s) and s[j2] in " \t":
                    j2 += 1
                indent = "  " * max(0, len(stack) - 1)
                prefix = "\n" if (out_parts and not out_parts[-1].endswith("\n")) else ""
                if stack:
                    top = stack[-1]
                    if top["env"] == "description":
                        if opt is not None and opt.strip():
                            out_parts.append(f"{prefix}{indent}- {opt.strip()}: ")
                        else:
                            out_parts.append(f"{prefix}{indent}- ")
                    elif top["env"] == "enumerate":
                        top["count"] += 1
                        if opt is not None and opt.strip():
                            out_parts.append(f"{prefix}{indent}{opt.strip()} ")
                        else:
                            out_parts.append(f"{prefix}{indent}{_format_enum_label(top['opt'], top['count'])} ")
                    else:
                        if opt is not None and opt.strip():
                            out_parts.append(f"{prefix}{indent}- {opt.strip()} ")
                        else:
                            out_parts.append(f"{prefix}{indent}- ")
                else:
                    if opt is not None and opt.strip():
                        out_parts.append(f"\n- {opt.strip()} ")
                    else:
                        out_parts.append("\n- ")
                pos = j2
        return "".join(out_parts)

    def _prose(out: str) -> str:
        out = replace_command(out, "footnote", _take_footnote)
        out = re.sub(r"\\nocite\s*\*?\s*\{[^{}]*\}", "", out)
        out = re.sub(r"\\par(?![A-Za-z])", "\n\n", out)
        out = _convert_lists(out)
        out = re.sub(
            r"\\((?:paren|text|auto|foot|smart)?cites)\*?\s*(?:\([^)]*\)\s*){0,2}((?:\s*(?:\[[^\]]*\]\s*){0,2}\{[^{}]+\})+)",
            _cites_multi,
            out,
        )
        out = re.sub(
            r"\\((?:paren|text|auto|foot|smart|super|full)?cite[a-zA-Z]*)\*?\s*(?:\[[^\]]*\]\s*){0,2}\{([^{}]+)\}",
            _cite,
            out,
        )
        out = re.sub(r"\\(?:begin|end)\{(?:quote|quotation)\}", "\n\n", out)
        out = re.sub(
            r"\\begin\{(?:center|flushleft|flushright|minipage\*?|singlespace|onehalfspace|doublespace|spacing|sloppypar)\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?"
            r"|\\end\{(?:center|flushleft|flushright|minipage\*?|singlespace|onehalfspace|doublespace|spacing|sloppypar)\}",
            "",
            out,
        )
        # keep commands whose braces are consumed later (refs, labels, headings)
        held: list[str] = []
        out = re.sub(
            r"\\(?:(?:Cref|cref|autoref|eqref|ref|label)\*?\{[^{}]*\}|(?:section|subsection|subsubsection)\*?\{(?:[^{}]|\{[^{}]*\})*\})",
            lambda m: (held.append(m.group(0)), f"@@H{len(held) - 1}@@")[1], out)
        out = plain_text(out, unknown_envs=unknown_envs)
        return re.sub(r"@@H(\d+)@@", lambda m: held[int(m.group(1))], out)

    body = re.sub(r"\\begin\{(figure\*?)\}(?:\[[^\]]*\])?(.*?)\\end\{\1\}", _figure, body, flags=re.S)
    body = re.sub(r"\\begin\{(table\*?)\}(?:\[[^\]]*\])?(.*?)\\end\{\1\}", _table, body, flags=re.S)
    body = re.sub(r"\\begin\{(algorithm\*?)\}(?:\[[^\]]*\])?(.*?)\\end\{\1\}", _algorithm, body, flags=re.S)
    body = re.sub(
        r"\\begin\{algorithmic\}(?:\[[^\]]*\])?(.*?)\\end\{algorithmic\}",
        lambda m: "\n\n" + _format_algorithm_body(m.group(1)) + "\n\n",
        body,
        flags=re.S,
    )
    abstract_tex = replace_command(abstract_tex, "footnote", _take_footnote) if abstract_tex else ""
    body = replace_command(body, "footnote", _take_footnote)

    processed_prot: list[tuple[str, str, str]] = []
    body_with_prot = _protect_thm_blocks(body)
    processed_prot.extend([("", "", "")] * len(protected_blocks))
    abs_processed = process_math_and_macros(abstract_tex) if abstract_tex else ""
    body_processed = process_math_and_macros(body_with_prot, inside_block=False)

    def _resolve_refs(s: str, *, in_math: bool = False) -> str:
        s = resolve_references(s, label_to_eqnum, missing_refs, in_math=in_math)
        s = re.sub(r"[ \t]*\\label\{[^{}]+\}", "", s)
        return re.sub(r"\n(?:[ \t]*\n)+", "\n", s) if in_math else s

    processed_footnotes: dict[int, str] = {}
    idx_fn = 0
    while idx_fn < len(raw_footnotes):
        fn_keys = sorted(k for k in raw_footnotes if k not in processed_footnotes)
        if not fn_keys:
            break
        for fn_num in fn_keys:
            fn_txt = process_math_and_macros(raw_footnotes[fn_num], inside_block=True)
            fn_txt = re.sub(r"\n\s*\n+", "\n", fn_txt).strip()
            processed_footnotes[fn_num] = _resolve_refs(fn_txt)
        idx_fn += len(fn_keys)

    abs_processed = _resolve_refs(abs_processed)
    body_processed = _resolve_refs(body_processed)
    processed_prot = [(k, l, _resolve_refs(t)) for (k, l, t) in processed_prot]
    for store in (equations, inline_math):
        for key in store:
            store[key] = _resolve_refs(store[key], in_math=True)
    for tsv_file in sorted((paper_dir / "rebuild/tables").glob("*.tsv")):
        tsv_file.write_text(_resolve_refs(tsv_file.read_text(encoding="utf-8-sig")), encoding="utf-8", newline="\n")
    title_clean = re.sub(r"\s+", " ", plain_text(expand_macros(raw_title, macros))).strip()
    raw_title = title_clean or raw_title

    cells = [c for f in sorted((paper_dir / "rebuild/tables").glob("*.tsv")) for c in [f.read_text(encoding="utf-8-sig")]]
    for chunk in [*equations.values(), *inline_math.values(), *cells,
                  *(body_ for _, _, body_ in macros.values())]:
        if hit := unsafe_tex(chunk):
            raise RuntimeError(f"Unsafe TeX primitive {hit!r} in math / table / macro; refusing to ingest")

    sections_dir = paper_dir / "sections"
    rebuild_dir = paper_dir / "rebuild"
    meta_dir = paper_dir / "meta"
    sections_dir.mkdir(parents=True, exist_ok=True)
    rebuild_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    structure_paragraphs: dict[str, dict] = {}
    children_spec = []
    emitted_fn_nums: set[int] = set()

    def _append_section_footnotes(stem: str, clean_paras: list[str]) -> None:
        if not processed_footnotes:
            return
        scan_chunks: list[str] = []
        for p in clean_paras:
            scan_chunks.append(p)
            for tm in re.finditer(r"⟦TABLE:([A-Za-z0-9._-]+)⟧", p):
                tid = tm.group(1)
                tsv_path = paper_dir / "rebuild/tables" / f"table-{tid}.tsv"
                if tsv_path.is_file():
                    scan_chunks.append(tsv_path.read_text(encoding="utf-8-sig"))
        for m_fn in re.finditer(r"\[\^(\d+)\]", "\n".join(scan_chunks)):
            fn_num = int(m_fn.group(1))
            if fn_num in processed_footnotes and fn_num not in emitted_fn_nums:
                emitted_fn_nums.add(fn_num)
                p_i = len(clean_paras) + 1
                fn_para = re.sub(r"\n\s*\n+", "\n", f"[^{fn_num}] {processed_footnotes[fn_num]}".strip())
                clean_paras.append(fn_para)
                structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "footnote", "num": str(fn_num)}

    if abs_processed.strip():
        stem = "00-abstract"
        abs_paras = [re.sub(r"\n\s*\n+", "\n", p.strip()) for p in re.split(r"\n\s*\n", abs_processed.strip()) if p.strip()]
        _append_section_footnotes(stem, abs_paras)
        (sections_dir / f"{stem}.txt").write_text("\n\n".join(abs_paras) + "\n", encoding="utf-8", newline="\n")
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
                clean_paras.append(re.sub(r"\n\s*\n+", "\n", h_body.strip()))
                structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "heading", "level": int(lvl_s)}
            elif rp.startswith("@@CAPTION:"):
                key, cap_body = rp.removeprefix("@@CAPTION:").split("@@", 1)
                clean_paras.append(re.sub(r"\n\s*\n+", "\n", cap_body.strip()))
                structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "caption", "asset_key": key}
            elif rp.startswith("@@PROTBLOCK:") and rp.endswith("@@"):
                b_idx = int(rp.removeprefix("@@PROTBLOCK:").removesuffix("@@"))
                pkind, plabel, pbody = processed_prot[b_idx]
                if pkind == "theorem":
                    clean_paras.append(re.sub(r"\n\s*\n+", "\n", f"{plabel}. {pbody}".strip()))
                    structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "theorem", "label": plabel}
                else:
                    clean_paras.append(re.sub(r"\n\s*\n+", "\n", pbody.strip()))
                    structure_paragraphs[f"{stem}:{p_i}"] = {"kind": "proof"}
            else:
                clean_paras.append(re.sub(r"\n\s*\n+", "\n", rp.strip()))
        _append_section_footnotes(stem, clean_paras)
        if clean_paras:
            (sections_dir / f"{stem}.txt").write_text("\n\n".join(clean_paras) + "\n", encoding="utf-8", newline="\n")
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
            slug = re.sub(r"[^a-z0-9]+", "-", re.sub(r"^(?:\d+|[A-Z])(?:\.\d+)*\.\s+", "", sec_title).lower()).strip("-")[:24] or f"sec{sec_num}"
            stem = f"{sec_num:02d}-{slug}"
            _write_section_chunk(stem, sec_title, body_processed[start_char:end_char])

    if references:
        stem = "99-references"
        (sections_dir / f"{stem}.txt").write_text("\n\n".join(references) + "\n", encoding="utf-8", newline="\n")
        children_spec.append({"key": stem, "title": "参考文献", "file": f"{stem}.md", "parts": [stem]})

    used = " ".join([*equations.values(), *inline_math.values()])
    leftover = [n for n in macros if re.search(r"\\" + n + r"(?![A-Za-z])", used) and macros[n][1] is None]
    if leftover:
        (rebuild_dir / "macros.tex").write_text("".join(
            rf"\providecommand{{\{n}}}" + (f"[{macros[n][0]}]" if macros[n][0] else "") + f"{{{macros[n][2]}}}\n"
            for n in leftover), encoding="utf-8", newline="\n")

    eq_payload: dict = {"equations": equations, "unresolved": []}
    if eq_row_tags:
        eq_payload["row_tags"] = eq_row_tags
    (rebuild_dir / "equations.json").write_text(
        json.dumps(eq_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    newline="\n")
    (rebuild_dir / "inline-math.json").write_text(
        json.dumps({"inline": inline_math, "unresolved": []}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    newline="\n")
    (meta_dir / "structure.json").write_text(
        json.dumps({"version": 1, "source": "tex", "paragraphs": structure_paragraphs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    newline="\n")
    citation = build_citation(expanded, fallback_year_from=f"{paper_dir.name} {main_tex.stem}")
    page_map_path = meta_dir / "page_map.json"
    if page_map_path.is_file() and citation:
        page_map = json.loads(page_map_path.read_text(encoding="utf-8-sig"))
        hub = page_map.setdefault("hub", {})
        if not hub.get("citation"):
            hub["citation"] = citation
            page_map_path.write_text(json.dumps(page_map, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if not page_map_path.is_file():
        page_map_path.write_text(
            json.dumps(
                {
                    "hub": {"title": raw_title, "citation": citation},
                    "verbatim_parts": ["99-references"] if references else [],
                    "children": children_spec,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        newline="\n")
    if not (rebuild_dir / "glossary.json").is_file():
        (rebuild_dir / "glossary.json").write_text(
            json.dumps({"terms": [], "symbols": []}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        newline="\n")

    for env_name in unknown_envs:
        fig_warnings.append(f"unknown environment stripped (content preserved): {env_name}")

    return {
        "paper_dir": str(paper_dir),
        "sections": len(children_spec),
        "equations": len(equations),
        "inline_math": len(inline_math),
        "macros": len(macros),
        "abstract": bool(abs_processed.strip()),
        "figures": counters["figure"],
        "tables": counters["table"],
        "references": len(references),
        "unresolved_refs": sorted(missing_refs),
        "warnings": fig_warnings,
    }


def main() -> int:
    configure_utf8_stdio()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("main_tex", type=Path)
    ap.add_argument("paper_dir", type=Path)
    args = ap.parse_args()
    res = ingest_tex_to_paper(args.main_tex, args.paper_dir)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
