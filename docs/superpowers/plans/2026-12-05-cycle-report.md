# Cycle Report Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** At cycle end, ios-weekly-iteration renders a PDF of what the cycle shipped, which agents ran and when, their tokens and estimated cost.

**Architecture:** `skills/ios-weekly-iteration/scripts/cycle_report.py` (stdlib) collects data into `report.json`; `render_report.mjs` fills `report-template.html` and prints PDF with Playwright Chromium. The skill text and checkpoint contract gain `phase_history`, `agents` and a report step.

**Tech Stack:** Python 3 stdlib, `unittest`; Node + `playwright@1.64.1` bundled Chromium (already used by `scripts/render-flows.sh`).

**Spec:** `docs/superpowers/specs/2026-12-05-cycle-report-design.md`

## Global Constraints

- Missing sessions or unknown prices show as `null` in JSON and "unknown" in the PDF, never zero.
- No network access in the collector or renderer.
- Codex sessions are searched in both `~/.codex/sessions` and `~/.codex/archived_sessions`.
- Every delegated prompt carries a line `Cycle: <cycle_id>`.
- Output: `<evidence_dir>/<version>-cycle-report.pdf` and `<version>-cycle-report.json`.

## Data format rules (from Sol review, December 5, 2026)

- Codex rollouts: the first `role: user` item is injected T3 context. Match `Cycle: <cycle_id>` against the delegated prompt (any user item before the first assistant reply), and bind each rollout to exactly one agent entry. A recorded `codex_session_id` wins over text matching.
- Codex tokens: sum timestamped `token_usage_record` entries deduped by response ID; fall back to deltas of cumulative `total_token_usage`. `input_tokens` includes `cached_input_tokens`; `output_tokens` includes `reasoning_output_tokens`. Model and effort come from the matching `turn_context`.
- Claude dedupe: the same `message.id` can repeat with rising output; keep the record with the highest `output_tokens` per id. Subagent files share the parent `sessionId`; attribute them by `agentId` / file name.
- Claude cache writes: keep `usage.cache_creation.ephemeral_1h_input_tokens` and `ephemeral_5m_input_tokens` apart; price at 2x and 1.25x base input. Cache reads 0.1x.
- Commit range: from the version-bump commit recorded in the checkpoint (`app.version_bump_commit`) to the submitted package's `source_commit`.
- Shipped evidence: final item status comes from `backlog.items` in the checkpoint (`key`, `title`, `type`, `status`, `evidence`), and test/performance results from the package manifest's `evidence` list. Missing either renders "unknown".
- Renderer: resolve Playwright from the skill's own `scripts/node_modules` (installed once with `npm install --prefix scripts playwright@1.64.1` and `npx playwright install chromium`); never fetch at report time. If it is missing, keep the JSON and report the render as skipped.
- Report retries: only for a cycle whose checkpoint records `report.status` of `pending` or `failed`; accounting is frozen at `report.cutoff_at`. Terminal guards and the continuation prompt allow "retry report" alongside schedule and cleanup retries. Pre-change completed cycles have no `report` field and are never retried.

## Review Focus

- A Claude transcript shared with work outside the cycle window: only messages with timestamps inside `[started_at, ended_at or now]` count.
- A Codex session archived mid-cycle: found in `archived_sessions`.
- A model missing from `prices.json`: tokens shown, cost `null`, total cost marked partial.
- A checkpoint from before this change (no `phase_history` or `agents`): report renders with those sections marked unknown.
- Duplicate Claude messages (same `message.id` logged twice when streaming): counted once.

---

### Task 1: Collector

**Files:**
- Create: `skills/ios-weekly-iteration/scripts/cycle_report.py`
- Create: `skills/ios-weekly-iteration/references/prices.json`
- Test: `skills/ios-weekly-iteration/scripts/test_cycle_report.py`

**Interfaces:**
- Produces: `collect(checkpoint_path: str, repo: str, claude_root: str, codex_roots: list[str], prices_path: str, now: str) -> dict` and CLI `python3 cycle_report.py --checkpoint P --repo R --out JSON [--claude-root] [--codex-root ...] [--prices]`.
- `prices.json`: `{"as_of": "YYYY-MM-DD", "models": {"<model id>": {"source": url, "input": usd_per_mtok, "cache_write": ..., "cache_read": ..., "output": ...}}}`.
- Report dict keys: `cycle`, `app`, `phases` (list of `{phase, entered_at, exited_at, cost_usd}`), `agents` (list of `{kind, model, effort, role, purpose, started_at, ended_at, tokens: {input, cache_write, cache_read, output} | null, cost_usd | null}`), `totals` (`tokens`, `cost_usd`, `cost_partial: bool`), `shipped` (`items`, `commits`, `builds`, `feedback`, `review`, `posts`), `prices`.

- [ ] **Step 1: Write failing tests** with fixture files written into a temp dir:
  - `test_claude_usage_sums_in_window_and_keeps_final_snapshot`: two assistant ids inside the window, one outside, one id repeated with output 4 then 381 → output counts 381 once; 1h and 5m cache writes stay separate.
  - `test_codex_session_found_by_cycle_line_in_archive`: archived rollout whose injected-context user item lacks the line and whose delegated prompt contains `Cycle: c1` → matched; usage from deduped `token_usage_record`s; `cached_input_tokens` maps to `cache_read`, `input - cached` to `input`, reasoning stays inside output.
  - `test_codex_usage_outside_window_excluded`: a reused session with records before the cycle start → excluded.
  - `test_unknown_price_marks_partial`: agent model absent from prices → `cost_usd is None`, `totals.cost_partial is True`.
  - `test_missing_session_is_null_not_zero`: agent listed without a log → `tokens is None`.
  - `test_cost_split_by_phase`: Claude messages in two phases → `phases[i].cost_usd` matches per-message cost sums.
  - `test_legacy_checkpoint_renders_unknown_sections`: no `phase_history`/`agents` → `phases == []`, `agents == []`, no exception.
- [ ] **Step 2: Run** `python3 -m unittest skills/ios-weekly-iteration/scripts/test_cycle_report.py -v` → FAIL (module missing).
- [ ] **Step 3: Implement** `collect`. Claude: read `<claude_root>/<session_id>.jsonl` plus `<claude_root>/<session_id>/subagents/*.jsonl`, `type == "assistant"`, `message.usage`, dedupe on `message.id`. Codex: match by `codex_session_id` when recorded, else first `user` message containing `Cycle: <cycle_id>` (fallback: the agent's `session_match` text). Shipped: backlog items from the checkpoint/backlog artifact, `git log --format='%h%x09%aI%x09%s' <version_bump>..<source_commit>`, builds/feedback/review/posts from checkpoint fields. Fill `prices.json` from the Anthropic and OpenAI pricing pages with today's date.
- [ ] **Step 4: Run tests** → PASS.
- [ ] **Step 5: Commit** collector, prices, tests.

### Task 2: Renderer

**Files:**
- Create: `skills/ios-weekly-iteration/scripts/report-template.html`
- Create: `skills/ios-weekly-iteration/scripts/render_report.mjs`

**Interfaces:**
- Consumes: report dict from Task 1.
- Produces: `node render_report.mjs <report.json> <out.pdf>`; exits non-zero on failure without deleting the JSON. Resolves `playwright` from `skills/ios-weekly-iteration/scripts/node_modules` only; `scripts/node_modules` is gitignored and a `scripts/package.json` pins `playwright@1.64.1`.

- [ ] **Step 1:** Template sections in the approved order: header (app, version, dates, build, days, TestFlight builds, total cost with "partial" badge, tokens with cache-read share), What shipped table, phase timeline (inline SVG bars), Agents table, Cost by phase, Appendix (commits, agents with start/end, price table with `as_of`). `null` prints "unknown". A4, light only.
- [ ] **Step 2:** `render_report.mjs` injects JSON into the template, `page.pdf({format: 'A4', printBackground: true})`, closes browser in `finally`.
- [ ] **Step 3: Verify** with a fixture JSON from Task 1 tests: PDF exists, 2–3 pages, open the PDF and look at every page.
- [ ] **Step 4: Commit.**

### Task 3: Skill text, checkpoint contract, flow diagram

**Files:**
- Modify: `skills/ios-weekly-iteration/SKILL.md` (Start or resume; Working files delegation paragraph; section 6 before completion)
- Modify: `skills/ios-weekly-iteration/references/continuations.md` (checkpoint table; resume table row)
- Modify: `docs/flows/ios-weekly-iteration.html`, re-render PNGs and stamp, README row

- [ ] **Step 1:** SKILL.md: record the main session ID in `agents` at start and on change; append every delegate/subagent to `agents` with model, effort, role, purpose, child thread and times; put `Cycle: <cycle_id>` in every delegated prompt; append `phase_history` on each transition; before terminal cleanup run the collector then the renderer, save both into the release evidence location, commit, and report the PDF path, total cost and tokens; a render failure keeps the JSON and does not block completion.
- [ ] **Step 2:** continuations.md: add `phase_history`, `agents`, `backlog.items`, `app.version_bump_commit`, `report` (status pending/done/failed/skipped, cutoff_at, paths, SHA-256) rows; resume row "Cycle complete with report pending or failed → retry report only, frozen at cutoff_at"; update the terminal-cycle guards in SKILL.md and the continuation prompt template to allow that retry. Collector or renderer failure records `failed` and never blocks completion.
- [ ] **Step 3:** Flow HTML: "Cycle report" node before complete; `scripts/render-flows.sh ios-weekly-iteration`; look at both PNGs.
- [ ] **Step 4:** Run collector against the live ExplorerDex 1.10.0 checkpoint to prove it runs on real data (tokens non-null for both recorded agents).
- [ ] **Step 5: Commit** skill, references, HTML, PNGs, stamp together; push.
