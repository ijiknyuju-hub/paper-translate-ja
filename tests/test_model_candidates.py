#!/usr/bin/env python3
"""Pay-as-you-go guard, model candidate lists, effort options and quota/login fallback (no network, mocked CLIs)."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent / "scripts", _HERE.parent / "setup"):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import audit_math as am
import audit_paper as ap
import auto_glossary
import doctor
import install_skill
import llm_client
import paper_ja
import platform_config as pc
import test_audit_math
import test_audit_paper

LIMIT = "claude error: You've hit your limit · resets 3pm"
OPUS, SONNET, HAIKU = "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5"
GEMINI, GPT = "gemini-4-neon-high", "gpt-6.1-sol"
ALL_CLIS = {"backends": ["claude", "agy", "codex"], "vendors": ["anthropic", "google", "openai"],
            "default_mode": "cross", "unauthenticated": []}


TEX = {"tools": {"lualatex": "/bin/lualatex"}, "missing_files": [], "optional_missing_files": [], "fix": None,
       "optional_fix": None, "ok": True}
PLAMO = {"api_key_set": True, "api_model": "plamo", "trial_ends": "2027-01-31", "llama_server": None, "gguf": None,
         "local_ok": False}


def doctor_report(llms: dict) -> dict:
    with mock.patch("doctor.platform_config.detect_available_llms", return_value=llms), \
            mock.patch("doctor._tex_info", return_value=TEX), mock.patch("doctor._translation_info", return_value=PLAMO):
        return doctor.collect()


def models(**stages) -> dict:
    return {"models": pc.validate_models_config(stages)}


def cand(llm, model, effort=None) -> dict:
    return {"llm": llm, "model": model, "effort": effort}


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict("os.environ", {"PAPER_JA_CONFIG": "none", "PAPER_JA_ALLOW_PAYG_API": "",
                                             "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def settings_file(self, data) -> dict:
        path = self.root / "settings.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return {"PAPER_JA_CONFIG": str(path)}


class PaygTest(_Tmp):
    def detect(self, env, **kw):
        with mock.patch("platform_config.shutil.which", side_effect=lambda n: "/bin/claude" if n == "claude" else None), \
                mock.patch("platform_config.check_cli_auth", return_value=(True, "")), \
                mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "a", "OPENAI_API_KEY": "b", **env}):
            return pc.detect_available_llms(**kw)

    def test_api_keys_are_skipped_unless_allowed(self):
        found = self.detect({})
        self.assertEqual((found["backends"], found["default_mode"], found["payg_skipped"]),
                         (["claude"], "single", ["anthropic", "openai"]))
        allowed = self.settings_file({"allow_payg_api": True})
        for env, kw, on in (({"PAPER_JA_ALLOW_PAYG_API": "1"}, {}, True), ({"PAPER_JA_ALLOW_PAYG_API": "true"}, {}, True),
                            (allowed, {}, True), ({**allowed, "PAPER_JA_ALLOW_PAYG_API": "0"}, {}, False),
                            ({}, {"allow_payg_api": True}, True), (allowed, {"allow_payg_api": False}, False)):
            found = self.detect(env, **kw)
            self.assertEqual("openai" in found["backends"], on, (env, kw))
            self.assertEqual(found["payg_skipped"], [] if on else ["anthropic", "openai"])
        self.assertEqual(self.detect({"ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": ""})["payg_skipped"], [])

    def test_setting_must_be_boolean(self):
        for bad in ("true", 1, []):
            with mock.patch.dict("os.environ", self.settings_file({"allow_payg_api": bad})):
                with self.assertRaisesRegex(ValueError, "allow_payg_api"):
                    pc.load_user_settings(strict=True)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertNotIn("allow_payg_api", pc.load_user_settings())

    def test_explicit_api_backend_still_works(self):
        found = self.detect({})
        with mock.patch("audit_paper.detect_available_llms", return_value=found):
            _, by_cli, _ = ap.resolve_audit_candidates("anthropic", OPUS, "openai", GPT)
            _, by_cfg, _ = ap.resolve_audit_candidates(None, None, None, None, settings=models(
                audit_primary=f"anthropic:{OPUS}", audit_verifier=f"openai:{GPT}"))
        for primaries in (by_cli, by_cfg):
            self.assertEqual((primaries[0]["llm"], primaries[0]["verifiers"][0]["llm"]), ("anthropic", "openai"))

    def test_doctor_names_the_ignored_keys(self):
        report = doctor_report({**ALL_CLIS, "payg_skipped": ["anthropic"]})
        self.assertEqual(report["audit"]["payg_skipped"], ["anthropic"])
        line = next(ln for ln in doctor.format_table(report).splitlines() if "pay-as-you-go" in ln)
        self.assertIn("ANTHROPIC_API_KEY", line)
        self.assertNotIn("OPENAI_API_KEY", line)

    def test_cli_subprocess_env_strips_payg_keys_unless_allowed(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant", "OPENAI_API_KEY": "sk-oa"}):
            cleaned = pc.cli_subprocess_env()
            self.assertIsNotNone(cleaned)
            self.assertNotIn("ANTHROPIC_API_KEY", cleaned)
            self.assertNotIn("OPENAI_API_KEY", cleaned)
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-ant", "PAPER_JA_ALLOW_PAYG_API": "1"}):
            self.assertIsNone(pc.cli_subprocess_env())


class CandidateConfigTest(_Tmp):
    def test_normalized_shapes(self):
        cfg = pc.validate_models_config({
            "auto_fill": f"{SONNET}@low",
            "audit_math": [f"{OPUS}@high", {"model": SONNET}],
            "auto_glossary": f"gemini:{GEMINI}",
            "audit_primary": {"llm": "claude", "model": OPUS, "effort": "xhigh"},
            "audit_verifier": [],
        })
        self.assertEqual(cfg["auto_fill"], {**cand("claude", SONNET, "low"), "candidates": [cand("claude", SONNET, "low")]})
        self.assertEqual(cfg["audit_math"]["candidates"], [cand("claude", OPUS, "high"), cand("claude", SONNET)])
        self.assertEqual((cfg["audit_math"]["llm"], cfg["audit_math"]["model"], cfg["audit_math"]["effort"]),
                         ("claude", OPUS, "high"))
        self.assertEqual(cfg["auto_glossary"]["candidates"], [cand("gemini", GEMINI)])
        self.assertEqual(cfg["audit_primary"]["effort"], "xhigh")
        self.assertNotIn("audit_verifier", cfg)
        # An all-digit suffix is a dated model version, not an effort.
        dated = pc.validate_models_config({"audit_primary": "claude:claude-x@20250514", "audit_math": "claude-x@20250514@max"})
        self.assertEqual((dated["audit_primary"]["model"], dated["audit_primary"]["effort"]), ("claude-x@20250514", None))
        self.assertEqual((dated["audit_math"]["model"], dated["audit_math"]["effort"]), ("claude-x@20250514", "max"))

    def test_invalid_values(self):
        for stage, bad in (("audit_primary", {"llm": "claude", "model": OPUS, "effort": "ultra"}),
                           ("audit_primary", {"llm": "claude", "effort": 3}), ("audit_primary", f"claude:{OPUS}@"),
                           ("audit_primary", f"claude:{OPUS}@ultra"), ("audit_math", f"{OPUS}@ultra"),
                           ("audit_primary", [None]), ("audit_primary", ["auto"]), ("audit_primary", [{}]),
                           ("audit_primary", [{"effort": "high"}]), ("audit_primary", [[f"claude:{OPUS}"]]),
                           ("audit_primary", [f"claude:{OPUS}", {"model": GPT}]), ("audit_primary", [f"nobody:{OPUS}"]),
                           ("audit_math", [OPUS, {"llm": "gemini", "model": GEMINI}])):
            with self.assertRaises(ValueError, msg=(stage, bad)):
                pc.validate_models_config({stage: bad})

    def test_resolve_stage_candidates(self):
        with mock.patch.dict("os.environ", self.settings_file({"models": {"audit_math": [OPUS, SONNET]}})):
            self.assertEqual([c["model"] for c in pc.resolve_stage_candidates("audit_math")], [OPUS, SONNET])
            self.assertEqual(pc.resolve_stage_candidates("auto_fill"), [])
        self.assertEqual(pc.resolve_stage_candidates("audit_math", {"models": {"audit_math": {"llm": "claude", "model": OPUS}}}),
                         [cand("claude", OPUS)])
        with self.assertRaises(ValueError):
            pc.resolve_stage_candidates("nope", {})

    def test_cli_overrides(self):
        st = models(audit_primary=[f"gemini:{GEMINI}", f"claude:{OPUS}@high", f"claude:{SONNET}"])

        def tried(*args):
            return pc.stage_attempts("audit_primary", *args, settings=st)
        self.assertEqual(len(tried()), 3)
        self.assertEqual(tried("claude"), [cand("claude", OPUS, "high"), cand("claude", SONNET)])
        self.assertEqual(tried("claude", OPUS), [cand("claude", OPUS, "high")])
        self.assertEqual(tried(None, SONNET), [cand("claude", SONNET)])
        self.assertEqual(tried("codex"), [cand("codex", None)])
        self.assertEqual({c["effort"] for c in tried(None, None, "low")}, {"low"})


class ClientTest(_Tmp):
    def command(self, backend, model, effort):
        def run(cmd, stdin, timeout):
            seen.append(cmd)
            if "-o" in cmd:
                Path(cmd[cmd.index("-o") + 1]).write_text("ok", encoding="utf-8")
            return '{"result": "ok", "status": "SUCCESS", "response": "ok"}'
        seen = []
        with mock.patch("llm_client._run", side_effect=run), mock.patch("llm_client.shutil.which", return_value="/bin/agy"):
            llm_client.call_llm(backend, "", "u", model, effort=effort)
        return seen[0]

    def test_effort_reaches_each_cli(self):
        cmd = self.command("claude", OPUS, "high")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
        cmd = self.command("codex", GPT, "xhigh")
        self.assertEqual(cmd[cmd.index("-c") + 1], 'model_reasoning_effort="xhigh"')
        self.assertEqual(cmd[-1], "-")
        self.assertNotIn("--effort", self.command("gemini", GEMINI, "high"))
        cmd = self.command("gemini", GEMINI, "low")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "low")
        for backend, model in (("claude", OPUS), ("codex", GPT), ("gemini", GEMINI)):
            self.assertFalse({"--effort", "-c"} & set(self.command(backend, model, None)))

        done = subprocess.CompletedProcess([], 0, '{"type": "result", "result": "ok"}\n', "")
        with mock.patch("llm_client.run_utf8", return_value=done) as run:
            llm_client.call_claude_vision(OPUS, "s", [], effort="max")
            llm_client.call_claude_vision(OPUS, "s", [])
        first, second = (c.args[0] for c in run.call_args_list)
        self.assertEqual(first[first.index("--effort") + 1], "max")
        self.assertNotIn("--effort", second)

    def test_quota_and_login_errors(self):
        for text in (LIMIT, "claude error: 5-hour limit reached", "codex exited 1: You've hit your usage limit.",
                     "LLM request failed: HTTP 429", "LLM request failed: HTTP 401", "API Error: 529 Overloaded",
                     'agy error: {"error": {"code": 429}}', "Too many requests", "Your credit balance is too low",
                     "RESOURCE_EXHAUSTED: Quota exceeded", "rate_limit_error", "plan limit", llm_client.AGY_LOGIN_HELP,
                     "Not logged in · Please run /login", "Authentication failed", "Please sign in"):
            self.assertTrue(llm_client.is_quota_or_auth_error(RuntimeError(text)), text)
        for exc in (ValueError("rate limit"), json.JSONDecodeError("429", "", 0), TypeError("quota"),
                    subprocess.TimeoutExpired("claude", 90), RuntimeError("anthropic response truncated at max_tokens"),
                    RuntimeError("LLM request failed: HTTP 400"), RuntimeError("LLM request failed: HTTP 500"),
                    RuntimeError('claude exited 1: {"output_tokens":429,"input_tokens": 529,"cost":0.429}')):
            self.assertFalse(llm_client.is_quota_or_auth_error(exc), exc)

    def test_only_error_events_of_the_output_count(self):
        exc = RuntimeError("codex exited 1: warning: something else")
        exc.output = json.dumps({"type": "item.completed", "text": "The tradable credit quota is binding."}) + "\nquota\n"
        self.assertFalse(llm_client.is_quota_or_auth_error(exc))
        exc.output += json.dumps({"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
        self.assertTrue(llm_client.is_quota_or_auth_error(exc))


class GlossaryFallbackTest(_Tmp):
    SETTINGS = models(auto_glossary=[f"gemini:{GEMINI}", f"claude:{SONNET}@high"])

    def setUp(self):
        super().setUp()
        (self.root / "sections").mkdir()
        (self.root / "sections/01-a.txt").write_text("The departure rate.\n", encoding="utf-8")

    def generate(self, side_effect, **kw):
        err = io.StringIO()
        with mock.patch("auto_glossary.call_llm", side_effect=side_effect) as call, contextlib.redirect_stderr(err):
            try:
                res = auto_glossary.generate_glossary(self.root, dry_run=True, settings=self.SETTINGS, **kw)
            except (RuntimeError, ValueError) as exc:
                res = exc
        return res, call, err.getvalue()

    def test_falls_back_on_quota_only(self):
        ok = {"text": '{"terms": []}'}
        res, call, err = self.generate([RuntimeError(LIMIT), ok])
        self.assertEqual((res["llm"], res["model"]), ("claude", SONNET))
        self.assertEqual(call.call_args.kwargs, {"effort": "high"})
        self.assertIn(f"[auto-glossary] candidate gemini:{GEMINI} unavailable", err)
        self.assertIn("trying next candidate", err)
        for failure in (RuntimeError("agy exited 1: crash"), {"text": "no json"}):
            res, call, _ = self.generate([failure, ok])
            self.assertIsInstance(res, Exception)
            self.assertEqual(call.call_count, 1)
        res, call, _ = self.generate([RuntimeError(LIMIT), RuntimeError(LIMIT)])
        self.assertIsInstance(res, RuntimeError)
        res, call, _ = self.generate([RuntimeError(LIMIT), ok], model=GEMINI)  # a model named on the CLI is pinned
        self.assertIsInstance(res, RuntimeError)
        self.assertEqual(call.call_count, 1)


class MathFallbackTest(_Tmp):
    def setUp(self):
        super().setUp()
        self.paper = test_audit_math.make_paper(self.root).resolve()
        self.calls: list[tuple] = []

    def vision(self, blocked=(), error=LIMIT, after=0):
        read = test_audit_math.mock_vision("x_i")

        def call(model, system, content, **options):
            self.calls.append((model, options.get("effort")))
            if model in blocked and len(self.calls) > after:
                raise RuntimeError(error)
            return read(model, system, content)
        return call

    def audit(self, vision, **kw):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            report = am.audit_math(self.paper, vision=vision, compiler=lambda *a: set(), workers=2, **kw)
        return report, err.getvalue()

    def test_switches_before_the_first_successful_call(self):
        st = models(audit_math=[f"{OPUS}@high", HAIKU, SONNET])
        report, err = self.audit(self.vision({OPUS}), settings=st)
        self.assertTrue(report["passed"], report["unresolved"])
        self.assertEqual(report["model"], SONNET)
        self.assertEqual(self.calls[0], (OPUS, "high"))
        self.assertEqual(set(self.calls[1:]), {(SONNET, None)})  # one probe on Opus; Haiku is never called
        self.assertIn("[audit-math] candidate", err)
        self.assertEqual(json.loads((self.paper / "meta/math_audit.json").read_text(encoding="utf-8"))["model"], SONNET)

    def test_never_switches_in_the_middle_or_on_other_errors(self):
        st = models(audit_math=[OPUS, SONNET])
        for vision in (self.vision({OPUS}, after=1), self.vision({OPUS}, error="claude exited 1: crash")):
            self.calls.clear()
            report, _ = self.audit(vision, settings=st)
            self.assertFalse(report["passed"])
            self.assertEqual({m for m, _ in self.calls}, {OPUS})

    def test_pinned_lightweight_and_exhausted(self):
        st = models(audit_math=[OPUS, SONNET])
        report, _ = self.audit(self.vision({OPUS}), model=OPUS, settings=st)
        self.assertFalse(report["passed"])
        self.assertEqual({m for m, _ in self.calls}, {OPUS})
        report, _ = self.audit(self.vision({OPUS, SONNET}), settings=st)
        self.assertFalse(report["passed"])
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "lightweight"):
            self.audit(self.vision(), settings=models(audit_math=[HAIKU, "claude-3-haiku"]))
        self.assertEqual(self.calls, [])

    def test_cli_keeps_the_candidates_and_effort(self):
        env = self.settings_file({"models": {"audit_math": [OPUS, SONNET]}})
        with mock.patch.dict("os.environ", env), mock.patch("audit_math.audit_math", return_value={"passed": True}) as run, \
                mock.patch("paper_ja.configure_utf8_stdio"), mock.patch("audit_math.configure_utf8_stdio"), \
                contextlib.redirect_stdout(io.StringIO()):
            paper_ja.main(["audit-math", str(self.paper), "--effort", "max"])
            paper_ja.main(["audit-math", str(self.paper), "--model", OPUS])
        first, second = (c.kwargs for c in run.call_args_list)
        self.assertEqual((first["model"], first["effort"]), (None, "max"))
        self.assertEqual((second["model"], second["effort"]), (OPUS, None))

    def test_auto_fill(self):
        draft = self.root / "draft"
        draft.mkdir()
        count = am.BATCH_ITEMS + 5
        for name, data in (
            ("summary.v2.json", {"source_pdf": str(self.paper / "source.pdf")}),
            ("blocks.json", [{"id": "b0001", "page": 1, "kind": "paragraph", "text": "text"}]),
            ("structure.blocks.json", {"version": 1, "blocks": {}}),
            ("math-candidates.v2.json", {f"c{i:04d}": {"raw": "x", "signature": str(i), "auto_latex": None,
                                                      "is_display": False, "occurrences": [{"block": "b0001", "page": 1}]}
                                        for i in range(count)}),
        ):
            (draft / name).write_text(json.dumps(data), encoding="utf-8")

        def vision(model, system, content, **options):
            self.calls.append((model, options.get("effort")))
            if model == OPUS:
                raise RuntimeError(LIMIT)
            items = json.loads(content[-1]["text"].split("Items:\n", 1)[1])
            return json.dumps([{"id": it["id"], "action": "math", "latex": "x"} for it in items]), {}

        with contextlib.redirect_stderr(io.StringIO()) as err:
            res = am.auto_fill_draft(draft, vision=vision, settings=models(auto_fill=[OPUS, f"{SONNET}@low"]))
        self.assertEqual((res["filled_inline"], res["remaining_inline"]), (count, 0))
        self.assertNotIn("call_errors", res)
        self.assertEqual(self.calls, [(OPUS, None), (SONNET, "low"), (SONNET, "low")])
        self.assertIn("[auto-fill] candidate", err.getvalue())


class AuditFallbackTest(_Tmp):
    def setUp(self):
        super().setUp()
        test_audit_paper.make_paper(self.root)
        self.ja = self.root / "ja/parts/01-intro.ja.txt"

    def run_audit(self, stages, *argv, blocked=(), error=LIMIT, mode="cross"):
        """(exit code, probes, models used after the probes, stderr)"""
        env = self.settings_file({"default_audit_mode": mode, "models": stages})
        probes, used = [], set()

        def call(backend, system, user, model=None, timeout=600, **options):
            entry = (backend, model, options.get("effort"))
            probes.append(entry) if user == "Items:\n[]" else used.add(entry)
            if (backend, model) in blocked:
                raise RuntimeError(error)
            return {**test_audit_paper.mock_llm()(system, user), "resolved_model": model}

        with mock.patch.dict("os.environ", env), mock.patch("audit_paper.detect_available_llms", return_value=ALL_CLIS), \
                mock.patch("audit_paper.call_llm", side_effect=call), mock.patch("paper_ja.configure_utf8_stdio"), \
                mock.patch("audit_paper.configure_utf8_stdio"), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = paper_ja.main(["audit", str(self.root), *argv])
        return code, probes, used, err.getvalue()

    def stamp(self):
        return json.loads((self.root / "meta/audit.json").read_text(encoding="utf-8"))

    def test_verifier_falls_back_to_another_vendor(self):
        stages = {"audit_primary": f"claude:{OPUS}@high",
                  "audit_verifier": [f"gemini:{GEMINI}", f"claude:{SONNET}", "gemini:gemini-4-flash", f"codex:{GPT}@xhigh"]}
        code, probes, used, err = self.run_audit(stages, "--stamp", blocked={("gemini", GEMINI)})
        self.assertEqual(code, 0, err)
        self.assertEqual(probes, [("claude", OPUS, "high"), ("gemini", GEMINI, None), ("codex", GPT, "xhigh")])
        self.assertEqual(used, {("claude", OPUS, "high"), ("codex", GPT, "xhigh")})
        self.assertIn("trying next candidate", err)
        self.assertEqual((self.stamp()["trust_level"], self.stamp()["verifier_model"]), ("high", GPT))

    def test_primary_fallback_changes_the_allowed_verifiers(self):
        stages = {"audit_primary": [f"claude:{OPUS}", f"claude:{HAIKU}", f"gemini:{GEMINI}"],
                  "audit_verifier": [f"gemini:{GEMINI}", f"codex:{GPT}"]}
        code, probes, used, err = self.run_audit(stages, "--stamp", blocked={("claude", OPUS)})
        self.assertEqual(code, 0, err)
        self.assertEqual([p[:2] for p in probes], [("claude", OPUS), ("gemini", GEMINI), ("codex", GPT)])
        self.assertEqual({u[0] for u in used}, {"gemini", "codex"})

    def test_verifier_failure_backtracks_to_next_primary_pair(self):
        stages = {"audit_primary": [f"claude:{OPUS}@high", f"codex:{GPT}"],
                  "audit_verifier": [f"gemini:{GEMINI}", f"claude:{OPUS}@high"]}
        code, probes, used, err = self.run_audit(stages, "--stamp", blocked={("gemini", GEMINI)})
        self.assertEqual(code, 0, err)
        self.assertEqual([p[:2] for p in probes], [("claude", OPUS), ("gemini", GEMINI), ("codex", GPT)])
        self.assertEqual(used, {("codex", GPT, None), ("claude", OPUS, "high")})
        self.assertEqual((self.stamp()["trust_level"], self.stamp()["primary_model"], self.stamp()["verifier_model"]),
                         ("high", GPT, OPUS))

    def test_stops_instead_of_degrading(self):
        before = self.ja.read_text(encoding="utf-8")
        same_or_light = [f"gemini:{GEMINI}", f"claude:{SONNET}", "codex:gpt-6-luna"]
        for primary, verifier, blocked, probed in (
            ([f"claude:{OPUS}"], same_or_light, {("gemini", GEMINI)}, ["claude", "gemini"]),
            ([f"claude:{OPUS}", f"claude:{HAIKU}"], [f"gemini:{GEMINI}"], {("claude", OPUS)}, ["claude"]),
            ([f"claude:{OPUS}", f"gemini:{GEMINI}"], [f"gemini:{GEMINI}"], {("claude", OPUS)}, ["claude"]),
        ):
            code, probes, used, err = self.run_audit({"audit_primary": primary, "audit_verifier": verifier}, "--stamp",
                                                     blocked=blocked)
            self.assertEqual((code, [p[0] for p in probes], used), (1, probed, set()), err)
            self.assertIn("preflight failed before editing files", err)
        self.assertIn("not tried: gemini:", err)
        # Errors other than quota or login do not switch models.
        code, probes, used, _ = self.run_audit(
            {"audit_primary": [f"claude:{OPUS}", f"codex:{GPT}"], "audit_verifier": f"gemini:{GEMINI}"},
            blocked={("claude", OPUS)}, error="claude exited 1: crash")
        self.assertEqual((code, len(probes), used), (1, 1, set()))
        self.assertEqual(self.ja.read_text(encoding="utf-8"), before)
        self.assertFalse((self.root / "meta/audit.json").exists())

    def test_emit_verify(self):
        stages = {"audit_primary": [f"claude:{OPUS}", f"claude:{HAIKU}", f"codex:{GPT}"]}
        code, probes, _, err = self.run_audit(stages, "--emit-verify", blocked={("claude", OPUS)})
        self.assertEqual((code, [p[1] for p in probes]), (0, [OPUS, GPT]), err)
        state = json.loads((self.root / "_scratch/audit-pack/verify_state.json").read_text(encoding="utf-8"))
        self.assertEqual((state["primary_llm"], state["primary_model"]), ("codex", GPT))
        code, probes, _, _ = self.run_audit({"audit_primary": stages["audit_primary"][:2]}, "--emit-verify",
                                            blocked={("claude", OPUS)})
        self.assertEqual((code, len(probes)), (1, 1))

    def test_cli_model_is_pinned_and_effort_forwarded(self):
        stages = {"audit_primary": [f"claude:{OPUS}@high", f"codex:{GPT}"], "audit_verifier": f"gemini:{GEMINI}"}
        code, probes, _, _ = self.run_audit(stages, "--llm", "claude", "--model", OPUS, blocked={("claude", OPUS)})
        self.assertEqual((code, len(probes)), (1, 1))
        code, probes, _, err = self.run_audit(stages, "--effort", "low", "--verifier-effort", "max")
        self.assertEqual((code, probes), (0, [("claude", OPUS, "low"), ("gemini", GEMINI, "max")]), err)

    def test_mode_with_candidate_lists(self):
        def resolve(mode, primary, verifier):
            with mock.patch("audit_paper.detect_available_llms", return_value=ALL_CLIS):
                return ap.resolve_audit_candidates(None, None, None, None, mode,
                                                   settings=models(audit_primary=primary, audit_verifier=verifier))
        # A same-vendor entry before a cross-vendor one does not weaken `auto` to `single`.
        mode, primaries, _ = resolve("auto", f"claude:{OPUS}", [f"claude:{SONNET}", f"gemini:{GEMINI}"])
        self.assertEqual((mode, primaries[0]["verifiers"]), ("cross", [cand("gemini", GEMINI)]))
        mode, primaries, _ = resolve("single", f"claude:{OPUS}@high", [f"gemini:{GEMINI}@low", f"claude:{SONNET}"])
        self.assertEqual((mode, primaries[0]["verifiers"]), ("single", [cand("claude", SONNET)]))
        mode, primaries, _ = resolve("single", f"claude:{OPUS}@high", f"gemini:{GEMINI}@low")
        self.assertEqual((mode, primaries[0]["verifiers"]), ("single", [cand("claude", OPUS, "high")]))
        with self.assertRaisesRegex(ValueError, "same vendor"):
            resolve("cross", f"claude:{OPUS}", [f"claude:{SONNET}"])


class DoctorCandidatesTest(_Tmp):
    def report(self, stages, logged_out=()):
        llms = {**ALL_CLIS, "unauthenticated": [{"cli": c, "hint": f"{c} login"} for c in logged_out]}
        with mock.patch.dict("os.environ", self.settings_file({"default_audit_mode": "cross", "models": stages})), \
                mock.patch("doctor.shutil.which", side_effect=lambda n: f"/bin/{n}"):
            report = doctor_report(llms)
        return report["models"], doctor.format_table(report)

    def test_shows_effort_fallbacks_and_warns_only_when_nothing_is_left(self):
        stages = {"audit_primary": f"claude:{OPUS}@high", "audit_verifier": [f"gemini:{GEMINI}", f"codex:{GPT}"]}
        info, table = self.report(stages, ["agy"])
        self.assertIn(f"audit_primary=claude:{OPUS}@high (pinned)", table)
        self.assertIn(f"audit_verifier=gemini:{GEMINI} (pinned) (+1 fallback)", table)
        self.assertEqual(info["warnings"], [])
        info, _ = self.report(stages, ["agy", "codex"])
        self.assertEqual(len(info["warnings"]), 1)
        self.assertIn("audit_verifier: no configured candidate is usable", info["warnings"][0])
        # Same-vendor fallback (`claude`) does not count when primary can only be `claude` in cross mode.
        info_same, _ = self.report({"audit_primary": f"claude:{OPUS}", "audit_verifier": [f"gemini:{GEMINI}", f"claude:{OPUS}"]}, ["agy"])
        self.assertEqual(info_same["stages"]["audit_verifier"]["fallbacks"], 0)
        self.assertTrue(any("audit_verifier: no configured candidate is usable" in w for w in info_same["warnings"]))


class StageRequirementsTest(_Tmp):
    def test_shipped_with_the_skill_and_consistent_with_the_code(self):
        with contextlib.redirect_stdout(io.StringIO()):
            install_skill.sync_skill(self.root / "skill")
        req = json.loads((self.root / "skill/references/stage-requirements.json").read_text(encoding="utf-8"))
        self.assertEqual((req["schema_version"], req["skill"]), (1, "paper-ja"))
        self.assertEqual(tuple(req["stages"]), pc.MODEL_STAGES)
        for name, stage in req["stages"].items():
            self.assertEqual(stage["require_vision"], name in pc.VISION_CLAUDE_STAGES)
            self.assertLessEqual(set(stage["direct_cli_llms"]), set(pc.KNOWN_LLM_BACKENDS))
        self.assertEqual(req["stages"]["audit_verifier"]["not_company_of"], "audit_primary")


if __name__ == "__main__":
    unittest.main()
