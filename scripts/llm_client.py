#!/usr/bin/env python3
"""The only place that sends prompts or page images to an LLM; nothing else talks to a model."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request

from common import run_utf8
from platform_config import cli_subprocess_env, describe_candidate, is_lightweight_model

LLM_BACKENDS = ("claude", "gemini", "openai", "anthropic", "codex")
VENDORS = {"claude": "anthropic", "anthropic": "anthropic", "gemini": "google", "codex": "openai", "openai": "openai"}
# prompts passed as an argument: Windows caps the whole command line at 32 KB, POSIX ARG_MAX is about 1 MB
POSIX_ARGV_LIMIT = 200000
WIN_ARGV_LIMIT = 24000
LINUX_ARG_BYTES = 131072  # Linux also caps each single argument (MAX_ARG_STRLEN)
AGY_LOGIN_HELP = ("agy CLI is not logged in. Run 'agy login' in a terminal, "
                  "or use '--mode single' for single-provider audit.")


def vendor_of(backend: str, model: str | None) -> str:
    raw = (model or "").strip().lower()
    tail = raw.rsplit("/", 1)[-1]
    for cand in (tail, raw):
        if cand.startswith(("claude", "anthropic.")) or ".anthropic.claude" in cand or "/claude-" in cand:
            return "anthropic"
        if cand.startswith(("gemini", "google.")) or ".google.gemini" in cand or "/gemini-" in cand:
            return "google"
        if cand.startswith(("gpt", "o1", "o3", "o4", "codex")) or "/gpt-" in cand:
            return "openai"
    return VENDORS.get(backend, backend)


def parse_json_text(text: str) -> dict:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM response contains no JSON object")
    return json.loads(text[start : end + 1])


# Only wording of provider/CLI failures: this decides whether another model may take over.
_UNAVAILABLE_RE = re.compile(
    r"rate[ _-]?limit|usage[ _-]?limit|plan limit|hit your (?:[\w-]+ ){0,2}limit"
    r"|(?:hour|hourly|session|daily|weekly|monthly|opus|sonnet) limit reached"
    r"|\bquota|insufficient_quota|resource[ _]exhausted|too many requests|credit balance|insufficient (?:credit|balance)"
    r"|overloaded|\bHTTP 40[12]\b"
    # a bare 429 may also be a token count or a cost in the JSON that an error message quotes
    r"|(?:status|code)\"?\s*[:=]?\s*(?:429|529)\b|(?<![\w.$])(?<!\":)(?<!\": )(?:429|529)(?![\w.])"
    r"|not logged in|please (?:sign|log) ?in|please run /login|login required|authentication[ _](?:failed|error)"
    r"|invalid (?:x-)?api[ -]key|unauthorized|oauth token (?:has )?expired|needs ANTHROPIC_API_KEY",
    re.I,
)


def _reported_errors(output: str) -> str:
    """Error events of a CLI's JSON output. Other events may quote the paper, which can itself mention quotas."""
    found = []
    for line in output.splitlines():
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("is_error"):
            found.append(str(event.get("result") or event.get("error")))
        elif event.get("type") in ("error", "turn.failed"):
            found.append(str(event.get("message") or event.get("error")))
    return "\n".join(found)


def is_quota_or_auth_error(exc: BaseException) -> bool:
    """True when the backend refused the call (rate/plan limit, no credit, overload, not logged in).
    Bad replies (ValueError), timeouts and program errors are False: they must not switch models."""
    if not isinstance(exc, RuntimeError):
        return False
    return bool(_UNAVAILABLE_RE.search(f"{exc}\n{_reported_errors(getattr(exc, 'output', '') or '')}"))


def report_fallback(tag: str, cand: dict, exc: BaseException, following: dict) -> None:
    reason = " ".join(str(exc).split())[-200:]
    print(f"[{tag}] candidate {describe_candidate(cand)} unavailable ({reason}); "
          f"trying next candidate {describe_candidate(following)}", file=sys.stderr)


def _run(cmd: list[str], stdin: str | None, timeout: int) -> str:
    sub_env = cli_subprocess_env()
    with tempfile.TemporaryDirectory(prefix="paper-ja-llm-", ignore_cleanup_errors=True) as cwd:  # no project instructions in scope
        p = (run_utf8(cmd, stdin=stdin, cwd=Path(cwd), timeout=timeout) if sub_env is None
             else run_utf8(cmd, stdin=stdin, cwd=Path(cwd), timeout=timeout, env=sub_env))
    if p.returncode != 0:
        error = RuntimeError(f"{cmd[0]} exited {p.returncode}: {(p.stderr or p.stdout)[-600:]}")
        error.output = f"{p.stderr}\n{p.stdout}"
        raise error
    return p.stdout


def _post(url: str, headers: dict, body: dict, timeout: int) -> dict:
    for name, value in headers.items():
        # http.client quotes the whole header value in its error for control characters.
        if name.lower() in ("authorization", "x-api-key"):
            if not all(33 <= ord(c) <= 126 for c in value.removeprefix("Bearer ")):
                raise RuntimeError("API key contains invalid characters (value withheld)")
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"LLM request failed: HTTP {exc.code}") from None


def _last_result_event(stdout: str) -> dict | None:
    events = []
    for line in stdout.splitlines():
        if line.startswith("{"):
            try:
                events.append(json.loads(line))
            except ValueError:
                continue
    event = next((e for e in reversed(events) if "result" in (e.get("event"), e.get("type"))), None)
    if event is not None and isinstance(event.get("result"), dict):  # agy nests the payload
        return event["result"]
    return event


def _agy_auth_failed(text: str) -> bool:
    return any(s in text.lower() for s in ("authentication failed", "please sign in"))


def _agy(prompt: str, model: str, timeout: int, effort: str | None = None) -> tuple[str, dict]:
    base = ["agy", "--print-timeout", "0", "--sandbox", "--disable-slash-commands"]
    if effort and not model.endswith(f"-{effort}"):  # `gemini-4-neon-high` already names its effort
        base += ["--effort", effort]
    limit = WIN_ARGV_LIMIT if sys.platform.startswith("win") else POSIX_ARGV_LIMIT
    fits = len(prompt) <= limit and not sys.platform.startswith("win")
    if fits and sys.platform.startswith("linux"):
        fits = len(prompt.encode("utf-8")) < LINUX_ARG_BYTES
    try:
        if fits:
            data = json.loads(_run(base + ["--output-format", "json", "--model", model, "-p", prompt], None, timeout))
        else:
            message = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}},
                                 ensure_ascii=False)
            out = _run(base + ["--input-format", "stream-json", "--output-format", "stream-json", "--model", model,
                               "-p", ""], message + "\n", timeout)
            data = _last_result_event(out) or {"status": "ERROR", "error": out[-600:]}
    except RuntimeError as exc:
        if _agy_auth_failed(getattr(exc, "output", str(exc))):
            raise RuntimeError(AGY_LOGIN_HELP) from None
        raise
    text = data.get("response") or data.get("result")
    if data.get("is_error") or data.get("status", "SUCCESS") != "SUCCESS" or not isinstance(text, str):
        if _agy_auth_failed(str(data.get("error") or data)):
            raise RuntimeError(AGY_LOGIN_HELP)
        raise RuntimeError(f"agy error: {str(data)[:600]}")
    return text, data.get("usage") or {}


def _resolve_claude_model_id(data: dict, requested: str | None) -> str | None:
    usage_map = data.get("modelUsage")
    if isinstance(usage_map, dict) and usage_map:
        if requested and requested in usage_map:
            return requested
        ranked = sorted(
            usage_map.items(),
            key=lambda kv: (
                not is_lightweight_model(kv[0]),
                ((kv[1].get("outputTokens") or 0) + (kv[1].get("inputTokens") or 0)) if isinstance(kv[1], dict) else 0,
                (kv[1].get("outputTokens") or 0) if isinstance(kv[1], dict) else 0,
            ),
            reverse=True,
        )
        if ranked and isinstance(ranked[0][0], str) and ranked[0][0].strip():
            return ranked[0][0].strip()
    raw = data.get("model")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return requested


def _parse_codex_jsonl_meta(stdout: str) -> tuple[str | None, int | None, int | None]:
    resolved: str | None = None
    in_tok: int | None = None
    out_tok: int | None = None
    for line in stdout.splitlines():
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        for src in (ev, ev.get("payload") if isinstance(ev.get("payload"), dict) else {}):
            cand = src.get("model")
            if resolved is None and isinstance(cand, str) and cand.strip():
                resolved = cand.strip()
            usage = src.get("usage")
            if isinstance(usage, dict):
                if usage.get("input_tokens") is not None:
                    in_tok = usage.get("input_tokens")
                if usage.get("output_tokens") is not None:
                    out_tok = usage.get("output_tokens")
    return resolved, in_tok, out_tok


def call_llm(backend: str, system: str, user: str, model: str | None = None, timeout: int = 600, *,
             effort: str | None = None) -> dict:
    """Return {"text", "seconds", "input_tokens", "output_tokens", "cost_usd", "tokens_estimated", "resolved_model"}.
    `effort` reaches the claude, codex and agy CLIs; the other backends have no such option and ignore it."""
    start = time.monotonic()
    in_tok = out_tok = cost = None
    resolved_model: str | None = model
    joined = f"{system}\n\n{user}" if system else user
    if backend == "claude":
        cmd = ["claude", "-p", "--output-format", "json", "--tools", "", "--strict-mcp-config",
               "--safe-mode", "--no-session-persistence"]
        stdin = user
        if system:
            if len(system) > 4000 or (sys.platform.startswith("win") and "\n" in system):
                cmd += ["--system-prompt", "Follow the instructions at the start of the user message."]
                stdin = joined
            else:
                cmd += ["--system-prompt", system]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        data = json.loads(_run(cmd, stdin, timeout))
        if data.get("is_error"):
            raise RuntimeError(f"claude error: {str(data.get('result'))[:600]}")
        text, u = data.get("result", ""), data.get("usage") or {}
        in_tok = sum(u.get(k) or 0 for k in
                     ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")) or None
        out_tok, cost = u.get("output_tokens"), data.get("total_cost_usd")
        resolved_model = _resolve_claude_model_id(data, model)
    elif backend == "gemini":
        if shutil.which("agy"):
            eff_model = model or os.environ.get("PAPER_AUDIT_GEMINI_MODEL", "gemini-4-neon-high")
            text, u = _agy(joined, eff_model, timeout, effort)
            in_tok, out_tok = u.get("input_tokens"), u.get("output_tokens")
            resolved_model = eff_model
        elif shutil.which("gemini"):
            text = _run(["gemini"] + (["-m", model] if model else []) + ["-p", ""], joined, timeout)
            resolved_model = model
        else:
            raise RuntimeError("gemini backend needs `agy` or `gemini` on PATH")
    elif backend == "codex":
        with tempfile.TemporaryDirectory(prefix="paper-ja-codex-", ignore_cleanup_errors=True) as out_dir:
            last = Path(out_dir) / "last.txt"
            stdout = _run(
                ["codex", "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                 "--ephemeral", "-o", str(last)] + (["-m", model] if model else [])
                + (["-c", f'model_reasoning_effort="{effort}"'] if effort else []) + ["-"],
                joined,
                timeout,
            )
            text = last.read_text(encoding="utf-8-sig")
            ev_model, ev_in, ev_out = _parse_codex_jsonl_meta(stdout)
            resolved_model = ev_model or model
            in_tok, out_tok = ev_in, ev_out
    elif backend == "openai":
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        model = model or os.environ.get("OPENAI_MODEL")
        if not model:
            raise RuntimeError("openai backend needs a model (--model or OPENAI_MODEL)")
        key = os.environ.get("OPENAI_API_KEY", "")
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
        data = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"} if key else {},
                     {"model": model, "messages": messages}, timeout)
        text, u = data["choices"][0]["message"]["content"], data.get("usage") or {}
        in_tok, out_tok = u.get("prompt_tokens"), u.get("completion_tokens")
        resolved_model = (data.get("model") if isinstance(data.get("model"), str) and data.get("model").strip()
                          else model)
    elif backend == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("anthropic backend needs ANTHROPIC_API_KEY")
        base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        eff_model = model or "claude-opus-5-6"
        body = {"model": eff_model, "max_tokens": 16000,
                "messages": [{"role": "user", "content": user}]}
        if system:
            body["system"] = system
        data = _post(f"{base}/v1/messages", {"x-api-key": key, "anthropic-version": "2023-06-01"}, body, timeout)
        if data.get("stop_reason") == "max_tokens":
            raise RuntimeError("anthropic response truncated at max_tokens")
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        u = data.get("usage") or {}
        in_tok, out_tok = u.get("input_tokens"), u.get("output_tokens")
        resolved_model = (data.get("model") if isinstance(data.get("model"), str) and data.get("model").strip()
                          else eff_model)
    else:
        raise ValueError(f"unknown backend: {backend}")
    estimated = in_tok is None or out_tok is None
    if estimated:  # rough: ~3 characters per token for mixed EN/JA
        in_tok = in_tok or math.ceil(len(joined) / 3)
        out_tok = out_tok or math.ceil(len(text) / 3)
    return {"text": text, "seconds": round(time.monotonic() - start, 2), "input_tokens": in_tok,
            "output_tokens": out_tok, "cost_usd": cost, "tokens_estimated": estimated,
            "resolved_model": resolved_model}


def call_claude_vision(model: str, system: str, content: list[dict], timeout: int = 600, *,
                       effort: str | None = None) -> tuple[str, dict]:
    if len(system) > 4000 or (sys.platform.startswith("win") and "\n" in system):
        content = [{"type": "text", "text": system}, *content]
        system = "Follow the instructions at the start of the user message."
    message = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
    cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--tools", "", "--strict-mcp-config", "--safe-mode", "--no-session-persistence",
           "--model", model, "--system-prompt", system]
    if effort:
        cmd += ["--effort", effort]
    sub_env = cli_subprocess_env()
    with tempfile.TemporaryDirectory(prefix="paper-ja-vision-", ignore_cleanup_errors=True) as cwd:
        p = (run_utf8(cmd, stdin=message + "\n", cwd=Path(cwd), timeout=timeout) if sub_env is None
             else run_utf8(cmd, stdin=message + "\n", cwd=Path(cwd), timeout=timeout, env=sub_env))
    result = _last_result_event(p.stdout)
    if p.returncode != 0 or result is None or result.get("is_error"):
        error = RuntimeError(f"claude exited {p.returncode}: {(p.stderr or str(result))[-500:]}")
        error.output = p.stdout
        raise error
    u = result.get("usage", {})
    return result.get("result", ""), {
        "input_tokens": sum(u.get(k) or 0 for k in
                            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
        "output_tokens": u.get("output_tokens") or 0, "cost_usd": result.get("total_cost_usd")}
