# Multiple subgen workers: ordered failover, then parallel work (#674, #679)

Status: design, 2026-12-14. Phase 1 is what gets planned and built first; phase 2 is
described so phase 1 does not paint it into a corner.

## Why

Two users asked for the same thing from different setups:

- **#679**: Subarr runs on a small NAS and points at a subgen on the user's PC, which
  is often switched off. They want a second, fallback subgen (on the NAS) that takes
  work when the first is unreachable, in priority order.
- **#674**: one subgen runs 24/7 on a server, and three more run in parallel on a
  gaming PC that is only on part-time (several instances on one GPU out-run one,
  because stable-ts does single-threaded work around Whisper). They want Subarr to
  drive all of them, never send one file to two instances, and tolerate an instance
  going offline.

Today Subarr drives exactly one `SUBGEN_URL`. Phase 1 (an ordered worker list with
failover) fully covers #679 and #674's offline point; phase 2 (parallel distribution)
covers the rest of #674.

## Goals

1. An ordered list of subgen workers, configured in Settings → Subgen.
2. New queue work goes to the highest-priority worker that is reachable and mounts the
   job's library (phase 1); later, spread across all such workers (phase 2).
3. Each job records which worker took it.
4. A worker that goes offline does not strand its jobs: they are handed to another
   worker once, automatically.
5. A single-worker install behaves exactly as today: same settings, same requests,
   same UI apart from wording, no migration the user must act on.

## Non-goals (for now)

- A separate proxy/front-end service that spreads work across subgens. Rejected for
  now (see Approaches); the pool in this design is the piece that could be lifted out
  into one later.
- Tuning, the kwargs editor, docker log reads, container restart and compose reads for
  any worker other than worker 1.
- Per-worker feature routing (sending a job only to workers that support a feature it
  needs). Features are gated on all enabled workers instead (see Capabilities).
- Bazarr's own Whisper provider. Bazarr talks to subgen directly, outside Subarr; it is
  unaffected.
- Load-aware or GPU-aware scheduling beyond each worker's reported concurrency.

## Anti-goals (a failure even if it works)

- A single-worker install changes behaviour, request shape or settings layout in any
  way a user would notice.
- A file that crashes subgen knocks out every worker in turn (the infinite-resubmission
  class the restart handling was built to avoid; see `pending_queue.resolve_orphaned_submitted`).
- One file transcribed on two workers at once in the normal (non-failover) path.
- The outage banner fires while another worker is happily taking work.

## How it works today (grounding, from the code at 857cc0a)

- One `SubgenClient` in `app.state.subgen` (`app.py:328`), bound to `settings.subgen_url`.
  Every consumer resolves it through `subgen_provider=lambda: app_.state.subgen`. A UI
  save rebuilds it live (`routers/onboarding.py:_rebuild_runtime_clients`). Env
  `SUBGEN_URL` beats `subarr-overrides.json`, which beats `http://subgen:9000`.
- Jobs are tracked **by path**, not by a subgen job id: `/batch` returns counts only.
  The link is the subgen-space path from `paths.canonical_to_subgen_batch()`, matched
  against `/queue` item paths (feeder, completion watcher); restart reconcile matches by
  basename.
- Path mapping is **per library**: `Library.subgen_prefix` (`libraries.py`), library 0
  built from `subgen_media_prefix`; `paths.subgen_to_canonical` picks the longest
  matching library prefix.
- Feeder (`pending_feeder.py`, 5 s): reads `/queue`, keeps an in-flight reservation
  dict `_inflight[sg_path]`, fills to `queue_target_depth`, capped by
  `caps.concurrent_transcriptions`. Completion watcher (30 s): a path leaving the queue
  is finished, then checks for the sidecar. Optional completion webhook
  `POST /api/queue/subgen/webhook/completed` (no worker identity in its payload).
- Watchdog (`subgen_watchdog.py`, 30 s): outage after 2 failed probes; restart =
  `patch_rev`/`version` change or an unreachable bounce; `_on_subgen_restart`
  (`app.py:989`) marks unfinished "ok" scan rows `orphaned` ("Lost on restart", manual
  requeue); `resolve_orphaned_submitted` deletes submitted rows subgen no longer lists
  after 60 s.
- One global `app.state.subgen_caps` (`SubgenCapabilities`, about 25 flags plus
  `concurrent_transcriptions`, `runtime_models`, patch rev) read by scheduling,
  coverage, `submission_language`, the arena and settings gates.
- Tables: `pending_queue` (status `pending|submitted|done|error`, no worker column),
  `scans` (`results_json` per path), `subs_generated` ledger (`scan_id`, `queued_at`,
  `completed_at`, `outcome`). Latest migration is `035`.

## Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | **A `SubgenPool` in place of the single client**, exposing the same methods; routing, failover, per-worker paths and combined capabilities live inside it. Only worker-sensitive callers change. | Fewest moving parts; single-worker case stays byte-identical. Risk: an assumption hiding in an unchanged caller, so every pass-through method gets a two-worker test. | **Chosen** (Judd, 2026-12-14) |
| B | Remove the single client; every call site picks a worker explicitly. | No hidden assumptions survive, but about three times the change, landing in arena/LID/forced-segment code unrelated to failover. | Rejected |
| C | A separate proxy that looks like one subgen and fans out. | Cannot do per-library paths, ownership or the one-hand-off rule without duplicating Subarr's state; a second product to ship and support; every user deploys a new container. | Rejected for now (Judd: too big a change now; the pool can be extracted later) |

## Decisions (Judd, 2026-12-14)

1. **Two phases**: phase 1 ordered failover; phase 2 parallel distribution.
2. **Same version, per-worker paths** (option B of three): workers may mount media
   differently; Subarr warns when worker versions differ.
3. **Paths inherit plus override**: every worker uses each library's existing
   `subgen_prefix` unless a per-library override is set on that worker. An override
   may also say **not mounted**: that worker never gets that library's jobs, and they
   wait (not fail) when no worker that mounts it is reachable.
4. **One automatic hand-off per job**: when a worker has been unreachable for a grace
   period (default 5 minutes), its unfinished jobs go back into the queue for the next
   eligible worker. A job may be handed off automatically at most once; a second loss
   falls to today's "Lost on restart" for manual requeue. If the original worker comes
   back still listing a handed-off job, Subarr cancels it there when that worker
   supports `queue_cancel`, otherwise lets it finish (it writes the same sidecar name:
   wasted GPU, not a wrong result).
5. **Approach A** (the pool).
6. **A restart is handed off like an outage**: a worker that restarts (version/patch-rev
   change or an unreachable bounce) and no longer lists its jobs has them handed off
   automatically under the same once-per-job rule, without waiting for the grace period;
   a second loss still falls to "Lost on restart".
7. **Extra workers must run subarr-subgen with `/queue` and `/batch`**: adding a worker
   whose probe lacks `has_queue` or `has_batch` is refused with a clear message (in the
   test button and on save). Worker 1 keeps today's vanilla-subgen compatibility mode,
   and while worker 1 lacks `/queue` no extra worker can be enabled.
8. **Disable drains**: disabling a worker stops new work at once, hands its queued
   (not yet processing) jobs to other workers (cancelling them on the worker), lets the
   job it is transcribing finish there, then the worker turns off. It shows
   "Draining (N left)" with a **Stop now** button that hands everything off at once and
   accepts the duplicate work.
9. **Pause keeps, and a per-worker offline policy** (Judd, 2026-12-14, on the question
   "what if the user wants the jobs kept for that worker?"):
   - **Pause** stops new work for the worker but keeps its jobs: anything it already
     lists stays there, and jobs Subarr holds for it are sent back when it is resumed.
   - Each worker has **When offline: hand off its jobs (default) / keep them for it**.
     With "keep", its lost jobs are held in Subarr's queue marked for that worker and
     resubmitted to it when it returns; they never go to another worker. A job it was
     transcribing when it dropped restarts from scratch.
   - Held jobs are kept by Subarr, not by subgen: our image bakes `QUEUE_FILE=` (off),
     so a subgen that restarts or shuts down loses its own queue
     (subarr-subgen `docs/port-2026.12.2-plan.md` D5).
   - Guards: the Queue page lists held jobs per worker with **Hand off now**, and the
     health page warns when a worker has been gone over 24 h with jobs held for it.
10. **Priority as levels**: each worker has a level number (1 = first choice). Phase 1
    uses the lowest level that has an eligible worker, ties broken by list order. In
    phase 2, workers on the same level share work and higher levels stay fallback-only
    (#674: the three PC instances on level 1, the server on level 2; #679: the PC on
    level 1, the NAS on level 2). Shown in the UI as a level number next to each worker.

## Design (phase 1)

### Workers and settings

- A worker is `{id, name, url, state, level, offline_policy, path_overrides}`:
  `state` is `active | paused | draining | disabled` (decisions 8, 9); `level` is an
  integer >= 1 (decision 10); `offline_policy` is `hand_off | keep` (default
  `hand_off`); `path_overrides` maps a library slug to either a subgen prefix string or
  the not-mounted marker. "Enabled" throughout this document means state `active`,
  `paused` or `draining` (the worker is still polled); only `active` workers take new
  work.
- **Worker 1 is always the existing configuration**: its URL is `subgen_url` with the
  same env authority (`SUBGEN_URL` wins, UI cannot overwrite it), its paths are the
  libraries' own `subgen_prefix`. It cannot be deleted, only reordered or disabled when
  another enabled worker exists. *(My call: keeps every existing install and the env
  contract unchanged.)*
- Additional workers persist in `subarr-overrides.json` under a new `subgen_workers`
  key, with the same read-failure protection `rebuild_libraries` has (#483: an
  unreadable store must not silently delete workers for one load).
- Worker ids are stable strings generated on creation (never the list index), so
  reordering does not reassign jobs. Worker 1's id is the constant `primary`.
- Settings → Subgen: the URL editor becomes an ordered list (name, URL, enabled, test
  button reusing `_test_subgen`, move up/down, remove), each worker with a collapsible
  per-library path table showing "inherit (`/media/Movies`)", an override, or "not
  mounted". With one worker the card looks as it does today plus an "Add worker"
  button. Capabilities, per-file task, kwargs and concurrency cards stay, labelled as
  worker 1 where they are primary-only.
- Optional env `SUBGEN_WORKERS` is **not** added in phase 1. *(My call: #674 suggested a
  comma list, but paths and names do not fit one; the UI list is the contract. Revisit
  on request.)*

### The pool

- `SubgenPool` replaces the object in `app.state.subgen`; `subgen_provider` returns it.
  It holds one `SubgenClient` per enabled worker plus per-worker state (last caps,
  reachability, unreachable-since).
- **Pass-through methods** (`detect_language_robust`, `asr`, `status`, the arena calls)
  route to the **selected worker**: the `active` worker on the lowest level (ties by
  list order) that is eligible (see Fable item 1 below) and, when the call names a
  file, mounts that file's library. Path arguments
  are translated with that worker's mapping. With no eligible worker they raise the
  same `SubgenUnavailable` callers already handle.
- **Queue methods** become worker-explicit inside the pool API used by the feeder,
  watcher, queue router and dashboard: `queue(worker_id)`, `queue_all()` (returns
  per-worker results, an unreachable worker as an error entry, never an exception for
  the whole call), `batch(worker_id, ...)`, `queue_cancel(worker_id, ...)`.
- **Primary-only methods** (`post_config`, the config-switch poll, everything in
  `docker_client.py`) always target worker 1.
- `pool.workers` exposes the list for UI and telemetry.

### Path mapping

- `paths.canonical_to_subgen_batch(canonical, worker=None)` and
  `paths.subgen_to_canonical(subgen_path, worker=None)` gain an optional worker; with
  `None` (and for worker 1) the output is byte-identical to today.
- Effective prefix for (library, worker) = the worker's override for that slug, else the
  library's `subgen_prefix`. Not-mounted means the worker is ineligible for that
  library; `canonical_to_subgen_batch` raises for that pair rather than guessing.
- Reverse mapping uses **the reporting worker's** prefixes: `/queue` items are
  translated with the worker whose `/queue` they came from. The completion webhook has
  no worker identity, so it tries each worker's mapping and accepts the unique match;
  an ambiguous path (two workers share a prefix, the #674 case) resolves to the open
  ledger row for that canonical path, which is unique per path by the existing dedup.

### Job ownership (migration 036)

- `pending_queue.worker_id TEXT` and `subs_generated.worker_id TEXT`, both nullable;
  `NULL` reads as `primary`, so existing rows and single-worker installs need no
  backfill. Each scan path result in `scans.results_json` also records `worker_id`.
- New columns `pending_queue.handoff_count INTEGER NOT NULL DEFAULT 0` and
  `pending_queue.handed_off_from TEXT`.
- `worker_id` is set at submit time (when the feeder chooses the worker), never at
  enqueue time.

### Feeder (phase 1 routing)

- Each tick: `queue_all()`. Eligible workers for a job = enabled, reachable (per the
  watchdog), and mounting the job's library; a job held for a worker (offline policy
  `keep`, or a paused worker's job) is eligible only for that worker. Phase 1 picks the
  **first eligible by level, then list order**; depth and capacity (`queue_target_depth`,
  `concurrent_transcriptions`) are computed against **that worker's** queue and caps.
- `_inflight` reservations become keyed by `(worker_id, sg_path)`.
- The "already in subgen's queue, adopt instead of resubmit" rule checks **every**
  worker's queue for the path, so a job is never sent to a second worker while a first
  still lists it.
- A job whose library no reachable worker mounts stays `pending` and is skipped this
  tick (it does not block jobs behind it).
- A failed `/queue` read on one worker skips only that worker for the tick.

### Watchdog, outage and hand-off

- The watchdog probes every enabled worker on its 30 s cadence and keeps per-worker
  caps, `_consecutive_unreachable` and `unreachable_since`.
- Restart detection (version/patch-rev change or unreachable bounce) runs **per
  worker**, and `_on_subgen_restart` reconciles only that worker's rows (matched by
  `worker_id`, NULL as primary).
- **Hand-off**: when a worker has been unreachable for `SUBGEN_HANDOFF_GRACE_S`
  (default 300) its `submitted` jobs with `handoff_count == 0` are reset to `pending`
  with `worker_id` cleared, `handoff_count = 1`, `handed_off_from = <worker>`, keeping
  their queue position; the matching open ledger row is closed as handed off (not
  completed) and the scan result marked so. Jobs with `handoff_count >= 1` take today's
  "Lost on restart" path instead. A detected **restart** of a worker triggers the same
  hand-off immediately for the jobs it no longer lists (decision 6). Details of the
  store method, statuses and outcome are in "Resolved after the builder check" item 6.
- **Return of the original worker**: see "Resolved after the Fable review" item 2,
  which replaces the first draft's rule here.
- **When the hand-off fires** is decided by the per-worker generation rule in Fable
  item 1, not by the grace timer alone; a worker with offline policy `keep` holds its
  jobs instead of handing them off (decision 9).
- The **outage banner** shows only when no enabled worker is reachable. A per-worker
  "offline since" appears on that worker's dashboard tile instead.

### Completion watcher

- Matches `provenance.pending()` rows against **their own worker's** `/queue` (NULL as
  primary). A row whose worker is unreachable is skipped (not completed) that pass,
  which today happens implicitly because the whole pass is skipped.

### Capabilities and version warning

- Per-worker `SubgenCapabilities` snapshots. `app.state.subgen_caps` becomes the
  **combined** snapshot. **Liveness fields** (`reachable`, `has_queue`, `has_batch`)
  are true when **any** enabled worker is reachable and has them, so one worker being
  off never blocks scans, the watcher or the dashboard. **Feature flags** (the
  `per_request_task`, `audio_language_override`, `ignore_forced_subtitles`, ... family)
  are true only when true on every enabled worker **that has been probed**, and this
  combined value is used ONLY for settings/UI gates and planning defaults; the send
  path reads the dispatch worker's own caps (Fable item 4). `queue_cancel` is read per worker
  wherever a cancel targets a specific worker; `concurrent_transcriptions` and `runtime_models` stay per worker
  (the feeder and setup flow read the worker they act on); identity fields
  (`version`, `patch_rev`, `is_subarr_subgen`) come from worker 1. *(My call: keeps all
  existing readers working unchanged and makes "a feature is on" mean "safe whichever
  worker takes the job".)*
- When enabled workers report different `version` or `subarr_subgen_patch_rev`, the
  Settings card and the health page show a warning naming each worker's version.
- Telemetry keeps its current fields from worker 1 and adds `subgen_worker_count`.

### Queue and dashboard UI

- Queue page: Processing and Queued gain a worker label per row when more than one
  worker is configured; history rows show the worker; a handed-off job shows
  "handed off from <name>".
- Held jobs (offline policy `keep`, or a paused worker) appear in the Pending list as
  "held for <name>" with a **Hand off now** action that clears the hold (it does not
  count against `handoff_count`, because the user chose it).
- Settings worker list: per worker a level number, a state control (Active / Pause /
  Disable, with "Draining (N left)" and **Stop now** while draining) and the When
  offline choice.
- Health page: a warning when a worker has been unreachable over 24 h with jobs held
  for it.
- Dashboard: one subgen tile per worker (single worker: today's tile unchanged).

## Resolved after the builder check (2026-12-14)

Each item below is my call (main session) unless marked Judd.

1. **Worker choice reaches the HTTP call through the scan.** The feeder chooses the worker
   **before** `_feeder_submit`; `resolve_for_job` and `plan_job_dispatch` read **that
   worker's** caps; the worker id goes into `scans.create` (per path in
   `results_json`), `runner.start`, `ScanRunner._run` (which calls
   `canonical_to_subgen_batch(path, worker)` and `pool.batch(worker_id, ...)`), and
   `provenance.record(worker_id=...)`.
2. **Combined caps**: liveness fields are ANY, feature flags are ALL (see Capabilities).
3. **The orphan sweep is per worker** (this was a real defect in the first draft):
   `resolve_orphaned_submitted` runs per worker, against that worker's live `/queue`,
   only for rows owned by it (`worker_id`, NULL as primary), and **never for a worker
   whose `/queue` read failed this tick**. A down worker's rows are therefore kept for
   the hand-off rule, never swept.
4. **Restart reconcile is per worker on both tables.** `mark_orphaned_before` gains a
   worker filter on the per-path `worker_id` in `results_json` and checks only that
   worker's live queue. Under decision 6 the restarted worker's `submitted`
   `pending_queue` rows with `handoff_count == 0` are handed off; the rest go to
   "Lost on restart" as today.
5. **Manual and non-feeder paths.** `POST /queue/cancel` gains an optional `worker_id`
   (default `primary`, so the API stays compatible) and the Queue page sends the row's
   worker. `GET /queue` filters live items per worker with that worker's effective
   prefixes. Other `/queue` readers (`home.py`, `enrichment.py` GPU-busy gate,
   `arena_service.py` capacity gate, queue history) use `queue_all()` aggregated; the
   arena capacity gate uses the worker the arena call will route to. Live progress
   from docker logs stays worker 1 only: other workers' rows show no progress bar.
6. **Hand-off bookkeeping.** A new `PendingQueueStore.hand_off(job_id, from_worker)`
   under the store lock: status `submitted` → `pending`, `worker_id` NULL,
   `handoff_count + 1`, `handed_off_from`, position unchanged. The old scan path result
   becomes the new status `handed_off`; the open ledger row is closed with the new
   outcome `handed_off`, which `completed_paths_since` and coverage treat as **not**
   completed. Every job source and flag (`manual`, priority, `ignore_forced`,
   `bypass_skip`, task overrides) is handed off identically and keeps its fields.
7. **Per-worker reachability lives in the watchdog**, which keeps per-worker counters and
   caps and exposes `worker_state(worker_id)`. Eligibility for new work = the worker's
   **last probe succeeded** (stricter than the 2-probe outage threshold, so a worker
   that just failed one probe gets no new work, but is not yet handed off). A newly
   added or re-enabled worker is ineligible until its first successful probe, which
   runs immediately on save rather than after one interval.
8. **A settings save rebuilds the whole pool.** `_rebuild_runtime_clients` builds a new
   `SubgenPool` from worker 1 plus `subgen_workers`; per-worker watchdog state and
   `_inflight` reservations for workers that still exist (same id) are carried over,
   and those for removed workers are dropped. **Superseded by decision 8**: disabling
   or removing a worker drains it (it stays in the pool, polled, until its draining
   completes or Stop now is pressed); it is never dropped with jobs still on it.
9. **Webhook matching.** The webhook path is mapped through **every** worker's prefixes;
   the candidate canonical paths are looked up in the open ledger, and the webhook
   completes the open row for that canonical path whichever worker owns it, because a
   written sidecar is the output whatever produced it. If the owning worker still lists
   the path, it is cancelled there when it supports `queue_cancel`, else left to
   finish. Zero or several open-row matches: ignored with one INFO log, as unmatched
   webhooks are today.
10. **Library 0's override key is its slug, the empty string `""`**, as stored in JSON;
    no sentinel.
11. **Restart within the grace period**: handed off (Judd, decision 6).
12. **Test seam**: `SubgenPool` takes an optional client factory
    (`(worker) -> SubgenClient`) so tests inject `httpx.MockTransport` per worker.

## Resolved after the Fable review (2026-12-14)

A cold review on the Fable model, checked against the code by the main session (the
watcher's immediate NO_OUTPUT close, the feeder's `next_pending(1)` loop, the runner's
caps re-read at `/batch` time and the unauthenticated webhook were all confirmed).
Items are main-session calls unless marked Judd. These items override anything earlier
in this document that they contradict.

1. **One arbiter for "a job vanished": per-worker generations.** (MUST-FIX: a quick
   reboot let the 5 s feeder sweep delete rows and the watcher close them NO_OUTPUT,
   with a 7-day hold, before the 30 s watchdog saw the restart.)
   - Each worker has a **generation** integer, bumped on every failed `/queue` or probe
     read and on every detected restart, and bumped for **every** worker when Subarr
     starts. It is persisted per worker (a small table or a column on a workers table in
     migration 036) so a Subarr restart cannot lose it.
   - `pending_queue.submitted_generation` and `subs_generated.submitted_generation`
     record the owner's generation at submit.
   - When a job's path is missing from its owner's **readable** `/queue`:
     - generation unchanged since submit: today's behaviour (watcher verdict
       written / wait / NO_OUTPUT; feeder sweep after 60 s);
     - generation changed: the job was lost, not finished. **Neither** the sweep nor the
       NO_OUTPUT verdict may act on it; the hand-off logic owns it: offline policy
       `hand_off` and `handoff_count == 0` → hand off; policy `keep` or a paused worker →
       hold for that worker; `handoff_count >= 1` → "Lost on restart". A sidecar already
       on disk still completes it as `written` first.
   - The grace period now only governs jobs on a worker that is still **unreachable**:
     after `SUBGEN_HANDOFF_GRACE_S` (default 300, measured with `time.monotonic()`, and
     only after at least 2 consecutive failed probes) its jobs follow the same rule.
2. **Return of the original worker** (MUST-FIX: adopting a job and cancelling it
   contradicted each other, and adopting wrote no ledger row):
   - The job is still `pending` (not yet resubmitted): the original worker **keeps
     it**; it is re-adopted as `submitted` to that worker with a **new open ledger
     row** and the current generation; `handoff_count` is not increased.
   - The job is `submitted` to another worker: cancel it on the original worker via
     `queue_cancel`. If cancel is unsupported or refused (it is processing), let it
     finish; whichever worker's output lands first completes the open row as
     `written`; the other worker's job is then cancelled if still queued, else left
     to finish (it overwrites the same sidecar name).
   - Adoption anywhere always writes a ledger row (fixes today's gap at
     `pending_feeder.py` adopt branch for this path).
3. **Disabling drains** (MUST-FIX: a settings click caused two workers on one file).
   Judd's decision 8, plus pause and the offline policy (decision 9).
4. **Dispatch reads the dispatch worker's caps** (MUST-FIX: `scan_runner.py` re-reads
   caps at `/batch` time and would drop the per-file `task` whenever any worker lacked
   it). `ScanRunner` gets the worker's caps through the pool, never the combined
   snapshot. A worker that has never been probed is excluded from the combined ALL and
   is ineligible for work; each worker's last good caps are persisted (with the worker
   config) and used for the combined snapshot until its first probe after a restart.
5. **No hung worker stalls the others** (SHOULD). `queue_all()` and the watchdog's
   probes run per worker concurrently (`asyncio.gather`), each with a short timeout
   (connect 3 s, read 10 s for `/queue` and `/status`); a worker the watchdog marks
   unreachable is not polled by the feeder or watcher that tick. `/batch` and `/asr`
   keep their current long timeouts.
6. **Hand-off is one transaction, and `handed_off` is excluded everywhere** (SHOULD).
   The pending reset, scan result update and ledger close happen in a single SQLite
   transaction (all three tables are in the one DB). The plan must list every reader of
   closed ledger rows (`completed_at IS NOT NULL`, `outcome`), at least
   `completed_paths_since`, `completed_without_bazarr`, `no_output_paths_since`,
   `routers/home.py`, `retime_tune.py`, and exclude `handed_off` in each, with a test
   per reader. Downgrade: a pre-036 build would read `handed_off` rows as completed;
   the release notes say so, and no newer-schema guard is added (consistent with
   `migrate.py` today).
7. **The feeder iterates a snapshot** (SHOULD: skipping a job inside the
   `next_pending(1)` loop would spin forever). Each tick takes a snapshot of pending
   jobs in order and walks it, skipping ineligible ones, until the chosen workers are
   full.
8. **The webhook acts only on real output** (SHOULD: it is unauthenticated by default).
   It completes a row or cancels anything only when the sidecar exists on disk for the
   matched canonical path; otherwise it logs at INFO and does nothing.
9. **Monotonic grace with a probe floor** (SHOULD), folded into item 1.
10. **Levels** (CONSIDER): adopted as Judd's decision 10.
11. **Folder jobs are never handed off** (CONSIDER). A folder-level job's path never
    appears in `/queue`, so it is submitted to one worker, is outside the hand-off and
    held-job rules, and is swept as today. The Queue page labels it with its worker.

Kept, as the review recommended: the per-worker sweep exemption for a worker whose
`/queue` could not be read, and the once-per-job hand-off cap stored on the row.

## Phase 2 (outline, not planned yet)

- Within the lowest level that has an eligible worker, the feeder picks the
  **least-loaded eligible** worker on that level (decision 10; higher levels stay
  fallback-only) (queue depth relative to its
  concurrency) instead of the first; `queue_target_depth` applies per worker.
- The adopt-not-resubmit check across all queues and the per-worker reservations from
  phase 1 are what keep one file off two workers.
- No schema change expected beyond phase 1.

## Constraints

- Production: `C:\Projects\subarr` is bind-mounted into the live instance under
  `--reload`; work happens in worktrees and lands by PR.
- Tests run without a network; worker behaviour is tested with mock transports for two
  or more workers, including one unreachable.
- ruff pinned at 0.15.15 in CI.
- Frontend bundles are regenerated by `npm run build:frontend`, never hand-edited.

## Left to the builder

- Exact module layout of `SubgenPool` and whether per-worker state lives in the pool or
  the watchdog.
- Settings card layout details within the description above, and copy text.
- How the plan splits phase 1 into PRs (a natural split: schema + path mapping + pool
  with one worker byte-identical; then feeder/watchdog/hand-off; then UI).
- Test structure, provided every pass-through pool method has a two-worker test and
  the single-worker path has a byte-identical request test.
