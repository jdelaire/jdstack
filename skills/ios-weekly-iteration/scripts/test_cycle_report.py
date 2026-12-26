import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cycle_report import collect


START = "2026-12-05T00:00:00Z"
EARLY = "2026-12-04T23:59:59Z"
FIRST = "2026-12-05T00:01:00Z"
SECOND = "2026-12-05T00:02:00Z"
END = "2026-12-05T00:03:00Z"


def claude(message_id, at, output, agent_id=None, model="claude-opus-5-5"):
    return {
        "type": "assistant",
        "timestamp": at,
        "sessionId": "claude-parent",
        "agentId": agent_id,
        "message": {
            "id": message_id,
            "model": model,
            "usage": {
                "input_tokens": 2,
                "cache_creation_input_tokens": 18,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": 11,
                    "ephemeral_5m_input_tokens": 7,
                },
                "cache_read_input_tokens": 23,
                "output_tokens": output,
            },
        },
    }


def codex_usage(at, response_id, input_tokens, cached, output, turn_id="turn-1"):
    return {
        "type": "token_usage_record",
        "timestamp": at,
        "payload": {
            "response_id": response_id,
            "turn_id": turn_id,
            "usage": {
                "input_tokens": input_tokens,
                "cached_input_tokens": cached,
                "output_tokens": output,
                "reasoning_output_tokens": 3,
            },
        },
    }


def codex_message(role, content):
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": role, "content": [{"text": content}]},
    }


def codex_total(at, input_tokens, cached, output):
    usage = codex_usage(at, "", input_tokens, cached, output)["payload"]["usage"]
    return {
        "type": "event_msg",
        "timestamp": at,
        "payload": {"type": "token_count", "info": {"total_token_usage": usage}},
    }


class CycleReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.checkpoint = self.root / "active.json"
        self.prices = self.root / "prices.json"
        self.claude_root = self.root / "claude"
        self.codex_active = self.root / "sessions"
        self.codex_archive = self.root / "archived_sessions"
        self.state = {
            "cycle_id": "c1",
            "started_by": {"at": START},
            "app": {"name": "AnimAtlas", "version": "1.10.0"},
            "phase": "development",
            "phase_history": [
                {"phase": "backlog", "entered_at": START, "exited_at": SECOND},
                {"phase": "development", "entered_at": SECOND, "exited_at": None},
            ],
            "agents": [],
        }
        self.prices.write_text(json.dumps({
            "as_of": "2026-12-05",
            "models": {
                "claude-opus-5-5": {"input": 4, "output": 20, "cache_read": 0.2, "cache_write": 5},
                "gpt-6.2-sol": {"input": 2, "output": 10, "cache_read": 0.1, "cache_write": 2.5},
            },
        }))

    def test_unknown_price_requires_refresh_before_overwriting_report(self):
        self.add_claude(claude("m", FIRST, 10, model="claude-new"))
        self.checkpoint.write_text(json.dumps(self.state))
        out = self.root / "report.json"
        out.write_text("original")
        command = [
            sys.executable, str(Path(__file__).with_name("cycle_report.py")),
            "--checkpoint", self.checkpoint, "--repo", self.root, "--prices", self.prices,
            "--claude-root", self.claude_root, "--codex-root", self.codex_active, "--out", out,
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("claude-new", result.stderr)
        self.assertEqual(out.read_text(), "original")
        subprocess.run([*command, "--allow-unpriced"], check=True)
        self.assertIsNone(json.loads(out.read_text())["totals"]["cost_usd"])
        prices = json.loads(self.prices.read_text())
        prices["models"]["claude-new"] = prices["models"]["claude-opus-5-5"]
        self.prices.write_text(json.dumps(prices))
        subprocess.run(command, check=True)
        self.assertGreater(json.loads(out.read_text())["totals"]["cost_usd"], 0)

    def write_log(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def add_claude(self, *rows, **agent):
        self.state["agents"].append({"kind": "claude-main", "session_id": "claude-parent", **agent})
        if rows:
            self.write_log(self.claude_root / "claude-parent.jsonl", *rows)

    def write_codex(self, file, session_id, *rows, prompt="Work\nCycle: c1",
                    started_at=START, thread_source=None):
        self.write_log(
            file,
            {"type": "session_meta", "timestamp": started_at,
             "payload": {"id": session_id, "thread_source": thread_source}},
            {"type": "turn_context", "payload": {"turn_id": "turn-1", "model": "gpt-6.2-sol", "effort": "high"}},
            codex_message("user", "Injected T3 context"),
            codex_message("user", prompt),
            codex_message("assistant", "First reply"),
            *rows,
        )

    def report(self, now=END):
        self.checkpoint.write_text(json.dumps(self.state))
        return collect(
            str(self.checkpoint), str(self.root), str(self.claude_root),
            [str(self.codex_active), str(self.codex_archive)], str(self.prices), now,
        )

    def test_claude_usage_sums_in_window_and_keeps_final_snapshot(self):
        self.add_claude(
            claude("before", EARLY, 300),
            claude("one", FIRST, 4),
            claude("one", FIRST, 381),
            claude("one", FIRST, 5),
            claude("two", SECOND, 100),
        )
        tokens = self.report()["agents"][0]["tokens"]
        self.assertEqual(tokens, {
            "input": 4, "cache_write": 36, "cache_write_1h": 22,
            "cache_write_5m": 14, "cache_read": 46, "output": 481,
        })

    def test_codex_session_found_by_cycle_line_in_archive(self):
        self.state["agents"].append({"kind": "codex"})
        self.write_codex(
            self.codex_archive / "rollout-archived.jsonl", "archive",
            codex_usage(FIRST, "resp-1", 90, 40, 18),
            codex_usage(FIRST, "resp-1", 90, 40, 18),
            codex_usage(SECOND, "resp-2", 110, 60, 22),
            codex_total(SECOND, 200, 100, 40),
        )
        agent = self.report()["agents"][0]
        self.assertEqual(agent["tokens"]["input"], 100)
        self.assertEqual(agent["tokens"]["cache_read"], 100)
        self.assertEqual(agent["tokens"]["output"], 40)
        self.assertEqual((agent["model"], agent["effort"]), ("gpt-6.2-sol", "high"))

    def test_codex_usage_outside_window_excluded(self):
        self.state["agents"].append({"kind": "codex", "codex_session_id": "reuse"})
        self.write_codex(
            self.codex_active / "rollout-reuse.jsonl", "reuse",
            codex_usage(EARLY, "resp-1", 800, 400, 160),
            codex_usage(FIRST, "resp-2", 110, 60, 22),
            codex_usage(END, "resp-3", 110, 30, 19),
            prompt="Old prompt for unrelated work",
        )
        self.state["report"] = {"cutoff_at": SECOND}
        agent = self.report()["agents"][0]
        self.assertEqual(agent["tokens"]["input"], 50)
        self.assertEqual(agent["tokens"]["output"], 22)

    def test_codex_cumulative_usage_subtracts_pre_cycle_baseline(self):
        self.state["agents"].append({"kind": "codex"})
        self.write_codex(
            self.codex_active / "rollout-legacy.jsonl", "legacy",
            codex_total(EARLY, 400, 160, 100),
            codex_total(FIRST, 560, 280, 130),
            codex_total(FIRST, 560, 280, 130),
            codex_total(SECOND, 690, 320, 155),
        )
        agent = self.report()["agents"][0]
        self.assertEqual(agent["tokens"]["input"], 130)
        self.assertEqual(agent["tokens"]["cache_read"], 160)
        self.assertEqual(agent["tokens"]["output"], 55)

    def test_codex_explicit_id_reserves_rollout_before_prompt_matching(self):
        self.state["agents"] = [{"kind": "codex"}, {"kind": "codex", "codex_session_id": "chosen"}]
        self.write_codex(
            self.codex_active / "rollout-chosen.jsonl", "chosen",
            codex_usage(FIRST, "resp-1", 90, 40, 18),
        )
        agents = self.report()["agents"]
        self.assertIsNone(agents[0]["tokens"])
        self.assertEqual(agents[1]["tokens"]["input"], 50)

    def test_codex_matches_distinct_prompts_and_uses_each_turns_rate(self):
        self.state["agents"] = [
            {"kind": "codex", "session_match": "Develop search"},
            {"kind": "codex", "session_match": "Review capture"},
        ]
        self.write_codex(
            self.codex_archive / "rollout-a-review.jsonl", "review",
            codex_usage(FIRST, "resp-1", 100, 0, 10), prompt="Review capture\nCycle: c1",
        )
        self.write_codex(
            self.codex_active / "rollout-z-search.jsonl", "search",
            codex_usage(FIRST, "resp-2", 100, 0, 10),
            {"type": "turn_context", "payload": {"turn_id": "turn-2", "model": "unpriced", "effort": "low"}},
            codex_usage(SECOND, "resp-3", 200, 0, 20, "turn-2"),
            prompt="Develop search\nCycle: c1",
        )
        search, review = self.report()["agents"]
        self.assertEqual(search["tokens"]["input"], 300)
        self.assertEqual(review["tokens"]["input"], 100)
        self.assertEqual((search["model"], search["effort"]), ("unpriced", "low"))
        self.assertIsNone(search["cost_usd"])

    def test_codex_breaks_cycle_prompt_ties_with_checkpoint_start(self):
        self.state["agents"] = [
            {"kind": "codex", "started_at": SECOND},
            {"kind": "codex", "started_at": FIRST},
        ]
        for session_id, start, tokens in (("a", FIRST, 20), ("z", SECOND, 30)):
            path = self.codex_active / f"rollout-{session_id}.jsonl"
            self.write_codex(path, session_id, codex_usage(start, "response", tokens, 0, 10))
            meta, *rows = map(json.loads, path.read_text().splitlines())
            meta["timestamp"] = start
            self.write_log(path, meta, *rows)
        self.assertEqual([agent["tokens"]["input"] for agent in self.report()["agents"]], [30, 20])

    def test_codex_assigns_simultaneous_delegates_to_distinct_rollouts(self):
        self.state["agents"] = [
            {"kind": "codex", "started_at": FIRST, "purpose": "Review the launch plan"},
            {"kind": "codex", "started_at": FIRST, "purpose": "Draft the release notes"},
        ]
        self.write_codex(
            self.codex_active / "rollout-closer.jsonl", "closer",
            codex_usage(SECOND, "response", 20, 0, 10),
            prompt="Cycle: c1\nDraft the release notes", started_at="2026-12-05T00:01:01Z",
        )
        self.write_codex(
            self.codex_archive / "rollout-farther.jsonl", "farther",
            codex_usage(SECOND, "response", 30, 0, 10),
            prompt="Cycle: c1\nReview the launch plan", started_at="2026-12-05T00:00:55Z",
        )
        self.assertEqual([agent["tokens"] and agent["tokens"]["input"] for agent in self.report()["agents"]],
                         [30, 20])

    def test_codex_leaves_indistinguishable_simultaneous_delegates_unassigned(self):
        self.state["agents"] = [
            {"kind": "codex", "started_at": FIRST, "purpose": "Review"},
            {"kind": "codex", "started_at": FIRST, "purpose": "Review"},
        ]
        for name, tokens in (("a", 20), ("b", 30)):
            self.write_codex(
                self.codex_active / f"rollout-{name}.jsonl", name, codex_usage(SECOND, "response", tokens, 0, 10),
                prompt="Cycle: c1\nReview", started_at="2026-12-05T00:01:00Z",
            )
        self.assertEqual([agent["tokens"] for agent in self.report()["agents"]], [None, None])

    def test_codex_reassigns_flexible_match_when_another_delegate_has_one_candidate(self):
        self.state["agents"] = [
            {"kind": "codex", "started_at": FIRST},
            {"kind": "codex", "started_at": END},
        ]
        self.write_codex(
            self.codex_active / "rollout-flexible.jsonl", "flexible",
            codex_usage(END, "response", 30, 0, 10), started_at=FIRST,
        )
        self.write_codex(
            self.codex_archive / "rollout-earlier.jsonl", "earlier",
            codex_usage(END, "response", 20, 0, 10), started_at=START,
        )
        agents = self.report()["agents"]
        self.assertEqual([agent["tokens"] and agent["tokens"]["input"] for agent in agents], [20, 30])

    def test_codex_delegate_skips_main_rollout(self):
        self.state["agents"] = [{"kind": "codex", "started_at": FIRST}]
        self.write_codex(
            self.codex_active / "rollout-main.jsonl", "main",
            codex_usage(SECOND, "response", 50, 0, 10), started_at=FIRST, thread_source="user",
        )
        self.assertIsNone(self.report()["agents"][0]["tokens"])

    def test_codex_delegate_skips_rollout_far_from_checkpoint_start(self):
        self.state["agents"] = [{"kind": "codex", "started_at": FIRST}]
        self.write_codex(
            self.codex_active / "rollout-old.jsonl", "old",
            codex_usage(SECOND, "response", 50, 0, 10), started_at="2026-12-04T23:00:00Z",
        )
        self.assertIsNone(self.report()["agents"][0]["tokens"])

    def test_claude_delegate_matches_first_prompt_and_reserves_main_transcript(self):
        def prompt(text, at=FIRST):
            return {"type": "user", "timestamp": at, "message": {"role": "user", "content": text}}

        self.add_claude(prompt("Cycle: c1\nBuild the preview"), claude("main", SECOND, 90))
        self.state["agents"].append({
            "kind": "claude-delegate", "started_at": FIRST, "session_match": "Cycle: c1 Build the preview",
        })
        self.write_log(
            self.claude_root / "delegate.jsonl",
            prompt([{"type": "text", "text": "Cycle: c1\nBuild the preview"}], "2026-12-05T00:00:55Z"),
            claude("delegate", SECOND, 18),
        )
        self.write_log(
            self.claude_root / "different-task.jsonl",
            prompt("Cycle: c1\nReview the preview"), claude("other", SECOND, 42),
        )
        self.write_log(
            self.claude_root / "later-prompt.jsonl",
            prompt("Other project"), prompt("Cycle: c1\nBuild the preview"), claude("later", SECOND, 62),
        )
        report = self.report()
        self.assertEqual([agent["tokens"] and agent["tokens"]["output"] for agent in report["agents"]], [90, 18])
        self.assertEqual(report["totals"]["sessions"], 2)
        self.assertFalse(report["totals"]["tokens_partial"])

    def test_claude_subagent_uses_agent_id_not_shared_session_id(self):
        self.add_claude(claude("same", FIRST, 9))
        for agent_id, output in (("abc", 11), ("other", 151)):
            self.write_log(
                self.claude_root / "claude-parent" / "subagents" / f"agent-{agent_id}.jsonl",
                claude("same", SECOND, output, agent_id),
            )
        self.state["agents"].append({
            "kind": "claude-subagent", "session_id": "claude-parent", "agent_id": "abc",
        })
        agents = self.report()["agents"]
        self.assertEqual([agent["tokens"]["output"] for agent in agents], [9, 11])

    def test_unknown_price_marks_partial(self):
        self.add_claude(claude("one", FIRST, 4, model="unpriced"))
        report = self.report()
        self.assertIsNone(report["agents"][0]["cost_usd"])
        self.assertIsNone(report["totals"]["cost_usd"])
        self.assertTrue(report["totals"]["cost_partial"])
        self.assertEqual(report["totals"]["tokens"]["output"], 4)

    def test_missing_session_is_null_not_zero(self):
        self.add_claude()
        report = self.report()
        self.assertIsNone(report["agents"][0]["tokens"])
        self.assertIsNone(report["totals"]["tokens"])

    def test_cost_split_by_phase(self):
        self.add_claude(claude("one", FIRST, 4), claude("two", SECOND, 10))
        report = self.report()
        per_message_input = 2 * 4 + 11 * 8 + 7 * 5 + 23 * 0.2
        for phase, output in zip(report["phases"], (4, 10)):
            self.assertAlmostEqual(phase["cost_usd"], (per_message_input + output * 20) / 1_000_000)
        self.assertFalse(report["totals"]["cost_partial"])

    def test_model_totals_follow_events_and_keep_unpriced_usage(self):
        self.add_claude(
            claude("one", FIRST, 4),
            claude("two", SECOND, 10, model="claude-fable-5-2"),
            role="main thread", purpose="cycle owner",
        )
        self.state["agents"].append({"kind": "codex", "role": "review", "purpose": "Review capture"})
        self.write_codex(
            self.codex_active / "rollout-review.jsonl", "review",
            codex_usage(SECOND, "resp-1", 90, 40, 18),
        )
        breakdown = self.report()["usage_breakdown"]
        rows = {row["model"]: row for row in breakdown["by_model"]}
        self.assertEqual(
            [(row["display_name"], row["provider"], row["tokens"]) for row in rows.values()],
            [("Sol 6.2", "Codex", 108), ("Fable 5.2", "Claude", 53), ("Opus 5.5", "Claude", 47)],
        )
        self.assertAlmostEqual(rows["gpt-6.2-sol"]["cost_usd"], 0.000284)
        self.assertIsNone(rows["claude-fable-5-2"]["cost_usd"])
        self.assertEqual(breakdown["unknown_prices"], ["claude-fable-5-2"])
        self.assertEqual(rows["claude-opus-5-5"]["work"], [
            {"role": "orchestrator", "purpose": "cycle owner"},
        ])
        self.assertEqual(rows["gpt-6.2-sol"]["delegated_tasks"], 1)
        self.assertEqual(rows["gpt-6.2-sol"]["work"], [{"role": "review", "purpose": "Review capture"}])

    def test_phase_totals_stack_providers_at_the_boundary(self):
        self.add_claude(claude("one", FIRST, 4), claude("two", SECOND, 10))
        self.state["agents"].append({"kind": "codex"})
        self.write_codex(
            self.codex_active / "rollout-build.jsonl", "build",
            codex_usage(SECOND, "resp-1", 90, 40, 18),
        )
        backlog, development = self.report()["phases"]
        self.assertEqual(backlog["usage"]["by_provider"], {"Claude": 47})
        self.assertEqual(development["usage"]["by_provider"], {"Claude": 53, "Codex": 108})
        self.assertEqual(development["usage"]["tokens"], 161)

    def test_daily_totals_use_utc_days_and_include_empty_calendar_days(self):
        self.state["started_by"]["at"] = EARLY
        end = "2026-12-07T00:00:01Z"
        self.add_claude(
            claude("early", "2026-12-05T06:59:59+07:00", 4),
            claude("late", "2026-12-06T19:00:01-05:00", 10),
        )
        days = self.report(now=end)["usage_breakdown"]["by_day"]
        self.assertEqual([(day["date"], day["tokens"]) for day in days], [
            ("2026-12-04", 47), ("2026-12-05", 0),
            ("2026-12-06", 0), ("2026-12-07", 53),
        ])

    def test_work_types_keep_missing_usage_unknown_and_count_distinct_sessions(self):
        self.add_claude(claude("main", FIRST, 4), role="main thread", purpose="cycle owner")
        for agent_id, role in (("qa", "Computer use / QA"), ("ship", "release ops"), ("review", "code review")):
            self.state["agents"].append({
                "kind": "claude-subagent", "session_id": "claude-parent", "agent_id": agent_id,
                "role": role, "purpose": agent_id,
            })
        self.write_log(
            self.claude_root / "claude-parent" / "subagents" / "agent-qa.jsonl",
            claude("inspect", SECOND, 10, "qa"),
        )
        report = self.report()
        breakdown = report["usage_breakdown"]
        rows = {row["role"]: row for row in breakdown["by_work_type"]}
        self.assertEqual(rows["orchestration"]["records"], 1)
        self.assertEqual(rows["computer use/QA"]["tokens_without_cache_reads"], 30)
        self.assertEqual(rows["release ops"]["records"], 1)
        self.assertIsNone(rows["release ops"]["tokens"])
        self.assertIsNone(rows["review"]["cost_usd"])
        self.assertEqual([gap["purpose"] for gap in breakdown["missing_usage"]], ["ship", "review"])
        self.assertEqual(report["totals"]["delegated_tasks"], 3)
        self.assertEqual(report["totals"]["sessions"], 1)
        self.assertFalse(report["totals"]["sessions_partial"])

    def test_largest_records_sort_known_totals_and_keep_eight(self):
        for number in range(10):
            agent_id = str(number)
            self.state["agents"].append({
                "kind": "claude-subagent", "session_id": "parent", "agent_id": agent_id,
                "role": "implementation", "purpose": f"Build {number}",
            })
            self.write_log(
                self.claude_root / "parent" / "subagents" / f"agent-{agent_id}.jsonl",
                claude("message", FIRST, number, agent_id),
            )
        self.state["agents"].append({"kind": "codex", "purpose": "Missing"})
        largest = self.report()["usage_breakdown"]["largest_records"]
        self.assertEqual([row["purpose"] for row in largest], [f"Build {number}" for number in range(9, 1, -1)])
        self.assertEqual(largest[0]["tokens"], 52)
        self.assertEqual(largest[0]["models"], ["Opus 5.5"])

    def test_non_cache_totals_and_partial_daily_coverage(self):
        self.add_claude(claude("one", FIRST, 4))
        self.state["agents"].append({
            "kind": "codex", "model": "gpt-6.2-sol", "role": "research", "purpose": "Missing log",
            "started_at": "2026-12-06T00:00:00Z",
        })
        report = self.report(now="2026-12-06T00:01:00Z")
        totals = report["totals"]
        self.assertEqual(totals["tokens_without_cache_reads"], 24)
        self.assertEqual(totals["output_tokens"], 4)
        self.assertTrue(totals["tokens_partial"])
        self.assertEqual(totals["sessions"], 1)
        self.assertTrue(totals["sessions_partial"])
        days = report["usage_breakdown"]["by_day"]
        self.assertEqual([(row["tokens"], row["tokens_partial"]) for row in days], [(47, False), (None, True)])
        unlogged = self.report(now=START)["totals"]
        self.assertIsNone(unlogged["tokens_without_cache_reads"])
        self.assertIsNone(unlogged["output_tokens"])

    def test_skills_used_are_trimmed_unique_sorted_and_ignore_cutoff(self):
        self.state["skills_used"] = [" swiftui-specialist", "asc-release-flow", "swiftui-specialist ", "", 3]
        self.state["report"] = {"cutoff_at": FIRST}
        report = self.report()
        self.assertEqual(report["skills_used"], ["asc-release-flow", "swiftui-specialist"])
        self.assertFalse(report["skills_partial"])
        self.state["skills_partial"] = True
        self.assertTrue(self.report()["skills_partial"])

    def test_missing_or_empty_skills_are_partial(self):
        self.assertEqual(self.report()["skills_used"], [])
        self.assertTrue(self.report()["skills_partial"])
        self.state["skills_used"] = ["  "]
        report = self.report()
        self.assertEqual(report["skills_used"], [])
        self.assertTrue(report["skills_partial"])

    def test_legacy_checkpoint_renders_unknown_sections(self):
        self.state.pop("phase_history")
        self.state.pop("agents")
        report = self.report()
        self.assertEqual(report["phases"], [])
        self.assertEqual(report["agents"], [])
        self.assertIsNone(report["shipped"]["items"])
        self.assertIsNone(report["shipped"]["evidence"])

    def test_shipped_uses_checkpoint_status_manifest_evidence_and_submitted_range(self):
        def git(*arguments):
            return subprocess.check_output(["git", "-C", str(self.root), *arguments], text=True).strip()

        git("init", "-q")
        for title in ("Version bump", "Shipped feature", "Later work", "Current candidate"):
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-qm", title)
        self.state["app"]["version_bump_commit"] = git("rev-parse", "HEAD~3")
        self.state["source_commit"] = git("rev-parse", "HEAD")
        self.state["backlog"] = {"items": [{"key": "one", "title": "Search", "type": "feature", "status": "shipped"}]}
        (self.root / "package.json").write_text(json.dumps({
            "source_commit": git("rev-parse", "HEAD~2"),
            "evidence": [{"kind": "performance", "result": "10 ms"}],
        }))
        self.state["package"] = {"manifest": "package.json"}
        shipped = self.report()["shipped"]
        self.assertEqual(shipped["items"][0]["status"], "shipped")
        self.assertEqual(shipped["evidence"][0]["result"], "10 ms")
        self.assertEqual([row["subject"] for row in shipped["commits"]], ["Shipped feature"])

    def test_commit_range_covers_work_before_a_late_version_bump(self):
        def git(*arguments, at=None):
            return subprocess.check_output(["git", "-C", str(self.root), *arguments], text=True,
                                           env={**os.environ, "GIT_COMMITTER_DATE": at or START}).strip()

        git("init", "-q")
        for title, at in (("Previous release", EARLY), ("Feature", FIRST), ("Version bump", SECOND), ("Fix", END)):
            git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-qm", title, at=at)
        self.state["app"]["version_bump_commit"] = git("rev-parse", "HEAD~1")
        self.state["source_commit"] = git("rev-parse", "HEAD")
        subjects = lambda: [row["subject"] for row in self.report()["shipped"]["commits"]]
        self.assertEqual(subjects(), ["Fix", "Version bump", "Feature"])
        self.state["start_commit"] = git("rev-parse", "HEAD~2")
        self.assertEqual(subjects(), ["Fix", "Version bump"])

    def test_attention_lists_unfinished_items_untested_checks_and_flat_metrics(self):
        self.assertEqual([row["issue"] for row in self.report()["shipped"]["attention"]], ["No device checks recorded"])
        self.state["testing"] = {"device_checks": [
            {"item": "Widget", "check": "Midnight rollover", "result": "passed"},
            {"item": "Paywall", "check": "Real purchase", "result": "waived"},
        ]}
        metric = {"label": "Load", "unit": "ms", "better": "lower"}
        self.state["backlog"] = {"items": [
            {"title": "Search", "status": "shipped in build 9"},
            {"title": "Siri", "status": "verified_with_limits"},
            {"title": "Cache", "status": "done", "metrics": [
                {**metric, "before": 540, "after": 545}, {**metric, "before": 9, "after": 4},
                {**metric, "before": 0, "after": 0},
            ]},
            {"title": "Import", "status": "simulator_passed"},
        ]}
        self.assertEqual([(row["item"], row["issue"]) for row in self.report()["shipped"]["attention"]], [
            ("Paywall", "Device check waived: Real purchase"),
            ("Siri", "Status: verified with limits"),
            ("Cache", "No improvement: Load, 540 to 545 ms"),
            ("Import", "Status: simulator passed"),
        ])

    def test_website_report_preserves_outcome_without_private_staging_state(self):
        self.assertIsNone(self.report()["shipped"]["website"])
        for outcome in (
            {"status": "blocked", "reason": "Missing access"},
            {"status": "verified", "url": "https://example.org/", "deployment_id": "d1", "verified_at": END},
        ):
            self.state["website"] = {**outcome, "attempt_id": "a1", "staging_path": "/private/work"}
            self.assertEqual(self.report()["shipped"]["website"], outcome)

    def test_item_visuals_hash_repo_files_and_reject_outside_paths(self):
        (self.root / "shot.jpg").write_bytes(b"image")
        metrics = [{"label": "Missing Thai keys", "before": 17, "after": 6}]
        self.state["backlog"] = {"items": [{"key": "one", "type": "feature", "metrics": metrics, "visuals": [
            {"path": "shot.jpg", "caption": "Home"}, {"path": "../outside.jpg"}, {"path": "gone.jpg"},
        ]}]}
        item = self.report()["shipped"]["items"][0]
        self.assertEqual(item["visuals"][0]["sha256"], "6105d6cc76af400325e94d588ce511be5bfdbb73b437dc51eca43917d7a43e3d")
        self.assertEqual([visual["sha256"] for visual in item["visuals"][1:]], [None, None])
        self.assertEqual(item["metrics"], metrics)

    def test_retry_uses_frozen_phase_boundary(self):
        self.state["report"] = {"status": "failed", "cutoff_at": SECOND}
        self.state["ended_at"] = END
        self.state["phase_history"][1]["entered_at"] = FIRST
        self.state["phase_history"][0]["exited_at"] = FIRST
        self.state["phase_history"][1]["exited_at"] = END
        self.state["phase_history"].append({"phase": "complete", "entered_at": END, "exited_at": None})
        self.add_claude(claude("at_cutoff", SECOND, 2), claude("after_cutoff", END, 10))
        report = self.report()
        self.assertEqual(report["cycle"]["ended_at"], SECOND)
        self.assertEqual([phase["phase"] for phase in report["phases"]], ["backlog", "development"])
        self.assertEqual(report["phases"][-1]["exited_at"], SECOND)
        self.assertAlmostEqual(report["phases"][-1]["cost_usd"], report["totals"]["cost_usd"])

    def test_existing_checkpoint_uses_app_name_from_thread_rename(self):
        self.state["app"].pop("name")
        self.state["started_by"]["thread_rename"] = f"renamed to AnimAtlas 1.10.0 at {START}"
        self.assertEqual(self.report()["app"]["name"], "AnimAtlas")
