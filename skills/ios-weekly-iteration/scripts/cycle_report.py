import argparse
import json
import math
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


TOKEN_FIELDS = ("input", "cache_write", "cache_write_1h", "cache_write_5m", "cache_read", "output")
CODEX_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")


@dataclass(frozen=True)
class Usage:
    at: datetime
    tokens: dict
    model: str | None
    effort: str | None


@dataclass(frozen=True)
class Rollout:
    path: Path
    session_id: str
    started_at: datetime | None
    prompts: tuple


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result


def json_lines(path):
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record
    except FileNotFoundError:
        return


def claude_file(root, agent):
    session_id = agent.get("session_id")
    if agent["kind"] != "claude-subagent":
        return root / f"{session_id}.jsonl" if session_id else None

    agent_id = agent.get("agent_id")
    if not session_id or not agent_id:
        return None
    folder = root / session_id / "subagents"
    suffix = str(agent_id).removesuffix(".jsonl")
    plain_id = suffix.removeprefix("agent-")
    for path in (folder / f"agent-{plain_id}.jsonl", folder / f"{suffix}.jsonl"):
        if path.is_file():
            return path
    for path in sorted(folder.glob("*.jsonl")):
        agent_row = next((row for row in json_lines(path) if row.get("agentId")), {})
        if agent_row.get("agentId") in (agent_id, plain_id):
            return path
    return None


def claude_usage(path, start, end, agent):
    snapshots = {}
    for row in json_lines(path):
        at = timestamp(row.get("timestamp"))
        if row.get("type") != "assistant" or at is None or not start <= at <= end:
            continue
        message = row["message"]
        usage = message.get("usage")
        if not usage or message.get("model") == "<synthetic>":
            continue
        message_id = message.get("id")
        if message_id is None:
            continue
        cache = usage.get("cache_creation") or {}
        write_1h = cache.get("ephemeral_1h_input_tokens", 0)
        write_5m = cache.get("ephemeral_5m_input_tokens", 0)
        tokens = {
            "input": usage.get("input_tokens", 0),
            "cache_write": usage.get("cache_creation_input_tokens", write_1h + write_5m),
            "cache_write_1h": write_1h,
            "cache_write_5m": write_5m,
            "cache_read": usage.get("cache_read_input_tokens", 0),
            "output": usage.get("output_tokens", 0),
        }
        if message_id not in snapshots or tokens["output"] >= snapshots[message_id].tokens["output"]:
            snapshots[message_id] = Usage(at, tokens, message.get("model") or agent.get("model"), agent.get("effort"))
    return list(snapshots.values())


def rollout_header(path, read_prompts=True, latest=None):
    session_id = None
    started_at = None
    prompts = []
    for row in json_lines(path):
        payload = row.get("payload") or {}
        if row.get("type") == "session_meta":
            session_id = payload.get("id") or payload.get("session_id")
            started_at = timestamp(payload.get("timestamp") or row.get("timestamp"))
            if not read_prompts or (latest and started_at and started_at > latest):
                break
        if row.get("type") != "response_item" or payload.get("type") != "message":
            continue
        if payload.get("role") == "assistant":
            break
        if payload.get("role") == "user":
            prompts.append("\n".join(item.get("text", "") for item in payload.get("content", [])))
    return Rollout(path, session_id or str(path.resolve()), started_at, tuple(prompts))


def nearest_rollout(agent, choices):
    if len(choices) == 1:
        return choices[0]
    start = timestamp(agent.get("started_at"))
    if not start or not choices or any(not choice.started_at for choice in choices):
        return None
    by_distance = sorted(choices, key=lambda choice: abs(choice.started_at - start))
    if abs(by_distance[0].started_at - start) < abs(by_distance[1].started_at - start):
        return by_distance[0]
    return None


def choose_rollout(agent, rollouts, cycle_pattern):
    matches = [rollout for rollout in rollouts if any(cycle_pattern.search(text) for text in rollout.prompts)]
    hint = agent.get("session_match")
    if hint:
        hinted = [rollout for rollout in (matches or rollouts) if any(hint in text for text in rollout.prompts)]
        if hinted:
            return nearest_rollout(agent, hinted)
    return nearest_rollout(agent, matches)


def codex_files(agents, roots, cycle_id, end):
    indices = [index for index, agent in enumerate(agents) if agent.get("kind") == "codex"]
    if not indices:
        return {}
    paths = list(dict.fromkeys(path.resolve() for root in roots for path in sorted(root.rglob("*.jsonl"))))
    explicit = {agents[index]["codex_session_id"] for index in indices if agents[index].get("codex_session_id")}
    identified = {}
    matches = {}
    for path in paths:
        if not any(path.stem == sid or path.stem.endswith(f"-{sid}") for sid in explicit):
            continue
        rollout = rollout_header(path, read_prompts=False)
        if rollout.session_id in explicit:
            identified.setdefault(rollout.session_id, rollout.path)
    pending = [index for index in indices if not agents[index].get("codex_session_id")]
    if pending or explicit - identified.keys():
        cycle_pattern = re.compile(rf"(?m)^\s*Cycle:[ \t]*{re.escape(cycle_id or '')}[ \t]*$")
        hints = [agents[index]["session_match"] for index in pending if agents[index].get("session_match")]
        for path in paths:
            rollout = rollout_header(path, read_prompts=bool(pending), latest=end)
            if rollout.session_id in explicit:
                identified.setdefault(rollout.session_id, rollout.path)
            elif any(cycle_pattern.search(text) or any(hint in text for hint in hints) for text in rollout.prompts):
                matches.setdefault(rollout.session_id, rollout)

    assigned = {}
    used = set()
    for index in indices:
        sid = agents[index].get("codex_session_id")
        if sid in identified and sid not in used:
            assigned[index] = identified[sid]
            used.add(sid)

    while pending and matches:
        proposals = {}
        for index in pending:
            match = choose_rollout(agents[index], list(matches.values()), cycle_pattern)
            if match is not None:
                proposals.setdefault(match.session_id, []).append(index)
        unique = [(sid, indices[0]) for sid, indices in proposals.items() if len(indices) == 1]
        if not unique:
            break
        for sid, index in unique:
            assigned[index] = matches.pop(sid).path
            pending.remove(index)
    return assigned


def codex_snapshot(usage):
    return {field: usage.get(field, 0) for field in CODEX_FIELDS}


def codex_counters(current, previous):
    tokens = {field: current[field] - previous[field] for field in CODEX_FIELDS}
    return current if any(count < 0 for count in tokens.values()) else tokens


def codex_tokens(usage):
    cached = usage.get("cached_input_tokens", 0)
    written = usage.get("cache_write_input_tokens", 0)
    return {
        "input": max(0, usage.get("input_tokens", 0) - cached - written),
        "cache_write": written,
        "cache_write_1h": 0,
        "cache_write_5m": 0,
        "cache_read": cached,
        "output": usage.get("output_tokens", 0),
    }


def codex_usage(path, start, end, agent):
    events, deltas = [], []
    seen = set()
    contexts = {}
    context = {}
    previous = codex_snapshot({})
    for row in json_lines(path):
        payload = row.get("payload") or {}
        kind = row.get("type")
        if kind == "turn_context":
            context = payload
            contexts[context.get("turn_id")] = context
            continue
        at = timestamp(row.get("timestamp"))
        if at is None or at > end:
            continue
        if kind == "token_usage_record" or payload.get("type") == "token_usage_record":
            usage = payload.get("usage")
            response_id = payload.get("response_id")
            if not usage or response_id in seen:
                continue
            if response_id is not None:
                seen.add(response_id)
            destination = events
        elif payload.get("type") == "token_count":
            total = (payload.get("info") or {}).get("total_token_usage")
            if not total:
                continue
            current = codex_snapshot(total)
            usage = codex_counters(current, previous)
            previous = current
            if not any(usage.values()):
                continue
            destination = deltas
        else:
            continue
        if at >= start:
            turn = contexts.get(payload.get("turn_id"), context)
            destination.append(Usage(
                at, codex_tokens(usage),
                turn.get("model") or agent.get("model"),
                turn.get("effort") or turn.get("reasoning_effort") or agent.get("effort"),
            ))
    return events or deltas


def sum_tokens(events):
    if not events:
        return None
    return {field: sum(event.tokens[field] for event in events) for field in TOKEN_FIELDS}


def estimated_cost(event, models):
    rates = models.get(event.model)
    if not rates:
        return None
    tokens = event.tokens
    written = tokens["cache_write"]
    cache_read_rate = rates["cache_read"]
    if event.model.startswith("claude-"):
        if written != tokens["cache_write_5m"] + tokens["cache_write_1h"]:
            return None
        write_cost = rates["input"] * (1.25 * tokens["cache_write_5m"] + 2 * tokens["cache_write_1h"])
        cache_read_rate = 0.1 * rates["input"]
    else:
        write_cost = written * rates["cache_write"]
    return math.fsum((
        tokens["input"] * rates["input"], write_cost,
        tokens["cache_read"] * cache_read_rate, tokens["output"] * rates["output"],
    )) / 1_000_000


def sum_cost(costs):
    known = [cost for cost in costs if cost is not None]
    return math.fsum(known) if known else None


def read_manifest(package, repo):
    manifest = package.get("manifest") or package.get("manifest_path") or package.get("path")
    if not manifest:
        return {}
    try:
        return json.loads((repo / manifest).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def commit_range(repo, start, end):
    if not all(isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{4,64}", value) for value in (start, end)):
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "log", "--format=%h%x09%aI%x09%s", f"{start}..{end}", "--"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        return None
    return [dict(zip(("sha", "date", "subject"), line.split("\t", 2))) for line in result.stdout.splitlines()]


def shipped_data(state, app, repo):
    package = state.get("package") or {}
    manifest = read_manifest(package, repo)
    testing = state.get("testing") or {}
    publishing = state.get("publishing") or {}
    return {
        "items": (state.get("backlog") or {}).get("items"),
        "commits": commit_range(repo, app.get("version_bump_commit"), manifest.get("source_commit")),
        "evidence": manifest.get("evidence"),
        "builds": testing.get("builds", state.get("builds")),
        "feedback": testing.get("feedback", testing.get("feedback_items")),
        "review": state.get("review"),
        "posts": publishing.get("posts"),
    }


def collect(checkpoint_path: str, repo: str, claude_root: str, codex_roots: list[str], prices_path: str, now: str) -> dict:
    state = json.loads(Path(checkpoint_path).read_text(encoding="utf-8"))
    prices = json.loads(Path(prices_path).read_text(encoding="utf-8"))
    models = prices["models"]
    repo = Path(repo)
    claude_root = Path(claude_root).expanduser()
    phase_history = state.get("phase_history") or []
    start = state.get("started_at") or (state.get("started_by") or {}).get("at")
    if not start and phase_history:
        start = phase_history[0].get("entered_at")
    cutoff = (state.get("report") or {}).get("cutoff_at") or state.get("ended_at") or now
    end = timestamp(cutoff)
    raw_agents = [
        agent for agent in state.get("agents") or []
        if (timestamp(agent.get("started_at")) or end) <= end
    ]
    begin = timestamp(start) or datetime.min.replace(tzinfo=timezone.utc)
    cycle_id = state.get("cycle_id")
    app = dict(state.get("app") or {})
    rename = (state.get("started_by") or {}).get("thread_rename")
    app_title = re.fullmatch(r"renamed to (.+) " + re.escape(app.get("version") or "") + r" at .+", str(rename))
    app["name"] = app.get("name") or state.get("app_name") or (app_title[1] if app_title else repo.name)
    codex = codex_files(raw_agents, [Path(root).expanduser() for root in codex_roots], cycle_id, end)
    agents, events, costs, missing = [], [], [], []
    for index, agent in enumerate(raw_agents):
        kind = agent.get("kind", "")
        agent_start = max(begin, timestamp(agent.get("started_at")) or begin)
        agent_end = min(end, timestamp(agent.get("ended_at")) or end)
        usage = []
        if kind == "codex" and index in codex:
            usage = codex_usage(codex[index], agent_start, agent_end, agent)
        elif kind.startswith("claude-"):
            path = claude_file(claude_root, agent)
            if path:
                usage = claude_usage(path, agent_start, agent_end, agent)

        usage.sort(key=lambda event: event.at)
        agent_costs = [estimated_cost(event, models) for event in usage]
        tokens = sum_tokens(usage)
        row = {key: agent.get(key) for key in ("kind", "model", "effort", "role", "purpose", "started_at", "ended_at")}
        if usage:
            row.update(model=usage[-1].model, effort=usage[-1].effort)
        else:
            missing.append((agent_start, agent_end))
        if timestamp(row["ended_at"]) and timestamp(row["ended_at"]) > end:
            row["ended_at"] = None
        row.update(tokens=tokens, cost_usd=sum_cost(agent_costs) if None not in agent_costs else None)
        agents.append(row)
        events.extend(usage)
        costs.extend(agent_costs)

    phases = []
    for phase in phase_history:
        entered = timestamp(phase.get("entered_at"))
        if entered and (entered > end or entered == end and phase.get("phase") in ("complete", "cancelled")):
            continue
        exited = timestamp(phase.get("exited_at")) or end
        phase_exit = phase.get("exited_at")
        if exited > end:
            exited = end
            phase_exit = cutoff
        phase_costs = [
            cost for event, cost in zip(events, costs)
            if entered is not None and entered <= event.at and (event.at < exited or event.at == exited == end)
        ]
        incomplete = not raw_agents or entered is None or any(
            agent_end >= entered and agent_start < exited for agent_start, agent_end in missing
        ) or None in phase_costs
        phases.append({
            **phase,
            "exited_at": phase_exit,
            "cost_usd": sum_cost(phase_costs) if phase_costs or incomplete else 0.0,
            "cost_partial": incomplete,
        })

    ended_at = state.get("ended_at")
    if timestamp(ended_at) and timestamp(ended_at) > end:
        ended_at = cutoff
    return {
        "cycle": {
            "id": cycle_id, "phase": state.get("phase"), "started_at": start,
            "ended_at": ended_at, "cutoff_at": cutoff,
        },
        "app": app,
        "phases": phases,
        "agents": agents,
        "totals": {
            "tokens": sum_tokens(events),
            "cost_usd": sum_cost(costs),
            "cost_partial": not raw_agents or bool(missing) or None in costs,
        },
        "shipped": shipped_data(state, app, repo),
        "prices": prices,
    }


def main():
    parser = argparse.ArgumentParser(description="Collect local release-cycle evidence and session usage.")
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--claude-root", type=Path)
    parser.add_argument("--codex-root", action="append", type=Path)
    parser.add_argument("--prices", default=Path(__file__).resolve().parents[1] / "references" / "prices.json", type=Path)
    args = parser.parse_args()
    claude_project = str(args.repo.resolve()).replace("/", "-").replace(".", "-")
    report = collect(
        args.checkpoint,
        args.repo,
        args.claude_root or Path.home() / ".claude" / "projects" / claude_project,
        args.codex_root or [Path.home() / ".codex" / root for root in ("sessions", "archived_sessions")],
        args.prices,
        datetime.now(timezone.utc).isoformat(),
    )
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
