# Multiple subgen workers, phase 1 (ordered failover) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Subarr drives an ordered list of subgen workers with failover, per-worker paths, one automatic hand-off per job, drain/pause/keep policies and a settings/queue/dashboard UI, while a single-worker install stays byte-identical to today (#674, #679).

**Architecture:** A `SubgenPool` replaces the single `SubgenClient` in `app.state.subgen` and exposes the same methods; routing, per-worker paths, combined capabilities and worker-explicit queue calls live inside it. Per-worker reachability lives in a `WorkerHealthBook` written by the watchdog; per-worker generations (persisted in SQLite) are the single arbiter of "a job vanished". Three PRs: (1) schema, config, paths, pool with one worker byte-identical; (2) feeder, runner, watcher, watchdog, hand-off, drain, API; (3) UI.

**Tech Stack:** Python 3.12, FastAPI, SQLite migrations, httpx (`MockTransport` in tests), pytest-asyncio, React 18 JSX built with esbuild, vitest.

**Spec:** `docs/superpowers/specs/2026-12-14-674-multi-subgen-workers-design.md`. Precedence: "Resolved after the Fable review" beats "Resolved after the builder check" beats the body. Executors read it with this plan.

## Global Constraints

- Lint: ruff pinned **0.15.15**. Before every commit: `ruff check src/ tests/` and `ruff format --check src/ tests/` pass.
- Tests: `python -m pytest -q -p no:cacheprovider <files>` (pyproject sets `pythonpath=src`); frontend `npx vitest run --cache=false --fsModuleCache=false <files>`. Never run the whole suite. No network in tests: subgen is `httpx.MockTransport`.
- Frontend bundles (`*.bundle.js`, `*.bundle.js.map`) are regenerated with `npm run build:frontend`, never hand-edited.
- No new dependencies. `C:/Projects/subarr` (production) is never edited; work happens in `C:/Projects/subarr-multiworker`. Migrations are never edited once added.
- Cite only issue numbers **#674** and **#679** in code, tests, commits, CHANGELOG.
- Single-worker byte-identity: with one enabled worker no request, request parameter, timeout, DB row value, or JSON key an existing client sees may change. New JSON keys are added only when more than one worker is configured, unless a task says otherwise.
- Spec values: worker 1 id `primary` (URL = `settings.subgen_url`, env `SUBGEN_URL` wins, UI cannot overwrite); level integer >= 1; states `active|paused|draining|disabled`; offline policy `hand_off` (default) | `keep`; hand-off grace `SUBGEN_HANDOFF_GRACE_S` default **300** (`time.monotonic()`, only after **>= 2** consecutive failed probes); probes and `/queue` and `/status` reads use `httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=3.0)` when more than one worker is enabled; `/batch` and `/asr` keep long timeouts; at most one automatic hand-off per job (`handoff_count`); new ledger outcome `handed_off`; new scan path status `handed_off`; `NULL` worker reads as `primary`.
- Decisions this plan makes where the spec is silent (executors follow them; the final report lists them):
  - **D1** The primary worker is stored as `NULL` in `worker_id` columns and omitted from `scans.results_json` (so rows and JSON stay byte-identical and old builds can read them). Helpers `storage_worker_id()` / `owner_worker_id()` (Task 3) convert. In scan/runner/pool APIs "primary" is passed as `None`.
  - **D2** A `pending_queue` row with status `pending` and `worker_id` NULL is unassigned; a non-NULL `worker_id` on a `pending` row (stored literally, `primary` included) means **held for that worker**. Submit sets `worker_id` per D1.
  - **D3** The generation arbiter's hand-off/hold branches act only when more than one worker is enabled (`pool.multi()`); with one enabled worker a vanished job follows today's paths (sweep, watcher verdict, "Lost on restart").
  - **D4** Hand-offs the user chose (drain, Stop now, Hand off now) do not increment `handoff_count`; automatic ones do. `hold` keeps the count.
  - **D5** Holding a lost job closes its open ledger row with outcome `handed_off` and marks its scan result `handed_off`, exactly like a hand-off, so the resubmit opens a fresh row.
  - **D6** In `path_overrides`, JSON `null` is the not-mounted marker and a string is a subgen prefix; library 0's key is `""`.
  - **D7** Worker 1's non-URL settings (name, state, level, policy, overrides, list position) persist as an entry with `id: "primary"` and no `url` in `subgen_workers`.
  - **D8** Pool queue methods take keyword `worker_id` defaulting to `None` = primary (compatible with every existing call); pass-through methods route to the selected worker.
  - **D9** Removing a worker that still owns jobs sets `state=draining` and `remove_when_drained=true`; it is deleted when the drain completes.
  - **D10** `queue_cancel` is a feature flag in the combined snapshot (ALL over probed workers); cancel endpoints read the targeted worker's own caps.
  - **D11** Tests may build any object a task's Interfaces block defines; test doubles that only implement `queue()` (existing fakes) must keep working: feeder, watcher and watchdog wrap an object without `queue_all`/`workers` as a one-worker pool named `primary`.

## Review Focus

1. Removing or disabling a worker that still has submitted or held jobs must drain it, never drop it (Task 17 `test_remove_with_jobs_becomes_draining`, Task 19 `test_put_remove_with_jobs_keeps_worker`).
2. Adding a worker whose URL equals another worker's URL (trailing slash, case, or the primary) would put two feeders on one GPU queue: refuse (Task 19 `test_duplicate_url_refused`).
3. Subarr restarting while a worker is down must not read the empty queue as "finished": generations are bumped for every worker at boot and a vanished job is arbitrated, never swept or closed NO_OUTPUT (Task 15 `test_boot_bump_blocks_sweep`, Task 16 `test_boot_bump_blocks_no_output`).
4. A path override for a library that was later deleted, or a library no reachable worker mounts, must not crash or block other jobs: the job waits `pending` (Task 4 `test_override_for_deleted_library_ignored`, Task 13 `test_unmountable_job_does_not_block_others`).
5. "Hand off now" or a worker returning when no other worker mounts the job's library must leave the job `pending` and unassigned, not errored or lost (Task 17 `test_hand_off_now_without_mounting_worker_stays_pending`, Task 14 `test_return_when_job_pending_readopts`).

---

# PR 1: schema, worker config, paths, pool (no behaviour change with one worker)

### Task 1: Migration 036 and the generation store

**Files:**
- Create: `src/subarr/migrations/036_subgen_workers.sql`, `src/subarr/subgen_generations.py`
- Test: `tests/test_migration_036_workers.py`, `tests/test_subgen_generations.py`

**Interfaces:**
- Produces (migration): `pending_queue.worker_id TEXT`, `pending_queue.handoff_count INTEGER NOT NULL DEFAULT 0`, `pending_queue.handed_off_from TEXT`, `pending_queue.submitted_generation INTEGER`, `subs_generated.worker_id TEXT`, `subs_generated.submitted_generation INTEGER`, table `subgen_worker_state(worker_id TEXT PRIMARY KEY, generation INTEGER NOT NULL DEFAULT 0, caps_json TEXT, caps_saved_at REAL)`.
- Produces: `class GenerationStore: __init__(self, db_path: Path)`, `get(worker_id: str) -> int` (0 if unknown), `bump(worker_id: str) -> int` (returns new value), `bump_all(worker_ids: Iterable[str]) -> None`, `save_caps(worker_id: str, caps_json: str) -> None`, `load_caps(worker_id: str) -> str | None`, `forget(worker_id: str) -> None`, `close() -> None`. Same single-connection + `threading.Lock` + `apply_journal_mode` pattern as `pending_queue.PendingQueueStore.__init__` (`pending_queue.py:176-190`).

- [ ] **Step 1: Write the failing tests**

```python
# test_migration_036_workers.py  (pattern: tests/test_migrations.py, run_migrations(db))
def test_036_adds_columns_with_defaults():   # existing 035 DB with one pending row -> run_migrations -> row.handoff_count == 0, worker_id IS NULL, submitted_generation IS NULL
def test_036_is_idempotent():                # run_migrations twice -> no error, schema_versions has 36 once
def test_036_creates_worker_state_table():   # PRAGMA table_info(subgen_worker_state) names == [worker_id, generation, caps_json, caps_saved_at]
# test_subgen_generations.py
def test_get_unknown_is_zero():              # assert gs.get("w") == 0
def test_bump_increments_and_persists():     # assert gs.bump("w") == 1; gs.bump("w") == 2; new GenerationStore(same db).get("w") == 2
def test_bump_all_bumps_each_including_new():# gs.bump_all(["primary","w2"]); assert (gs.get("primary"), gs.get("w2")) == (1, 1)
def test_caps_roundtrip_and_forget():        # save_caps("w","{}"); load_caps("w") == "{}"; forget("w"); load_caps("w") is None and get("w") == 0
def test_bump_is_atomic_under_threads():     # 8 threads x 50 bumps -> get == 400
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_migration_036_workers.py tests/test_subgen_generations.py` -> FAIL (no module / no migration).
- [ ] **Step 3: Implement** the migration (`ALTER TABLE ... ADD COLUMN`, `CREATE TABLE IF NOT EXISTS`; follow `migrations/README.md`) and `GenerationStore` (`bump` = single `INSERT ... ON CONFLICT DO UPDATE SET generation = generation + 1 RETURNING generation` under the lock).
- [ ] **Step 4:** same command -> PASS. Also run `tests/test_migrations.py tests/test_migration_matrix.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): migration 036 and per-worker generation store (#674)`.

### Task 2: Row plumbing in the three stores (no behaviour change)

**Files:**
- Modify: `src/subarr/pending_queue.py` (`PendingJob` 50-77, `to_dict` 79-98, `_COLS` 100-104, `_row` 135-154, `mark_submitted` 320-321); `src/subarr/provenance.py` (`LedgerEntry` 53-85, `record` 104-145, the five `SELECT id, canonical_path ... outcome` lists at ~150, 201, 213, 238, 280, `OUTCOME_*` 43-44); `src/subarr/scan_store.py` (`PathResult` 47-70, `create` 114-138)
- Test: `tests/test_worker_columns_plumbing.py`

**Interfaces:**
- Produces: `PendingJob` gains `worker_id: str | None = None`, `handoff_count: int = 0`, `handed_off_from: str | None = None`, `submitted_generation: int | None = None` (appended after `bypass_skip`/`radarr_movie_id`; `_COLS`, `_row`, `_Q_INSERT` placeholder derivation updated; `to_dict` adds the four keys).
- Produces: `PendingQueueStore.mark_submitted(job_id: str, *, worker_id: str | None = None, generation: int | None = None) -> bool` (existing 1-arg calls unchanged; `worker_id` is the already-D1-converted storage value).
- Produces: `LedgerEntry` gains `worker_id: str | None = None`, `submitted_generation: int | None = None` (last two fields); `ProvenanceStore.record(..., worker_id: str | None = None, submitted_generation: int | None = None) -> int`; `OUTCOME_HANDED_OFF = "handed_off"`.
- Produces: `PathResult.worker_id: str | None = None`, omitted from `to_dict()` when None; `PATH_STATUS_HANDED_OFF = "handed_off"`; `ScanStore.create(paths, reverse, worker_id: str | None = None)` stamps `worker_id` on every result when not None.

- [ ] **Step 1: Write the failing tests**

```python
def test_pending_job_defaults_and_roundtrip():        # enqueue -> get: worker_id None, handoff_count == 0, handed_off_from None, submitted_generation None
def test_mark_submitted_records_worker_and_generation(): # mark_submitted(id, worker_id="w2", generation=7) -> get: status submitted, worker_id "w2", submitted_generation 7
def test_mark_submitted_legacy_call_leaves_worker_null(): # mark_submitted(id) -> worker_id None
def test_pending_to_dict_has_new_keys():              # set(d) >= {"worker_id","handoff_count","handed_off_from","submitted_generation"}
def test_ledger_record_stores_worker_and_generation(): # record(..., worker_id="w2", submitted_generation=3) -> query_by_path()[0].worker_id == "w2", .submitted_generation == 3
def test_ledger_record_default_is_null_and_dedup_kept(): # two record() on same open path -> same id, worker_id None
def test_every_ledger_select_returns_new_fields():    # pending(), recent(), query_by_path(), no_output_entries_since(0), completed_without_bazarr() each return LedgerEntry with .worker_id attr (None)
def test_pathresult_omits_worker_id_when_none():      # "worker_id" not in PathResult(path="a").to_dict(); PathResult.from_dict({...old keys...}).worker_id is None
def test_scan_create_stamps_worker_id():              # create(["a","b"], False, worker_id="w2") -> get(): both results .worker_id == "w2"; create(["a"], False) -> results_json has no "worker_id" substring
def test_outcome_constants():                         # OUTCOME_HANDED_OFF == "handed_off"; PATH_STATUS_HANDED_OFF == "handed_off"
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_worker_columns_plumbing.py` -> FAIL.
- [ ] **Step 3: Implement** as listed. Extend all five ledger SELECTs identically (they are positional into `LedgerEntry(*r)`). Grep `tests/` for exact `to_dict()` equality asserts on `PendingJob`/`LedgerEntry` and extend them with the new keys.
- [ ] **Step 4:** run Step 2 command plus `tests/test_pending_queue.py tests/test_provenance_dedup.py tests/test_provenance_watcher.py tests/test_scan_store.py tests/test_pending_feeder.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): worker_id and generation columns plumbed through stores (#674)`.

### Task 3: Worker model and persistence

**Files:**
- Create: `src/subarr/subgen_workers.py`
- Modify: `src/subarr/config.py` (add `"subgen_workers"` to nothing in `_FIELD_COERCE`; the key is read only by this module; confirm `_apply_persisted_overrides` `config.py:762-777` ignores it)
- Test: `tests/test_subgen_workers_config.py`

**Interfaces:**
- Produces: `PRIMARY_ID = "primary"`, `STATES`, `POLICIES`, `NOT_MOUNTED = None` (D6), `class WorkerConfigError(ValueError)`.
- Produces: `@dataclass(frozen=True) class Worker: id: str; name: str; url: str; state: str = "active"; level: int = 1; offline_policy: str = "hand_off"; path_overrides: Mapping[str, str | None] = field(default_factory=dict); remove_when_drained: bool = False`, properties `is_primary`, `enabled` (state != "disabled"), `takes_new_work` (state == "active").
- Produces: `storage_worker_id(worker_id: str | None) -> str | None` (primary or None -> None), `owner_worker_id(stored: str | None) -> str` (None -> `"primary"`).
- Produces: `parse_workers(raw: object, *, primary_url: str) -> tuple[Worker, ...]` (validates; primary always present, taking its `url` from `primary_url` regardless of the entry; unknown/duplicate ids, level < 1, bad state/policy, empty override string, non-http(s) URL raise `WorkerConfigError`; ids of new entries without `id` are `uuid4().hex[:8]`).
- Produces: `load_workers() -> tuple[tuple[Worker, ...], bool]` using `config_store.load_overrides_result()` (`config_store.py:105-117`) and `settings.subgen_url`; `save_workers(workers: Sequence[Worker]) -> None` via `config_store.save_override("subgen_workers", [...])` (primary written without `url`, D7).
- Produces: `class WorkerRegistry: __init__(self)`, `.workers -> tuple[Worker, ...]`, `.get(worker_id) -> Worker` (KeyError), `.reload() -> None`, `.replace(workers) -> None` (validates, saves, swaps). `reload()` keeps the current list and logs an error when `read_ok` is False and a list exists (read-failure protection); on first load unreadable it falls back to primary only.

- [ ] **Step 1: Write the failing tests** (patterns: `tests/test_library_set_survives_read_blip.py`, `tests/test_config_store.py`; set `SUBARR_CONFIG_STORE` to a tmp file)

```python
def test_no_store_gives_only_primary_from_settings_url():  # reg.workers == (Worker("primary","subgen",settings.subgen_url),) ; ids ("primary",)
def test_primary_url_ignores_stored_url():                # store has primary entry url "http://evil:1" -> workers[0].url == settings.subgen_url
def test_env_subgen_url_wins(monkeypatch):                # SUBGEN_URL set -> primary.url == that env value after reload
def test_extra_worker_roundtrip_preserves_order_and_fields(): # primary, w2(level 2, keep, overrides {"anime": None, "": "/data"}) -> save -> reload identical
def test_primary_can_be_reordered_after_extra():          # list [w2, primary] -> workers.ids == ("w2","primary")
def test_primary_missing_from_list_is_inserted_first():   # stored [w2] only -> ids == ("primary","w2")
def test_unreadable_store_keeps_loaded_workers(monkeypatch): # load ok with w2; make read raise ConfigStoreError -> reload(); ids still ("primary","w2")
def test_unreadable_store_first_load_primary_only():
def test_corrupt_store_is_not_read_ok():                  # corrupt JSON -> load_workers()[1] is False
@pytest.mark.parametrize("bad", [level 0, level -1, level "1", state "paused2", policy "kept", url "ftp://x", url "", override "" string, duplicate id, two entries id primary])
def test_invalid_rejected(bad):                           # pytest.raises(WorkerConfigError)
def test_level_equal_one_accepted():                      # boundary: level 1 ok, level 0 rejected
def test_storage_helpers():                               # storage_worker_id("primary") is None; storage_worker_id("w2") == "w2"; owner_worker_id(None) == "primary"
def test_replace_writes_atomically_and_validates():       # invalid list -> WorkerConfigError and file unchanged
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_workers_config.py` -> FAIL.
- [ ] **Step 3: Implement.** `parse_workers` is pure; `WorkerRegistry` holds the tuple behind a lock.
- [ ] **Step 4:** same command -> PASS; plus `tests/test_config_store.py tests/test_library_set_survives_read_blip.py` PASS.
- [ ] **Step 5: Commit** `feat(workers): worker config model and persisted list with read-failure protection (#674)`.

### Task 4: Per-worker path mapping

**Files:**
- Modify: `src/subarr/paths.py` (`canonical_to_subgen_batch` 202-222, `subgen_to_canonical` 225-262)
- Test: `tests/test_paths_worker_mapping.py` (fixtures: `two_libraries` in `tests/conftest.py:57`)

**Interfaces:**
- Consumes: `Worker`, `NOT_MOUNTED` from Task 3 (import under `TYPE_CHECKING` plus a lazy import where needed, to avoid a cycle).
- Produces: `class WorkerNotMountedError(PathOutsideRootError)`; `worker_prefix(worker: Worker | None, lib: Library) -> str | None` (override string, else `lib.subgen_prefix`; `None` if override is `None`; `worker is None` -> `lib.subgen_prefix`); `worker_mounts(worker: Worker | None, canonical: str) -> bool` (unknown slug -> falls back to library 0 like `library_for_canonical`); `canonical_to_subgen_batch(canonical: str, worker: Worker | None = None) -> str` (raises `WorkerNotMountedError`); `subgen_to_canonical(subgen_path: str, worker: Worker | None = None) -> str` (libraries the worker does not mount are excluded); `match_subgen_path(subgen_path: str, worker: Worker | None = None) -> tuple[Library, str] | None` (longest prefix, `(library, relative)`, no warning log).

- [ ] **Step 1: Write the failing tests**

```python
def test_none_and_plain_primary_are_byte_identical(two_libraries):  # for each canonical in ["TV/a.mkv","@disk2/M/b.mkv","@disk2/","" ]: canonical_to_subgen_batch(c) == canonical_to_subgen_batch(c, W("primary")) ; same for subgen_to_canonical with ["/media/TV/a.mkv", "/mnt2/M/b.mkv", "/nope/x"]
def test_inherit_uses_library_prefix(two_libraries):       # worker w2 with {} -> canonical_to_subgen_batch("TV/a.mkv", w2) == "/media/TV/a.mkv"
def test_override_replaces_prefix_and_strips_trailing_slash(two_libraries): # {"": "/data/m/"} -> "/data/m/TV/a.mkv"
def test_library0_override_key_is_empty_string(two_libraries): # D6 key ""
def test_not_mounted_raises(two_libraries):                # {"disk2": None} -> pytest.raises(WorkerNotMountedError) for "@disk2/x.mkv"; "TV/a.mkv" still maps
def test_worker_mounts_booleans(two_libraries):            # worker_mounts(w2,"@disk2/x") is False, worker_mounts(w2,"TV/a") True, worker_mounts(None,"@disk2/x") True
def test_override_for_deleted_library_ignored(two_libraries): # {"gone": "/x"} -> mapping of existing libs unchanged, no exception
def test_new_library_without_override_inherits(two_libraries): # worker has only {"": "/d"}; "@disk2/x" -> library disk2 own prefix
def test_reverse_uses_worker_prefixes(two_libraries):      # w2 {"": "/d"}: subgen_to_canonical("/d/TV/a.mkv", w2) == "TV/a.mkv"; with None -> not matched ("d/TV/a.mkv" best-effort, warning logged)
def test_reverse_skips_unmounted_library(two_libraries):   # w2 {"disk2": None}: subgen_to_canonical("/mnt2/M/b.mkv", w2) does not return "@disk2/M/b.mkv"
def test_reverse_longest_prefix_wins_per_worker(two_libraries): # overrides {"": "/m", "disk2": "/m/d2"} -> "/m/d2/x" -> "@disk2/x"
def test_match_subgen_path_none_when_unmatched_and_no_warning(two_libraries, caplog): # returns None, caplog empty
def test_directory_form_keeps_trailing_slash(two_libraries): # canonical_to_subgen_batch("@disk2/", w) endswith "/"
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_paths_worker_mapping.py` -> FAIL.
- [ ] **Step 3: Implement.** Both public functions delegate to `worker_prefix`; keep the `worker is None` code path textually identical in output to today.
- [ ] **Step 4:** same command plus `tests/test_paths.py tests/test_paths_library_for.py tests/test_libraries.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): per-worker subgen path mapping with not-mounted override (#674)`.

### Task 5: Combined capabilities, caps persistence, health book

**Files:**
- Create: `src/subarr/subgen_caps.py`, `src/subarr/subgen_health.py`
- Test: `tests/test_subgen_caps_combine.py`, `tests/test_subgen_health_book.py`

**Interfaces:**
- Consumes: `SubgenCapabilities` (`subgen_client.py:187-364`, frozen dataclass), `Worker`.
- Produces: `FEATURE_FLAGS: tuple[str, ...]` = `audio_language_override, queue_cancel, robust_language_detection, detect_language_track, async_config, per_request_kwargs, per_request_task, asr_arena, asr_vanilla_base, asr_detected_language, ignore_forced_subtitles, ignore_image_subtitles, bypass_skip, runtime_config, request_ignore_forced` (D10).
- Produces: `combine_caps(per_worker: Sequence[tuple[Worker, SubgenCapabilities | None]]) -> SubgenCapabilities`: input = enabled workers in list order, `None` = never probed. Rules: exactly one entry -> return that caps object itself (`is`); zero probed -> `SubgenCapabilities.unreachable()`; base = primary's caps if probed else first probed (identity, `concurrent_transcriptions`, `runtime_models` and every non-flag field come from it); `reachable`, `has_queue`, `has_batch` = ANY over probed; each flag in `FEATURE_FLAGS` = ALL over probed workers whose caps are `reachable` (an unreachable-but-probed worker is excluded from ALL); returned via `dataclasses.replace`.
- Produces: `caps_to_json(caps) -> str`, `caps_from_json(raw: str) -> SubgenCapabilities | None` (tuple-typed fields restored from lists; unknown keys ignored; garbage -> `None`).
- Produces: `@dataclass class WorkerRuntime(caps: SubgenCapabilities | None = None, probed: bool = False, last_probe_ok: bool | None = None, consecutive_unreachable: int = 0, unreachable_since_mono: float | None = None, unreachable_since_wall: float | None = None, last_failure_cause: str | None = None)`; `class WorkerHealthBook: get(worker_id) -> WorkerRuntime` (creates), `is_eligible(worker_id) -> bool` (`probed and last_probe_ok is True`), `record_probe(worker_id, caps, *, now_mono: float | None = None, now_wall: float | None = None) -> int` (returns the consecutive-unreachable count BEFORE this probe; reachable resets count/since and stores caps; unreachable increments, sets `since` once, keeps old caps, `probed=True`), `seed_caps(worker_id, caps)` (caps only, `probed` stays False), `drop(worker_id)`.

- [ ] **Step 1: Write the failing tests**

```python
def test_single_worker_returns_same_object():           # combine_caps([(w, caps)]) is caps
def test_liveness_is_any():                             # A reachable+queue+batch, B unreachable -> combined.reachable/has_queue/has_batch True ; both unreachable -> False
def test_feature_flag_all_over_probed():                # A.per_request_task True, B False -> False; both True -> True
def test_unprobed_worker_excluded_from_all():           # A True, B None -> True
def test_unreachable_probed_worker_excluded_from_all(): # A True, B unreachable() -> True
def test_none_probed_is_unreachable():                  # combine_caps([(a,None),(b,None)]).reachable is False
def test_identity_from_primary_even_if_listed_second(): # list order [w2, primary]: version == primary's
def test_identity_falls_back_to_first_probed_when_primary_unprobed():
def test_concurrent_transcriptions_from_base_not_summed(): # primary 2, w2 3 -> 2
def test_queue_cancel_is_all():                         # A True, B False -> False
def test_every_bool_field_is_classified():              # set(bool-typed fields of SubgenCapabilities) == set(FEATURE_FLAGS) | {"reachable","has_queue","has_batch","is_subarr_subgen"}   (guards future flags)
def test_caps_json_roundtrip_all_fields():              # caps_from_json(caps_to_json(c)) == c for a caps with tuples set (preferred_audio_languages=("en",None), runtime_models=("turbo",))
def test_caps_from_json_garbage_is_none():              # "{", "[]", "" -> None
# health book
def test_record_probe_unreachable_streak_sets_since_once(): # 2 failures: since == first now_mono; returns 0 then 1
def test_record_probe_reachable_resets():
def test_is_eligible_false_until_first_success():       # new -> False; after failure -> False; after success True
def test_failed_probe_keeps_old_caps():
def test_seed_caps_is_not_probed():                     # get().caps set, probed False, is_eligible False
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_caps_combine.py tests/test_subgen_health_book.py` -> FAIL.
- [ ] **Step 3: Implement** both modules (pure; no I/O).
- [ ] **Step 4:** same command -> PASS.
- [ ] **Step 5: Commit** `feat(workers): combined capabilities, caps persistence and worker health book (#674)`.

### Task 6: SubgenPool core, pass-through and primary-only methods

**Files:**
- Create: `src/subarr/subgen_pool.py`, `tests/pool_helpers.py`
- Modify: `src/subarr/subgen_client.py` (`queue` 446-456, `status` 513-525, `probe_capabilities` 527-760: add optional `timeout: httpx.Timeout | None = None`; the kwarg is forwarded to `self._client.get/post(...)` ONLY when not None, because `timeout=None` in httpx means no timeout)
- Test: `tests/test_subgen_pool_passthrough.py`

**Interfaces:**
- Consumes: `Worker`, `WorkerRegistry`-style tuples (Task 3), `WorkerHealthBook`, `combine_caps`, `GenerationStore`, path helpers (Tasks 1-5).
- Produces: `class SubgenPool: __init__(self, workers: Sequence[Worker], *, health: WorkerHealthBook, generations: GenerationStore | None = None, client_factory: Callable[[Worker], SubgenClient] | None = None)`; default factory `lambda w: SubgenClient(base_url=w.url)` resolving `SubgenClient` from `subarr.subgen_client` at call time (conftest monkeypatches it).
- Produces: `.workers -> tuple[Worker, ...]`; `.enabled() -> list[Worker]` (state != disabled); `.multi() -> bool` (more than one enabled); `.worker(worker_id) -> Worker` (KeyError); `.client(worker_id) -> SubgenClient`; `.caps(worker_id) -> SubgenCapabilities | None`; `.eligible_workers(canonical: str | None = None) -> list[Worker]` (state `active`, `health.is_eligible`, `worker_mounts`; sorted by `(level, list index)`); `.select_worker(*, canonical: str | None = None, subgen_path: str | None = None) -> Worker` (when not `multi()` returns the single enabled worker with NO eligibility check; else first of `eligible_workers`; none -> `SubgenUnavailable("no eligible subgen worker")`; zero enabled -> `SubgenUnavailable("no enabled subgen worker")`; `subgen_path` is resolved to a library with `match_subgen_path` using the primary mapping).
- Pass-through (same signatures as `SubgenClient`, routed with `select_worker`): `async status()`, `async detect_language_robust(path, chunks=3, chunk_length_s=30, track=None)`, `async asr(path=None, *, local_file=None, task="transcribe", language=None, kwargs=None, initial_prompt=None, base=None, return_language=False, timeout_s=7200.0)`. For `path` arguments the pool re-translates primary-space paths into the selected worker's space (`match_subgen_path` + `canonical_to_subgen_batch(..., worker)`); selected worker primary or no override -> path passed through unchanged; a path matching no library is passed unchanged.
- Primary-only: `async post_config(**kw)` always uses the `primary` client (also when primary is disabled or ineligible).
- Lifecycle: `async aclose()` closes every client.

- [ ] **Step 1: Write the failing tests.** `tests/pool_helpers.py` provides `make_pool(specs: dict[str, tuple[Worker, Callable[[httpx.Request], httpx.Response]]], *, health=None) -> tuple[SubgenPool, dict[str, list[httpx.Request]]]` (injects `client_factory` building `SubgenClient` with `httpx.MockTransport`, recording each worker's requests, marking all workers probed-ok in the book unless told otherwise) and `ok_handler(version="Subgen 2026.12.4, stable-ts 0.7", queue=None)`.

```python
# for EACH of status, detect_language_robust, asr: one test_<m>_two_workers_routes_to_lowest_level_eligible
def test_status_two_workers_routes_to_level_then_list_order():  # w_a level2, w_b level1 -> status() hits w_b only (requests["w_a"] == [])
def test_status_skips_ineligible_worker():                      # mark w_b last_probe_ok False -> hits w_a
def test_status_skips_paused_worker():                          # w_b state paused -> hits w_a
def test_status_same_level_ties_by_list_order():
def test_detect_language_robust_two_workers_translates_path_for_selected_worker(): # w_b override {"": "/d"}: call path "/media/TV/a.mkv" -> request params path == "/d/TV/a.mkv"; primary-selected -> "/media/TV/a.mkv" unchanged
def test_detect_language_robust_worker_not_mounting_library_is_skipped(): # file in @disk2, w_b {"disk2": None} -> goes to w_a
def test_asr_two_workers_local_file_routes_without_library(tmp_path):     # asr(local_file=...) hits first eligible
def test_asr_path_not_in_any_library_passed_unchanged():
def test_no_eligible_worker_raises_unavailable():               # both ineligible -> pytest.raises(SubgenUnavailable)
def test_zero_enabled_raises_no_enabled_worker():
def test_single_worker_has_no_eligibility_check():              # one worker, never probed -> status() still sends the request
def test_post_config_two_workers_always_primary():              # even when primary ineligible: request lands on primary client only
def test_aclose_closes_all_clients():
def test_probe_timeout_forwarded_only_when_given():            # SubgenClient.queue() sends no timeout extension; queue(timeout=T) -> request.extensions["timeout"]["read"] == 10.0
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_pool_passthrough.py` -> FAIL.
- [ ] **Step 3: Implement** `SubgenPool` and the three `timeout` kwargs.
- [ ] **Step 4:** same command plus `tests/test_subgen_client.py tests/test_subgen_capabilities.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): SubgenPool routing and pass-through methods (#674)`.

### Task 7: Pool queue methods, probes, combined caps accessor

**Files:**
- Modify: `src/subarr/subgen_pool.py`
- Test: `tests/test_subgen_pool_queue.py`, `tests/test_subgen_pool_byte_identical.py`

**Interfaces:**
- Produces: `@dataclass class WorkerQueue: worker_id: str; queue: dict | None; error: str | None`.
- Produces (D8): `async queue(self, worker_id: str | None = None) -> dict` (None = primary); `async queue_cancel(self, path: str, *, worker_id: str | None = None) -> dict`; `async batch(self, directory: str, *, worker_id: str | None = None, **kw) -> tuple[int, dict]` (`kw` forwarded verbatim to `SubgenClient.batch`; no path translation: the caller translated); `async queue_all(self, *, skip_unreachable: bool = False) -> list[WorkerQueue]` (enabled workers in list order, `asyncio.gather`, per-worker exceptions become `error` entries, never raised; when `multi()` each read uses `PROBE_TIMEOUT = httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=3.0)`, with one enabled worker no timeout kwarg; `skip_unreachable=True` skips a worker whose `health.get(id).consecutive_unreachable >= 2` without a request, returning `error="marked unreachable"`; every failed read calls `generations.bump(worker_id)`); `async probe_worker(self, worker_id: str) -> SubgenCapabilities` (probe with `PROBE_TIMEOUT` only when `multi()`, `health.record_probe`, `generations.save_caps` on success, and `generations.bump` on an unreachable result); `async probe_capabilities(self) -> SubgenCapabilities` (all enabled concurrently via `probe_worker`, returns `combined_caps()`); `combined_caps() -> SubgenCapabilities` (`combine_caps` over `enabled()` with `health.get(id).caps`); `multi_enabled_ids()` not needed.
- Also: a failed `queue(worker_id)` bumps that worker's generation (the exception still propagates).

- [ ] **Step 1: Write the failing tests**

```python
def test_queue_none_is_primary_not_selected():            # two workers, primary level 2, other level 1: queue() hits primary
def test_queue_worker_id_targets_that_worker():
def test_queue_unknown_worker_raises_keyerror():
def test_queue_cancel_two_workers_targets_named_worker():  # POST /queue/cancel?path=... lands only on w2
def test_batch_two_workers_forwards_kwargs_to_named_worker(): # batch("/d/TV", worker_id="w2", reverse=False, task="translate", ignore_forced=True, bypass_skip=True) -> w2 request params == {"directory":"/d/TV","reverse":"false","task":"translate","ignore_forced":"true","bypass_skip":"true"}
def test_batch_default_is_primary():
def test_queue_all_returns_every_enabled_worker_in_order_with_error_entry(): # w2 handler raises ConnectError -> [WorkerQueue("primary",{...},None), WorkerQueue("w2",None,"...")]; no exception
def test_queue_all_excludes_disabled_workers():
def test_queue_all_skip_unreachable_makes_no_request():   # book.consecutive_unreachable=2 -> requests["w2"] == [] and error == "marked unreachable"; with 1 -> request made
def test_queue_all_is_concurrent():                       # two handlers each sleeping 0.3 s via asyncio-friendly transport -> elapsed < 0.55
def test_queue_all_uses_short_timeout_only_when_multi():  # request.extensions["timeout"]["read"] == 10.0 with 2 enabled; with 1 enabled == client default 120.0
def test_failed_queue_read_bumps_generation():            # gs.get("w2") 0 -> 1 after one failed queue_all; successful read leaves it
def test_probe_worker_records_book_and_persists_caps():   # success: book.get("w2").caps set, gs.load_caps("w2") not None; failure: bump, last_probe_ok False
def test_probe_capabilities_returns_combined():           # two workers feature flag differs -> returned flag False
def test_combined_caps_single_worker_is_that_workers_object():
# byte-identical (tests/test_subgen_pool_byte_identical.py)
def test_single_worker_pool_sends_identical_requests():   # drive an identical scripted call list through SubgenClient and a one-worker SubgenPool over the same recording MockTransport handler: probe_capabilities, queue, batch(directory, reverse=False, audio_language_override="fr", task="translate", ignore_forced=True, bypass_skip=True), queue_cancel(path), status, detect_language_robust(path, track=1), asr(path=..., return_language=True), post_config(model="turbo"); assert [(r.method, str(r.url), r.content, r.extensions.get("timeout")) for r in client_requests] == the same list from the pool
def test_single_worker_pool_returns_identical_values():   # same return values/exception types for a 500 and a ConnectError
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_pool_queue.py tests/test_subgen_pool_byte_identical.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_subgen_pool_passthrough.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): pool queue/batch/cancel/queue_all, probes and combined caps (#674)`.

### Task 8: Wire the pool into the app and live reload

**Files:**
- Modify: `src/subarr/app.py` (client construction 328-341; `_refresh_subgen_caps` 1067-1073; shutdown close 1150), `src/subarr/routers/onboarding.py` (`_rebuild_runtime_clients` 1065-1105; `_test_subgen` 335-361 unchanged), `tests/conftest.py` only if the stub needs `SubgenPool` (prefer none: the factory resolves the patched `SubgenClient`)
- Test: `tests/test_pool_wiring.py`; existing `tests/test_live_reload.py` must still pass unchanged

**Interfaces:**
- Consumes: Tasks 1-7.
- Produces: `app.state.subgen_workers: WorkerRegistry`, `app.state.worker_health: WorkerHealthBook`, `app.state.subgen_generations: GenerationStore`, `app.state.subgen: SubgenPool`; boot: `generations.bump_all(ids)`; per-worker last-good caps persisted by Task 7 are loaded with `caps_from_json` into `health.seed_caps` at boot; `app.state.subgen_caps = await app.state.subgen.probe_capabilities()` (combined, `is` the primary caps for one worker).
- `_rebuild_runtime_clients(state, reprobe=True)`: when `state.subgen_workers` exists, `registry.reload()` then `state.subgen = SubgenPool(registry.workers, health=state.worker_health, generations=state.subgen_generations)`; when it does not (test namespaces) keep today's `SubgenClient()` path. The old client/pool is `aclose()`d after the swap as today. Known and unchanged: components that captured `app_.state.subgen` at boot (arena runner, audio audit, forced segment) keep the pre-swap object, exactly as today.

- [ ] **Step 1: Write the failing tests**

```python
def test_app_boot_builds_one_worker_pool(app_with_stub):   # isinstance(app.state.subgen, SubgenPool); [w.id for w in pool.workers] == ["primary"]; app.state.subgen_caps is pool.caps("primary")
def test_boot_bumps_generation_for_every_worker(app_with_stub): # generations.get("primary") >= 1
def test_rebuild_creates_new_pool_and_closes_old():        # state with registry: old pool.aclose called, state.subgen is not old
def test_rebuild_reload_read_failure_keeps_workers(monkeypatch): # registry.reload() sees unreadable store -> pool still has the extra worker
def test_rebuild_without_registry_keeps_legacy_client_path(): # SimpleNamespace state like tests/test_live_reload.py -> state.subgen is a SubgenClient
def test_health_endpoint_and_integrations_health_unchanged_with_one_worker(app_with_stub): # GET /api/integrations/health: payload "subgen" block equals pre-change keys (caps.to_dict() + name)
def test_scan_roundtrip_one_worker_requests_unchanged(app_with_stub): # POST a scan through the API; recorded subgen requests are exactly [GET /status, GET /queue, POST /batch...] as before (compare with git-stash-free golden list in the test)
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_pool_wiring.py tests/test_live_reload.py` -> FAIL (new tests only).
- [ ] **Step 3: Implement** the wiring. Keep `subgen_provider=lambda: app_.state.subgen` everywhere (no consumer changes in PR 1).
- [ ] **Step 4:** `python -m pytest -q -p no:cacheprovider tests/test_pool_wiring.py tests/test_live_reload.py tests/test_subgen_watchdog_outage.py tests/test_subgen_restart_reconciliation.py tests/test_pending_feeder.py tests/test_subgen_webhook.py tests/test_queue.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): build the pool at boot and on live reload, single worker unchanged (#674)`. **PR 1 ends here** (branch `feat/674-pool-foundation`).

---

# PR 2: feeder, runner, watcher, watchdog, hand-off, drain, API

### Task 9: Watchdog per worker, generations, grace

**Files:**
- Modify: `src/subarr/subgen_watchdog.py` (`__init__` 45-84, `outage` 86-100, `run_once` 120-126, `_probe_once` 157-236), `src/subarr/app.py` (watchdog construction ~1042-1060, `_set_caps`)
- Test: `tests/test_subgen_watchdog_workers.py`; `tests/test_subgen_watchdog_outage.py` and `tests/test_subgen_restart_reconciliation.py` must pass unchanged

**Interfaces:**
- Consumes: `WorkerHealthBook`, `GenerationStore`, `SubgenPool.probe_worker/workers`, D11 adapter.
- Produces: `SubgenWatchdog.__init__(..., book: WorkerHealthBook | None = None, generations: GenerationStore | None = None, on_worker_restart: Callable[[str, Any, Any, float], Awaitable[None]] | None = None, on_worker_gone: Callable[[str], Awaitable[None]] | None = None, grace_s: float = 300.0, clock: Callable[[], float] = time.monotonic)`; `worker_state(worker_id) -> WorkerRuntime`; `outage()` returns the existing dict only when **no enabled worker is reachable** (all enabled workers have `consecutive_unreachable >= 2`; `since` = earliest streak start, `cause` from the latest); `grace_s` read from env `SUBGEN_HANDOFF_GRACE_S` in `app.py` when set; `async probe_worker_now(worker_id)` (immediate probe on save).
- Behaviour per cycle: probe all enabled workers concurrently via `asyncio.gather` (a hung worker cannot delay another: tested); per worker the existing restart logic (identity change or bounce with `consecutive >= _BOUNCE_MIN_UNREACHABLE`); baseline = `book.get(id).caps`, for primary falling back to `get_caps()` (keeps legacy tests); restart -> `generations.bump(worker_id)`, `last_restart_*` set (primary), `on_worker_restart(worker_id, old, new, at)` and, for `primary` only, legacy `on_restart(old, new, at)`; unreachable probe -> generation bump (done by `pool.probe_worker`; legacy target records itself); after the cycle `set_caps(combined)`; gone rule: `consecutive >= 2 and clock() - since_mono >= grace_s` -> `await on_worker_gone(worker_id)`.

- [ ] **Step 1: Write the failing tests** (scripted `probe_worker` doubles; fake `clock`)

```python
def test_gone_fires_at_exactly_grace():              # 2 failed probes, clock 300.0 after first failure -> on_worker_gone("w2") called once
def test_gone_not_before_grace():                    # clock 299.999 -> not called
def test_gone_needs_two_failed_probes_even_after_grace(): # 1 failed probe at t=0, cycle at t=1000 with consecutive==1 -> not called ; second consecutive failure -> called
def test_gone_uses_monotonic_not_wall():             # wall clock jumps +1 day, monotonic +10 s -> not called
def test_restart_by_identity_bumps_generation_and_calls_hook(): # patch_rev v1->v2: generations.get("w2") +1, on_worker_restart("w2", old, new, at) once
def test_bounce_after_two_failures_counts_as_restart(): # 2 failures then success same identity -> restart; 1 failure then success -> no restart (equality at the 2 boundary)
def test_one_worker_restart_does_not_touch_other():
def test_probes_run_concurrently_and_hung_worker_does_not_delay_other(): # w2 sleeps 5 s (cancelled by short timeout stub) , primary result recorded within 1 s
def test_outage_none_while_any_worker_reachable():   # primary down 5 probes, w2 up -> outage() is None
def test_outage_when_all_enabled_unreachable():      # both down >= 2 probes -> dict with since == earliest, consecutive >= 2
def test_disabled_worker_not_probed():
def test_probe_worker_now_probes_immediately():      # newly added worker eligible after one call (book.is_eligible True)
def test_one_worker_pool_matches_legacy_outage_semantics(): # replay the three scenarios of test_subgen_watchdog_outage.py with a one-worker SubgenPool -> same outage() values
def test_legacy_fake_subgen_still_works():           # object with only probe_capabilities() is wrapped as primary (D11)
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_watchdog_workers.py` -> FAIL.
- [ ] **Step 3: Implement.** `_probe_once` loops targets from the pool (or the D11 wrapper); `run_once` unchanged signature.
- [ ] **Step 4:** run Step 2 files plus `tests/test_subgen_watchdog_outage.py tests/test_subgen_restart_reconciliation.py tests/test_caps_log_noise_577.py tests/test_jobs_wiring.py tests/test_live_reload.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): per-worker watchdog with generations and monotonic grace (#674)`. Branch `feat/674-failover-engine` starts here.

### Task 10: Generation arbiter, hand-off transaction, held jobs

**Files:**
- Create: `src/subarr/subgen_handoff.py`
- Modify: `src/subarr/pending_queue.py` (add methods after `mark_submitted` ~320-330)
- Test: `tests/test_subgen_handoff.py`

**Interfaces:**
- Consumes: Tasks 1-3, `canonical_to_fs`.
- Produces: constants `LOST = "lost"`, `HAND_OFF = "hand_off"`, `HOLD = "hold"`.
- Produces: `decide_loss(*, state: str, offline_policy: str, handoff_count: int) -> str`, the table (first matching row):

```
state == "paused"                         -> HOLD          (any policy, any count)
state == "active"   and policy == "keep"  -> HOLD
state in (active)   and count == 0        -> HAND_OFF      (policy hand_off)
state in (draining, disabled) and count == 0 -> HAND_OFF   (any policy)
otherwise (count >= 1)                    -> LOST
```
- Produces: `is_arbitrated(pool, owner_worker_id: str, submitted_generation: int | None, generations: GenerationStore) -> bool` = `pool.multi()` (D3) and `submitted_generation is not None` and `generations.get(owner) != submitted_generation`.
- Produces: `is_folder_job(canonical: str) -> bool` (`canonical_to_fs(...).is_dir()`; OSError/outside root -> False).
- Produces: `apply_handoff(db_path: Path, job_id: str, from_worker: str, *, count: bool = True, hold: bool = False) -> bool`: ONE `sqlite3` connection, `BEGIN IMMEDIATE`: `pending_queue` row must be `submitted` and owned by `from_worker` (NULL = primary) else rollback, `False`; then (1) row -> `pending`, `worker_id` = NULL (hand-off) or `from_worker` literal (hold, D2), `handoff_count += 1` only when `count` and not `hold` (D4), `handed_off_from = from_worker` only when not `hold`, `submitted_generation = NULL`, `position` unchanged; (2) the scan result for the path whose ledger row is open -> status `handed_off` (rewrite `scans.results_json`); (3) the open `subs_generated` row for the path -> `completed_at = now`, `outcome = 'handed_off'`. Any exception rolls back all three.
- Produces on `PendingQueueStore`: `submitted_for_worker(worker_id: str) -> list[PendingJob]` (NULL = primary), `held_for(worker_id: str) -> list[PendingJob]` (pending with `worker_id == worker_id`), `release_hold(job_id: str) -> bool` (pending row `worker_id -> NULL`, count untouched).
- Produces: `class HandoffCoordinator: __init__(self, *, db_path, pending, pool, registry, generations)`; `async resolve_loss(job: PendingJob) -> str` (returns `LOST|HAND_OFF|HOLD`; `LOST` leaves the row for today's "Lost on restart" path and does nothing else; folder jobs return `LOST` without action); `async worker_gone(worker_id: str) -> int` (applies `resolve_loss` to every non-folder `submitted` job of that worker; returns the number moved).

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("state,policy,count,want", [
  ("active","hand_off",0,"hand_off"), ("active","hand_off",1,"lost"), ("active","keep",0,"hold"), ("active","keep",1,"hold"),
  ("paused","hand_off",0,"hold"), ("paused","hand_off",1,"hold"), ("draining","keep",0,"hand_off"), ("draining","hand_off",1,"lost"),
  ("disabled","hand_off",0,"hand_off")])
def test_decide_loss_table(state, policy, count, want)
def test_handoff_count_zero_vs_one_boundary():     # decide_loss(active, hand_off, 0) == hand_off ; (..., 1) == lost
def test_apply_handoff_resets_row_keeps_position_and_fields(): # source manual, priority 2, ignore_forced True, bypass_skip True, task "translate": after -> status pending, worker_id None, handoff_count 1, handed_off_from "w2", submitted_generation None, position/priority/source/ignore_forced/bypass_skip/task unchanged
def test_apply_handoff_closes_ledger_and_marks_scan(): # open ledger row -> outcome "handed_off", completed_at not None; scan result status "handed_off"
def test_apply_handoff_is_one_transaction():       # SQLite trigger RAISE(ABORT) on UPDATE of subs_generated -> returns/raises, pending row still submitted, scan result still ok
def test_apply_handoff_wrong_owner_is_noop():      # row owned by w3, from_worker "w2" -> False, nothing changed
def test_apply_handoff_primary_owner_is_null():    # worker_id NULL row, from_worker "primary" -> True
def test_apply_handoff_not_submitted_is_noop():    # pending row -> False
def test_user_handoff_does_not_count():            # count=False -> handoff_count stays 0 (D4)
def test_hold_keeps_worker_and_count():            # hold=True -> status pending, worker_id "w2" (D2), handoff_count unchanged, handed_off_from None; ledger closed handed_off (D5)
def test_hold_for_primary_stores_literal_primary():
def test_release_hold_clears_worker_not_count():
def test_is_arbitrated_requires_multi_and_changed_generation(): # one worker -> False even if gen differs (D3); two workers gen equal -> False; differ -> True; submitted_generation None -> False
def test_folder_job_is_never_handed_off(tmp_path, media_root): # directory canonical -> resolve_loss returns "lost", row unchanged
def test_worker_gone_moves_every_submitted_job_once(): # 3 submitted on w2 (one handoff_count 1, one folder) -> moved == 1 handed off + 1 lost-untouched ; second call moves 0
def test_resolve_loss_uses_worker_state_and_policy_from_registry(): # w2 policy keep -> job held for w2, not handed off
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_handoff.py` -> FAIL.
- [ ] **Step 3: Implement.** Use a fresh `sqlite3.connect(db_path, timeout=5, isolation_level=None)` per `apply_handoff`; read-modify-write `results_json` inside the transaction.
- [ ] **Step 4:** same command plus `tests/test_pending_queue.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): generation arbiter, one-transaction hand-off and held jobs (#674)`.

### Task 11: `handed_off` is not completed, in every closed-row reader

**Files:**
- Modify: `src/subarr/provenance.py` (`completed_paths_since` 221-232, `no_output_entries_since` 234-255, `no_output_paths_since` 257-273, `completed_without_bazarr` 275-298, `recent` 210-219 callers), `src/subarr/retime_tune.py:187-191`, `src/subarr/routers/home.py:302-306` and `:528-545`, `src/subarr/routers/queue.py` (`_path_outcome_chip` 295-430, `_SUPERSEDABLE_STATUSES` 445)
- Test: `tests/test_handed_off_excluded.py`

Enumeration (rerun `grep -rn "completed_at IS NOT NULL\|outcome" src/subarr` first; any reader found that is not listed gets a test and the same exclusion): `completed_paths_since`, `completed_without_bazarr`, `no_output_paths_since`, `no_output_entries_since` (already `outcome = 'no_output'`, pinned by test), `retime_tune` corpus query, `home.py` stages `written-back` count and activity kind, `existing_audit_service` and `app._on_subgen_restart` (both call `completed_paths_since`, covered by that test), `routers/provenance.py` history (shows the row, labelled; no exclusion).

**Interfaces:**
- Produces: each reader treats `outcome == 'handed_off'` as not completed; `_path_outcome_chip` returns `{"category": "handed_off", "label": "handed off", "detail": ...}` for status `handed_off` (not counted in `history_counts`, which keeps its keys); `handed_off` rows are in `_SUPERSEDABLE_STATUSES`.

- [ ] **Step 1: Write the failing tests** (seed one row `completed_at=now, outcome="handed_off"` and one `written` row for another path)

```python
def test_completed_paths_since_excludes_handed_off()
def test_completed_without_bazarr_excludes_handed_off():   # series_id set, bazarr_scan_triggered_at NULL -> not listed
def test_no_output_paths_since_ignores_handed_off_even_as_latest(): # older no_output row stays suppressed when a later handed_off row exists
def test_no_output_entries_since_unaffected()
def test_retime_corpus_excludes_handed_off(tmp_path)
def test_home_written_back_count_excludes_handed_off(app_with_stub)
def test_home_activity_kind_for_handed_off_row_is_not_done(app_with_stub)
def test_queue_history_shows_handed_off_chip_and_not_in_counts(app_with_stub): # scan result status handed_off -> row outcome.label == "handed off"; history_counts unchanged keys
def test_handed_off_scan_row_superseded_by_newer_attempt()
def test_mark_orphaned_before_leaves_handed_off_alone():   # status handed_off != ok -> not re-tagged orphaned
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_handed_off_excluded.py` -> FAIL.
- [ ] **Step 3: Implement** the exclusions (`AND (outcome IS NULL OR outcome != 'handed_off')` or Python filter).
- [ ] **Step 4:** same command plus `tests/test_queue.py tests/test_queue_supersede_564.py tests/test_provenance_watcher.py tests/test_retime_tune.py` -> PASS.
- [ ] **Step 5: Commit** `fix(workers): a handed-off ledger row is never counted as completed (#674)`.

### Task 12: Scan runner and submit path carry the worker

**Files:**
- Modify: `src/subarr/scan_runner.py` (`__init__` 150-206, `start` 244-282, `_run` 309-345, `_check_can_scan` 208-242), `src/subarr/scan_store.py` (`mark_orphaned_before` 204-250: add `only_worker: str | None = None`), `src/subarr/app.py` (`_feeder_submit` 555-607)
- Test: `tests/test_scan_runner_workers.py`

**Interfaces:**
- Consumes: Tasks 2, 4, 7.
- Produces: `ScanRunner.start(scan, audio_language_override=None, ignore_forced=False, bypass_skip=False, path_tasks=None, worker_id: str | None = None)` (None = primary, D1). `_run` computes `worker = pool.worker(worker_id)` only when the provider's object has `worker` (D11), `directory = canonical_to_subgen_batch(path, worker)`, reads `per_request_task` from `pool.caps(worker_id or "primary")` (the dispatch worker's own caps, never the combined snapshot), and calls `subgen.batch(directory, ..., worker_id=worker_id)` passing the kwarg ONLY when `worker_id` is not None (legacy fakes keep working). `WorkerNotMountedError` becomes a path result `error` status with a clear message, no request sent. `_check_can_scan` reads the dispatch worker's caps when `worker_id` given.
- `_feeder_submit(job)`: `worker_id = job.worker_id` (the feeder sets the chosen worker on a copy of the job, Task 13), `storage = storage_worker_id(worker_id)`, caps for `resolve_for_job`/`plan_job_dispatch` = `pool.caps(worker_id or "primary")` (falls back to `subgen_caps` when pool-less), `scans.create(paths, False, worker_id=storage)`, `runner.start(scan, ..., worker_id=storage)`, `provenance.record(..., worker_id=storage, submitted_generation=generations.get(worker_id or "primary"))`.
- `ScanStore.mark_orphaned_before(cutoff, completed_paths=None, live_basenames=None, only_worker: str | None = None)`: when given, only results with `owner_worker_id(result.worker_id) == only_worker` are considered.

- [ ] **Step 1: Write the failing tests**

```python
def test_run_sends_batch_to_the_scans_worker_with_its_mapping(): # w2 override {"": "/d"}; start(scan, worker_id="w2") -> w2 request params directory == "/d/TV/a.mkv"; primary requests == []
def test_run_default_worker_sends_no_worker_kwarg():     # legacy fake subgen whose batch() has no worker_id param still works
def test_dispatch_task_uses_dispatch_workers_caps_not_combined(): # primary per_request_task True, w2 False, scan on primary with path_tasks {"a":"translate"} -> request has task=translate ; scan on w2 -> no task param
def test_not_mounted_worker_marks_path_error_without_request(): # w2 {"": None}: result.status == "error", "not mounted" in result.error, w2 requests == []
def test_result_worker_id_persisted_for_non_primary_only():
def test_mark_orphaned_before_only_worker_filters_by_result_worker(): # two ok results (primary None, w2) -> only_worker="w2" re-tags only w2's; only_worker="primary" only the None one; None -> both (today)
def test_feeder_submit_threads_worker_into_scan_and_ledger(app_with_stub): # submit_job(replace(job, worker_id="w2")) -> scan result worker_id "w2", ledger worker_id "w2", submitted_generation == generations.get("w2"); primary job -> both NULL
def test_scheduler_started_scan_defaults_to_primary():
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_scan_runner_workers.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_scan_runner.py tests/test_subgen_per_request_task.py tests/test_subgen_restart_reconciliation.py tests/test_pending_reconcile.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): scan runner and submit path carry the chosen worker (#674)`.

### Task 13: Feeder routing, per-worker depth, reservations, adopt

**Files:**
- Modify: `src/subarr/pending_feeder.py` (`__init__` 74-110, `release_inflight` 161-172, `tick` 174-252), `src/subarr/app.py` (feeder construction ~608-618, `_record_scan_outcome` ~417-446)
- Test: `tests/test_pending_feeder_workers.py`; `tests/test_pending_feeder.py` unchanged and green

**Interfaces:**
- Consumes: `SubgenPool.queue_all(skip_unreachable=True)`, `eligible_workers`, `caps`, `worker_mounts`, Task 10 stores, D11.
- Produces: `PendingQueueFeeder.__init__(..., worker_caps_provider: Callable[[str], Any] | None = None, adopt_recorder: Callable[[PendingJob, str], None] | None = None, generations: GenerationStore | None = None)`; `_inflight: dict[tuple[str, str], float]` keyed `(worker_id, sg_path)`; `release_inflight(canonical_path: str, worker_id: str | None = None)` (None releases the path on every worker; `_record_scan_outcome` keeps calling it with the path only).
- `tick()` algorithm (one worker = identical call sequence to today): paused -> 0; `results = pool.queue_all(skip_unreachable=True)`; readable = entries without `error`; per-worker orphan sweep (Task 15); drop reservations per `(worker, path)` that surfaced in that worker's queue or aged `INFLIGHT_GRACE_S`; per worker `effective = depth + its reservations`, free via `subgen_capacity_free(processing_count=processing + its reservations, arena_in_flight=<arena count only for the worker the arena routes to = first of eligible_workers()>, n=caps(worker).concurrent_transcriptions)`; snapshot = `store.list(status=pending)` once, walked in order; for each job: candidates = `[held worker]` if `job.worker_id` else `eligible_workers(job.canonical_path)`; none (or held worker not eligible) -> skip; chosen = first candidate, full -> skip (no spill, phase 1); **adopt**: compute the path in EVERY readable worker's mapping, if any readable queue lists it -> `mark_submitted(job.id, worker_id=storage(listing worker), generation=generations.get(listing))`, call `adopt_recorder(job, listing_worker_id)`, no submit (listing worker wins even if it is not the chosen one); else `submit_job(dataclasses.replace(job, worker_id=chosen.id))`, on success `mark_submitted(job.id, worker_id=storage(chosen.id), generation=generations.get(chosen.id))` and reserve `(chosen.id, sg_path)`; on failure `set_status(..., STATUS_ERROR)` and continue. Stops when no worker has free capacity. A worker whose `/queue` read failed this tick gets no jobs.
- `adopt_recorder` in `app.py` calls `provenance.record(canonical_path=..., scan_id=None, series_id=..., sonarr_episode_id=..., radarr_movie_id=..., worker_id=storage(w), submitted_generation=gen(w))` (adoption always writes a ledger row).

- [ ] **Step 1: Write the failing tests** (`make_pool` from Task 6; fake queues per worker)

```python
def test_job_goes_to_lowest_level_eligible_worker():       # w_a level 2, w_b level 1, both eligible -> submit sees job.worker_id == "w_b"; row worker_id "w_b", submitted_generation == gens.get("w_b")
def test_ties_broken_by_list_order():
def test_depth_and_capacity_are_per_worker():              # w_b queue depth 2 of target 2 -> job NOT sent to w_a (no spill); w_b depth 1 -> submitted; concurrent_transcriptions 1 with processing 1 on w_b -> waits
def test_inflight_reservation_is_per_worker_and_path():    # same sg path reserved on w_a does not consume w_b's slot; reservation released when that worker's queue lists it
def test_adopt_checks_every_workers_queue():               # path listed by w_a (not the chosen w_b) -> row marked submitted to w_a, submit_job not called, adopt_recorder called with ("w_a")
def test_adopt_uses_each_workers_own_path_mapping():       # w_a override {"": "/d"} lists "/d/TV/a.mkv" -> adopted by w_a
def test_adopt_writes_ledger_row(app_with_stub):           # open ledger row exists with worker_id and submitted_generation after adoption
def test_failed_queue_read_on_one_worker_skips_only_that_worker(): # w_b read fails -> job goes to w_a? NO: w_b not eligible this tick -> w_a gets it; w_a fails -> nothing submitted, no exception
def test_unmountable_job_does_not_block_others():          # first job library mounted by nobody reachable, second job mountable -> second submitted, first stays pending, no spin (tick returns)
def test_held_job_only_goes_to_its_worker():               # pending row worker_id "w_b" and w_b ineligible -> not sent to w_a ; w_b eligible again -> sent to w_b
def test_paused_worker_gets_no_new_jobs():
def test_snapshot_walk_terminates_when_all_skipped():      # 50 pending jobs all unmountable -> tick completes < 1 s, submitted == 0
def test_one_worker_call_sequence_identical():             # recording FakeSubgen without queue_all: exactly one queue() call per tick, same submit order as tests/test_pending_feeder.py
def test_release_inflight_path_only_releases_all_workers():
def test_submit_failure_sets_error_and_continues_with_next_job():
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_pending_feeder_workers.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_pending_feeder.py tests/test_pending_ignore_forced.py tests/test_progress_and_coverage_queue.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): feeder routes by level with per-worker depth, reservations and adoption (#674)`.

### Task 14: Return of the original worker and duplicate cancellation

**Files:**
- Modify: `src/subarr/pending_feeder.py` (new `_reconcile_duplicates`, called each tick after adoption)
- Test: `tests/test_feeder_return_of_worker.py`

**Interfaces:**
- Consumes: Task 13, `pool.queue_cancel(path, worker_id=)`, `pool.caps(worker_id).queue_cancel`.
- Produces: `PendingQueueFeeder._reconcile_duplicates(results: list[WorkerQueue]) -> None`. Rules per `(listing worker W, path)` where an active `pending_queue` row exists for the canonical path: (a) row `pending` (not resubmitted) and `handed_off_from == W` or held for W -> W keeps it: row re-adopted as `submitted` to W via the Task 13 adopt path (new open ledger row, current generation, `handoff_count` unchanged); (b) row `submitted` to a different worker X -> `queue_cancel` on W when `caps(W).queue_cancel`; `cancelled: false` or cap missing -> leave it, no error; attempted once per `(W, path)` per process (`_cancel_tried` set); never cancel a path with no active row (foreign producers). Whichever worker's output lands first completes the open row (watcher, Task 16).

- [ ] **Step 1: Write the failing tests**

```python
def test_return_when_job_pending_readopts():               # row pending, handed_off_from "w2", w2 returns listing the path -> row submitted to w2, handoff_count unchanged (1), new open ledger row with w2 and current generation, no cancel sent
def test_return_when_job_submitted_elsewhere_cancels_on_original(): # row submitted to primary, w2 lists it -> POST /queue/cancel on w2 exactly once across 3 ticks
def test_cancel_not_sent_without_queue_cancel_cap():       # caps(w2).queue_cancel False -> no request, no exception, job left to finish
def test_cancel_refused_while_processing_is_left_alone():  # response {"cancelled": false, "reason": "processing"} -> no retry on next tick
def test_foreign_item_never_cancelled():                   # w2 lists a path with no pending_queue row -> no cancel
def test_held_job_returns_to_its_worker():                 # held for w2 (keep), w2 returns -> re-adopted if it lists it, else resubmitted to w2 only
def test_hand_off_now_without_mounting_worker_stays_pending(): # release_hold on a job whose library only w2 mounts, w2 down -> row pending, worker_id NULL, status not error, still queued
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_feeder_return_of_worker.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_pending_feeder_workers.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): return of the original worker re-adopts or cancels duplicates (#674)`.

### Task 15: Per-worker orphan sweep and restart reconcile

**Files:**
- Modify: `src/subarr/pending_queue.py` (`resolve_orphaned_submitted` 352-381), `src/subarr/pending_feeder.py` (sweep call, gone-worker rule), `src/subarr/app.py` (`_on_subgen_restart` 989-1040 -> per-worker adapter registered as `on_worker_restart`; coordinator + watchdog `on_worker_gone` wiring)
- Test: `tests/test_orphan_sweep_workers.py`

**Interfaces:**
- Produces: `PendingQueueStore.resolve_orphaned_submitted(live_subgen_paths: set[str], *, older_than_s: float, worker: Worker | None = None, skip: Callable[[PendingJob], bool] | None = None) -> int`: with `worker` given only rows owned by it (NULL = primary) are considered and the path is mapped with that worker (`canonical_to_subgen_batch(path, worker)`); rows for which `skip(job)` is true are left in place; `worker=None` keeps today's behaviour exactly.
- Feeder, per readable worker: `skip = lambda j: is_arbitrated(pool, w.id, j.submitted_generation, generations) and not is_folder_job(j.canonical_path)`; jobs skipped by the sweep whose `submitted_at` is past `ORPHAN_GRACE_S` are passed to `coordinator.resolve_loss(job)`; `LOST` result -> today's path (row dropped by the sweep next tick via `skip` returning False after `mark_lost`; implement as an explicit `PendingQueueStore.remove(job.id)` plus scan row orphaned through `mark_orphaned_before(only_worker=)`). A worker whose `/queue` read failed this tick is never swept and its rows are untouched.
- `app._on_subgen_restart` becomes `_on_worker_restart(worker_id, old, new, at)`: same body, `completed` and `live_basenames` from THAT worker's queue (`pool.queue(worker_id)`), `scans.mark_orphaned_before(..., only_worker=worker_id)`; for `multi()` the restarted worker's `submitted` rows are then resolved by the coordinator (hand-off per decision table) before orphan marking, so handed-off paths are not marked orphaned (status already `handed_off`).

- [ ] **Step 1: Write the failing tests**

```python
def test_sweep_only_touches_rows_of_the_given_worker():     # submitted rows on primary and w2, both old; sweep(live={}, worker=w2) removes only w2's
def test_sweep_maps_paths_with_the_workers_prefix():        # w2 override {"": "/d"}: live {"/d/TV/a.mkv"} keeps the row; live {"/media/TV/a.mkv"} removes it
def test_sweep_worker_none_is_todays_behaviour():
def test_sweep_never_runs_for_unreadable_worker():          # w2 /queue fails -> its old submitted rows still present after tick
def test_sweep_skips_arbitrated_rows_and_hands_them_off():  # generation bumped after submit, row missing from w2's readable queue, age 61 s -> row pending/handed_off_from "w2", NOT deleted
def test_sweep_at_grace_boundary():                         # age exactly 60.0 s -> acted on (today: not > cutoff), 59.9 -> kept
def test_boot_bump_blocks_sweep():                          # submitted at generation 0, GenerationStore.bump_all at boot -> not swept, handed off per table
def test_arbitrated_lost_second_time_follows_lost_on_restart(): # handoff_count 1 -> row removed, scan result orphaned
def test_unchanged_generation_sweeps_as_today():            # generation equal -> row deleted after 60 s
def test_single_worker_never_arbitrates():                  # D3: one worker, generation bumped -> swept as today
def test_restart_reconcile_is_per_worker():                 # w2 restarts: only w2 results become orphaned/handed_off; primary results stay ok
def test_restart_hand_off_does_not_wait_for_grace():        # decision 6: restart detected, jobs not listed -> handed off immediately
def test_restart_blip_keeps_listed_jobs():                  # restarted worker still lists the path -> not orphaned, not handed off
def test_gone_worker_after_grace_hands_off_via_watchdog_hook(): # on_worker_gone("w2") -> its submitted jobs handed off; before grace nothing
def test_keep_policy_worker_gone_holds_jobs():
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_orphan_sweep_workers.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_pending_reconcile.py tests/test_pending_queue.py tests/test_subgen_restart_reconciliation.py tests/test_pending_feeder_workers.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): per-worker orphan sweep and restart reconcile (#674)`.

### Task 16: Completion watcher per worker and the webhook

**Files:**
- Modify: `src/subarr/completion_watcher.py` (`__init__` 183-226, `_pass_pending` 371-424, `_output_verdict` 426-445, `complete_by_canonical` 489-501), `src/subarr/routers/queue.py` (`subgen_webhook_completed` 780-846)
- Test: `tests/test_completion_watcher_workers.py`, `tests/test_subgen_webhook_workers.py`

**Interfaces:**
- Produces: `CompletionWatcher.__init__(..., pool_provider=None, generations=None, worker_caps_provider=None)`; `_pass_pending` reads `pool.queue_all(skip_unreachable=True)` once (D11 wrapper otherwise) and for each open ledger entry uses the queue of `owner_worker_id(entry.worker_id)`: owner unreadable/unreachable -> entry skipped this pass (not completed); path mapped with the owner's worker; `has_queue`-missing compat check uses the owner's caps; arbitrated entry (Task 10 `is_arbitrated`, `entry.submitted_generation`) that left the queue: sidecar on disk -> `complete_entry(outcome=written)`, otherwise skipped (the arbiter owns it, never NO_OUTPUT).
- Produces: `complete_by_canonical(canonical_path: str, *, require_sidecar: bool = False) -> int`: with `require_sidecar` it completes only when `_find_srt_sidecar` finds one, outcome `written`.
- Webhook: candidates = `subgen_to_canonical(payload.file, worker)` for every enabled worker (deduplicated); open-ledger rows for the candidates; exactly one distinct canonical with an open row -> `complete_by_canonical(canonical, require_sidecar=True)`; zero or several -> one INFO log, `matched: 0`; no sidecar on disk -> INFO log, nothing completed, nothing cancelled. After completing, every worker whose last-read queue lists the path as **queued** (not processing) and whose caps support `queue_cancel` gets `queue_cancel` (duplicate copy); response keeps today's keys.

- [ ] **Step 1: Write the failing tests**

```python
def test_entry_is_matched_against_its_own_workers_queue():  # entry worker w2 path listed by primary only -> w2 queue empty -> entry completes; listed by w2 -> stays open
def test_unreachable_owner_skips_entry_without_completing(): # w2 /queue 500 -> entry open, no verdict, primary entries still processed
def test_null_worker_entry_reads_primary_queue()
def test_compat_mode_check_uses_owner_caps():               # w2 has_queue False, reachable -> its entries skipped; primary entries processed
def test_boot_bump_blocks_no_output():                      # entry submitted at generation 0, bump_all, path absent, no sidecar, age > 120 s -> NOT closed no_output, stays open
def test_arbitrated_entry_with_sidecar_completes_written()
def test_unchanged_generation_still_records_no_output_after_120s(): # NO_OUTPUT_MIN_AGE_S boundary: age 119 s -> wait, 120 s -> no_output
def test_single_worker_watcher_unchanged():                 # fake subgen with only queue() -> pre-change behaviour (tests/test_provenance_watcher.py unchanged)
def test_webhook_ignored_without_sidecar_on_disk(app_with_stub): # no .srt -> matched 0, ledger row still open, no cancel request
def test_webhook_completes_row_when_sidecar_exists_whichever_worker(app_with_stub): # row owned by w2, webhook file in primary prefix space + w2 prefix space -> completes once as written
def test_webhook_ambiguous_prefix_resolves_via_open_ledger_row(): # two workers share prefix /media, one open row -> completes that row
def test_webhook_zero_or_several_open_rows_ignored(caplog):  # two open rows for DIFFERENT canonicals both matching -> matched 0, one INFO line
def test_webhook_cancels_queued_duplicate_only():            # w2 lists path queued -> cancel sent to w2; listed processing -> no cancel; w2 queue_cancel False -> none
def test_webhook_disabled_setting_unchanged(app_with_stub)
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_completion_watcher_workers.py tests/test_subgen_webhook_workers.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_provenance_watcher.py tests/test_subgen_webhook.py tests/test_completion_watcher.py` (the existing watcher test files; glob `tests/test_completion_watcher*.py`) -> PASS.
- [ ] **Step 5: Commit** `feat(workers): completion watcher and webhook are worker-aware (#674)`.

### Task 17: Worker state control: pause, resume, disable, drain, stop now

**Files:**
- Create: `src/subarr/subgen_worker_control.py`
- Modify: `src/subarr/pending_feeder.py` (call `control.drain_tick()` each tick after the sweep), `src/subarr/app.py` (construct and register)
- Test: `tests/test_subgen_worker_control.py`

**Interfaces:**
- Consumes: Tasks 3, 7, 10, 13.
- Produces: `class WorkerControl: __init__(self, *, registry, pool_provider, pending, coordinator, on_pool_change: Callable[[], Awaitable[None]])`; `async set_state(worker_id: str, state: str) -> Worker` (validates transitions: only `active|paused|disabled` are settable; `disabled` on a worker that has submitted jobs becomes `draining` (D9/decision 8); `disabled` when it is the only enabled worker, or when the primary is the last enabled one -> `WorkerConfigError("cannot disable the last enabled worker")`; re-enabling sets `active` and triggers an immediate probe); `async drain_tick() -> None`; `drain_status(worker_id) -> dict` = `{"left": n}` where `left` = queued + processing jobs still on it; `async stop_now(worker_id: str) -> int` (hand off every submitted job of the worker, `count=False`, `queue_cancel` best effort, state -> `disabled`, returns jobs moved); `async remove(worker_id: str) -> str` (primary -> `WorkerConfigError`; no owned/held jobs -> deleted and `generations.forget`; else D9, returns `"draining"`).
- `drain_tick` for each `draining` worker whose `/queue` is readable: queued (not processing) jobs it owns -> `queue_cancel` on the worker then `apply_handoff(..., count=False)`; processing job stays; when the worker lists nothing of ours and owns no submitted rows -> state `disabled` (and removed when `remove_when_drained`), saved via registry. Unreachable draining worker -> falls to `worker_gone` rules after grace.
- `pause`: no change to existing jobs; resuming (`active`) lets Task 13 send held jobs back.

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_stops_new_work_but_keeps_listed_jobs():     # paused w2 with 2 submitted: no hand-off, feeder sends nothing new to it
def test_resume_releases_held_jobs_to_it():
def test_disable_with_submitted_jobs_becomes_draining():    # state "draining", drain_status["left"] == 3
def test_disable_without_jobs_is_immediate():
def test_drain_hands_off_queued_cancels_them_and_keeps_processing(): # w2 queue: 2 queued, 1 processing -> 2 cancel requests, 2 rows pending/handed_off_from "w2" handoff_count unchanged (D4), processing row still submitted on w2
def test_drain_completes_to_disabled_when_empty():          # after processing job leaves the queue and its row is closed -> state "disabled"
def test_stop_now_hands_off_everything_including_processing(): # count False, state disabled, returns 3
def test_stop_now_accepts_duplicate_work_cancel_best_effort(): # cancel refused for processing -> no error
def test_cannot_disable_last_enabled_worker():              # WorkerConfigError
def test_cannot_disable_primary_when_no_other_enabled():
def test_primary_can_be_disabled_when_another_enabled():
def test_remove_with_jobs_becomes_draining():               # D9: remove_when_drained True, worker still in registry
def test_remove_without_jobs_deletes_and_forgets_generation():
def test_remove_primary_refused():
def test_remove_after_drain_completes_deletes_worker():
def test_hand_off_now_without_mounting_worker_stays_pending(): # release_hold when only a down worker mounts the library -> pending, worker_id NULL
def test_re_enable_probes_immediately_and_is_ineligible_until_probe_ok():
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_worker_control.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_subgen_handoff.py tests/test_pending_feeder_workers.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): pause, drain, stop now and remove-with-jobs (#674)`.

### Task 18: Worker-aware readers and the queue API

**Files:**
- Modify: `src/subarr/routers/queue.py` (`get_queue` 638-778, `_refresh_history_cache` 600-635, `CancelRequest`/`cancel_queued` 844-885, pending list 998-1010), `src/subarr/routers/home.py` (`_stages_block` queue read 238-258, `_subgen_tile` 106-130, payload ~73), `src/subarr/routers/enrichment.py` (`_gpu_busy` 41-52), `src/subarr/arena_service.py` (capacity gate 245-275), `src/subarr/routers/subgen_setup.py` (`post_config` stays primary)
- Test: `tests/test_queue_api_workers.py`

**Interfaces:**
- Produces: `CancelRequest.worker_id: str | None = None` (default primary); `cancel_queued` reads `pool.caps(worker)`'s `queue_cancel` (503 text unchanged when missing), calls `pool.queue_cancel(path, worker_id=...)`, unknown worker -> 404, unreachable -> 502.
- Produces: `GET /api/queue` with more than one worker configured: items from `queue_all()` merged, each item gains `worker_id` and `worker_name`, translated/filtered with that worker's prefixes (`_is_library_job` uses the worker's prefixes), query param `?worker_id=` filters to one worker, an unreachable worker adds `{"worker_errors": {id: msg}}` and never fails the call, `processing_count`/`queued_count` are sums; with one worker the response is byte-identical to today (no new keys); progress logs stay primary-only (other workers' rows carry no `progress`). History rows gain `worker_id`/`worker_name` (and `handed_off_from_name`) only when multi. Pending list rows gain `held_for` (name or None) only when multi.
- Other readers use `queue_all()` aggregated: `home.py` stages (sum), `enrichment._gpu_busy` (busy if any worker processing), `arena_service` capacity gate reads the worker the arena routes to (`pool.select_worker()`), its `caps` and queue.
- Produces: dashboard payload key `subgen_worker_tiles: list[{id,name,status,version,extra,offline_since}]` only when multi; `subgen_outage` unchanged key (watchdog Task 9 semantics).

- [ ] **Step 1: Write the failing tests**

```python
def test_get_queue_single_worker_response_unchanged(app_with_stub): # keys exactly as before (golden key set), items without worker_id
def test_get_queue_two_workers_merges_and_labels():          # items carry worker_id/worker_name; counts are sums
def test_get_queue_worker_filter():                          # ?worker_id=w2 -> only w2 items
def test_get_queue_unreachable_worker_reported_not_raised(): # worker_errors == {"w2": "..."} ; 200
def test_get_queue_translates_items_with_each_workers_prefixes(): # w2 lists /d/TV/a.mkv -> library job recognised (not dropped as arena path)
def test_cancel_defaults_to_primary():
def test_cancel_targets_named_worker_and_checks_its_caps():  # w2 queue_cancel False -> 503; primary True -> still 503 for w2
def test_cancel_unknown_worker_404_and_unreachable_502()
def test_gpu_busy_true_if_any_worker_processing():
def test_dashboard_stage_counts_sum_workers():
def test_dashboard_has_worker_tiles_only_when_multi():
def test_outage_banner_only_when_no_worker_reachable():      # primary down, w2 up -> payload subgen_outage is None; both down -> dict
def test_arena_capacity_gate_reads_routed_worker():
def test_pending_list_shows_held_for_only_when_multi():
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_queue_api_workers.py` -> FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4:** same command plus `tests/test_queue.py tests/test_queue_supersede_564.py tests/test_pending_queue_api.py tests/test_enrichment_requeue.py tests/test_subgen_capacity.py` and any `tests/test_dashboard*.py tests/test_home*.py` -> PASS.
- [ ] **Step 5: Commit** `feat(workers): worker-aware queue API, cancel, dashboard and gates (#674)`.

### Task 19: Workers API, refusals, warnings, telemetry

**Files:**
- Create: `src/subarr/routers/subgen_workers.py` (registered in `app.py` next to `r_subgen_setup`, line ~1294)
- Modify: `src/subarr/routers/queue.py` (add `POST /queue/pending/{job_id}/hand-off`), `src/subarr/app.py` (`health_tasks` 1306-1331 adds `subgen_worker_warnings`), `src/subarr/telemetry.py` (adds `subgen_worker_count`)
- Test: `tests/test_subgen_workers_api.py`

**Interfaces:**
- Produces: `GET /api/subgen/workers` -> `{"workers": [{id, name, url, state, level, offline_policy, path_overrides, is_primary, url_managed_by_env, reachable, offline_since, version, patch_rev, queue_cancel, draining: {"left": n} | null, held_count, remove_when_drained}], "version_mismatch": [{id, name, version, patch_rev}] | null, "warnings": [{worker_id, kind: "gone_with_held_jobs", hours}]}`; `PUT /api/subgen/workers` body `{"workers": [...]}` replaces the list through `WorkerControl`/`WorkerRegistry.replace` (reorder, rename, level, policy, overrides, add; removal per D9) then `pool` rebuild + immediate probe of new workers; `POST /api/subgen/workers/test` body `{url}` -> `{ok, version, error, detail, has_queue, has_batch, refused: str | None}`; `POST /api/subgen/workers/{id}/state` `{state}`; `POST /api/subgen/workers/{id}/stop-now`; `POST /api/queue/pending/{job_id}/hand-off` (`release_hold`, 404 unknown, 409 not held).
- Refusals (422 with clear text, in both the test endpoint and PUT): extra worker whose probe lacks `has_queue` or `has_batch`; enabling any extra worker while worker 1 lacks `/queue`; duplicate URL after normalisation (lower-cased scheme/host, trailing `/` stripped, default port dropped) against any other worker including primary; primary `url` in the body is ignored; env-managed `SUBGEN_URL` -> `url_managed_by_env: true`.
- `warnings`: `gone_with_held_jobs` when a worker's `unreachable_since_wall` is older than 24 h (boundary: exactly 24 h = warn; 23 h 59 m = none) and `held_count > 0`. The same list is `health_tasks()["subgen_worker_warnings"]` (empty list with one worker). `version_mismatch` when enabled workers' `version` or `patch_rev` differ.
- Telemetry: `subgen_worker_count` = number of workers (1 on single-worker installs); existing fields still read worker 1.

- [ ] **Step 1: Write the failing tests**

```python
def test_get_workers_single_worker_shape(app_with_stub):         # one entry, is_primary True, version_mismatch None, warnings []
def test_put_add_worker_probes_and_is_ineligible_until_probe_ok()
def test_put_reorder_keeps_ids_and_jobs():                       # list order swapped -> ids unchanged, owned jobs still owned
def test_put_remove_with_jobs_keeps_worker():                    # response worker.state "draining", remove_when_drained True
def test_put_remove_primary_refused():
def test_put_primary_url_in_body_ignored_and_env_flagged(monkeypatch):
def test_test_endpoint_refuses_worker_without_queue():           # has_queue False -> ok False, refused mentions "/queue"
def test_test_endpoint_refuses_worker_without_batch()
def test_put_refuses_extra_worker_when_primary_lacks_queue():
def test_duplicate_url_refused():                                # "http://sg2:9000" vs "HTTP://SG2:9000/" ; and equal to primary url
def test_invalid_level_and_state_422()
def test_state_endpoint_pause_resume_disable_drain()
def test_stop_now_endpoint_returns_moved_count()
def test_hand_off_endpoint_clears_hold_and_does_not_count():     # 404 unknown id, 409 when job not held
def test_version_mismatch_lists_each_workers_version():
def test_warning_after_24h_with_held_jobs_boundary():            # 24h exactly -> warning ; 23h59m -> none ; 25h without held jobs -> none
def test_health_tasks_has_worker_warnings_key()
def test_telemetry_reports_worker_count():                       # 1 with a single worker, 2 with two
def test_workers_endpoints_require_auth_like_other_settings_routes()
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_subgen_workers_api.py` -> FAIL.
- [ ] **Step 3: Implement.** Reuse `routers/onboarding._test_subgen` for the probe; follow `routers/libraries.py` for router style.
- [ ] **Step 4:** same command plus `tests/test_telemetry_subgen_cause.py tests/test_telemetry_onboarding.py tests/test_onboarding.py tests/test_auth*.py` (existing auth test files) -> PASS.
- [ ] **Step 5: Commit** `feat(workers): workers API, refusals, held-job warnings and telemetry (#674)`. **PR 2 ends here** (branch `feat/674-failover-engine`).

---

# PR 3: UI, changelog, release notes

Frontend rules for every UI task: source is `src/subarr/static/v1/home-hifi/*.jsx`; server data via the existing `apiFetch` helper (`api-fetch.mjs`) and the pattern in `libraries-editor.jsx`; pure decision logic goes in a `.mjs` module so vitest tests it without a DOM; run `npm run build:frontend` after JSX edits and commit the regenerated bundles; `npm run check:frontend` must report no drift. Tests live in `src/subarr/static/v1/home-hifi/__tests__/` (pattern: `libraries-binding.test.js`, `subgen-outage-banner.test.jsx`, `queue-requeue-564.test.jsx`).

### Task 20: Settings worker list (names, level, state, policy, add/remove)

**Files:**
- Create: `src/subarr/static/v1/home-hifi/workers-editor.jsx`, `src/subarr/static/v1/home-hifi/workers-util.mjs`
- Modify: `src/subarr/static/v1/home-hifi/settings.jsx` (Subgen panel at the `rail.id === 'subgen'` blocks, ~2097-2138; `INTEGRATION_FIELDS` subgen row 164), regenerated `settings.bundle.js(.map)`
- Test: `__tests__/workers-util.test.js`, `__tests__/workers-editor.test.jsx`

**Interfaces:**
- Consumes: `GET/PUT /api/subgen/workers`, `POST /api/subgen/workers/{id}/state`, `POST .../stop-now`, `POST .../test` (Task 19).
- Produces: `workers-util.mjs`: `stateLabel(worker) -> string` ("Active", "Pause", "Disable", `Draining (N left)`), `canDisable(workers, id) -> boolean` (false for the last enabled), `canRemove(worker) -> boolean` (false for primary), `moveWorker(workers, id, dir) -> workers[]`, `showWorkerList(workers) -> boolean` (false when only primary and no extra: single-worker card looks as today plus an "Add worker" button), `dedupeKey(url)` (same normalisation as Task 19).
- Produces: `<WorkersEditor/>`: list with name, URL (read-only with an env note for worker 1), level number input (>= 1), state control, When offline select (`hand off its jobs` / `keep them for it`), move up/down, remove, **Stop now** button visible only while draining, Add worker, Test button per row (shows refusal text), Save.

- [ ] **Step 1: Write the failing tests**

```js
// workers-util.test.js
it('labels draining with the count', () => expect(stateLabel({state:'draining', draining:{left:3}})).toBe('Draining (3 left)'))
it('cannot disable the last enabled worker', () => expect(canDisable([{id:'primary',state:'active'}], 'primary')).toBe(false))
it('can disable primary when another is enabled', ...) // true
it('cannot remove primary', ...)
it('single worker hides the list but keeps Add worker', () => expect(showWorkerList([{id:'primary'}])).toBe(false))
it('moveWorker clamps at the ends', ...)       // up on first item returns same order
it('dedupeKey ignores case, trailing slash and default port', () => expect(dedupeKey('HTTP://SG:80/')).toBe(dedupeKey('http://sg')))
// workers-editor.test.jsx (jsdom, mocked apiFetch)
it('renders level and state controls per worker and Stop now only while draining')
it('shows the refusal text returned by the test endpoint')
it('Save sends the ordered list and never sends a primary url')
it('level input rejects 0 and non-integers (boundary 1 accepted)')
```

- [ ] **Step 2:** `npx vitest run --cache=false --fsModuleCache=false src/subarr/static/v1/home-hifi/__tests__/workers-util.test.js src/subarr/static/v1/home-hifi/__tests__/workers-editor.test.jsx` -> FAIL.
- [ ] **Step 3: Implement** util, component, settings integration; `npm run build:frontend`.
- [ ] **Step 4:** same vitest command -> PASS; `npm run check:frontend` -> no drift.
- [ ] **Step 5: Commit** `feat(workers): settings worker list (#674)` including regenerated bundles.

### Task 21: Per-library path table, version warning

**Files:**
- Create: `src/subarr/static/v1/home-hifi/worker-paths.jsx`
- Modify: `workers-editor.jsx` (collapsible path table per worker), `workers-util.mjs`, regenerated `settings.bundle.js(.map)`
- Test: `__tests__/worker-paths.test.js`, `__tests__/worker-paths.test.jsx`

**Interfaces:**
- Consumes: `GET /api/settings/libraries` (`routers/libraries.py:70`), `path_overrides` shape of D6, `version_mismatch` from `GET /api/subgen/workers`.
- Produces: `workers-util.mjs`: `pathRowState(override) -> "inherit" | "override" | "not_mounted"` (`undefined` -> inherit, string -> override, `null` -> not_mounted), `pathRowLabel(lib, override)` (`inherit (/media/Movies)`, the override string, `not mounted`), `setOverride(overrides, slug, value)` (empty string input removes the key, never stores `""` as a prefix; library 0's key is `""`), `versionWarning(mismatch) -> string | null` naming each worker's version.

- [ ] **Step 1: Write the failing tests**

```js
it('pathRowState maps undefined/string/null', ...)
it('inherit label shows the library prefix', () => expect(pathRowLabel({subgen_prefix:'/media/Movies'}, undefined)).toBe('inherit (/media/Movies)'))
it('empty override input removes the key', ...)
it('library 0 uses the empty-string key', ...)
it('override for a library that no longer exists is not rendered but is preserved on save', ...)
it('versionWarning names every worker and version, null when mismatch is null', ...)
it('table renders one row per library with inherit / override / not mounted choices') // jsx
it('saving not mounted sends null for that slug')
```

- [ ] **Step 2:** `npx vitest run --cache=false --fsModuleCache=false src/subarr/static/v1/home-hifi/__tests__/worker-paths.test.js src/subarr/static/v1/home-hifi/__tests__/worker-paths.test.jsx` -> FAIL.
- [ ] **Step 3: Implement**; `npm run build:frontend`.
- [ ] **Step 4:** same command plus Task 20 tests -> PASS; `npm run check:frontend` clean.
- [ ] **Step 5: Commit** `feat(workers): per-library path table and version warning (#674)`.

### Task 22: Queue page worker labels, held jobs, Hand off now

**Files:**
- Modify: `src/subarr/static/v1/home-hifi/queue.jsx` (Processing/Queued rows, history rows, Pending list, cancel call), new `queue-workers.mjs`, regenerated `queue.bundle.js(.map)`
- Test: `__tests__/queue-workers.test.js`, `__tests__/queue-workers.test.jsx`

**Interfaces:**
- Consumes: `worker_id`, `worker_name`, `held_for`, `handed_off_from_name` fields and `worker_errors` from Task 18; `POST /api/queue/pending/{id}/hand-off`; `POST /api/queue/cancel` with `worker_id`.
- Produces: `queue-workers.mjs`: `showWorkerLabels(queue) -> boolean` (true only when items carry `worker_id` values that differ across the response or the response has `worker_errors`), `rowWorkerLabel(row) -> string | null`, `handedOffLabel(row) -> "handed off from <name>" | null`, `heldLabel(job) -> "held for <name>" | null`, `cancelBody(row) -> {path, worker_id?}` (`worker_id` only when the row has one).

- [ ] **Step 1: Write the failing tests**

```js
it('single worker: no labels anywhere', ...)
it('two workers: Processing and Queued rows show the worker name')
it('history row shows "handed off from W2"')
it('pending job held for W2 shows "held for W2" and a Hand off now button; plain pending job shows neither')
it('Hand off now posts to /api/queue/pending/<id>/hand-off and refreshes')
it('cancel sends the rows worker_id')
it('worker_errors renders a per-worker unreachable note without hiding other workers rows')
it('other workers rows show no progress bar')
```

- [ ] **Step 2:** `npx vitest run --cache=false --fsModuleCache=false src/subarr/static/v1/home-hifi/__tests__/queue-workers.test.js src/subarr/static/v1/home-hifi/__tests__/queue-workers.test.jsx` -> FAIL.
- [ ] **Step 3: Implement**; `npm run build:frontend`.
- [ ] **Step 4:** same command plus `__tests__/queue-requeue-564.test.jsx __tests__/queue-benign-skip-569.test.js __tests__/queue-model-load-692.test.jsx __tests__/queue-arena-slot.test.js` -> PASS; `npm run check:frontend` clean.
- [ ] **Step 5: Commit** `feat(workers): queue page worker labels, held jobs and Hand off now (#674)`.

### Task 23: Dashboard tiles, outage banner, health warning

**Files:**
- Modify: `src/subarr/static/v1/home-hifi/dashboard.jsx` (subgen tile), `subgen-outage.mjs`, `subgen-outage-banner.jsx`, `health.jsx` (task list ~423, add warnings block), regenerated `home.bundle.js(.map)`, `health.bundle.js(.map)`
- Test: `__tests__/subgen-workers-dashboard.test.jsx`, `__tests__/health-worker-warning.test.jsx`; `__tests__/subgen-outage.test.js`, `subgen-outage-banner.test.jsx` unchanged and green

**Interfaces:**
- Consumes: `subgen_worker_tiles`, `subgen_outage` (Task 18), `subgen_worker_warnings` (Task 19).
- Produces: one subgen tile per worker when `subgen_worker_tiles` exists (each shows `offline since` from `offline_since`); with it absent the tile is today's; the banner renders only for `subgen_outage` (already "no worker reachable" server-side) and its message still reads from `outage`; health page shows a warning row per `subgen_worker_warnings` entry naming the worker and hours, none when the list is empty.

- [ ] **Step 1: Write the failing tests**

```js
it('no subgen_worker_tiles: renders the single tile exactly as before')
it('renders one tile per worker with its offline since')
it('banner hidden when subgen_outage is null even if one worker tile is down')
it('banner shown when subgen_outage present (existing 10-minute rule unchanged)')
it('health page shows a warning naming the worker and hours for gone_with_held_jobs')
it('health page shows nothing for an empty warnings list')
```

- [ ] **Step 2:** `npx vitest run --cache=false --fsModuleCache=false src/subarr/static/v1/home-hifi/__tests__/subgen-workers-dashboard.test.jsx src/subarr/static/v1/home-hifi/__tests__/health-worker-warning.test.jsx` -> FAIL.
- [ ] **Step 3: Implement**; `npm run build:frontend`.
- [ ] **Step 4:** same command plus `__tests__/subgen-outage.test.js __tests__/subgen-outage-banner.test.jsx __tests__/dashboard-cta.test.js __tests__/health-paused-666.test.jsx` -> PASS; `npm run check:frontend` clean.
- [ ] **Step 5: Commit** `feat(workers): per-worker dashboard tiles, banner and health warning (#674)`.

### Task 24: CHANGELOG and release notes

**Files:**
- Modify: `CHANGELOG.md` (under `## [Unreleased]`, line 8)
- Test: `tests/test_changelog_workers.py`

**Interfaces:** none produced.

- [ ] **Step 1: Write the failing test**

```python
def test_changelog_unreleased_mentions_workers_and_downgrade_note():  # text between "## [Unreleased]" and next "## [" contains "#674", "#679", "worker", and a sentence with "downgrade" naming "handed_off"
def test_changelog_cites_only_674_and_679_for_this_feature():          # no other "#NNN" inside the new Unreleased block
def test_changelog_states_single_worker_unchanged():                   # contains "single worker" and "unchanged"
```

- [ ] **Step 2:** `python -m pytest -q -p no:cacheprovider tests/test_changelog_workers.py` -> FAIL.
- [ ] **Step 3: Write** the Added / Changed entries: ordered worker list with failover (#679, #674), levels, per-library paths with not-mounted, one automatic hand-off per job, restart hand-off, Pause / Disable-drains / Stop now, keep policy with held jobs and Hand off now, version-mismatch warning, outage banner only when no worker is reachable, `subgen_worker_count` telemetry; a single-worker install is unchanged. Downgrade note: a build older than migration 036 reads `handed_off` ledger rows as completed (no schema guard is added, consistent with `migrate.py`).
- [ ] **Step 4:** same command -> PASS.
- [ ] **Step 5: Commit** `docs(workers): changelog and downgrade note (#674)`. **PR 3 ends here** (branch `feat/674-workers-ui`).

---

## Self-review record

Checked: 24 tasks (PR1 8, PR2 11, PR3 5); every spec bullet mapped; decisions D1-D11 listed in Global Constraints; LF only.
