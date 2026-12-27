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
import datetime
import io
import functools
import threading
from concurrent.futures import ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import platform_config
from common import (atomic_write_json, atomic_write_text, cell_math_matches, configure_utf8_stdio,
                    extract_cell_math_spans, sha256_text, strip_cell_math_spans, strip_digit_commas, sub_cell_math_spans)
from auto_glossary import (
    apply_source_typos,
    canonical_term,
    is_generic_single_word,
    load_glossary_data,
    term_matches,
)
from paper_ir import is_reference_stem, list_table_tsvs


DEFAULT_API_MODEL = "plamo-3.0-translate-trial"
TRIAL_ENDED_ON = datetime.date(2027, 2, 1)  # first local day after the free trial
TRIAL_ENDED_MESSAGE = (
    "PLaMo free trial model 'plamo-3.0-translate-trial' has ended (2027-01-31). "
    "Set PLAMO_API_MODEL=plamo-3.0-translate (paid ZDR plan) or use --backend local."
)
DEFAULT_API_URL = "https://api.platform.preferredai.jp/v1/chat/completions"
MAX_GLOSSARY_LINES = 16
NORMALIZATION_VERSION = "source-typos-v1"


PLACEHOLDER_RE = re.compile(r"⟦(?:EQ|IM|TABLE|FIG):[A-Za-z0-9._-]+⟧")
JA_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
EN_WORD_RE = re.compile(r"[A-Za-z]{2,}")
DISPLAY_DOLLAR_RE = re.compile(r"\$\$[\s\S]*?\$\$")
MIN_EN_WORDS_FOR_JA_CHECK = 8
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
    ("disutility", "不効用"),
    ("queuing", "待ち行列"),
    ("departure time", "出発時刻"),
    ("arrival time", "到着時刻"),
)


def discover_llama_server() -> Path:
    return platform_config.resolve_llama_server_bin()


def discover_plamo_gguf(prefer_size: str = "8b") -> Path:
    return platform_config.resolve_plamo_gguf(prefer_size)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _server_model_id(base_url: str, accepted: set[str]) -> str | None:
    """Return a loaded model id only on an exact name match."""
    try:
        with urllib.request.urlopen(f"{base_url.rstrip('/')}/v1/models", timeout=1.5) as r:
            data = json.load(r)
        for item in data.get("data", []):
            mid = str(item.get("id", ""))
            if mid in accepted:
                return mid
    except Exception:
        return None
    return None


def _is_loopback(url: str) -> bool:
    return urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")


def _local_base_url() -> str:
    base = os.environ.get("PLAMO_LOCAL_BASE", "").strip()
    if base:
        return base
    # PLAMO_API_BASE also overrides the official API; never send local-format payloads to a remote host.
    base = os.environ.get("PLAMO_API_BASE", "").strip()
    return base if base and _is_loopback(base) else "http://127.0.0.1:1234"


class PlamoServerManager:
    """Spawn headless llama-server on demand and guarantee clean teardown on exit or signal."""

    backend_kind = "local_gguf"

    def __init__(self, ctx_size: int = 16384, prefer_size: str = "8b", gguf: Path | None = None):
        explicit = str(gguf) if gguf else os.environ.get("PLAMO_GGUF_PATH", "").strip()
        self.gguf_path: Path | None = Path(explicit).expanduser() if explicit else None
        if self.gguf_path and not self.gguf_path.is_file():
            raise FileNotFoundError(f"GGUF not found: {self.gguf_path}")
        self.explicit_gguf = self.gguf_path is not None
        self.identity: dict = {}
        self.calls: list[dict] = []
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
        gguf_path = self.gguf_path
        if gguf_path is None:
            try:
                gguf_path = discover_plamo_gguf(self.prefer_size)
            except FileNotFoundError:
                gguf_path = None
        accepted = {gguf_path.name, gguf_path.stem} if gguf_path else set()
        if not self.explicit_gguf:
            accepted.add(f"plamo-3-translate-{self.prefer_size}")
        existing_base = _local_base_url()
        existing_model = _server_model_id(existing_base, accepted)
        if existing_model:
            self.base_url = existing_base.rstrip("/")
            self.model_id = existing_model
            if gguf_path and existing_model in (gguf_path.name, gguf_path.stem):
                self.identity = {"gguf": gguf_path.name, "bytes": gguf_path.stat().st_size}
            else:
                self.identity = {"gguf": None, "bytes": None, "reused_model_id": existing_model}
            return self

        server_bin = discover_llama_server()
        if gguf_path is None:
            gguf_path = discover_plamo_gguf(self.prefer_size)
        port = _pick_free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.model_id = gguf_path.stem
        self.identity = {"gguf": gguf_path.name, "bytes": gguf_path.stat().st_size}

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
        self._prev_sigterm = signal.signal(signal.SIGTERM, self._handle_signal)
        self._prev_sigint = signal.signal(signal.SIGINT, self._handle_signal)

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
            signal.signal(signal.SIGTERM, self._prev_sigterm)
            self._prev_sigterm = None
        if self._prev_sigint is not None:
            signal.signal(signal.SIGINT, self._prev_sigint)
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
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
        self.calls.append(_call_record(data, time.time() - t0))
        return _extract_content(data), data


def _extract_content(data: dict) -> str:
    choice = data["choices"][0]
    if choice.get("finish_reason") == "length":
        raise RuntimeError("PLaMo output truncated (finish_reason=length); chunk exceeds context budget")
    content = choice["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("PLaMo returned empty translation")
    return content.strip()


def _call_record(data: dict, elapsed: float) -> dict:
    usage = data.get("usage") or {}
    return {
        "model": data.get("model"),
        "prompt_tokens": int(usage.get("prompt_tokens") or 0),
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "elapsed_sec": elapsed,
    }


def _summarize_calls(calls: list[dict]) -> dict:
    return {
        "requests": len(calls),
        "response_models": sorted({str(c["model"]) for c in calls if c.get("model")}),
        "prompt_tokens": sum(c["prompt_tokens"] for c in calls),
        "completion_tokens": sum(c["completion_tokens"] for c in calls),
        "request_sec": round(sum(c["elapsed_sec"] for c in calls), 2),
    }


def _load_api_key() -> str:
    return platform_config.resolve_plamo_api_key()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward Authorization to another host
        return None


def resolve_api_model(explicit: str | None = None) -> str:
    """--api-model -> PLAMO_API_MODEL -> settings `api_model` -> the trial default."""
    return (explicit or os.environ.get("PLAMO_API_MODEL", "").strip()
            or str(platform_config.load_user_settings().get("api_model") or "").strip() or DEFAULT_API_MODEL)


def _trial_has_ended(exc: urllib.error.HTTPError) -> bool:
    if exc.code == 404:
        return True
    if datetime.date.today() < TRIAL_ENDED_ON:
        return False
    try:
        body = exc.read().decode("utf-8", "replace")[:2000]  # inspected only, never echoed
    except Exception:
        return False
    if exc.code == 400:  # also means a bad payload: require the body to blame the model
        return "model" in body.lower() and bool(
            re.search(r"not[ _]found|does not exist|invalid[ _]model", body, re.I))
    return bool(re.search(r"model_not_found|model[^.]{0,80}(?:not found|does not exist|unavailable)", body, re.I))


def _api_url() -> str:
    base = os.environ.get("PLAMO_API_BASE", "").strip().rstrip("/")
    if not base:
        return DEFAULT_API_URL
    if not (base.startswith("https://") or _is_loopback(base)):
        raise RuntimeError("PLAMO_API_BASE must be https (or loopback) for the api backend")
    if base.endswith("/chat/completions"):
        return base
    return base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")


def build_api_payload(
    model: str,
    user_text: str,
    glossary_lines: list[str] | None = None,
    context_text: str = "",
    form: str = "plain",
    temperature: float = 0.0,
) -> dict:
    """Official API: user role only; `system` and `cache_prompt` are rejected with HTTP 400."""
    kwargs: dict = {"target_lang": "ja", "source_lang": "en", "form": form}
    glossary = []
    for line in glossary_lines or []:
        src, sep, tgt = line.removeprefix("glossary=").partition(" => ")
        if sep:
            glossary.append({"source": src, "target": tgt})
    if glossary:
        kwargs["glossary"] = glossary
    if context_text.strip():
        kwargs["context"] = context_text.strip()
    return {
        "model": model,
        "messages": [{"role": "user", "content": user_text}],
        "chat_template_kwargs": kwargs,
        "temperature": temperature,
    }


class PlamoApiClient:
    """Official PLaMo API backend with the same `translate_raw` surface as the local server."""

    backend_kind = "official_api"

    def __init__(self, api_model: str | None = None):
        api_model = resolve_api_model(api_model)
        self.model_id = api_model
        self.identity = {"api_model": api_model}
        self._local = threading.local()
        self._key = ""
        self.url = ""

    @property
    def calls(self) -> list[dict]:
        """Per-thread call log, so parallel section workers never mix or clear each other's usage."""
        if not hasattr(self._local, "calls"):
            self._local.calls = []
        return self._local.calls

    def __enter__(self) -> "PlamoApiClient":
        self.url = _api_url()
        self._key = _load_api_key()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._key = ""

    def translate_raw(
        self,
        user_text: str,
        glossary_lines: list[str] | None = None,
        context_text: str = "",
        form: str = "plain",
        temperature: float = 0.0,
        timeout: int = 90,
    ) -> tuple[str, dict]:
        payload = build_api_payload(self.model_id, user_text, glossary_lines, context_text, form, temperature)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        opener = urllib.request.build_opener(_NoRedirect)
        t0 = time.time()
        max_attempts = 7
        for attempt in range(max_attempts):
            req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"}, method="POST")
            req.add_unredirected_header("Authorization", f"Bearer {self._key}")
            try:
                with opener.open(req, timeout=timeout) as resp:
                    data = json.load(resp)
                break
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and exc.headers is not None:
                    ra_check = exc.headers.get("Retry-After")
                    if ra_check:
                        try:
                            ra_sec = float(ra_check)
                        except ValueError:
                            ra_sec = 0.0
                        if ra_sec > 120.0:
                            raise RuntimeError(
                                f"PLaMo API quota exhausted (HTTP 429, Retry-After={int(ra_sec)}s); "
                                "use --backend local or wait for quota reset"
                            ) from None
                if (exc.code == 429 or 500 <= exc.code < 600) and attempt < max_attempts - 1:
                    retry_after = None
                    if exc.headers is not None:
                        ra_raw = exc.headers.get("Retry-After")
                        if ra_raw:
                            try:
                                retry_after = min(60.0, max(1.0, float(ra_raw)))
                            except ValueError:
                                retry_after = None
                    base_wait = retry_after if retry_after is not None else min(32.0, float(2 ** (attempt + 1)))
                    time.sleep(base_wait + random.uniform(0.2, 1.2))
                    continue
                if self.model_id == DEFAULT_API_MODEL and _trial_has_ended(exc):
                    raise RuntimeError(TRIAL_ENDED_MESSAGE) from None
                # Server bodies are deliberately not echoed (they may reflect request headers).
                raise RuntimeError(f"PLaMo API request failed: HTTP {exc.code}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:  # dropped connection
                if attempt < max_attempts - 1:
                    time.sleep(min(32.0, float(2 ** (attempt + 1))) + random.uniform(0.2, 1.0))
                    continue
                raise RuntimeError(f"PLaMo API request failed: {type(exc).__name__}") from None
        self.calls.append(_call_record(data, time.time() - t0))
        return _extract_content(data), data


def make_backend(
    backend: str | None = None,
    prefer_size: str = "8b",
    gguf: Path | None = None,
    api_model: str | None = None,
    ctx_size: int = 16384,
):
    kind = (backend or os.environ.get("PLAMO_BACKEND", "").strip() or "local").lower()
    if kind == "auto":
        try:
            if not gguf:
                discover_plamo_gguf(prefer_size)
            discover_llama_server()
            kind = "local"
        except FileNotFoundError:
            kind = "api"
        print(f"[plamo] --backend auto selected: {kind}", file=sys.stderr)
    if kind == "api":
        if gguf:
            raise ValueError("--gguf cannot be combined with the api backend")
        return PlamoApiClient(api_model)
    if kind != "local":
        raise ValueError(f"Unknown backend: {kind!r} (auto, local, api)")
    return PlamoServerManager(ctx_size=ctx_size, prefer_size=prefer_size, gguf=gguf)



class _Entry(tuple):
    """(en, ja) pair that remembers whether it came from the built-in domain list."""

    is_default = False


def _load_glossary_entries(glossary_path: Path | None) -> tuple[list[tuple[str, str]], dict[str, str]]:
    entries: list[tuple[str, str]] = []
    exact_map: dict[str, str] = {}
    terms, _ = load_glossary_data(glossary_path)
    for term in terms:
        if term["ja"]:
            entries.append(_Entry((term["en"], term["ja"])))
            exact_map[term["en"].lower()] = term["ja"]
    for en_def, ja_def in DEFAULT_DOMAIN_TERMS:
        if en_def.lower() not in exact_map:
            entry = _Entry((en_def, ja_def))
            entry.is_default = True
            entries.append(entry)
            exact_map[en_def.lower()] = ja_def
    return entries, exact_map


def _matched_glossary_pairs(
    entries: list[tuple[str, str]], source_text: str, max_glossary_lines: int | None = MAX_GLOSSARY_LINES
) -> list[dict[str, str]]:
    """Matched terms: paper glossary wins over defaults, longest English first, variants merged."""
    ordered = sorted(entries, key=lambda e: (getattr(e, "is_default", False), -len(e[0]), e[0].lower()))
    seen: set[str] = set()
    picked: list[tuple[str, str]] = []
    for en, ja in ordered:
        key = canonical_term(en)
        if key in seen or is_generic_single_word(en) or not term_matches(en, source_text):
            continue
        seen.add(key)
        picked.append((en, ja))
    if max_glossary_lines is not None:
        picked = picked[:max_glossary_lines]
    picked.sort(key=lambda e: -len(e[0]))
    return [{"source": en, "target": ja} for en, ja in picked]


def _matched_glossary_lines(
    entries: list[tuple[str, str]], source_text: str, max_glossary_lines: int | None = MAX_GLOSSARY_LINES
) -> list[str]:
    return [f"glossary={p['source']} => {p['target']}" for p in _matched_glossary_pairs(entries, source_text, max_glossary_lines)]


def _digest_inputs(source_text, matched_glossary, context_text, typos, form, extra: dict) -> str:
    rules = json.dumps(
        [NORMALIZATION_VERSION, sorted((str(t["wrong"]), str(t["right"])) for t in typos)], ensure_ascii=False
    )
    payload = {
        **extra,
        "form": form,
        "source_sha256": sha256_text(source_text),
        "matched_glossary": matched_glossary,
        "context_sha256": sha256_text(context_text.strip()),
        "normalization_sha256": sha256_text(rules),
    }
    return sha256_text(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def compute_input_hash(source_text: str, matched_glossary: list[str], context_text: str, typos: list[dict],
                       form: str = "") -> str:
    """Content inputs only: switching engine or model must not retranslate finished text."""
    return _digest_inputs(source_text, matched_glossary, context_text, typos, form,
                          {"source_lang": "en", "target_lang": "ja"})


def _cache_hit(meta: dict, input_hash: str, legacy_inputs: tuple | None) -> bool:
    """Accept the content hash, or the older hash that also bound the model recorded in this meta."""
    if meta.get("input_hash") == input_hash:
        return True
    if not legacy_inputs or not meta.get("model"):
        return False
    return meta.get("input_hash") == _digest_inputs(*legacy_inputs, {
        "backend": "plamo", "backend_kind": meta.get("backend_kind"),
        "model_identity": meta.get("model_identity"), "model": meta.get("model")})


def _save_raw_snapshot(raw_path: Path, text: str) -> None:
    """Keep the untouched model output; an older differing snapshot is preserved, never clobbered."""
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    if raw_path.is_file():
        old = raw_path.read_text(encoding="utf-8-sig")
        if old != text:
            os.replace(raw_path, raw_path.with_name(f"{raw_path.name}.{sha256_text(old)[:10]}.bak"))
    raw_path.write_text(text, encoding="utf-8", newline="\n")


def _front_abstract(root: Path) -> str:
    """Pick the abstract paragraph out of `00-front*.txt` when there is no abstract section file."""
    for front in sorted((root / "sections").glob("00-front*.txt")):
        paras = _split_paragraphs(front.read_text(encoding="utf-8-sig"))

        def _is_prose(p: str) -> bool:
            words = re.findall(r"[A-Za-z][A-Za-z'\-]*", p)
            return len(words) >= 20 and "@" not in p and sum(w[0].islower() for w in words) / len(words) >= 0.55

        start = next((i for i, p in enumerate(paras) if re.match(r"(?i)a\s*b\s*s\s*t\s*r\s*a\s*c\s*t\b", p)), 0)
        for p in paras[start:]:
            if _is_prose(p):
                return re.sub(r"(?i)^abstract\s*[.:—-]?\s*", "", p)[:1500]
    return ""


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


def _needs_japanese_output(en_para: str, stem: str = "") -> bool:
    """True when a non-reference paragraph has >= 8 ASCII English words outside placeholders and math."""
    plain = PLACEHOLDER_RE.sub("", en_para)
    plain = DISPLAY_DOLLAR_RE.sub("", plain)
    plain = strip_cell_math_spans(plain)
    if len(EN_WORD_RE.findall(plain)) < MIN_EN_WORDS_FOR_JA_CHECK:
        return False
    from verify_v2 import is_bibliographic_meta_para
    return not is_bibliographic_meta_para(en_para, stem)


def _paragraph_translation_ok(en_para: str, ja_para: str, stem: str = "") -> bool:
    if Counter(PLACEHOLDER_RE.findall(en_para)) != Counter(PLACEHOLDER_RE.findall(ja_para)):
        return False
    if _needs_japanese_output(en_para, stem) and not JA_CHAR_RE.search(ja_para):
        return False
    return True


def _backup_existing_output(output_path: Path, *, is_manual_edit: bool) -> None:
    """Back up existing output to `.bak`, and preserve manual edits separately in `.manual.bak`."""
    shutil.copy2(output_path, Path(str(output_path) + ".bak"))
    if is_manual_edit:
        shutil.copy2(output_path, Path(str(output_path) + ".manual.bak"))


def _read_meta_json(meta_path: Path) -> dict:
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Corrupted metadata JSON: {meta_path} ({exc}). "
            "Fix or delete the metadata file, or pass --retranslate to back up and regenerate."
        ) from None
    if not isinstance(data, dict):
        raise RuntimeError(
            f"Corrupted metadata JSON (expected object, got {type(data).__name__}): {meta_path}. "
            "Fix or delete the metadata file, or pass --retranslate to back up and regenerate."
        )
    return data


def _is_manual_reference_meta(meta: dict) -> bool:
    if meta.get("reason") == "manual":
        return True
    return (
        meta.get("result") == "manual"
        and meta.get("backend") != "verbatim"
        and meta.get("reason") != "verbatim"
    )


def _ensure_v2_or_retranslate(output_path: Path, meta_path: Path, retranslate: bool) -> dict | None:
    """Validate that an existing non-empty output file has readable v2/manual metadata when `retranslate=False`."""
    if not output_path.is_file() or not output_path.read_text(encoding="utf-8-sig").strip():
        return None
    if not meta_path.is_file():
        if not retranslate:
            raise RuntimeError(
                f"Refusing to overwrite existing translation without v2 metadata: {output_path}. "
                "Pass --retranslate to back up and retranslate."
            )
        return None
    try:
        meta = _read_meta_json(meta_path)
    except RuntimeError:
        if not retranslate:
            raise
        return None
    if meta.get("result") != "manual" and meta.get("reason") != "manual" and meta.get("version") != 2:
        if not retranslate:
            raise RuntimeError(
                f"Refusing to overwrite audited v1 translation: {output_path} (backend={meta.get('backend')}). "
                "Pass --retranslate to back up and retranslate with PLaMo."
            )
    return meta


def _check_existing_protection(output_path: Path, meta_path: Path, input_hash: str, retranslate: bool,
                               legacy_inputs: tuple | None = None) -> str | None:
    """Protect legacy/manual translations unless `retranslate=True` (fixes C1 & M5).

    Returns skip reason string if translation should be skipped, or None to proceed.
    Raises RuntimeError if an existing legacy/manual file would be overwritten without `retranslate=True`.
    """
    if not output_path.is_file():
        return None
    current_text = output_path.read_text(encoding="utf-8-sig")
    if not current_text.strip():
        return None

    meta = _ensure_v2_or_retranslate(output_path, meta_path, retranslate)
    if meta is None:
        _backup_existing_output(output_path, is_manual_edit=True)
        return None

    if meta.get("result") == "manual" or meta.get("reason") == "manual":
        if not retranslate:
            return "skip_manual"
        _backup_existing_output(output_path, is_manual_edit=True)
        return None

    if meta.get("version") != 2:
        _backup_existing_output(output_path, is_manual_edit=True)
        return None

    current_hash = sha256_text(current_text)
    is_edited = (not meta.get("output_hash")) or (meta.get("output_hash") != current_hash)
    if not retranslate:
        if meta.get("output_hash") and meta.get("output_hash") != current_hash:
            return "skip_edited"
        if _cache_hit(meta, input_hash, legacy_inputs):
            return "skip_cached"

    _backup_existing_output(output_path, is_manual_edit=is_edited)
    return None


def _translate_single_paragraph_robust(
    server: PlamoServerManager,
    single_p: str,
    glossary_entries: list[tuple[str, str]],
    context_text: str,
    form: str,
    stem: str = "",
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
    if _paragraph_translation_ok(single_p, p_ja_clean, stem):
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
                if _paragraph_translation_ok(single_p, restored, stem):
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
                if not s_ok and s_codes:
                    # Sub-fallback A: bracket codes as explicit «code» literals
                    q_sent = s
                    for c in s_codes:
                        q_sent = q_sent.replace(c, f"«{c}»")
                    q_gloss = _matched_glossary_lines(glossary_entries, s) + [f"glossary=«{c}» => «{c}»" for c in s_codes]
                    cand_q, _ = server.translate_raw(
                        q_sent, glossary_lines=q_gloss, context_text=context_text, form=form, temperature=0.0
                    )
                    cand_q = re.sub(r"\n\s*\n+", " ", cand_q.strip())
                    for c in s_codes:
                        cand_q = re.sub(rf"[«《]\s*{re.escape(c)}\s*[»》]", c, cand_q)
                    if not re.search(r"[«»《》]", cand_q) and all(cand_q.count(c) == s.count(c) for c in s_codes):
                        s_ja, s_ok = cand_q, True
                if not s_ok and s_codes:
                    # Sub-fallback B: split dense multi-token sentence on clause delimiters (`; ` or `, `)
                    clauses = [cl.strip() for cl in re.split(r"(?<=[;,])\s+", s) if cl.strip()]
                    if len(clauses) >= 2:
                        cl_out: list[str] = []
                        cl_all_ok = True
                        for cl in clauses:
                            cl_codes = [c for c in s_codes if c in cl]
                            cl_plain = re.sub(rf"{re.escape(prefix)}_\d{{2}}", "", cl)
                            en_words = re.findall(r"[A-Za-z]{2,}", cl_plain)
                            if not en_words:
                                cl_out.append(cl.rstrip(",;、，；").strip())
                                continue
                            cl_gloss = _matched_glossary_lines(glossary_entries, cl) + [f"glossary={c} => {c}" for c in cl_codes]
                            cl_ja, _ = server.translate_raw(
                                cl, glossary_lines=cl_gloss, context_text=context_text, form=form, temperature=0.0
                            )
                            cl_ja = re.sub(r"\n\s*\n+", " ", cl_ja.strip()).rstrip("。、，,;；")
                            cl_ja_plain = re.sub(rf"{re.escape(prefix)}_\d{{2}}", "", cl_ja)
                            has_ja = bool(re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", cl_ja_plain))
                            if (
                                not cl_ja.strip()
                                or not has_ja
                                or not all(cl_ja.count(c) == cl.count(c) for c in cl_codes)
                            ):
                                cl_all_ok = False
                                break
                            cl_out.append(cl_ja)
                        if cl_all_ok:
                            cand_cl = "、".join(cl_out) + ("。" if s.endswith(".") else "")
                            if all(cand_cl.count(c) == s.count(c) for c in s_codes):
                                s_ja, s_ok = cand_cl, True
                if not s_ok:
                    ok_all = False
                    break
                ja_sents.append(s_ja)
            if ok_all:
                restored = "".join(ja_sents)
                for c, orig in occ_map:
                    restored = restored.replace(c, orig, 1)
                if _paragraph_translation_ok(single_p, restored, stem):
                    return restored, True

        # Attempt 4 (last resort): parenthesize comma-isolated appositive tokens (`, eqm_05, ` -> ` (eqm_05), `)
        paren_masked = re.sub(rf",\s*({re.escape(prefix)}_\d{{2}})\s*,", r" (\1),", masked_p)
        if paren_masked != masked_p:
            for temp in (0.0, 0.2):
                res = _try_masked(paren_masked, temp)
                if res is not None:
                    return res, True
    else:
        # Plain paragraph echoed untranslated English: retry with slightly higher temperature.
        cand, _ = server.translate_raw(
            single_p,
            glossary_lines=base_gloss,
            context_text=context_text,
            form=form,
            temperature=0.2,
        )
        cand_clean = re.sub(r"\n\s*\n+", "\n", cand.strip())
        if _paragraph_translation_ok(single_p, cand_clean, stem):
            return cand_clean, True
        p_ja_clean = cand_clean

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
    source_typos: list[dict] | None = None,
) -> dict:
    source_text = source_path.read_text(encoding="utf-8-sig")
    typos = source_typos or []
    send_text, typo_count = apply_source_typos(source_text, typos)
    matched_glossary = _matched_glossary_lines(glossary_entries, send_text, max_glossary_lines=None)

    input_hash = compute_input_hash(source_text, matched_glossary, context_text, typos, form)
    meta_path = Path(str(output_path) + ".meta.json")

    skip_status = _check_existing_protection(output_path, meta_path, input_hash, retranslate,
                                             (source_text, matched_glossary, context_text, typos, form))
    if skip_status:
        return {"stem": source_path.stem, "status": skip_status}

    server.calls.clear()
    src_paras = _split_paragraphs(send_text)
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
            _paragraph_translation_ok(ep, jp, source_path.stem)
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
                    stem=source_path.stem,
                )
                if not ok_p:
                    rejected = Path(str(output_path) + ".rejected")
                    rejected.parent.mkdir(parents=True, exist_ok=True)
                    rejected.write_text(p_ja_clean + "\n", encoding="utf-8", newline="\n")
                    en_ph = Counter(PLACEHOLDER_RE.findall(single_p))
                    ja_ph = Counter(PLACEHOLDER_RE.findall(p_ja_clean))
                    if en_ph != ja_ph:
                        raise RuntimeError(
                            f"{source_path.stem} subchunk {idx}: placeholder mismatch "
                            f"(EN={en_ph} vs JA={ja_ph})"
                        )
                    raise RuntimeError(
                        f"{source_path.stem} subchunk {idx}: untranslated English echo "
                        "(0 Japanese characters in output)"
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
    en_num_src = re.sub(r"(?<=\d%)[\-−](?=\d+(?:\.\d+)?%)", "–", strip_digit_commas(PLACEHOLDER_RE.sub("", source_text)))
    ja_num_src = re.sub(r"(?<=\d%)[\-−](?=\d+(?:\.\d+)?%)", "–", strip_digit_commas(PLACEHOLDER_RE.sub("", final_ja)))
    en_nums = Counter(NUMBER_RE.findall(en_num_src))
    ja_nums = Counter(NUMBER_RE.findall(ja_num_src))
    missing_nums = dict(en_nums - ja_nums)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    raw_dir = output_path.parent.parent / "raw"
    _save_raw_snapshot(raw_dir / f"{output_path.name.removesuffix('.ja.txt')}.raw.ja.txt", final_ja)
    atomic_write_text(output_path, final_ja)

    elapsed = round(time.time() - t0, 2)
    meta = {
        "version": 2,
        "result": "ok",
        "backend": "plamo",
        "model": server.model_id,
        "effort": "",
        "input_hash": input_hash,
        "source_hash": sha256_text(source_text),
        "output_hash": sha256_text(final_ja),
        "sub_chunks": len(sub_chunks),
        "missing_numeric_literals": missing_nums,
        "elapsed_sec": elapsed,
        "backend_kind": server.backend_kind,
        "model_identity": server.identity,
        "source_typo_replacements": typo_count,
        "usage": _summarize_calls(server.calls),
    }
    atomic_write_json(meta_path, meta)
    Path(str(output_path) + ".rejected").unlink(missing_ok=True)

    return {
        "stem": source_path.stem,
        "status": "translated",
        "sub_chunks": len(sub_chunks),
        "missing_nums": len(missing_nums),
        "elapsed_sec": elapsed,
    }


def _cell_needs_translation(cell: str) -> bool:
    stripped = PLACEHOLDER_RE.sub("", cell)
    stripped = strip_cell_math_spans(stripped).strip()
    if not stripped:
        return False
    if PURE_NON_PROSE_CELL.fullmatch(stripped):
        return False
    if re.fullmatch(r"[\$€£¥]?/?(?:h|hr|min|sec|s|km|m|veh|pax)(?:/(?:h|hr|min|sec|s|km|m|veh|pax))?", stripped, re.I):
        return False
    return bool(re.search(r"[A-Za-z]{2,}", stripped))


def _translate_math_cell_fallback(server, raw: str, spans: list[str], glossary_entries, ctx: str) -> str:
    """PLaMo dropped a masked formula: retry unmasked, then translate only the prose between formulas."""
    want = Counter(spans)
    cand, _ = server.translate_raw(raw, glossary_lines=_matched_glossary_lines(glossary_entries, raw),
                                   context_text=ctx, form="plain")
    cand = cand.replace("\t", " ").replace("\n", " ").strip().rstrip("。")
    if Counter(extract_cell_math_spans(cand)) == want:
        return cand
    pieces, pos = [], 0
    matches = list(cell_math_matches(raw))
    for m in [*matches, None]:
        text = raw[pos: m.start() if m else len(raw)]
        if re.search(r"[A-Za-z]{2,}", text):
            ja, _ = server.translate_raw(text.strip(), glossary_lines=_matched_glossary_lines(glossary_entries, text),
                                         context_text=ctx, form="plain")
            text = ja.replace("\t", " ").replace("\n", " ").replace("$", "").strip().rstrip("。")
        pieces.append(text)
        if m:
            pieces.append(m.group(0))
            pos = m.end()
    return " ".join(p.strip() for p in pieces if p.strip())


class _SharedCellCache:
    """Thread-safe cross-table cell cache with in-flight deduplication so parallel tables translate identical labels once."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, str] = {}
        self._inflight: dict[str, threading.Event] = {}

    def get_or_compute(self, key: str, compute_fn) -> tuple[str, bool]:
        """Return `(value, computed_here)`."""
        while True:
            with self._lock:
                if key in self._values:
                    return self._values[key], False
                ev = self._inflight.get(key)
                if ev is None:
                    ev = threading.Event()
                    self._inflight[key] = ev
                    owner = True
                else:
                    owner = False
            if not owner:
                ev.wait()
                continue
            try:
                val = compute_fn()
            except BaseException:
                with self._lock:
                    self._inflight.pop(key, None)
                    ev.set()
                raise
            with self._lock:
                self._values[key] = val
                self._inflight.pop(key, None)
                ev.set()
            return val, True


def translate_tsv_table(
    server: PlamoServerManager,
    en_tsv_path: Path,
    ja_tsv_path: Path,
    glossary_entries: list[tuple[str, str]],
    exact_glossary: dict[str, str],
    table_context: str = "",
    retranslate: bool = False,
    source_typos: list[dict] | None = None,
    shared_cell_cache: _SharedCellCache | None = None,
) -> dict:
    en_raw_text = en_tsv_path.read_text(encoding="utf-8-sig")
    typos = source_typos or []
    typo_count = 0
    matched_gloss = _matched_glossary_lines(
        glossary_entries, apply_source_typos(en_raw_text, typos)[0], max_glossary_lines=None
    )
    input_hash = compute_input_hash(en_raw_text, matched_gloss, table_context, typos)
    meta_path = Path(str(ja_tsv_path) + ".meta.json")
    skip_status = _check_existing_protection(ja_tsv_path, meta_path, input_hash, retranslate,
                                             (en_raw_text, matched_gloss, table_context, typos, ""))
    if skip_status:
        return {"table": en_tsv_path.name, "status": skip_status}

    en_rows = [list(r) for r in csv.reader(io.StringIO(en_raw_text), delimiter="\t")]
    if not en_rows:
        return {"table": en_tsv_path.name, "status": "empty"}

    header_preview = " | ".join(en_rows[0])
    ctx = table_context if shared_cell_cache is not None else (
        (table_context + "\n" if table_context else "") + f"Table columns: {header_preview}"
    )
    cell_cache = shared_cell_cache if shared_cell_cache is not None else _SharedCellCache()
    ja_rows: list[list[str]] = []
    translated_cells = 0
    numeric_warnings: dict[str, dict] = {}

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

    server.calls.clear()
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
            else:
                def _compute_cell(raw_cell: str = raw) -> tuple[str, int]:
                    # Protect inline $...$ formulas with math-like tokens before sending to PLaMo
                    math_occ: list[tuple[str, str]] = []
                    m_idx = 0
                    c_pref = "cellm"
                    while f"{c_pref}_" in raw_cell:
                        c_pref += "x"

                    def _mask_math(m: re.Match) -> str:
                        nonlocal m_idx
                        m_idx += 1
                        tok = f"{c_pref}_{m_idx:02d}"
                        math_occ.append((tok, m.group(0)))
                        return tok

                    masked_raw, n_typos = apply_source_typos(sub_cell_math_spans(raw_cell, _mask_math), typos)
                    g_lines = _matched_glossary_lines(glossary_entries, masked_raw) + [
                        f"glossary={tok} => {tok}" for tok, _ in math_occ
                    ]
                    cand_raw, _ = server.translate_raw(masked_raw, glossary_lines=g_lines, context_text=ctx, form="plain")
                    out_cand = cand_raw.replace("\t", " ").replace("\n", " ").strip().rstrip("。")
                    if raw_cell.endswith(".") and not out_cand.endswith(("。", ".")):
                        out_cand += "。"
                    if math_occ:
                        if all(out_cand.count(tok) == 1 for tok, _ in math_occ):
                            for tok, orig_m in math_occ:
                                out_cand = out_cand.replace(tok, orig_m, 1)
                        else:
                            out_cand = _translate_math_cell_fallback(
                                server, raw_cell, [m for _, m in math_occ], glossary_entries, ctx
                            )
                    return out_cand, n_typos

                holder: dict[str, int] = {"typos": 0}

                def _compute_val() -> str:
                    val, n_t = _compute_cell()
                    holder["typos"] = n_t
                    return val

                cand, computed_here = cell_cache.get_or_compute(raw, _compute_val)
                if computed_here:
                    typo_count += holder["typos"]
                    translated_cells += 1

            en_prose_only = re.sub(r"(?<=\d%)[\-−](?=\d+(?:\.\d+)?%)", "–", strip_digit_commas(strip_cell_math_spans(PLACEHOLDER_RE.sub("", raw))))
            ja_prose_only = re.sub(r"(?<=\d%)[\-−](?=\d+(?:\.\d+)?%)", "–", strip_digit_commas(strip_cell_math_spans(PLACEHOLDER_RE.sub("", cand))))
            missing_nums = Counter(NUMBER_RE.findall(en_prose_only)) - Counter(NUMBER_RE.findall(ja_prose_only))
            if missing_nums:  # e.g. "$60–100,000" expanded to "60,000～100,000": report, do not abort (as in body text)
                numeric_warnings[f"r{r_idx}c{c_idx}"] = dict(missing_nums)
            if (
                Counter(PLACEHOLDER_RE.findall(raw)) != Counter(PLACEHOLDER_RE.findall(cand))
                or Counter(extract_cell_math_spans(raw)) != Counter(extract_cell_math_spans(cand))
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

    _save_raw_snapshot(ja_tsv_path.parent / "raw" / ja_tsv_path.name, final_tsv)
    atomic_write_text(ja_tsv_path, final_tsv)

    meta = {
        "version": 2,
        "result": "ok",
        "backend": "plamo",
        "model": server.model_id,
        "input_hash": input_hash,
        "source_hash": sha256_text(en_raw_text),
        "output_hash": sha256_text(final_tsv),
        "translated_cells": translated_cells,
        "missing_numeric_literals": numeric_warnings,
        "backend_kind": server.backend_kind,
        "model_identity": server.identity,
        "source_typo_replacements": typo_count,
        "usage": _summarize_calls(server.calls),
    }
    atomic_write_json(meta_path, meta)
    Path(str(ja_tsv_path) + ".rejected").unlink(missing_ok=True)

    return {"table": en_tsv_path.name, "status": "translated", "translated_cells": translated_cells}


def _run_ordered(tasks: list, workers: int) -> list:
    """Run tasks and return results in task order; in parallel mode the first failure *in task order* is raised."""
    if workers <= 1 or len(tasks) <= 1:
        return [task() for task in tasks]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(task) for task in tasks]
        try:
            wait(futures)
        except BaseException:
            for fut in futures:
                fut.cancel()
            raise
    return [fut.result() for fut in futures]


def _translate_hub_title(server, root: Path) -> None:
    """Give a TeX-ingested paper a Japanese title (keeps the original in `hub.title_en`)."""
    path = root / "meta/page_map.json"
    if not path.is_file():
        return
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    hub = data.get("hub") or {}
    title = str(hub.get("title") or "").strip()
    if not title or hub.get("title_en") or re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", title) or " " not in title:
        return
    ja, _ = server.translate_raw(title, form="plain")
    ja = ja.strip().rstrip("。．.")
    if ja and "\n" not in ja and re.search(r"[\u3040-\u30ff\u4e00-\u9fff]", ja):
        hub.update(title=ja, title_en=title)
        data["hub"] = hub
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def translate_paper(
    paper_root: Path,
    prefer_size: str = "8b",
    target_words: int = 900,
    retranslate: bool = False,
    backend: str | None = None,
    gguf: Path | None = None,
    api_model: str | None = None,
    jobs: int | None = None,
) -> dict:
    """`jobs` parallelizes files on the official API only (default 4 there, 1 for the local server)."""
    if jobs is not None and jobs < 1:
        raise ValueError("--jobs must be >= 1")
    root = paper_root.resolve()
    page_map_path = root / "meta/page_map.json"
    verbatim: set[str] = set()
    context_parts: list[str] = []
    if page_map_path.is_file():
        pm = json.loads(page_map_path.read_text(encoding="utf-8-sig"))
        verbatim = set(pm.get("verbatim_parts", []))
        hub_cit = pm.get("hub", {}).get("citation", "")
        if hub_cit:
            context_parts.append(hub_cit)

    abstract = ""
    for abs_cand in sorted((root / "sections").glob("*abstract*.txt")):
        abstract = abs_cand.read_text(encoding="utf-8-sig").strip()[:1500]
        if abstract:
            break
    abstract = abstract or _front_abstract(root)
    if abstract:
        context_parts.append(abstract)
    context_text = "\n\n".join(context_parts)

    glossary_path = root / "rebuild/glossary.json"
    glossary_entries, exact_glossary = _load_glossary_entries(glossary_path if glossary_path.is_file() else None)
    _, source_typos = load_glossary_data(glossary_path)
    context_text = apply_source_typos(context_text, source_typos)[0]

    sources = sorted((root / "sections").glob("*.txt"))
    if not sources:
        raise FileNotFoundError(f"No sections/*.txt found in {root}")

    dest_dir = root / "ja/parts"
    dest_dir.mkdir(parents=True, exist_ok=True)

    # Pre-check C1 protection BEFORE starting the 5GB llama-server so failures fail fast in <0.1s!
    if not retranslate:
        for src in sources:
            out = dest_dir / f"{src.stem}.ja.txt"
            meta_p = Path(str(out) + ".meta.json")
            if is_reference_stem(src.stem, verbatim):
                if out.is_file() and out.read_text(encoding="utf-8-sig").strip() and meta_p.is_file():
                    _read_meta_json(meta_p)
            else:
                _ensure_v2_or_retranslate(out, meta_p, retranslate=False)
        for en_tsv in list_table_tsvs(root / "rebuild/tables"):
            ja_tsv = root / "rebuild/tables-ja" / en_tsv.name
            _ensure_v2_or_retranslate(ja_tsv, Path(str(ja_tsv) + ".meta.json"), retranslate=False)

    with make_backend(backend, prefer_size=prefer_size, gguf=gguf, api_model=api_model) as server:
        is_api = server.backend_kind == "official_api"
        workers = (jobs or 4) if is_api else 1
        section_tasks: list = []
        table_tasks: list = []

        for src in sources:
            out = dest_dir / f"{src.stem}.ja.txt"
            if is_reference_stem(src.stem, verbatim):
                raw = src.read_text(encoding="utf-8-sig")
                meta_p = Path(str(out) + ".meta.json")
                if out.is_file() and out.read_text(encoding="utf-8-sig").strip():
                    current = out.read_text(encoding="utf-8-sig")
                    is_manual_ref = False
                    if not meta_p.is_file():
                        is_manual_ref = sha256_text(current) != sha256_text(raw)
                    else:
                        try:
                            ref_meta = _read_meta_json(meta_p)
                        except RuntimeError:
                            if not retranslate:
                                raise
                            is_manual_ref = True
                        else:
                            is_manual_ref = (
                                _is_manual_reference_meta(ref_meta)
                                or ref_meta.get("output_hash") != sha256_text(current)
                            )
                    if is_manual_ref and not retranslate:
                        section_tasks.append(functools.partial(dict, stem=src.stem, status="skipped_manual"))
                        continue
                    if retranslate:
                        _backup_existing_output(out, is_manual_edit=is_manual_ref)
                atomic_write_text(out, raw)
                atomic_write_json(
                    meta_p,
                    {
                        "version": 2,
                        "result": "manual",
                        "reason": "verbatim",
                        "backend": "verbatim",
                        "source_hash": sha256_text(raw),
                        "output_hash": sha256_text(raw),
                    },
                )
                section_tasks.append(functools.partial(dict, stem=src.stem, status="verbatim"))
                continue

            section_tasks.append(functools.partial(
                translate_section_with_guard,
                server=server,
                source_path=src,
                output_path=out,
                glossary_entries=glossary_entries,
                context_text=context_text,
                target_words=target_words,
                retranslate=retranslate,
                source_typos=source_typos,
            ))

        shared_table_cache = _SharedCellCache()
        for en_tsv in list_table_tsvs(root / "rebuild/tables"):
            table_tasks.append(functools.partial(
                translate_tsv_table,
                server=server,
                en_tsv_path=en_tsv,
                ja_tsv_path=root / "rebuild/tables-ja" / en_tsv.name,
                glossary_entries=glossary_entries,
                exact_glossary=exact_glossary,
                table_context=context_text[:500],
                retranslate=retranslate,
                source_typos=source_typos,
                shared_cell_cache=shared_table_cache,
            ))

        reports = _run_ordered(section_tasks + table_tasks, workers)
        _translate_hub_title(server, root)
        section_reports = reports[: len(section_tasks)]
        table_reports = reports[len(section_tasks) :]

    return {"sections": section_reports, "tables": table_reports}


if __name__ == "__main__":
    import argparse

    configure_utf8_stdio()

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paper", type=Path)
    ap.add_argument("--size", default="8b", choices=("8b", "2b"))
    ap.add_argument("--chunk-words", type=int, default=900)
    ap.add_argument("--retranslate", action="store_true", help="Back up and retranslate existing translations")
    ap.add_argument("--backend", choices=("auto", "local", "api"), default=None, help="default: $PLAMO_BACKEND or local")
    ap.add_argument("--gguf", type=Path, default=None, help="load exactly this GGUF (local backend)")
    ap.add_argument("--api-model", default=None)
    ap.add_argument("--jobs", type=int, default=None, help="parallel files (official API only; default 4)")
    ns = ap.parse_args()
    result = translate_paper(
        ns.paper,
        prefer_size=ns.size,
        target_words=ns.chunk_words,
        retranslate=ns.retranslate,
        backend=ns.backend,
        gguf=ns.gguf,
        api_model=ns.api_model,
        jobs=ns.jobs,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
