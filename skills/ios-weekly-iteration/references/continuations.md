# Continuations and durable progress

Use this contract for a user-started cycle. A skill supplies instructions; persistent host scheduling supplies wakeups. Register and verify a wakeup before promising work will resume without the user.

## Project state

Resolve the repository root and the absolute path returned by `git rev-parse --path-format=absolute --git-path ios-weekly-iteration/active.json`. Resolve `ios-weekly-iteration/lock` through the same Git command. This keeps checkpoints and locks outside tracked app source. Keep deliverables in the project's established release paths.

On explicit user start, inspect any existing state. Resume a matching active cycle rather than overwrite it. If a different active cycle exists, ask which to finish or cancel. Archive terminal state by cycle ID before creating a replacement under a fresh explicit invocation.

Keep a JSON checkpoint with these fields. Null means not yet resolved; fill fields before dependent actions. Never fabricate an ID or approval.

| Field | Content |
| --- | --- |
| `schema_version` | `1` |
| `cycle_id`, `project_root`, `thread_id` | Unique cycle ID, absolute repository root, originating host thread |
| `started_by` | Explicit user request reference, timestamp, invocation evidence, and the `<AppName> <Version>` thread rename status |
| `phase` | `backlog`, `development`, `testing`, `preparation`, `submission`, `monitoring`, `complete`, or `cancelled` |
| `phase_history` | Ordered entries with `phase`, `entered_at`, and `exited_at` in UTC. The current phase's exit is null until transition. |
| `start_commit` | `HEAD` when the cycle started, before its first commit. The report counts commits from here. |
| `handoff` | Compact state for the next main session. See [Session handoff](#session-handoff). |
| `outcomes` | Results of earlier releases from `release_outcomes.py`, each with `overlaps` filled in. An empty list means none had a closed window; null means they were not measured. |
| `skills_used`, `skills_partial` | Unique skill names used across the whole cycle, including delegates and work after release. Mark incomplete coverage with `skills_partial: true`. |
| `agents` | Every main session, delegate and subagent. See [Agent identifiers](#agent-identifiers). |
| `wait` | Kind, reason, next check in UTC, and pending question evidence; null while working |
| `backlog` | Artifact path, revision identity, roadmap path, blob hash and milestone heading when a roadmap applies, gate waivers, and acceptance response reference. `backlog.items` contains each accepted item's `key`, `title`, `type`, final `status` and `evidence`. User-facing items add `visuals`: up to three `{path, caption}` entries with repository-relative JPEG or PNG paths. Technical-debt items add `metrics`: `{label, before, after, unit, better, source}` entries, where `better` is `lower` or `higher`. |
| `source_commit` | Source revision used to produce the current candidate |
| `app` | App name (`name`), App ID, platform, version string, version ID, build ID/number, submission ID, and `version_bump_commit` |
| `testing` | Thread rename status, simulator verification (device, candidate source, per-check results, screenshot paths, device-only checks), available-at UTC, readiness-at UTC, ready-question state/reference, tested build, `builds` with all verified TestFlight builds for this cycle, `held_commits` awaiting the next build with its planned time, `device_checks` as `{item, check, build, result, evidence, at}` entries where `result` is `pending`, `passed`, `failed` or `waived`, user completion response, last TestFlight feedback check UTC, and feedback items with source (thread message or TestFlight submission ID), build, status, and fixing build |
| `package` | Manifest path (`manifest`) and SHA-256 identity. The manifest has `source_commit` and an `evidence` list with test and performance results. |
| `submission_approval` | Exact package identity, user response reference, and time |
| `review` | Thread rename status, last observed state, observed-at UTC, approval evidence, and exact-version public-release evidence with its verified UTC release time (`released_at`), kept apart from polling times |
| `website` | `status` is `pending`, `staged`, `deploying`, `blocked`, `verified`, `unchanged`, `not_applicable` or `deferred`. Track `url` (canonical), `summary`, `reason`, source location, route and push triggers, candidate and asset hashes, staging path, checks, authorization, attempt ID, `revision`, `deployment_id`, `verified_at` (UTC) and `evidence` (durable paths). |
| `publishing` | Thread rename status, intended account and route, authentication status, public-release trigger, user choice for optional feature posts, and a post list. Each entry has a stable key, release/feature kind, selected/skipped state, video/caption paths and hashes, status, attempt identity, provider draft or scheduled-post ID, and preview link |
| `report` | `status` is `pending`, `done`, `failed` or `skipped`. Set `pending` with fixed UTC `cutoff_at`, copied from `review`'s saved `released_at`, before collection. Record the website status as `website_status` and the exported `skills_used` and `skills_partial` as a snapshot. Record `json_path`, `json_sha256`, `pdf_path` and `pdf_sha256` for available outputs, and the error or skip reason when applicable. Use `skipped` for an explicit user waiver. Renderer dependency skips record `failed` so the user can retry after setup. Pre-change completed cycles have no report field. |
| `working_files` | Absolute work root, outside paths registered before use with their writer and `temp` or `keep` kind, superseded-build pruning status, terminal cleanup status, deleted paths with bytes freed, and skipped paths with reason |
| `schedules` | Owned task IDs, purpose, creation request ID, bound thread, and returned next-run time |
| `updated_at` | Last saved UTC timestamp |

Derive stable package identity from a saved manifest containing exact app/version/build IDs, source revision, metadata diff or file hashes, selected post keys, and release behavior. Video and caption hashes live in `publishing.posts`, outside the package identity, because the videos are made after submission. A new identity invalidates prior submission approval. Preserve actual user replies as evidence or reference retrievable originating-thread messages. Never store credentials, tokens, or private key contents.

List every selected post key in the package. For an older checkpoint with a single video and caption, preserve its release-only scope; extra files on disk do not select feature posts. Record an explicit later request to publish additional posts with its own asset identities and user evidence. A request after cycle completion uses separate durable publishing state and receipts, leaving the submitted package immutable. It is a publishing follow-up, not a new release cycle or a reason to renew or repeat the completed App Store submission.

Hold exclusive mutation ownership while reading, changing, and saving state. Save JSON to a temporary file in the same directory and atomically replace the checkpoint. Check its identity before writing so another cycle cannot be overwritten.

Acquire ownership with atomic directory creation at the resolved lock path. Record cycle ID, thread ID, operation ID, and acquired time in the lock. Release in `finally` after each bounded action and save; do not hold it while waiting for the user, a timer, or CI. An overlapping continuation leaves work to the current owner.

An old timestamp alone does not prove ownership ended. Inspect the host's run/thread state. Recover a lock only after proving its operation has stopped and reconciling any external action it might have performed. If ownership cannot be resolved, ask rather than stealing it.

## Agent identifiers

Each `agents` entry has `kind`, `model`, `effort`, `role`, `purpose`, `started_at` and `ended_at` (UTC). Leave the end null while the agent runs. Capture `child_thread_id` returned by delegation. Keep the transcript identifiers as separate fields:

| Kind | Transcript fields |
| --- | --- |
| `claude-main` or `claude-delegate` | `session_id` of the main or independent Claude transcript |
| `claude-subagent` | Parent `session_id` and subagent `agent_id` or transcript filename |
| `codex` | `codex_session_id` when known. Otherwise include a distinctive `session_match` substring from the delegated prompt. Always include the standalone `Cycle: <cycle_id>` line. |

Record each fresh main session as its own entry with its own `session_id` or `codex_session_id`. Usage from an unrecorded session is missing from the report.

## Session handoff

A handoff replaces the main session while the thread stays the same. Do it at the points listed in the skill's [fresh sessions](../SKILL.md#fresh-sessions) section.

Hand off only when nothing depends on the current session: no running delegate, background command or schedule run, no held lock, no external action with an unknown result, and no question whose delivery is unconfirmed. Finish or reconcile those first.

1. Save `handoff` in the checkpoint: `at` in UTC, the phase, the next action, the current build and source commit, open feedback, unanswered questions with their exact wording, and every standing user instruction and decision still in force, even when another field also stores it. Name the few checkpoint fields and files the next action needs. Keep it under about 1,500 words and replace the previous one.
2. Close this session's `agents` entry with its `ended_at`.
3. In T3 Code, call `t3_thread_send` on this thread's own ID with `freshContext: true`, `mode: "queue"`, a stable `clientRequestId` for this handoff, and the continuation prompt below. Then end the turn. Do not use a schedule for this: a scheduled fresh session is a side conversation, and the user's next message would return to the old one.

The new session adds its own `agents` entry, reads `handoff`, then reads only the checkpoint fields it needs. Checkpoints can reach hundreds of kilobytes, so extract fields with a script instead of printing the file. Read thread messages sent after `handoff.at` with `t3_thread_read` before acting, since the user may have replied in between.

If the send fails, reopen the `agents` entry and continue in the current session. A handoff grants no approval and changes no gate. Only the main session hands off. When a scheduled check reaches a handoff point, such as delivering a build, it saves its results and the main session hands off on its next turn.

## Resume decision

Read the checkpoint and originating user context before doing work. Verify the requested cycle, project, thread, explicit-start evidence, branch, candidate source/build, and outstanding user gate. Missing, mismatched, cancelled, or completed state is an exit, never a new start. A matching terminal cycle may retry its recorded owned-schedule and working-file cleanup. A matching completed cycle may also retry a report whose recorded status is `pending` or `failed`, using its original `cutoff_at`. Leave pre-change completed cycles without a `report` field alone. Disable a stale continuation only after verifying its ownership.

If the agent's own main commits after the candidate only contain known release artifacts, record that relationship. If other source changed since the candidate, inspect it before using the candidate or its approvals. Do not assume latest build means intended build.

Choose the next action from the saved phase:

| Situation | Next action |
| --- | --- |
| Matching active cycle whose checkpoint lacks `working_files` | Create the work root, record it, then continue the saved phase with all new builds there |
| Active cycle missing `website` | Discover the associated site. Catch up on preparation for the saved phase without replaying completed actions or changing submission approval. |
| Active cycle missing `start_commit`, `handoff` or `outcomes` | Leave `start_commit` empty unless `baseline_commit` or the history proves it. Start handing off at the next listed point. Skip `outcomes` once the backlog is accepted. |
| Active cycle in development or testing, missing `device_checks` | Build the list from device-only checks already recorded under any name, such as `device_only` or `device_only_checks` in `testing` or its simulator results. Keep results the user already gave. If none are recorded, derive them from the accepted items. Always add the launch check for the exact build to be submitted. |
| Active cycle past testing, missing `device_checks` | Continue. Never reopen testing for this. |
| Accepted backlog, no App Store version draft | Create the draft, then develop |
| Accepted backlog, development unfinished | Develop immediately |
| Fixes held for the next build | Deliver them at the planned time in one build |
| CI or TestFlight not ready | Reconcile exact pipeline/build; register an external check if needed |
| Testing before deadline | Collect new TestFlight feedback and crashes, handle incoming feedback, then yield to the next feedback check or readiness check |
| Testing due, fixes held | Ask after their scheduled build is available |
| Testing due, no completion response | Retain a recovery wakeup, deliver readiness once, then disable after delivery is established |
| Readiness already asked, no reply | Retain question and wait without duplicate prompts |
| User finished testing, device checks unanswered | List them once and ask whether they passed or should be skipped |
| User finished testing, blockers resolved, every device check passed or waived | Prepare package and privately stage affected website updates |
| Instagram connection unavailable before public release | Record deferred sign-in; continue the current phase under its existing gates |
| Package ready, no matching submission go | Present package and ask go |
| Matching go saved | Validate and submit, reconciling remote state first |
| Submission confirmed, selected videos not all verified | Generate or finish the missing videos alongside review checks |
| Submitted version pending | Register or retain a review continuation every 12 hours |
| Exact version approved, not publicly released | Finish missing or stale videos, captions and staged website changes. Keep production unchanged and wait for public release under the configured manual or automatic policy |
| Exact approved version publicly released | Verify release evidence, reconcile the website deployment alongside the report with its cutoff at release, finish any unverified selected videos, verify target-account authentication, then complete the Instagram step |
| Some selected posts created, others not | Preserve created post receipts; create or reconcile only the missing selected posts |
| Released, any posting or completion row | Reconcile the report first: create it if absent, retry `pending` or `failed` at its saved `cutoff_at`, leave `done` or `skipped` alone |
| Website pending, staged, deploying or blocked after release | Reconcile the site independently of post receipts. Keep the cycle active until verified, confirmed unchanged, absent or explicitly deferred. |
| All remaining posts scheduled, named removals recorded and website resolved | If a completed report differs from the current website status, sorted skill list or coverage, refresh it once at the same cutoff. Disable schedules and complete the cycle. Never check post publication afterwards. |
| Cycle complete with report `pending` or `failed` | Retry report only at its saved `cutoff_at`. Resume no release or publishing actions. |
| Cycle complete or cancelled, working-file cleanup unfinished | Retry cleanup only; take no release or publishing action |

Save an impending question before asking with status `pending`; after the tool or message succeeds, save status `sent` and its evidence. Keep the readiness recovery wakeup enabled until delivery is established from a successful send result or originating-thread evidence. Following interruption, reconcile that thread before sending: an existing delivered question is recorded without sending another; an undelivered pending question is sent under the retained recovery wakeup. Disable the wakeup only after establishing delivery. User replies resume the same phase and consume only the gate they actually answer.

## T3 scheduling

Discover the live `schedule_task`, `list_scheduled_tasks`, and `update_scheduled_task` schemas. Read capabilities and use the supported T3 transport. Stay in the originating thread; do not create top-level conversations for continuations.

Create a schedule only after a user-started checkpoint exists. Bind to the current originating thread with `bindToCurrentThread: true`. Set `freshSession: true` on recurring feedback and review checks, so a check that finds nothing does not reload the whole conversation. Such a check runs beside the main conversation: it starts from the checkpoint, saves everything it learns there, and records its own `agents` entry. The user's reply reaches the main session, which must reload `updated_at` and the changed fields before acting on it. Pass a structured object, never JSON text. Use a stable creation `clientRequestId` for that cycle and wait occurrence; preserve it across retries.

For testing, compute `readiness_at = available_at + 48 hours`. Check once a day: use a positive interval in milliseconds equal to the smaller of 24 hours and the remaining time until readiness, or a daily fixed-time schedule at the readiness time of day. On each wakeup before readiness, collect TestFlight feedback, save the check time, and keep the next run no later than readiness. When due, first update the same owned schedule to `{"type":"interval","everyMs":300000}` and verify it remains enabled. This five-minute recovery interval stays active while question delivery is pending. If already due without an owned task, establish this recovery wakeup before sending. Then reconcile thread evidence, deliver the readiness question only if absent, save delivery evidence, and disable the owned wakeup. A crash after sending but before saving is recovered by finding the delivered question; a crash before sending retains an automatic retry. Do not silently move the testing deadline when a replacement build appears. When the user extends testing, record the new check and a new wait occurrence.

For review and automatic-release availability checks, use `{"type":"interval","everyMs":43200000}` for a 12-hour cadence. Apply a user-requested cadence change to the existing owned schedule and checkpoint; do not create a duplicate. A manual-release decision remains a user gate; do not silently release the app. For CI or build processing, use the project's existing watcher when available; otherwise schedule a suitable bounded check using the same ownership rules. One active owned continuation is sufficient for the current wait; let the daily feedback check also deliver held fixes when their times match. Update an existing schedule in place to change its session mode or time.

Give the task a title containing cycle ID and purpose, and use this continuation prompt with resolved values:

```text
Cycle: <cycle_id>
Continue $ios-weekly-iteration cycle <cycle_id>, previously started explicitly by the user, in project <absolute_project_root> and originating thread <thread_id>. Read `handoff` and only the fields you need from checkpoint <absolute_state_path>, then references/continuations.md. Record this session in `agents`. Read thread messages newer than handoff.at. Resume only that matching active cycle; missing or terminal state must not start a cycle, and a matching terminal cycle may retry recorded schedule and working-file cleanup. A matching completed cycle may also retry its report only if report.status is pending or failed, with accounting frozen at report.cutoff_at. Reconcile phase, user responses, candidate identity, outstanding external actions, and owned schedules before taking the next authorized action. This wakeup grants no backlog acceptance, testing completion, or submission approval.
```

Save and inspect returned `scheduledTaskId`, `boundThreadId`, `enabled`, and `nextRunAt`. Confirm the binding and next run, then report the next check to the user. Schedule registration is part of the user-started workflow, not automatic activation of an unstarted skill.

Before creating a replacement or retrying an uncertain creation, list tasks in the originating project. Match cycle ID, purpose, prompt identity, and bound thread. Reuse the matching owned task; disable extra owned matches after reconciliation. Never disable unrelated tasks. Scheduler and checkpoint writes are separate operations, so save pending creation intent first and reconcile incomplete results on resume.

Once a user-gate question is confirmed delivered, disable periodic checks that would repeat it. A pending, undelivered readiness question retains its recovery check. A reply resumes the workflow through the originating thread. Use an absolute deadline rather than a long running sleep. On completion or user cancellation, disable all tasks owned by the cycle and verify the returned state before recording cleanup complete. If disable fails, retain IDs for retry; terminal state still prevents queued wakeups from performing release work. A terminal checkpoint permits retrying recorded owned-schedule cleanup without resuming release or publication actions.

If persistent scheduling is absent or unsupported, preserve progress and explain that automatic wakeups are unavailable in this host. Resume when the user returns. Do not install a daemon, modify a VPS, or claim an unregistered background runner is active.

## External action recovery

Before submission, save intended app/version/build/package identity. After an uncertain outcome, query asc for the exact version and submission before attempting again. Continue an existing matching draft or active submission under the appropriate asc skill. A newer or different build needs fresh approval.

Before a production website write, confirm the exact version is publicly available and the target is still current. Save intent, target, expected revision or content hashes and attempt ID before any push or deployment. On resume, compare provider history and live content with that intent. Verify a matching deployment, wait on one in progress, or retry a confirmed failure after fixing its cause. Recheck cache propagation before redeploying. If the result is ambiguous or a newer release supersedes this one, preserve evidence and resolve the discrepancy without overwriting newer work. Never repeat a confirmed deployment or publish from a terminal cycle.

Only `verified`, `unchanged`, `not_applicable` and `deferred` resolve the website step. Recheck an unchanged assessment against the final release. Record user evidence for deferral and preserve any staged work outside the cleanup root before closing. If deferred or blocked, record the reason and next action. Never treat missing access as an absent site.

Before Instagram publishing, verify public App Store availability of this cycle's exact approved version and save the release evidence. An approval without public release retains all selected posts without publishing. Confirm target-account authentication at publication time; missing sign-in earlier does not block generation or App Store submission. For each selected post, save the target account, media and caption identity, attempt ID, and the provider's draft or scheduled-post ID. Prefer provider idempotency support where available. On timeout, inspect that operation and the route's drafts using the project's supported route. Save a matching created post rather than creating it again. Preserve successful entries while reconciling unfinished ones; never restart the entire post set. If absence or success cannot be established reliably, request the user's help resolving the outcome.

On rejections, missing access, or changed product requirements, keep the cycle identity and completed work. Continue independent authorized preparation or diagnosis. Ask only the question blocking dependent work, and require a renewed go if a repaired release materially changes its package.

## Working-file cleanup

Cleanup may delete only three kinds of path: the cycle's work root, outside paths registered as `temp` in `working_files`, and archives or IPAs this cycle created for candidates that never reached TestFlight or the App Store. Keep archives of every distributed build for its dSYMs.

Check each path before deleting it:

1. Resolve it with `realpath`. Skip it if it is not under the work root or a registered outside path, or if a symlink inside it points elsewhere.
2. Skip it if Git tracks any file under it, or if the package manifest, evidence, publishing receipts, publishing follow-up state or any checkpoint field other than `working_files` references anything under it.
3. Skip it while anything may still use it: a process with an open file, working directory or argument inside it; an active or queued SimLease job or session that names it in `simlease status`; a running owned agent or delegated task; an open Xcode workspace whose DerivedData it is.
4. Delete it, then record the path and bytes freed. Record each skipped path with its reason and keep it.

An active cycle whose checkpoint predates `working_files` gets its work root on resume; a terminal one does not. Register an earlier build folder outside it as `temp` only when this cycle's own records show the cycle created it; leave other folders alone.

Save cleanup progress in the checkpoint, never inside the work root. Run these checks in both passes. Prune superseded candidate builds once the user confirms testing is complete. Run terminal cleanup only after owned schedules are disabled and the cycle is either complete, with the website resolved and every selected post created and scheduled or removed, or explicitly cancelled. Do not uninstall the app or erase simulator data; the simulator belongs to SimLease and the next cycle. A terminal checkpoint allows retrying cleanup without resuming release or publication actions.
