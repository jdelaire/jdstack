import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path


TOKEN_FIELDS = ("input", "cache_write", "cache_write_1h", "cache_write_5m", "cache_read", "output")
CODEX_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")
START_TOLERANCE = timedelta(minutes=2)


@dataclass(frozen=True)
class Usage:
    at: datetime
    tokens: dict
    model: str | None
    effort: str | None


@dataclass(frozen=True)
class Transcript:
    path: Path
    session_id: str
    started_at: datetime | None
    prompts: tuple[str, ...]
    is_main: bool | None = None


@dataclass(frozen=True)
class PricedUsage:
    event: Usage
    provider: str
    cost: float | None

    @property
    def at(self):
        return self.event.at

    @property
    def tokens(self):
        return self.event.tokens


@dataclass(frozen=True)
class AgentRecord:
    row: dict
    usage: list[PricedUsage]
    provider: str
    session_id: str | None
    start: datetime
    end: datetime
    gap: str | None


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


def prompt_text(content):
    if isinstance(content, str):
        return content
    return "\n".join(item["text"] for item in (content or [])
                     if isinstance(item, dict) and isinstance(item.get("text"), str))


def claude_header(path):
    for row in json_lines(path):
        if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain"):
            continue
        text = prompt_text((row.get("message") or {}).get("content"))
        if text.strip():
            return Transcript(path, path.stem, timestamp(row.get("timestamp")), (text,))
    return Transcript(path, path.stem, None, ())


def rollout_header(path, read_prompts=True, latest=None):
    session_id = None
    started_at = None
    is_main = None
    prompts = []
    for row in json_lines(path):
        payload = row.get("payload") or {}
        if row.get("type") == "session_meta":
            session_id = payload.get("id") or payload.get("session_id")
            started_at = timestamp(payload.get("timestamp") or row.get("timestamp"))
            source = payload.get("thread_source")
            is_main = source == "user" if source else None
            if not read_prompts or (latest and started_at and started_at > latest):
                break
        if row.get("type") != "response_item" or payload.get("type") != "message":
            continue
        if payload.get("role") == "assistant":
            break
        if payload.get("role") == "user":
            prompts.append(prompt_text(payload.get("content")))
    return Transcript(path, session_id or str(path.resolve()), started_at, tuple(prompts), is_main)


def word_pairs(text):
    words = re.findall(r"\w+", text.casefold())
    return set(zip(words, words[1:]))


def cycle_prompt_pattern(cycle_id):
    return re.compile(rf"(?m)^[ \t]*Cycle:[ \t]*{re.escape(cycle_id)}[ \t]*\r?$") if cycle_id else None


def cycle_transcript(transcript, pattern, end):
    if transcript.started_at and transcript.started_at > end:
        return None
    prompts = tuple(text for text in transcript.prompts if pattern is None or pattern.search(text))
    return replace(transcript, prompts=prompts) if prompts else None


def match_transcripts(agents, pending, transcripts, require_hint, end):
    if not pending:
        return {}
    candidates = {}
    for transcript in transcripts:
        candidates.setdefault(transcript.session_id, transcript)

    preferences = {}
    for index in pending:
        agent = agents[index]
        start = timestamp(agent.get("started_at"))
        stop = timestamp(agent.get("ended_at")) or end
        is_main = agent["kind"].endswith("-main")
        hint = " ".join((agent.get("session_match") or "").casefold().split())
        role = (agent.get("role") or "").casefold()
        purpose = word_pairs(agent.get("purpose") or "")
        options = []
        for sid, transcript in candidates.items():
            if transcript.is_main is not None and transcript.is_main != is_main:
                continue
            if transcript.started_at and transcript.started_at > stop:
                continue
            if start and (not transcript.started_at or abs(transcript.started_at - start) > START_TOLERANCE):
                continue
            hinted = bool(hint) and any(
                hint in " ".join(text.casefold().split()) for text in transcript.prompts
            )
            if require_hint and not hinted:
                continue
            role_matches = bool(role) and any(
                f"act as the {role} sub-agent" in text.casefold() for text in transcript.prompts
            )
            purpose_matches = max(len(purpose & word_pairs(text)) for text in transcript.prompts)
            distance = abs(transcript.started_at - start) if start else timedelta()
            options.append((not hinted, not role_matches, -purpose_matches, distance, sid))
        options.sort()
        if options and not options[0][0]:
            options = [option for option in options if not option[0]]
        if options and (start or len(options) == 1):
            preferences[index] = options

    owners = {}

    def claim(index, visited):
        choices = [sid for *_, sid in preferences[index] if sid not in visited]
        for sid in choices:
            if sid not in owners:
                owners[sid] = index
                return True
        for sid in choices:
            if sid not in visited:
                visited.add(sid)
                if claim(owners[sid], visited):
                    owners[sid] = index
                    return True
        return False

    def tied(options):
        return len(options) > 1 and options[0][:-1] == options[1][:-1]

    ambiguous = [index for index in preferences if tied(preferences[index])]
    for index in sorted(set(preferences) - set(ambiguous), key=lambda index: (preferences[index][0][:-1], index)):
        claim(index, set())
    for index in sorted(ambiguous, key=lambda index: (preferences[index][0][:-1], index)):
        free = [option for option in preferences[index] if option[-1] not in owners]
        if free and not tied(free):
            owners[free[0][-1]] = index
    return {index: candidates[sid].path for sid, index in owners.items()}


def claude_files(agents, root, cycle_id, end):
    indices = [i for i, agent in enumerate(agents) if (agent.get("kind") or "").startswith("claude-")]
    pending = [i for i in indices if agents[i]["kind"] == "claude-delegate" and not agents[i].get("session_id")]
    reserved = {agents[i]["session_id"] for i in indices if agents[i].get("session_id")}
    assigned = {}
    used = set()
    for index in sorted(indices, key=lambda i: agents[i]["kind"] != "claude-main"):
        path = claude_file(root, agents[index])
        if path is not None and path not in used:
            assigned[index] = path
            used.add(path)
    if pending:
        pattern = cycle_prompt_pattern(cycle_id)
        transcripts = (cycle_transcript(claude_header(path), pattern, end)
                       for path in sorted(root.glob("*.jsonl")) if path.stem not in reserved)
        assigned.update(match_transcripts(
            agents, pending, (transcript for transcript in transcripts if transcript),
            require_hint=pattern is None, end=end,
        ))
    return assigned


def codex_files(agents, roots, cycle_id, end):
    indices = [index for index, agent in enumerate(agents) if agent.get("kind") in ("codex", "codex-main")]
    if not indices:
        return {}
    paths = list(dict.fromkeys(path.resolve() for root in roots for path in sorted(root.rglob("*.jsonl"))))
    explicit = {agents[index]["codex_session_id"] for index in indices if agents[index].get("codex_session_id")}
    identified = {}
    for path in paths:
        if not any(path.stem == sid or path.stem.endswith(f"-{sid}") for sid in explicit):
            continue
        rollout = rollout_header(path, read_prompts=False)
        if rollout.session_id in explicit:
            identified.setdefault(rollout.session_id, rollout.path)

    pending = [index for index in indices if not agents[index].get("codex_session_id")]
    transcripts = {}
    pattern = cycle_prompt_pattern(cycle_id)
    if pending or explicit - identified.keys():
        for path in paths:
            rollout = rollout_header(path, read_prompts=bool(pending), latest=end)
            if rollout.session_id in explicit:
                identified.setdefault(rollout.session_id, rollout.path)
            elif transcript := cycle_transcript(rollout, pattern, end):
                transcripts.setdefault(transcript.session_id, transcript)

    assigned = {}
    for index in sorted(indices, key=lambda i: agents[i]["kind"] != "codex-main"):
        sid = agents[index].get("codex_session_id")
        if sid in identified:
            assigned[index] = identified.pop(sid)

    main = [index for index in pending if agents[index]["kind"] == "codex-main"]
    main_paths = match_transcripts(agents, main, transcripts.values(), require_hint=pattern is None, end=end)
    reserved = set(main_paths.values())
    delegates = [index for index in pending if agents[index]["kind"] == "codex"]
    assigned.update(main_paths)
    assigned.update(match_transcripts(
        agents, delegates, (transcript for transcript in transcripts.values() if transcript.path not in reserved),
        require_hint=pattern is None, end=end,
    ))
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


def token_count(tokens):
    return sum(tokens[key] for key in ("input", "cache_write", "cache_read", "output")) if tokens is not None else None


def usage_summary(events, missing, include_empty=False):
    counts = sum_tokens(events)
    total = token_count(counts)
    empty_value = 0 if include_empty and not missing else None
    costs = [item.cost for item in events]
    return {
        "tokens": total if counts is not None else empty_value,
        "tokens_without_cache_reads": total - counts["cache_read"] if counts is not None else empty_value,
        "output_tokens": counts["output"] if counts is not None else empty_value,
        "tokens_partial": missing,
        "cost_usd": sum_cost(costs) if costs else empty_value,
        "cost_partial": missing or None in costs,
    }


def display_model(model):
    claude = re.fullmatch(r"claude-(opus|fable|sonnet|haiku)-(\d+)-(\d+)(?:-\d{8})?", model or "")
    if claude:
        family, major, minor = claude.groups()
        return f"{family.title()} {major}.{minor}"
    codex = re.fullmatch(r"gpt-(\d+(?:\.\d+)?)-(sol|astra|terra|luna)", model or "")
    if codex:
        version, family = codex.groups()
        return f"{family.title()} {version}"
    return model


def work_type(agent):
    role = (agent["role"] or "").lower()
    if (agent["kind"] or "").endswith("-main") or role in {"main", "main thread", "orchestrator", "orchestration"}:
        return "orchestration"
    if re.search(r"\b(qa|simulator)\b|computer[ -]use", role):
        return "computer use/QA"
    if re.search(r"\b(review|audit|reviewer)\b", role):
        return "review"
    if re.search(r"\b(research|survey|researcher)\b", role):
        return "research"
    if re.search(r"\b(release|testflight|publish|publishing|metadata)\b|app store", role):
        return "release ops"
    if re.search(r"\b(implementation|implementer|builder|development)\b", role):
        return "implementation"
    return "other"


def usage_breakdown(records, events, begin, end, prices):
    model_events = defaultdict(list)
    model_work = defaultdict(list)
    role_records = defaultdict(list)
    day_events = defaultdict(list)
    missing = [record for record in records if record.gap]
    for record in records:
        role_records[record.row["work_type"]].append(record)
        record_models = dict.fromkeys(item.event.model for item in record.usage)
        for model in record_models or (record.row["model"],):
            model_work[record.provider, model].append(record)
        for item in record.usage:
            model_events[record.provider, item.event.model].append(item)
            day_events[item.at.astimezone(timezone.utc).date()].append(item)

    models = []
    for (provider, model), contributors in model_work.items():
        models.append({
            "model": model, "display_name": display_model(model), "provider": provider,
            "delegated_tasks": sum(record.row["work_type"] != "orchestration" for record in contributors),
            "work": [{
                "role": "orchestrator" if record.row["work_type"] == "orchestration" else record.row["role"],
                "purpose": record.row["purpose"],
            } for record in contributors],
            **usage_summary(model_events[provider, model], any(record.gap for record in contributors)),
        })
    models.sort(key=lambda row: (row["tokens"] is None, -(row["tokens"] or 0), row["display_name"] or ""))

    days = []
    if begin is not None:
        day = begin.astimezone(timezone.utc).date()
        last = end.astimezone(timezone.utc).date()
        missing_days = [(record.start.astimezone(timezone.utc).date(), record.end.astimezone(timezone.utc).date())
                        for record in missing]
        while day <= last:
            incomplete = not records or any(first <= day <= final for first, final in missing_days)
            day_summary = usage_summary(day_events[day], incomplete, include_empty=True)
            days.append({"date": day.isoformat(), **day_summary})
            day += timedelta(days=1)

    roles = [{
        "role": role, "records": len(group),
        **usage_summary([item for record in group for item in record.usage], any(record.gap for record in group)),
    } for role, group in role_records.items()]
    roles.sort(key=lambda row: (row["tokens"] is None, -(row["tokens"] or 0), row["role"]))
    largest = sorted((record.row for record in records if record.usage),
                     key=lambda row: token_count(row["tokens"]), reverse=True)[:8]
    return {
        "by_model": models,
        "by_day": days,
        "by_work_type": roles,
        "largest_records": [{
            "purpose": row["purpose"], "role": row["work_type"],
            "models": row["display_models"], "tokens": token_count(row["tokens"]),
        } for row in largest],
        "missing_usage": [{
            "purpose": record.row["purpose"], "model": display_model(record.row["model"]),
            "role": record.row["work_type"], "reason": record.gap,
        } for record in missing],
        "unknown_prices": sorted({item.event.model or "unknown" for item in events if item.event.model not in prices}),
        "unpriced_usage": sorted({item.event.model for item in events if item.cost is None and item.event.model in prices}),
    }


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


def commit_before(repo, moment, end):
    if not isinstance(moment, str) or not isinstance(end, str):
        return None
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "-1", f"--before={moment}", end, "--"],
        capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() or None if not result.returncode else None


FINISHED = re.compile(r"(done|completed?|released|shipped|implemented|verified|live)\b")
UNFINISHED = re.compile(r"\b(partial|pending|deferred|withheld|blocked|paused|unverified|unavailable|limits|not)\b")


def attention(testing, items):
    rows = []
    checks = testing.get("device_checks")
    if not isinstance(checks, list) or not checks:
        rows.append({"item": "Release", "issue": "No device checks recorded"})
        checks = []
    for check in checks:
        result = check.get("result") or "pending"
        if result != "passed":
            rows.append({"item": check.get("item") or "Release", "issue": f"Device check {result}: {check.get('check')}"})
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        title = item.get("title") or item.get("key")
        status = str(item.get("status") or "no final status").replace("_", " ")
        if not FINISHED.match(status.lower()) or UNFINISHED.search(status.lower()):
            rows.append({"item": title, "issue": f"Status: {status}"})
        for metric in item.get("metrics") or []:
            before, after, better = (metric.get(key) for key in ("before", "after", "better"))
            if not all(isinstance(value, (int, float)) for value in (before, after)) or better not in ("lower", "higher"):
                continue
            gain = before - after if better == "lower" else after - before
            at_floor = better == "lower" and before == after == 0
            if gain <= 0 and not at_floor:
                rows.append({"item": title, "issue": f"No improvement: {metric.get('label')}, {before} to {after} {metric.get('unit') or ''}".strip()})
    return rows


def file_sha256(repo, relative):
    if not isinstance(relative, str):
        return None
    root = Path(repo).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def item_with_visuals(item, repo):
    if not isinstance(item, dict) or not isinstance(item.get("visuals"), list):
        return item
    visuals = [
        {**visual, "sha256": file_sha256(repo, visual.get("path"))}
        for visual in item["visuals"] if isinstance(visual, dict)
    ]
    return {**item, "visuals": visuals}


def shipped_data(state, app, repo, started_at):
    package = state.get("package") or {}
    manifest = read_manifest(package, repo)
    testing = state.get("testing") or {}
    publishing = state.get("publishing") or {}
    website = state.get("website") or {}
    website_fields = ("status", "url", "summary", "revision", "deployment_id", "verified_at", "reason", "evidence")
    items = (state.get("backlog") or {}).get("items")
    end = manifest.get("source_commit") or state.get("source_commit")
    start = (
        state.get("start_commit") or state.get("baseline_commit")
        or commit_before(repo, started_at, end) or app.get("version_bump_commit")
    )
    return {
        "attention": attention(testing, items),
        "items": [item_with_visuals(item, repo) for item in items] if isinstance(items, list) else items,
        "commits": commit_range(repo, start, end),
        "evidence": manifest.get("evidence"),
        "builds": testing.get("builds", state.get("builds")),
        "feedback": testing.get("feedback", testing.get("feedback_items")),
        "review": state.get("review"),
        "website": {key: website[key] for key in website_fields if website.get(key)} or None,
        "posts": publishing.get("posts"),
    }


def skills_data(state):
    raw = state.get("skills_used")
    names = sorted({item.strip() for item in raw if isinstance(item, str) and item.strip()}) if isinstance(raw, list) else []
    return names, state.get("skills_partial") is True or not names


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
    cycle_start = timestamp(start)
    begin = cycle_start or datetime.min.replace(tzinfo=timezone.utc)
    cycle_id = state.get("cycle_id")
    app = dict(state.get("app") or {})
    rename = (state.get("started_by") or {}).get("thread_rename")
    app_title = re.fullmatch(r"renamed to (.+) " + re.escape(app.get("version") or "") + r" at .+", str(rename))
    app["name"] = app.get("name") or state.get("app_name") or (app_title[1] if app_title else repo.name)
    codex = codex_files(raw_agents, [Path(root).expanduser() for root in codex_roots], cycle_id, end)
    claude = claude_files(raw_agents, claude_root, cycle_id, end)
    records, events = [], []
    for index, agent in enumerate(raw_agents):
        kind = agent.get("kind") or ""
        agent_start = max(begin, timestamp(agent.get("started_at")) or begin)
        agent_end = min(end, timestamp(agent.get("ended_at")) or end)
        provider = "unknown"
        path = None
        session_id = None
        usage = []
        if kind in ("codex", "codex-main"):
            provider = "Codex"
            path = codex.get(index)
            session_id = agent.get("codex_session_id")
            if path:
                session_id = session_id or rollout_header(path, read_prompts=False).session_id
                usage = codex_usage(path, agent_start, agent_end, agent)
        elif kind.startswith("claude-"):
            provider = "Claude"
            path = claude.get(index)
            session_id = agent.get("session_id")
            if path:
                session_id = session_id or path.stem
                usage = claude_usage(path, agent_start, agent_end, agent)

        usage.sort(key=lambda event: event.at)
        priced = [PricedUsage(event, provider, estimated_cost(event, models)) for event in usage]
        agent_costs = [item.cost for item in priced]
        row = {key: agent.get(key) for key in ("kind", "model", "effort", "role", "purpose", "started_at", "ended_at")}
        gap = None
        if usage:
            row.update(model=usage[-1].model, effort=usage[-1].effort)
        else:
            gap = "no usage events in the cycle window" if path and path.is_file() else "no matched local log"
        if timestamp(row["ended_at"]) and timestamp(row["ended_at"]) > end:
            row["ended_at"] = None
        row.update(
            tokens=sum_tokens(usage), cost_usd=sum_cost(agent_costs) if None not in agent_costs else None,
            work_type=work_type(row),
            display_models=list(dict.fromkeys(display_model(event.model) for event in usage)),
        )
        records.append(AgentRecord(row, priced, provider, session_id, agent_start, agent_end, gap))
        events.extend(priced)

    phases = []
    assigned = set()
    missing = [record for record in records if record.gap]
    for phase in reversed(phase_history):
        entered = timestamp(phase.get("entered_at"))
        if entered and (entered > end or entered == end and phase.get("phase") in ("complete", "cancelled")):
            continue
        exited = timestamp(phase.get("exited_at")) or end
        phase_exit = phase.get("exited_at")
        if exited > end:
            exited = end
            phase_exit = cutoff
        phase_events = []
        by_provider = defaultdict(int)
        if entered is not None:
            for index, item in enumerate(events):
                if index not in assigned and entered <= item.at and (item.at < exited or item.at == exited == end):
                    phase_events.append(item)
                    by_provider[item.provider] += token_count(item.tokens)
                    assigned.add(index)
        incomplete = not records or entered is None or any(
            record.end >= entered and (record.start < exited or record.start == exited == end)
            for record in missing
        )
        phase_usage = usage_summary(phase_events, incomplete, include_empty=True)
        phases.append({
            **phase,
            "exited_at": phase_exit,
            "cost_usd": phase_usage["cost_usd"],
            "cost_partial": phase_usage["cost_partial"],
            "usage": {**phase_usage, "by_provider": dict(by_provider)},
        })
    phases.reverse()

    totals = usage_summary(events, not records or bool(missing))
    session_ids = {(record.provider, record.session_id) for record in records if record.session_id}
    breakdown = usage_breakdown(records, events, cycle_start, end, models)
    breakdown["unassigned_phase_tokens"] = sum(
        token_count(item.tokens) for index, item in enumerate(events) if index not in assigned
    ) if events else None

    skills_used, skills_partial = skills_data(state)
    ended_at = state.get("ended_at")
    if timestamp(ended_at) and timestamp(ended_at) > end:
        ended_at = cutoff
    return {
        "cycle": {
            "id": cycle_id, "phase": state.get("phase"), "started_at": start,
            "ended_at": ended_at, "cutoff_at": cutoff,
        },
        "app": app,
        "skills_used": skills_used,
        "skills_partial": skills_partial,
        "phases": phases,
        "agents": [record.row for record in records],
        "totals": {
            **totals,
            "tokens": sum_tokens(events),
            "delegated_tasks": sum(record.row["work_type"] != "orchestration" for record in records) if records else None,
            "sessions": len(session_ids) if session_ids else None,
            "sessions_partial": any(record.session_id is None for record in records),
        },
        "usage_breakdown": breakdown,
        "shipped": shipped_data(state, app, repo, start),
        "outcomes": state.get("outcomes"),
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
    parser.add_argument("--allow-unpriced", action="store_true", help="Keep partial costs after checking provider pricing")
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
    missing = report["usage_breakdown"]["unknown_prices"]
    if missing and not args.allow_unpriced:
        print(f"Missing prices for {', '.join(missing)}. Verify provider rates, update {args.prices}, "
              "then retry. Use --allow-unpriced only if rates cannot be verified.", file=sys.stderr)
        raise SystemExit(3)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
