"""Permission labels must not confuse live state, profiles and defaults."""

import contextlib
import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import importlib.util

_RUNTIME = Path(__file__).resolve().parents[1] / "agy/token_statusline.py"
_SPEC = importlib.util.spec_from_file_location("tmux_tree_agy_statusline", _RUNTIME)
statusline = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(statusline)


class Permissions(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.settings = self.root / "settings.json"

    def configure(self, **settings):
        self.settings.write_text(json.dumps(settings))

    def test_profiles_do_not_share_permission_defaults(self):
        other = self.root / "other"
        other.mkdir()
        (other / "settings.json").write_text('{"toolPermission":"strict"}')
        self.configure(autoExecutionPolicy="always-proceed")
        first = {"transcript_path": str(self.root / "brain/session/logs/transcript.jsonl")}
        second = {"transcript_path": str(other / "brain/session/logs/transcript.jsonl")}
        self.assertIn("Full permission (config)", statusline.format_permissions(first))
        self.assertIn("Ask for every tool (config)", statusline.format_permissions(second))
        self.assertEqual(statusline.format_permissions({}), "🔐 Permissions unknown")

    def test_current_key_takes_precedence_and_live_state_is_separate(self):
        self.configure(toolPermission="request-review", autoExecutionPolicy="always-proceed")
        rendered = statusline.format_permissions({
            "cycle_mode": "auto", "sandbox": {"enabled": True}, "tool_confirmation_pending": True,
        }, self.settings)
        self.assertIn("Ask for approval (config)", rendered)
        self.assertIn("Auto · Sandbox on · Awaiting approval", rendered)
        self.assertNotIn("Full permission", rendered)

    def test_legacy_default_brain_path_maps_to_cli_settings(self):
        profile = self.root / "antigravity-cli"
        profile.mkdir()
        (profile / "settings.json").write_text('{"autoExecutionPolicy":"always-proceed"}')
        data = {"transcript_path": str(self.root / "antigravity/brain/session/logs/transcript.jsonl")}
        self.assertIn("Full permission (config)", statusline.format_permissions(data))

    def test_missing_invalid_and_unknown_configuration_is_not_full_access(self):
        for raw in ('{', 'null', '[]', '{"toolPermission":[]}', '{"toolPermission":"new-mode"}'):
            with self.subTest(raw=raw):
                self.settings.write_text(raw)
                rendered = statusline.format_permissions({}, self.settings)
                self.assertIn("Permissions unknown", rendered)
                self.assertNotIn("Full permission", rendered)
        self.settings.unlink()
        self.assertIn("Permissions unknown", statusline.format_permissions({}, self.settings))

    def test_configured_defaults_and_execution_modes(self):
        for policy, label in (
            ("request-review", "Ask for approval"), ("strict", "Ask for every tool"),
            ("proceed-in-sandbox", "Proceed in sandbox"), ("always-proceed", "Full permission"),
        ):
            self.configure(toolPermission=policy)
            self.assertIn(label + " (config)", statusline.format_permissions({}, self.settings))
        self.configure()
        self.assertIn("Ask for approval (config)", statusline.format_permissions({}, self.settings))
        self.assertIn("Plan · Sandbox off", statusline.format_permissions(
            {"cycle_mode": "plan", "sandbox": {"enabled": False}}, self.settings))

    def test_new_session_keeps_token_output_and_explicit_profile(self):
        self.configure(autoExecutionPolicy="always-proceed")
        data = {"session_id": "synthetic-new-session", "model": {"display_name": "Example model"},
                "cycle_mode": "accept-edits", "sandbox": {"enabled": False}}
        output = io.StringIO()
        with patch("sys.argv", ["statusline", "--settings", str(self.settings)]), \
                patch("sys.stdin", io.StringIO(json.dumps(data))), contextlib.redirect_stdout(output):
            statusline.main()
        result = output.getvalue()
        self.assertIn("Example model", result)
        self.assertIn("Full permission (config) · Accept edits · Sandbox off", result)
        self.assertIn("Out:0", result)
        self.assertIn("~$0.0000", result)

    def test_explicit_profile_reads_its_own_transcript(self):
        primary = self.root / "antigravity-cli"
        secondary = self.root / "antigravity-cli3"
        relative = Path("brain/session/.system_generated/logs/transcript.jsonl")
        legacy = self.root / "antigravity" / relative
        legacy.parent.mkdir(parents=True)
        legacy.touch()
        data = {"transcript_path": str(legacy)}
        self.assertEqual(statusline.resolve_transcript_path(data, "session", primary / "settings.json"), str(legacy))
        settings = secondary / "settings.json"
        self.assertEqual(statusline.resolve_transcript_path(data, "session", settings), "")
        own = secondary / relative
        own.parent.mkdir(parents=True)
        own.touch()
        self.assertTrue(own.samefile(statusline.resolve_transcript_path(data, "session", settings)))


class QuotaFormatting(unittest.TestCase):
    def setUp(self):
        self.sample_quota = {
            "gemini-weekly": {
                "remaining_fraction": 0.983,
                "reset_time": "2026-12-15T03:39:53Z",
                "reset_in_seconds": 597600,
            },
            "gemini-5h": {
                "remaining_fraction": 0.932,
                "reset_time": "2026-12-08T08:39:53Z",
                "reset_in_seconds": 11520,
            },
            "3p-weekly": {
                "remaining_fraction": 0.198,
                "reset_time": "2026-12-10T01:58:52Z",
                "reset_in_seconds": 158400,
            },
            "3p-5h": {
                "remaining_fraction": 1.0,
                "reset_time": "1970-01-01T00:00:00Z",
            },
        }

    def test_gemini_and_orchestrator_select_gemini_buckets(self):
        for model in ("Gemini 4 Carbon (High)", "Orchestrator (Neon)", ""):
            with self.subTest(model=model):
                data = {"model": {"display_name": model}, "quota": self.sample_quota}
                self.assertEqual(statusline.format_quota(data), "🔋 5h 93% (↻3h12m) · 7d 98% (↻6d22h) left")

    def test_third_party_models_select_3p_buckets(self):
        for model in ("Claude Opus 5.5", "Claude Sonnet 5.5", "GPT-4o", "o3-mini"):
            with self.subTest(model=model):
                data = {"model": {"display_name": model}, "quota": self.sample_quota}
                self.assertEqual(statusline.format_quota(data), "🔋 5h 100% · 7d 20% (↻1d20h) left")

    def test_does_not_misreport_opposite_pool_when_target_missing(self):
        gemini_only = {"gemini-5h": {"remaining_fraction": 0.9}, "gemini-weekly": {"remaining_fraction": 0.8}}
        self.assertEqual(
            statusline.format_quota({"model": "Claude Sonnet 5.5", "quota": gemini_only}),
            "",
        )

    def test_zero_and_sub_percent_and_omitempty_zero(self):
        data = {
            "model": "Gemini 4 Neon",
            "quota": {
                # Go omitempty omits remaining_fraction when 0.0
                "gemini-5h": {"reset_time": "2026-12-08T08:39:53Z", "reset_in_seconds": 3600},
                "gemini-weekly": {"remaining_fraction": 0.004, "reset_time": "2026-12-15T03:39:53Z"},
            },
        }
        now = datetime.datetime(2026, 12, 9, 15, 24, 53, tzinfo=datetime.timezone.utc)
        self.assertEqual(statusline.format_quota(data, now=now), "🔋 5h 0% (↻1h) · 7d <1% (↻5d12h15m) left")

    def test_reset_duration_variants_and_iso_fallback(self):
        now = datetime.datetime(2026, 12, 9, 8, 0, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(statusline._format_reset_duration(45), "<1m")
        self.assertEqual(statusline._format_reset_duration(2700), "45m")
        self.assertEqual(statusline._format_reset_duration(86400), "1d")
        self.assertEqual(statusline._format_reset_duration(86460), "1d0h1m")

        # RFC3339Nano UTC + timezone-offset ISO fallback + gemini-7d key alias
        data = {
            "model": "Gemini 4 Carbon",
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.5, "reset_time": "2026-12-09T10:30:00.123456789Z"},
                "gemini-7d": {"remaining_fraction": 0.8, "reset_time": "2026-12-10T02:30:00-08:00"},
            },
        }
        self.assertEqual(statusline.format_quota(data, now=now), "🔋 5h 50% (↻2h30m) · 7d 80% (↻1d2h30m) left")

        # Expired reset_time in the past omits reset countdown cleanly
        expired = {
            "model": "Gemini 4 Carbon",
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.9, "reset_time": "2026-12-09T07:59:00Z"},
            },
        }
        self.assertEqual(statusline.format_quota(expired, now=now), "🔋 5h 90% left")

    def test_disabled_or_missing_quota_omitted_cleanly(self):
        self.assertEqual(statusline.format_quota({}), "")
        self.assertEqual(
            statusline.format_quota({
                "model": "Gemini 4 Carbon",
                "quota": {
                    "gemini-5h": {"remaining_fraction": 0.5, "disabled": True},
                    "gemini-weekly": {"remaining_fraction": 0.75},
                },
            }),
            "🔋 7d 75% left",
        )

    def test_main_includes_quota_segment_in_statusline(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        settings = Path(temporary.name) / "settings.json"
        settings.write_text('{"autoExecutionPolicy":"always-proceed"}')
        data = {
            "session_id": "synthetic-quota-session",
            "model": {"display_name": "Gemini 4 Carbon (High)", "effort": "High"},
            "context_window": {"remaining_percentage": 92, "context_window_size": 1000000},
            "quota": self.sample_quota,
            "cycle_mode": "auto",
            "sandbox": {"enabled": True},
        }
        output = io.StringIO()
        with patch("sys.argv", ["statusline", "--settings", str(settings)]), \
                patch("sys.stdin", io.StringIO(json.dumps(data))), contextlib.redirect_stdout(output):
            statusline.main()
        result = output.getvalue().strip()
        lines = result.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(
            lines[0],
            "🤖 Gemini 4 Carbon · High | 🧠 Ctx 92% left (920.0k) | 🔓 Full permission (config) · Auto · Sandbox on",
        )
        self.assertTrue(lines[1].startswith("🔋 5h 93% (↻3h12m) · 7d 98% (↻6d22h) left | 🪙 Out:0"))


class CostAndBranchAccounting(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agy-accounting-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_model_changes_and_historical_rates_remain_per_step(self):
        transcript = self.root / "transcript.jsonl"
        rows = [
            {"type": "PLANNER_RESPONSE", "created_at": "2026-11-30T10:00:00Z",
             "input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 10},
            {"type": "USER_INPUT", "content": "The user changed setting `Model Selection` from Gemini 4 Carbon to Claude Sonnet 5.5. No need to reply."},
            {"type": "PLANNER_RESPONSE", "created_at": "2026-12-02T10:00:00Z",
             "input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 10},
            {"type": "PLANNER_RESPONSE", "model": "Gemini 4 Argon", "created_at": "2026-12-02T10:01:00Z",
             "input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 10},
        ]
        transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n{invalid\n")
        uncached, cached, output, cost = statusline.read_transcript_with_model_tracking(str(transcript), "Gemini 4 Carbon")
        self.assertEqual((uncached, cached, output), (300, 60, 30))
        self.assertAlmostEqual(cost, (302 + 456 + 604) / 1_000_000)

    def test_subagent_traversal_deduplicates_cycles_and_excludes_independent_forks(self):
        brain = self.root / "brain"
        transcript = brain / "main/.system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        for parent, child in (("main", "child"), ("child", "grandchild"), ("main", "grandchild"), ("grandchild", "main")):
            metadata = brain / parent / ".system_generated/subagents" / (child + ".json")
            metadata.parent.mkdir(parents=True, exist_ok=True)
            metadata.write_text(json.dumps({"conversationId": child}))
        (brain / "independent-fork").mkdir()
        found = statusline.find_subagents(str(transcript))
        self.assertEqual({conversation for conversation, _ in found}, {"child", "grandchild"})
        self.assertEqual(len(found), 2)

    def test_monitor_estimates_keep_btw_parent_scope_and_ignore_other_conversations(self):
        main = "11111111-1111-1111-1111-111111111111"
        other = "22222222-2222-2222-2222-222222222222"
        btw = "33333333-3333-3333-3333-333333333333"
        transcript = self.root / "profile/brain" / main / ".system_generated/logs/transcript.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.touch()
        log = self.root / "profile/log/cli-20261130_synthetic.log"
        log.parent.mkdir()
        log.write_text(
            f"conversation {main}\n"
            "I1130 LLM Monitor first: Trajectory formatted, length: 2900\n"
            "LLM Monitor first: Calling LLM (model: MODEL_TIER_FLASH)\n"
            f"btw side question {btw} ended after 1s\n"
            f"conversation {btw}\n"
            "I0101 LLM Monitor second: Trajectory formatted, length: 2900\n"
            "LLM Monitor second: Calling LLM (model: MODEL_TIER_FLASH)\n"
            f"conversation {other}\n"
            "I0101 LLM Monitor unrelated: Trajectory formatted, length: 2900\n"
            "LLM Monitor unrelated: Calling LLM (model: MODEL_TIER_FLASH)\n"
        )
        count, cost, btw_count = statusline.estimate_monitor_cost(str(transcript), {main})
        self.assertEqual((count, btw_count), (2, 1))
        self.assertAlmostEqual(cost, (5700 * 0.75 + 200 * 3.75 + 5700 * 1.50 + 200 * 7.50) / 1_000_000)


if __name__ == "__main__":
    unittest.main()
