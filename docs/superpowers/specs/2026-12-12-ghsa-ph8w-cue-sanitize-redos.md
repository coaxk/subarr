# Spec: linear-time cue sanitising, and the existing-subtitle audit off the event loop (GHSA-ph8w-3jp4-fv54)

Date 2026-12-12 (local, Australia/Sydney). Base: `main` at `fbb98f6`. Repo: the advisory's
temporary PRIVATE fork. Nothing about this work goes into a public issue, PR or commit message
until the advisory is published.

## 1. What was measured (2.7.31 source)

`sanitize_cue_text()` (`src/subarr/subtitle_sanitize.py`), time per call:

| Input | 64 KB | 128 KB |
|---|---|---|
| `"<script>"` repeated, never closed | 2.2 s | 9.0 s |
| `"<"` repeated, no `>` | 3.2 s | 9.7 s |
| `"{"` repeated, no `}` | 2.5 s | 11.1 s |
| `"<script"` repeated, no `>` | 0.7 s | 3.0 s |
| one `<script>` then plain text | 0.002 s | 0.003 s |

Cause: `_ACTIVE_ELEMENT` (`.*?` to a close tag that never comes), `_TAGS` (`<[^>]*>`) and
`_ASS_OVERRIDE` (`\{[^}]*\}`) each rescan to the end of the input from every opening
delimiter, so the cost grows with the square of the length.

The only caller is `cue_preview()` (`src/subarr/existing_audit.py`), which sanitises the whole
cue and only then cuts it to 160 characters. `run_existing_audit()` calls `read_text`,
`evaluate` and `make_preview` synchronously inside a coroutine, and
`ExistingAuditService._run()` calls `discover_external_srts()` (a recursive walk of every
library root) synchronously too, so all of it blocks the asyncio event loop and every HTTP
request, the health endpoint included.

Measured NOT affected (256 KB hostile inputs, all under 0.12 s): `parse_srt`,
`evaluate_subtitle`. Do not change them.

## 2. Changes

### 2.1 `src/subarr/subtitle_sanitize.py`

Keep the public signature `sanitize_cue_text(raw: str | None) -> str` and the order of steps.

- `_TAGS` becomes `<[^<>]*>` and `_ASS_OVERRIDE` becomes `\{[^{}]*\}`. A scan now stops at the
  next opening delimiter, so each character is scanned a bounded number of times. Leftover
  delimiters are already removed by `_STRAY_ANGLES`; add `{` and `}` to that class
  (`[<>{}]`), so no brace survives either.
- Replace the `_ACTIVE_ELEMENT.sub(...)` step with a function `_drop_active_elements(text)`
  that runs in linear time:
  - find the next opening tag with `re.compile(r"<(script|style)\b[^<>]*>", re.IGNORECASE)`,
    searching from the current position;
  - search for its matching close tag, `</script\s*>` or `</style\s*>` (case-insensitive,
    the SAME element name as the opening tag), starting after the opening tag;
  - if found, replace the opening tag through the close tag with one space and continue
    after the close tag;
  - if NOT found, replace everything from the opening tag to the end of the text with one
    space and stop.
  An unclosed `<script>` or `<style>` therefore drops the rest of the cue. Before this change
  the body of an unclosed element was kept as display text. That is the one deliberate
  behaviour change: the body of an active element is never display text.
- Update the module docstring to state that every step runs in linear time in the input
  length and why (one sentence, citing GHSA-ph8w-3jp4-fv54).

### 2.2 `src/subarr/existing_audit.py`

- New module constant `PREVIEW_INPUT_CAP = 4096`. In `cue_preview()`, sanitise
  `cue.text[:PREVIEW_INPUT_CAP]` instead of `cue.text`. Truncation, ellipsis, the `limit`
  argument and the skip-to-the-next-non-empty-cue behaviour are unchanged. A cue whose first
  4096 characters sanitise to empty is skipped like any other empty cue.
- In `run_existing_audit()`, run the synchronous per-file work in a worker thread with
  `asyncio.to_thread`: `text = await asyncio.to_thread(read_text, srt_path)`, then
  `evaluate` and `make_preview` together in ONE `asyncio.to_thread` call of a small local
  function that returns `(evaluation, preview)`. `probe_duration` stays awaited on the loop
  (it is async). `record`, `on_progress`, the skip check and the summary counting stay on
  the loop, in the same order as today. An exception raised in the thread is caught by the
  existing `except Exception` and counted as an error, exactly as today.

### 2.3 `src/subarr/existing_audit_service.py`

In `_run()`, call `discover_external_srts(roots)` through `asyncio.to_thread`. Nothing else
changes.

## 3. Tests

New file `tests/test_cue_sanitize_redos.py`. Do not change any existing test; every existing
test in `tests/test_subtitle_sanitize.py`, `tests/test_existing_audit.py` and
`tests/test_existing_audit_service.py` must still pass unchanged.

Time limits: assert each hostile call takes under 0.5 s, measured with `time.perf_counter()`
around the single call (the base code takes 3-11 s, so the margin is wide on a slow CI host).

Sanitiser (`sanitize_cue_text`), one test per case:

1. 128 KB of `"<script>"` repeated: under 0.5 s; output contains no `<`, `>`, `{`, `}`.
2. 128 KB of `"<style>"` repeated: as 1.
3. 128 KB of `"<"`: as 1.
4. 128 KB of `"{"`: as 1.
5. 128 KB of `"<script"` repeated (no `>`): as 1.
6. 128 KB of `"<script><style>"` repeated: as 1.
7. 128 KB of `"<a"` repeated: as 1.
8. 128 KB of `"</script>"` repeated: as 1.
9. Unclosed element drops the rest: `"Hello <script>alert(1)"` gives `"Hello"`;
   `"Hi <style>body{}"` gives `"Hi"`.
10. Closed then unclosed: `"<script>a</script>b<script>c"` gives `"b"`.
11. Case and whitespace in the close tag: `"<SCRIPT type=x>bad</ScRiPt >ok"` gives `"ok"`.
12. Mismatched close does not close: `"<script>x</style>y"` gives `""`.
13. `\b` kept: `"<scripts>hi"` gives `"hi"` (not an active element).
14. Nested angles: `"<a<b>c>"` contains `"c"` and no `<` or `>`.
15. Nested braces: `"{a{b}c}"` contains `"c"` and no `{` or `}`.
16. Plain 128 KB of `"a"`: returns the same 131072 characters.

Preview (`cue_preview`):

17. One cue of 1 MB of `"<"`: under 0.5 s, returns `None` or a string of at most 160 characters.
18. Boundary at equality: a cue of exactly `PREVIEW_INPUT_CAP` characters of `"a"` and limit
    `PREVIEW_INPUT_CAP + 10` returns all 4096 characters; with `PREVIEW_INPUT_CAP + 1`
    characters it returns 4096.
19. A first cue that is 4096 characters of `"<b>"`-style markup followed by text past the cap
    is skipped, and the preview comes from the second cue.

Runner (`run_existing_audit`, with fakes like those in `tests/test_existing_audit.py`, copied,
not imported):

20. The loop stays responsive: `evaluate` does `time.sleep(0.3)` for one file. A concurrent
    coroutine that records `time.perf_counter()` every 0.01 s while the audit runs sees no gap
    over 0.15 s. Same with the sleep in `read_text` instead, and in `make_preview` instead
    (three tests).
21. An exception in each of `read_text`, `evaluate` and `make_preview` (one test each) counts
    one error, records nothing for that file, and the next file is still scored and recorded.
22. With `make_preview=None`, `record` receives `preview=None`.

Service (`ExistingAuditService`):

23. With `discover_external_srts` monkeypatched in `subarr.existing_audit_service` to
    `time.sleep(0.3)` and return `[]`, the loop-gap check of case 20 sees no gap over 0.15 s
    during `start()` and the run finishing.

## 4. Not in scope

The SRT parser, scoring, any other sanitiser caller (there is none today), the file-size of
`.srt` reads, the frontend, version bumps, the changelog (main adds it at release).
