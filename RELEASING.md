# Releasing

The full procedure (tag tiers, soak, `:stable` promotion, yank protocol)
lives in [docs/release-procedure.md](docs/release-procedure.md). Short form:

1. Bump `pyproject.toml` version on `main` (via PR like everything else).
2. Update `CHANGELOG.md` — move Unreleased entries under the new version.
3. Tag + push: `git tag -a v1.x.y -m "v1.x.y — summary" && git push origin v1.x.y`
4. `release.yml` (workflow name `build-and-publish`) runs tests (hard gate),
   then builds + pushes the **multi-arch** (amd64 + arm64) image to GHCR as
   `:1.x.y` / `:1.x` / `:1` / `:latest`, and finally **auto-creates the GitHub
   Release** (#229). The `release` job derives a descriptive title from the
   `CHANGELOG.md` section for the tag (`vX.Y.Z — <first bold phrase>`) and uses
   that section as the body. This is what feeds the #203 update nudge, so it
   must be non-empty — the job guarantees a usable title even if the changelog
   section is missing. Idempotent: it skips if a release already exists.
   - **Therefore: get the `CHANGELOG.md` entry right (step 2).** The title +
     body come straight from it. The first **bold** phrase in the section
     becomes the title suffix, so lead the section's notable line with a bold
     phrase like `**Guided subgen setup.**`.
5. **Verify the release landed** (no manual create needed anymore):
   `gh release view vX.Y.Z --repo coaxk/subarr --json tagName,name,isDraft,isPrerelease,publishedAt`
   should show your derived title within a minute (not an empty string),
   with `isDraft` and `isPrerelease` both `false`. Query the tag by name:
   the raw `releases` API lists drafts first, so `.[0]` can return an old
   draft instead of the release you just cut.
6. After a 7-day clean soak, promote to `:stable` (see the full doc).

**Python dependencies are locked.** The image installs `requirements.txt`, a
hashed lock, so a rebuild for OS packages leaves the Python packages alone.
After changing a dependency in `pyproject.toml` run `scripts/lock-requirements.sh`
(`--upgrade-package NAME` moves one pin, `--upgrade` moves all of them). Dependabot
PRs move pins too. Moved pins are a code change and need the normal soak. CI fails when the lock and
`pyproject.toml` disagree, and pip-audit checks the lock weekly and on every PR.

Telemetry/worker side has its own runbook:
[subarr-telemetry RUNBOOK.md](https://github.com/coaxk/subarr-telemetry/blob/main/RUNBOOK.md).
