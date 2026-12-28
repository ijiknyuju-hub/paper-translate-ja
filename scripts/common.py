#!/usr/bin/env python3
"""Lowest layer (no internal imports): UTF-8 stdio, hashing, atomic writes, subprocesses, math/TeX text checks."""
from __future__ import annotations

import codecs
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

# Hashed after CRLF -> LF so a Windows checkout and a macOS checkout produce the same stamp.
TEXT_SUFFIXES = frozenset({".txt", ".tsv", ".json", ".tex", ".md", ".base"})


def configure_utf8_stdio() -> None:
    """Windows cp932 pipes cannot encode `⟦`."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- hashing and writing

def strip_digit_commas(text: str) -> str:
    """`3,000` -> `3000`, so number checks ignore thousands separators."""
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)


PCT_RANGE_RE = re.compile(r"(?<=\d%)[\-−](?=\d+(?:\.\d+)?%)")


def normalize_pct_ranges(text: str) -> str:
    """Normalize two-sided percentage ranges (`5%-20%` -> `5%–20%`) without masking signed numbers."""
    return PCT_RANGE_RE.sub("–", text)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.removeprefix("\ufeff").replace("\r\n", "\n").encode("utf-8"))


def sha256_file(path: Path) -> str:
    path = Path(path)
    data = path.read_bytes()
    if path.suffix.lower() in TEXT_SUFFIXES:
        data = data.removeprefix(codecs.BOM_UTF8).replace(b"\r\n", b"\n")
    return sha256_bytes(data)


# Read once at import: `os.umask` is process-wide, so toggling it from worker threads can leave it at 0.
_PROCESS_UMASK = os.umask(0)
os.umask(_PROCESS_UMASK)


def atomic_write_text(path: Path, content: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        mode = path.stat().st_mode & 0o777
    else:
        mode = 0o666 & ~_PROCESS_UMASK
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                         delete=False, encoding="utf-8", newline="\n") as handle:
            tmp = Path(handle.name)
            handle.write(content)
        os.chmod(tmp, mode)
        for delay in (0.15, 0.3, None):  # PDF viewers / editors on Windows hold short-lived locks
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                if delay is None:
                    raise PermissionError(
                        f"Cannot write {path}: file is locked by another process (close PDF/editor viewer and retry)"
                    ) from exc
                time.sleep(delay)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def atomic_write_json(path: Path, obj: Any) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def update_translation_meta(
    path: Path,
    source: Path,
    *,
    reason: str,
    create_if_missing: bool = True,
    refresh_source_hash: bool = False,
) -> None:
    """Refresh `<path>.meta.json` hashes and manual provenance after an automated fix."""
    meta_path = Path(str(path) + ".meta.json")
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    elif create_if_missing:
        meta = {
            "version": 2,
            "backend": "manual",
            "model": "manual",
            "source_hash": sha256_text(source.read_text(encoding="utf-8-sig")),
        }
    else:
        return
    if refresh_source_hash or "source_hash" not in meta:
        meta["source_hash"] = sha256_text(source.read_text(encoding="utf-8-sig"))
    meta.update(
        result="manual",
        reason=reason,
        date=str(date.today()),
        output_hash=sha256_text(path.read_text(encoding="utf-8-sig")),
    )
    atomic_write_json(meta_path, meta)


# ---------------------------------------------------------------- subprocess

def run_utf8(cmd: list[str], *, stdin: str | None = None, cwd: Path | None = None, timeout: int = 300,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [str(c) for c in cmd]
    if "/" not in cmd[0] and "\\" not in cmd[0]:
        cmd[0] = shutil.which(cmd[0]) or cmd[0]  # resolves `.cmd` / `.exe` on Windows
    child_env = dict(os.environ if env is None else env)
    for nested_var in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        if env is None or nested_var not in env:
            child_env.pop(nested_var, None)
    child_env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    return subprocess.run(cmd, input=stdin if stdin is not None else "", capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout, cwd=cwd, env=child_env)


# ---------------------------------------------------------------- paper source

def find_source_pdf(root: Path) -> Path | None:
    """The local source PDF named in SOURCE.txt (URLs are skipped; `C:\\...` and relative paths work)."""
    root = Path(root)
    src = root / "SOURCE.txt"
    if not src.is_file():
        return None
    for line in src.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or re.match(r"^[a-zA-Z]{2,}://", s):
            continue
        variants = [s] if os.sep == "\\" else [s, s.replace("\\", "/")]
        for variant in variants:
            cand = Path(variant).expanduser()
            candidates = [cand if cand.is_absolute() else root / cand]
            if not cand.is_absolute() and root.name in cand.parts:  # `papers/<id>/x.pdf`, from the repository root
                candidates.append(root.resolve().parent.parent / cand)
            for path in candidates:
                if path.suffix.lower() == ".pdf" and path.is_file():
                    return path
    return None


# ---------------------------------------------------------------- `$...$` in table cells

INLINE_DOLLAR_RE = re.compile(r"\$(?!\s)(?:\\.|[^$\\])+(?<!\s)\$")
_CJK_RE = re.compile(r"[\u3000-\u30ff\u4e00-\u9fff\uff0c]")
_PROSE_WORD_RE = re.compile(
    r"(?<![A-Za-z])(?:and|or|vs|to|per|for|with|the|of|in|at|is|was|each|then|than|from|million|billion|usd|hkd)"
    r"(?![A-Za-z^_({])", re.I)
_LONG_WORD_RE = re.compile(r"(?<=\s)[A-Za-z]{4,}(?![A-Za-z^_({])")
_TEXT_CMD_RE = re.compile(r"\\(?:text|textrm|textit|mathrm|mbox|operatorname\*?)\s*\{[^{}]*\}")
_UNIT_AMOUNT_RE = re.compile(r"\d[\d,.]*\s*/\s*(?:h|hr|min|sec|s|km|m|veh|pax|day|trip)")
_SUFFIX_AMOUNT_RE = re.compile(r"\d[\d,.]*\s*(?:million|billion|[MKk]|USD|HKD)")


def _outside_braces(s: str) -> str:
    n = 1
    while n:
        s, n = re.subn(r"\{[^{}]*\}", " ", s)
    return s


def _japanese_prose(inner: str) -> bool:
    """Japanese outside every `{...}` group: two currency signs around running text, not a formula."""
    return bool(_CJK_RE.search(_outside_braces(inner)))


def _broken_amount(inner: str) -> bool:
    """For a span that starts with a digit: running text or a cut-off fragment between two currency signs."""
    s = inner.strip()
    if _japanese_prose(s) or _UNIT_AMOUNT_RE.fullmatch(s) or _SUFFIX_AMOUNT_RE.fullmatch(s):
        return True
    bare = re.sub(r"\\[A-Za-z]+|\\.", " ", _outside_braces(_TEXT_CMD_RE.sub(" ", s)))
    if _PROSE_WORD_RE.search(bare) or _LONG_WORD_RE.search(bare):
        return True
    if s[-1:] in ("-", "–", "—", "/", ",", ";", ":", "(", "[") or re.search(r"[\s,(](?:HK|US|NT)$", s):
        return True
    plain = re.sub(r"\\.", "", s)
    if "()" in plain:  # empty parentheses: debris from text extraction
        return True
    return "\\" not in s and plain.count("(") != plain.count(")")  # `10,000 (HK`


def is_math_dollar_span(span: str) -> bool:
    """`span` includes both `$`."""
    inner = span[1:-1]
    if not inner or inner[0] in "/)]":
        return False
    if inner[0] in "0123456789":
        return not _broken_amount(inner)
    return not _japanese_prose(inner)


def looks_like_currency_span(inner: str) -> bool:
    """Distinguish `$10 ... $20` prose between two currency amounts from real LaTeX math."""
    s = inner.strip()
    return not s or not is_math_dollar_span(f"${s}$")


def _literal_dollar(cell: str, i: int) -> bool:
    """`\\$`, or the unit label `($)` / `（$）`: never a math delimiter."""
    head = cell[:i]
    if (len(head) - len(head.rstrip("\\"))) % 2:
        return True
    return i > 0 and cell[i - 1] in "(（" and cell[i + 1 : i + 2] in (")", "）")


def cell_math_matches(cell: str):
    pos = 0
    while m := INLINE_DOLLAR_RE.search(cell, pos):
        span = m.group(0)
        next_is_digit = cell[m.end() : m.end() + 1] in tuple("0123456789")
        # A `$` followed by a digit opens the next currency amount unless this span starts with non-digit LaTeX.
        closes_before_amount = next_is_digit and (
            span[1:2] in tuple("0123456789") or not any(ch in span for ch in "\\^_{}")
        )
        if (not _literal_dollar(cell, m.start()) and not _literal_dollar(cell, m.end() - 1)
                and not closes_before_amount
                and is_math_dollar_span(span)):
            pos = m.end()
            yield m
        else:
            pos = m.start() + 1  # the closing `$` may open the next formula


def extract_cell_math_spans(cell: str) -> list[str]:
    return [m.group(0) for m in cell_math_matches(cell)]


def sub_cell_math_spans(cell: str, fn) -> str:
    """Replace each real `$math$` span with `fn(match)`; currency is left alone."""
    out, last = [], 0
    for m in cell_math_matches(cell):
        out += [cell[last : m.start()], fn(m)]
        last = m.end()
    return "".join(out) + cell[last:]


def strip_cell_math_spans(cell: str) -> str:
    return sub_cell_math_spans(cell, lambda m: "")


# ---------------------------------------------------------------- untrusted TeX

UNSAFE_TEX_RE = re.compile(
    r"\^\^|\\(?:directlua|latelua|luaexec|luadirect|luafunction|luabytecode|pdfprimitive|"
    r"ExplSyntaxOn|ProvidesExpl(?:Package|Class|File)|ExplLoaderFileDate|scantokens|"
    r"write|read|immediate|openin|openout|input|include|InputIfFileExists|"
    r"catcode|csname|pgfplotstableread|pgfplotstabletypesetfile)(?![A-Za-z])"
    r"|\\(?:lua|sys|iow|ior|file)_[A-Za-z_]+:"
    r"|\\addplot3?\s*\+?\s*(?:\[[^\]]*\]\s*)?(?:table|file|gnuplot|shell)(?![A-Za-z])"
)


def unsafe_tex(snippet: str) -> str | None:
    """First file / shell / Lua primitive (or `^^` hex escape) in untrusted TeX that would be compiled."""
    m = UNSAFE_TEX_RE.search(snippet)
    return m.group(0) if m else None
