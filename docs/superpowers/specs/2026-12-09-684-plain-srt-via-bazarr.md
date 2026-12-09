# Spec: a plain .srt that Bazarr recorded as English is marked "via Bazarr" (coaxk/subarr#684)

Date 2026-12-09. Base: `main` at `29b1568` (the #695 merge). Work happens on branch
`feat/684-via-bazarr`. STATUS: decided by Judd 2026-12-09, spec-checked twice. BUILT 2026-12-09 on this branch; the review notes at the end of this file list what changed from the text below.

Decisions (Judd, 2026-12-09):

- D1: the row STAYS in the snapshot, gets a `via Bazarr` chip, and is hidden by a new default
  filter. Nothing queues it automatically.
- D2: only rows subarr has probed (`verification_state == "verified"`) can be marked.
- D3: a plain `.srt` Bazarr recorded in ANOTHER language keeps today's `srt no-lang` chip and
  its tooltip names Bazarr's language.

## 1. What was measured

Live Bazarr 1.6.2, read-only, 2026-12-08 and 2026-12-09 (local dates):

- `GET /api/movies?start=0&length=-1` answers `{"data": [...], "total": 514}`. Each movie has
  `radarrId` (int), `path`, `monitored`, `missing_subtitles` (list) and `subtitles` (list).
- `GET /api/movies?radarrid[]=<a>&radarrid[]=<b>` answers only those movies. `radarrid[]` is
  the literal parameter name, repeated once per id. 100 ids asked: 100 back, all present, body
  keys `data` and `total`. 250 ids in one request: 250 back. An unknown id: 200 with an empty
  `data`.
- Every `subtitles` entry has the keys `code2`, `code3`, `name`, `forced`, `hi`, `path`,
  `file_size`, `embedded_track_id`, `id`. 593 of 635 entries are embedded tracks (`path` is
  null); 42 are files. `forced` and `hi` are real booleans.
- For all 42 file entries: `file_size` is an int and equals the size of the file on disk, and
  the file sits in the same folder as the video.
- 7 entries are a plain `<stem>.srt`. Bazarr recorded 5 as `he` and 2 as `en`; reading the
  files, all 7 are right. None of the 7 movies has anything in `missing_subtitles`, including
  a movie whose ONLY subtitle is the Hebrew file. So "Bazarr does not want it" alone would
  have counted a Hebrew-only movie as covered in English.
- A `missing_subtitles` entry is `{"name", "code2", "code3", "forced", "hi"}`.
- Read in the running Bazarr 1.6.2 source (`subtitles/indexer/utils.py`
  `guess_external_subtitles`, `subtitles/indexer/movies.py` `store_subtitles_movie`): a file
  with no language in its name gets its language from a content guess; when the guess fails
  the file is NOT stored (`Skipping subtitles because we are unable to define language`). There
  is no fallback to a default language. Files over 1 MB are not guessed and so not stored.
  Bazarr itself identifies an already-indexed file by path plus `file_size`.
- Not measured: series.

In subarr at the base commit:

- The plain-`.srt` row is produced only by `_add_radarr_blind_movie_rows`
  (`src/subarr/coverage_engine.py`): `item.sidecar_no_lang` is the list of file NAMES from
  `_scan_for_srt` (a shallow scan of the movie folder) that are exactly `<stem>.srt`. Those rows
  hard-code `missing_subtitles=["en"]` and `_score` takes 5000 off them.
- A movie in Bazarr's wanted list never reaches that pass (it is skipped by radarr id).
- `BazarrClient` (`src/subarr/integrations/bazarr.py`) has no call to `GET /api/movies`.
- That pass runs once per Radarr instance, inside `for _radarr_inst in radarr_ids:` in
  `build_coverage`.
- Automatic queueing (scheduler, schedule preview, backfill) all goes through
  `auto_queue.evaluate`, which asks `_filter_reason(item, rules)` for each verified row.
- `GET /api/coverage` applies its `hide_*` filters at read time in `_apply_filters_and_pack`
  (`src/subarr/routers/coverage.py`). Rows that are not `verified` are never filtered there.
- The Coverage page keeps one user filter in `localStorage` (`subarr.only_wanted_langs`), reads
  it in `useLiveCoverage` on every fetch, and refetches on the window event
  `coverage-prefs-changed` (`WantedLangsChip` in `coverage.jsx`).

## 2. Rule

A movie row from `_add_radarr_blind_movie_rows` is MARKED (`via_bazarr = True`) when ALL of:

1. The row's `verification_state` is `"verified"`, its `sidecar_no_lang` is not empty, and its
   `bazarr_radarr_id` passes `type(x) is int`.
2. A Bazarr instance routed to this Radarr instance (section 3.4) answered for this build.
3. Bazarr has a movie record whose `radarrId` passes `type(x) is int` and equals the row's id.
   When Bazarr returns two records with the same id, the first is used.
4. That record's `subtitles` list has an entry that IS THE FILE (4a) and VOUCHES (4b):
   - 4a. `path` is a non-empty string. Split it on `/` and `\`, drop empty segments. Its last
     segment equals, exactly and case-sensitively, one of the names in `sidecar_no_lang`, and
     its second-to-last segment equals, exactly, the last segment of the row's
     `canonical_path` (the movie folder). A path with fewer than two segments does not match.
   - 4b. `code2` is a string whose lower-cased, stripped value is `en`; `forced` is one of
     `False`, `None`, `"False"`, `"false"` (anything else counts as forced); and `file_size`
     passes `type(x) is int` and equals the size in bytes of that file on disk as subarr sees
     it. `hi` does not matter.
5. That record's `missing_subtitles` is a list with no dict entry whose `code2` is a string
   lower-casing to `en`. A `missing_subtitles` that is not a list fails this rule.

Anything else leaves the row unmarked: unprobed, no Bazarr routed, Bazarr unreachable or
erroring, the movie unknown to Bazarr, the file not in Bazarr's list, another folder, another
language, forced, a size that differs or cannot be read, English still wanted. A failure can
only leave a gap showing.

Stated limit: a file replaced by another file of the same byte size after Bazarr's last scan
is marked on old data. The size check catches every other swap.

D3: when the row is NOT marked and some entry passes 4a with a `code2` string whose lower-cased,
stripped value is not empty and not `en`, the row gets
`sidecar_bazarr_lang = {"code2": <that value>, "name": <the entry's name if it is a non-empty
string, else that value>}` from the FIRST such entry. `None` in every other case, including
every marked row. D3 looks only at 4a and `code2`: `forced`, `file_size` and
`missing_subtitles` play no part in it. Rows that fail rule 1 (unprobed, no id) are never
looked up, so they never get a language.

A marked row keeps its `sidecar_no_lang`, its score and its score reasons unchanged.

## 3. Backend

Files that change: `src/subarr/integrations/bazarr.py`, `src/subarr/coverage_engine.py`,
`src/subarr/routers/coverage.py`, `src/subarr/auto_queue.py`.
New test files: `tests/test_bazarr_movies_by_id_684.py`, `tests/test_plain_srt_via_bazarr_684.py`.
No other source file changes. All fixture titles and paths are synthetic (`Movie A (2001)`).

### 3.1 `BazarrClient.movies_by_radarr_ids(self, ids: list[int]) -> list[dict[str, Any]]`

Add directly after `movies_wanted`.

- Keeps only ids passing `type(x) is int`, removes duplicates keeping first-seen order. An empty
  result returns `[]` with no request.
- For each chunk of 100 ids, in order: `d = await self._get("/api/movies", params={"radarrid[]": chunk})`
  and extend the result with `d["data"]` when `d` is a dict and `d.get("data")` is a list;
  otherwise that chunk contributes nothing.
- Lets `IntegrationError` from `_get` propagate.
- Docstring: the parameter name was read live against Bazarr 1.6.2 on 2026-12-09 (100 ids and
  250 ids in one request both answered in full); re-check when `.github/bazarr-verified-version`
  is bumped.

### 3.2 `CoverageItem`

Two new fields directly after `sidecar_no_lang`:

```python
    # #684: Bazarr recorded the plain sidecar as English (same folder, same size).
    via_bazarr: bool = False
    # #684: Bazarr's language for a plain sidecar it recorded as NOT English.
    sidecar_bazarr_lang: dict | None = None
```

`to_dict` gains `"via_bazarr": self.via_bazarr` and `"sidecar_bazarr_lang": self.sidecar_bazarr_lang`
directly after the `"sidecar_no_lang"` line. `from_dict` needs no change (it copies every key
that is a field name); the round-trip test proves it.

### 3.3 Pure helper in `coverage_engine.py`

```python
def _bazarr_vouches_plain_srt(
    record: Any, plain_names: list[str], folder_name: str, sizes: dict[str, int]
) -> tuple[bool, dict | None]:
```

Place it directly after `_is_plain_sidecar_for`. Applies rules 4 and 5 and D3 of section 2.
`sizes` maps a plain file name to its size on disk; a name missing from it cannot vouch.
Returns `(True, None)` when marked, else `(False, lang_or_None)`. An entry that passes 4a and
4b marks the row whatever other entries say (order does not matter). Never raises: a record that
is not a dict, a `subtitles` that is not a list, an entry that is not a dict, and a `path`
that is not a string are skipped. `folder_name == ""` matches nothing.

### 3.4 `_add_radarr_blind_movie_rows`

- New keyword-only argument, last in the signature:
  `bazarr_movies: Callable[[list[int]], Awaitable[list[dict]]] | None = None`.
  Add `from collections.abc import Awaitable, Callable` to the imports (the module imports
  neither today).
- The per-movie loop does not change.
- After the loop and before the `sources[...]` line, when `bazarr_movies is not None`:
  1. `candidates` = rows of `new_rows` passing rule 1.
  2. No candidates: Bazarr is not called.
  3. Otherwise call `records = await bazarr_movies(sorted(<distinct candidate ids>))` once.
     On `IntegrationError as e`: log one WARNING
     (`"radarr movie-coverage: Bazarr movie lookup failed, plain .srt rows left unmarked: %s"`),
     set `via_bazarr_error = str(e)[:200]`, mark nothing.
  4. Index `records` by `radarrId` (rule 3). A `records` that is not a list is treated as
     empty; an element that is not a dict is skipped.
  5. For each candidate with a record: read the size of each name in `sidecar_no_lang` with
     one `await asyncio.to_thread(...)` per row, using
     `canonical_to_fs(item.canonical_path) / name` and `.stat().st_size`; `OSError` and
     `ValueError` leave that name out of `sizes`. Then apply 3.3 with
     `folder_name = item.canonical_path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]`
     and set `item.via_bazarr` / `item.sidecar_bazarr_lang`.
- The source entry becomes
  `{"ok": True, "movies_added": added, "via_bazarr": <rows marked in this call>}`, plus
  `"via_bazarr_error": <text>` only when the call failed. Multi-instance: this key is
  overwritten per Radarr instance today and still is; the page count does NOT come from it
  (3.5), so the overwrite cannot hide rows from the count.
- `via_bazarr_error` is a diagnostic for the API body and the log only; no page shows it. The
  WARNING is logged on every build while Bazarr fails (no rate limit; a Bazarr that is down
  already fails the wanted fetch on the same builds).
- The existing INFO line becomes
  `"radarr movie-coverage: added %d movie rows missing English coverage (%d marked via Bazarr)"`.

### 3.5 Routing helper and the `build_coverage` call site

New pure function, placed directly after `_route_wanted`:

```python
def _bazarr_client_for_radarr(
    bazarr_clients: dict[str, Any], bz_to_radarr: dict[str, str], valid_ids: set[str], inst_id: str
) -> Any | None:
    """#684: the first configured Bazarr client that fronts THIS Radarr instance,
    by the rule _route_wanted uses (an unbound or dangling Bazarr goes to instance "")."""
    for bz_id, client in bazarr_clients.items():
        target = bz_to_radarr.get(bz_id, "")
        if target not in valid_ids:
            target = ""
        if target == inst_id and client.is_configured():
            return client
    return None
```

Inside `for _radarr_inst in radarr_ids:`, directly before the `if radarr_client.is_configured():`
block that calls `_add_radarr_blind_movie_rows`:

```python
        _bz_for_movies = _bazarr_client_for_radarr(
            bundle._clients["bazarr"], bz_to_radarr, _radarr_id_set, _radarr_inst
        )
```

and pass `bazarr_movies=_bz_for_movies.movies_by_radarr_ids if _bz_for_movies is not None else None`
as the last argument of the call. Two Bazarr instances routed to one Radarr: the first in dict
order is asked (stated limit).

A Bazarr 5xx on this call counts against that client's shared circuit breaker like any other
Bazarr call. Accepted: it is the same Bazarr the wanted fetch already depends on.

### 3.6 `GET /api/coverage` (`routers/coverage.py`)

- New query parameter after `hide_pending_download`:
  `hide_via_bazarr: bool = Query(True, description="Hide movie rows whose plain .srt Bazarr records as English (same folder, same size). Default True. Set False to list them with the via Bazarr chip. `totals.via_bazarr` counts them either way.")`
- `_apply_filters_and_pack` gains keyword `hide_via_bazarr: bool = True`, and all THREE call
  sites in `get_coverage` pass `hide_via_bazarr=hide_via_bazarr`.
- At the top of `_apply_filters_and_pack`, before the filter block:
  `body["totals"] = dict(body.get("totals") or {})` (so no write below can reach a caller's
  dict; today the `verification` write does when no filter runs), then
  `via_total = sum(1 for it in body["items"] if it.get("via_bazarr") is True)`.
- `hide_via_bazarr` joins the `if hide_embedded_en or ...` condition. Inside the loop, directly
  AFTER the sticky `verification_state` check and BEFORE `hide_pending_download`:
  `if hide_via_bazarr and it.get("via_bazarr") is True: via_dropped += 1; continue`.
  `body["totals"]["suppressed_by_via_bazarr"] = via_dropped` joins the other `suppressed_by_*`.
- After `body.setdefault("totals", {})` (the line before the verification counts):
  `body["totals"]["via_bazarr"] = via_total`. It is set whether or not any filter ran.

### 3.7 `auto_queue._filter_reason`

First statement of the function:

```python
    # #684: Bazarr records the plain .srt beside this movie as English. Not a
    # rule toggle: nothing automatic may queue it. A manual transcribe still can.
    if getattr(item, "via_bazarr", False):
        return "Bazarr records the plain .srt beside it as English"
```

This covers the scheduler, the schedule preview and backfill, which all use `evaluate`.
Manual queueing of a shown row is deliberately still allowed. With default rules the row is
already skipped by its score (5000 down against `min_score` 200); the guard makes that hold
for any rule set.

## 4. Frontend

Files: `src/subarr/static/v1/home-hifi/coverage.jsx`, new pure module
`src/subarr/static/v1/home-hifi/coverage-via-bazarr.mjs`, the rebuilt bundles (run
`npm run build:frontend` and include every file it changes under `src/subarr/static/`; expect
`coverage.bundle.js` and its `.map`), new tests
`src/subarr/static/v1/home-hifi/__tests__/coverage-via-bazarr-684.test.js`.

### 4.1 `coverage-via-bazarr.mjs` (no React, no DOM except `localStorage` inside try/catch)

```js
export const SHOW_VIA_BAZARR_KEY = 'subarr.show_via_bazarr';
export function viaBazarrCount(data)        // data.totals.via_bazarr when Number.isInteger and >= 0, else 0
export function showViaBazarr()             // localStorage[SHOW_VIA_BAZARR_KEY] === '1'; false on any throw
export function setShowViaBazarr(on)        // '1' or removeItem; swallows a throw
export function viaBazarrSub(baseSub, count, shown)
                                            // count > 0 ? `${baseSub} · ${count} via Bazarr ${shown ? 'shown' : 'hidden'}` : baseSub
export function viaBazarrChipLabel(count, shown)
                                            // shown ? `via Bazarr: ${count} shown` : `via Bazarr: ${count} hidden`
export function reasonTip(row)              // see 4.4; undefined when there is no override
export const VIA_BAZARR_TIP =
  'Bazarr records the plain .srt beside this movie as English (same folder, same file size), so subarr takes its word and never queues the movie on its own. If that is wrong, rename the file with its real language code, or queue the row by hand.';
```

### 4.2 Fetch (`useLiveCoverage.fetchOnce`)

After the `only_wanted_langs` line: `if (showViaBazarr()) params.set('hide_via_bazarr', 'false');`

### 4.3 Reason and chip

- `deriveReason`: directly BEFORE the `sidecar_no_lang` line add
  `if (item.via_bazarr === true) return 'via-bazarr';`
- `REASON_STYLE['via-bazarr']` = the same colours as `'sidecar-no-lang'`, `label: 'via Bazarr'`.
- `REASON_TIPS['via-bazarr']` = `VIA_BAZARR_TIP`.
- `REASON_FILTERS`: `'via-bazarr'` directly after `'sidecar-no-lang'`.
- The reason column's `HeaderCell` tip (the string that starts `Why this row is in coverage:`)
  gains `via-bazarr (Bazarr records the plain .srt as English), ` directly after the
  `sidecar-no-lang (...)` item.
- `normalizeRow` gains `via_bazarr: item.via_bazarr === true` and
  `sidecar_bazarr_lang: item.sidecar_bazarr_lang || null`, directly after `image_skip`.

### 4.4 Tooltip for a row with Bazarr's other language

`reasonTip(row)`: when `row.reason === 'sidecar-no-lang'` and `row.sidecar_bazarr_lang` is an
object whose `name` or `code2` is a non-empty string, return
`` `A .srt file sits next to the video with no language code in its filename. Bazarr records it as ${name || code2}, not English, so the movie still needs an English subtitle.` ``
Otherwise `undefined`.

`ReasonChip` becomes `function ReasonChip({ r, tip: tipOverride })` with
`const tip = tipOverride || REASON_TIPS[r];` and the single call site becomes
`<ReasonChip r={r.reason} tip={reasonTip(r)} />`.

### 4.5 Toggle chip and tile

- New component `ViaBazarrChip({ count })` next to `WantedLangsChip`: holds
  `const [shown, setShown] = React.useState(false)` set from `showViaBazarr()` in an effect;
  renders nothing when `count === 0 && !shown`; otherwise a
  `<FilterChip active={shown}>{viaBazarrChipLabel(count, shown)}</FilterChip>` in a clickable
  span with `title={VIA_BAZARR_TIP}`. Click: `setShowViaBazarr(!shown)`, `setShown(!shown)`,
  `window.dispatchEvent(new CustomEvent('coverage-prefs-changed'))`.
- `FilterBar` gains a prop `viaBazarr` and renders `<ViaBazarrChip count={viaBazarr} />`
  directly after `<WantedLangsChip />`. `CoveragePage` passes `viaBazarr={viaBazarrCount(data)}`.
- `CoverageStatusRow`: the open-gaps tile's `sub` expression is wrapped, unchanged inside, as
  `viaBazarrSub(<existing expression>, viaBazarrCount(data), showViaBazarr())`.

Stated behaviour: with the chip on, marked rows are verified rows in the table, so the
open-gaps number includes them and the tile says `N via Bazarr shown`. Their score is 5000
down, so they never count as "worth queueing".

## 5. Tests and edge cases (each a test)

### 5.1 Client (`tests/test_bazarr_movies_by_id_684.py`, an `httpx.MockTransport` that records requests)

Empty list makes no request; non-int ids (`None`, `"7"`, `True`, `0.5`) are dropped; duplicates
removed in first-seen order; 250 ids make 3 requests of 100, 100, 50, each query string carrying
the literal key `radarrid[]` once per id (assert on the parsed query of the recorded request);
a body with no `data`; `data` that is a dict; a body that is a list; a 500 raises
`IntegrationError`; the same id returned in two chunks appears twice in the result (the caller
takes the first).

### 5.2 Helper and pass (`tests/test_plain_srt_via_bazarr_684.py`)

Rows are built the way `tests/test_radarr_plain_sidecar_671.py` builds them (its `subarr_env`
and `media_root` fixtures and its helper for a verified movie): a real plain `.srt` on disk so
the size check runs for real. Import `subarr` modules INSIDE each test body, as that file does
(`subarr_env` reloads them). The Bazarr lookup is a fake async function that records its calls.

| # | State | Result |
|---|---|---|
| E1 | verified row, entry `en`, same folder, size equal, nothing missing | marked |
| E2 | entry `he`, name `Hebrew` | not marked, `sidecar_bazarr_lang` = `{"code2": "he", "name": "Hebrew"}` |
| E3 | entry `EN` (upper case) and `" en "` | marked |
| E4 | `forced` each of `True`, `"True"`, `1`, `"yes"` | not marked, lang `None` |
| E4b | `forced` each of `False`, `None`, `"False"`, `"false"`, key absent | marked |
| E5 | `hi: true` | marked |
| E6 | `missing_subtitles` has `en` | not marked, lang `None` |
| E7 | `missing_subtitles` has only `fr` | marked |
| E7b | `missing_subtitles` is `None` or a string | not marked |
| E8 | movie unknown to Bazarr | not marked |
| E9 | Bazarr has only `<stem>.en.srt` | not marked |
| E10 | disk name `<stem>.srt`, Bazarr path ends `<STEM>.srt`; and disk name `<stem>.SRT`, Bazarr path ends `<stem>.srt` | not marked (both) |
| E11 | Windows-style Bazarr path `D:\Movies\<folder>\<stem>.srt` | marked |
| E11b | same name under another folder (`.../<folder>/Subs/<stem>.srt`, `.../Other/<stem>.srt`) | not marked |
| E11c | path with one segment (`<stem>.srt`) | not marked |
| E12 | only an embedded `en` entry (`path: null`) | not marked |
| E13 | `code2` missing, `None`, a number, `""` | not marked, lang `None` |
| E14 | `subtitles` not a list; record not a dict; entry not a dict; `path` a number | not marked, no exception |
| E15 | two entries for the file, `he` then `en` | marked, lang `None` |
| E15b | two entries for the file, `he` then `fr` | not marked, lang is `he` |
| E16 | `file_size` differs by one byte | not marked, lang `None` |
| E16b | `file_size` is `None`, a string, `True` | not marked |
| E16c | the file cannot be stat-ed (the fake lookup deletes it before returning) | not marked, no exception |
| E16d | `forced: true` and `hi: true` together | not marked |
| E16e | `canonical_path` with a trailing slash, and with an `@slug/` head (helper-level: `folder_name` is the last segment) | marked |
| E17 | Bazarr call raises `IntegrationError` (what a 404 or 5xx becomes) | nothing marked, `via_bazarr_error` set, exactly one WARNING (`caplog` on `subarr.coverage_engine`) |
| E17b | lookup returns a non-list, and a list holding a non-dict | nothing marked, no exception |
| E18 | `bazarr_movies=None` | nothing marked, no call |
| E19 | no row has a plain `.srt` | Bazarr not called |
| E20 | UNPROBED row with a plain `.srt`, Bazarr entry `en` | not marked, its id is NOT sent |
| E21 | row with a plain `.srt` but `bazarr_radarr_id` `None` | not marked, not sent |
| E22 | two candidates, one marked, one not | ids sent sorted and distinct, `via_bazarr` 1, `movies_added` 2 |
| E23 | Bazarr returns two records with the same `radarrId`, first vouches, second does not | marked |
| E24 | record `radarrId` is the string `"7"` or `True` | not marked |
| E25 | 150 candidate rows through a fake lookup | lookup called once with 150 ids |
| E26 | `to_dict` / `from_dict` round trip of both new fields | equal |
| E27 | `from_dict` of a row without the two keys (older snapshot) | `via_bazarr` False, lang `None` |
| E28 | a marked row's `score` and score reasons | equal to the same row unmarked |

Routing (same file), `_bazarr_client_for_radarr` with stub clients exposing `is_configured()`:
bound to this instance; bound to another instance; bound by no library serves `""`; bound to an
id not in `valid_ids` serves `""`; the matching client is not configured (next match is used,
else `None`); two matches (first in dict order); empty dict. And one assertion that
`inspect.getsource(coverage_engine.build_coverage)` contains `_bazarr_client_for_radarr(` and
`bazarr_movies=`.

Read-time filter: default hides the marked row and reports `totals.via_bazarr` 1 and
`totals.suppressed_by_via_bazarr` 1; `hide_via_bazarr=False` returns it with `totals.via_bazarr`
1 and `suppressed_by_via_bazarr` 0; `totals.via_bazarr` is present (0) when no row is marked and
when every `hide_*` flag is False; calling `_apply_filters_and_pack` directly, with and without
filters, leaves the caller's `totals` dict object unchanged.

Auto-queue (hand-built `CoverageItem` with `score=500`, since a real plain-`.srt` row scores
about 5000 down): a verified marked row whose every other rule passes is skipped with the reason of
3.7; with `skip_stale_disk` False it is still skipped; the same row unmarked is queued;
`eligible_backfill_items` leaves it out.

The existing `tests/test_radarr_plain_sidecar_671.py` must pass unchanged.

### 5.3 Frontend (`coverage-via-bazarr-684.test.js`)

`viaBazarrCount`: 3, 0, missing `totals`, `null` data, negative, `"3"`, `2.5`.
`viaBazarrSub`: count 0 returns the base unchanged; count 2 hidden; count 2 shown.
`viaBazarrChipLabel`: hidden and shown.
`showViaBazarr` / `setShowViaBazarr`: on, off, and a `localStorage` that throws (vitest runs in
node here: use `vi.stubGlobal('localStorage', ...)` and `vi.unstubAllGlobals()` after each test).
`reasonTip`: name present; only `code2`; lang `null`; another reason with a lang; empty strings.
`normalizeRow` (imported from `coverage.jsx`, as existing tests do): an item with
`via_bazarr: true` and a plain sidecar has `reason === 'via-bazarr'` and `via_bazarr === true`;
an unmonitored one has `reason === 'unmonitored'`; `via_bazarr: "true"` is not marked;
`sidecar_bazarr_lang` is carried.
Source-text assertions on `coverage.jsx` (the components are not exported): it contains
`params.set('hide_via_bazarr', 'false')`, `<ViaBazarrChip count={viaBazarr} />`,
`viaBazarrSub(`, and `tip={reasonTip(r)}`.

## 6. Checks the builder runs

- `python -m pytest tests/test_bazarr_movies_by_id_684.py tests/test_plain_srt_via_bazarr_684.py tests/test_radarr_plain_sidecar_671.py -q`
- `npx vitest run src/subarr/static/v1/home-hifi/__tests__/coverage-via-bazarr-684.test.js`
- `ruff check src/ tests/` and `ruff format --check src/ tests/` (CI pins ruff 0.15.15).

## 7. Not in this change

- Series and episodes (not measured).
- Renaming the file or asking Bazarr to rescan.
- Languages other than English for Radarr-pass rows (they hard-code `en` today).
- A rule toggle for the auto-queue guard, and a CSV column.
- README and changelog text (main session adds them at review).

## 8. Review notes (2026-12-09, after the build and a cold review)

- Rule 5 strips as well as lower-cases `code2` in `missing_subtitles`, the same as rule 4. A padded
  `" en "` there blocks the mark.
- `setShowViaBazarr` keeps the choice in a module variable when `localStorage` refuses the write, and
  `showViaBazarr` reads that first, so the chip, the tile and the request agree for the life of the page.
  The chip sets its state from `showViaBazarr()` after the write.
- The source-text assertion in 5.2 (`test_build_coverage_wires_the_lookup`) could not fail when the
  wiring was removed. Two test files were added that can:
  `tests/test_via_bazarr_endpoint_684.py` (the three call sites of `_apply_filters_and_pack`, and a
  fresh build through the real `BazarrClient` on a mock transport with real files) and
  `__tests__/coverage-render-684.test.jsx` (the real `CoveragePage` in jsdom).
- Guard tests were added for a `bool` `file_size`, a `bool` record id against movie id 1, a non-int row
  id, upper-case and padded `missing_subtitles` codes, and the 200 character cut of the error text.
- Known and left as is: `totals.via_bazarr` counts every marked row in the snapshot. When another
  filter also drops a marked row (`only_wanted_langs`, `hide_pending_download`), the toggle reveals
  fewer rows than the chip counts.
