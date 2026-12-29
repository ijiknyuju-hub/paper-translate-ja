#!/usr/bin/env python3
"""Patch-only translation audit: deterministic pre/post-processing around LLM judgements (method C).

Pipeline: collect items -> add canary copies -> sharded primary audit -> safe patch apply
-> cross-vendor diff verification -> report (and optional hash-bound stamp).
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import random
import re
import secrets
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from auto_glossary import load_glossary_data, term_matches  # noqa: E402
from common import (atomic_write_text, configure_utf8_stdio, extract_cell_math_spans,  # noqa: E402
                    strip_cell_math_spans, update_translation_meta)
from llm_client import VENDORS, call_llm, is_quota_or_auth_error, report_fallback, vendor_of  # noqa: E402
from platform_config import (EFFORT_LEVELS, SINGLE_CLAUDE_MODEL, audit_stamp_uses_lightweight,  # noqa: E402
                             describe_candidate, detect_available_llms, is_lightweight_model, load_user_settings,
                             pick_default_llm, stage_attempts)
from paper_ir import auditable_hashes, is_reference_stem, list_table_tsvs, load_paper_document  # noqa: E402

PH_RE = re.compile(r"⟦(?:EQ|IM|TABLE|FIG):[^⟧]+⟧")
MATH_PH_RE = re.compile(r"⟦(?:EQ|IM):[^⟧]+⟧")
ASSET_PH_RE = re.compile(r"⟦(?:TABLE|FIG):[^⟧]+⟧")
ANY_PH_RE = re.compile(r"⟦[^⟦⟧]*⟧")
WORD_RE = re.compile(r"[A-Za-z]+(?:['’\-][A-Za-z]+)*")
HEADING_EN_RE = re.compile(r"^(?:\d+(?:\.\d+)*|[A-Z])\.?\s+[A-Za-z]")
SPANNING_EQ_RISK_Q = (
    "Sentence spans an intervening display equation (see context_before/context_after); "
    "verify continuity of subject, subordinate clauses, and condition scope across the equation."
)
BLOCKING = ("critical", "major")
MAX_LEGEND = 120
CANARY_OFFSET = 500
VERIFIER_CANARY_OFFSET = 700
STAMP_GATE_VERSION = 2
CANARY_TYPES = ("if_to_iff", "polarity_flip", "instant_duration_flip", "pairing_or_negation")
VERIFIER_CANARY_TYPES = ("if_to_iff", "polarity_flip", "pairing_or_negation")

RISK_RULES = [
    (r"\b(respectively|corresponding(ly)?)\b", "Verify exact left-to-right pairing around 'respectively'."),
    (r"\b(if|iff|necessary and sufficient)\b",
     "Verify condition direction; ensure simple 'if' is NOT translated as 'iff' (ときに限り/必要十分)."),
    (r"\b(early|earlier|late|later|earliest|latest|desired|time|times|duration|durations|interval|intervals)\b",
     "Check time-instant (時刻/早着/遅着) vs duration (時間/間隔) and early/late arrival vs morning/night."),
    (r"(dis-?utilit|\bminim|\bmaxim|\bincreas|\bdecreas|\bhigher\b|\blower|\bless\b|\bgreater\b)",
     "Check polarity (utility vs disutility) and direction of change/inequality."),
    (r"\b(not|never|neither|without|unless|only|at least|at most)\b", "Check negation and quantifier scope."),
]

PRIMARY_PROMPT = """You audit an English->Japanese translation of an academic paper. Do not use any tools.
For every item, compare `en` with `ja` and report meaning errors: reversed condition/negation/inequality/direction,
wrong pairing, omitted or added content, time-instant vs duration confusion, wrong technical term.
Use `math_legend`, `context_before`/`context_after`, and `risk_questions` as extra checks. Style preferences are not errors.
Severity: critical = conclusion reversed or content lost; major = a reader would misunderstand; minor = small inaccuracy.
NEVER rewrite a whole paragraph. Give minimal patches: `old` is an exact substring of `ja` occurring exactly once,
`new` replaces it. Keep every ⟦...⟧ placeholder and $...$ math token unchanged.
Return ONLY this JSON, with exactly one result per input id:
{"results":[{"id":"...","status":"ok"|"mismatch","severity":"none"|"minor"|"major"|"critical","issue":"",
"patches":[{"old":"...","new":"..."}]}]}
"""

VERIFY_PROMPT = """You are an independent checker of an English->Japanese academic translation. Do not use any tools.
For every item decide whether `ja` still has a critical or major meaning error relative to `en`.
`context_en`/`context_ja` are neighbouring sentences for reference only. Do not propose rewrites.
Return ONLY this JSON, with exactly one result per input id:
{"results":[{"id":"...","status":"ok"|"mismatch","severity":"none"|"minor"|"major"|"critical","issue":""}]}
"""


REPAIR_PROMPT = """You fix remaining meaning errors in an English->Japanese academic translation. Do not use any tools.
An independent checker flagged each item; its comment is in `verifier_issue`.
Re-compare `en` and `ja` carefully: if `verifier_issue` identifies a genuine critical or major meaning error,
replace ONE WHOLE Japanese sentence with a consistent rewrite of that sentence (`old -> new`), so that
no duplicated or contradicting clause is left behind (`old` is an exact substring of `ja` occurring exactly once).
If `ja` is already accurate and `verifier_issue` is a false alarm, return `status` "ok", `severity` "none", and `patches` [].
Keep every ⟦...⟧ placeholder and $...$ math token unchanged.
Return ONLY this JSON, with exactly one result per input id:
{"results":[{"id":"...","status":"ok"|"mismatch","severity":"none"|"minor"|"major"|"critical","issue":"",
"patches":[{"old":"...","new":"..."}]}]}
"""


# ---------------------------------------------------------------- collection

def split_paras(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]


def english_word_count(text: str) -> int:
    return len(WORD_RE.findall(ANY_PH_RE.sub(" ", strip_cell_math_spans(text))))


def placeholders(text: str) -> Counter:
    return Counter(PH_RE.findall(text))


def math_tokens(text: str) -> Counter:
    return Counter(ANY_PH_RE.findall(text)) + Counter(extract_cell_math_spans(text))


def load_math_map(paper_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for fname, key, kind in (("inline-math.json", "inline", "IM"), ("equations.json", "equations", "EQ")):
        path = paper_dir / "rebuild" / fname
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        data = data.get(key, data) if isinstance(data, dict) else {}
        for name, val in data.items():
            if isinstance(val, dict):
                val = val.get("latex") or val.get("tex") or ""
            if isinstance(val, str) and val:
                out[f"⟦{kind}:{name}⟧"] = val[:MAX_LEGEND]
    return out


def detect_risk_questions(en_text: str, math_legend: dict | None = None) -> list[str]:
    text = ANY_PH_RE.sub(" ", en_text).lower()
    return [q for pat, q in RISK_RULES if re.search(pat, text)]


def read_tsv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f, delimiter="\t"))


def expand_placeholders(text: str, math_map: dict[str, str], max_chars: int = 240, *, from_end: bool = False) -> str:
    """Expand `⟦EQ:...⟧` / `⟦IM:...⟧` using `math_map` and clamp to a compact snippet."""
    def _repl(m: re.Match) -> str:
        tok = m.group(0)
        tex = math_map.get(tok)
        if not tex:
            return tok
        compact = re.sub(r"\s+", " ", tex).strip()
        return f"${compact}$"

    expanded = re.sub(r"\s+", " ", MATH_PH_RE.sub(_repl, text)).strip()
    if len(expanded) <= max_chars:
        return expanded
    if from_end:
        return "…" + expanded[-(max_chars - 1):].lstrip()
    return expanded[: max_chars - 1].rstrip() + "…"


def _is_math_only_para(text: str) -> bool:
    """True for standalone display-equation or math-only paragraphs (`⟦EQ:...⟧`, `⟦IM:...⟧`)."""
    if ASSET_PH_RE.search(text) or not MATH_PH_RE.search(text):
        return False
    return english_word_count(text) == 0


def _spans_display_math(prev_en: str, next_en: str) -> bool:
    """True when a sentence continues across an intervening display-math paragraph."""
    prev_s = prev_en.rstrip()
    next_s = next_en.lstrip()
    if not prev_s or not next_s:
        return False
    if re.match(r"^[a-z,;:]", next_s):
        return True
    if not re.search(r"[.!?][\"'”’)\]]*$", prev_s):
        return True
    return False


def _make_item(item_id, en, ja, math_map, **extra) -> dict:
    legend = {t: math_map[t] for t in dict.fromkeys(PH_RE.findall(en + ja)) if t in math_map}
    item = {"id": item_id, "en": en, "ja": ja, "math_legend": legend,
            "risk_questions": detect_risk_questions(en, legend)}
    item.update(extra)
    return item


def collect_audit_items(paper_dir: Path) -> dict:
    """Return {"items", "skipped_non_prose", "mechanical_errors"}."""
    paper_dir = Path(paper_dir)
    math_map = load_math_map(paper_dir)
    items, skipped, errors = [], [], []

    struct_paras: dict[str, dict] = {}
    struct_path = paper_dir / "meta/structure.json"
    if struct_path.is_file():
        try:
            sraw = json.loads(struct_path.read_text(encoding="utf-8-sig"))
            if isinstance(sraw, dict):
                raw_p = sraw.get("paragraphs", sraw)
                if isinstance(raw_p, dict):
                    struct_paras = raw_p
        except (OSError, ValueError):
            pass

    pm_path = paper_dir / "meta/page_map.json"
    if pm_path.is_file():
        try:
            pm = json.loads(pm_path.read_text(encoding="utf-8-sig"))
            hub = pm.get("hub") if isinstance(pm, dict) else None
            if isinstance(hub, dict):
                title_en = str(hub.get("title_en") or "").strip()
                title_field = (
                    "title"
                    if isinstance(hub.get("title"), str) and hub["title"].strip()
                    else ("title_ja" if isinstance(hub.get("title_ja"), str) and hub["title_ja"].strip() else "")
                )
                title_ja = str(hub.get(title_field) or "").strip() if title_field else ""
                if title_en and title_ja:
                    items.append(
                        _make_item(
                            "meta:title",
                            title_en,
                            title_ja,
                            math_map,
                            kind="meta",
                            stem="page_map",
                            index=0,
                            meta_field=title_field,
                        )
                    )
        except (OSError, ValueError):
            pass

    for en_path in sorted((paper_dir / "sections").glob("*.txt")):
        stem = en_path.stem
        if is_reference_stem(stem, set()):
            continue
        ja_path = paper_dir / "ja/parts" / f"{stem}.ja.txt"
        if not ja_path.is_file():
            errors.append({"id": stem, "error": "missing translation file"})
            continue
        en_p = split_paras(en_path.read_text(encoding="utf-8-sig"))
        ja_p = split_paras(ja_path.read_text(encoding="utf-8-sig"))
        if len(en_p) != len(ja_p):
            errors.append({"id": stem, "error": f"paragraph count EN={len(en_p)} JA={len(ja_p)}"})
            continue
        stem_items: dict[int, dict] = {}
        for idx, (en, ja) in enumerate(zip(en_p, ja_p), 1):
            item_id = f"{stem}:{idx}"
            if placeholders(en) != placeholders(ja):
                errors.append({"id": item_id, "error": "placeholder mismatch"})
            hint = struct_paras.get(item_id)
            is_heading = (isinstance(hint, dict) and hint.get("kind") == "heading") or bool(
                HEADING_EN_RE.match(en.strip())
            )
            min_words = 1 if is_heading else 3
            if english_word_count(en) < min_words:
                skipped.append(item_id)
                continue
            item = _make_item(item_id, en, ja, math_map, kind="para", stem=stem, index=idx)
            items.append(item)
            stem_items[idx] = item

        # Attach compact expanded context and continuity risk_questions for display-math-spanning sentences.
        n_p = len(en_p)
        i = 0
        while i < n_p:
            if not _is_math_only_para(en_p[i]):
                i += 1
                continue
            j = i
            while j < n_p and _is_math_only_para(en_p[j]):
                j += 1
            prev_idx = i  # 1-based index of paragraph before math run (0-based i-1)
            next_idx = j + 1  # 1-based index of paragraph after math run (0-based j)
            if prev_idx >= 1 and next_idx <= n_p and _spans_display_math(en_p[i - 1], en_p[j]):
                math_chunk = " ".join(en_p[i:j])
                prev_item = stem_items.get(prev_idx)
                next_item = stem_items.get(next_idx)
                if prev_item is not None:
                    prev_item["context_after"] = expand_placeholders(
                        f"{math_chunk} {en_p[j]}", math_map, max_chars=240, from_end=False
                    )
                    if SPANNING_EQ_RISK_Q not in prev_item["risk_questions"]:
                        prev_item["risk_questions"].append(SPANNING_EQ_RISK_Q)
                if next_item is not None:
                    next_item["context_before"] = expand_placeholders(
                        f"{en_p[i - 1]} {math_chunk}", math_map, max_chars=240, from_end=True
                    )
                    if SPANNING_EQ_RISK_Q not in next_item["risk_questions"]:
                        next_item["risk_questions"].append(SPANNING_EQ_RISK_Q)
            i = j
    for en_path in list_table_tsvs(paper_dir / "rebuild/tables"):
        name = en_path.stem
        ja_path = paper_dir / "rebuild/tables-ja" / en_path.name
        if not ja_path.is_file():
            errors.append({"id": name, "error": "missing translated table"})
            continue
        en_rows, ja_rows = read_tsv(en_path), read_tsv(ja_path)
        if [len(r) for r in en_rows] != [len(r) for r in ja_rows]:
            errors.append({"id": name, "error": "table shape mismatch"})
            continue
        for idx, (er, jr) in enumerate(zip(en_rows, ja_rows), 1):
            item_id = f"{name}:r{idx}"
            if any(math_tokens(a) != math_tokens(b) for a, b in zip(er, jr)):
                errors.append({"id": item_id, "error": "table math/placeholder mismatch"})
            en, ja = " | ".join(er), " | ".join(jr)
            if not re.search(r"[A-Za-z]{2,}", ANY_PH_RE.sub(" ", strip_cell_math_spans(en))):
                if en.strip(" |"):
                    skipped.append(item_id)
                continue
            items.append(_make_item(item_id, en, ja, math_map, kind="table", stem=name, index=idx))
    return {"items": items, "skipped_non_prose": skipped, "mechanical_errors": errors}


# ---------------------------------------------------------------- canaries

def _mutate_iff(en: str, ja: str):
    if not re.search(r"\b(if|when)\b", en, re.I) or re.search(r"\biff\b|if and only\b", en, re.I):
        return None
    if re.search(r"\bequivalen|\bonly if\b|necessary and sufficient", en, re.I) or re.search(
            r"かつそのとき|ときに限[りる]|必要十分|同値", ja):
        return None
    m = re.search(r"(?<!この)(?<!その)(場合|とき)、", ja)
    if not m:
        return None
    new = "とき、かつそのときに限り、"
    return ja[:m.start()] + new + ja[m.end():], f"{m.group(0)} -> {new}"


def _mutate_polarity(en: str, ja: str):
    pairs = [("増加", "減少"), ("最小化", "最大化"), ("大きい", "小さい"), ("早着", "遅着"), ("不効用", "効用")]
    for a, b in pairs:
        for old, new in ((a, b), (b, a)):
            if old == "効用" and "不効用" in ja:
                continue
            if old in ja:
                return ja.replace(old, new, 1), f"{old} -> {new}"
    return None


def _mutate_instant(en: str, ja: str):
    rules = (
        (r"(出発|到着|出勤|希望|開始|終了)時刻", r"\1時間長", "時刻 -> 時間長"),
        (r"(所要|移動|旅行|待ち|遅延)時間", r"\1時刻", "時間 -> 時刻"),
        (r"時刻", "時間長", "時刻 -> 時間長"),
        (r"時間(?!帯|長)", "時刻", "時間 -> 時刻"),
    )
    for pat, repl, desc in rules:
        m = re.search(pat, ja)
        if m:
            mutated = ja[:m.start()] + m.expand(repl) + ja[m.end():]
            return mutated, f"{m.group(0)} -> {m.expand(repl)} ({desc})"
    return None


def _mutate_negation(en: str, ja: str):
    for old, new in (("である。", "ではない。"), ("となる。", "とはならない。"), ("できる。", "できない。"),
                     ("する。", "しない。"), ("される。", "されない。")):
        if old in ja:
            return ja.replace(old, new, 1), f"{old} -> {new}"
    # Swapping "A and B" only changes meaning when the order is paired with something else.
    if re.search(r"\brespectively\b", en, re.I):
        m = re.search(r"([一-龠ァ-ヴー]{2,})(と|および)([一-龠ァ-ヴー]{2,})", ja)
        if m and m.group(1) != m.group(3):
            new = m.group(3) + m.group(2) + m.group(1)
            return ja[:m.start()] + new + ja[m.end():], f"{m.group(0)} -> {new}"
    return None


MUTATORS = dict(zip(CANARY_TYPES, (_mutate_iff, _mutate_polarity, _mutate_instant, _mutate_negation)))


def inject_canaries(items: list[dict], seed: int = 42, count: int = 4) -> tuple[list[dict], list[dict]]:
    """Return (originals + mutated copies, manifest). Originals stay unmodified and are still audited."""
    rng = random.Random(seed)
    pool = [it for it in items if it.get("kind", "para") == "para"]
    rng.shuffle(pool)
    used: set[str] = set()
    canaries, manifest = [], []
    # Scarcest mutation first so a common one does not consume its only candidate.
    order = sorted(CANARY_TYPES[:count], key=lambda t: sum(bool(MUTATORS[t](i["en"], i["ja"])) for i in pool))
    for kind in order:
        for it in pool:
            if it["id"] in used:
                continue
            res = MUTATORS[kind](it["en"], it["ja"])
            if not res:
                continue
            used.add(it["id"])
            cid = f"{it['stem']}:{it['index'] + CANARY_OFFSET}"
            canaries.append({**it, "id": cid, "ja": res[0], "source_id": it["id"]})
            manifest.append({"id": cid, "source_id": it["id"], "mutation_type": kind, "planted_change": res[1]})
            break
    out = list(items)
    for c in canaries:
        out.insert(rng.randrange(len(out) + 1), c)
    return out, manifest


def score_canaries(manifest: list[dict], results: dict[str, dict]) -> dict:
    detail = []
    for m in manifest:
        r = results.get(m["id"]) or {}
        accepted = BLOCKING + (("minor",) if m["mutation_type"] == "instant_duration_flip" else ())
        hit = r.get("status") == "mismatch" and r.get("severity") in accepted
        detail.append({**m, "detected": hit, "severity": r.get("severity"), "issue": r.get("issue", "")})
    recall = sum(d["detected"] for d in detail) / len(detail) if detail else None
    return {"canary_recall": recall, "planted": len(detail), "detail": detail}


# ---------------------------------------------------------------- LLM adapters

PRICES_PER_MTOK: dict[str, tuple[float, float]] = {}  # claude CLI reports cost itself; others stay None
_SEV_RANK = {"none": 0, "minor": 1, "major": 2, "critical": 3}


def parse_results(text: str) -> dict[str, dict]:
    """Extract {id: result} from a model reply; invalid/contradictory entries are dropped so they get retried."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("results"), list):
            out: dict[str, dict] = {}
            for r in obj["results"]:
                if not isinstance(r, dict) or r.get("status") not in ("ok", "mismatch"):
                    continue
                sev = r.get("severity") or ("none" if r["status"] == "ok" else None)
                if sev not in ("none", "minor") + BLOCKING:
                    continue
                if r["status"] == "mismatch" and sev == "none":
                    continue
                if r["status"] == "ok" and sev in BLOCKING:
                    continue
                patches = [p for p in (r.get("patches") or []) if isinstance(p, dict)
                           and isinstance(p.get("old"), str) and isinstance(p.get("new"), str)]
                rid = str(r.get("id"))
                cand = {"id": rid, "status": r["status"], "severity": sev,
                        "issue": str(r.get("issue") or ""), "patches": patches}
                prev = out.get(rid)
                if prev is not None:
                    prev_score = (prev["status"] == "mismatch", _SEV_RANK[prev["severity"]])
                    cand_score = (cand["status"] == "mismatch", _SEV_RANK[cand["severity"]])
                    if cand_score < prev_score:
                        continue
                out[rid] = cand
            return out
    return {}


# ---------------------------------------------------------------- primary audit

def make_shards(items: list[dict], shards: int) -> list[list[dict]]:
    """Word-balanced shards; a canary copy never shares a shard with its original when shards > 1."""
    n = max(1, min(shards, len(items)))
    buckets: list[list[dict]] = [[] for _ in range(n)]
    loads = [0] * n
    where: dict[str, int] = {}
    order = {it["id"]: i for i, it in enumerate(items)}
    for it in sorted(items, key=lambda x: (bool(x.get("source_id")), -english_word_count(x["en"]))):
        banned = where.get(it.get("source_id"))
        k = min((i for i in range(n) if i != banned or n == 1), key=lambda i: loads[i])
        buckets[k].append(it)
        loads[k] += max(1, english_word_count(it["en"]))
        where[it["id"]] = k
    return [sorted(b, key=lambda x: order[x["id"]]) for b in buckets if b]


def _payload(items: list[dict], glossary: list[tuple[str, str]]) -> str:
    keys = ("id", "en", "ja", "math_legend", "risk_questions", "context_before", "context_after",
            "context_en", "context_ja", "verifier_issue")
    head = ""
    if glossary:
        head = "Glossary (en => ja):\n" + "\n".join(f"{e} => {j}" for e, j in glossary) + "\n\n"
    body = [{k: it[k] for k in keys if it.get(k)} for it in items]
    return head + "Items:\n" + json.dumps(body, ensure_ascii=False, indent=1)


def _audit_batch(batch, system, glossary, llm) -> tuple[dict, dict]:
    results: dict[str, dict] = {}
    calls, errors = [], []
    pending = list(batch)
    for _attempt in range(2):  # one retry, only for missing ids
        alias_to_real = {f"u{idx:03d}": it["id"] for idx, it in enumerate(pending, 1)}
        aliased_items = [{**it, "id": f"u{idx:03d}"} for idx, it in enumerate(pending, 1)]
        try:
            resp = llm(system, _payload(aliased_items, glossary))
            calls.append({k: v for k, v in resp.items() if k != "text"})
            parsed = parse_results(resp["text"])
            for alias_id, val in parsed.items():
                real_id = alias_to_real.get(alias_id)
                if real_id:
                    results[real_id] = {**val, "id": real_id}
        except Exception as exc:  # a failed shard must surface in the report, not abort the others
            errors.append(f"{type(exc).__name__}: {exc}"[:800])
        pending = [it for it in pending if it["id"] not in results]
        if not pending:
            break
    stats = {"items": len(batch), "calls": calls, "errors": errors, "missing": [it["id"] for it in pending],
             "seconds": round(sum(c.get("seconds") or 0 for c in calls), 2)}
    return results, stats


def _run_shard_groups(groups: list[list[dict]], llm, glossary: list | None = None, max_workers: int = 4) -> dict:
    results, stats = {}, []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as ex:
        for res, st in ex.map(lambda b: _audit_batch(b, PRIMARY_PROMPT, glossary or [], llm), groups):
            results.update(res)
            stats.append(st)
    return {"results": results, "shards": stats, "missing": [i for s in stats for i in s["missing"]]}


def run_primary_audit(items: list[dict], llm, shards: int = 4, glossary: list | None = None) -> dict:
    """`llm(system, user) -> {"text", ...}`. Returns {"results", "shards", "missing"}."""
    groups = make_shards(items, shards) if items else []
    return _run_shard_groups(groups, llm, glossary=glossary, max_workers=shards)


# ---------------------------------------------------------------- patching

def _check_patch(text_units: list[str], patch: dict) -> tuple[int | None, str]:
    old, new = patch.get("old", ""), patch.get("new", "")
    if not old or old == new:
        return None, "empty or no-op patch"
    # Overlapping occurrences also count as ambiguous.
    hits = [i for i, t in enumerate(text_units) for _ in re.finditer(f"(?={re.escape(old)})", t)]
    if len(hits) != 1:
        return None, f"`old` occurs {len(hits)} times (needs exactly 1)"
    if math_tokens(old) != math_tokens(new):
        return None, "placeholder/math tokens differ between old and new"
    before = text_units[hits[0]]
    after = before.replace(old, new, 1)
    # Catches edits that cut into a token which `old` only partly covers.
    if math_tokens(before) != math_tokens(after):
        return None, "patch would damage a placeholder/math token"
    if any(c in new for c in "⟦⟧$") or any(c in old for c in "⟦⟧$"):
        if (after.count("⟦"), after.count("⟧"), after.count("$")) != (
                before.count("⟦"), before.count("⟧"), before.count("$")):
            return None, "patch changes placeholder/math delimiters"
    if "\t" in new or "\n" in new:
        return None, "patch introduces a tab or line break"
    return hits[0], ""


def _update_meta(path: Path, source: Path) -> None:
    update_translation_meta(
        path, source, reason="audit_paper auto-patch", create_if_missing=True, refresh_source_hash=False
    )


def apply_patches(paper_dir: Path, items: list[dict], results: dict[str, dict], canary_ids: set[str] = frozenset(),
                  apply_minor: bool = False, dry_run: bool = False) -> dict:
    """Apply safe patches. `items[*]["ja"]` is updated in memory (also on dry runs)."""
    paper_dir = Path(paper_dir)
    severities = BLOCKING + (("minor",) if apply_minor else ())
    applied, rejected, changed = [], [], []
    by_file: dict[tuple[str, str], list[tuple[dict, dict]]] = {}
    for it in items:
        r = results.get(it["id"])
        if it["id"] in canary_ids or it.get("source_id") or not r:
            continue
        if r["status"] == "mismatch" and r["severity"] in severities and r["patches"]:
            by_file.setdefault((it["kind"], it["stem"]), []).append((it, r))
    for (kind, stem), group in by_file.items():
        if kind == "meta":
            path = paper_dir / "meta/page_map.json"
            pm_data = json.loads(path.read_text(encoding="utf-8-sig"))
            hub = pm_data.get("hub") if isinstance(pm_data, dict) else None
            if not isinstance(hub, dict):
                continue
            dirty = False
            for it, r in group:
                field = it.get("meta_field") or (
                    "title" if isinstance(hub.get("title"), str) and hub["title"].strip() else "title_ja"
                )
                units = [str(hub.get(field) or "")]
                item_changed = False
                for patch in r["patches"]:
                    pos, why = _check_patch(units, patch)
                    record = {"id": it["id"], "severity": r["severity"], "old": patch["old"], "new": patch["new"]}
                    if pos is None:
                        rejected.append({**record, "reason": why})
                        continue
                    units[pos] = units[pos].replace(patch["old"], patch["new"], 1)
                    applied.append(record)
                    item_changed = True
                if not item_changed:
                    continue
                dirty = True
                changed.append(it["id"])
                hub[field] = units[0]
                it["ja"] = units[0].strip()
            if dirty and not dry_run:
                atomic_write_text(path, json.dumps(pm_data, ensure_ascii=False, indent=2) + "\n")
            continue
        if kind == "para":
            path = paper_dir / "ja/parts" / f"{stem}.ja.txt"
            source = paper_dir / "sections" / f"{stem}.txt"
            pieces = re.split(r"(\n\s*\n)", path.read_text(encoding="utf-8-sig"))
            slots = [i for i in range(0, len(pieces), 2) if pieces[i].strip()]
        else:
            path = paper_dir / "rebuild/tables-ja" / f"{stem}.tsv"
            source = paper_dir / "rebuild/tables" / f"{stem}.tsv"
            rows = read_tsv(path)
        dirty = False
        for it, r in group:
            units = [pieces[slots[it["index"] - 1]]] if kind == "para" else list(rows[it["index"] - 1])
            item_changed = False
            for patch in r["patches"]:
                pos, why = _check_patch(units, patch)
                record = {"id": it["id"], "severity": r["severity"], "old": patch["old"], "new": patch["new"]}
                if pos is None:
                    rejected.append({**record, "reason": why})
                    continue
                units[pos] = units[pos].replace(patch["old"], patch["new"], 1)
                applied.append(record)
                item_changed = True
            if not item_changed:
                continue
            dirty = True
            changed.append(it["id"])
            if kind == "para":
                pieces[slots[it["index"] - 1]] = units[0]
                it["ja"] = units[0].strip()
            else:
                rows[it["index"] - 1] = units
                it["ja"] = " | ".join(units)
        if dirty and not dry_run:
            if kind == "para":
                atomic_write_text(path, "".join(pieces))
            else:
                buf = io.StringIO()
                csv.writer(buf, delimiter="\t", lineterminator="\n").writerows(rows)
                atomic_write_text(path, buf.getvalue())
            _update_meta(path, source)
    return {"applied": applied, "rejected_patches": rejected, "changed_ids": changed}


# ---------------------------------------------------------------- cross verification

def _with_context(it: dict, by_id: dict[str, dict]) -> dict:
    """Copy of an item with neighbouring sentences, stepping across skipped display-math paragraphs."""
    entry = dict(it)
    if it["kind"] == "para":
        near: list[dict | None] = []
        for direction in (-1, 1):
            found = None
            for step in range(1, 6):
                cand = by_id.get(f"{it['stem']}:{it['index'] + direction * step}")
                if cand is not None:
                    found = cand
                    break
            near.append(found)
        last = {0: -1, 1: 0}
        for key, src in (("context_en", "en"), ("context_ja", "ja")):
            parts = []
            for side, nb in enumerate(near):
                if nb:
                    sents = [s for s in re.split(r"(?<=。)|(?<=[.!?])\s+", nb[src]) if s.strip()]
                    if sents:
                        parts.append(sents[last[side]])
            if parts:
                entry[key] = " … ".join(parts)
    return entry


def _reserve_canary_donors(items: list[dict], excluded_ids: set[str], seed: int = 42, count: int = 3) -> set[str]:
    """Pre-reserve mutatable non-excluded paragraphs so `inject_verifier_canaries` always gets 3 clean donors."""
    rng = random.Random(seed + 101)
    pool = [it for it in items if it.get("kind", "para") == "para" and it["id"] not in excluded_ids]
    rng.shuffle(pool)
    reserved: set[str] = set()
    order = sorted(
        VERIFIER_CANARY_TYPES[:count],
        key=lambda t: sum(bool(MUTATORS[t](i["en"], i["ja"])) for i in pool),
    )
    for kind in order:
        for it in pool:
            if it["id"] in reserved:
                continue
            if MUTATORS[kind](it["en"], it["ja"]):
                reserved.add(it["id"])
                break
    if not reserved:
        for it in pool:
            if MUTATORS["instant_duration_flip"](it["en"], it["ja"]):
                reserved.add(it["id"])
                break
    return reserved


def select_verification_items(items, results, changed_ids, seed: int = 42,
                              priority_ids: list[str] | None = None) -> list[dict]:
    changed = set(changed_ids)
    # Only reserve canary donors against `priority_ids` (manual adopt) so manual-all papers never starve
    # `emit_verification_pack` of non-overlapping canary donors, while leaving normal `long_ok` sampling untouched.
    reserved_donors = _reserve_canary_donors(items, changed, seed=seed) if priority_ids else set()
    prio = [pid for pid in (priority_ids or []) if pid not in changed and pid not in reserved_donors]
    prio_set = set(prio)
    by_id = {it["id"]: it for it in items}
    selected = [_with_context(it, by_id) for it in items if it["id"] in changed or it["id"] in prio_set]
    long_ok = [it for it in items if it["id"] not in changed and it["id"] not in prio_set
               and it["id"] not in reserved_donors
               and results.get(it["id"], {}).get("status") == "ok"
               and english_word_count(it["en"]) >= 30]
    if not selected and not long_ok and reserved_donors:
        # Very short manual paper (<4 paras): release one donor so `selected` is non-empty.
        long_ok = [it for it in items if it["id"] not in changed
                   and results.get(it["id"], {}).get("status") == "ok"
                   and english_word_count(it["en"]) >= 30] or [it for it in items if it["id"] in reserved_donors][:1]
    n = min(len(long_ok), max(3, min(10, math.ceil(len(long_ok) * 0.10))))
    sampled = [_with_context(it, by_id) for it in random.Random(seed).sample(long_ok, n)]
    return selected + sampled


def inject_verifier_canaries(
    items: list[dict],
    selected_ids: set[str],
    by_id: dict[str, dict],
    seed: int = 42,
    count: int = 3,
) -> tuple[list[dict], list[dict]]:
    """Build blind verifier canaries from post-patch paragraphs, preferring items outside `selected_ids`."""
    rng = random.Random(seed + 101)
    paras = [it for it in items if it.get("kind", "para") == "para"]
    outside = [it for it in paras if it["id"] not in selected_ids]
    inside = [it for it in paras if it["id"] in selected_ids]
    rng.shuffle(outside)
    rng.shuffle(inside)
    pool = outside + inside
    used: set[str] = set()
    canaries, manifest = [], []
    order = sorted(
        VERIFIER_CANARY_TYPES[:count],
        key=lambda t: sum(bool(MUTATORS[t](i["en"], i["ja"])) for i in pool),
    )
    for kind in order:
        for it in pool:
            if it["id"] in used:
                continue
            res = MUTATORS[kind](it["en"], it["ja"])
            if not res:
                continue
            used.add(it["id"])
            ctx_it = _with_context(it, by_id)
            cid = f"{it['stem']}:{it['index'] + VERIFIER_CANARY_OFFSET}"
            canaries.append({**ctx_it, "id": cid, "ja": res[0], "source_id": it["id"]})
            manifest.append({"id": cid, "source_id": it["id"], "mutation_type": kind, "planted_change": res[1]})
            break
    if not canaries:
        for it in pool:
            res = MUTATORS["instant_duration_flip"](it["en"], it["ja"])
            if res:
                ctx_it = _with_context(it, by_id)
                cid = f"{it['stem']}:{it['index'] + VERIFIER_CANARY_OFFSET}"
                canaries.append({**ctx_it, "id": cid, "ja": res[0], "source_id": it["id"]})
                manifest.append({
                    "id": cid,
                    "source_id": it["id"],
                    "mutation_type": "instant_duration_flip",
                    "planted_change": res[1],
                })
                break
    return canaries, manifest


def _verify_groups(groups: list[list[dict]], llm, glossary: list) -> tuple[dict[str, dict], list[dict]]:
    if not groups:
        return {}, []
    with ThreadPoolExecutor(max_workers=min(2, len(groups))) as ex:
        outputs = list(ex.map(lambda b: _audit_batch(b, VERIFY_PROMPT, glossary, llm), groups))
    results: dict[str, dict] = {}
    for res, _ in outputs:
        results.update(res)
    return results, [st for _, st in outputs]


def _verify_batch(selected: list[dict], llm, glossary: list) -> tuple[dict, dict]:
    """Verify in two parallel shards once there are 6+ items (or when a canary shares source_id)."""
    present_ids = {it["id"] for it in selected}
    has_source_overlap = len(selected) >= 2 and any(it.get("source_id") in present_ids for it in selected)
    groups = make_shards(selected, 2) if (len(selected) >= 6 or has_source_overlap) else [selected]
    results, stats = _verify_groups(groups, llm, glossary)
    return results, {
        "calls": [c for st in stats for c in st["calls"]],
        "errors": [e for st in stats for e in st["errors"]],
        "missing": [i for st in stats for i in st["missing"]],
        "seconds": max((st["seconds"] for st in stats), default=0.0),  # shards run concurrently
        "shard_seconds": [st["seconds"] for st in stats],
        "_groups": groups,
        "_stats": stats,
    }


def _blocking(res: dict[str, dict]) -> list[dict]:
    return [{"id": k, "severity": v["severity"], "issue": v["issue"]} for k, v in res.items()
            if v["status"] == "mismatch" and v["severity"] in BLOCKING]


def _merge_canary_retry(results: dict, retried: dict, group: list[dict], canary_ids: set[str],
                        stats: list[dict], idx: int, new_st: dict) -> None:
    """Replace a group that missed a canary with its second reading, in place."""
    for item_id in {it["id"] for it in group}:
        prev, new = results.get(item_id), retried.get(item_id)
        # Keep a real item's blocking finding from pass 1 if pass 2 missed it.
        if (item_id not in canary_ids and prev and prev.get("status") == "mismatch"
                and prev.get("severity") in BLOCKING and (not new or new.get("status") == "ok")):
            continue
        results.pop(item_id, None)
        if new is not None:
            results[item_id] = new
    prev_st = stats[idx]
    stats[idx] = {"items": new_st["items"], "calls": prev_st["calls"] + new_st["calls"],
                  "errors": prev_st["errors"] + new_st["errors"], "missing": new_st["missing"],
                  "seconds": round(prev_st["seconds"] + new_st["seconds"], 2), "canary_retried": True}


def run_cross_verification(items, results, changed_ids, llm, glossary: list | None = None, seed: int = 42,
                           priority_ids: list[str] | None = None) -> dict:
    selected = select_verification_items(items, results, changed_ids, seed, priority_ids=priority_ids)
    if not selected:
        empty_canary = {"canary_recall": None, "planted": 0, "detail": []}
        return {"ran": False, "reason": "nothing to verify", "checked_ids": [], "residual_blocking": [],
                "missing": [], "calls": [], "canary": empty_canary, "canary_recall": None}
    glossary_list = glossary or []
    by_id = {it["id"]: it for it in items}
    v_canaries, v_manifest = inject_verifier_canaries(items, {it["id"] for it in selected}, by_id, seed=seed)
    v_canary_ids = {m["id"] for m in v_manifest}
    rng = random.Random(seed + 103)
    batch = list(selected)
    for c in v_canaries:
        batch.insert(rng.randrange(len(batch) + 1), c)

    raw_res, batch_info = _verify_batch(batch, llm, glossary_list)
    groups = batch_info.pop("_groups")
    group_stats = batch_info.pop("_stats")
    v_canary = score_canaries(v_manifest, raw_res)
    if v_canary["canary_recall"] is not None and v_canary["canary_recall"] < 1.0:
        missed_cids = {d["id"] for d in v_canary["detail"] if not d["detected"]}
        retry_indices = [idx for idx, grp in enumerate(groups) if any(it["id"] in missed_cids for it in grp)]
        if retry_indices:
            retried_res, retried_stats = _verify_groups([groups[idx] for idx in retry_indices], llm, glossary_list)
            for pos, idx in enumerate(retry_indices):
                _merge_canary_retry(raw_res, retried_res, groups[idx], v_canary_ids, group_stats, idx, retried_stats[pos])
            v_canary = score_canaries(v_manifest, raw_res)

    real_res = {k: v for k, v in raw_res.items() if k not in v_canary_ids}
    stats = {
        "calls": [c for st in group_stats for c in st["calls"]],
        "errors": [e for st in group_stats for e in st["errors"]],
        "missing": [i for st in group_stats for i in st["missing"] if i not in v_canary_ids],
        "seconds": max((st["seconds"] for st in group_stats), default=0.0),
        "shard_seconds": [st["seconds"] for st in group_stats],
    }
    return {
        "ran": True,
        "checked_ids": [it["id"] for it in selected],
        "residual_blocking": _blocking(real_res),
        "canary": v_canary,
        "canary_recall": v_canary["canary_recall"],
        **stats,
    }


# ---------------------------------------------------------------- local repair

def run_repair_round(paper_dir: Path, items: list[dict], residual: list[dict], llm, verifier,
                     glossary: list | None = None, dry_run: bool = False) -> dict:
    """Re-patch only the residual items with the primary model, then re-verify only what changed."""
    glossary = glossary or []
    by_id = {it["id"]: it for it in items}
    targets = [{**_with_context(by_id[r["id"]], by_id), "verifier_issue": r["issue"]}
               for r in residual if r["id"] in by_id]
    fixes, repair_stats = _audit_batch(targets, REPAIR_PROMPT, glossary, llm)
    severity = {r["id"]: r["severity"] for r in residual}
    forced = {k: {**v, "status": "mismatch", "severity": severity[k]} for k, v in fixes.items() if v["patches"]}
    patched = apply_patches(paper_dir, items, forced, dry_run=dry_run)

    changed = set(patched["changed_ids"])
    rechecked, check = {}, {"calls": [], "errors": [], "missing": [], "seconds": 0.0}
    if changed:
        rechecked, check = _verify_batch([_with_context(it, by_id) for it in items if it["id"] in changed],
                                         verifier, glossary)
        check.pop("_groups", None)
        check.pop("_stats", None)
    # An item stays residual unless it was changed AND the verifier answered for it without a blocking error.
    still = [r for r in residual if r["id"] not in changed or r["id"] not in rechecked]
    still += _blocking(rechecked)
    cleared = sorted({r["id"] for r in residual} - {r["id"] for r in still})
    return {"targets": [r["id"] for r in residual], "applied": patched["applied"],
            "rejected_patches": patched["rejected_patches"], "changed_ids": patched["changed_ids"],
            "cleared_ids": cleared, "residual_blocking": still,
            "errors": repair_stats["errors"] + check["errors"], "calls": repair_stats["calls"] + check["calls"],
            "seconds": round(repair_stats["seconds"] + check["seconds"], 2)}


# ---------------------------------------------------------------- orchestration

def _reviewer_token_is_lightweight(reviewer_entry: str) -> bool:
    part = reviewer_entry.strip()
    if ":" not in part:
        return False
    return is_lightweight_model(part.split(":", 1)[1].strip())


def _cross_vendor_qualified(
    reviewers: list[str],
    *,
    llm: str | None = None,
    model: str | None = None,
    verifier_llm: str | None = None,
    verifier_model: str | None = None,
    require_resolved_models: bool = False,
    observed_lightweight: bool = False,
) -> tuple[bool, bool, bool]:
    """(qualified, lightweight_used, models_known): whether these reviewers may grant `high` trust."""
    primary_vendor = vendor_of(llm or "", model)
    verifier_vendor = ("none" if verifier_llm in ("none", "", None)
                       else (primary_vendor if verifier_llm == "same" else vendor_of(verifier_llm, verifier_model)))
    lightweight_used = (
        observed_lightweight
        or is_lightweight_model(model)
        or is_lightweight_model(verifier_model)
        or any(_reviewer_token_is_lightweight(r) for r in reviewers)
    )
    models_known = (not require_resolved_models) or (
        bool(model and model != "default") and bool(verifier_model and verifier_model != "default")
    )
    qualified = (
        bool(llm)
        and verifier_vendor != "none"
        and verifier_vendor != primary_vendor
        and not lightweight_used
        and models_known
    )
    return qualified, lightweight_used, models_known


def write_stamp(
    paper_dir: Path,
    cross_ok: bool,
    reviewers: list[str],
    *,
    llm: str | None = None,
    model: str | None = None,
    verifier_llm: str | None = None,
    verifier_model: str | None = None,
    require_resolved_models: bool = False,
    observed_lightweight: bool = False,
    external_verifier: bool = False,
    external_primary: bool = False,
) -> dict:
    """`high` only when a non-lightweight verifier from another vendor passed; anything else is stamped `ai_checked`."""
    qualified, lightweight_used, models_known = _cross_vendor_qualified(
        reviewers, llm=llm, model=model, verifier_llm=verifier_llm, verifier_model=verifier_model,
        require_resolved_models=require_resolved_models, observed_lightweight=observed_lightweight,
    )
    high = cross_ok and qualified
    trust_level = "high" if high else "ai_checked"
    doc = load_paper_document(paper_dir)
    hashes = auditable_hashes(doc.input_hashes)
    # paper_ir promotes any matching `hashes` to reader_trust=high and ignores trust_level,
    # so a single-vendor stamp is stored under a key it does not read.
    key = "hashes" if trust_level == "high" else "ai_checked_hashes"
    payload = {
        "version": 2,
        "gate_version": STAMP_GATE_VERSION,
        "reviewer": " + ".join(reviewers),
        "date": str(date.today()),
        "note": "audit_paper",
        "trust_level": trust_level,
    }
    if model and model != "default":
        payload["primary_model"] = model
    if verifier_model and verifier_model != "default":
        payload["verifier_model"] = verifier_model
    if external_primary:
        payload["external_primary"] = True
    if external_verifier:
        payload["external_verifier"] = True
    payload[key] = hashes
    path = paper_dir / "meta/audit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if trust_level != "high" and path.is_file():
        # Never demote a still-valid full stamp to a single-vendor one (unless the old stamp used a lightweight model).
        prev = json.loads(path.read_text(encoding="utf-8-sig"))
        if prev.get("hashes") == hashes and not audit_stamp_uses_lightweight(prev):
            return {"file": str(path), "trust_level": "high", "stamped_files": 0, "kept_existing": True}
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    out = {"file": str(path), "trust_level": trust_level, "stamped_files": len(hashes)}
    if cross_ok and not high:
        if lightweight_used:
            out["downgraded_reason"] = "lightweight model excluded from high trust"
        elif not models_known:
            out["downgraded_reason"] = "concrete model id unknown"
    return out


def _glossary_pairs(paper_dir: Path, items: list[dict]) -> list[tuple[str, str]]:
    terms, _ = load_glossary_data(paper_dir / "rebuild/glossary.json")
    corpus = "\n".join(it["en"] for it in items)
    return [(t["en"], t["ja"]) for t in terms if t["ja"] and term_matches(t["en"], corpus)]


def _not_verified(reason: str = "no verifier") -> dict:
    return {"ran": False, "reason": reason, "residual_blocking": [], "missing": [], "calls": [],
            "canary": {"canary_recall": None, "planted": 0, "detail": []}, "canary_recall": None}


def _verifier_verdict(ver: dict) -> tuple[bool, bool]:
    """(canary_failed, cross_ok): the one rule for whether a verification pass counts."""
    if not ver["ran"]:
        return False, False
    planted, recall = (ver.get("canary") or {}).get("planted", 0), ver.get("canary_recall")
    canary_failed = planted > 0 and recall != 1.0
    return canary_failed, planted > 0 and not canary_failed and not ver["residual_blocking"] and not ver["missing"]


def _apply_primary_results(paper_dir: Path, collected: dict, all_results: dict[str, dict], canary: dict,
                           canary_ids: set[str], missing: list[str], *, apply_minor: bool, dry_run: bool) -> dict:
    """Patch the paper from primary results and list what stays open, whoever produced the results."""
    results = {k: v for k, v in all_results.items() if k not in canary_ids}
    # A failed canary run is untrustworthy: report its patches but never write them.
    write_blocked = dry_run or canary["canary_recall"] != 1.0
    patched = apply_patches(paper_dir, collected["items"], results, canary_ids, apply_minor, write_blocked)
    rejected_ids = {x["id"] for x in patched["rejected_patches"]}
    changed_ids = set(patched["changed_ids"])
    unresolved = [{"id": k, "severity": x["severity"], "issue": x["issue"]} for k, x in results.items()
                  if x["status"] == "mismatch" and x["severity"] in BLOCKING
                  and (k in rejected_ids or k not in changed_ids)]
    return {"results": results, "patched": patched, "write_blocked": write_blocked, "unresolved": unresolved,
            "missing": [i for i in missing if i not in canary_ids], "canary": canary}


def _primary_clean(collected: dict, outcome: dict) -> bool:
    return (not outcome["unresolved"] and not outcome["missing"] and not collected["mechanical_errors"]
            and outcome["canary"]["canary_recall"] == 1.0)


def _build_report(paper_dir: Path, collected: dict, outcome: dict, *, started: float, dry_run: bool, passed: bool,
                  carry_ids: list[str], shards: list[dict], calls: list[dict], verification: dict,
                  repairs: list[dict], **extra) -> dict:
    canary, patched, ran = outcome["canary"], outcome["patched"], verification["ran"]
    costs = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
    return {
        **extra,
        "carry_ids": carry_ids,
        "paper_dir": str(paper_dir), "date": str(date.today()), "dry_run": dry_run, "passed": passed,
        "patches_withheld": outcome["write_blocked"] and not dry_run,
        "metrics": {
            "total_seconds": round(time.monotonic() - started, 2),
            "shard_seconds": [x["seconds"] for x in shards],
            "total_items": len(collected["items"]), "skipped_non_prose": len(collected["skipped_non_prose"]),
            "detected_mismatches": sum(x["status"] == "mismatch" for x in outcome["results"].values()),
            "applied_patches": len(patched["applied"]), "rejected_patches": len(patched["rejected_patches"]),
            "canary_planted": canary["planted"], "canary_recall": canary["canary_recall"],
            "verifier_canary_planted": (verification.get("canary") or {}).get("planted", 0) if ran else None,
            "verifier_canary_recall": verification.get("canary_recall") if ran else None,
            "cross_residual_blocking": len(verification["residual_blocking"]) if ran else None,
            "input_tokens": sum(c.get("input_tokens") or 0 for c in calls),
            "output_tokens": sum(c.get("output_tokens") or 0 for c in calls),
            "tokens_estimated": any(c.get("tokens_estimated") for c in calls),
            "cost_usd": round(sum(costs), 4) if costs else None,
        },
        "skipped_non_prose": collected["skipped_non_prose"], "mechanical_errors": collected["mechanical_errors"],
        "canary": canary, "results": list(outcome["results"].values()), "applied": patched["applied"],
        "rejected_patches": patched["rejected_patches"], "unresolved": outcome["unresolved"],
        "missing_ids": outcome["missing"], "shards": shards, "verification": verification,
        "repair_rounds": repairs, "stamp": None,
    }


def _still_unverified(cleared: bool, *id_lists) -> list[str]:
    """`carry_ids`: edited paragraphs that no qualified verifier from another vendor has passed yet."""
    return [] if cleared else list(dict.fromkeys(i for ids in id_lists for i in ids or []))


def _save_report(paper_dir: Path, report: dict, *, write: bool = True) -> None:
    out = paper_dir / "_scratch/audit-pack/audit_report_v2.json"
    if write:
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    report["report_file"] = str(out)


def _stamp_if_mechanically_ok(paper_dir: Path, cross_ok: bool, reviewers: list[str], **identity) -> dict:
    from verify_v2 import verify_paper  # heavy imports (PDF, renderers) only when stamping
    try:
        mechanical = verify_paper(paper_dir, strict=True)
    except Exception as exc:
        mechanical = {"ok": False, "errors": [f"{type(exc).__name__}: {exc}"[:800]]}
    if not mechanical["ok"]:
        return {"skipped": "mechanical verify failed", "errors": mechanical["errors"]}
    return write_stamp(paper_dir, cross_ok, reviewers, **identity)


def audit_paper(paper_dir: Path, llm, verifier=None, *, shards: int = 4, seed: int = 42, apply_minor: bool = False,
                dry_run: bool = False, stamp: bool = False, reviewers: list[str] | None = None,
                max_repair_rounds: int = 1, identities: dict | None = None) -> dict:
    started = time.monotonic()
    paper_dir = Path(paper_dir).resolve()
    collected = collect_audit_items(paper_dir)
    items = collected["items"]
    item_ids = {it["id"] for it in items}
    # Paragraphs edited by an earlier audit that no other vendor has checked yet.
    carry_ids = [cid for cid in _prior_unverified_ids(paper_dir) if cid in item_ids]
    glossary = _glossary_pairs(paper_dir, items)

    batch, manifest = inject_canaries(items, seed=seed)
    groups = make_shards(batch, shards) if batch else []
    primary = _run_shard_groups(groups, llm, glossary=glossary, max_workers=shards)
    canary_ids = {m["id"] for m in manifest}
    canary = score_canaries(manifest, primary["results"])
    if canary["canary_recall"] is not None and canary["canary_recall"] < 1.0:
        missed_cids = {d["id"] for d in canary["detail"] if not d["detected"]}
        retry_indices = [idx for idx, grp in enumerate(groups) if any(it["id"] in missed_cids for it in grp)]
        if retry_indices:
            retried = _run_shard_groups([groups[idx] for idx in retry_indices], llm, glossary=glossary,
                                        max_workers=len(retry_indices))
            for pos, idx in enumerate(retry_indices):
                _merge_canary_retry(primary["results"], retried["results"], groups[idx], canary_ids,
                                    primary["shards"], idx, retried["shards"][pos])
            primary["missing"] = [i for s in primary["shards"] for i in s["missing"]]
            canary = score_canaries(manifest, primary["results"])
    outcome = _apply_primary_results(paper_dir, collected, primary["results"], canary, canary_ids,
                                     primary["missing"], apply_minor=apply_minor, dry_run=dry_run)
    results, patched, write_blocked = outcome["results"], outcome["patched"], outcome["write_blocked"]

    verification = _not_verified()
    if verifier is not None:
        verification = run_cross_verification(
            items, results, list(dict.fromkeys([*carry_ids, *patched["changed_ids"]])), verifier, glossary, seed,
            priority_ids=_manual_edited_ids(paper_dir, items),
        )

    verifier_canary_failed, _ = _verifier_verdict(verification)

    repairs: list[dict] = []
    while (verifier is not None and not verifier_canary_failed
           and verification["residual_blocking"] and len(repairs) < max_repair_rounds):
        rnd = run_repair_round(paper_dir, items, verification["residual_blocking"], llm, verifier, glossary, write_blocked)
        repairs.append({"round": len(repairs) + 1, **rnd})
        verification["residual_blocking"] = rnd["residual_blocking"]
        outcome["unresolved"] = [u for u in outcome["unresolved"] if u["id"] not in rnd["cleared_ids"]]
        if not rnd["changed_ids"]:
            break

    primary_calls = [c for s in primary["shards"] for c in s["calls"]]
    verifier_calls = list(verification["calls"])
    calls = primary_calls + verifier_calls + [c for r in repairs for c in r["calls"]]
    _, cross_ok = _verifier_verdict(verification)
    passed = (_primary_clean(collected, outcome) and not verifier_canary_failed
              and not verification["residual_blocking"]
              and not (verification["ran"] and verification["missing"]))
    stamp_id = dict(identities or {})
    obs_primary = next((c["resolved_model"] for c in primary_calls if c.get("resolved_model")), None)
    obs_verifier = next((c["resolved_model"] for c in verifier_calls if c.get("resolved_model")), None)
    any_call_lightweight = any(is_lightweight_model(c.get("resolved_model")) for c in calls)
    if is_lightweight_model(stamp_id.get("model")) or is_lightweight_model(stamp_id.get("verifier_model")):
        any_call_lightweight = True
    # Concrete runtime resolved_model always wins over a CLI alias (e.g. 'opus' -> 'claude-opus-5-6').
    if obs_primary:
        stamp_id["model"] = obs_primary
    if obs_verifier:
        stamp_id["verifier_model"] = obs_verifier
    stamp_id["observed_lightweight"] = any_call_lightweight
    eff_reviewers = list(reviewers or ["llm"])
    if stamp_id.get("llm") and stamp_id.get("model") and eff_reviewers:
        if eff_reviewers[0].startswith(f"{stamp_id['llm']}:"):
            eff_reviewers[0] = f"{stamp_id['llm']}:{stamp_id['model']}"
    if stamp_id.get("verifier_llm") and stamp_id.get("verifier_model") and len(eff_reviewers) >= 2:
        if eff_reviewers[1].startswith(f"{stamp_id['verifier_llm']}:"):
            eff_reviewers[1] = f"{stamp_id['verifier_llm']}:{stamp_id['verifier_model']}"
    qualified = _cross_vendor_qualified(eff_reviewers, **stamp_id)[0]
    # Same bar as `high`: a lightweight or unidentified verifier must not clear edited paragraphs.
    carried = _still_unverified(passed and cross_ok and qualified and not dry_run,
                                carry_ids, patched["changed_ids"], *(x["changed_ids"] for x in repairs))
    report = _build_report(paper_dir, collected, outcome, started=started, dry_run=dry_run, passed=passed,
                           carry_ids=carried, shards=primary["shards"], calls=calls, verification=verification,
                           repairs=repairs)
    if stamp and passed and not dry_run:
        report["stamp"] = _stamp_if_mechanically_ok(paper_dir, cross_ok, eff_reviewers, **stamp_id)
    _save_report(paper_dir, report)
    if not dry_run:
        # Older external packs are superseded; removed only now so their IDs survive a crash before the report exists.
        _discard_external_packs(paper_dir)
    return report


def _discard_external_packs(paper_dir: Path) -> None:
    pack_dir = Path(paper_dir) / "_scratch/audit-pack"
    stale = [pack_dir / n for n in ("verify_state.json", "verify_payload.txt", "primary_state.json")]
    for p in [*stale, *(pack_dir / "primary").glob("shard_*.txt")]:
        p.unlink(missing_ok=True)


def resolve_audit_plan(
    llm: str | None,
    model: str | None,
    verifier_llm: str | None,
    verifier_model: str | None,
    mode: str = "auto",
    *,
    settings: dict | None = None,
    found: dict | None = None,
) -> dict:
    """Pick cross / single / none and the concrete primary and verifier (backend, model).
    Uses the first configured candidate of each role; `found` reuses an earlier `detect_available_llms()`."""
    if mode not in ("auto", "cross", "single"):
        raise ValueError(f"audit mode must be auto, cross or single: {mode!r}")
    models_cfg = (settings or {}).get("models") or {}
    p_cfg = models_cfg.get("audit_primary") or {}
    v_cfg = models_cfg.get("audit_verifier") or {}
    found = detect_available_llms() if found is None else found

    if llm not in (None, "", "auto"):
        if not model and p_cfg.get("llm") in (None, llm):
            model = p_cfg.get("model")
    else:
        llm = p_cfg.get("llm") or pick_default_llm(found)
        if not model and p_cfg.get("llm") in (None, llm):
            model = p_cfg.get("model")

    primary_vendor = vendor_of(llm, model)
    cli_verifier_explicit = verifier_llm is not None

    if not cli_verifier_explicit and v_cfg.get("llm"):
        cfg_v_llm = v_cfg["llm"]
        cfg_v_model = verifier_model or v_cfg.get("model")
        cfg_same_vendor = vendor_of(cfg_v_llm, cfg_v_model) == primary_vendor
        if mode == "single":
            if cfg_same_vendor:
                verifier_llm, verifier_model = cfg_v_llm, cfg_v_model
        elif mode == "cross":
            if cfg_same_vendor:
                raise ValueError(
                    "settings models.audit_verifier is from the same vendor as audit_primary, "
                    "which contradicts mode='cross'"
                )
            verifier_llm, verifier_model = cfg_v_llm, cfg_v_model
        else:  # mode == "auto": honor configured verifier (cross if different vendor, single if same vendor)
            verifier_llm, verifier_model = cfg_v_llm, cfg_v_model
    elif verifier_llm not in (None, "none", "same") and not verifier_model and v_cfg.get("llm") == verifier_llm:
        verifier_model = v_cfg.get("model")

    if verifier_llm == "same":
        if mode == "cross":
            raise ValueError("--verifier-llm same contradicts --mode cross")
        resolved = "single"
    elif verifier_llm not in (None, "none"):
        same = vendor_of(verifier_llm, verifier_model) == primary_vendor
        if not cli_verifier_explicit and mode == "auto":
            resolved = "single" if same else "cross"
        else:
            if same and mode != "single":
                raise ValueError("--verifier-llm must be from a different vendor than --llm")
            if not same and mode == "single":
                raise ValueError("--mode single cannot use another vendor's --verifier-llm")
            resolved = "single" if same else "cross"
    else:
        vendors = set(found["vendors"])
        logged_out = {u["cli"] for u in found.get("unauthenticated", [])}
        if ("agy" if llm == "gemini" else llm) in logged_out:  # chosen explicitly: try it, keep its vendor
            vendors.add(primary_vendor)
        resolved = mode if mode != "auto" else ("cross" if len(vendors) >= 2 else "single")
    if resolved == "single" and llm == "claude" and not model:
        model = SINGLE_CLAUDE_MODEL
    if verifier_llm == "none":
        return {"mode": "none", "llm": llm, "model": model, "verifier_llm": "none", "verifier_model": None}
    if resolved == "single":
        verifier_llm = llm if verifier_llm in (None, "same") else verifier_llm
        verifier_model = verifier_model or model
        if vendor_of(verifier_llm, verifier_model) != primary_vendor:
            raise ValueError("--mode single needs a verifier model from the same vendor")
    elif verifier_llm is None:
        order = ("gemini", "codex", "openai") if primary_vendor == "anthropic" else ("claude", "anthropic", "gemini", "codex", "openai")
        have = set(found["backends"]) | ({"gemini"} if "agy" in found["backends"] else set())
        others = [b for b in order if VENDORS[b] != primary_vendor]
        verifier_llm = next((b for b in others if b in have), others[0])
        if not verifier_model and v_cfg.get("llm") == verifier_llm:
            verifier_model = v_cfg.get("model")
    if resolved == "cross":
        if vendor_of(verifier_llm, verifier_model) == primary_vendor:
            raise ValueError("cross audit requires primary and verifier models from different vendors")
        if is_lightweight_model(model):
            raise ValueError(
                f"cross audit refuses lightweight primary model {model!r}; "
                "configure a standard/frontier model or pass --mode single"
            )
        if is_lightweight_model(verifier_model):
            raise ValueError(
                f"cross audit refuses lightweight verifier model {verifier_model!r}; "
                "configure a standard/frontier model or pass --mode single"
            )
    return {"mode": resolved, "llm": llm, "model": model, "verifier_llm": verifier_llm,
            "verifier_model": verifier_model}


def _verifier_options(primary: dict, verifiers: list[dict], cli_llm: str | None, cli_effort: str | None, mode: str,
                      found: dict) -> tuple[str | None, list[dict], ValueError | None]:
    """(mode, verifier candidates allowed beside this primary, why a candidate was refused)."""
    plans, refused = [], None
    for v in verifiers:
        # A configured verifier goes in as settings and a CLI one as an argument: resolve_audit_plan treats them differently.
        from_cli = cli_llm is not None
        try:
            plan = resolve_audit_plan(primary["llm"], primary["model"], v["llm"] if from_cli else None,
                                      v["model"] if from_cli or v["llm"] is None else None, mode,
                                      settings=None if from_cli else {"models": {"audit_verifier": v}}, found=found)
        except ValueError as exc:
            refused = refused or exc
            continue
        own = plan["verifier_llm"] == v["llm"]
        effort = v["effort"]
        if plan["mode"] == "single" and not own:  # the primary model verifies itself, with its own effort by default
            effort = (cli_effort if v["llm"] not in (None, "same") else effort) or primary["effort"]
        plans.append((own, plan, effort))
    # One cross-vendor candidate is enough for `cross`; a same-vendor one never weakens it to `single`.
    resolved = "cross" if any(plan["mode"] == "cross" for _, plan, _ in plans) else (plans[0][1]["mode"] if plans else None)
    plans = [x for x in plans if x[1]["mode"] == resolved]
    if resolved == "single":
        plans = [x for x in plans if x[0]] or plans[:1]
    options: list[dict] = []
    for _, plan, effort in plans:
        option = {"llm": plan["verifier_llm"], "model": plan["verifier_model"], "effort": effort,
                  "primary_model": plan["model"]}
        if option not in options:
            options.append(option)
    return resolved, options, refused


def resolve_audit_candidates(
    llm: str | None,
    model: str | None,
    verifier_llm: str | None,
    verifier_model: str | None,
    mode: str = "auto",
    *,
    effort: str | None = None,
    verifier_effort: str | None = None,
    emit_verify: bool = False,
    settings: dict | None = None,
) -> tuple[str, list[dict], list[str]]:
    """(mode, primaries in priority order, notes on refused primaries).

    Each primary is `{llm, model, effort, verifiers: [{llm, model, effort}]}`. The first usable primary fixes the
    mode, so a later candidate cannot turn a cross audit into a single one. For cross audits and `emit_verify`
    lightweight models are left out, and a primary only lists verifiers from other vendors."""
    found = detect_available_llms()
    primaries = [{**c, "llm": c["llm"] or pick_default_llm(found)}
                 for c in stage_attempts("audit_primary", llm, model, effort, settings=settings)]
    if verifier_llm in ("none", "same"):
        verifiers = [{"llm": verifier_llm, "model": verifier_model, "effort": verifier_effort}]
    else:
        verifiers = stage_attempts("audit_verifier", verifier_llm, verifier_model, verifier_effort, settings=settings)
    usable: list[dict] = []
    fixed_mode: str | None = None
    notes: list[str] = []
    refused: ValueError | None = None
    for primary in primaries:
        if emit_verify:
            resolved, options, why = "emit_verify", [], None
            if is_lightweight_model(primary["model"]):
                why = ValueError(f"--emit-verify refuses lightweight primary model {primary['model']!r}")
        else:
            resolved, options, why = _verifier_options(primary, verifiers, verifier_llm, verifier_effort,
                                                       fixed_mode if fixed_mode in ("cross", "single") else mode, found)
        if why is not None and not options:
            refused = refused or why
            notes.append(f"{describe_candidate(primary)}: {why}")
            continue
        fixed_mode = fixed_mode or resolved
        if options:
            primary = {**primary, "model": options[0].pop("primary_model")}
        usable.append({**primary, "verifiers": [{k: o[k] for k in ("llm", "model", "effort")} for o in options
                                                if o["llm"] != "none"]})
    if not usable:
        raise refused
    return fixed_mode, usable, notes


def _extract_pack_meta(text: str) -> tuple[str | None, int | None]:
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("results"), list):
            pid = obj.get("pack_id")
            pack_id = str(pid).strip() if isinstance(pid, str) and pid.strip() else None
            sh = obj.get("shard")
            shard_idx = int(sh) if isinstance(sh, int) and not isinstance(sh, bool) else None
            return pack_id, shard_idx
    return None, None


def _extract_pack_id(text: str) -> str | None:
    return _extract_pack_meta(text)[0]


def _prior_unverified_ids(paper_dir: Path) -> list[str]:
    """Collect IDs from any unfinished external verify/primary state or prior residual_blocking findings (R3)."""
    pack_dir = Path(paper_dir).resolve() / "_scratch/audit-pack"
    carry: list[str] = []
    for name, key in (("verify_state.json", "changed_ids"), ("primary_state.json", "carry_ids")):
        state_p = pack_dir / name
        if state_p.is_file():
            try:
                st = json.loads(state_p.read_text(encoding="utf-8-sig"))
                if isinstance(st, dict):
                    carry.extend(str(i) for i in (st.get(key) or []) if i)
            except (OSError, ValueError):
                pass
    rep_p = pack_dir / "audit_report_v2.json"
    if rep_p.is_file():
        try:
            rep = json.loads(rep_p.read_text(encoding="utf-8-sig"))
            if isinstance(rep, dict):
                ver = rep.get("verification") or {}
                # Writers empty `carry_ids` once a verifier from another vendor has passed those paragraphs.
                carry.extend(str(i) for i in (rep.get("carry_ids") or []) if i)
                if not rep.get("passed"):
                    for rb in ver.get("residual_blocking") or []:
                        if isinstance(rb, dict) and rb.get("id"):
                            carry.append(str(rb["id"]))
        except (OSError, ValueError):
            pass
    return list(dict.fromkeys(carry))


def _manual_edited_ids(paper_dir: Path, items: list[dict]) -> list[str]:
    """Paragraph IDs explicitly recorded by `adopt` (`edited_paragraphs`); ignores auto-patch `result=manual`."""
    item_ids = {it["id"] for it in items}
    found: list[str] = []
    for meta_p in sorted((Path(paper_dir) / "ja/parts").glob("*.ja.txt.meta.json")):
        stem = meta_p.name[: -len(".ja.txt.meta.json")]
        try:
            mdata = json.loads(meta_p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(mdata, dict) or mdata.get("result") != "manual":
            continue
        explicit = mdata.get("edited_paragraphs")
        if not isinstance(explicit, list):
            continue
        for idx in explicit:
            cid = f"{stem}:{idx}"
            if cid in item_ids and cid not in found:
                found.append(cid)
    return found


def _normalize_external_identity(
    llm: str | None,
    model: str | None,
    *,
    role: str,
    cfg: dict | None = None,
) -> tuple[str, str]:
    cfg = cfg or {}
    if llm in (None, "", "auto"):
        llm = cfg.get("llm")
    if isinstance(model, str):
        model = model.strip() or None
        if model and model.lower() in ("auto", "default", "unknown", "none"):
            model = None
    if not model and cfg.get("llm") in (None, llm):
        raw_cfg_m = cfg.get("model")
        model = str(raw_cfg_m).strip() if isinstance(raw_cfg_m, str) and raw_cfg_m.strip() else None
    if not llm or llm not in VENDORS:
        raise ValueError(
            f"external {role} requires --llm (e.g. claude, gemini, codex, openai, anthropic) "
            f"or settings.models.audit_{role}.llm"
        )
    if not model:
        raise ValueError(f"external {role} requires an explicit concrete model ID")
    if llm in ("claude", "gemini", "codex", "anthropic"):
        if vendor_of(llm, model) != VENDORS[llm]:
            raise ValueError(f"--model {model!r} does not match --llm {llm!r}")
    if is_lightweight_model(model):
        raise ValueError(f"external {role} refuses lightweight model {model!r}")
    return llm, model


def emit_primary_pack(
    paper_dir: Path,
    *,
    shards: int = 4,
    seed: int = 42,
    carry_ids: list[str] | None = None,
) -> dict:
    """Emit blind sharded primary-audit payloads (`primary/shard_XX.txt`) and state (`primary_state.json`)
    so an external delegated subagent (e.g. T3 Code `delegate_task`) can execute the primary audit pass."""
    paper_dir = Path(paper_dir).resolve()
    collected = collect_audit_items(paper_dir)
    if collected["mechanical_errors"]:
        raise RuntimeError(f"cannot emit primary pack with mechanical errors: {collected['mechanical_errors']}")
    items = collected["items"]
    if not items:
        raise RuntimeError("cannot emit primary pack: no auditable items found")
    glossary = _glossary_pairs(paper_dir, items)

    batch, manifest = inject_canaries(items, seed=seed)
    eff_shards = max(2, shards) if len(items) >= 2 else 1
    groups = make_shards(batch, eff_shards)
    if len(groups) == 1 and manifest:
        # On 1-item documents a canary cannot be separated from its source; drop overlapping canary only if impossible.
        src_ids = {it["id"] for it in items}
        if any(m.get("source_id") in src_ids for m in manifest):
            raise RuntimeError("cannot separate primary canaries from source items on a 1-item document")

    if carry_ids is None:
        carry_ids = _prior_unverified_ids(paper_dir)
    pack_id = secrets.token_hex(6)
    pack_dir = paper_dir / "_scratch/audit-pack"
    primary_dir = pack_dir / "primary"
    primary_dir.mkdir(parents=True, exist_ok=True)
    _discard_external_packs(paper_dir)

    shard_meta: list[dict] = []
    shard_files: list[str] = []
    for idx, grp in enumerate(groups, 1):
        rng = random.Random(f"{seed}:{pack_id}:primary:{idx}")
        shuffled = list(grp)
        rng.shuffle(shuffled)
        alias_to_real = {f"s{idx:02d}_u{j:03d}": it["id"] for j, it in enumerate(shuffled, 1)}
        aliased = [{k: v for k, v in it.items() if k != "source_id"} | {"id": f"s{idx:02d}_u{j:03d}"}
                   for j, it in enumerate(shuffled, 1)]
        shard_prompt = PRIMARY_PROMPT.replace(
            '{"results":[',
            f'{{"pack_id":"{pack_id}","shard":{idx},"results":[',
        )
        payload_path = primary_dir / f"shard_{idx:02d}.txt"
        atomic_write_text(payload_path, shard_prompt + "\n" + _payload(aliased, glossary))
        shard_files.append(str(payload_path))
        shard_meta.append({
            "index": idx,
            "payload": str(payload_path),
            "items": len(aliased),
            "alias_to_real": alias_to_real,
        })

    hashes = auditable_hashes(load_paper_document(paper_dir).input_hashes)
    state_path = pack_dir / "primary_state.json"
    state = {
        "version": 1,
        "pack_id": pack_id,
        "date": str(date.today()),
        "seed": seed,
        "carry_ids": list(dict.fromkeys(carry_ids)),
        "total_items": len(items),
        "skipped_non_prose": collected["skipped_non_prose"],
        "manifest": manifest,
        "shards": shard_meta,
        "hashes": hashes,
    }
    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return {
        "pack_id": pack_id,
        "primary_dir": str(primary_dir),
        "primary_state": str(state_path),
        "shards": shard_files,
        "total_items": len(items),
        "planted_canaries": len(manifest),
    }


def apply_primary_replies(
    paper_dir: Path,
    replies_path: Path,
    *,
    primary_llm: str | None,
    primary_model: str | None,
    apply_minor: bool = False,
    dry_run: bool = False,
    emit_verify: bool = False,
    settings: dict | None = None,
) -> tuple[dict, dict | None]:
    """Score external delegated primary-audit replies, apply safe patches, and optionally emit verify pack."""
    started = time.monotonic()
    paper_dir = Path(paper_dir).resolve()
    p_cfg = ((settings or {}).get("models") or {}).get("audit_primary") or {}
    eff_llm, eff_model = _normalize_external_identity(primary_llm, primary_model, role="primary", cfg=p_cfg)

    pack_dir = paper_dir / "_scratch/audit-pack"
    state_path = pack_dir / "primary_state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"primary_state.json not found in {pack_dir}; run 'audit --emit-primary' first")
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))

    current_hashes = auditable_hashes(load_paper_document(paper_dir).input_hashes)
    if state.get("hashes") != current_hashes:
        raise RuntimeError("paper files changed since --emit-primary; re-run 'audit --emit-primary'")

    replies_target = Path(replies_path).expanduser().resolve()
    shards_meta: list[dict] = state.get("shards") or []
    if not shards_meta:
        raise RuntimeError("primary_state.json has no shard metadata")

    expected_pack_id = state.get("pack_id")
    all_results: dict[str, dict] = {}
    shard_reports: list[dict] = []
    for sh in shards_meta:
        idx = int(sh["index"])
        if replies_target.is_dir():
            rfile = replies_target / f"reply_{idx:02d}.json"
        elif replies_target.is_file() and len(shards_meta) == 1:
            rfile = replies_target
        else:
            raise FileNotFoundError(
                f"expected a directory containing reply_01.json..reply_{len(shards_meta):02d}.json: {replies_target}"
            )
        if not rfile.is_file():
            raise FileNotFoundError(f"missing primary shard reply file: {rfile}")
        raw = rfile.read_text(encoding="utf-8-sig")
        r_pack_id, r_shard = _extract_pack_meta(raw)
        if expected_pack_id and r_pack_id != expected_pack_id:
            raise RuntimeError(
                f"reply {rfile.name} pack_id {r_pack_id!r} does not match primary_state.json ({expected_pack_id!r})"
            )
        if r_shard != idx:
            raise RuntimeError(f"reply {rfile.name} shard {r_shard!r} does not match expected shard {idx}")
        parsed = parse_results(raw)
        alias_to_real: dict[str, str] = sh.get("alias_to_real") or {}
        sh_missing: list[str] = []
        for alias, real_id in alias_to_real.items():
            if alias in parsed:
                all_results[real_id] = {**parsed[alias], "id": real_id}
            else:
                sh_missing.append(real_id)
        shard_reports.append({
            "index": idx,
            "items": len(alias_to_real),
            "calls": [],
            "errors": [],
            "missing": sh_missing,
            "seconds": 0.0,
            "external": True,
        })

    collected = collect_audit_items(paper_dir)
    manifest = state.get("manifest") or []
    canary_ids = {m["id"] for m in manifest}
    canary = score_canaries(manifest, all_results)
    outcome = _apply_primary_results(paper_dir, collected, all_results, canary, canary_ids,
                                     [i for x in shard_reports for i in x["missing"]],
                                     apply_minor=apply_minor, dry_run=dry_run)
    passed = _primary_clean(collected, outcome)
    report = _build_report(
        paper_dir, collected, outcome, started=started, dry_run=dry_run, passed=passed,
        carry_ids=_still_unverified(False, state.get("carry_ids"), outcome["patched"]["changed_ids"]),
        shards=shard_reports, calls=[],
        verification=_not_verified("external primary only"), repairs=[],
        external_primary=True, primary_llm=eff_llm, primary_model=eff_model,
    )
    _save_report(paper_dir, report, write=not dry_run)
    if not dry_run:
        # The report just written reveals the canaries, so the same pack must never be answered again.
        _discard_external_packs(paper_dir)
    pack_info = None
    if passed and not dry_run:
        if emit_verify:
            pack_info = emit_verification_pack(
                paper_dir,
                report,
                seed=int(state.get("seed", 42)),
                primary_llm=eff_llm,
                primary_model=eff_model,
                primary_lightweight=False,
                carry_ids=state.get("carry_ids") or [],
            )
    return report, pack_info


def emit_verification_pack(
    paper_dir: Path,
    report: dict,
    *,
    seed: int = 42,
    primary_llm: str,
    primary_model: str | None,
    primary_lightweight: bool = False,
    carry_ids: list[str] | None = None,
) -> dict:
    """Write a blind verification prompt (`verify_payload.txt`) and hash-bound state (`verify_state.json`)
    so an external delegated subagent (e.g. T3 Code `delegate_task`) can run cross-vendor verification."""
    paper_dir = Path(paper_dir).resolve()
    if not report.get("passed"):
        raise RuntimeError("cannot emit verify pack when primary audit did not pass")
    collected = collect_audit_items(paper_dir)
    if collected["mechanical_errors"]:
        raise RuntimeError(f"cannot emit verify pack with mechanical errors: {collected['mechanical_errors']}")
    items = collected["items"]
    item_ids = {it["id"] for it in items}
    glossary = _glossary_pairs(paper_dir, items)

    prev_results = {r["id"]: r for r in report.get("results", [])}
    changed_ids = list(dict.fromkeys(
        [a["id"] for a in report.get("applied", [])]
        + [cid for cid in (carry_ids or []) if cid in item_ids]
    ))
    manual_ids = _manual_edited_ids(paper_dir, items)
    selected = select_verification_items(items, prev_results, changed_ids, seed=seed, priority_ids=manual_ids)
    if not selected:
        raise RuntimeError("cannot emit verify pack: no auditable items selected for verification")

    by_id = {it["id"]: it for it in items}
    v_canaries, v_manifest = inject_verifier_canaries(items, {it["id"] for it in selected}, by_id, seed=seed)
    # Guarantee a single blind payload never contains both an original paragraph and its mutated canary copy (R6).
    canary_sources = {c.get("source_id") for c in v_canaries}
    changed_set = set(changed_ids)
    if any(it["id"] in canary_sources for it in selected):
        pruned_sel = [it for it in selected if it["id"] in changed_set or it["id"] not in canary_sources]
        if pruned_sel:
            selected = pruned_sel
    sel_ids_now = {it["id"] for it in selected}
    deferred_manual_ids = [mid for mid in manual_ids if mid not in sel_ids_now]
    if any(c.get("source_id") in sel_ids_now for c in v_canaries):
        non_overlapping = [c for c in v_canaries if c.get("source_id") not in sel_ids_now]
        keep_cids = {c["id"] for c in non_overlapping}
        v_canaries = non_overlapping
        v_manifest = [m for m in v_manifest if m["id"] in keep_cids]
    if not v_manifest:
        raise RuntimeError(
            "cannot emit single blind verify pack without overlapping source and canary paragraphs; "
            "run direct 'audit' on very short documents"
        )

    pack_id = secrets.token_hex(6)
    rng = random.Random(f"{seed}:{pack_id}")
    batch = list(selected) + list(v_canaries)
    rng.shuffle(batch)

    alias_to_real = {f"u{idx:03d}": it["id"] for idx, it in enumerate(batch, 1)}
    aliased = []
    for idx, it in enumerate(batch, 1):
        clean_it = {k: v for k, v in it.items() if k != "source_id"}
        clean_it["id"] = f"u{idx:03d}"
        aliased.append(clean_it)

    external_prompt = VERIFY_PROMPT.replace(
        '{"results":[',
        f'{{"pack_id":"{pack_id}","results":[',
    )
    payload_text = external_prompt + "\n" + _payload(aliased, glossary)
    hashes = auditable_hashes(load_paper_document(paper_dir).input_hashes)
    pack_dir = paper_dir / "_scratch/audit-pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    payload_path = pack_dir / "verify_payload.txt"
    state_path = pack_dir / "verify_state.json"
    metrics = report.get("metrics") or {}
    state = {
        "version": 1,
        "pack_id": pack_id,
        "date": str(date.today()),
        "primary_passed": bool(report.get("passed")),
        "primary_canary_recall": metrics.get("canary_recall"),
        "primary_unresolved": len(report.get("unresolved") or []),
        "primary_missing": len(report.get("missing_ids") or []),
        "primary_llm": primary_llm,
        "primary_model": primary_model,
        "primary_lightweight": primary_lightweight,
        "external_primary": bool(report.get("external_primary")),
        "selected_ids": [it["id"] for it in selected],
        "changed_ids": changed_ids,
        "deferred_manual_ids": deferred_manual_ids,
        "manifest": v_manifest,
        "alias_to_real": alias_to_real,
        "hashes": hashes,
    }
    atomic_write_text(payload_path, payload_text)
    atomic_write_text(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return {
        "pack_id": pack_id,
        "verify_payload": str(payload_path),
        "verify_state": str(state_path),
        "selected_items": len(selected),
        "planted_canaries": len(v_manifest),
        "total_items": len(aliased),
    }


def apply_verification_reply(
    paper_dir: Path,
    reply_file: Path,
    *,
    verifier_llm: str | None,
    verifier_model: str | None,
    mode: str = "auto",
    stamp: bool = False,
    dry_run: bool = False,
    settings: dict | None = None,
) -> dict:
    """Score an external delegated verifier's JSON reply against `verify_state.json` and optionally stamp."""
    if mode not in ("auto", "cross", "single"):
        raise ValueError(f"audit mode must be auto, cross or single: {mode!r}")
    paper_dir = Path(paper_dir).resolve()
    reply_path = Path(reply_file).expanduser().resolve()
    if not reply_path.is_file():
        raise FileNotFoundError(f"verification reply file not found: {reply_path}")
    pack_dir = paper_dir / "_scratch/audit-pack"
    state_path = pack_dir / "verify_state.json"
    payload_path = pack_dir / "verify_payload.txt"
    if not state_path.is_file():
        raise FileNotFoundError(f"verify_state.json not found in {pack_dir}; run 'audit --emit-verify' first")
    state = json.loads(state_path.read_text(encoding="utf-8-sig"))

    if (not state.get("primary_passed")
            or state.get("primary_canary_recall") != 1.0
            or state.get("primary_unresolved", 0) != 0
            or state.get("primary_missing", 0) != 0):
        raise RuntimeError("verify_state.json does not record a clean primary audit; re-run 'audit --emit-verify'")

    current_hashes = auditable_hashes(load_paper_document(paper_dir).input_hashes)
    if state.get("hashes") != current_hashes:
        raise RuntimeError("paper files changed since --emit-verify; re-run 'audit --emit-verify'")

    primary_llm = str(state.get("primary_llm") or "").strip()
    primary_model = (str(state["primary_model"]).strip() if state.get("primary_model") else None)
    primary_lightweight = bool(state.get("primary_lightweight")) or is_lightweight_model(primary_model)
    primary_vendor = vendor_of(primary_llm, primary_model)

    v_cfg = ((settings or {}).get("models") or {}).get("audit_verifier") or {}
    if verifier_llm in (None, ""):
        if mode == "single":
            verifier_llm = primary_llm
            verifier_model = verifier_model or (v_cfg.get("model") if v_cfg.get("llm") == primary_llm else primary_model)
        else:
            verifier_llm = v_cfg.get("llm")
            if not verifier_model and v_cfg.get("llm"):
                verifier_model = v_cfg.get("model")
    elif verifier_llm == "same":
        if mode == "cross":
            raise ValueError("--verifier-llm same contradicts --mode cross")
        verifier_llm = primary_llm
        verifier_model = verifier_model or primary_model
    elif not verifier_model and v_cfg.get("llm") == verifier_llm:
        verifier_model = v_cfg.get("model")

    if not verifier_llm or verifier_llm not in VENDORS:
        raise ValueError(
            "external verification requires --verifier-llm (e.g. gemini, claude, codex, openai, anthropic) "
            "or settings.models.audit_verifier.llm"
        )
    if isinstance(verifier_model, str):
        verifier_model = verifier_model.strip() or None
        if verifier_model and verifier_model.lower() in ("auto", "default", "unknown", "none"):
            verifier_model = None
    if verifier_model and verifier_llm in ("claude", "gemini", "codex", "anthropic"):
        if vendor_of(verifier_llm, verifier_model) != VENDORS[verifier_llm]:
            raise ValueError(
                f"--verifier-model {verifier_model!r} does not match --verifier-llm {verifier_llm!r}"
            )

    same_vendor = vendor_of(verifier_llm, verifier_model) == primary_vendor
    if mode == "cross" and same_vendor:
        raise ValueError(
            f"--mode cross requires a verifier from a different vendor than primary ({primary_vendor})"
        )
    if mode == "single" and not same_vendor:
        raise ValueError("--mode single cannot use another vendor's --verifier-llm")
    resolved_mode = "single" if same_vendor else "cross"

    if resolved_mode == "cross":
        if not primary_model or primary_model == "default":
            raise ValueError("cross verification requires a concrete primary model ID in verify_state.json")
        if not verifier_model:
            raise ValueError("cross verification requires an explicit concrete --verifier-model")
        if primary_lightweight:
            raise ValueError(f"cross verification refuses lightweight primary model {primary_model!r}")
        if is_lightweight_model(verifier_model):
            raise ValueError(f"cross verification refuses lightweight verifier model {verifier_model!r}")

    reply_raw = reply_path.read_text(encoding="utf-8-sig")
    expected_pack_id = state.get("pack_id")
    reply_pack_id = _extract_pack_id(reply_raw)
    if expected_pack_id and reply_pack_id != expected_pack_id:
        raise RuntimeError(
            f"reply pack_id {reply_pack_id!r} does not match current verify_state.json ({expected_pack_id!r}); "
            "delegate the current verify_payload.txt instead of reusing an old reply"
        )

    collected = collect_audit_items(paper_dir)
    parsed = parse_results(reply_raw)
    alias_to_real: dict[str, str] = state.get("alias_to_real") or {}
    mapped = {
        real_id: {**parsed[alias], "id": real_id}
        for alias, real_id in alias_to_real.items()
        if alias in parsed
    }
    manifest = state.get("manifest") or []
    v_canary = score_canaries(manifest, mapped)
    canary_ids = {m["id"] for m in manifest}
    real_res = {k: v for k, v in mapped.items() if k not in canary_ids}
    selected_ids = state.get("selected_ids") or []
    missing_real = [rid for rid in selected_ids if rid not in real_res]
    missing_canaries = [m["id"] for m in manifest if m["id"] not in mapped]
    residual_blocking = _blocking(real_res)

    v_planted = v_canary["planted"]
    v_recall = v_canary["canary_recall"]
    verification = {
        "ran": True,
        "external": True,
        "verifier_llm": verifier_llm,
        "verifier_model": verifier_model,
        "checked_ids": selected_ids,
        "residual_blocking": residual_blocking,
        "missing": missing_real,
        "missing_canaries": len(missing_canaries),
        "canary": v_canary,
        "canary_recall": v_recall,
        "calls": [],
        "errors": [],
        "seconds": 0.0,
    }
    _, cross_ok = _verifier_verdict(verification)
    passed = cross_ok and not collected["mechanical_errors"]

    report_path = pack_dir / "audit_report_v2.json"
    if report_path.is_file():
        report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    else:
        report = {
            "paper_dir": str(paper_dir),
            "metrics": {"total_items": len(collected["items"])},
            "unresolved": [],
            "missing_ids": [],
        }
    report.update(
        date=str(date.today()),
        dry_run=dry_run,
        carry_ids=_still_unverified(passed and resolved_mode == "cross",
                                    report.get("carry_ids"), state.get("changed_ids")),
        passed=passed,
        mechanical_errors=collected["mechanical_errors"],
        verification=verification,
        stamp=None,
    )
    metrics = report.setdefault("metrics", {})
    metrics["verifier_canary_planted"] = v_planted
    metrics["verifier_canary_recall"] = v_recall
    metrics["cross_residual_blocking"] = len(residual_blocking)

    stamp_res = None
    if stamp and passed and not dry_run:
        stamp_res = _stamp_if_mechanically_ok(
            paper_dir,
            resolved_mode == "cross",
            [f"{primary_llm}:{primary_model or 'default'}", f"{verifier_llm}:{verifier_model or 'default'}"],
            llm=primary_llm,
            model=primary_model,
            verifier_llm=verifier_llm,
            verifier_model=verifier_model,
            require_resolved_models=(resolved_mode == "cross"),
            observed_lightweight=primary_lightweight,
            external_verifier=True,
            external_primary=bool(state.get("external_primary")),
        )
    report["stamp"] = stamp_res
    _save_report(paper_dir, report, write=not dry_run)

    stamp_failed = bool(stamp_res and stamp_res.get("skipped"))
    if stamp and passed and not dry_run and not stamp_failed:
        for tmp_p in (payload_path, state_path):
            if tmp_p.is_file():
                tmp_p.unlink()
    return report


def _preflight_probe(backend: str, model: str | None, prompt: str, timeout: int, effort: str | None = None) -> str | None:
    """Fail-fast check before running multi-shard audits or editing files; returns resolved_model if reported."""
    resp = call_llm(backend, prompt, "Items:\n[]", model, min(timeout, 90), **({"effort": effort} if effort else {}))
    resolved = resp.get("resolved_model")
    return resolved.strip() if isinstance(resolved, str) and resolved.strip() else model


def _select_available_pair(
    primaries: list[dict], timeout: int
) -> tuple[dict, str | None, dict | None, str | None]:
    """Find the first (primary, verifier) pair where both answer the preflight probe.
    Caches probed (llm, model, effort) results and backtracks to the next primary if all verifiers for the
    current primary fail with quota/auth errors."""
    cache: dict[tuple[str, str | None, str | None], tuple[bool, object]] = {}

    def probe_once(cand: dict, prompt: str) -> str | None:
        key = (cand["llm"], cand["model"], cand.get("effort"))
        if key in cache:
            ok, val = cache[key]
            if ok:
                return val
            raise val
        try:
            res = _preflight_probe(cand["llm"], cand["model"], prompt, timeout, cand.get("effort"))
            cache[key] = (True, res)
            return res
        except Exception as exc:
            cache[key] = (False, exc)
            raise

    if not primaries:
        raise ValueError("no candidate to probe")

    for p_idx, primary in enumerate(primaries):
        next_primary = primaries[p_idx + 1] if p_idx + 1 < len(primaries) else None
        try:
            resolved_primary = probe_once(primary, PRIMARY_PROMPT)
        except Exception as exc:
            if next_primary is None or not is_quota_or_auth_error(exc):
                raise
            report_fallback("audit", primary, exc, next_primary)
            continue

        verifiers = primary.get("verifiers") or []
        if not verifiers:
            return primary, resolved_primary, None, None

        for v_idx, v_cand in enumerate(verifiers):
            next_v = verifiers[v_idx + 1] if v_idx + 1 < len(verifiers) else None
            if (v_cand["llm"], v_cand["model"]) == (primary["llm"], primary["model"]):
                return primary, resolved_primary, v_cand, resolved_primary
            try:
                resolved_v = probe_once(v_cand, VERIFY_PROMPT)
                return primary, resolved_primary, v_cand, resolved_v
            except Exception as exc:
                if next_v is not None and is_quota_or_auth_error(exc):
                    report_fallback("audit", v_cand, exc, next_v)
                    continue
                if next_primary is not None and is_quota_or_auth_error(exc):
                    report_fallback("audit", v_cand, exc, next_primary)
                    break
                raise
    raise ValueError("no candidate to probe")


def main(argv: list[str] | None = None) -> int:
    backends = list(VENDORS)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paper_dir", type=Path)
    ap.add_argument("--llm", choices=backends + ["auto"], help="default: settings.models.audit_primary, else claude/first LLM")
    ap.add_argument("--model")
    ap.add_argument("--mode", choices=("auto", "cross", "single"), default=None,
                    help="default: settings default_audit_mode, else auto")
    ap.add_argument("--verifier-llm", choices=backends + ["none", "same"],
                    help="default: settings.models.audit_verifier, else another vendor (cross) or --llm (single)")
    ap.add_argument("--verifier-model")
    ap.add_argument("--effort", choices=EFFORT_LEVELS, default=None,
                    help="primary reasoning effort (default: settings, else the CLI's own)")
    ap.add_argument("--verifier-effort", choices=EFFORT_LEVELS, default=None,
                    help="verifier reasoning effort (default: settings, else the CLI's own)")
    ap.add_argument("--shards", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--apply-minor", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stamp", action="store_true")
    ap.add_argument("--emit-primary", action="store_true",
                    help="emit blind sharded primary-audit payloads for delegated execution")
    ap.add_argument("--apply-primary", type=Path, default=None, metavar="REPLIES_DIR_OR_JSON",
                    help="score delegated primary-audit replies against primary_state.json (combine with --emit-verify)")
    ap.add_argument("--emit-verify", action="store_true",
                    help="run primary audit + patches, then emit a blind verification pack for delegated verification")
    ap.add_argument("--apply-verify", type=Path, default=None, metavar="REPLY_JSON",
                    help="score a delegated verifier's JSON reply against verify_state.json (combine with --stamp)")
    ap.add_argument("--max-repair-rounds", type=int, default=1,
                    help="local re-patch rounds for errors left after cross verification")
    configure_utf8_stdio()
    a = ap.parse_args(argv)
    if a.emit_primary and (a.apply_primary is not None or a.emit_verify or a.apply_verify is not None or a.dry_run or a.stamp):
        ap.error("--emit-primary cannot be combined with --apply-primary, --emit-verify, --apply-verify, --dry-run, or --stamp")
    if a.apply_primary is not None and (a.apply_verify is not None or a.stamp):
        ap.error("--apply-primary cannot be combined with --apply-verify or --stamp")
    if a.emit_verify and a.apply_verify is not None:
        ap.error("cannot combine --emit-verify and --apply-verify")
    if a.emit_verify and a.dry_run:
        ap.error("--emit-verify cannot be combined with --dry-run")
    if a.emit_verify and a.stamp:
        ap.error("cannot combine --emit-verify with --stamp; pass --stamp with --apply-verify after verification")
    if a.emit_verify and a.mode == "single":
        ap.error("--emit-verify prepares external verification; omit --mode single")

    try:
        settings = load_user_settings(strict=True)
    except ValueError as exc:
        ap.error(str(exc))

    if a.emit_primary:
        try:
            info = emit_primary_pack(a.paper_dir, shards=a.shards, seed=a.seed)
        except (ValueError, RuntimeError) as exc:
            print(f"[audit] emit-primary error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"primary_pack": info}, ensure_ascii=False, indent=2))
        return 0

    if a.apply_primary is not None:
        try:
            report, pack_info = apply_primary_replies(
                a.paper_dir,
                a.apply_primary,
                primary_llm=a.llm,
                primary_model=a.model,
                apply_minor=a.apply_minor,
                dry_run=a.dry_run,
                emit_verify=a.emit_verify,
                settings=settings,
            )
        except ValueError as exc:
            ap.error(str(exc))
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"[audit] apply-primary error: {exc}", file=sys.stderr)
            return 1
        out_json = {
            "passed": report["passed"],
            **report["metrics"],
            "unresolved": len(report["unresolved"]),
            "missing": len(report["missing_ids"]),
            "mechanical_errors": len(report["mechanical_errors"]),
            "report": report["report_file"],
        }
        if pack_info is not None:
            out_json["verify_pack"] = pack_info
        print(json.dumps(out_json, ensure_ascii=False, indent=2))
        return 0 if report["passed"] else 1

    if a.apply_verify is not None:
        try:
            eff_mode = a.mode or "auto"
            report = apply_verification_reply(
                a.paper_dir,
                a.apply_verify,
                verifier_llm=a.verifier_llm,
                verifier_model=a.verifier_model,
                mode=eff_mode,
                stamp=a.stamp,
                dry_run=a.dry_run,
                settings=settings,
            )
        except ValueError as exc:
            ap.error(str(exc))
        except (FileNotFoundError, RuntimeError) as exc:
            print(f"[audit] apply-verify error: {exc}", file=sys.stderr)
            return 1
        ver = report["verification"]
        print(json.dumps({
            "passed": report["passed"],
            "verifier_canary_planted": report["metrics"].get("verifier_canary_planted"),
            "verifier_canary_recall": report["metrics"].get("verifier_canary_recall"),
            "cross_residual_blocking": len(ver["residual_blocking"]),
            "residual_blocking": ver["residual_blocking"],
            "missing": len(ver["missing"]) + ver.get("missing_canaries", 0),
            "mechanical_errors": len(report["mechanical_errors"]),
            "stamp": report["stamp"],
            "report": report["report_file"],
        }, ensure_ascii=False, indent=2))
        stamp_failed = bool(report["stamp"] and report["stamp"].get("skipped"))
        return 0 if report["passed"] and not stamp_failed else 1

    try:
        mode, primaries, notes = resolve_audit_candidates(
            a.llm,
            a.model,
            a.verifier_llm,
            a.verifier_model,
            a.mode or settings.get("default_audit_mode") or "auto",
            effort=a.effort,
            verifier_effort=a.verifier_effort,
            emit_verify=a.emit_verify,
            settings=settings,
        )
    except ValueError as exc:
        ap.error(str(exc))

    # Fail-fast preflight probe before running full shards or patching files on disk.
    try:
        primary, resolved_primary, verifier_cand, resolved_verifier = _select_available_pair(primaries, a.timeout)
    except Exception as exc:
        print(f"[audit] preflight failed before editing files: {exc}", file=sys.stderr)
        for note in notes:
            print(f"[audit] not tried: {note}", file=sys.stderr)
        return 1
    llm, model, effort = primary["llm"], primary["model"], primary["effort"]
    vb, vmodel, veffort = ((verifier_cand["llm"], verifier_cand["model"], verifier_cand["effort"])
                           if verifier_cand else ("none", None, None))

    # Prefer concrete resolved model ID returned by the backend over a CLI alias or None.
    eff_model = resolved_primary or model
    eff_vmodel = resolved_verifier or vmodel
    if mode in ("cross", "emit_verify"):
        roles_to_check = (("primary", model, eff_model),) if mode == "emit_verify" else (
            ("primary", model, eff_model), ("verifier", vmodel, eff_vmodel)
        )
        for role_name, req_m, res_m in roles_to_check:
            if not res_m or res_m == "default":
                print(
                    f"[audit] error: {mode} could not determine concrete {role_name} model ID; "
                    f"pass --{'verifier-' if role_name == 'verifier' else ''}model explicitly or set models in "
                    "~/.config/paper-ja/settings.json",
                    file=sys.stderr,
                )
                return 1
            if is_lightweight_model(req_m) or is_lightweight_model(res_m):
                shown = res_m if is_lightweight_model(res_m) else req_m
                print(
                    f"[audit] error: {mode} refuses lightweight {role_name} model {shown!r}; "
                    "configure a standard/frontier model in ~/.config/paper-ja/settings.json or pass --mode single",
                    file=sys.stderr,
                )
                return 1

    def adapter(backend, model_name, level):
        options = {"effort": level} if level else {}
        return lambda system, user: call_llm(backend, system, user, model_name, a.timeout, **options)

    def label(backend, model_name):
        return f"{backend}:{model_name or 'default'} ({vendor_of(backend, model_name)})"

    reviewers = [f"{llm}:{eff_model or 'default'}"]
    verifier = None
    if vb != "none":
        verifier = adapter(vb, vmodel, veffort)  # every call is a fresh session, also in single mode
        reviewers.append(f"{vb}:{eff_vmodel or 'default'}")
    print(f"[audit] mode={mode} primary={label(llm, eff_model)} "
          f"verifier={'none' if verifier is None else label(vb, eff_vmodel)}", file=sys.stderr)
    identities = {
        "llm": llm,
        "model": eff_model,
        "verifier_llm": vb,
        "verifier_model": eff_vmodel,
        "require_resolved_models": mode == "cross",
    }
    report = audit_paper(a.paper_dir, adapter(llm, model, effort), verifier, shards=a.shards, seed=a.seed,
                         apply_minor=a.apply_minor, dry_run=a.dry_run, stamp=a.stamp, reviewers=reviewers,
                         max_repair_rounds=a.max_repair_rounds, identities=identities)
    pack_info = None
    if a.emit_verify:
        if not report["passed"]:
            print(json.dumps({"passed": False, **report["metrics"], "unresolved": len(report["unresolved"]),
                              "missing": len(report["missing_ids"]),
                              "mechanical_errors": len(report["mechanical_errors"]),
                              "report": report["report_file"]}, ensure_ascii=False, indent=2))
            return 1
        shard_calls = [c for s in report.get("shards", []) for c in s.get("calls", [])]
        obs_primary = next((c["resolved_model"] for c in shard_calls if c.get("resolved_model")), None) or eff_model
        any_light = any(is_lightweight_model(c.get("resolved_model")) for c in shard_calls) or is_lightweight_model(obs_primary)
        if any_light:
            print(f"[audit] error: primary shard resolved to lightweight model ({obs_primary!r})", file=sys.stderr)
            return 1
        try:
            pack_info = emit_verification_pack(
                a.paper_dir,
                report,
                seed=a.seed,
                primary_llm=llm,
                primary_model=obs_primary,
                primary_lightweight=any_light,
                carry_ids=report["carry_ids"],
            )
        except RuntimeError as exc:
            print(f"[audit] emit-verify error: {exc}", file=sys.stderr)
            return 1
    out_json = {"passed": report["passed"], **report["metrics"], "unresolved": len(report["unresolved"]),
                "missing": len(report["missing_ids"]), "mechanical_errors": len(report["mechanical_errors"]),
                "stamp": report["stamp"], "report": report["report_file"]}
    if pack_info is not None:
        out_json["verify_pack"] = pack_info
    print(json.dumps(out_json, ensure_ascii=False, indent=2))
    stamp_failed = bool(report["stamp"] and report["stamp"].get("skipped"))
    return 0 if report["passed"] and not stamp_failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
