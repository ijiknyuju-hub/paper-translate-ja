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
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from auto_glossary import load_glossary_data, term_matches  # noqa: E402
from common import (atomic_write_text, configure_utf8_stdio, extract_cell_math_spans, sha256_text,  # noqa: E402
                    strip_cell_math_spans)
from llm_client import VENDORS, call_llm, vendor_of  # noqa: E402
from platform_config import detect_available_llms, load_user_settings, pick_default_llm  # noqa: E402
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
SINGLE_CLAUDE_MODEL = "claude-sonnet-5-6"  # one subscription: do not exhaust its 5-hour window
CANARY_TYPES = ("if_to_iff", "polarity_flip", "instant_duration_flip", "pairing_or_negation")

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
An independent checker rejected each item; its comment is in `verifier_issue`. Fix that error.
Each patch must replace ONE WHOLE Japanese sentence with a consistent rewrite of that sentence (`old -> new`), so that
no duplicated or contradicting clause is left behind. `old` is an exact substring of `ja` occurring exactly once.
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


def parse_results(text: str) -> dict[str, dict]:
    """Extract {id: result} from a model reply; invalid entries are dropped so they get retried."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("results"), list):
            out = {}
            for r in obj["results"]:
                if not isinstance(r, dict) or r.get("status") not in ("ok", "mismatch"):
                    continue
                sev = r.get("severity") or ("none" if r["status"] == "ok" else None)
                if sev not in ("none", "minor") + BLOCKING or (r["status"] == "mismatch" and sev == "none"):
                    continue
                patches = [p for p in (r.get("patches") or []) if isinstance(p, dict)
                           and isinstance(p.get("old"), str) and isinstance(p.get("new"), str)]
                out[str(r.get("id"))] = {"id": str(r.get("id")), "status": r["status"], "severity": sev,
                                         "issue": str(r.get("issue") or ""), "patches": patches}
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
    meta_path = Path(str(path) + ".meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8-sig")) if meta_path.is_file() else {
        "version": 2, "backend": "manual", "model": "manual",
        "source_hash": sha256_text(source.read_text(encoding="utf-8-sig"))}
    meta.update(
        result="manual",
        reason="audit_paper auto-patch",
        date=str(date.today()),
        output_hash=sha256_text(path.read_text(encoding="utf-8-sig")),
    )
    atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")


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


def select_verification_items(items, results, changed_ids, seed: int = 42) -> list[dict]:
    changed = set(changed_ids)
    by_id = {it["id"]: it for it in items}
    selected = [_with_context(it, by_id) for it in items if it["id"] in changed]
    long_ok = [it for it in items if it["id"] not in changed and results.get(it["id"], {}).get("status") == "ok"
               and english_word_count(it["en"]) >= 30]
    n = min(len(long_ok), max(3, min(10, math.ceil(len(long_ok) * 0.10))))
    return selected + random.Random(seed).sample(long_ok, n)


def _verify_batch(selected: list[dict], llm, glossary: list) -> tuple[dict, dict]:
    """Verify in two parallel shards once there are 6+ items (halves the wall time)."""
    groups = make_shards(selected, 2) if len(selected) >= 6 else [selected]
    with ThreadPoolExecutor(max_workers=2) as ex:
        outputs = list(ex.map(lambda b: _audit_batch(b, VERIFY_PROMPT, glossary, llm), groups))
    results: dict[str, dict] = {}
    for res, _ in outputs:
        results.update(res)
    stats = [st for _, st in outputs]
    return results, {
        "calls": [c for st in stats for c in st["calls"]],
        "errors": [e for st in stats for e in st["errors"]],
        "missing": [i for st in stats for i in st["missing"]],
        "seconds": max(st["seconds"] for st in stats),  # shards run concurrently
        "shard_seconds": [st["seconds"] for st in stats],
    }


def _blocking(res: dict[str, dict]) -> list[dict]:
    return [{"id": k, "severity": v["severity"], "issue": v["issue"]} for k, v in res.items()
            if v["status"] == "mismatch" and v["severity"] in BLOCKING]


def run_cross_verification(items, results, changed_ids, llm, glossary: list | None = None, seed: int = 42) -> dict:
    selected = select_verification_items(items, results, changed_ids, seed)
    if not selected:
        return {"ran": False, "reason": "nothing to verify", "checked_ids": [], "residual_blocking": [],
                "missing": [], "calls": []}
    res, stats = _verify_batch(selected, llm, glossary or [])
    return {"ran": True, "checked_ids": [it["id"] for it in selected], "residual_blocking": _blocking(res), **stats}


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

def write_stamp(paper_dir: Path, cross_ok: bool, reviewers: list[str], *, llm: str | None = None,
                model: str | None = None, verifier_llm: str | None = None, verifier_model: str | None = None) -> dict:
    """`high` only when a verifier from another vendor passed; anything else is stamped `ai_checked`."""
    primary_vendor = vendor_of(llm or "", model)
    verifier_vendor = ("none" if verifier_llm in ("none", "", None)
                       else (primary_vendor if verifier_llm == "same" else vendor_of(verifier_llm, verifier_model)))
    high = bool(llm) and cross_ok and verifier_vendor != "none" and verifier_vendor != primary_vendor
    trust_level = "high" if high else "ai_checked"
    doc = load_paper_document(paper_dir)
    hashes = auditable_hashes(doc.input_hashes)
    # paper_ir promotes any matching `hashes` to reader_trust=high and ignores trust_level,
    # so a single-vendor stamp is stored under a key it does not read.
    key = "hashes" if trust_level == "high" else "ai_checked_hashes"
    payload = {"version": 2, "reviewer": " + ".join(reviewers), "date": str(date.today()),
               "note": "audit_paper", "trust_level": trust_level, key: hashes}
    path = paper_dir / "meta/audit.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if trust_level != "high" and path.is_file():
        # Never demote a still-valid full stamp to a single-vendor one.
        if json.loads(path.read_text(encoding="utf-8-sig")).get("hashes") == hashes:
            return {"file": str(path), "trust_level": "high", "stamped_files": 0, "kept_existing": True}
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return {"file": str(path), "trust_level": trust_level, "stamped_files": len(hashes)}


def audit_paper(paper_dir: Path, llm, verifier=None, *, shards: int = 4, seed: int = 42, apply_minor: bool = False,
                dry_run: bool = False, stamp: bool = False, reviewers: list[str] | None = None,
                max_repair_rounds: int = 1, identities: dict | None = None) -> dict:
    started = time.monotonic()
    paper_dir = Path(paper_dir).resolve()
    collected = collect_audit_items(paper_dir)
    items = collected["items"]
    terms, _ = load_glossary_data(paper_dir / "rebuild/glossary.json")
    corpus = "\n".join(it["en"] for it in items)
    glossary = [(t["en"], t["ja"]) for t in terms if t["ja"] and term_matches(t["en"], corpus)]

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
                old_ids = {it["id"] for it in groups[idx]}
                for item_id in old_ids:
                    prev_res = primary["results"].get(item_id)
                    new_res = retried["results"].get(item_id)
                    # Keep a real item's blocking finding from pass 1 if pass 2 missed it.
                    if (item_id not in canary_ids and prev_res and prev_res.get("status") == "mismatch"
                            and prev_res.get("severity") in BLOCKING
                            and (not new_res or new_res.get("status") == "ok")):
                        continue
                    primary["results"].pop(item_id, None)
                    if new_res is not None:
                        primary["results"][item_id] = new_res
                prev_st, new_st = primary["shards"][idx], retried["shards"][pos]
                primary["shards"][idx] = {
                    "items": new_st["items"],
                    "calls": prev_st["calls"] + new_st["calls"],
                    "errors": prev_st["errors"] + new_st["errors"],
                    "missing": new_st["missing"],
                    "seconds": round(prev_st["seconds"] + new_st["seconds"], 2),
                    "canary_retried": True,
                }
            primary["missing"] = [i for s in primary["shards"] for i in s["missing"]]
            canary = score_canaries(manifest, primary["results"])
    results = {k: v for k, v in primary["results"].items() if k not in canary_ids}
    # A failed canary run is untrustworthy: report its patches but never write them.
    write_blocked = dry_run or canary["canary_recall"] != 1.0
    patched = apply_patches(paper_dir, items, results, canary_ids, apply_minor, write_blocked)

    rejected_ids = {r["id"] for r in patched["rejected_patches"]}
    changed_ids = set(patched["changed_ids"])
    unresolved = [{"id": k, "severity": r["severity"], "issue": r["issue"]} for k, r in results.items()
                  if r["status"] == "mismatch" and r["severity"] in BLOCKING
                  and (k in rejected_ids or k not in changed_ids)]
    missing = [i for i in primary["missing"] if i not in canary_ids]

    verification = {"ran": False, "reason": "no verifier", "residual_blocking": [], "missing": [], "calls": []}
    if verifier is not None:
        verification = run_cross_verification(items, results, patched["changed_ids"], verifier, glossary, seed)

    repairs: list[dict] = []
    while verifier is not None and verification["residual_blocking"] and len(repairs) < max_repair_rounds:
        rnd = run_repair_round(paper_dir, items, verification["residual_blocking"], llm, verifier, glossary, write_blocked)
        repairs.append({"round": len(repairs) + 1, **rnd})
        verification["residual_blocking"] = rnd["residual_blocking"]
        unresolved = [u for u in unresolved if u["id"] not in rnd["cleared_ids"]]
        if not rnd["changed_ids"]:
            break

    calls = [c for s in primary["shards"] for c in s["calls"]] + verification["calls"]
    calls += [c for r in repairs for c in r["calls"]]
    costs = [c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
    cross_ok = verification["ran"] and not verification["residual_blocking"] and not verification["missing"]
    passed = (not unresolved and not missing and not collected["mechanical_errors"]
              and canary["canary_recall"] == 1.0 and not verification["residual_blocking"]
              and not (verification["ran"] and verification["missing"]))
    report = {
        "paper_dir": str(paper_dir), "date": str(date.today()), "dry_run": dry_run, "passed": passed, "patches_withheld": write_blocked and not dry_run,
        "metrics": {
            "total_seconds": round(time.monotonic() - started, 2),
            "shard_seconds": [s["seconds"] for s in primary["shards"]],
            "total_items": len(items), "skipped_non_prose": len(collected["skipped_non_prose"]),
            "detected_mismatches": sum(r["status"] == "mismatch" for r in results.values()),
            "applied_patches": len(patched["applied"]), "rejected_patches": len(patched["rejected_patches"]),
            "canary_planted": canary["planted"], "canary_recall": canary["canary_recall"],
            "cross_residual_blocking": len(verification["residual_blocking"]) if verification["ran"] else None,
            "input_tokens": sum(c.get("input_tokens") or 0 for c in calls),
            "output_tokens": sum(c.get("output_tokens") or 0 for c in calls),
            "tokens_estimated": any(c.get("tokens_estimated") for c in calls),
            "cost_usd": round(sum(costs), 4) if costs else None,
        },
        "skipped_non_prose": collected["skipped_non_prose"], "mechanical_errors": collected["mechanical_errors"],
        "canary": canary, "results": list(results.values()), "applied": patched["applied"],
        "rejected_patches": patched["rejected_patches"], "unresolved": unresolved, "missing_ids": missing,
        "shards": primary["shards"], "verification": verification, "repair_rounds": repairs, "stamp": None,
    }
    if stamp and passed and not dry_run:
        from verify_v2 import verify_paper  # heavy imports (PDF, renderers) only when stamping
        try:
            mechanical = verify_paper(paper_dir, strict=True)
        except Exception as exc:
            mechanical = {"ok": False, "errors": [f"{type(exc).__name__}: {exc}"[:800]]}
        if mechanical["ok"]:
            report["stamp"] = write_stamp(paper_dir, cross_ok, reviewers or ["llm"], **(identities or {}))
        else:
            report["stamp"] = {"skipped": "mechanical verify failed", "errors": mechanical["errors"]}
    out = paper_dir / "_scratch/audit-pack/audit_report_v2.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    report["report_file"] = str(out)
    return report


def resolve_audit_plan(llm: str | None, model: str | None, verifier_llm: str | None, verifier_model: str | None,
                       mode: str = "auto") -> dict:
    """Pick cross / single / none and the concrete primary and verifier (backend, model)."""
    if mode not in ("auto", "cross", "single"):
        raise ValueError(f"audit mode must be auto, cross or single: {mode!r}")
    found = detect_available_llms()
    if llm in (None, "auto"):
        llm = pick_default_llm(found)
    primary_vendor = vendor_of(llm, model)
    if verifier_llm == "same":
        if mode == "cross":
            raise ValueError("--verifier-llm same contradicts --mode cross")
        resolved = "single"
    elif verifier_llm not in (None, "none"):
        same = vendor_of(verifier_llm, verifier_model) == primary_vendor
        if same != (mode == "single"):
            raise ValueError("--verifier-llm must be from a different vendor than --llm"
                             if same else "--mode single cannot use another vendor's --verifier-llm")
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
        verifier_llm, verifier_model = llm, verifier_model or model
        if vendor_of(verifier_llm, verifier_model) != primary_vendor:
            raise ValueError("--mode single needs a verifier model from the same vendor")
    elif verifier_llm is None:
        order = ("gemini", "codex", "openai") if primary_vendor == "anthropic" else ("claude", "anthropic", "gemini", "codex", "openai")
        have = set(found["backends"]) | ({"gemini"} if "agy" in found["backends"] else set())
        others = [b for b in order if VENDORS[b] != primary_vendor]
        verifier_llm = next((b for b in others if b in have), others[0])
    return {"mode": resolved, "llm": llm, "model": model, "verifier_llm": verifier_llm,
            "verifier_model": verifier_model}


def main(argv: list[str] | None = None) -> int:
    backends = list(VENDORS)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paper_dir", type=Path)
    ap.add_argument("--llm", choices=backends + ["auto"], help="default: claude if installed, else the first LLM found")
    ap.add_argument("--model")
    ap.add_argument("--mode", choices=("auto", "cross", "single"), default=None,
                    help="default: settings default_audit_mode, else auto")
    ap.add_argument("--verifier-llm", choices=backends + ["none", "same"],
                    help="default: another vendor (cross) or a separate session of --llm (single)")
    ap.add_argument("--verifier-model")
    ap.add_argument("--shards", type=int, default=4)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--apply-minor", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stamp", action="store_true")
    ap.add_argument("--max-repair-rounds", type=int, default=1,
                    help="local re-patch rounds for errors left after cross verification")
    configure_utf8_stdio()
    a = ap.parse_args(argv)
    try:
        plan = resolve_audit_plan(a.llm, a.model, a.verifier_llm, a.verifier_model,
                                  a.mode or load_user_settings().get("default_audit_mode") or "auto")
    except ValueError as exc:
        ap.error(str(exc))
    llm, model, vb, vmodel = (plan[k] for k in ("llm", "model", "verifier_llm", "verifier_model"))

    def adapter(backend, model_name):
        return lambda system, user: call_llm(backend, system, user, model_name, a.timeout)

    def label(backend, model_name):
        return f"{backend}:{model_name or 'default'} ({vendor_of(backend, model_name)})"

    reviewers = [f"{llm}:{model or 'default'}"]
    verifier = None
    if vb != "none":
        verifier = adapter(vb, vmodel)  # every call is a fresh session, also in single mode
        reviewers.append(f"{vb}:{vmodel or 'default'}")
    print(f"[audit] mode={plan['mode']} primary={label(llm, model)} "
          f"verifier={'none' if verifier is None else label(vb, vmodel)}", file=sys.stderr)
    identities = {k: plan[k] for k in ("llm", "model", "verifier_llm", "verifier_model")}
    report = audit_paper(a.paper_dir, adapter(llm, model), verifier, shards=a.shards, seed=a.seed,
                         apply_minor=a.apply_minor, dry_run=a.dry_run, stamp=a.stamp, reviewers=reviewers,
                         max_repair_rounds=a.max_repair_rounds, identities=identities)
    print(json.dumps({"passed": report["passed"], **report["metrics"], "unresolved": len(report["unresolved"]),
                      "missing": len(report["missing_ids"]), "mechanical_errors": len(report["mechanical_errors"]),
                      "stamp": report["stamp"], "report": report["report_file"]}, ensure_ascii=False, indent=2))
    stamp_failed = bool(report["stamp"] and report["stamp"].get("skipped"))
    return 0 if report["passed"] and not stamp_failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
