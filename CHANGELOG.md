# Changelog

All notable changes to subarr are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/). Versions follow
[Semantic Versioning](https://semver.org/) — major bumps signal
breaking config changes.

## [Unreleased]

### Changed
- **The image installs its Python packages from a hashed lock.** An OS-security rebuild now changes OS packages only. The 2.7.34 rebuild also moved 13 Python packages, including starlette, fastapi and uvicorn, because nothing held them.

### Fixed
- **subarr no longer polls subgen's queue every 5 seconds while it has nothing to feed (#698).** The queue feeder checks its own list first and asks subgen only when a job is pending, submitted or still being handed over. On an idle pair this removes about 700 of the 930 `GET /queue` lines an hour from subgen's log. New jobs start as quickly as before.

## [2.7.34] - 2026-12-24

**The image picks up the Debian security update for shadow.**

### Security
- **OS packages refreshed (#713).** The 2.7.33 image ships `passwd` and `login.defs` at `1:4.17.4-2+deb13u1`. Debian has since published `1:4.17.5-0+deb13u1` in its security pocket. This release rebuilds the 2.7.33 code against current packages, with no code change. Measured against the published artifact rather than a fresh build: `apt-get -s upgrade` inside `ghcr.io/coaxk/subarr:2.7.33` on 2026-12-24.

## [2.7.33] - 2026-12-13

**The Queue page says why a job is waiting on subgen, and a file with no audio is no longer reported as removed.**

### Added
- **The Queue page says when subgen is loading, downloading or failed to load its model (#692).** subgen 2026.12.4 answers at once while its model loads, and a job sent then waits, minutes on a first-run download, with no reason shown. subarr now reads `model_load` from subgen's `/queue`: a banner says the model is loading or downloading, each waiting row says what it waits for, and a failed load shows subgen's error as a subgen problem with a link to Settings. An older subgen without the key looks as before.
- The guided subgen setup offers the Whisper models the connected subgen says it can switch to (needs subarr-subgen with patch 0072: `turbo`, `distil-large-v3.5` and the other faster-whisper names), and keeps the built-in five for older subgens (#691).

### Fixed
- **A file with no audio track is no longer reported as removed (#690).** subgen answers `POST /batch` with a 404 both for a missing file and for a file it found but could not transcribe because it has no audio. subarr now reads the reply: when subgen found the file (`files_found` 1 or more) and walked none of it, the Queue page shows **no audio** with the reason, and the pending job is resolved at once. A 404 without `files_found`, from an older subgen, keeps the old label. Any other unexpected status now shows the reason subgen sends under `error` (for example `subgen answered 400: audio_language_override names no language`) instead of a bare status code.

## [2.7.32] - 2026-12-12

**A crafted subtitle can no longer stall subarr while the existing-subtitle audit runs (GHSA-ph8w-3jp4-fv54).**

### Security
- **Cue sanitising took time that grew with the square of the cue length, and the existing-subtitle audit ran it on the event loop (GHSA-ph8w-3jp4-fv54, CWE-1333).** A subtitle file whose cue repeated an opening `<script>` or `<style>`, a bare `<` or a bare `{` with no closer made each of three patterns rescan to the end of the cue from every delimiter; a 128 KB cue took 9 to 11 seconds, and while the audit sanitised it the whole server stopped answering. The impact is availability only, and it needs a crafted file inside a library root plus an audit started by the operator. Affects 2.0.0 to 2.7.31. The three patterns now stop at the next opening delimiter, so they run in linear time, an unclosed script or style element drops the rest of the cue, the audit preview sanitises at most 4096 characters, and the audit reads, scores and walks the library in a worker thread. Thanks to researchers at Beijing University of Posts and Telecommunications (BUPT) for the report.

### Changed
- **A movie whose plain `Movie.srt` Bazarr records as English is no longer listed as a gap (#684).** subarr takes a sidecar's language from its filename, so a `.srt` with no language code read `srt no-lang` even when Bazarr had already read the file and indexed it as English. For movies subarr has probed, it now asks Bazarr about those files. When Bazarr lists that exact file (same folder, same byte size) as non-forced English and is not asking for English, the row is marked `via Bazarr`, hidden by default, and never queued automatically. A `via Bazarr` chip in the Coverage filter bar shows or hides those rows, and the open-gaps tile says how many there are. A plain `.srt` Bazarr records in another language stays a gap, and its tooltip names that language. `GET /api/coverage` gains `hide_via_bazarr` (default true) and `totals.via_bazarr`.

### Fixed
- **subarr no longer assumes the connected subgen runs stable-ts (#695).** subarr-subgen images from `2026.12.4` run faster-whisper alone. subarr reads which engine subgen has from its `/status` version string, the Tuning Lab lists the Stable-TS controls only when subgen has them or subarr cannot tell, and the compose templates no longer set `CUSTOM_REGROUP`.

## [2.7.31] - 2026-12-07

**The image picks up Debian security updates for OpenSSL, ffmpeg and shadow.**

### Security
- **OS packages refreshed (#688).** The 2.7.30 image ships `openssl`, `libssl3t64` and `openssl-provider-legacy` at `3.5.9-1~deb13u1`, `ffmpeg` and its libraries (`libavcodec61`, `libavformat61`, `libavfilter10`, `libavutil59`, `libavdevice61`, `libswscale8`, `libswresample5`, `libpostproc58`) at `7:7.1.5-0+deb13u1`, and `passwd` and `login.defs` at `1:4.17.4-2`. Debian has since published `3.5.10-1~deb13u1`, `7:7.1.6-0+deb13u1` and `1:4.17.4-2+deb13u1` in its security pocket. This release rebuilds against current packages, with no code change. Measured against the published artifact rather than a fresh build: `apt-get -s upgrade` inside `ghcr.io/coaxk/subarr:2.7.30` on 2026-12-07.

## [2.7.30] - 2026-11-25

**Library backfill jobs carry their Sonarr and Radarr ids again, and movies with a plain `.srt` say so.**

### Security
- **OS packages refreshed.** The 2.7.29 image ships `libzstd1 1.5.7+dfsg-1`, and Debian has since published `1.5.7+dfsg-1+deb13u1` in its security pocket. This release rebuilds against current packages. Measured against the published artifact rather than a fresh build: `apt-get -s upgrade` inside `ghcr.io/coaxk/subarr:2.7.29` on 2026-11-25.

### Fixed
- **Library backfill queued its jobs without Sonarr or Radarr ids, so a subtitle it produced never reached Bazarr (#685).** Backfill and the Rules page preview rebuild coverage rows from the cached snapshot, and that rebuild silently dropped each row's ids and wanted languages. Without the ids, completion could neither upload the subtitle to Bazarr nor ask Bazarr to rescan. Rows now rebuild in full, and backfill jobs carry the series, episode and Radarr ids, as scheduled jobs always have. The preview's decisions show the episode id again.
- **A movie with a plain `Movie.srt` beside it read "no track" on the Coverage page (#671).** subarr takes a sidecar's language from its filename, so a `.srt` with no language code is not counted as English and the movie stays in Gaps. Such a row now reads **srt no-lang**, its tooltip explains that renaming the file to `<name>.en.srt` clears it, and it sorts low, so auto-queue does not send a movie that probably has an English subtitle to Whisper. This applies to movies subarr finds through Radarr, the ones not on Bazarr's wanted list. Thanks to @IdahoRC for the report.
- **The coverage API showed Bazarr asking for English on rows Bazarr never listed (#683).** Rows subarr adds itself from Radarr and Sonarr carried subarr's own English assumption under `bazarr.missing_subtitles`. That field now holds only Bazarr's list, and every row has a new top-level `wanted_langs`: the languages subarr treats the row as needing. The Gaps WANTED column and the `only_wanted_langs` filter read `wanted_langs`, so what the page shows does not change.
- **After a coverage walk, subarr asked Bazarr to rescan its disk for rows Bazarr cannot clear (#680).** The automatic rescan now counts only stale rows that Bazarr lists as wanted. Rows subarr built itself are reported as `not_bazarr_wanted` in the walk result.

## [2.7.29] - 2026-11-24

**Movies with a subtitle already on disk now leave Bazarr's wanted list, and the image picks up Debian security updates.**

### Security
- **OS packages refreshed.** The 2.7.28 image ships `libkrb5-3`, `libk5crypto3`, `libgssapi-krb5-2` and `libkrb5support0` at `1.21.3-5+deb13u1`, and Debian has since published `1.21.3-5+deb13u2` in its security pocket. This release rebuilds against current packages, which also brings in the Debian 13.8 point release (`libc6 2.41-12+deb13u5`, `openssl` and `libssl3t64 3.5.9-1~deb13u1`, `libfreetype6 2.13.3+dfsg-1+deb13u2`). Measured against the published artifact rather than a fresh build: `apt-get -s upgrade` inside `ghcr.io/coaxk/subarr:2.7.28` on 2026-11-24.

### Fixed
- **Movies never got re-indexed in Bazarr, so a movie whose subtitle was already on disk stayed on Bazarr's wanted list (#671).** When subarr finds a subtitle on disk that Bazarr has not noticed, it asks Bazarr to rescan. It always picked Bazarr's series scan, even for movies, so Bazarr's movie index was never triggered. subarr now asks for the scan that matches each row: series for episodes, movies for movies, or both when both are stale. The **Sync disk** API takes an optional `media_type` (`episode` or `movie`; leave it out for both) and its reply lists every task it started in `task_ids`, beside the existing `task_id`.
- **Movies on Bazarr's wanted list read "no track" on the Coverage page (#671).** The page recognised a Bazarr wanted-list row by its episode id, which a movie never has, so every wanted movie was shown with the wrong reason. Coverage rows now carry a `bazarr_wanted` flag and the page reads that. Thanks to @IdahoRC for the report and the logs that pinned both bugs down.
- **The Queue page filed subgen skips under Issues as "reason not in /batch response" (#669).** With subgen v4.40 or later, subgen names the rule that skipped each file, and the Queue page now shows it. Skips that mean a subtitle already exists (embedded, sidecar, a named or earlier subgen output) are filed as the harmless "sub already exists"; the others name their rule and stay in Issues. With an older subgen, a file in translate mode whose probe shows an embedded English text track is explained as that.

### Added
- **The Health page shows when the queue feed or the coverage walk is paused (#666).** A paused task gets a chip, **feed paused** or **coverage walk off**, linking to the page where you turn it back on. Pausing does not change the task's health. **Run now** is disabled on a paused queue feed, because a run does nothing until you resume it. `GET /api/health/tasks` gives each task a `paused` field (`null`, or `{label, href}`).

## [2.7.28] - 2026-11-12

**The orphan cleanup no longer stalls on probe-cache rows, and path matching no longer picks the wrong library.**

### Fixed
- **The orphan cleanup on the Review page still refused when most stale rows were probe-cache entries (#638).** The safety check that stops a dropped mount from wiping your data counted every stale row the same way, so thousands of missing probe-cache rows (cheap, and rebuilt on the next scan) held back the whole cleanup, verifications included. The two kinds of row are now judged separately. Audio-language verifications, which are work you did by hand, keep the existing "more than half missing" check, measured against other verifications only. Probe-cache rows are cleaned up one top-level folder at a time: a folder's stale rows go once at least 3 files in that folder can still be read, or when the folder itself is gone from a library where at least 3 files can be read. Anything else is held, so a dropped mount still removes nothing. The cleanup's API reply now counts the held rows and names up to 5 of the places, and that explanation is what Review shows when nothing could be removed. A path subarr cannot check is never counted as missing. Thanks to @ErroneousBosch for the follow-up data that showed where the old check went wrong.
- **With `PLEX_PATH_PREFIX` or `JELLYFIN_PATH_PREFIX` unset, subarr could pick the wrong library when guessing how its paths map to the media server's (#662).** The guess took the first media-server folder whose name matched the first folder under subarr's library root, so its answer depended on library order. With `/Media` as the root, `/Media/Anime/Movies` listed before `/Media/Movies` produced the prefix `/Media/Anime`. subarr now checks every library: when they all agree it uses that prefix, when any of them needs no prefix it uses none, and when they disagree it uses no prefix and logs one warning naming the candidates and asking you to set `PLEX_PATH_PREFIX` or `JELLYFIN_PATH_PREFIX`. Installs that already set the prefix see no change. Reported on #638 by @ErroneousBosch.

## [2.7.27] - 2026-11-11

**A rebuild that picks up Debian security updates, and the Library Probe page no longer stalls the app on a large library.**

### Security
- **OS packages refreshed (#655).** The 2.7.26 image ships `zlib1g 1:1.3.dfsg+really1.3.1-1+b1`, `apt 3.0.3` and `libapt-pkg7.0 3.0.3`, and Debian has since published `1:1.3.dfsg+really1.3.1-1+deb13u1` and `3.0.4` in its security pocket. This release rebuilds against current packages. Measured against the published artifact rather than a fresh build: `apt-get -s upgrade` inside `ghcr.io/coaxk/subarr:2.7.26` found exactly those three security-pocket packages pending on 2026-11-11.

### Fixed
- **Opening the Library Probe page froze the app for a moment on a large library (#626).** Building the page's list read every probed file on the same thread that answers every other request, so on a 40,000-file library each visit held the whole app for 1 to 1.5 seconds and logged a slow-event-loop warning. That work now runs in the background and the app stays responsive while it does; at 40,000 files the warning no longer appears. A typical library of a few thousand files saw about a tenth of a second and will not notice a difference. Nothing to configure.

## [2.7.26] - 2026-11-01

**Use any OpenAI-compatible server for the AI features, not just Ollama.**

### Added
- **Use any OpenAI-compatible server for the AI features, not just Ollama (#616).** Settings → Integrations now offers **Provider: Ollama | OpenAI-compatible**. The OpenAI-compatible option takes a base URL (including `/v1`), an optional API key, a text model and a vision setting, and drives all three AI features: the title-language guess, Arena explanations and the vision check. One provider is active at a time. The same code path serves local servers (Ollama's own `/v1`, Unsloth Studio, llama.cpp `llama-server`, LM Studio, vLLM) and hosted APIs (OpenAI, OpenRouter), with nothing to configure per model: subarr works out what each server accepts (JSON mode or schema, how to switch reasoning off) and remembers it. A model that reasons by default never comes back as a silent empty answer; subarr retries once with room to finish, then reports the problem instead of an empty result. **Test connection** checks six things one by one (the server answers, the key is accepted, the model is listed, JSON comes back, reasoning is off, vision works) and says which one failed. The API key is a secret: masked when shown, never logged, never sent in telemetry, and never overwritten by its own mask when you save. Telemetry reports only which kind of provider is in use. Tested live against Ollama's `/v1` (`gemma4:12b-it-qat`) and OpenRouter (`google/gemini-2.5-flash`, a reasoning model, and `openai/gpt-4o-mini`); OpenAI direct, Unsloth Studio and `llama-server` are implemented from their documentation and source and have not been tested live yet. Pulling and unloading models stay Ollama-only, because the OpenAI API has no equivalent. Thanks to @ErroneousBosch for asking for Unsloth Studio support.

### Changed
- **The title-language guess now names the library and the path inside it (#616).** The prompt used to send the title and the full folder path; it now sends the library name and the path relative to that library's root, for both providers. On a 60-title sample scored against Sonarr and Radarr's original language, the old and new prompts scored the same on `gemma4:12b-it-qat` (33 of 60 each, 27 of 30 English and 6 of 30 non-English), so this does not change accuracy on that model.

### Fixed
- **Test connection failed with an error on an integration set up through environment variables (#649).** Settings leaves out fields that come from the environment, so on a card where every field was set that way (or where the URL was, and you typed only the key) **Test connection** sent an incomplete request and got a validation error back instead of a result. It now tests what is actually configured: any field you did not type is taken from the current settings, and anything you did type still wins, so testing a change before saving works as before. With no URL configured at all it now says so. This also fixes Jellyfin, whose stored API key was never used by the test, so a Jellyfin key set in the environment or shown masked always tested as empty.
- **The AI integration was labelled "Ollama" even when an OpenAI-compatible server was in use (#616).** Settings and the Home integration tiles now say **OpenAI-compatible** when that provider is active. Ollama installs see no change.
- **A model that answered the language question with a bare word such as "No" was stored as a language (#616).** "no" is also the code for Norwegian, and the same goes for a handful of other short English words (am, as, be, ha, haw, he, hi, id, is, it, my, no, so, yo). A bare reply that is one of those words is now treated as no answer and the title is asked again; a proper structured reply naming one of those languages is still accepted. Titles already stored this way are re-asked automatically on the next start.
- **The Review page re-read the whole library every five minutes when nothing could be relinked (#641).** The relink check above walks every library to look for moved files. On an install whose missing files are ordinary upgrades and renames, which can never be relinked, it repeated that walk on every Review visit, five minutes apart: about 30 seconds of reading from the share for 6,000 files, to find nothing each time. A "nothing to relink" answer is now remembered until subarr's own records or your libraries change: a file goes missing or is cleaned up, a verification or probe result is added or removed, or a library is added or moved. Changes on the share itself, such as files copied to a new location, are picked up when the answer is rechecked after six hours, so a relink they make possible can take up to that long to be offered. A walk where any library could not be read is never remembered, and **Relink all** always checks afresh. Nothing to configure.
- **The orphan cleanup refused forever after a mount or library move (#638).** If most of your saved paths pointed at a layout that no longer existed (the rows were recorded while a mount was misconfigured, say), the cleanup on the Review page saw "more than half the files are missing" and held back every time, and re-walking the library could never clear it. Those rows were not garbage: each audio-language verification is work you did by hand, and the files were usually still there under a new path. Review now looks for them. When a group of stale paths lines up with files that exist today under one consistent rewrite (for example `Old/Anime/...` is now `Anime/...`), it shows a card with the old and new path, how many files matched by path and size and how many by path only, and a sample you can expand to the full list. **Relink all** moves those verifications and probe rows onto the files at their new paths, keeping the language, source, confidence and date, and noting where each came from. A rule is offered only when at least three verified files agree. A file that already has a verification at its new path is left alone and that one wins. Rows whose old path had a recorded size are matched only when the size is identical, and a rule with any size mismatch does not move its unchecked rows. Nothing changes until you click, and the existing safety check is untouched: a dropped mount still matches nothing and still holds the cleanup back. Whatever cannot be found goes through the normal cleanup afterwards. A movie library rooted at its movies folder (so every movie sits one folder deep, as in `Appleseed (1988)/Appleseed (1988) Bluray-1080p.mkv`) is now matched too, as long as the file size is identical. The relink check also reports why the remaining stale rows were not offered (no file with that name, size changed, more than one candidate, and so on), so a report can say what is going on without anyone opening the database. Thanks to @ErroneousBosch for the report and for laying out exactly what their data looked like.
- **Tuning Lab's "Pick a media file" dialog only listed the default library (#635).** With more than one library configured, Browse… on a sweep always opened the default library's tree, and the root breadcrumb always returned there. The dialog now offers the same library switcher as Library → Browse, and a chosen file keeps the `@library/...` path the sweep already accepts. A single-library install looks the same as before.

## [2.7.25] - 2026-10-29

**A rebuild that picks up a Debian security update. No code change.**

Nothing in subarr itself changed between 2.7.24 and this release: same code, same database schema, same configuration. Only the operating-system packages inside the published image moved, so there is nothing to migrate and nothing to reconfigure.

### Security
- **OS packages refreshed.** The 2.7.24 image ships `libbrotli1 1.1.0-2+b7`, and Debian has since published `1.1.0-2+deb13u1` in its security pocket. This release rebuilds against current packages. Measured against the published artifact rather than a fresh build: the promote-to-stable gate ran `apt list --upgradable` inside `ghcr.io/coaxk/subarr:2.7.24` and found exactly that one security-pocket package pending.

## [2.7.24] - 2026-10-22

**Bazarr now hears about subtitles from Requeue, Regenerate and Scan, and large libraries no longer stall the app.**

### Fixed
- **The Dashboard stalled the whole app on large libraries (#621).** To show one count and the most recently probed file, the "discovered" tile loaded every row of the probe cache into memory on each 30-second refresh. At about 40,000 files that took over a second of Python work, and everything else waiting on subarr at that moment hitched with it, which showed up as a stream of `loop_lag` warnings. The tile now asks the database for just those two things: about 1 ms on a 40,000-row table, measured, against 750-1,200 ms before, using a new database index (applied automatically on upgrade). The tile's size, which had always read as 0, now shows the file's real size. The Review page's verification lookups also moved off the request loop. Thanks to @caracturus for the report and the stack traces that pinned it down.
- **Short app-wide pauses while the library was being scanned (#627).** A week of `loop_lag` warnings on a 6,600-file install traced 28 of 34 stalls to database and file-system work done on the thread that answers every request: saving the coverage snapshot after each refresh, checking each file while probing new media, and counting probed files for telemetry. That work now runs in the background, so the UI and API stay responsive while it happens. Nothing to configure.
- **Bazarr was never told about a subtitle from Requeue, Regenerate or a Scan-tab submit (#629).** Those three actions queued the file without its Sonarr or Radarr ids, so when the job finished subarr could neither upload the subtitle to Bazarr nor ask Bazarr to rescan, and said nothing about skipping it. Bazarr kept listing the episode or movie as wanted. A file that still needs a subtitle now gets its ids when it is queued, from the library subarr already holds. Any other job that finishes without ids, such as a file that already had a subtitle, now asks Sonarr or Radarr for them before writing back to Bazarr, and keeps them on its history row. If neither knows the file (a folder, or a file renamed since), the log says that Bazarr was not notified and why.

## [2.7.23] - 2026-10-21

**A rebuild that picks up a Debian security update. No code change.**

Nothing in subarr itself changed between 2.7.22 and this release: same code, same database schema, same configuration. Only the operating-system packages inside the published image moved, so there is nothing to migrate and nothing to reconfigure.

### Security
- **OS packages refreshed.** The 2.7.22 image ships `ca-certificates 20250419`, and Debian has since published `20250419+deb13u1` in its security pocket. This release rebuilds against current packages. Measured against the published artifact rather than a fresh build: the promote-to-stable gate ran `apt list --upgradable` inside `ghcr.io/coaxk/subarr:2.7.22` and found exactly that one security-pocket package pending.

## [2.7.22] - 2026-10-18

**Non-English transcriptions now reach Bazarr under the right language, and subtitle files named with caption markers count as coverage again.**

### Fixed
- **A subtitle subgen wrote in another language was uploaded to Bazarr labelled English (#613).** The direct upload always sent `en`, so a Norwegian transcription saved as `<video>.nor.srt` appeared in Bazarr as an English subtitle. The language is now read from the file subgen wrote, after the video's own name, so a word in the title is never mistaken for a language. `.en.hi.srt` is English with a hearing-impaired marker, and a file with no language in its name still goes up as English, as before.
- **subarr could pick an older subtitle beside the video as the job's output and re-time it (#613).** When subgen wrote nothing, the file chosen as "the output" could be one that was already there, such as an English subtitle Bazarr had downloaded, and the re-timing step then rewrote it in place. subarr now prefers a subtitle written since the job was queued, and never re-times one that predates the job (with five minutes of allowance for clock differences between your server and NAS).
- **Caption markers in a subtitle's file name were read as its language (#607).** `Movie.en.sdh.srt`, `Movie.en.cc.srt` and `Movie.es.hi.srt` were treated as subtitles in a language called `sdh`, `cc` or Hindi, so coverage did not count them and queued transcriptions subgen then rejected. They now count as English and Spanish. A tag after the language (`Movie.en.default.srt`, `Movie.zh-Hans.srt`, `Movie.en.WEBRip.srt`) no longer hides it either. Thanks to @patrickthescriptwhisperer for the fix.
- **The Queue page hid Subgen jobs from libraries other than the default (#609).** A job was kept only when its path matched the default library's path prefix, so with TV at `/tv` and movies at `/movies`, TV jobs disappeared from the page. Jobs from every configured library are shown now, and a prefix no longer matches a longer folder name (`/media` does not match `/media2`).
- **Download history did not load for a file in Library and Aftercare (#611).** Looking up blacklist history by path did not read the Bazarr ids where subarr stores them, so the history for that episode or movie stayed empty. It now finds them.

### Security
- **OS packages refreshed (#620).** The 2.7.21 image ships `libexpat1 2.8.3-1~deb13u1` and `libjxl0.11 0.11.2-0.1~deb13u2`, and Debian has since published fixes in its security pocket. This release rebuilds against current packages. Measured against the published `ghcr.io/coaxk/subarr:2.7.21` with `apt list --upgradable`: exactly those two security-pocket packages were pending.

## [2.7.21] - 2026-10-15

**A rebuild that picks up a Debian security update. No code change.**

Nothing in subarr itself changed between 2.7.20 and this release: same code, same database schema, same configuration. Only the operating-system packages inside the published image moved, so there is nothing to migrate and nothing to reconfigure.

### Security
- **OS packages refreshed.** The 2.7.20 image ships `librsvg2-2 2.60.0+dfsg-1`, and Debian has since published `2.60.0+dfsg-1+deb13u1` in its security pocket. This release rebuilds against current packages. Measured against the published artifact rather than a fresh build: the promote-to-stable gate ran `apt list --upgradable` inside `ghcr.io/coaxk/subarr:2.7.20` and found exactly that one security-pocket package pending.

## [2.7.20] - 2026-10-12

**A rebuild that picks up a Debian security update. No code change.**

Nothing in subarr itself changed between 2.7.19 and this release: same code, same database schema, same configuration. Only the operating-system packages inside the published image moved, so there is nothing to migrate and nothing to reconfigure.

### Security
- **OS packages refreshed (#606).** The images published for 2.7.18 and 2.7.19 ship `liblzma5 5.8.1-1+deb13u1`, and Debian has since published `deb13u2` in its security pocket (DSA-6549-1). This release rebuilds against current packages. Measured against the published artifacts rather than a fresh build: `apt-get -s upgrade` run inside both images reported exactly that one security-pocket package pending.

## [2.7.19] - 2026-10-08

**Thinking models such as gemma4 now work for language detection, Arena explanations and the vision pre-filter.**

No database migration and no config changes.

### Fixed
- **Thinking models such as gemma4 returned empty answers.** gemma4 (and qwen3) reason before answering by default, and those reasoning tokens count against the reply limit, so language detection, Arena explanations and the vision pre-filter came back blank with Ollama reporting it had hit the length cap. subarr now asks Ollama to skip thinking on every call. Models that do not think, such as qwen2.5, ignore the setting, so existing installs behave exactly as before.
- **A language-detection reply with trailing junk was misread as the language "iso".** If the model appended text after its JSON answer (gemma4 has been seen adding `</th>`), the whole reply was rejected as JSON and the fallback took the first word of `{"iso_code": ...` as the language code. The JSON answer is now read even with trailing text, and stray markup around the code itself is stripped.
- **`OLLAMA_VISION_MODEL` set in your compose file could be silently overridden by a value saved in `subarr-overrides.json`.** Every other setting that can be saved follows the rule that your environment variable wins over a saved value, and `OLLAMA_MODEL` already did. The vision model was missing from that list, so a saved value took priority over your environment. It now follows the same rule. A new test fails if any setting that can be saved is not covered by the rule.

### Added
- **gemma4 is recognised as a vision model.** With `OLLAMA_VISION_MODEL=auto`, or when the configured vision model is not installed, subarr now picks gemma4 if it is the vision model you have. qwen2.5vl stays first in line, so an install that has both keeps using it.

## [2.7.18] - 2026-10-07

**Two false warnings removed: a database-integrity alarm on long-running installs, and "no Plex section" when Plex sees your media under a different path.**

No database migration and no config changes.

### Fixed
- **The Health page raised a false "Database integrity issue detected" warning after about three days of uptime (#600).** The integrity check runs once, when subarr starts, but it was recorded as if it ran daily. Once three days passed with no new run, the check read as overdue and turned red over a healthy database, with zero failures. It is now recorded as a startup-only check and can no longer go stale. Installs that already ran an earlier version had the daily schedule saved, so subarr clears it on the next start rather than only stopping new ones. Your database was never affected, and the full integrity check was always the accurate answer.
- **Settings > Libraries showed a false "no Plex section" warning when Plex sees your media under a different path (#598).** The check compared subarr's own path (for example `/media/library/movies`) with Plex's (`/data/movies`) without translating between them. Partial scans already translated correctly, so this was a display problem only. It now uses the same translation, from `PLEX_PATH_PREFIX` or auto-detected from Plex's own library folders. The warning on the parent media root is kept when Plex has no section there, because that one is accurate. While fixing it we found that the fix as first written would have broken auto-detected prefixes for partial scans as well, since the parent root is checked first and an inconclusive result was being remembered for the rest of the session. That case is now covered by a test.

## [2.7.17] - 2026-10-06

**External VobSub subtitles beside your videos are no longer invisible, and the offer to transcribe image-based subs actually appears.**

No database migration and no config changes.

### Fixed
- **External VobSub `.idx`/`.sub` sidecars were not detected as coverage (#594).** A complete pair sitting beside a video was invisible to a Coverage walk: the row came back with no subtitles on disk and no embedded English track, indistinguishable from a file that genuinely has none. Disk discovery only ever looked for `.srt`. The reporter audited his library and found 102 complete pairs, 101 of them containing English — so subarr would have queued Whisper for a hundred films that already had usable subtitles. Coverage now reports them in a new `image_subs_on_disk` field, for movies, episodes and the Bazarr-blind rows alike. A pair must be complete to count: a lone `.idx` indexes nothing, and a bare `.sub` is not evidence of VobSub at all, since that is also MicroDVD's text extension. Your existing files are never touched.
- **The offer to transcribe image-based subtitles could never appear.** The banner added in #458 — the one that bulk-queues files whose only English subtitles are pictures — has been unreachable since it shipped in August. It selected rows by a field the row builder never produced, so it always found nothing and never rendered. Its test passed throughout because the test built rows by hand in a shape the app does not produce. The banner now works, and covers external `.idx`/`.sub` pairs as well as embedded PGS/VobSub tracks, so a library like the one in #594 can be queued in one action. Whether subgen will transcribe a given file depends on its filename: subgen treats `Movie.en.idx` as existing English coverage and skips it, while an untagged `Movie.idx` is transcribed. subarr now mirrors that rule exactly rather than assuming, so a row is only marked unfillable when subgen would really skip it.
- **The frontend bundle-drift check never ran on Windows.** It quoted its file patterns in a way `cmd.exe` passes through literally, so the check matched no files and passed unconditionally; on Linux CI it worked, which is why nobody noticed. It now also covers source maps, which is where the drift it was missing actually showed up. Contributor-facing only — no effect on a running install.

## [2.7.16] - 2026-10-03

**A rebuild that picks up a Debian security update. No code change.**

Nothing in subarr itself changed between 2.7.15 and this release: same code, same database schema, same configuration. Only the operating-system packages inside the published image moved, so there is nothing to migrate and nothing to reconfigure.

### Security
- **OS packages refreshed (#593).** The image published for 2.7.15 shipped `libpng16-16t64 1.6.48-1+deb13u5`, and Debian published `deb13u6` for it a few hours after that build completed - one package, from a security pocket. This release rebuilds against current packages. Measured against the published artifact rather than the build that produced it: `apt-get -s upgrade` run inside the 2.7.15 image reported exactly that one package pending, which is the check a green build cannot answer.

## [2.7.15] - 2026-10-02

**Accepting a subtitle that Bazarr found now actually downloads it.**

No database migration and no config changes. This release is also the first checked against Bazarr 1.6.2.

### Fixed
- **Accepting a candidate in the arbiter could never download it (#591).** When subarr shows you the subtitles Bazarr's providers have found for a file and you pick one, it asks Bazarr to fetch that subtitle. The request left out two values Bazarr requires and sent the subtitle's id under a name Bazarr does not read, so Bazarr refused it before doing anything at all — every accept failed, and Whisper was left as the only way that file would ever get a subtitle. This had been broken since the feature was added, and the failure was silent from the outside. The request now carries exactly what Bazarr asks for, and the series id Bazarr needs is resolved by asking the same Bazarr the download is being sent to, so it stays right if you run more than one. Verified end to end against Bazarr 1.6.2 with a real subtitle: one scoring 86.67% — below the score Bazarr needs before it will take a subtitle on its own, which is precisely the case this feature exists for — downloaded, synced and landed on disk.

## [2.7.14] - 2026-09-22

**Audio-language verdicts now follow daily episodes and movies when a file is replaced, and probe roots can be picked instead of typed.**

One automatic database migration (`034`), applied on first start. No config changes. On first run after the upgrade, subarr gives your existing verdicts their Sonarr or Radarr id wherever the file is still on disk, and logs how many it did.

### Added
- **Pick probe roots from your libraries instead of typing them (#549).** The probe roots field is free text, so a folder name had to be typed from memory — and if it was wrong, every scheduled walk failed. A Pick button now lists each configured library and the folders that actually exist under it, and writes the exact form the field expects, including the `@library/folder` form for a second library that nobody could be expected to know. Typing still works for anything the list cannot see.

### Changed
- **subarr no longer repeats the same subgen capabilities line every 30 seconds (#577).** It checks subgen every 30 seconds and logged the full result each time, so a healthy install wrote that one line about 2,900 times a day and buried everything that actually happened. It is now logged when subarr first sees subgen, whenever anything about it changes, and when subgen comes back after being unreachable; an unchanged check is logged at debug level, so nothing is lost if you go looking.

### Fixed
- **Audio-language verdicts now follow date-named episodes and movies when the file is replaced (#571).** A verdict followed a replaced file only when the name carried an `SxxExx` token, so a daily show (`Daily Show - 2026-09-08.mkv`) or a film lost its verdict on every upgrade, and subarr went back to trusting the file's own tag. Each verdict now remembers the Sonarr episode or Radarr movie id it was made against, and follows that id instead — including when the folder was renamed. Existing verdicts are given their id automatically, for files still on disk, and the log reports how many. A verdict still never moves onto a file that already has one, onto an id that now names several files, or into another library.

## [2.7.13] - 2026-09-20

**Review offers a series rule when a show's episode verdicts agree, and Queue Issues now says why a file was skipped for its audio language.**

One automatic database migration (`033`), applied on first start. No config changes.

### Added
- **Review offers a series rule when a show's episode verdicts agree (#568).** Verifying a show's audio language episode by episode leaves a verdict per file: it does nothing for the next episode, and nothing for a file Sonarr replaces. When three or more episodes of one show agree and the show has no series rule, Review now offers one, naming the show, the language and how many episodes agree. Accepting it writes the rule and changes nothing else: your per-episode verdicts stay and still take precedence, so a correction on one odd episode survives. A show whose verdicts disagree is never offered one, because that is a genuinely multilingual show where the per-episode verdicts are the right answer, and "Not this show" silences a show for good. On one real library this offered 29 rules covering 292 of 427 verdicts.

### Fixed
- **Queue Issues says why subgen skipped a file for its audio language (#569).** A skipped file showed "reason not in /batch response", because subgen only reports how many files it skipped. subarr now works it out from what it already knows: the file's tagged audio language, the languages your subgen is set to skip, and any language you verified or series rule you set. The entry names the reason and the next step: requeue a file you verified as another language, or verify the language in Review. A file you verified in a language your subgen is set to skip is a correct skip, so it moves out of Issues into Recently done.

## [2.7.12] - 2026-09-19

**`:stable` moved to 2.7.12 on 2026-09-20** (it had been on 2.5.1 since July). Promoted ahead of the usual 7-day soak deliberately: 2.7.12 fixes #573, where automatically queued files ignored the audio language you had verified, which is exactly what an install tracking `:stable` relies on.

**Automatically queued files now use the audio language you verified, and `:latest` always means the newest release.**

No database migration and no config changes. If you run `:latest` expecting in-progress builds, switch to `:main`.

### Fixed
- **Automatically queued files now use the audio language you verified (#573).** Only jobs queued by hand (Queue requeue, queueing from Gaps, an Aftercare re-run) ever passed your verified language to subgen. The overnight auto-queue, backfill and folder scans sent none, so a file you had marked as French whose track is tagged English was skipped by `SKIP_IF_AUDIO_LANGUAGES=eng` every time it was queued automatically, and worked only when requeued by hand. The language is now decided when each job is submitted, for every way a job can be queued, and a verdict you set after a file was queued still applies. On one real library this covers 357 of 427 verified files.
- **Multilingual files tagged with a skipped language are transcribed (#570).** A multilingual verdict tells subgen to detect the language itself, so subarr sent no language, and a bilingual file whose track is tagged English was skipped although you had said what it is. subarr now asks subgen to bypass its skip for that file, but only when subgen supports it, when the file's tagged language is what subgen would skip it for, and when no subtitle in the language subgen would write already exists.

### Changed
- **`:latest` is now always the newest release.** It used to move on every push to `main` as well as on each release, so an install on `:latest` (the README's default) could pick up changes before they were released, and after a release `:latest` could be either of two builds depending on which finished last. Now only a release tag moves `:latest`. Unreleased builds are published as `:main` for anyone who wants to preview them. Pinned version tags and `:stable` are unchanged.

## [2.7.11] - 2026-09-18

**Rows stuck in "Analyzing" clear, and your audio-language verdicts survive Sonarr replacing a file.**

Four fixes. No database migration and no config changes. Verdicts orphaned by earlier file replacements are carried over automatically on the first Coverage refresh after upgrading.

### Fixed
- **WMV, MPG and other common formats are analyzed (#560).** Coverage only probed seven video formats, so readable `.wmv`, `.mpg` and `.mpeg` episodes (among others subgen transcribes) sat in "Analyzing" forever. subarr now probes the common formats subgen accepts, and a file in a format it cannot handle moves to "Couldn't analyze" instead of waiting indefinitely.
- **Date-named episodes leave "Analyzing" (#561).** Episodes named by air date (`Show - 2026-09-08.mkv`) were matched to their analysis by an `S01E03`-style token they never contain, so a finished analysis was never used. Episodes are now matched by the exact file Sonarr reports. This also stops an older release still in the cache from being mistaken for the current file.
- **Coverage updates as soon as analysis finishes (#562).** Rows kept showing "Analyzing" for up to a couple of minutes after their analysis had finished, until the next unrelated rebuild. Coverage now refreshes itself once a batch of analysis writes new results, within seconds when that batch cleared the backlog.

Reported by @ryanfaricy, with diagnoses precise enough to fix straight from.

- **Your audio-language verdicts follow an episode when Sonarr replaces the file (#563).** A verdict was stored against one exact file, so when Sonarr upgraded an episode or swapped an `.mp4` for an `.mkv`, the new file had none. subarr then sent no language to subgen, and a file tagged with the wrong language was skipped again although you had already said what it was. A verdict now moves to the new file when the old one is gone and exactly one file for the same episode (by `S01E03`) remains in the show, including after a season folder rename. Anything ambiguous moves nothing. This happens when the episode is queued, and in a sweep before Coverage builds (at most every 30 minutes). The row then says the language was carried over from the previous file, so a wrong one is easy to spot and correct. The manual orphan cleanup also carries these verdicts over instead of deleting them.

## [2.7.10] - 2026-09-17

**Files you retry leave Queue Issues once the retry is on its way.**

One fix to what the Queue page shows. No database migration and no config changes; the first page load after upgrading already applies it to the last 24 hours of history.

### Fixed
- **Retried files leave Queue Issues (#564).** Issues listed every failed or skipped attempt from the last 24 hours, and a later attempt at the same file never cleared it. Files requeued with the bulk "Requeue" button stayed in Issues for the full day, even after they were transcribed. Queue now judges each file by its latest attempt: an earlier failure drops out as soon as a retry is waiting, running or finished, and a file that fails again shows once. The row that replaced earlier attempts is marked with how many there were. The per-row requeue button also no longer deletes the old history entry, which removed the whole scan it belonged to.

## [2.7.9] - 2026-09-17

**Subtitles for files with [brackets] in the name are found again, and jobs wrongly shown as "no subtitle" repair themselves.**

One fix for a regression in 2.7.7 and 2.7.8 that also reaches back to v1.1. No database migration and no config changes; affected jobs are corrected automatically on the first run after upgrading.

### Fixed
- **Subtitles for files with [brackets] in the name are found again (#558).** Release names often carry tags like `[HEVC+x265 Priority]`, and subarr looked for the subtitle with a filename pattern in which square brackets mean "any one of these characters", so it never saw the subtitle subgen had just written. Since 2.7.7 that meant a successful job was listed under Queue Issues as "no subtitle", the file was held back from auto-queue for 7 days, and the Bazarr and Plex updates were skipped. It also, since v1.1, silently skipped the reading-speed retime, quality scoring and direct Bazarr upload for those files. On one real library 759 of 4,364 videos have brackets in the name. subarr now compares names literally. Jobs already recorded as "no subtitle" are re-checked on upgrade: any whose subtitle is on disk is marked written and gets the Bazarr and Plex updates it missed, so nothing has to be queued again by hand.

## [2.7.8] - 2026-09-16

**Pages stop working in the background once you leave them, and the blacklist panel only offers the file you opened.**

Two fixes, both found here rather than reported. No database migration and no config changes.

### Fixed
- **Leaving a page now stops its background work.** Several pages kept working after you navigated away. Review's re-probe kept polling the server every half second for up to five minutes; Coverage's "Probe now" did the same for three, and Coverage also refetched 2.5 seconds after any language verification and 10 seconds after a Bazarr sync; the Logs page kept a pending write. All of it ran against a page that was no longer on screen, costing requests and battery for nothing. Every page now cancels the work it started when it closes. The same leak failed the frontend test job twice on main with every test passing, because a timer landed after the test environment had been torn down.
- **The blacklist panel no longer offers other files' subtitles (#550).** Asking Bazarr for one file's subtitle history sent the wrong parameter names (`sonarrEpisodeId` and `radarrId`; Bazarr's are `episodeid` and `radarrid`). Bazarr ignores parameters it does not recognise, so every lookup returned recent history for the whole library: on a live Bazarr 1.6.1, 49 of 50 rows belonged to other episodes. The blacklist panel put a Blacklist button on each of those rows, so clicking one blacklisted another item's subtitle, and the Activity page's file details showed unrelated Bazarr history. Present since v1.1; not caused by a Bazarr update. subarr now sends Bazarr's names and also drops any returned row that does not belong to the file, so a Bazarr that ignores the filter cannot bring it back.

## [2.7.7] - 2026-09-14

**A file with no speech stops looping through Auto Feed, a probe root that does not exist says so, and whispered dialogue reaches Whisper.**

Two fixes and one change, all from reports this week. One database migration, applied automatically on first boot; no config changes.

### Fixed
- **A file with no speech no longer loops forever through Auto Feed (#545, reported by @AztecGuyGDL).** On an episode with no dialogue, such as a silent cartoon, subgen's voice detection removes all of the audio and no subtitle is written. subarr still marked the job complete the moment it left subgen's queue, so the Queue said "transcribed — subtitle written", Coverage kept showing the gap, and every walk queued the same file again. subarr now checks that a subtitle actually exists. If none does, the job is recorded as producing no subtitle, the Queue lists it under Issues as "no subtitle", nothing is sent to Bazarr or Plex, and auto-queue and backfill leave that file alone for 7 days. Queueing it by hand still works. Jobs are only judged after two minutes, so a file that has just been handed to subgen is never mistaken for one that failed.
- **A probe root that does not exist is no longer skipped in silence (#546, found on #524 by @Jorman).** The setup wizard pre-filled the walk's probe roots with `TV, Movies` whether or not those folders existed, and a library laid out as `Film` and `Serie Tv` failed every scheduled walk with "root not found" while the Rules page read "2 roots — ffprobe runs". The embedded-subtitle data behind "Skip embedded EN" was never filled by those walks. Now the Rules page names any saved root that is not found, saving one that does not exist is refused with the reason, the scheduler logs a warning when a walk's root is missing, and the wizard suggests the folders that actually exist under the library root instead of `TV, Movies`. The Rules page header, which holds Save, stays in view while you edit fields further down.

### Changed
- **Whispered dialogue is no longer dropped (#543), with subarr-subgen `2026.08.1-r10`.** Generated subtitles were often missing where an actor whispers. The cause was subgen's voice-detection pre-filter, which cut quiet speech before Whisper heard it, and it also dropped some normal-volume lines under music. r10 lowers its threshold from 0.5 to 0.35. Measured on a 36-clip test corpus against the library's own subtitles: recall up from 72.6% to 74.2%, with no rise in captions where no one speaks. If you set `SUBGEN_KWARGS` yourself, your value wins; change `vad_parameters.threshold` there to get this. The Tuning Lab's help text now quotes the new shipped value.

## [2.7.6] - 2026-09-12

**A first-run guide, and the Queue page repeats what subgen said instead of guessing.**

One document and two fixes, all from the same week of setup reports. No config changes and no migration.

### Added
- **A first-run guide (#535).** `docs/first-run.md`, linked from the README right after `docker compose up` and from the wizard's Welcome step: what to have ready and where each app shows its API key, what auto-detect needs and cannot do, the thirteen steps with the optional ones marked, what a finished setup looks like, and a table of red states with the command that settles each. The Welcome step's auto-detect note no longer says a socket proxy is required; a mounted socket has been enough since 2.7.5.

### Fixed
- **The Queue page blamed auth or a reverse proxy when subgen had already said why it refused a job (#540).** subarr-subgen only accepts paths under `SUBGEN_PATH_ALLOWLIST` (default `/media`) and answers a 403 that names the reason. subarr discarded that body. It now shows subgen's message and, for the allowlist case, names the variable and what to set. That variable was documented nowhere a user would look (#541); it is now in the README, the first-run guide and the subgen README.
- **The Logs page showed raw colour codes** from subgen's access log. They are stripped.

## [2.7.5] - 2026-09-11

**A mounted Docker socket is enough for auto-detect, and the Logs page tells the truth about why it is empty.**

Three fixes, all from one report (@Jorman on #524). No config changes and no migration.

### Fixed
- **Onboarding auto-detect ignored a mounted Docker socket (#534).** The Logs page found `/var/run/docker.sock` by itself, but auto-detect only switched on when `SUBARR_DOCKER_PROXY_URL` or `SUBARR_DOCKER_SOCKET_PATH` was set, and its own error text told you to mount the socket. Mounting it now enables both, with no env var. The boot log says which transport discovery is using and why.
- **The Logs page said "Can't reach Docker" when `SUBGEN_CONTAINER` named a container that does not exist (#536).** A one-letter typo in the name was reported as a socket problem, with instructions to fix a mount that was already fine. The page now says "No container named X" and points at the variable.
- **The Logs page printed one character per line for a subgen container started with `tty: true` (#537).** Docker delivers a TTY container's log a byte at a time and subarr treated every delivery as a line. Lines are reassembled now, whichever way the container was started.

## [2.7.4] - 2026-09-11

**subarr now tells you when it cannot reach subgen: as you type the address, and for as long as it stays down.**

Two changes, one cause. No config changes and no migration. Both come from measuring the fleet rather than from a report: roughly one install in seven has a subgen address that does not work, and a handful were running real libraries against a dead transcription service for weeks with nothing on screen saying so.

### Added
- **The setup wizard tests each connection by itself, and says what is wrong (#479).** Type a URL and, once you stop, subarr probes it without you pressing Test. When subgen does not answer, the result names the cause and what to check: nothing listening on that port (the most common case: a wrong port or a stopped container), a hostname that does not resolve from inside the container, a reverse proxy or a different service answering, TLS on a plain-http port. A failed test does not block you, but the button reads "Continue anyway" so skipping past a dead address is a choice you can see. The Settings test button gives the same hints.
- **A persistent notice when subgen has been unreachable for more than ten minutes (#479).** The dashboard now says how long it has been down, why, that nothing is being transcribed meanwhile, and what to check, with a link to Settings. You can dismiss it; it comes back for the next outage.

### Fixed
- **The subgen tile on the dashboard stayed green during an outage.** The background check that watches subgen keeps the last good reading through a failure, which is right for spotting restarts but meant the tile reported "ok" from stale data for as long as the outage lasted, up to a day at a time. It now reads "unreachable for 3d 4h (refused)" from the first confirmed failure.

## [2.7.3] - 2026-09-10

**A stray default is gone, and subarr can now tell whether its setup wizard was ever opened.**

One fix and one measurement. No config changes and no migration you will notice: the database gains one column on first boot, as usual.

### Fixed
- **The Plex URL defaulted to a private address that belonged to nobody's network but the developer's (#529).** Fresh installs saw `http://192.168.1.105:32400` pre-filled in Settings and the wizard as if it were a suggestion. It now defaults to empty, the same as Jellyfin, and empty means "Plex is not configured". If you set `PLEX_URL` yourself nothing changes. Found while auditing the README, which had also drifted eight releases behind and is now current.

### Changed
- **Telemetry now says whether the onboarding page was ever rendered (#480).** Forty-four percent of installs never finish setup, and almost all of those sit on the very first screen. That was ambiguous between "opened the wizard and stopped" and "never opened the UI at all", which need opposite fixes. The wizard now records the first time it renders and the daily ping carries that as one true/false. No timestamp, no path, nothing identifying; the full payload is still visible under Settings → Telemetry, and opting out still turns all of it off.

## [2.7.2] - 2026-09-10

**Bulk verify tells you what failed, a 200 no longer hides a Sonarr write that never landed, and the Logs page no longer leaks.**

Four fixes. No config changes and no migration. Two came out of the review of the whole-show paging feature in 2.7.0, one was reported by @Jorman, and one is the test harness that made the first two fixable at the level where they had been breaking.

### Fixed
- **Bulk verify failures were counted and then thrown away by the batch's own completion (#515).** Assign a language to 400 episodes while your Sonarr API key has expired and every request fails. The progress bar read "400 failed" for one frame, then vanished, the list refreshed, and the same 400 rows sat there with no explanation. The count was only ever drawn inside the selection bar, and finishing the batch cleared the selection and unmounted the bar in the same instant. Failed rows now stay ticked with the bar still open, a banner outside the bar names the count and the first files, and Apply is one click away once the cause is fixed. There is also a Stop button for a batch that is now minutes long rather than seconds, and the browser warns before you navigate away mid-batch, because a click on Coverage used to silently drop the rest of the queue.
- **A verification could report success while Sonarr was never updated (#516).** Each verification is saved locally and then, if you have propagation turned on, pushed to Sonarr so Bazarr sees the correct audio language. That push can fail five different ways, and every one of them was answered with a plain success. Rows left Review looking done while Sonarr still recorded English and Bazarr stayed blind, which is precisely the loop this feature exists to close. Every failure now carries its reason, the Review banner says "verified locally, but Sonarr was not updated for N files" with one line per cause rather than one per file, and the single-file dialog says the same before it closes. Along the way: Sonarr's language table was documented as cached and was not, so a 400-file batch fetched it 400 times; it is now cached properly. And Bazarr's full metadata sync was triggered once per file, which was fine under the old 200-file page cap and not fine without it; a burst now costs two syncs, one immediately and one after the last file. This only affects installs with `SONARR_PROPAGATE_AUDIO_LANG=1`; it is off by default.
- **Opening the Logs page and leaving it flooded the log and stalled the app (#526).** The Logs page follows subgen's container output. When you navigated away, the reader kept running until subgen itself restarted, queueing every line for a listener that was gone; subgen's progress output is chatty enough to park thousands of those a second. The result was a wall of `Task was destroyed but it is pending` in subarr's own log and a stalled event loop, reported by @Jorman with the log that showed exactly this. The reader is now shut down the moment the page is closed, and under backpressure it drops lines rather than piling them up. Also from that report: the per-language tuning panel said "HTTP 503" when it could not read subgen's compose file. It now says why. The usual reason is that the file is readable only by root while subarr runs as your `PUID`, so a root shell inside the container can read what the app cannot, and it tells you both fixes.
- **The Review page could be fully disconnected from its own feature and every frontend test would still pass (#517).** The tests covered the helpers thoroughly and the wiring between them not at all, which is how #515 and #516 were possible in the first place. There is now a first component-level test that renders the real page, and the two fixes above are tested through it.

## [2.7.1] - 2026-09-10

**subarr no longer queues a file for a subtitle language your transcription service cannot produce.**

One fix, completing the report that v2.7.0 half-answered. No config changes and no migration. Reported by @AztecGuyGDL, who supplied the evidence that found it after my first explanation turned out to be wrong.

### Fixed
- **Files were queued over and over for a language the transcription service can never produce (#505).** Whisper writes exactly one subtitle language per job. In translate mode that is always English, whatever the file contains; in transcribe mode it is the file's own audio language. subarr could not see which, so on a setup wanting Spanish subtitles from an English-only service it would queue a file, the service would see the English subtitle it was going to write already sitting there and refuse, and the next scheduled scan would do it again. Both sides were behaving exactly as designed and nothing connected them. The reporter had around fifteen files cycling on a fifteen minute schedule indefinitely. subarr now asks the service what it can produce and holds such a file back with a reason instead of submitting it, while still queueing anything where at least one wanted language is achievable. This needs subarr-subgen 2026.08.1-r9 or newer to take effect; on older versions subarr cannot tell what the service produces and behaves exactly as it did before.

  Worth being clear about what this does and does not do: it stops the pointless cycling and explains why, it does not make the missing language appear. If your service is set to translate, it produces English only, and obtaining another language is a change to that service's configuration rather than to subarr.

## [2.7.0] - 2026-09-09

**Review pages by whole shows now, and you can tell subarr to re-read a file you have corrected.**

Two features and two fixes. No config changes and no migration. Everything here came from a reported problem: two from @AztecGuyGDL, one from @Jorman, and one that @xiaden both reported and implemented.

### Added
- **Review pages by complete shows and films instead of by file (#494).** Paging through Review used to cut wherever the row count ran out, so a show with more episodes than fit on a page was split across two, and a bulk action could only ever reach the part of it you could see. Review now pages whole groups: a series or a film arrives complete or not at all, and selecting a group selects every one of its files regardless of how many there are. The page size is now counted in shows rather than files, so the options have changed accordingly. Reported and implemented by @xiaden.
- **Force re-probe: tell subarr to re-read a file whose details you have corrected (#506).** subarr remembers what it found inside each media file and only looks again when the file changes size or timestamp. That is right almost always, and wrong for exactly one common case: correcting an audio language tag in place, with a tool like Tdarr or mkvpropedit, can change neither. The file was correct, MediaInfo agreed, and subarr kept showing the old value with no way to refresh it short of editing the database by hand. Select any rows in Review and use Re-probe, and subarr reads those files again from scratch, ignoring what it had remembered, then rebuilds the affected rows. It works on one file, on any selection, or on a whole series through the group selection. subarr also does this by itself now when you confirm an audio language that disagrees with what it had on record, since that is the same situation arriving from the other direction. Reported by @AztecGuyGDL.

### Fixed
- **Files whose only English subtitle is a forced one were queued again every time (#505).** A forced subtitle covers the foreign lines in a scene, not the dialogue, so it is not English coverage and subarr is right to see the file as needing work. The transcription service counts it as an existing English subtitle and refuses the job unless you have told it otherwise. subarr already worked out that this would happen, showed it in Coverage, and then never consulted its own finding when deciding what to queue, so those files were submitted on every scheduled walk and refused every time. The reporter had about fifteen of them cycling on a fifteen minute schedule. subarr now holds those files back and says why, and releases them by itself if you turn on the setting that makes the service accept them. Note this was one of two causes of repeated queueing in that report; the other, where the language you want cannot be produced by your transcription service at all, is still being worked on.
- **Detecting the audio language could fail silently, leaving the button looking broken (#500).** When subarr asks the transcription service to listen to a file and identify the language, a refusal from that service was read as though it were a successful answer containing nothing. The result was a button that appeared to do nothing at all: no language, no error, no explanation. The reporter had a library of older .avi files with no language recorded, which is exactly the case this feature exists for. Refusals are now reported with the reason the service gave, so a failure says what went wrong instead of looking like an inert button.

## [2.6.2] - 2026-09-07

**subarr could read the wrong file, and could discard an audio language you had verified.**

Seven fixes and one security change. No config changes and no migration. Three of them were reported by @IdahoRC from a live Unraid deployment, each with the cause already traced; one by @xiaden, who also wrote the fix.

The three related fixes are all cases where subarr looked at, or listened to, the wrong thing: it could attach one file's audio details to another file, score a subtitle that was not the one just generated, and throw away an audio language you had explicitly confirmed. None of them corrupted anything, and all three corrected themselves once the right data was read, which is part of why they lasted.

### Security
- **The published image no longer ships pip.** Nothing in a running subarr container installs packages, so pip was only ever needed while the image was being built, but it stayed in the finished image carrying six published advisories. The most serious of them lets a malicious package overwrite files outside its install directory during an install. It was invisible to the patching already in place: the build refreshes Debian packages every time, and pip is not a Debian package here, so that refresh could never see it. Upgrading pip does not fix it either, because pip carries its own dependencies bundled inside itself and every release to date pins a version of one of them with its own unfixed advisory, so an upgrade trades six findings for two. pip is now removed once it has finished installing subarr, which clears all six and introduces none. Verified by scanning the published image, an upgrade-only build and this one. The application itself is completely unchanged.

### Fixed
- **Coverage could show one file's audio details against a different file (#497).** subarr looks up the audio and subtitle details of a movie using the folder it sits in. If you replaced or renamed a movie and the details of the old file were still on record under that folder, subarr could attach the old file's information to the new one and treat it as confirmed. The result was a row that looked fully checked while describing a file that is no longer there. subarr now requires the details to belong to the exact file it is looking at, and otherwise leaves the row waiting to be checked properly. Episodes were never affected: they have always been matched by filename.
- **An English audio language you verified yourself was silently discarded (#498).** When a file carries no audio language information, because the encoder never recorded one, you can confirm the language by hand. If you confirmed English, that confirmation was thrown away and never reached the transcription service, so the file was handled using the missing information you had just corrected. The reason is genuinely counter-intuitive: telling the service the audio is English does not exempt the file from the rule that skips English audio, it makes the file match that rule. On a setup configured to skip English audio, passing the confirmation along would have stopped the file being transcribed at all, which is why it was being withheld from everyone. subarr now asks the transcription service which languages it skips, and passes your confirmation along whenever doing so cannot cause the file to be skipped. Confirming any other language worked before and is unchanged. This needs subarr-subgen 2026.08.1-r8 or newer to take effect; on older versions subarr cannot tell what the service skips and behaves exactly as it did before.
- **The subtitle quality report could grade the wrong subtitle file (#499).** After a subtitle is generated, subarr reads it back and scores it. It looked for a specific filename and, failing that, took whichever matching file the disk happened to return first. If your transcription service is configured to include its own name and the model in the filename, the file it had just written was not the one being looked for, so the report could describe an older or unrelated subtitle sitting beside the video. The reporter measured it: a 1,317-line subtitle had just been produced and a 763-line file was being graded instead. subarr now recognises the naming the service actually uses, prefers the English one, never grades a forced-subtitle file as if it were a full transcript, and no longer depends on the order the disk returns files.
- **The Review page could show a different set of rows each time you paged through it (#448).** Rows were ordered by however the underlying scan happened to produce them, and that order is not stable, so paging could show the same title twice or skip one entirely. They are now sorted before the page is cut, with TV before films and titles in alphabetical order. Contributed by @xiaden.
- **subarr's advice when it could not use the full transcription service was wrong (#59).** When the service is missing features subarr needs, subarr says so and suggests switching to the subarr-subgen image. For one reporter that advice was impossible to follow, because they were already using it. What subarr detects is that the running code lacks those features, which is not the same as the image lacking them: a setting carried over from a previous setup was making the container replace its own code at startup. The message now names that cause and the settings that produce it, so the next person is pointed at the actual problem instead of at something they have already done.
- **Onboarding progress was recorded against the wrong step numbers (#480).** The internal numbering used to record how far through setup an install had reached had drifted out of step with the wizard, so the anonymous progress counts described the wrong screens. This affects only the aggregate figures used to find where setup goes wrong; nothing about the wizard itself changes, and no additional information is collected.
- **The Settings page asked Ollama for the same model list twice on every refresh.** The integrations health check reads your installed models for the status panel, then worked out which vision model to use by asking Ollama for that exact list a second time. That page refreshes every 8 seconds, so it was a permanently doubled request rate for data it was already holding. It now reuses what it just fetched. Nothing you see changes, and it still notices a model you pull outside subarr.

## [2.6.1] - 2026-09-03

**Multi-library and multi-Sonarr setups could act on the wrong file.**

Four fixes, all in how subarr works out which library a file belongs to. No config changes, no migration. If you run a single Sonarr and a single library, none of these could affect you and this release changes nothing for you.

All four were reported by @AztecGuyGDL, with database extracts and API responses that made them findable.

### Fixed
- **Queueing an episode could act on a completely different show (#485).** On setups running more than one Sonarr, subarr identified an episode by an id that is only unique *within* one Sonarr, then looked it up in the wrong one. Clicking transcribe on one show could resolve to an unrelated episode in another library. On the manual page a separate check happened to block it, so it showed up as a confusing refusal; the automatic queue had no such check and could have transcribed the wrong episode and written a subtitle beside the wrong show. subarr now identifies the episode by its own library's Sonarr. Single-Sonarr setups were never affected and behave identically.
- **Two libraries sharing a folder could lose track of which one a file belonged to (#483).** When two libraries pointed at the same filesystem root, files under it were silently attributed to the default library, which meant subtitles were requested for the wrong location. subarr now prefers the library you explicitly configured, and says so in the log when two libraries are genuinely indistinguishable.
- **A config read blip could silently drop your extra libraries (#483).** subarr stores extra library definitions in a settings file. If that file could not be read for a moment, subarr treated it as "no extra libraries are configured" rather than "could not read what is configured", and quietly fell back to a single library for that load. Anything recorded during that window lost the marker saying which library a file belonged to, which on a multi-library setup produced a valid-looking but wrong path: subtitles were requested for the wrong location, and the file was reported as missing from disk. It corrected itself on the next successful read, which is what made it so hard to catch. subarr now keeps the libraries it already has when the settings file cannot be read, and says so plainly in the log instead of carrying on as if nothing were configured. Only multi-library setups were affected.
- **subarr counted its own forced subtitles as full coverage (#485).** A `.en.forced.srt` sidecar next to a video was read as English coverage, so Coverage under-reported the gap and the manual queue refused the file with "An English subtitle already exists on disk". This is a closed loop rather than a corner case: subarr's own forced-segment feature writes exactly those files, and the previous release made that the default naming. So subarr produced a forced sidecar, counted it as coverage, and then declined to produce the full subtitle you actually wanted. Forced sidecars no longer count, in either naming order, matching how subarr has always treated forced tracks embedded in the video. Verified against 3,820 real subtitle filenames from a live library with no change to any other result.

## [2.6.0] - 2026-09-01

**Image subtitles are fillable, and our own setup docs were losing your data.**

No config changes, no migration. Run-now also reaches the background jobs you actually want to trigger.

If you followed the v1.0 or v1.1 README, read the #473 entry below before anything else. That setup put subarr's database on a path that is wiped on every container recreate, so confirmed audio languages, queue state and settings have been disappearing each restart with nothing saying so. This release detects that exact shape and tells you, your data is recoverable where it is, and a `docker-compose.yml` now ships in the repo so the setup no longer has to be copied by hand out of prose.

### Added
- **Image-only subtitles can now actually be filled (#458).** A PGS or VobSub track is a sequence of pictures: it cannot be searched, restyled, retimed or read as text. Those tracks no longer count as subtitle coverage, so the files carrying them show up as the genuine gaps they are. Detecting them was only half of it, because such files are overwhelmingly English-audio and subgen refuses those via `SKIP_IF_AUDIO_LANGUAGES`. subarr now sends a per-request bypass so they can be transcribed, and Coverage offers a bulk action for the whole set, since 128 rows is far too many to click one at a time. The bulk action only appears against a subgen new enough to honour the flag, so it can never silently re-skip every file. Reported on r/radarr by a user who had patched it locally.
- **Run-now reaches the jobs you actually want to trigger (#252).** The Health page could only trigger two of its background loops. It can now also run the coverage cache, the dashboard cache, the subgen watchdog and the completion watcher on demand, so a stale coverage view or an unreachable subgen can be re-checked without waiting out the interval. Anonymous telemetry says half of installs report their subgen as unreachable, which makes "check it now" the button most of them want. The scheduler is deliberately still monitor-only: a scheduler tick fires due jobs, so it would start real scans rather than refresh a view, and that deserves its own confirmation rather than a button identical to the others.
- **Clearing out stale queue and Review entries after a rename (#453, #469).** Renaming files leaves entries wedged in Review pointing at paths that no longer exist, and pending queue rows that can never be satisfied. Both now have a cleanup you can reach from the UI: it detects on load, tells you the count, shows the full list on request, and requires a second explicit click. Each states plainly what it removes, which is subarr's own bookkeeping and never a media or subtitle file. One reporter had 110 wedged rows.
- **Search and pagination on Review and Aftercare (#449).** Contributed by @xiaden. Both lists are now searched and paged server-side rather than loading everything and filtering in the browser.

### Fixed
- **subarr's own setup docs were costing people their data (#473).** The v1.0 and v1.1 README mounted `/config`, while subarr's database has always defaulted to `/data/subarr.db`. Installs that followed those instructions lost everything on every container recreate: audio languages you had confirmed by hand, queue state, coverage history, settings. Nothing ever said so, and the generic "mount a volume" warning read as wrong to someone who had mounted exactly what they were told to. subarr now recognises that specific shape and tells you what happened, that your data is safe where it is rather than gone, and the one setting that fixes it. A `docker-compose.yml` now ships in the repo, so the setup no longer has to be copied by hand out of prose.
- **Forced subtitles were named so that Bazarr could not see them (#475).** The default was `.forced.en.srt`. Bazarr reads `.en.forced.srt`, so every forced sidecar subarr wrote was invisible to it and the episode stayed on the wanted list. The default is corrected, and the existing form is still recognised so an install that already has files in the old layout does not end up with duplicates beside them.
- **A skipped queue row took 60 seconds to clear instead of milliseconds (#468).** subgen answers `skipped` immediately and subarr was throwing that answer away, then inferring the same fact a minute later from the row's absence. Each wedged row held a feeder slot for the whole minute. One reporter hit this 110 times in a single scan.
- **Five background tasks were invisible until their first success (#157).** `telemetry`, `data-persistence`, `data-network-fs`, `db-integrity` and `single-process` recorded outcomes but were never registered, so they were missing from the Health roster entirely until they had already succeeded once. A loop that died during startup, or never ran at all, therefore showed as nothing rather than as a problem.
- **Run now could fail silently (#252).** A trigger that did not fire reported nothing at all. `fetch` does not reject on an HTTP error status, so a failed run took the success path and the page just reloaded unchanged. The button now says why it did not run, and confirms when it did. This mattered more once the jobs above were added, because a coverage refresh calls out to Bazarr, Sonarr and Plex, where not running is an ordinary outcome rather than an exceptional one.
- **A job that raised could return a 500 (#252).** Triggering a job whose work threw propagated the exception straight out of the endpoint, despite the code promising otherwise. It is now caught and reported as a failed run, and the message is redacted first, because integrations carry their credential in the request URL and subarr serves its own recent log.

### Changed
- **The log now says WHY subgen is unreachable, not just that it is (#479).** The startup probe reported one undifferentiated failure for every cause, so `subgen unreachable` could mean the hostname does not resolve, nothing is listening on that port, a firewall is dropping the connection, or something answered that was not subgen at all. Those need four different fixes. The warning now names which one it was, for example `subgen capability probe: /status unreachable (dns)`. Anonymous telemetry carries the same single token, so we can finally tell an install with a genuinely broken connection from one that simply never configured subgen. It never carries your hostname, URL or port.

### Docs
- **Tuning Lab settings reference expanded (#450).** Every setting is now described with what it does and when to change it, rather than only what it is called.

### Dependencies
- Routine dev-dependency and GitHub Actions updates via dependabot.

## [2.5.1] - 2026-08-28

**Three reported bugs, a readability win, and a security refresh.** No config changes, no migration.

### Fixed
- **Bulk-assign asked you to confirm the wrong language (#457).** Selecting English and Japanese in multilingual mode prompted `Assign "fr" ...`, because the confirmation named the single-select dropdown while the code assigned the multi-select set. The assignment itself was always correct, but the dialog is your last chance to stop a bulk write that reaches Sonarr and triggers a Bazarr re-sync, so a prompt that misstates it is the more dangerous half. Both now derive from one value, and a test asserts the dialog names exactly what gets submitted.
- **Review and Aftercare stopped hiding rows (#448).** Review was capped at 200 items server-side while reporting the true total, so a large library was told it had 538 rows and shown 200 with no way to reach the rest. Aftercare reported the size of the page it had just returned as the total, so it showed the first 100 forever and never offered a next page. Aftercare now has a proper pager ("Showing 201-300 of 538"), and Review fetches a much larger window and tells you plainly when more exists rather than truncating in silence. Review is deliberately not paged: it groups by title and filters as you type, and paging would have made the search box only ever search the current page.
- **Aftercare's view counts were counting the page (#448).** The flagged/all pills derived their numbers from the rows currently loaded, so both were wrong for any list longer than one page.

### Added
- **The re-timer can borrow time from the next cue (#445).** Cues that run too fast to read could only be extended into the gap ahead of them, and on densely-segmented output there is often no gap at all. It can now push the following cue slightly later to make room, but only when that cue has time to spare, and never far enough to make it unreadable in turn. Subtitles are never shown before their speech. On a 35-clip sample this took cues exceeding the 25 chars-per-second readability threshold from 2.81% to 0.85%, with no new overlapping cues. Bounded to 500ms by default; set `max_borrow_ms` to 0 to restore the previous behaviour exactly.
- **Groundwork for cleaning up renamed files (#453).** Internal only, not yet user-visible. Renaming files leaves stale entries wedged in Review, and the safe way to clear them needs a guard: when a network share drops, its mountpoint often still lists directories while serving nothing, so every file appears to vanish at once. Deleting on that signal would wipe every language you have confirmed. The new logic refuses outright when too much is missing, rather than doing it partially.

### Security
- **OS packages refreshed (#440).** The published image had drifted behind Debian security updates, with 12 packages carrying published fixes. This release rebuilds against current packages. The image now also gets rebuilt when this is detected, rather than waiting for a feature release.
- **postcss updated to clear GHSA advisory coverage.** Build-time dependency only; it is not part of the shipped image.

## [2.5.0] - 2026-07-21

**Jellyfin, beside Plex (#71).** subarr now refreshes Jellyfin the same way it has always refreshed Plex: when a subtitle lands, the owning item is refreshed so the sub appears without waiting for a scheduled scan. Configure either server, or both, and a landed subtitle fans out to every configured server. Plex behaviour is unchanged; existing installs upgrade with no migration and no config change.

### Added
- **Jellyfin media-server support (#71).** Add Jellyfin under Settings -> Integrations (URL + API key from Jellyfin Dashboard -> API Keys), or set `JELLYFIN_URL` / `JELLYFIN_API_KEY`. It gets a Settings card with Test Connection and live apply, a health dot on the Integrations tiles, and a dashboard tile, exactly like every other integration. Plex and Jellyfin coexist: one of each, both refreshed, and a failure on one never blocks the other. Under the hood both sit behind a single media-server interface, which is what makes adding Emby later a contained change rather than a rewrite.
- **Path prefixes are auto-detected, for Jellyfin and Plex (#71).** subarr reads the server's own library locations and works out the prefix itself, so the long-standing "No Plex Section" trap that required hand-setting `PLEX_PATH_PREFIX` is gone. `PLEX_PATH_PREFIX` and `JELLYFIN_PATH_PREFIX` still win when you set them explicitly.
- **Forced subtitles for foreign scenes inside English media (#364).** A film that drops into Russian or Japanese for a scene now gets a `.forced.en.srt` covering just those segments, instead of either nothing or a full transcription. Language identification runs locally on a small ONNX model (no torch, no cloud, roughly 2MB, fetched and checksum-verified on first use), and the detection thresholds were validated against 1706 windows extracted from a real library before shipping. Off by default: enable it under Settings -> Rules, or with `SUBARR_FORCED_SEGMENT_ENABLED=1`.

### Fixed
- **SQLite no longer runs WAL on a network filesystem (#16).** WAL journaling is unsafe over NFS and SMB and risks database corruption. When `/data` resolves to a network mount, subarr now selects a journal mode that survives it. Local installs are unaffected and keep WAL. Keeping `/data` on local disk remains the recommendation, and the Health page still says so.
- **Published images now carry current Debian security patches.** The container build cached its apt layer across runs, so `apt-get update` and `apt-get upgrade` could go days without re-running and a patch Debian had already published never reached the image. The layer now expires daily in CI, so every scan and every published image installs current packages. Caught by the trivy gate on libtiff CVE-2026-12912.

### Changed
- **Per-chunk audio-language probabilities are recorded (#407).** The audio-language audit now stores the per-chunk confidence behind each verdict, with a read-only inspector for sweeping the multilingual threshold against real data. Internal tooling, no UI change; it exists so future threshold changes are evidence-led rather than guessed.

## [2.4.2] - 2026-07-14

**Your configuration stops getting lost.** A patch fixing a sporadic config-loss bug, plus two issues reported on the 2.4.0 release thread.

### Fixed
- **Integrations configured in the setup wizard now survive a restart.** The first-run wizard applied your Sonarr/Radarr/Bazarr/Plex credentials to the running app (so they worked immediately and Test Connection passed) but never wrote them to disk, so on the next container restart they reverted to "unconfigured" and had to be re-entered. The wizard now persists what it configures, below your env vars, like the rest of the settings. (subgen, Ollama and library settings were unaffected because they already persisted through other paths.)
- **Configuration no longer disappears "from time to time".** The UI settings store (`/data/subarr-overrides.json`) did an unlocked read-modify-write and treated any read hiccup as empty. Two saves landing together could drop each other's keys, and a single transient or corrupt read could overwrite the whole file with just one setting. Saves are now serialised, a save never overwrites a file it could not read (a transient error aborts and retries cleanly; a corrupt file is preserved as `.corrupt-<timestamp>`), and writes are fsynced.
- **"File is no longer on disk" no longer hides a real subgen error.** A `POST /batch` that subgen answers with 403 Forbidden (or 401/500) was bucketed as "file removed". subarr now surfaces the real status, so a 403 reads as "subgen rejected the request; check its auth or API key, or a reverse proxy in front of subgen", and the actual problem is visible.
- **An explicit `OLLAMA_VISION_MODEL` is trusted even for a newer model.** Vision capability was decided against a hardcoded list of model families, so a valid vision model you configured yourself could be reported as "no vision-capable models installed". subarr now trusts an explicitly configured, installed model (tag tolerant) regardless of the list. `OLLAMA_MODEL` (text) and `OLLAMA_VISION_MODEL` (vision) remain independent.
- **`/data` on a network filesystem is now flagged on the Health page.** SQLite over NFS or SMB risks sporadic database corruption, and the warning was previously buried in a single log line. It now appears as a visible Health item advising you to keep `/data` on local disk (media can stay on the NAS).

### Added
- **A complete environment-variables reference in the README.** Every variable subarr reads, grouped by purpose with defaults, replacing values that were scattered through prose.

## [2.4.1] - 2026-07-09

**Multi-copy logout fixed, and probe failures now explain themselves.** Two fixes from real-world reports on 2.4.0.

### Fixed
- **No more forced logout when running multiple subarr copies (#411).** Two copies on the same host (say a TV stack and an Anime stack on one box, on different ports) shared a single session cookie, because browsers scope cookies by host and ignore the port, so signing into the second copy logged you out of the first. The session cookie name is now unique per instance, so both stay logged in. You will be asked to log in once after upgrading, since the cookie name changes.
- **Eager-probe failures are now diagnosable (#416).** When probing errored on every file, the log only showed a count and hid the actual reason (a path or permission mismatch caught before ffprobe ever ran). The run summary now reports the failure reason plus a sample, and escalates to a warning when the whole batch fails, which is the signature of a media-root or arr path-prefix misconfiguration.

## [2.4.0] - 2026-07-08

**Automatic subtitle re-timing, on by default (#359).** subarr now post-processes every completed subtitle, extending cues that scroll past comfortable reading speed into the silent gap before the next line — so dialogue stays on screen long enough to actually read. Validated off-app across an 1801-subtitle corpus built from real subgen output: cues exceeding the critical 25 characters-per-second reading speed dropped from **22.9% to 5.2%**, and unreadable sub-second "flash" cues fell **77%**, with **zero new overlaps** (every extension is clamped to the available gap). It is idempotent and never shortens a cue or creates an overlap. On by default; opt out with `SUBARR_RETIME_ENABLED=0`.

### Added
- **Genuinely multilingual audio, represented honestly (#357).** A film like *As Bestas* (Galician + Spanish + French in one track) is no longer flagged as a mislabelled English file. subarr recognises confident multi-language audio from per-chunk detection and marks it *multilingual* instead of raising a false "suspect" alarm. Non-linguistic tracks (constructed gibberish, silent-film scores) can be tagged `zxx`. Multilingual and `zxx` files skip the single-language override sent to subgen, so it self-detects per chunk.
- **Correct or accept multilingual verdicts in Review (#406).** Auto-classified multilingual files appear in Review with a 🌐 badge and their own filter tab: accept the detected language set as-is, or correct it with a multi-select picker. Settled verdicts never re-appear in the lane.
- **subarr's own logs are visible (#157).** The Logs page gains a `subgen | subarr` source switcher to tail subarr's internal log live, and the Health page shows a "Recent errors" panel of recent warnings and errors with expandable tracebacks. The opt-in library audio-audit now reports run-level crashes on the Health roster like the other background tasks. A new `SUBARR_DEBUG=1` knob raises logging to DEBUG for local troubleshooting. All local-only — nothing new leaves your box.

### Changed
- **Audio languages are now canonical 2-letter ISO-639-1 (#358).** The audio-language model and the Review picker use 2-letter codes end to end (e.g. `en`, `ko`), normalising on read and write so a mixed 2-/3-letter history resolves consistently.

### Fixed
- **Graceful degradation when an integration client is recycled mid-request (#392, #393).** A Bazarr/Sonarr/Radarr/Plex/Ollama call that raced a client rebuild — or hit a client closed mid-flight — is now translated into a clean, retryable error instead of surfacing a raw `RuntimeError`.
- **Manual "fill this gap" on a movie uploads straight to Bazarr (#394).** The manual movie-gap action now uploads the generated subtitle directly to the owning Bazarr instance, matching the episode path, instead of only nudging its scan-disk task.
- Dependency bumps: `nvidia-ml-py`, `actions/setup-python`, `@playwright/test` (#398, #399, #400).

## [2.3.1] - 2026-06-28

### Fixed
- **In-app version display (#390).** 2.3.0 reported itself as **"2.2.1"** in the header, the "update available" banner, and telemetry — the `__version__` constant wasn't bumped alongside `pyproject` (the two were maintained separately and the release procedure only mentioned the latter). Bumped, plus a CI test that now fails if they ever drift again, and a release-procedure note. No functional change.

## [2.3.0] - 2026-06-28

**Run separate Sonarr/Radarr/Bazarr stacks (#161).** The headline use case is a dedicated **anime** Sonarr + Bazarr alongside your main TV/movie stack — each with its own indexers, providers, and profiles. subarr now models every stack as an **instance**, merges coverage across all of them, and routes every read and every writeback (subtitle uploads, blacklists, rescans) to the instance that owns the row, so a second Bazarr can never receive subs meant for the first. Fully additive — single-stack installs are byte-identical and upgrade with zero migration.

### Added
- **Multi-instance management — Settings → Instances (#161).** Add/test/edit/remove extra Sonarr/Radarr/Bazarr instances with live apply (no restart). Bind each library to a specific instance under Settings → Libraries, with a resolved-topology table (bound arr + Bazarr + the live-matched Plex section) that flags unbound or mis-mounted libraries.
- **Per-instance live health (#378).** Reachability dots per instance on Settings → Instances, per-instance sub-dots on the Integrations tiles, and the global "X/Y healthy" header pill now counts non-default instances — so a down second stack is visible everywhere, not just where it's configured.
- **Library labels across the Gaps surfaces (#378).** Queue, Review, Aftercare, and Activity rows carry a library chip (matching Coverage), so in a multi-stack setup you can see which library each row belongs to at a glance. Default-library rows are unchanged.
- **Browse any library's tree (#378).** Library → Browse gains a root picker (shown only when more than one library is bound) to browse a non-default library's tree, reusing the existing cached, rollup-skipping browser so big libraries stay fast.
- **Onboarding "Run separate stacks?" pointer (#378).** A skippable wizard step introduces multi-instance and points first-run users to Settings → Instances; single-stack onboarding is unchanged.
- **Movie subtitles upload straight to Bazarr (#368).** Generated movie subtitles now upload directly to the owning Bazarr instance (the episode path already did), instead of only nudging Bazarr's scan-disk task. Threaded via a new `radarr_movie_id` on the job → provenance ledger; episodes and manual jobs are unchanged.
- **GPU card works on WSL2-Docker out of the box (#363).** When the `nvidia-smi` binary isn't in the container (the standard WSL2 + nvidia-container-toolkit case, where only the NVML library is mounted), the GPU card now falls back to NVML for its vitals — no more "no telemetry" while CUDA runs fine, and no manual `nvidia-smi` bind-mount. nvidia-smi stays primary.

### Fixed
- **Per-instance Bazarr scan-disk cooldown (#371).** The scheduler's stale-disk poke used a single global cooldown, so a recent poke on one Bazarr stack could delay another stack's rescan; it's now tracked per instance and only advances for an instance that actually fired.
- **Per-instance retry isolation (#372).** An unexpected error from one Bazarr instance's task lookup could abort the completion-watcher's retry pass for the remaining instances; each instance is now isolated.

## [2.2.1] - 2026-06-26

**Critical hotfix: the entrypoint no longer chowns the shared media mount (#369).**

### Fixed
- **Entrypoint reconciles only subarr's own inodes — never the media library (#369).** The non-root entrypoint (added in 2.0) ran `chown -R $PUID:$PGID /data` at boot, with a top-level-only guard that made a full-tree recursive chown *more* likely to fire silently. When the media library was mounted at `/data` (common on NAS setups), a routine `compose pull` rewrote ownership of the entire dataset — and any co-located foreign data (e.g. a Nextcloud data dir) — to subarr's uid, taking out unrelated services. It also chowned `/data` while the DB could live at `/config`, so it missed its own target and the app could still crash-loop on a readonly database. The entrypoint now **never recursively chowns a parent tree.** It reconciles ownership of only subarr's own inodes — the state-dir node itself (non-recursive, so new files can be created), the DB (`+ -wal`/`-shm`), `subarr-overrides.json`, `subarr.lock`, and subarr's own subtrees (`vad/`, `backups/`, the HF cache, now under the state dir) — so a media tree co-located inside the state dir survives untouched. It follows `SUBARR_DB_PATH` wherever it points (fixing `/config` setups and the readonly-DB crash), refuses to act if the path resolves to `/` or a relative dir (no more `chown -R /` from a stray `SUBARR_DB_PATH=/data`), and surfaces chown errors instead of swallowing them. The media library is foreign, read-mostly data and is never re-owned — in multi-library setups every media mount must be owned/writable by `PUID` (subarr writes sidecars there). Keeping `SUBARR_DB_PATH` on a dedicated volume (`/data` or `/config`) remains recommended. Thanks to @tikibozo for the detailed root-cause report.

## [2.2.0] - 2026-06-22

**Bazarr-parity force/ignore controls, per-title ignore, and a deep pass on reliability.** This release closes the long-running #317 trio — blacklist a bad sub, fill forced-only gaps, and find the controls that were scattered across the app — adds per-title ignore, and hardens the queue, database, Plex client, and event loop after heavy real-world use.

### Added
- **Blacklist a bad Bazarr sub, with a history panel (#317 Slice A).** When a provider-downloaded subtitle is broken, you can now blacklist it so Bazarr stops re-fetching the same release. A shared **Blacklist** panel opens from Aftercare (on the "this sub is bad" row) and from the Library tree (on any video file), lists that file's Bazarr download history, and blacklists the offending provider sub through Bazarr's existing API. Built and verified against the live Bazarr `/api/episodes/history` schema. Only real provider downloads are blacklistable — manual uploads are left alone.
- **Transcribe a full sub anyway on forced-only files (#317 Slice B).** Files whose only embedded subtitle is forced-only were shown but skipped (the **"subgen will skip (forced-only)"** chip). Each such row now gets a **"Transcribe full sub"** button that tells subgen to ignore the forced-only track for that one file and generate a complete subtitle — no global `IGNORE_FORCED_SUBTITLES` flip. The request rides the normal pending queue, so GPU throttling, provenance, and the Bazarr scan trigger all still apply, and it survives a restart (the flag is persisted). Requires the subarr-subgen image shipping patch v4.15 (`ghcr.io/coaxk/subarr-subgen:2026.05.3-r10` or newer); on older subgen the bucket keeps the old "set the global knob" guidance.
- **A home for the scattered subtitle controls (#317 Slice C).** Force, ignore, and language controls live in the spots where you actually use them — but they were hard to find as a set. A new **"Other subtitle controls"** directory card on the Rules page names each family in plain terms and links to where it lives (forced subtitles to Coverage, ignored titles to Library, language rules to Settings and Review, audio-language review to Review). Plus a few cross-links where the instinct lands, like Settings language rules to Review and the Coverage forced-only bucket to the hub. Nothing was moved or duplicated — it's signposting only.
- **Per-title ignore, inline (#316).** Tell subarr "I don't want subs here" directly on a Library tree row or from the Review surface. Ignoring a folder suppresses the whole series prefix; ignoring a file suppresses just that file. Ignored rows are visibly muted, and descendants of an ignored folder show **"ignored ↑"** instead of a redundant control. Offered on real titles only, not category roots or sidecars.
- **Bulk Swap / Dismiss for track-mismatch shows (#310).** After the Review TV/Movies split, track-mismatch rows still had to be handled one at a time. Select-all now covers them, and the bulk bar offers **Swap all** and **Dismiss all**. Each swap is re-validated server-side against a live probe, per-file failures (non-MKV, unflagged, already-correct) are reported rather than fatal, and the coverage cache refreshes once at the end. (This also fixed a latent bug where single-file track swaps were always 502-ing on a wrong `Path` import.)
- **Per-sweep reading-speed bar in the Tuning Lab (#314).** The CPS (characters-per-second) threshold the readability judge scores against is now tunable per sweep, with a **"Reading-speed bar (CPS)"** field (Comfortable / Critical, prefilled 20/25). Every recipe in a run is judged against the same bar so rankings stay meaningful. Aftercare's own CPS flagging stays at the 20/25 default — tuning lives in the Lab.
- **Aftercare bulk-acknowledge (#313).** A first-run library audit can produce thousands of aftercare items, and they could only be cleared one click at a time. An **"Acknowledge all"** button now clears every pending item (respecting the current source filter) in a single pass. The confirm dialog spells out the scope and reminds you that subtitle files are untouched.
- **Review split into TV Shows and Movies (#309).** The audio-language Review list is now grouped into separate TV Shows and Movies sections instead of one flat list.
- **Database backup on demand, with a deep integrity check (#291).** The Health page gains a **DB maintenance** card: **"Back up database now"** writes a clean, defragmented, timestamped copy (atomic `VACUUM INTO`, keeping the 5 most recent) and **"Run full integrity check"** runs a deep `PRAGMA integrity_check`. If the database-integrity health pill goes unhealthy, a callout surfaces right there urging a backup before you make changes. Advisory only — nothing is write-blocked.

### Fixed
- **The UI no longer freezes under load (#308).** A dogfood report of sluggishness traced to `/api/queue` doing a synchronous directory scan plus a stat per sibling file for every skipped row, on every poll — over a NAS mount that froze the single event loop ~1.5s every few seconds, stalling every concurrent request. That filesystem work (and the dashboard's full probe-table load) now runs off the event loop, and a new event-loop stall monitor stays in as standing observability. Live result: the recurring multi-second stalls went to zero. A related idle-state fix skips the docker-logs read in `/api/queue` when nothing is processing (#307).
- **Database durability hardening (#291, #302).** Closed a migration race, re-issue WAL mode correctly, and warn on NFS-backed databases where SQLite locking is unreliable.
- **Plex client robustness (#290, #300, #295).** Added connection pooling and a circuit breaker so a flaky Plex doesn't hang requests, with breaker open/recover logged, a non-JSON contract for base `_post`/`_put`, and a Radarr `movieId` fan-out fix.
- **Queue and provenance reconciliation (#287, #301, #297).** Orphaned `SUBMITTED` queue rows are reconciled when the feeder boots, and open provenance rows are de-duplicated with a correct first-stamp on completion.
- **Telemetry hardening (#289, #296).** The telemetry payload is now shape-locked and the task-health reporter is supervised so it can't fail silently.
- **Auth hardening (#292, #293).** Added a password-length DoS cap, equalized login timing to resist user-enumeration, and improved setup-race logging.
- **Logs page tells you when it can't reach Docker (#328).** Instead of an empty or confusing view, the Logs page now shows a clear panel when the Docker socket is unavailable.
- **httpx no longer floods the info log (#325).** Routine health-poll `200`s were spamming the info log; they're now quiet.
- **Onboarding is re-enterable (#318, #320).** You can re-enter the onboarding flow to reconfigure instead of being locked out after first setup.
- **Smaller fixes.** Indent Gaps TV shows under their "TV Shows" header (#312); the aftercare repeats chip only flags at the backend threshold (#315); the coverage-cache health threshold now accounts for refresh build time (#303); prune orphan update-checker product rows, including the stale vanilla-subgen row (#306); coverage Radarr lookup by id with a capped Sonarr fan-out (#286); arena delete now cancels the live task and blocks resurrection (#283); path and subgen-client robustness (#285, #288); plus arena concurrency hardening and a documented pre-merge review policy (#284).

### Internal
- SPA bundles are now auto-rebuilt by a pre-commit hook, closing the recurring bundle-drift problem (#332).

## [2.1.0] - 2026-06-19

**Tuning-Lab GPU coordination + dogfood fixes.** The arena now respects your subgen concurrency limit, plus a batch of fixes from real-world use.

### Added
- **The Tuning-Lab arena respects your subgen GPU-concurrency limit (#279).** The
  arena drives subgen's `/asr` endpoint directly — outside subgen's worker pool —
  so it used to ignore `CONCURRENT_TRANSCRIPTIONS` and could fight queue jobs for
  the GPU. subarr now reads subgen's live limit and gates both the queue feeder
  and the arena on one budget (`subgen processing + arena in-flight < N`). A sweep
  launched while the GPU is busy waits, showing **"Waiting for subgen capacity"**
  on the Tuning Lab card, and the Queue page shows a **"Tuning Lab sweep running"**
  indicator so you can see the contention. Gating is dormant on older subgen and
  activates automatically once subgen reports its limit (subarr-subgen r10+).

### Fixed
- **Update nudge no longer fires when you're ahead of the latest release (#275).**
  A locally-built install (or the window just after a release is tagged but
  before it publishes) could show "vX is out — you're on vY (N releases behind)"
  when Y was actually *newer* than X. The checker now compares versions
  directionally — it only nudges when the running version is strictly older.
- **The arena no longer fails on 3-letter language tags (#278).** Arr/ffprobe tag
  audio in 3-letter ISO 639-2 (`ger`/`fre`/`jpn`); Whisper's `/asr` only accepts
  2-letter ISO 639-1 (`de`/`fr`/`ja`). The arena now normalizes the source
  language, so foreign-language sweeps stop erroring with "'ger' is not a valid
  language code". Un-mappable tags fall back to auto-detect.
- **"Whisper anyway" in the Gaps arbiter now actually queues the job (#277).** The
  button silently closed the dialog without queuing; it now submits the
  transcription and confirms.
- **Batch language overrides normalized to ISO 639-1 (#280).** `forceLanguage` and
  `audio_language_override` are normalized to 2-letter at the subgen wire boundary,
  matching the `/asr` path and removing any ambiguity for subgen.

## [2.0.0] - 2026-06-18

**Security hardening + activation.** subarr now requires authentication by default and runs as a non-root user.

### Upgrading
- **You'll see a one-time login screen.** subarr now requires auth by default —
  create an admin account on first launch, then a normal login page + session
  cookie. Behind a reverse proxy that already authenticates? Set
  `SUBARR_AUTH_DISABLED=1`. Locked out? `SUBARR_AUTH_RESET=1`, env
  `SUBARR_USER`/`SUBARR_PASS`, or `docker exec subarr python -m subarr.cli reset-auth`.
  Existing `SUBARR_API_KEY`/`SUBARR_USER` installs are **not** forced into setup.
- **Hardened-compose users:** the container now runs non-root and its entrypoint
  fixes `/data` ownership at boot, so add
  `cap_add: [CHOWN, SETUID, SETGID, FOWNER, DAC_OVERRIDE]` alongside your
  `cap_drop: [ALL]`, and set `PUID`/`PGID` to the uid that owns your `/data` +
  media (now honoured). See the README hardened-deployment section.
- Everything else upgrades transparently — existing installs keep working and
  `/data` is chowned automatically.

### Added
- **Pause/resume the schedule from the dashboard (#252).** The "Next scheduled
  run" card gains a Pause/Resume button next to Run now, so you can halt or
  restart automation without opening the Rules page (manual + Run now still work
  while paused).

### Security
- **Runs as a non-root user now (#237).** The container drops to `PUID`/`PGID`
  (default 1000:1000) — the entrypoint starts as root only to fix `/data`
  ownership (so existing installs keep working after upgrade) and grant docker-
  socket access, then drops privileges before the app starts. `PUID`/`PGID` are
  now real (previously decorative). The LaBSE QE model cache moved to
  `/data/.cache/huggingface` so it persists. See the hardened-deployment compose
  notes for the minimal capability set.

### Added
- **Onboarding-funnel telemetry (#202).** Anonymous pings now carry a coarse
  `onboarding_step` + `onboarding_complete` so we can see where first-run drops
  off (and improve it), and subgen reachability is re-probed right before each
  send so `subgen_kind` reflects current state rather than the boot snapshot.
  Still privacy-by-construction — coarse, non-identifying.
- **Auto-run the first coverage walk on setup completion (#202).** Finishing
  onboarding now kicks the first walk automatically (when an arr is configured
  and no walk has run yet), so you land on a populated dashboard instead of an
  empty one. A new dashboard empty-state ("No coverage data yet — run your first
  walk") is the safety net for anyone who still lands walk-less.

### Fixed
- **Telemetry no longer transmits under tests/CI (#202 follow-up).** The pinger
  POSTs on its first tick and the endpoint default is the real prod URL, so every
  test that booted the app was pinging telemetry.subarr.com — inflating the
  public install count with our own dev/CI runs. The test suite now hard-disables
  the endpoint, and the pinger is a no-op when no endpoint is configured.

### Security
- **No internal error detail leaks to API clients (#261).** Endpoints no longer
  return raw exception text; a shared `safe_error()` maps failures to a constant,
  leak-free message by type/HTTP-status (e.g. "authentication failed", "could
  not connect", "the upstream service returned a server error") while the full
  detail goes only to the server log. Operators still see *why* something failed,
  without exposing paths/hostnames/stack info. Clears the 19 CodeQL
  `py/stack-trace-exposure` findings.
- **Forced authentication (#238).** subarr now requires a login by default,
  matching modern Sonarr/Radarr. A fresh install (or the first launch after
  upgrading from a no-auth version) shows a one-time setup screen to create an
  admin account; thereafter a login page + session cookie. **Existing installs
  that already set `SUBARR_USER`/`SUBARR_PASS` or `SUBARR_API_KEY` are NOT
  forced into setup** — those keep working, so automation survives the upgrade.
  - **Recovery (no DB surgery):** env override (`SUBARR_USER`/`SUBARR_PASS`),
    `SUBARR_AUTH_RESET=1` (clear → setup), or
    `docker exec subarr python -m subarr.cli reset-auth` / `set-password`.
  - **Proxy users:** `SUBARR_AUTH_DISABLED=1` delegates auth to your reverse
    proxy (Authelia/Caddy/Traefik) — no double login; a non-matching upstream
    Basic header is ignored, not rejected.
  - **Sessions:** `SUBARR_SESSION_SECRET` persists logins across restarts
    (unset = ephemeral, re-login after restart — never a lockout);
    `SUBARR_COOKIE_SAMESITE=none` for cross-site dashboard iframes.
  - Hardening: pbkdf2 password hashing, session rotation on login (anti
    session-fixation), generic login errors (no user enumeration),
    `secrets.compare_digest` throughout.

### Added
- **Login brute-force throttle (#260).** Failed sign-ins are rate-limited per
  client IP (sliding window, default 5 / 300s, then a short wait — never a
  permanent lockout). `SUBARR_TRUSTED_PROXIES` keys the limit on the real client
  IP behind a reverse proxy (only that hop's `X-Forwarded-For` is trusted);
  `SUBARR_LOGIN_ALLOWLIST` exempts trusted ranges entirely. Both default empty;
  effective values shown read-only under Settings → Login security.
- **Managed API keys (#259).** Mint named API keys in **Settings → API keys** for
  scripts and integrations — beyond the single env `SUBARR_API_KEY`. Each key has
  full access, is shown once at creation (stored only as a SHA-256 hash), is sent
  as `X-API-Key`/`?apikey=`, can be revoked instantly, and shows a last-used time
  so stale keys are obvious.

### Fixed
- **Logins now survive restarts and reloads.** The session-signing secret is
  persisted in the database instead of being regenerated per boot, so a
  container restart/update no longer silently logs everyone out. `SUBARR_SESSION_SECRET`
  remains an optional explicit override. (#238 follow-up.)
- **Graceful session expiry.** A global guard turns any `/api/*` 401 into a
  visible "session expired" notice + redirect to login (with `?next=`), instead
  of silent dead clicks. The login page gained a subarr logo and a "Forgot your
  password?" panel with the CLI/env recovery steps.
- **Env-configured installs no longer forced into the onboarding wizard (#262).**
  The root route only sends you to the first-run wizard when the install is
  genuinely unconfigured. An install set up via env vars (the common arr-stack
  pattern) lands on the dashboard instead of a blank wizard after login.
  Relatedly, the wizard now **pre-fills from live settings** (secrets masked) so
  an explicit "Re-run setup" reflects current config, and "Test connection"
  falls back to the stored credential when a masked field is left untouched.

## [1.6.0] - 2026-06-14

Headline: subarr now configures Whisper for your hardware. No migrations; no
config changes for existing installs.

### Added
- **Guided subgen setup (#231).** A detect-guide-apply flow in the onboarding
  wizard and a new Settings → Subgen tuning panel. It detects the GPU (own
  nvidia-smi, falling back to a Docker-runtime probe, then a paste-the-output
  manual path), recommends a Whisper model from VRAM, and *derives* the
  compute type from compute capability (float16 on Volta+, int8 on older
  cards, int8_float16 when VRAM is tight) with the reasoning shown. Delivers
  the config either as a copy-paste compose/env block (any subgen) or applied
  live via the subarr-subgen runtime endpoint. Pairs with subarr-subgen r9,
  which bakes the tuned kwargs + strongpad regroup, adds an entrypoint
  device-guard, and exposes the runtime-config endpoint.
- **No-auth warning banner (#238).** subarr ships with no authentication by
  default; the dashboard now warns (dismissible) when none is configured, so
  a default install is an informed choice rather than a silent exposure. New
  unauthenticated `GET /api/auth-status` backs it (reports only the boolean,
  no secret).
- **Aftercare score breakdown.** Hover a flagged subtitle's composite score to
  see the contributing signals (looping, hallucination, ad/boilerplate, sync
  overrun) and readability counts.
- Two new aftercare quality signals shipped in 1.5.3 (ad/boilerplate detection
  in edge cues, sync-overrun vs media duration) are surfaced here.

### Fixed
- **Log injection (CWE-117, #239).** User-supplied strings (subgen webhook
  fields, canonical paths) are scrubbed of control characters before logging.
- **Dev/locally-built images no longer nag a backward update (#233).** A
  `dev-<sha>` subgen tag is treated as unreleased rather than compared against
  release tags.
- Tautulli/Ollama versions now show in Settings; the Updates page compares
  versions v-prefix-insensitively (no more `1.6.0 → v1.6.0` phantom upgrade).

### Security / ops
- Hardened compose example (`cap_drop: ALL`, no-new-privileges), documented
  Swagger/OpenAPI at `/docs`, CodeQL added as a gate, and a daily
  security-drift check that fails on any open HIGH code-scanning alert.

## [1.5.4] - 2026-06-13

A first-run polish release ahead of wider launch. No migrations, no config
changes.

### Fixed
- **No more phantom "update available" on a current install.** subarr-subgen
  uses date-style release tags while its internal patch version is separate;
  the update check compared the two and always disagreed, so a fully
  up-to-date install was told to update. It now compares like for like and
  only flags a real update.
- **The header update badge now names what has the update** (subarr vs the
  companion subgen image) instead of an unlabeled "Update".
- **Tautulli and Ollama now show their versions** in the Settings
  integrations grid; fixed a doubled "v" on the Tautulli version.
- **The Updates page shows the exact upgrade command** for whatever has an
  update.

### Docs
- README install section now calls out the only two choices that matter
  (which subgen image, and GPU passthrough); everything else the first-run
  wizard handles.

## [1.5.3] - 2026-06-12

### Added
- **"What you're missing" update card on the dashboard (#203).** When your
  install is behind, the Overview shows the releases you've missed by title
  (not just "an update exists"), dismissable per-version. Reads the GitHub
  releases Atom feed; no API key needed.
- **Find a better config (#165).** Flagged aftercare jobs now have a one-click
  action that opens the Tuning Lab pre-loaded with that exact file and its
  detected language — instead of blind-requeueing the same configuration that
  produced the bad subtitle.
- **Two new subtitle quality signals (#216, first slice).** Aftercare now
  detects ad/boilerplate text in a subtitle's opening/closing cues
  ("downloaded from...", VIP-ad blocks, ripper credits — in a generated sub
  these are hallucinations) and sync overrun (cues ending well past the
  file's actual duration, meaning the subtitle was made for a different cut).
  Both flag for review with their own chips. Neither changes sweep scoring.
- **Single-process guard (#204).** Two subarr processes sharing one database
  corrupt it slowly and confusingly. Boot now takes a lock file next to the
  database and surfaces a loud Health warning if another instance holds it.

### Fixed
- **Unhandled request errors now reach crash telemetry (#199)** instead of
  only background-loop crashes, so 500s are visible on the Health page.
- **Deep-link query parameters survive page redirects.** `/arena?path=...`
  (and every screen route) previously dropped its query string.

### Maintenance
- **Database retention (#197).** Scan history, error events, resolved
  approval walks, and year-old aftercare results are now pruned at boot.
  Protective rules: pending approvals and flagged-but-unreviewed aftercare
  rows are never pruned, regardless of age.
- Top-level RELEASING.md + a full operations runbook for the telemetry
  worker (#205).

## [1.5.2] - 2026-06-12

### Added
- **Movie coverage (Radarr).** Movies missing a subtitle now appear in
  Coverage/Gaps. Previously movies reached Coverage only through Bazarr's
  monitored-wanted list, so any movie that was unmonitored in Bazarr was
  invisible — a Radarr-heavy user could see zero of their movies. Every
  Radarr movie with a file that's missing English coverage is now surfaced
  and runs the exact same verification funnel as TV (ffprobe, embedded-sub
  detection, the calibrated audio-language check, default-track mismatch,
  scoring). The Coverage tree gained a "TV Shows" section header to match
  the existing "Movies" one.
- **Retention/persistence signals in telemetry** (opt-out as always):
  `install_age_days` and `data_persistent`.

### Fixed
- **Loud warning when `/data` isn't a persistent volume.** Running without a
  volume for `/data` silently wiped every verification on each recreate. Boot
  now detects an ephemeral `/data` and flags it on the Health page; the
  compose example marks the volume required.
- Unprobed movies are now eager-probed correctly (the movie file path is
  resolved up front), so they flow from "Analyzing" to verified like episodes
  instead of getting stuck.

## [1.5.1] - 2026-06-11

### Fixed
- **The Overview showed sample/demo rows when there was no real activity
  yet (#193).** New installs saw fabricated "Recent activity" entries for
  files that don't exist (including an impossible `opensubs 429` failure),
  and CPU-only installs saw placeholder GPU numbers. Both now show honest
  empty states. Thanks to u0126 (r/Softwarr) for the report — the rest of
  their dashboard (66k files discovered, 8k Bazarr-wanted) was real and
  working; the demo fallback was manufacturing the confusion.

## [1.5.0] - 2026-06-11

### Added
- **Multiple media locations / libraries (#134).** Media is now modeled as a
  list of libraries, each with its own filesystem root, subgen prefix, and
  *arr path prefix. Managed in Settings → Libraries (and onboarding):
  Sonarr/Radarr root folders not covered by any library surface as one-click
  "Add as library" suggestions, plus a manual add form with live path
  validation; changes apply without a restart. Internally, extra libraries
  qualify canonical keys with a stable `@<id>/` head while the default
  library keeps today's keys — existing installs upgrade with zero
  migration.
- **Multi-arch images — linux/arm64 (#70).** `ghcr.io/coaxk/subarr` now
  builds for amd64 + arm64; Pi 4/5 installs work out of the box.
- **Fleet crash telemetry (#157 Phase 2).** Supervised-loop failures report
  a sanitized aggregate — exception type + module:line + count ONLY, never
  messages/tracebacks/paths — alongside the daily telemetry ping (opt-out
  with the same toggle). Full local detail stays on the Health page; the
  transparency panel shows a crash-reports row and the exact payload.

### Fixed
- **Degraded coverage builds no longer clobber the warm snapshot (#167).**
  A build whose Bazarr/Sonarr/Radarr fetch failed while the cached snapshot
  had it healthy is held (the last good snapshot keeps serving, with a loud
  log), capped at 3 consecutive holds. Kills the ~10-minute all-"Analyzing"
  wall after stack restarts.
- **Library search drill-down (#187).** Clicking a search-matched folder now
  shows its contents — children of a match were previously re-filtered by
  the search term and rendered nothing.
- **Coverage title/path search (#188).** The search box is now a real input
  that filters the table (it was a static placeholder).
- Dead `SONARR_PATH_PREFIX`/`RADARR_PATH_PREFIX` config removed (#133 —
  defined but never consumed; per-library *arr prefixes supersede them) and
  the stale Settings hint referencing them reworded.

### Transparency
- A worker-side validation bug had been rejecting telemetry pings
  fleet-wide since 2026-06-08 (numeric `docker_tier` vs a string-only
  validator). Fixed server-side — no client action needed; install stats
  were undercounted for ~3 days.

## [1.4.0] - 2026-06-09

### Added
- **Job Aftercare (#156).** A post-transcription quality review: every finished
  job is judged for failures + readability and surfaced on a dedicated Aftercare
  page (plus a header pill and a dashboard panel) with a country flag, language,
  source tag, composite score, and a legend. Requeue from the row. Honest by
  design — it flags problems, it never hands out a confident grade.
- **Default-audio-track mismatch detection + one-click fix (#159, #170).**
  Detects when a file's *default* audio track isn't the original language (the
  setup that makes Whisper double-translate) and surfaces it in Review with an
  in-place track swap (`mkvpropedit`, lossless) or dismiss — single or bulk.
  Dismissals are applied at read time so cleared rows stay cleared.
- **Queue authority over every submission (#169).** Manual scans and requeues
  now route through the pending queue like coverage + backfill — visible,
  throttled to target depth, reorderable (step-wise up/down) — instead of
  bypassing it and flooding subgen. Manual stays near-instant (top priority + an
  immediate feeder kick).

### Changed
- **Verified subtitle segmentation baked into the subgen image (r8 /
  "strongpad").** The regroup config tuned in the segmentation arena is now the
  `subarr-subgen` image default — roughly halves hard-to-read high-CPS cues and
  eliminates sub-half-second micro-cues, validated across multiple languages.
  Overridable.
- **Repo quality hardening.** Enforced `ruff check` + `ruff format` as a CI gate
  and a pre-commit hook (previously configured but never run); added a pytest
  gate on pull requests; hash-pinned all GitHub Actions to commit SHAs
  (dependabot keeps them current); added a blocking `zizmor` workflow-security
  gate. Enabling the lint gate surfaced the two bugs below.

### Fixed
- **Bazarr error paths raised `NameError` instead of `IntegrationError`** —
  `bazarr.py` raised it in 14 paths without importing it.
- **Per-episode Bazarr history lookup threw `TypeError` at runtime** — a
  duplicate `episodes_history`/`movies_history` definition shadowed the general
  one. Both now covered by regression tests.
- Pending-queue feeder over-feed race (#116).
- `settle_minutes` and queue controls now persist (#117).
- Bazarr status/badges blip no longer dumps tracebacks; queue panel order
  (Processing → Queued → Pending) and review verify-skip edge cases.

### Thanks
- **u/MrSlaw** (r/bazarr) for a thorough, accurate review of the repo's lint
  state and CI/supply-chain hardening — directly prompted the hardening pass and
  caught the duplicate-method bug.

## [1.3.0] - 2026-06-08

### Added
- **Queue authority — you control the queue now (#66).** subarr holds its own
  pending queue in front of subgen and a depth-aware feeder drains it at a set
  depth instead of flooding. The Queue page gains a **Pending** panel with
  **promote / demote / reorder + pause/resume + target-depth**. Coverage and
  auto-queue jobs route through it (throttled); ad-hoc manual submits and
  requeue stay immediate. subgen's queue is treated as shared — subarr measures
  total depth and never touches jobs other tools queued.
- **Throttled library backfill (#116).** A "Backfill gaps" action loads your
  whole verified-gap backlog at low priority; the feeder drains it gently in the
  background — steady catch-up, no GPU stampede.
- **Settle-window (#117).** Optionally hold a freshly-imported gap out of
  auto-queue for N minutes so Bazarr/providers get first crack at a real sub
  before subarr transcribes. Opt-in per rule; manual transcribe always bypasses.
- **Mis-grouped-series detector (#140).** Flags a series whose episodes resolve
  (high-trust Whisper/user detection) to two or more distinct non-English spoken
  languages — the signature of two different shows merged into one Sonarr series.
  Per-series dismiss for genuinely multilingual shows.
- **Observability — Health page (#157).** Every long-running background loop is
  now supervised: a loop that silently stops working shows up red with its
  captured traceback (Health page + header pill) instead of freezing quietly,
  plus a "report a problem" path.

### Changed
- **Update checker uses the GitHub releases Atom feed (#158)** instead of the
  rate-limited REST API — fixes the `403 rate limit exceeded` that stopped update
  notifications for users behind NAT/CGNAT or busy/shared IPs.
- **GPU is optional + uses the portable `runtime: nvidia` form (#162).** subarr
  never transcodes (subgen does) — its only GPU use was nvidia-smi for the
  Monitor sparkline, so it no longer forces a Swarm-style GPU reservation.
  Removes a startup snag for GPU-less hosts.
- **Docker access via a hardened read-only socket-proxy by default.** The example
  compose no longer mounts the raw docker socket — subarr reaches Docker only
  through a metadata-only proxy, removing the host-RCE blast radius if subarr is
  ever exposed/compromised. Trade-off: in-app subgen auto-restart is disabled
  under this default (mount the raw socket if you want it).

### Fixed
- `settle_minutes` and the queue feed controls now persist when saved (the rules
  API was silently dropping fields it didn't declare).
- The Bazarr-badge probe no longer dumps an "unretrieved task" traceback on a
  transient Bazarr blip.

### Security
- **Onboarding state no longer returns *arr/Plex API keys in cleartext.**
  `GET /api/onboarding/state` now masks `*_api_key` / `*_token` / `*_password`
  values, with a merge-guard so a resuming wizard can't overwrite a stored key
  with the mask.
- **Supervised-task tracebacks redact credential query-string params** (Tautulli
  `?apikey=`, Plex `?X-Plex-Token=`) before storage, so the Health endpoint can't
  leak a key.
- `/api/health` (the one pre-auth endpoint) trimmed to `{status, version}` — no
  more `media_root` / `subgen_url` leak.
- Auth-disabled now logs a loud warning; deploy docs document `SUBARR_USER` /
  `SUBARR_PASS` and the socket exposure risk.

## [1.2.1] - 2026-06-07

### Fixed
- **Coverage refresh could silently freeze on foreign-language libraries.** A
  regression in the v1.2.0 Bazarr-blind defense pass referenced an out-of-scope
  variable, so any coverage walk that produced a Bazarr-blind synthetic row
  (libraries with foreign-language content) crashed in the background — the
  coverage cache stopped updating and resolved gaps never cleared. Fixed; the
  walk completes and resolved files drop out as expected. English-only libraries
  were unaffected.

## [1.2.0] - 2026-06-07

### Added
- **Tuning Lab — find the Whisper settings that actually win, on your hardware.**
  An in-app config arena: pick a file, choose recipes to compare, and subarr
  runs each against the live subgen model and lets a tournament judge rank them
  objectively. It auto-samples up to 3 short strata clips per file (dialogue, a
  speech→silence edge, a quiet stretch) and requires a recipe to win *across*
  clips, not on one. A per-language "herd" view aggregates results so a
  dependable default emerges per language; bulk multi-file sweeps gather data
  fast; everything runs over subgen with nothing written to your library. (#131)
- **Audio-language verification — subarr *listens* and tells you the truth
  about a track.** This is something the *arr metadata chain structurally
  can't do: Sonarr/Radarr tag a show's language and everyone downstream
  parrots it, even when it's wrong. The Tuning Lab's robust multi-chunk Whisper
  detection verifies the *spoken* language by ear, and reads the per-chunk
  agreement to tell three real situations apart:
    - a **mislabeled track** (file tagged Danish, audio unanimously Dutch) →
      flags it and offers a one-click correction that flows back into coverage;
    - a **bilingual file** (English detectives + Serbian crooks; or JP/KO) →
      detected as multiple languages and flagged, instead of being mis-collapsed
      to whichever language a chunk happened to land on;
    - **Whisper unsure** → falls back to the known tag rather than guessing.
  A 🎧 listen-and-confirm action (audio player + on-demand detection) settles
  any case in seconds; confirmations persist as ground truth that coverage and
  future sweeps inherit. **Multi-track files** (an original plus a dub) are
  detected too: each audio track is swept separately, labeled by its own
  language, so the Tuning Lab gives per-track recommendations instead of only
  the default track. An **Audio language issues** panel collects every flagged
  file in one place for review.
- **Library-wide audio-language scan.** A one-click **Scan library** runs that
  same listening pass over your whole library — not just files you happened to
  sweep — so subarr can surface mislabels, bilingual tracks, and multi-track
  files proactively. The scan is opt-in, throttled to a background trickle, and
  GPU-polite: it pauses automatically while live Tuning Lab sweeps run and
  resumes on its own, skipping files it already checked (resumable across
  restarts). Findings flow into the same Audio language issues panel, and once
  you confirm a file it drops out for good. (#155)
- **In-app integration credential editing.** Add or change Bazarr/Sonarr/
  Radarr/Tautulli URLs + API keys and the Plex token from Settings, with
  test-connection and live apply — no env edit or restart. Env-set fields stay
  authoritative and read-only. (#75)
- **Push-based subgen completion.** subarr consumes subgen's
  `WEBHOOK_URL_COMPLETED` as an alternative to polling `/queue` (polling stays
  as the fallback). (#87)
- **Series-level audio-language intent inherits to new episodes** — declare a
  series' language once and new episodes resolve as verified during the next
  coverage build. (#69)
- **Language tags as flag icons** across coverage and the Tuning Lab (bundled
  SVGs, no external requests; decoration only — the tooltip names the
  *language*). (#147)
- **Global recipe leaderboard.** The per-language herd rolled up into one
  overall ranking — scored by the *mean of per-language means* so each language
  counts equally and a heavily-swept/easy language can't skew the result.
  Medals for the top three, a confidence signal, and an expandable per-language
  breakdown; recipes need data across at least three languages to earn a rank.
  (#146)

### Changed
- **Performance & best-practices pass.** Responses are gzip-compressed; static
  vendor/flag/favicon assets get a one-week revalidated cache while
  non-hashed bundles + HTML stay `no-cache` (fresh UI the instant it changes);
  a Content-Security-Policy and the standard hardening headers
  (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Permissions-Policy`) are sent on every response; and `/favicon.ico` is
  served directly. (#138)
- **Coverage refresh is debounced + parallelized** — bursts of completion/scan
  events coalesce to one refresh, and the per-series subtitle scans run with
  bounded concurrency instead of one-at-a-time. (#104)
- Forced-only embedded-English files are gated on subgen's runtime
  `IGNORE_FORCED_SUBTITLES` capability, so a forced-only gap is only presented
  as actionable when the connected subgen will actually fill it. (#79)
- Tuning Lab + coverage lists cap their height and scroll in place instead of
  ballooning the page.
- **Age-based retention for tuning-lab sweeps.** The append-only `arena_runs`
  table is pruned on boot to `SUBARR_ARENA_RETENTION_DAYS` (default 30; 0
  disables) so it can't grow unbounded on long-running installs. (#136)

### Fixed
- **ISO language-code variants are normalized in coverage detection.** A present
  `.ger.srt`/`.deu.srt` sidecar now satisfies a `de` target (and `.eng.srt` an
  `en` target) instead of raising a phantom gap; the Bazarr-blind mislabel check
  also catches `eng`/`en-US`, not just bare `en`. (#118)
- **Icelandic is selectable** in the audio-language picker (it was in the
  language map but missing from the dropdown).
- **Telemetry no longer reports the ollama integration "configured" on ~100%
  of installs** — it now gates on real reachability. (#119)
- The main queue no longer counts Tuning Lab sweeps (they run through subgen's
  `/asr` and were inflating the sidebar count against an empty page).
- The favicon ships its 's' as an outlined path, so it renders correctly in
  icon pipelines instead of depending on a font.
- Multi-track fan-out sweeps now label their herd source as `track` (the
  language came from the track's tag) rather than `user`, so track-derived and
  user-pinned languages are distinguishable.

## [1.1.0] - 2026-06-04

### Added
- **Speech-aware audio (silero VAD).** The audio-review player now lands its
  clip on actual dialogue instead of a fixed 5-second window that hit silence
  or intro music most of the time. silero voice-activity detection picks a
  ~12s speech window; a "🎙 speech-detected" badge shows when it's active.
  Opt-in: a "Speech detection" onboarding step and a Settings → System
  "Speech-aware audio" card enable it and pull a ~2 MB model. When off or
  undownloaded it falls back cleanly to the previous silencedetect behaviour.
  The runtime (onnxruntime, no PyTorch) ships in the image; only the model is
  pulled on demand. (#110, #111)
- **Config-persistence layer.** UI settings now survive a container restart,
  with precedence env > persisted-file > built-in default (env stays
  authoritative). (#112)
- **Deterministic subtitle readability linter** (CPS/CPL/line-count/duration/
  overlap), used as a capped secondary signal in the tournament rubric.
  (#92, #108)
- **Whisper-tuning tournament — judging engine + reference-free QE judges**
  (hallucination / looping / canned-phrase / coverage / cross-config
  consensus) + a Tier-B validation harness. Internal foundation this release,
  validated against professional-reference accuracy; surfaces as a user-facing
  tuning lab in v1.2. See `docs/research/tournament-validation.md`.
  (#65, #120, #121, #122)
- **Throttled library-backfill selection core** (opt-in foundation for draining
  the coverage-gap backlog at a target queue depth). (#116)
- `data-testid` capture hooks across the UI for scripted capture / future e2e.
  (#81)

### Changed
- Audio-review clips are now ~12s (was 5s) — long enough to reliably hear
  dialogue. (#110)

### Notes
- New image dependency: the speech-detection runtime (onnxruntime + numpy,
  ~65 MB, no PyTorch) is baked into the image; it's inert until you opt in and
  pull the model.

## [1.0.2] - 2026-06-03

### Fixed
- Coverage refresh no longer freezes the UI. A quadratic loop in the
  bazarr-blind synthetic-rows pass (O(series × episodes)) blocked the event
  loop for 15–20s mid-refresh on large libraries; it's now O(episodes) (#93).
- Multi-episode disc images (`.iso`) no longer sit stuck in the "Analyzing"
  bucket forever. They're disqualified to a distinct `unsupported` state and
  surfaced in "Couldn't analyze" instead (#96, #62).

### Changed
- Dashboard polish (#97–#100): the transcribing card now shows active vs
  queued with a **live per-job progress bar**; the top panels are reordered
  (transcribing · bazarr-wanted · discovered · written-back · probing); the
  GPU widget gains a utilisation graph + a VRAM bar; recent activity is
  tightened (no inner scroll).

### Added
- Header "update available" pill + live running-version label (#78).
- Architecture data-flow diagram + a "how it runs" note in the README (#91),
  and a full subgen surface-audit reference doc (#85).

## [1.0.0] - 2026-06-02

First public release.

### Added
- Brand assets: 4-size favicon (16/32/192/512 PNG) + 1200×630 OpenGraph
  share card (#116, #117). Regenerable via
  `python scripts/generate-brand-assets.py`.
- Onboarding auto-detects bind-mounted media paths from
  `/proc/self/mountinfo` (#130). One-click chips on the Paths step.
- Ollama enrichment switched to structured JSON output — schema-constrained
  `iso_code` + `confidence` + `reasoning` instead of free-text parsing (#156).
  SQLite cache migrates idempotently.
- Sidecar basename mismatch detector + auto-rename. Walks the library,
  flags `.srt` files whose name diverged from their video sibling
  (case-mismatch, trailing-tag, stem-typo). New `/api/sidecar/scan` +
  `/api/sidecar/rename` endpoints (#203).
- `release.yml`: tests + frontend drift check run BEFORE GHCR publish so a
  red CI bar halts the image push (#119).

### Fixed
- `release.yml` `type-semver` typo: was producing a literal `:type-semver`
  Docker tag AND blocking `:1.1.0` from being created (#119). v1.1.0 image
  in production until next tag.
- Review page Refresh button felt broken — sub-100ms fetch made the
  spinner flash imperceptibly. Now padded to 350ms + visible "updated Xs ago"
  stamp that resets on click.

### Changed
- Onboarding Step 2 labels — "Container's view of media" framing with
  hints pointing at the right compose.yaml volumes line (#134).

## [1.1.0] — 2026-05-31

Coverage dashboard + the v1.1.1 polish sprint as one release. 26 commits
from the `feat/wire-chrome-dashboard-queue-library` branch.

### Added
- Friendly 4-tile + welcome-card header pattern across Home / Rules /
  Coverage / Settings.
- End-to-end audio-language ground-truth chain: detect → suspect →
  review queue → propagate to Sonarr → bypass subgen skip-list →
  override Library display.
- subarr-subgen v4.3 capability: `audio_language_override` query
  param on POST /batch + capability advertisement on GET /queue.
  subarr feature-detects + degrades on vanilla / v4.2.
- Per-language `SUBGEN_KWARGS_LANG_*` blocks visible in Settings →
  Subgen with hover-tipped explanations for the 13 most-tuned Whisper
  kwargs (#171).
- Per-service ARR path prefix: `sonarr_path_prefix` +
  `radarr_path_prefix` instead of one shared value (#133).
- Library: cascade-select with inherited-checked indicator (#211).
  Search auto-expands category roots (#194). Probe-state indicators
  on the AUDIO / SUBS / LENGTH column (#212).
- 9 onboarding fixes: silent auto-detect failure (#129), container
  hostname suggestion (#137), large-library connection timeout (#138),
  URL field guidance (#139), "wanted" → "missing-subs" copy (#140),
  anticipatory URL prefill (#141), Ollama port disambiguation (#144),
  GPU failure guidance (#145), first-walk fix (#146).

### Fixed
- Empty-string env vars no longer fall through to wrong defaults (#127).
  New `_env_or` helper.
- Library: respect `audio_lang_store` user verifications instead of
  showing stale probe data (#222).
- Coverage caching + background refresh (kills 60-90s loads) (#196).
- Many UX bugs from the live-drive cycle (#197 / #198 / #199 / #200 /
  #201 / #210).

### Changed
- Test suite up to 228 passing (was 192). Test debt from v1.1-O/K/L/M
  cleared (#221).

## [1.0.0] — 2026-05-30 (legacy section preserved below)

### Added — v1.0 release prep

- **All 6 UI screens** delivered from Claude Design and routed at
  `/home`, `/coverage`, `/onboarding`, `/rules`, `/file-modal`,
  `/settings`. Vanilla-JS legacy UI at `/` coexists during the
  migration.
- **Brand identity locked**: violet primary (`#8b5cf6` — the open slot
  in the *arr family palette), cyan probe-accent (`#22d3ee`), warm
  neutrals starting at `#1a1a1c`. Inter / JetBrains Mono / Space
  Grotesk type stack. Probe-bracket glyph for the wordmark.
- **Subgen capability detection** (`SubgenCapabilities`) — startup
  probe of `/status` + `/queue` so the rest of the app knows whether
  it's talking to our patched build or vanilla. Surfaced via
  `/api/integrations/health` for UI consumption.
- **Compat-mode code-path gating**: when vanilla subgen is detected
  (no `/batch` endpoint), `/api/scan` returns 503 with structured
  `{error: "compat_mode", reason, remedy}`. Completion watcher logs
  a one-time warning + skips queue polling. v1.x adds a file-watch
  fallback so vanilla-subgen users get auto-completion too.
- **Schema migration runner** (`subarr.migrate`) with SQL files in
  `src/subarr/migrations/`. Replaces ad-hoc `init_schema()` calls.
  Each migration runs in a transaction; failure rolls back.
- **Migration `001_baseline.sql`** captures the cumulative v0.x
  schema so v0.x → v1.0 upgrades are no-ops on existing data.
- **Migration `002_update_checks.sql`** for the update-notification
  state cache.
- **Migration `003_telemetry.sql`** for telemetry state.
- **Update notification system** — once-per-24h GitHub release poll
  for both `coaxk/subarr` and `coaxk/subarr-subgen`. `/api/updates`
  returns cached state. Breaking-change flag detected from release
  body. UI surfaces will show header pill + Home tile + Settings
  panel.
- **Docker discovery service** (`subarr.docker_discovery`) — Tier-2
  read-only introspection via tecnativa/docker-socket-proxy (or
  raw `/var/run/docker.sock`). Recognises 8 *arr-stack services
  by image regex + container name. Returns inferred URLs based on
  shared-network detection + published-port fallback. Enables the
  onboarding wizard to pre-fill integration URLs.
- **Tier-3 API-key auto-extract** (`subarr.config_extractor`) —
  4-source resolver chain (subarr env → docker inspect env → mounted
  config file → mounted .env). Parsers for Bazarr YAML / Sonarr +
  Radarr XML / Tautulli INI. Conflict surfacing when sources
  disagree. Per-integration opt-in.
- **Three production-ready compose templates** at `deploy/templates/`:
  tier-1 (no docker access), tier-2 (recommended, read-only proxy),
  tier-3 (opt-in config-mount auto-extract). Each lint-tested with
  `docker compose config`.
- **Telemetry** — anonymous, ON by default, opt-out one-click.
  `/api/telemetry/{state,preview,opt-in,opt-out,send-now}` endpoints.
  Settings panel shows the exact JSON we sent. Public stats at
  subarr.com/stats (when published).
- **HTTP Basic auth** middleware via `SUBARR_USER` / `SUBARR_PASS`
  env vars. Disabled by default. `/api/health` + `/static/*` bypass
  for monitoring tools.
- **README rewrite** + one-line `install.sh` quickstart with smart
  port detection.
- **Security CI** — bandit + pip-audit + semgrep + trivy workflows
  on PR + weekly schedule. SARIF uploads to GitHub code-scanning UI.

### Changed

- **Coverage gap-list**: authoritative stale-disk via Sonarr file
  paths replaces fragile S<NN>E<NN> filename pattern matching.
  Catches `Part.N` / `Episode_NN` / arbitrary release naming.
  Language-aware: an English sidecar doesn't satisfy a Dutch wanted
  row.
- **Drop "show stale" and "show probe-suppressed" toggles** — gap
  list is now authoritative. If a row appears, it genuinely needs
  work.
- **Static-asset cache-bust** uses container-startup timestamp, not
  just version string, so in-place compose rebuilds bust browser
  caches even when version doesn't change.

### Fixed

- **Bazarr task-name discovery** — runtime-discovered task IDs
  match both `job_id` AND `name` field, hint order prioritises
  `series_full_scan_subtitles` (the real disk-scan task on Bazarr
  1.5.6). Earlier hint list never matched.
- **Cascade synthetic events bubble** — Coverage tree's select-all
  cascades fire `new Event('change', {bubbles: true})` so the
  delegated bulk-counter listener actually updates.
- **Scheduler in-flight skip** — auto-queue rules now consult the
  provenance ledger and skip paths already submitted, preventing
  duplicate scans.

---

## Pre-v1.0 history

See git log on the `main` branch for v0.1.x history. Highlights:

- **v0.1.x (live)** — Manual driver + monitoring (Scan / Coverage /
  Library / Logs / Monitor / Activity / Automation / Settings tabs)
- **Coverage reconciliation engine** with ffprobe-based embedded-sub
  detection
- **Provenance ledger** + completion watcher + Bazarr scan-disk
  write-back
- **Scheduler** with auto-queue rules in dashboard / manual_confirm /
  auto_rules modes
- **LLM enrichment** via Ollama for originalLanguage inference
- **subarr-subgen** patch-stack repo + `v2026.05.3-r1` released to
  GHCR
