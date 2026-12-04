import json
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

    def write_log(self, path, *rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def add_claude(self, *rows, **agent):
        self.state["agents"].append({"kind": "claude-main", "session_id": "claude-parent", **agent})
        if rows:
            self.write_log(self.claude_root / "claude-parent.jsonl", *rows)

    def write_codex(self, file, session_id, *rows, prompt="Work\nCycle: c1"):
        self.write_log(
            file,
            {"type": "session_meta", "timestamp": START, "payload": {"id": session_id}},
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
        per_message_input = 2 * 4 + 11 * 8 + 7 * 5 + 23 * 0.4
        for phase, output in zip(report["phases"], (4, 10)):
            self.assertAlmostEqual(phase["cost_usd"], (per_message_input + output * 20) / 1_000_000)
        self.assertFalse(report["totals"]["cost_partial"])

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
