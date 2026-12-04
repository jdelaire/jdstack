# ios-weekly-iteration cycle report

## Intent

At the end of every cycle, the owner gets a PDF showing what the cycle cost and what it shipped. The report is for the owner only. It is used to compare cycles over time.

## Goals

- One PDF per cycle, 2 to 3 pages, in the layout the owner approved on December 5, 2026: a header (version, build, dates, total cost and tokens), what shipped, a timeline of phases, agents, cost by phase, and an appendix (commits, delegated tasks with start and end times, the price table used).
- Exact token counts per agent from local session logs. Cost is an estimate at published API prices.

## Non-goals

- Cost per backlog item.
- Billing reconciliation with a subscription.
- Reports for cycles that finished before this change.

## Anti-goals

- A report that silently invents numbers. Missing sessions or unknown prices show as "unknown", never as zero.
- Any network call, upload or posting.

## Approaches

1. **Agent writes the report by hand at the end.** Simple, but the numbers depend on the agent reading thousands of log lines and are not reproducible.
2. **A bundled script collects the data and renders the PDF (chosen).** `scripts/cycle_report.py` (Python standard library) reads the checkpoint, Git, Claude transcripts and Codex session logs, writes `report.json`, fills an HTML template and prints it to PDF with Playwright's bundled Chromium, which this repository already requires. Reproducible and re-runnable.
3. **Markdown plus pandoc.** Adds a dependency the machine may lack and gives weaker control of the layout.

## Design

- **Checkpoint additions.** `phase_history`: each phase entry and exit in UTC. `agents`: every session the cycle used, with kind (`claude-main`, `claude-subagent`, `codex`), model, effort, role, purpose, start and end, and the session identifier: the Claude session ID for the main thread, and for Codex children the child thread ID returned by `delegate_task`.
- **Finding sessions.** The main thread records its Claude session ID at cycle start and again whenever it changes. Claude subagent transcripts are read from that session's `subagents` folder. Every delegated prompt includes the line `Cycle: <cycle_id>`. The script finds Codex sessions under `~/.codex/sessions` whose first user message contains that line. Any agent listed in the checkpoint that has no matching log is reported as unknown.
- **Tokens.** Claude: the sum of `usage` per assistant message (input, cache write, cache read, output) inside the cycle window. Codex: the last `total_token_usage` in each matching session (input, cached input, output, reasoning).
- **Cost.** `references/prices.json` lists, per model, the price per million tokens of input, cache write, cache read and output, with its source and as-of date. The table is printed in the appendix. Costs are attributed to a phase by message timestamp.
- **What shipped.** Accepted backlog items with their type and final status, from the backlog artifact and the checkpoint. Commits from the version bump to the submitted build's source commit. Test and performance results the package cites. TestFlight builds, feedback items and their fixes. Review dates and post URLs.
- **Output.** `<release evidence>/<version>-cycle-report.pdf` and the `report.json` beside it, committed with the cycle's final records. Rendering happens before terminal working-file cleanup. A failed render keeps `report.json` and is reported, but does not block completing the cycle.
- **Skill text.** One new step in "Monitor and publish" before the cycle is marked complete. The checkpoint fields go in `references/continuations.md`. The flow diagram gets a "cycle report" node before "complete".

## Left to the builder

The template's styling, chart drawing (inline SVG) and the script's internal structure. Prices are filled in from the providers' published pricing pages at build time, with the date checked.
