"""Onboarding wizard API.

GET    /api/onboarding/state              — current step + progress
PUT    /api/onboarding/state              — merge progress, optionally advance step
POST   /api/onboarding/complete           — finalize wizard
POST   /api/onboarding/reset              — start over (Settings → Re-run setup)
POST   /api/onboarding/test/{service}     — verify URL + API key reach service
POST   /api/onboarding/auto-detect        — run discovery + config-extract
POST   /api/onboarding/probe-paths        — check media root reachable + populated
POST   /api/onboarding/first-walk         — kick off the foreground probe walk
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from ..error_detail import safe_error
from ..probe_walker import check_probe_root, suggest_probe_roots

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


# ─── Models ─────────────────────────────────────────────────────────


class StateUpdate(BaseModel):
    step: int | None = None
    progress: dict[str, Any] | None = None
    unset: list[str] | None = None


class TestRequest(BaseModel):
    url: str
    api_key: str | None = None
    # #75: Plex authenticates with a token, not an X-Api-Key header. The
    # credential editor reuses this model for its test-connection probe, so
    # token is accepted here and consumed by _test_plex (falls back to
    # api_key for callers that put the token in the generic field).
    token: str | None = None
    model: str | None = None  # #616: OpenAI-compatible
    vision: str | None = None  # #616: OpenAI-compatible
    server_type: str | None = None  # #616: OpenAI-compatible


class ProbePathsRequest(BaseModel):
    media_root: str


# ─── Masked-credential fallback for Test-connection (#262) ──────────

# Service → Settings attribute holding its API key. Plex is handled separately
# (it authenticates with a token, carried in the `token` field).
_TEST_CRED_ATTR = {
    "bazarr": "bazarr_api_key",
    "sonarr": "sonarr_api_key",
    "radarr": "radarr_api_key",
    "tautulli": "tautulli_api_key",
    "openai": "openai_api_key",
}


def _resolve_masked_credential(service: str, body: "TestRequest", settings: Any) -> None:
    """The pre-filled wizard shows masked secrets (••••1234). If the user tests a
    connection without retyping, the masked placeholder would fail the live
    probe. Substitute the real value from settings for a masked/blank credential
    so 'Test connection' works on a pre-filled (re-run / env-configured) wizard.
    A genuinely retyped value is left untouched. Mutates body in place."""
    from ..onboarding import _is_masked

    svc = service.lower()
    if svc == "plex":
        tok = body.token or body.api_key or ""
        if (not tok or _is_masked(tok)) and getattr(settings, "plex_token", ""):
            body.token = settings.plex_token
        return
    attr = _TEST_CRED_ATTR.get(svc)
    if attr and (not body.api_key or _is_masked(body.api_key)) and getattr(settings, attr, ""):
        body.api_key = getattr(settings, attr)


# ─── State endpoints ────────────────────────────────────────────────


@router.get("/onboarding/state")
def get_state(request: Request) -> dict[str, Any]:
    # #262: pre-fill from live settings (env-configured installs, or an explicit
    # Re-run) so the wizard reflects current config instead of blank fields.
    # Stored wizard progress wins; secrets are masked inside apply_prefill.
    from ..config import settings
    from ..onboarding import apply_prefill

    state = request.app.state.onboarding.get()
    body = apply_prefill(state.to_dict(), settings)
    # [#473] Surface non-persistent /data IN the wizard. The detection already exists
    # (data_persistence.py, #196/#202) and already lights the Health page and
    # the header pill, but 36% of reporting installs still run ephemeral /data,
    # so those surfaces are not reaching people. Onboarding is the one moment
    # the warning is cheap to act on -- afterwards the user has already invested
    # the setup they are about to lose.
    #
    # None means "could not tell", which is the normal case outside a container.
    # It must stay None rather than collapsing to False: warning every
    # bare-metal user that their data is about to vanish would be wrong most of
    # the time, and people would learn to dismiss it.
    body["data_persistent"] = getattr(request.app.state, "data_persistent", None)
    return body


@router.put("/onboarding/state")
def put_state(body: StateUpdate, request: Request) -> dict[str, Any]:
    state = request.app.state.onboarding.update(
        step=body.step,
        progress_patch=body.progress,
        unset_keys=body.unset,
    )
    return state.to_dict()


@router.post("/onboarding/complete")
async def complete(request: Request) -> dict[str, Any]:
    # Flush progress into running settings, then rebuild the integration
    # clients so the rest of the app talks to the newly configured
    # services without a restart.
    store = request.app.state.onboarding
    was_complete = store.get().is_complete  # #202: only auto-walk on FIRST completion
    state = store.complete()
    _apply_progress_to_settings(state.progress)
    await _rebuild_runtime_clients(request.app.state)
    log.info("onboarding completed — applied progress + rebuilt clients")
    if not was_complete:
        await _maybe_auto_first_walk(request.app.state)
    return state.to_dict()


@router.post("/onboarding/seen")
def mark_seen(request: Request) -> dict[str, Any]:
    """#480: the wizard page rendered. Idempotent; the store keeps the first
    time. Fired by the onboarding page on mount so telemetry can tell "opened
    the wizard and stopped at Welcome" from "never opened the UI"."""
    return request.app.state.onboarding.mark_ui_seen().to_dict()


@router.post("/onboarding/reset")
def reset(request: Request) -> dict[str, Any]:
    state = request.app.state.onboarding.reset()
    return state.to_dict()


# ─── Test-connection (per service) ──────────────────────────────────


@router.post("/onboarding/test/{service}")
async def test_connection(service: str, body: TestRequest, request: Request) -> dict[str, Any]:
    """Verify a (url, api_key) reaches the named service.

    Returns a structured result with:
      ok: bool
      version: str | None
      detail: str  (e.g. '658 wanted episodes' for Bazarr)
      error: str | None
    so the wizard can show the Overseerr-style "Bazarr 1.5.6 · 658
    wanted" confirmation chip when green.
    """
    svc = service.lower()
    # #262: a pre-filled wizard shows masked secrets; substitute the real value
    # from settings when the user tests without retyping, else the probe fails.
    from ..config import settings as _live_settings

    _resolve_masked_credential(svc, body, _live_settings)
    handlers = {
        "bazarr": _test_bazarr,
        "sonarr": _test_sonarr,
        "radarr": _test_radarr,
        "tautulli": _test_tautulli,
        "subgen": _test_subgen,
        "ollama": _test_ollama,
        "plex": _test_plex,
        "jellyfin": _test_jellyfin,
        "openai": _test_openai,
    }
    handler = handlers.get(svc)
    if handler is None:
        raise HTTPException(404, detail=f"unknown service: {svc}")
    try:
        return await handler(body)
    except Exception as e:
        log.warning("test_connection %s failed: %s", svc, e)
        return {"ok": False, "error": safe_error(e), "version": None, "detail": None}


async def _test_bazarr(body: TestRequest) -> dict[str, Any]:
    """Direct httpx probe — the existing BazarrClient binds to global
    settings, but the wizard needs to test arbitrary URLs before
    committing them to settings. Same /api endpoints + headers."""
    import httpx

    base = body.url.rstrip("/")
    headers = {"X-API-KEY": body.api_key or ""}
    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=15.0) as c:
        r = await c.get("/api/episodes/wanted")
        r.raise_for_status()
        eps = (r.json() or {}).get("data") or []
        r = await c.get("/api/movies/wanted")
        r.raise_for_status()
        movs = (r.json() or {}).get("data") or []
        version = None
        try:
            s = await c.get("/api/system/status")
            if s.status_code == 200:
                version = (s.json() or {}).get("data", {}).get("bazarr_version")
        except Exception:
            pass
    return {
        "ok": True,
        "version": version,
        "detail": f"{len(eps)} wanted episodes · {len(movs)} wanted movies",
        "error": None,
    }


async def _test_sonarr(body: TestRequest) -> dict[str, Any]:
    # #138: dropped the GET /api/v3/series count from the connection test.
    # On a 1700-show library that endpoint returns multiple MB of JSON and
    # can exceed the 15s timeout, making the onboarding step fail for
    # *exactly* the users who need it most. system/status alone proves
    # reachability + API-key validity (it's gated by auth), which is the
    # only thing the wizard actually needs to gate "Continue" on.
    # The series count surfaces later via the Coverage page anyway.
    import httpx

    headers = {"X-Api-Key": body.api_key or ""}
    async with httpx.AsyncClient(base_url=body.url.rstrip("/"), headers=headers, timeout=15.0) as c:
        r = await c.get("/api/v3/system/status")
        r.raise_for_status()
        status = r.json()
    version = status.get("version")
    return {
        "ok": True,
        "version": version,
        "detail": f"Sonarr {version or 'connected'}",
        "error": None,
    }


async def _test_radarr(body: TestRequest) -> dict[str, Any]:
    # #138: same as _test_sonarr — dropped GET /api/v3/movie. Equivalent
    # large-library timeout for Radarr installs with 10k+ movies.
    import httpx

    headers = {"X-Api-Key": body.api_key or ""}
    async with httpx.AsyncClient(base_url=body.url.rstrip("/"), headers=headers, timeout=15.0) as c:
        r = await c.get("/api/v3/system/status")
        r.raise_for_status()
        status = r.json()
    version = status.get("version")
    return {
        "ok": True,
        "version": version,
        "detail": f"Radarr {version or 'connected'}",
        "error": None,
    }


async def _test_tautulli(body: TestRequest) -> dict[str, Any]:
    import httpx

    async with httpx.AsyncClient(base_url=body.url.rstrip("/"), timeout=15.0) as c:
        r = await c.get(
            "/api/v2",
            params={
                "apikey": body.api_key or "",
                "cmd": "get_history",
                "length": "1",
            },
        )
        r.raise_for_status()
        body_json = r.json()
        rows = body_json.get("response", {}).get("data", {}).get("data") or []
    return {
        "ok": True,
        "version": None,
        "detail": f"{len(rows)} recent play row(s) reachable",
        "error": None,
    }


# #479: what to check for each probe-failure class. Keyed on the closed
# vocabulary from subgen_client.classify_probe_failure; `http_<code>` is
# handled by prefix. The re-measure put `refused` first among configured-but-
# broken installs, so that hint carries the most specific instruction.
_PROBE_HINTS = {
    "dns": (
        "This hostname does not resolve from inside the subarr container. On Docker that "
        "usually means subgen is on a different network, or its container has another name; "
        "the host's LAN IP works from anywhere."
    ),
    "refused": (
        "The host answered but nothing is listening on that port. Check the port (subgen's "
        "default is 9000) and that the subgen container is actually running."
    ),
    "connect_timeout": (
        "Nothing answered in time. A firewall, a wrong IP, or a container that is still starting."
    ),
    "timeout": "Nothing answered in time. A firewall, a wrong IP, or a container that is still starting.",
    "read_timeout": (
        "Connected, but subgen did not respond. It may still be loading its Whisper model; "
        "try again in a minute."
    ),
    "tls": "TLS failed. subgen serves plain http by default; check the scheme in the URL.",
    "transport": "Could not reach that URL from inside the subarr container.",
    "not_probed": "The connection has not been tested yet.",
}


def probe_failure_hint(cause: str | None) -> str:
    """A one-sentence instruction for a probe-failure class. Always non-empty:
    an unknown class gets the generic transport hint rather than nothing."""
    if cause and cause.startswith("http_"):
        code = cause[5:]
        return (
            f"Something answered at that URL, but it is not a healthy subgen (HTTP {code}). "
            "A reverse proxy, a different service on that port, or subgen itself erroring."
        )
    return _PROBE_HINTS.get(cause or "", _PROBE_HINTS["transport"])


async def _test_subgen(body: TestRequest) -> dict[str, Any]:
    from ..subgen_client import SubgenClient

    c = SubgenClient(base_url=body.url)
    try:
        caps = await c.probe_capabilities()
        if not caps.reachable:
            # #479: say WHY. The wizard renders `hint`; `error` names the
            # cause so a plain-text renderer is still informative.
            cause = getattr(caps, "probe_failure", None) or "transport"
            return {
                "ok": False,
                "version": None,
                "detail": None,
                "error": f"subgen not reachable at this URL ({cause})",
                "cause": cause,
                "hint": probe_failure_hint(cause),
            }
        kind = "subarr-subgen" if caps.is_subarr_subgen else "vanilla (compat mode)"
        return {
            "ok": True,
            "version": caps.version,
            "detail": f"{kind} — has_queue={caps.has_queue} has_batch={caps.has_batch}",
            "error": None,
        }
    finally:
        await c.aclose()


async def _test_plex(body: TestRequest) -> dict[str, Any]:
    """Probe Plex's cheap /identity endpoint with the supplied token.
    Reuses PlexClient.status() so the same XML parsing + error handling as
    the live health probe applies. Token may arrive in `token` (preferred)
    or `api_key` (generic credential field)."""
    from ..integrations.plex import PlexClient

    token = body.token or body.api_key or ""
    c = PlexClient(base_url=body.url, token=token)
    if not c.is_configured():
        return {"ok": False, "version": None, "detail": None, "error": "Plex URL and token are both required"}
    status = await c.status()
    version = status.get("version")
    return {
        "ok": True,
        "version": version,
        "detail": f"Plex {version or 'connected'}",
        "error": None,
    }


async def _test_jellyfin(body: TestRequest) -> dict[str, Any]:
    """Probe Jellyfin's /System/Info/Public via JellyfinClient.status(). API key
    rides in `api_key`. aclose() the throwaway client even on failure so the test
    path never leaks a connection pool."""
    from ..integrations.jellyfin import JellyfinClient

    key = body.api_key or body.token or ""
    c = JellyfinClient(base_url=body.url, api_key=key)
    if not c.is_configured():
        return {
            "ok": False,
            "version": None,
            "detail": None,
            "error": "Jellyfin URL and API key are both required",
        }
    try:
        status = await c.status()
    finally:
        await c.aclose()
    version = status.get("version")
    return {"ok": True, "version": version, "detail": f"Jellyfin {version or 'connected'}", "error": None}


async def _test_ollama(body: TestRequest) -> dict[str, Any]:
    from ..integrations.ollama import OllamaClient

    c = OllamaClient(base_url=body.url, model="any")  # model arg is irrelevant for /api/tags
    try:
        tags = await c.tags()
        models = tags.get("models") or []
        return {
            "ok": True,
            "version": None,
            "detail": f"{len(models)} models installed",
            "error": None,
        }
    finally:
        await c.aclose()


# ─── Test connection: OpenAI-compatible provider (#616) ─────────────


def _red_png_b64() -> str:
    """A 64x64 solid red PNG, base64-encoded, built with zlib + struct only."""
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * 64 for _ in range(64))
    png = (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    )
    return base64.b64encode(png).decode("ascii")


def _build_openai_test_client(body: TestRequest):
    """The client a Test connection probe runs on (never app.state.llm)."""
    from ..integrations.openai_compat import OpenAICompatClient

    return OpenAICompatClient(
        base_url=body.url,
        api_key=body.api_key or "",
        model=body.model or "",
        vision=body.vision or "off",
        server_type=body.server_type or "auto",
    )


async def _test_openai(body: TestRequest) -> dict[str, Any]:
    """#616: run the OpenAI-compatible probe steps on a fresh client."""
    from ..integrations.llm import LLMError

    client = _build_openai_test_client(body)
    vision_applies = client.vision_model_config.lower() != "off"
    steps: list[dict[str, Any]] = []

    def _step(name: str, ok: bool, detail: str) -> None:
        steps.append({"name": name, "ok": ok, "detail": detail})

    def _not_run(*names: str) -> None:
        for name in names:
            _step(name, False, "not run")

    def _result() -> dict[str, Any]:
        passed = sum(1 for step in steps if step["ok"])
        first_failure = next((step["detail"] for step in steps if not step["ok"]), None)
        return {
            "ok": all(step["ok"] for step in steps),
            "version": None,
            "detail": f"{passed}/{len(steps)} checks passed",
            "error": first_failure,
            "steps": steps,
        }

    try:
        try:
            names = await client.models()
        except LLMError as e:
            detail = str(e)
            if e.status in (401, 403):
                _step("reachable", True, "server answered")
                _step("key_accepted", False, detail)
            else:
                _step("reachable", False, detail)
                _step("key_accepted", False, "not run")
            _not_run("model_listed", "json_honoured", "thinking_off")
            if vision_applies:
                _not_run("vision")
            return _result()

        _step("reachable", True, "server answered")
        _step("key_accepted", True, "accepted" if (body.api_key or "").strip() else "no key sent")

        if not client.model:
            _step("model_listed", False, "no model set")
            _not_run("json_honoured", "thinking_off")
            if vision_applies:
                _not_run("vision")
            return _result()

        if client.model in names:
            _step("model_listed", True, f"{client.model} is listed ({len(names)} models)")
        else:
            _step(
                "model_listed",
                False,
                f"{client.model} is not in the server's list of {len(names)} models",
            )

        from ..enrichment import _LANG_SCHEMA, _SYSTEM_PROMPT

        try:
            raw = await client.generate(
                "Title: Shingeki no Kyojin",
                system=_SYSTEM_PROMPT,
                temperature=0.0,
                num_predict=120,
                format_schema=_LANG_SCHEMA,
                schema_name="subarr_lang",
                use_learned=False,
            )
        except LLMError as e:
            _step("json_honoured", False, str(e))
        else:
            try:
                parsed = json.loads(raw.strip())
            except ValueError:
                parsed = None
            iso_code = parsed.get("iso_code") if isinstance(parsed, dict) else None
            if not isinstance(iso_code, str):
                _step("json_honoured", False, "the reply was not a JSON object with iso_code")
            elif iso_code.strip().lower() == "ja":
                _step("json_honoured", True, "iso_code ja")
            else:
                _step(
                    "json_honoured",
                    False,
                    f"valid JSON, but the model answered {iso_code!r} for a Japanese title",
                )

        had_reasoning = client.last_reply_had_reasoning
        if had_reasoning is None:
            _step("thinking_off", False, "not run")
        elif had_reasoning:
            _step(
                "thinking_off",
                False,
                "the server returned reasoning: thinking is still on, which costs time and tokens",
            )
        else:
            _step("thinking_off", True, "no reasoning in the reply")

        if vision_applies:
            try:
                reply = await client.vision_describe(
                    image_b64=_red_png_b64(),
                    prompt="What colour is this image? Answer with one word.",
                )
            except LLMError as e:
                _step("vision", False, str(e))
            else:
                if "red" in reply.lower():
                    _step("vision", True, "answered red")
                else:
                    _step("vision", False, f"expected red, got {reply.strip()[:40]!r}")
        return _result()
    finally:
        await client.aclose()


# ─── Auto-detect (discovery + config-extract) ──────────────────────


@router.post("/onboarding/auto-detect")
async def auto_detect(request: Request) -> dict[str, Any]:
    """Run docker discovery + Tier-3 API-key extract in one shot.

    Returns a dict the wizard can use to pre-fill every integration's
    URL + API key in a single network round-trip.
    """
    disc = getattr(request.app.state, "docker_discovery", None)
    if disc is None:
        return {
            "available": False,
            "reason": (
                "no Docker access: mount /var/run/docker.sock into the subarr container "
                "(read-only is fine) or set SUBARR_DOCKER_PROXY_URL to a socket proxy"
            ),
            "services": {},
        }
    if not await disc.reachable():
        # #524: the socket is there but the app cannot use it. As a non-root
        # process (PUID) the usual cause is the socket's group/mode.
        return {
            "available": False,
            "reason": (
                f"docker not reachable via {getattr(disc, '_endpoint', 'the configured endpoint')}; "
                "if that is a mounted socket, subarr runs as PUID/PGID and needs read access to it"
            ),
            "services": {},
        }

    candidates = await disc.discover()
    # Group by service — wizard picks one candidate per service (or
    # surfaces a chooser when multiple).
    by_service: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        by_service.setdefault(c.service, []).append(c.to_dict())

    # For each detected service, try to extract its API key from the
    # mounted config dir (Tier-3 opt-in path). Returns masked, never
    # raw.
    from ..config_extractor import extract_for_service

    enriched: dict[str, dict[str, Any]] = {}
    for service, cs in by_service.items():
        primary = cs[0]
        # Look for the corresponding env-var that points at the config
        # dir for this service (SUBARR_BAZARR_CONFIG_DIR, etc.)
        env_var = f"SUBARR_{service.upper()}_CONFIG_DIR"
        config_dir = os.environ.get(env_var)
        config_path = Path(config_dir) if config_dir else None
        key_result = extract_for_service(service, config_dir=config_path)
        enriched[service] = {
            "candidate": primary,
            "alternates": cs[1:],
            "api_key_extract": key_result.to_dict(),
        }

    return {"available": True, "services": enriched, "count": len(enriched)}


@router.get("/onboarding/root-folders")
async def root_folders(request: Request) -> dict[str, Any]:
    """#134 Phase 0: the *arrs' configured root folders, best-effort per
    service. The ground truth Phase 1's multi-library auto-detect builds on;
    immediately useful for verifying that a mount layout actually covers
    every root folder Sonarr/Radarr manage."""
    bundle = request.app.state.integrations
    out: dict[str, Any] = {}
    for name in ("sonarr", "radarr"):
        client = getattr(bundle, name, None)
        if client is None or not client.is_configured():
            out[name] = {"configured": False, "folders": []}
            continue
        try:
            folders = await client.root_folders()
            out[name] = {
                "configured": True,
                "folders": [
                    {
                        "path": f.get("path"),
                        "accessible": f.get("accessible"),
                        "free_space": f.get("freeSpace"),
                    }
                    for f in folders
                ],
            }
        except Exception as e:  # noqa: BLE001 — best-effort diagnostics surface
            out[name] = {"configured": True, "folders": [], "error": safe_error(e)}
    return out


# ─── Mount detection (#130) ─────────────────────────────────────────


# Paths we ignore when scanning /proc/self/mountinfo — these are the
# container's own filesystems, never the user's media.
# nosec B108 — these are filter prefixes used to EXCLUDE container
# system mounts from media-detection results. We never read from or
# write to /tmp here; the literal exists so we can refuse to surface
# /tmp as a "media candidate" in the onboarding wizard.
_SKIP_MOUNT_PREFIXES = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/tmp",  # nosec B108
    "/etc/",
    "/var/log",
    "/usr/",
    "/lib",
    "/bin",
    "/sbin",
    "/.",
    "/boot",
)
# Mount source types that are NEVER the user's media volume.
_SKIP_FS_TYPES = {
    "overlay",
    "tmpfs",
    "proc",
    "sysfs",
    "devpts",
    "cgroup",
    "cgroup2",
    "mqueue",
    "ramfs",
    "pstore",
    "bpf",
    "tracefs",
    "debugfs",
    "securityfs",
    "configfs",
    "fusectl",
    "autofs",
    "rpc_pipefs",
}


@router.get("/onboarding/detect-mounts")
def detect_mounts() -> dict[str, Any]:
    """Scan /proc/self/mountinfo for bind-mounted media candidates.

    Inside a docker container, every `-v /host/path:/container/path`
    line in compose surfaces here as a real mount. We filter to plausible
    media-volume targets (under common roots) and return them ranked by
    how-media-like they look so the wizard's paths step can offer them
    as one-click options instead of forcing the user to type the path.

    Heuristics (in priority order):
      1. mountpoint under /media or /library — explicit media intent.
      2. mountpoint under /data — common for arr-stack media volumes.
      3. mountpoint under /mnt — less explicit but often where mounts land.
      4. anything else gets dropped — we don't want to suggest /app or /tmp.

    Read-only when not available (non-Linux, missing /proc): returns
    {available: false, reason: ...} so the wizard knows to hide the
    auto-detect button.
    """
    mountinfo_path = "/proc/self/mountinfo"
    if not os.path.exists(mountinfo_path):
        return {
            "available": False,
            "reason": f"{mountinfo_path} not present (non-Linux or restricted container)",
            "candidates": [],
        }

    candidates: list[dict[str, Any]] = []
    try:
        with open(mountinfo_path, encoding="utf-8") as f:
            for line in f:
                # Format: ID PARENT MAJ:MIN ROOT MOUNTPOINT OPTIONS ... - FSTYPE SOURCE SUPER_OPTS
                # We need fields 4 (mountpoint), 8 (after ' - '), and the FS type.
                parts = line.strip().split(" ")
                if len(parts) < 7:
                    continue
                try:
                    mountpoint = parts[4]
                    dash_idx = parts.index("-")
                    fs_type = parts[dash_idx + 1] if dash_idx + 1 < len(parts) else None
                    source = parts[dash_idx + 2] if dash_idx + 2 < len(parts) else None
                except (ValueError, IndexError):
                    continue
                if fs_type in _SKIP_FS_TYPES:
                    continue
                if any(mountpoint.startswith(p) for p in _SKIP_MOUNT_PREFIXES):
                    continue
                if mountpoint in ("/", "/etc/hostname", "/etc/hosts", "/etc/resolv.conf"):
                    continue
                # Heuristic priority
                if mountpoint.startswith("/media") or mountpoint.startswith("/library"):
                    priority = 0
                elif mountpoint.startswith("/data"):
                    priority = 1
                elif mountpoint.startswith("/mnt"):
                    priority = 2
                else:
                    continue
                # Probe the mount: exists? has children?
                try:
                    p = Path(mountpoint)
                    if not p.is_dir():
                        continue
                    top_entries = sorted(
                        [e.name for e in p.iterdir() if not e.name.startswith(".")],
                    )[:5]
                    item_count = sum(1 for _ in p.iterdir())
                except (PermissionError, OSError):
                    top_entries = []
                    item_count = None
                candidates.append(
                    {
                        "path": mountpoint,
                        "fs_type": fs_type,
                        "source": source,
                        "priority": priority,
                        "top_entries": top_entries,
                        "item_count": item_count,
                    }
                )
    except OSError as e:
        return {
            "available": False,
            "reason": f"could not read {mountinfo_path}: {safe_error(e)}",
            "candidates": [],
        }

    # Sort by priority + then "looks more like a media root" (has subdirs).
    candidates.sort(
        key=lambda c: (
            c["priority"],
            -(c["item_count"] or 0),
            c["path"],
        )
    )

    return {
        "available": True,
        "candidates": candidates,
    }


# ─── Probe paths ────────────────────────────────────────────────────


@router.post("/onboarding/probe-paths")
def probe_paths(body: ProbePathsRequest, request: Request) -> dict[str, Any]:
    """Validate the user's media root: exists, is a directory,
    contains video files. Returns a sample listing the wizard can
    show to the user as confirmation ('3 of 1,247 items shown')."""
    root = Path(body.media_root)
    if not root.exists():
        return {"ok": False, "error": f"path does not exist: {root}"}
    if not root.is_dir():
        return {"ok": False, "error": f"not a directory: {root}"}

    from ..paths import VIDEO_EXTS

    samples: list[str] = []
    total = 0
    try:
        for p in root.iterdir():
            total += 1
            if p.is_dir():
                samples.append(f"📁 {p.name}/")
            elif p.suffix.lower() in VIDEO_EXTS:
                samples.append(f"🎬 {p.name}")
            else:
                samples.append(f"📄 {p.name}")
            if len(samples) >= 5:
                break
    except PermissionError as e:
        return {"ok": False, "error": f"permission denied reading {root}: {safe_error(e)}"}

    return {
        "ok": True,
        "sample_count": len(samples),
        "total_top_level": total,
        "samples": samples,
        "media_root": str(root),
    }


# ─── First walk ─────────────────────────────────────────────────────


@router.post("/onboarding/first-walk")
async def first_walk(request: Request) -> dict[str, Any]:
    """Kick off the post-wizard probe walk against the configured media
    roots. Foreground (Overseerr pattern) so the dashboard shows real
    data on first paint instead of an empty state.

    Also PERSISTS the chosen probe_roots onto the coverage_walk schedule
    so that every future scheduled walk includes the ffprobe step. Without
    this hand-off the cache built during onboarding would slowly go stale
    as new episodes arrive — and the "skip embedded EN" filter would have
    no fresh data to consult. (See: this was the original-subarr behavior
    that got lost in translation in the v1.0 rebuild.)
    """
    return await _kick_first_walk(request.app.state)


@router.get("/onboarding/probe-root-suggestions")
async def probe_root_suggestions() -> dict[str, Any]:
    """#546: the folders that exist under the library root, so the First walk
    step offers real names instead of `TV, Movies`."""
    import asyncio

    return {"roots": await asyncio.to_thread(suggest_probe_roots)}


async def _kick_first_walk(app_state) -> dict[str, Any]:
    """Resolve probe_roots, persist them onto the coverage_walk schedule, and
    start the walks. Shared by the /first-walk endpoint and the #202 auto-kick on
    setup completion."""
    walker = app_state.probe_walker
    state = app_state.onboarding.get()
    # #546: no hard-coded `TV, Movies`. With nothing chosen, offer the folders
    # that exist; either way persist and walk only roots that resolve.
    roots_raw = state.progress.get("probe_roots") or suggest_probe_roots()
    cleaned = [
        r.strip() if r.strip().startswith("@") else r.strip().strip("/") for r in roots_raw if r and r.strip()
    ]
    roots: list[str] = []
    skipped_roots: list[dict[str, str]] = []
    for r in cleaned:
        c = check_probe_root(r)
        if c["ok"]:
            roots.append(r)
        else:
            skipped_roots.append({"root": r, "reason": c["reason"]})
            log.warning("first-walk: skipping probe root %r: %s", r, c["reason"])

    # 1. Persist roots onto the schedule so ongoing walks ffprobe too.
    persist_error: str | None = None
    try:
        # Store as comma-separated string per schedule_store schema.
        app_state.schedule.update_schedule("coverage_walk", probe_roots=",".join(roots))
        log.info("first-walk: persisted probe_roots=%s onto coverage_walk schedule", roots)
    except Exception as e:
        # Don't fail the walk if persistence fails — log it, surface it
        # in the response so the wizard can flag.
        persist_error = safe_error(e)
        log.warning("first-walk: schedule probe_roots persist failed: %s", e)

    # 2. Fire the foreground walk for first-paint coverage data.
    walks: list[dict[str, Any]] = []
    for root in roots:
        try:
            w = await walker.start_walk(root)
            walks.append({"walk_id": w.id, "root": w.root})
        except Exception as e:
            log.warning("first-walk start failed for %s: %s", root, e)
            walks.append({"root": root, "error": safe_error(e)})
    return {
        "walks": walks,
        "schedule_probe_roots": roots,
        "skipped_roots": skipped_roots,
        "schedule_persisted": persist_error is None,
        **({"schedule_persist_error": persist_error} if persist_error else {}),
    }


# Coverage sources — a walk is only worth auto-kicking when one of these is wired.
_ARR_SERVICES = ("bazarr", "sonarr", "radarr")


async def _maybe_auto_first_walk(app_state) -> None:
    """#202: on the FIRST setup completion, auto-kick the first walk so the user
    lands on a populated dashboard instead of an empty one — but only when there
    is coverage to compute (an arr configured) and no walk has run yet (don't
    duplicate a manual wizard walk). Best-effort: never raises into /complete."""
    try:
        bundle = getattr(app_state, "integrations", None)
        arr_configured = bool(bundle) and any(
            getattr(getattr(bundle, name, None), "is_configured", lambda: False)() for name in _ARR_SERVICES
        )
        if not arr_configured:
            log.info("auto-first-walk skipped: no arr configured")
            return
        scans = getattr(app_state, "scans", None)
        if scans is not None and scans.count_since(0.0) > 0:
            log.info("auto-first-walk skipped: a scan already exists")
            return
        result = await _kick_first_walk(app_state)
        log.info("auto-first-walk kicked on setup completion: roots=%s", result.get("schedule_probe_roots"))
    except Exception as e:  # noqa: BLE001 — a walk-kick failure must never break completion
        log.warning("auto-first-walk failed (best-effort): %s", e)


# ─── Internal: flush wizard progress to settings ────────────────────


def _apply_progress_to_settings(progress: dict[str, Any]) -> None:
    """Write the wizard's collected values into the running Settings
    instance so the rest of the app picks them up without a restart.

    NOTE: this is a runtime patch — restarting the container reloads
    from env vars. v1.x adds a config-file persistence layer; for v1.0
    we rely on the user pinning their env vars in compose after the
    wizard finishes (the wizard's final step shows a copy-paste
    snippet of the values they entered)."""
    from ..config import (
        INSTANCE_DEFINING_FIELDS,
        LIBRARY_DEFINING_FIELDS,
        env_is_set,
        rebuild_instances,
        rebuild_libraries,
        settings,
    )

    mapping = {
        "media_root": ("media_root", Path),
        "arr_path_prefix": ("arr_path_prefix", str),
        "bazarr_url": ("bazarr_url", str),
        "bazarr_api_key": ("bazarr_api_key", str),
        "sonarr_url": ("sonarr_url", str),
        "sonarr_api_key": ("sonarr_api_key", str),
        "radarr_url": ("radarr_url", str),
        "radarr_api_key": ("radarr_api_key", str),
        "tautulli_url": ("tautulli_url", str),
        "tautulli_api_key": ("tautulli_api_key", str),
        "subgen_url": ("subgen_url", str),
        "ollama_url": ("ollama_url", str),
        "ollama_model": ("ollama_model", str),
    }
    libs_dirty = False
    instances_dirty = False
    for src_key, (settings_attr, coerce) in mapping.items():
        if src_key in progress and progress[src_key]:
            # Clobber guard: an env-set field is the operator's
            # authoritative config. Do NOT overwrite it from stored wizard
            # progress (stale/auto-detected progress clobbering an env-set
            # value is the bug that broke subgen on dev). Fields not set via
            # env still apply from the wizard (the primary first-run path).
            # Trade-off: a wizard edit to an env-set field won't take effect
            # live — env wins until the operator updates env + restarts.
            if env_is_set(settings_attr):
                log.debug("clobber-guard: kept env-set %s (ignored wizard value)", settings_attr)
                continue
            try:
                # Settings is a frozen dataclass — plain setattr raises
                # FrozenInstanceError. object.__setattr__ bypasses the
                # freeze for this deliberate runtime patch.
                value = coerce(progress[src_key])
                if settings_attr == "subgen_url":
                    from .. import subgen_workers

                    saved_workers = subgen_workers.load_workers()[0]
                    worker = subgen_workers.primary_url_clash(value, saved_workers)
                    if worker is not None:
                        log.warning(
                            "settings flush: subgen_url %r is already used by worker %r; not applied",
                            value,
                            worker.name,
                        )
                        continue
                object.__setattr__(settings, settings_attr, value)
                if settings_attr in LIBRARY_DEFINING_FIELDS:
                    libs_dirty = True
                if settings_attr in INSTANCE_DEFINING_FIELDS:
                    instances_dirty = True
            except Exception as e:
                log.warning("settings flush: %s=%r failed: %s", settings_attr, progress[src_key], e)
                continue
            # Config-loss fix (field report): persist the wizard value below env so
            # a UI-configured integration survives a restart. The original only
            # patched the running Settings (the v1.0 docstring above assumed the
            # operator would pin env vars), so wizard-only users silently lost
            # their arr/plex/bazarr creds on the next container recreate. SEPARATE
            # + best-effort: a persist failure must NEVER undo the live apply above.
            try:
                from .. import config_store

                config_store.save_override(settings_attr, value)
            except Exception as e:
                log.warning("settings persist: %s failed: %s", settings_attr, e)

    # #285: a flushed media_root / arr_path_prefix changes the scalars
    # libraries[0] is derived from — re-derive the library list so path
    # resolution doesn't silently run on a stale default library until restart.
    if libs_dirty:
        rebuild_libraries(settings)
    # #161: a flushed sonarr/radarr/bazarr url or api_key changes the scalars
    # instance 0 is derived from — re-derive settings.instances so the rebuilt
    # IntegrationBundle talks to the new credentials, not stale ones until
    # restart. (Pre-#161 the bundle read the live scalars directly; the instance
    # list must be refreshed to preserve that behaviour.)
    if instances_dirty:
        rebuild_instances(settings)


async def _rebuild_runtime_clients(state, reprobe: bool = True) -> None:
    """Rebuild the integration clients on app.state after the wizard's
    values land in Settings, so the running app talks to the newly
    configured services without a restart.

    The long-lived background loops (Scheduler, CompletionWatcher,
    ScanRunner, coverage refresh) resolve their clients through providers
    that read app.state, so swapping the instances here is enough — no
    loop teardown required. The HTTP routers already read app.state per
    request.

    reprobe=False skips the subgen capability re-probe (keeps unit tests
    hermetic; the app calls with the default).
    """
    from ..coverage_engine import IntegrationBundle
    from ..subgen_client import SubgenClient
    from ..integrations.llm import build_llm_client
    from ..subgen_pool import SubgenPool, make_client_factory

    old_integrations = getattr(state, "integrations", None)
    old_subgen = getattr(state, "subgen", None)
    old_llm = getattr(state, "llm", None)

    # Construct fresh clients — they read the now-updated Settings.
    state.integrations = IntegrationBundle()
    registry = getattr(state, "subgen_workers", None)
    if registry is not None:
        registry.reload()
        state.subgen = SubgenPool(
            registry.workers,
            health=state.worker_health,
            generations=getattr(state, "subgen_generations", None),
            client_factory=make_client_factory(SubgenClient),
        )
    else:
        state.subgen = SubgenClient()
    state.llm = build_llm_client()

    if reprobe:
        try:
            state.subgen_caps = await state.subgen.probe_capabilities()
        except Exception as e:
            log.warning("live-reload: subgen caps re-probe failed: %s", e)

    # Close the old clients after the swap so nothing routes to them.
    for old in (old_integrations, old_subgen, old_llm):
        if old is None:
            continue
        try:
            await old.aclose()
        except Exception as e:
            log.debug("live-reload: closing old client failed: %s", e)
