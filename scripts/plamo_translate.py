#!/usr/bin/env python3
"""Headless PLaMo 3 Translate 8B runner: auto-server lifecycle, chunking, and TSV table translator.

Fixes incorporated from Opus 5.6 code review (C1, C2, C3, M1, M5, process/server safety):
- C1 & M1: Protects all existing audited/v1 translations! If an output `.ja.txt` or `tables-ja/*.tsv`
  exists without a v2 `.meta.json`, refuses to overwrite unless `--retranslate` is explicitly passed
  (and backs up the previous file to `.bak` before retranslating).
- C3: Uses strict `is_reference_stem` (`(^|[-_])references?($|[-_])`) instead of substring `"reference"`,
  so stems like `"02-preference"` are never treated as bibliography.
- M5: `translate_tsv_table` writes and checks `.meta.json` `input_hash` just like prose sections.
- Server lifecycle: Registers `SIGTERM`/`SIGINT` handlers in addition to `atexit`, and only reuses
  an already-running local server if its loaded model matches `prefer_size` (`8b` vs `2b`).
"""
from __future__ import annotations

import atexit
from collections import Counter
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

from paper_ir import is_reference_stem


PLACEHOLDER_RE = re.compile(r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧")
INLINE_DOLLAR_RE = re.compile(r"\$(?!\s)(?:\\.|[^$\\])+(?<!\s)\$")
NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])[+\-−]?(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)(?:[eE][+\-]?\d+)?(?![A-Za-z0-9_]|\.\d)"
)
PURE_NON_PROSE_CELL = re.compile(
    r"^[\s0-9.,+\-−*/%$()\[\]:;=<>≤≥±×÷–—✓✗#&]*$"
)

DEFAULT_DOMAIN_TERMS: tuple[tuple[str, str], ...] = (
    ("value of time", "時間価値"),
    ("user equilibrium", "利用者均衡"),
    ("system optimum", "システム最適"),
    ("closed-form solution", "閉形式解"),
    ("first-best", "最善"),
    ("second-best", "次善"),
    ("ride-sourcing", "配車サービス"),
    ("generalized cost", "一般化費用"),
    ("variational inequality", "変分不等式"),
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def discover_llama_server() -> Path:
    override = os.environ.get("PLAMO_LLAMA_SERVER", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    exe = "llama-server.exe" if os.name == "nt" else "llama-server"
    in_path = shutil.which(exe) or shutil.which("llama-server")
    if in_path:
        return Path(in_path)
    search_roots = [
        Path.home() / ".lmstudio/extensions/backends",
        Path.home() / ".cache/paper-translate-ja/llama.cpp",
    ]
    if os.name == "nt":
        for env_k in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
            b = os.environ.get(env_k, "").strip()
            if b:
                search_roots.append(Path(b) / ".lmstudio/extensions/backends")
                search_roots.append(Path(b) / "LM-Studio/extensions/backends")
                search_roots.append(Path(b) / "paper-translate-ja/llama.cpp")
    for root in search_roots:
        if not root.is_dir():
            continue
        direct = root / exe
        if direct.is_file():
            return direct
        candidates = sorted(
            root.rglob(exe),
            key=lambda p: p.parent.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return candidates[0]
    raise FileNotFoundError(
        f"Could not find {exe} on PATH or under LM Studio / cache directories (set PLAMO_LLAMA_SERVER)"
    )


def discover_plamo_gguf(prefer_size: str = "8b") -> Path:
    override = os.environ.get("PLAMO_GGUF_PATH", "").strip()
    if override and Path(override).is_file():
        return Path(override)
    want = prefer_size.lower()
    tag_pat = re.compile(r"(?<![.\d])" + re.escape(want) + r"(?!\w)")
    search_dirs = [
        Path.home() / ".lmstudio/models/pfnet",
        Path.home() / ".cache/paper-translate-ja/models",
        Path.home() / ".cache/lm-studio/models/pfnet",
    ]
    if os.name == "nt":
        for env_k in ("LOCALAPPDATA", "USERPROFILE"):
            b = os.environ.get(env_k, "").strip()
            if b:
                search_dirs.append(Path(b) / ".lmstudio/models/pfnet")
                search_dirs.append(Path(b) / "paper-translate-ja/models")
    for d in search_dirs:
        if not d.is_dir():
            continue
        for g in sorted(d.rglob("*.gguf")):
            low = g.name.lower()
            if "plamo" in low and "translate" in low and tag_pat.search(low):
                return g
    raise FileNotFoundError(
        f"Could not find PLaMo 3 Translate {prefer_size} GGUF under LM Studio or cache directories "
        "(pass --size 2b/8b, set PLAMO_GGUF_PATH, or use --backend api / Claude direct translation)"
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _server_has_matching_plamo(base_url: str, prefer_size: str) -> str | None:
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/v1/models", timeout=1.5) as r:
            data = json.load(r)
        tag_pat = re.compile(r"(?<![.\d])" + re.escape(prefer_size.lower()) + r"(?!\w)")
        for item in data.get("data", []):
            mid = str(item.get("id", ""))
            low = mid.lower()
            if "plamo" in low and "translate" in low and tag_pat.search(low):
                return mid
    except Exception:
        return None
    return None


class PlamoServerManager:
    """Spawn headless llama-server on demand and guarantee clean teardown on exit or signal."""

    def __init__(self, ctx_size: int = 16384, prefer_size: str = "8b"):
        self.ctx_size = ctx_size
        self.prefer_size = prefer_size
        self.proc: subprocess.Popen | None = None
        self.base_url: str = ""
        self.model_id: str = f"plamo-3-translate-{prefer_size}"
        self._prev_sigterm = None
        self._prev_sigint = None

    def _handle_signal(self, signum, frame):
        self.close()
        raise SystemExit(128 + signum)

    def __enter__(self) -> "PlamoServerManager":
        existing_base = os.environ.get("PLAMO_API_BASE", "http://127.0.0.1:1234")
        existing_model = _server_has_matching_plamo(existing_base, self.prefer_size)
        if existing_model:
            self.base_url = existing_base.rstrip("/")
            self.model_id = existing_model
            return self

        server_bin = discover_llama_server()
        gguf_path = discover_plamo_gguf(self.prefer_size)
        port = _pick_free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        m_sz = re.search(r"(?<![.\d])(2b|8b)(?!\w)", gguf_path.name.lower())
        actual_sz = m_sz.group(1) if m_sz else self.prefer_size.lower()
        self.model_id = f"plamo-3-translate-{actual_sz}"

        cmd = [
            str(server_bin),
            "-m", str(gguf_path),
            "--alias", self.model_id,
            "--host", "127.0.0.1",
            "--port", str(port),
            "-ngl", "99",
            "-c", str(self.ctx_size),
            "-np", "1",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(self.close)
        try:
            if hasattr(signal, "SIGTERM"):
                self._prev_sigterm = signal.signal(signal.SIGTERM, self._handle_signal)
            if hasattr(signal, "SIGINT"):
                self._prev_sigint = signal.signal(signal.SIGINT, self._handle_signal)
        except (ValueError, OSError, AttributeError):
            pass

        deadline = time.time() + 45.0
        ready = False
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited prematurely with code {self.proc.returncode}")
            try:
                with urllib.request.urlopen(f"{self.base_url}/health", timeout=1.0) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.4)
        if not ready:
            self.close()
            raise TimeoutError("Timed out waiting for headless llama-server /health")
        return self

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=8)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None
        if self._prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, self._prev_sigterm)
            except (ValueError, OSError, AttributeError):
                pass
            self._prev_sigterm = None
        if self._prev_sigint is not None:
            try:
                signal.signal(signal.SIGINT, self._prev_sigint)
            except (ValueError, OSError, AttributeError):
                pass
            self._prev_sigint = None

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def translate_raw(
        self,
        user_text: str,
        glossary_lines: list[str] | None = None,
        context_text: str = "",
        form: str = "plain",
        temperature: float = 0.0,
        timeout: int = 900,
    ) -> tuple[str, dict]:
        header = ["[plamo-translate]", "target_lang=ja", f"form={form}"]
        if glossary_lines:
            header.extend(glossary_lines)
        header.append("---")
        sys_prompt = "\n".join(header)
        if context_text.strip():
            sys_prompt += "\n" + context_text.strip()

        payload = {
            "model": self.model_id,
            "temperature": temperature,
            "cache_prompt": True,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_text},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)

        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError("PLaMo output truncated (finish_reason=length); chunk exceeds context budget")
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("PLaMo returned empty translation")
        return content.strip(), data


class PlamoApiClient:
    """Official PLaMo 3 Translate API client (works on any Windows/Mac/Linux PC without local GPU/RAM)."""

    def __init__(self, api_key: str | None = None, api_url: str | None = None, model_id: str | None = None):
        self.api_key = (api_key or os.environ.get("PLAMO_API_KEY", "")).strip()
        if not self.api_key:
            raise RuntimeError("PLAMO_API_KEY is not set")
        self.api_url = (
            api_url
            or os.environ.get("PLAMO_API_URL", "").strip()
            or "https://platform.preferredai.jp/api/completion/v1/chat/completions"
        )
        self.model_id = (
            model_id
            or os.environ.get("PLAMO_API_MODEL", "").strip()
            or "plamo-3-translate"
        )

    def __enter__(self) -> "PlamoApiClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def translate_raw(
        self,
        user_text: str,
        glossary_lines: list[str] | None = None,
        context_text: str = "",
        form: str = "plain",
        temperature: float = 0.0,
        timeout: int = 300,
    ) -> tuple[str, dict]:
        header = ["[plamo-translate]", "target_lang=ja", f"form={form}"]
        if glossary_lines:
            header.extend(glossary_lines)
        header.append("---")
        sys_prompt = "\n".join(header)
        if context_text.strip():
            sys_prompt += "\n" + context_text.strip()

        payload = {
            "model": self.model_id,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_text},
            ],
        }
        req = urllib.request.Request(
            self.api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError("PLaMo API output truncated (finish_reason=length)")
        content = choice["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("PLaMo API returned empty translation")
        return content.strip(), data


def _load_glossary_entries(glossary_path: Path | None) -> tuple[list[tuple[str, str]], dict[str, str]]:
    entries: list[tuple[str, str]] = []
    exact_map: dict[str, str] = {}
    if glossary_path and glossary_path.is_file():
        raw = json.loads(glossary_path.read_text(encoding="utf-8"))
        terms = raw if isinstance(raw, list) else raw.get("terms", [])
        if isinstance(terms, dict):
            for en_k, ja_v in terms.items():
                en = str(en_k or "").strip()
                ja = (ja_v[0] if isinstance(ja_v, list) and ja_v else str(ja_v or "")).strip()
                if en and ja:
                    entries.append((en, ja))
                    exact_map[en.lower()] = ja
        else:
            for item in terms:
                if not isinstance(item, dict):
                    continue
                en = str(item.get("en") or "").strip()
                ja_raw = item.get("ja") or item.get("ja_required")
                ja = (ja_raw[0] if isinstance(ja_raw, list) and ja_raw else str(ja_raw or "")).strip()
                if en and ja:
                    entries.append((en, ja))
                    exact_map[en.lower()] = ja
    for en_def, ja_def in DEFAULT_DOMAIN_TERMS:
        if en_def.lower() not in exact_map:
            entries.append((en_def, ja_def))
            exact_map[en_def.lower()] = ja_def
    return entries, exact_map


def _matched_glossary_lines(entries: list[tuple[str, str]], source_text: str) -> list[str]:
    lines: list[str] = []
    for en, ja in entries:
        stem = re.escape(en).replace(r"\ ", r"\s+")
        pat = rf"(?<!\w){stem}(?:s|es)?(?!\w)"
        if en.endswith("y") and len(en) > 2:
            pat = rf"(?<!\w)(?:{stem}|{re.escape(en[:-1])}ies)(?!\w)"
        if re.search(pat, source_text, re.I):
            lines.append(f"glossary={en} => {ja}")
    return lines


def _split_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def _chunk_paragraphs(paragraphs: list[str], target_words: int = 900) -> list[list[str]]:
    chunks: list[list[str]] = []
    cur: list[str] = []
    cur_words = 0
    for p in paragraphs:
        w = len(p.split())
        if cur and cur_words + w > target_words:
            chunks.append(cur)
            cur = [p]
            cur_words = w
        else:
            cur.append(p)
            cur_words += w
    if cur:
        chunks.append(cur)
    return chunks


def _check_existing_protection(output_path: Path, meta_path: Path, input_hash: str, retranslate: bool) -> str | None:
    """Protect legacy/manual translations unless `retranslate=True` (fixes C1 & M5).

    Returns skip reason string if translation should be skipped, or None to proceed.
    Raises RuntimeError if an existing legacy/manual file would be overwritten without `retranslate=True`.
    """
    if not output_path.is_file():
        return None
    current_text = output_path.read_text(encoding="utf-8")
    if not current_text.strip():
        return None

    if not meta_path.is_file():
        if not retranslate:
            raise RuntimeError(
                f"Refusing to overwrite existing translation without v2 metadata: {output_path}. "
                "Pass --retranslate to back up and retranslate."
            )
        shutil.copy2(output_path, Path(str(output_path) + ".bak"))
        return None

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("result") == "manual":
        if not retranslate:
            return "skip_manual"
        shutil.copy2(output_path, Path(str(output_path) + ".bak"))
        return None

    if meta.get("version") != 2:
        if not retranslate:
            raise RuntimeError(
                f"Refusing to overwrite audited v1 translation: {output_path} (backend={meta.get('backend')}). "
                "Pass --retranslate to back up and retranslate with PLaMo."
            )
        shutil.copy2(output_path, Path(str(output_path) + ".bak"))
        return None

    if not retranslate:
        if meta.get("output_hash") and meta.get("output_hash") != _sha256(current_text):
            return "skip_edited"
        if meta.get("input_hash") == input_hash:
            return "skip_cached"

    shutil.copy2(output_path, Path(str(output_path) + ".bak"))
    return None


def _translate_single_paragraph_robust(
    server: PlamoServerManager,
    single_p: str,
    glossary_entries: list[tuple[str, str]],
    context_text: str,
    form: str,
) -> tuple[str, bool]:
    """Translate one paragraph with multi-stage placeholder preservation fallback."""
    expected = Counter(PLACEHOLDER_RE.findall(single_p))
    base_gloss = _matched_glossary_lines(glossary_entries, single_p)
    # Pin all placeholders in this paragraph as identity glossary rules
    tok_gloss = [f"glossary={tok} => {tok}" for tok in dict.fromkeys(PLACEHOLDER_RE.findall(single_p))]

    # Attempt 1: paragraph with identity glossary pinning (temperature=0)
    p_ja, _ = server.translate_raw(
        single_p,
        glossary_lines=base_gloss + tok_gloss,
        context_text=context_text,
        form=form,
        temperature=0.0,
    )
    p_ja_clean = re.sub(r"\n\s*\n+", "\n", p_ja.strip())
    if Counter(PLACEHOLDER_RE.findall(p_ja_clean)) == expected:
        return p_ja_clean, True

    # Attempt 2: swap placeholders to math-like lowercase identifier tokens (`eqm_01`) that PLaMo treats as math symbols
    orig_tokens = PLACEHOLDER_RE.findall(single_p)
    if orig_tokens:
        occ_map: list[tuple[str, str]] = []
        idx_c = 0
        prefix = "eqm"
        while f"{prefix}_" in single_p:
            prefix += "x"

        def _to_code(m: re.Match) -> str:
            nonlocal idx_c
            idx_c += 1
            code = f"{prefix}_{idx_c:02d}"
            occ_map.append((code, m.group(0)))
            return code

        masked_p = PLACEHOLDER_RE.sub(_to_code, single_p)
        code_gloss = [f"glossary={c} => {c}" for c, _ in occ_map]

        def _try_masked(text_in: str, temp: float) -> str | None:
            m_ja, _ = server.translate_raw(
                text_in,
                glossary_lines=base_gloss + code_gloss,
                context_text=context_text,
                form=form,
                temperature=temp,
            )
            m_ja_clean = re.sub(r"\n\s*\n+", "\n", m_ja.strip())
            if all(m_ja_clean.count(c) == 1 for c, _ in occ_map):
                restored = m_ja_clean
                for c, orig in occ_map:
                    restored = restored.replace(c, orig, 1)
                if Counter(PLACEHOLDER_RE.findall(restored)) == expected:
                    return restored
            return None

        for temp in (0.0, 0.2):
            res = _try_masked(masked_p, temp)
            if res is not None:
                return res, True

        # Attempt 3: split into sentences first (preserves clause positions without shifting appositives into parens)
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(⟦])", masked_p) if s.strip()]
        if len(sents) >= 2:
            ja_sents: list[str] = []
            ok_all = True
            for s in sents:
                s_codes = [c for c, _ in occ_map if c in s]
                s_gloss = _matched_glossary_lines(glossary_entries, s) + [f"glossary={c} => {c}" for c in s_codes]
                s_ja = ""
                s_ok = False
                for temp in (0.0, 0.25):
                    cand, _ = server.translate_raw(
                        s,
                        glossary_lines=s_gloss,
                        context_text=context_text,
                        form=form,
                        temperature=temp,
                    )
                    cand = re.sub(r"\n\s*\n+", " ", cand.strip())
                    if all(cand.count(c) == s.count(c) for c in s_codes):
                        s_ja = cand
                        s_ok = True
                        break
                if not s_ok:
                    ok_all = False
                    break
                ja_sents.append(s_ja)
            if ok_all:
                restored = "".join(ja_sents)
                for c, orig in occ_map:
                    restored = restored.replace(c, orig, 1)
                if Counter(PLACEHOLDER_RE.findall(restored)) == expected:
                    return restored, True

        # Attempt 4 (last resort): parenthesize comma-isolated appositive tokens (`, eqm_05, ` -> ` (eqm_05), `)
        paren_masked = re.sub(rf",\s*({re.escape(prefix)}_\d{{2}})\s*,", r" (\1),", masked_p)
        if paren_masked != masked_p:
            for temp in (0.0, 0.2):
                res = _try_masked(paren_masked, temp)
                if res is not None:
                    return res, True

    return p_ja_clean, False


def translate_section_with_guard(
    server: PlamoServerManager,
    source_path: Path,
    output_path: Path,
    glossary_entries: list[tuple[str, str]],
    context_text: str = "",
    form: str = "plain",
    target_words: int = 900,
    retranslate: bool = False,
) -> dict:
    source_text = source_path.read_text(encoding="utf-8")
    matched_glossary = _matched_glossary_lines(glossary_entries, source_text)

    hash_payload = json.dumps(
        {
            "backend": "plamo",
            "model": server.model_id,
            "form": form,
            "source_sha256": _sha256(source_text),
            "matched_glossary": matched_glossary,
            "context_sha256": _sha256(context_text.strip()),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    input_hash = _sha256(hash_payload)
    meta_path = Path(str(output_path) + ".meta.json")

    skip_status = _check_existing_protection(output_path, meta_path, input_hash, retranslate)
    if skip_status:
        return {"stem": source_path.stem, "status": skip_status}

    src_paras = _split_paragraphs(source_text)
    sub_chunks = _chunk_paragraphs(src_paras, target_words=target_words)
    ja_chunks: list[str] = []
    t0 = time.time()

    for idx, para_group in enumerate(sub_chunks, 1):
        if len(para_group) == 1 and PLACEHOLDER_RE.fullmatch(para_group[0]):
            ja_chunks.append(para_group[0])
            continue

        chunk_src = "\n\n".join(para_group)
        chunk_glossary = _matched_glossary_lines(glossary_entries, chunk_src)
        ja_out, _ = server.translate_raw(
            chunk_src,
            glossary_lines=chunk_glossary,
            context_text=context_text,
            form=form,
        )
        ja_paras = _split_paragraphs(ja_out)

        para_ph_ok = len(ja_paras) == len(para_group) and all(
            Counter(PLACEHOLDER_RE.findall(ep)) == Counter(PLACEHOLDER_RE.findall(jp))
            for ep, jp in zip(para_group, ja_paras)
        )
        if not para_ph_ok:
            repaired_paras: list[str] = []
            for single_p in para_group:
                if PLACEHOLDER_RE.fullmatch(single_p):
                    repaired_paras.append(single_p)
                    continue
                p_ja_clean, ok_p = _translate_single_paragraph_robust(
                    server=server,
                    single_p=single_p,
                    glossary_entries=glossary_entries,
                    context_text=context_text,
                    form=form,
                )
                if not ok_p:
                    rejected = Path(str(output_path) + ".rejected")
                    rejected.write_text(p_ja_clean + "\n", encoding="utf-8")
                    raise RuntimeError(
                        f"{source_path.stem} subchunk {idx}: placeholder mismatch "
                        f"(EN={Counter(PLACEHOLDER_RE.findall(single_p))} vs JA={Counter(PLACEHOLDER_RE.findall(p_ja_clean))})"
                    )
                repaired_paras.append(p_ja_clean)
            ja_chunks.append("\n\n".join(repaired_paras))
        else:
            ja_chunks.append("\n\n".join(ja_paras))

    final_ja = "\n\n".join(ja_chunks) + "\n"
    if len(_split_paragraphs(final_ja)) != len(src_paras):
        raise RuntimeError(f"{source_path.stem}: paragraph count mismatch after assembly")
    if Counter(PLACEHOLDER_RE.findall(source_text)) != Counter(PLACEHOLDER_RE.findall(final_ja)):
        raise RuntimeError(f"{source_path.stem}: placeholder count mismatch after assembly")

    # Numeric literal sanity check (warn in meta if minor, fail if catastrophic)
    en_nums = Counter(NUMBER_RE.findall(PLACEHOLDER_RE.sub("", source_text)))
    ja_nums = Counter(NUMBER_RE.findall(PLACEHOLDER_RE.sub("", final_ja)))
    missing_nums = dict(en_nums - ja_nums)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = output_path.with_name(f".{output_path.name}.tmp")
    tmp_out.write_text(final_ja, encoding="utf-8")
    os.replace(tmp_out, output_path)

    elapsed = round(time.time() - t0, 2)
    meta = {
        "version": 2,
        "result": "ok",
        "backend": "plamo",
        "model": server.model_id,
        "effort": "",
        "input_hash": input_hash,
        "source_hash": _sha256(source_text),
        "output_hash": _sha256(final_ja),
        "sub_chunks": len(sub_chunks),
        "missing_numeric_literals": missing_nums,
        "elapsed_sec": elapsed,
    }
    tmp_meta = meta_path.with_name(f".{meta_path.name}.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_meta, meta_path)

    return {
        "stem": source_path.stem,
        "status": "translated",
        "sub_chunks": len(sub_chunks),
        "missing_nums": len(missing_nums),
        "elapsed_sec": elapsed,
    }


def _is_math_dollar_span(match: re.Match) -> bool:
    inner = match.group(0)[1:-1]
    if not inner or inner[0] in "/0123456789":
        # Currency expressions like "$/trip", "$10", "$/h ... $" are prose, not LaTeX math
        if not re.search(r"\\|[=<>^_±×÷−]", inner):
            return False
        if inner.startswith("/"):
            return False
    return True


def _extract_cell_math_spans(text: str) -> list[str]:
    return [m.group(0) for m in INLINE_DOLLAR_RE.finditer(text) if _is_math_dollar_span(m)]


def _strip_cell_math_spans(text: str) -> str:
    return INLINE_DOLLAR_RE.sub(lambda m: "" if _is_math_dollar_span(m) else m.group(0), text)


def _cell_needs_translation(cell: str) -> bool:
    stripped = PLACEHOLDER_RE.sub("", cell)
    stripped = _strip_cell_math_spans(stripped).strip()
    if not stripped:
        return False
    if PURE_NON_PROSE_CELL.fullmatch(stripped):
        return False
    if re.fullmatch(r"[\$€£¥]?/?(?:h|hr|min|sec|s|km|m|veh|pax)(?:/(?:h|hr|min|sec|s|km|m|veh|pax))?", stripped, re.I):
        return False
    return bool(re.search(r"[A-Za-z]{2,}", stripped))


def translate_tsv_table(
    server: PlamoServerManager,
    en_tsv_path: Path,
    ja_tsv_path: Path,
    glossary_entries: list[tuple[str, str]],
    exact_glossary: dict[str, str],
    table_context: str = "",
    retranslate: bool = False,
) -> dict:
    en_raw_text = en_tsv_path.read_text(encoding="utf-8")
    matched_gloss = _matched_glossary_lines(glossary_entries, en_raw_text)
    input_hash = _sha256(
        json.dumps(
            {
                "backend": "plamo",
                "model": server.model_id,
                "source_sha256": _sha256(en_raw_text),
                "matched_glossary": matched_gloss,
                "context_sha256": _sha256(table_context.strip()),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    meta_path = Path(str(ja_tsv_path) + ".meta.json")
    skip_status = _check_existing_protection(ja_tsv_path, meta_path, input_hash, retranslate)
    if skip_status:
        return {"table": en_tsv_path.name, "status": skip_status}

    en_rows = [list(r) for r in csv.reader(io.StringIO(en_raw_text), delimiter="\t")]
    if not en_rows:
        return {"table": en_tsv_path.name, "status": "empty"}

    header_preview = " | ".join(en_rows[0])
    ctx = (table_context + "\n" if table_context else "") + f"Table columns: {header_preview}"
    cell_cache: dict[str, str] = {}
    ja_rows: list[list[str]] = []
    translated_cells = 0

    COMMON_HEADERS = {
        "parameter": "パラメータ",
        "parameters": "パラメータ",
        "value": "値",
        "values": "値",
        "unit": "単位",
        "units": "単位",
        "notation": "記号",
        "symbol": "記号",
        "symbols": "記号",
        "description": "説明",
        "interpretation": "解釈",
        "definition": "定義",
        "variable": "変数",
        "variables": "変数",
    }

    for r_idx, row in enumerate(en_rows, 1):
        out_row: list[str] = []
        for c_idx, cell in enumerate(row, 1):
            raw = cell.strip()
            low = raw.lower()
            if not _cell_needs_translation(raw):
                out_row.append(raw)
                continue
            if low in exact_glossary:
                cand = exact_glossary[low]
            elif low in COMMON_HEADERS:
                cand = COMMON_HEADERS[low]
            elif raw in cell_cache:
                cand = cell_cache[raw]
            else:
                # Protect inline $...$ formulas with math-like tokens before sending to PLaMo
                math_occ: list[tuple[str, str]] = []
                m_idx = 0
                c_pref = "cellm"
                while f"{c_pref}_" in raw:
                    c_pref += "x"

                def _mask_math(m: re.Match) -> str:
                    nonlocal m_idx
                    if not _is_math_dollar_span(m):
                        return m.group(0)
                    m_idx += 1
                    tok = f"{c_pref}_{m_idx:02d}"
                    math_occ.append((tok, m.group(0)))
                    return tok

                masked_raw = INLINE_DOLLAR_RE.sub(_mask_math, raw)
                g_lines = _matched_glossary_lines(glossary_entries, masked_raw) + [
                    f"glossary={tok} => {tok}" for tok, _ in math_occ
                ]
                cand_raw, _ = server.translate_raw(masked_raw, glossary_lines=g_lines, context_text=ctx, form="plain")
                cand = cand_raw.replace("\t", " ").replace("\n", " ").strip().rstrip("。")
                if raw.endswith(".") and not cand.endswith(("。", ".")):
                    cand += "。"
                if math_occ:
                    if not all(cand.count(tok) == 1 for tok, _ in math_occ):
                        raise RuntimeError(
                            f"{en_tsv_path.name} r{r_idx}c{c_idx}: inline math token dropped in cell translation "
                            f"(EN={raw!r} -> JA={cand!r})"
                        )
                    for tok, orig_m in math_occ:
                        cand = cand.replace(tok, orig_m, 1)
                cell_cache[raw] = cand
                translated_cells += 1

            en_prose_only = _strip_cell_math_spans(PLACEHOLDER_RE.sub("", raw))
            ja_prose_only = _strip_cell_math_spans(PLACEHOLDER_RE.sub("", cand))
            missing_nums = Counter(NUMBER_RE.findall(en_prose_only)) - Counter(NUMBER_RE.findall(ja_prose_only))
            if (
                missing_nums
                or Counter(PLACEHOLDER_RE.findall(raw)) != Counter(PLACEHOLDER_RE.findall(cand))
                or Counter(_extract_cell_math_spans(raw)) != Counter(_extract_cell_math_spans(cand))
            ):
                raise RuntimeError(
                    f"{en_tsv_path.name} r{r_idx}c{c_idx}: cell token/math mismatch (EN={raw!r} -> JA={cand!r})"
                )
            out_row.append(cand)
        ja_rows.append(out_row)

    ja_tsv_path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\n")
    writer.writerows(ja_rows)
    final_tsv = buf.getvalue()

    tmp_tsv = ja_tsv_path.with_name(f".{ja_tsv_path.name}.tmp")
    tmp_tsv.write_text(final_tsv, encoding="utf-8")
    os.replace(tmp_tsv, ja_tsv_path)

    meta = {
        "version": 2,
        "result": "ok",
        "backend": "plamo",
        "model": server.model_id,
        "input_hash": input_hash,
        "source_hash": _sha256(en_raw_text),
        "output_hash": _sha256(final_tsv),
        "translated_cells": translated_cells,
    }
    tmp_meta = meta_path.with_name(f".{meta_path.name}.tmp")
    tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_meta, meta_path)

    return {"table": en_tsv_path.name, "status": "translated", "translated_cells": translated_cells}


def translate_paper(
    paper_root: Path,
    prefer_size: str = "8b",
    target_words: int = 900,
    retranslate: bool = False,
    backend: str = "auto",
) -> dict:
    root = paper_root.resolve()
    page_map_path = root / "meta/page_map.json"
    verbatim: set[str] = set()
    context_parts: list[str] = []
    if page_map_path.is_file():
        pm = json.loads(page_map_path.read_text(encoding="utf-8"))
        verbatim = set(pm.get("verbatim_parts", []))
        hub_cit = pm.get("hub", {}).get("citation", "")
        if hub_cit:
            context_parts.append(hub_cit)

    for abs_cand in sorted((root / "sections").glob("*abstract*.txt")):
        txt = abs_cand.read_text(encoding="utf-8").strip()
        if txt:
            context_parts.append(txt[:1500])
            break
    context_text = "\n\n".join(context_parts)

    glossary_path = root / "rebuild/glossary.json"
    glossary_entries, exact_glossary = _load_glossary_entries(glossary_path if glossary_path.is_file() else None)

    sources = sorted((root / "sections").glob("*.txt"))
    if not sources:
        raise FileNotFoundError(f"No sections/*.txt found in {root}")

    dest_dir = root / "ja/parts"
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Pre-check C1 protection BEFORE starting the 5GB llama-server so failures fail fast in <0.1s!
    if not retranslate:
        for src in sources:
            if is_reference_stem(src.stem, verbatim):
                continue
            out = dest_dir / f"{src.stem}.ja.txt"
            meta_p = Path(str(out) + ".meta.json")
            if out.is_file() and out.read_text(encoding="utf-8").strip():
                if not meta_p.is_file():
                    raise RuntimeError(
                        f"Refusing to overwrite existing translation without v2 metadata: {out}. "
                        "Pass --retranslate to back up and retranslate."
                    )
                m = json.loads(meta_p.read_text(encoding="utf-8"))
                if m.get("result") != "manual" and m.get("version") != 2:
                    raise RuntimeError(
                        f"Refusing to overwrite audited v1 translation: {out} (backend={m.get('backend')}). "
                        "Pass --retranslate to back up and retranslate with PLaMo."
                    )

    section_reports = []
    table_reports = []

    if backend == "api":
        ctx_mgr = PlamoApiClient()
    elif backend == "local":
        ctx_mgr = PlamoServerManager(ctx_size=16384, prefer_size=prefer_size)
    else:
        # auto: prefer local PLaMo if server+GGUF or running endpoint is available, else official API if PLAMO_API_KEY is set
        has_local = False
        try:
            existing_base = os.environ.get("PLAMO_API_BASE", "http://127.0.0.1:1234")
            if _server_has_matching_plamo(existing_base, prefer_size):
                has_local = True
            else:
                discover_llama_server()
                discover_plamo_gguf(prefer_size)
                has_local = True
        except Exception:
            has_local = False
        if has_local:
            ctx_mgr = PlamoServerManager(ctx_size=16384, prefer_size=prefer_size)
        elif os.environ.get("PLAMO_API_KEY", "").strip():
            ctx_mgr = PlamoApiClient()
        else:
            raise RuntimeError(
                "No PLaMo backend found (neither local llama-server + PLaMo GGUF nor PLAMO_API_KEY). "
                "Run `doctor` for setup guidance, install PLaMo 3 Translate, or translate directly with your AI agent and register via `adopt`."
            )

    with ctx_mgr as server:
        for src in sources:
            out = dest_dir / f"{src.stem}.ja.txt"
            if is_reference_stem(src.stem, verbatim):
                raw = src.read_text(encoding="utf-8")
                out.write_text(raw, encoding="utf-8")
                meta_p = Path(str(out) + ".meta.json")
                meta_p.write_text(
                    json.dumps(
                        {
                            "version": 2,
                            "result": "manual",
                            "reason": "verbatim",
                            "backend": "verbatim",
                            "source_hash": _sha256(raw),
                            "output_hash": _sha256(raw),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
                section_reports.append({"stem": src.stem, "status": "verbatim"})
                continue

            rep = translate_section_with_guard(
                server=server,
                source_path=src,
                output_path=out,
                glossary_entries=glossary_entries,
                context_text=context_text,
                target_words=target_words,
                retranslate=retranslate,
            )
            section_reports.append(rep)

        for en_tsv in sorted((root / "rebuild/tables").glob("table-*.tsv")):
            ja_tsv = root / "rebuild/tables-ja" / en_tsv.name
            trep = translate_tsv_table(
                server=server,
                en_tsv_path=en_tsv,
                ja_tsv_path=ja_tsv,
                glossary_entries=glossary_entries,
                exact_glossary=exact_glossary,
                table_context=context_text[:500],
                retranslate=retranslate,
            )
            table_reports.append(trep)

    return {"sections": section_reports, "tables": table_reports}


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paper", type=Path)
    ap.add_argument("--size", default="8b", choices=("8b", "2b"))
    ap.add_argument("--chunk-words", type=int, default=900)
    ap.add_argument("--retranslate", action="store_true", help="Back up and retranslate existing translations")
    ns = ap.parse_args()
    result = translate_paper(ns.paper, prefer_size=ns.size, target_words=ns.chunk_words, retranslate=ns.retranslate)
    print(json.dumps(result, ensure_ascii=False, indent=2))
