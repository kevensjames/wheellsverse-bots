#!/usr/bin/env python3
"""
core/api.py
─────────────────────────────────────────────────────────────────────────────
WheellsVerse Production API — FastAPI backend.
Serves the web dashboard + REST endpoints for all bot operations.
─────────────────────────────────────────────────────────────────────────────
"""

import asyncio
import hmac
import json
import logging
import logging.handlers
import os
import re
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

ROOT = Path(__file__).parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))

# Initialize Sentry as early as possible (no-op if SENTRY_DSN unset)
try:
    from core.sentry_init import init_sentry
    init_sentry()
except Exception:
    pass


def _resolve_git_sha() -> str:
    """
    Short git SHA for the running deployment. Resolved at import time.

    Tries in order:
      1. GIT_SHA env var (set explicitly per deploy via `railway variables --set`)
      2. RAILWAY_GIT_COMMIT_SHA (auto-injected for GitHub-integrated services)
      3. /app/GIT_SHA file (baked at image build by deploy script)
      4. `git rev-parse --short HEAD` for local dev (.railwayignore excludes .git/)
      5. 'unknown'
    """
    for env_name in ("GIT_SHA", "RAILWAY_GIT_COMMIT_SHA"):
        sha = os.getenv(env_name, "").strip()
        if sha:
            return sha[:7]
    sha_file = ROOT / "GIT_SHA"
    if sha_file.exists():
        try:
            return sha_file.read_text().strip()[:7] or "unknown"
        except Exception:
            pass
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return out.decode("utf-8", errors="replace").strip() or "unknown"
    except Exception:
        return "unknown"


_GIT_SHA = _resolve_git_sha()

# ─── Structured log rotation ──────────────────────────────────────────────────

LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(exist_ok=True)

def _setup_logging():
    """Configure rotating file handlers for persistent structured logs."""
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # System-wide rotating log (10 MB × 5 backups)
    sys_handler = logging.handlers.RotatingFileHandler(
        LOGS_DIR / "system.log",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    sys_handler.setFormatter(fmt)
    root_logger.addHandler(sys_handler)

    # Errors-only log for quick triage
    err_handler = logging.handlers.RotatingFileHandler(
        LOGS_DIR / "errors.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    err_handler.setLevel(logging.ERROR)
    err_handler.setFormatter(fmt)
    root_logger.addHandler(err_handler)

    # Console (WARNING+ only so uvicorn stays clean)
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.WARNING)
    console_handler.setFormatter(fmt)
    root_logger.addHandler(console_handler)

_setup_logging()

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("api")

from core import webhook_auth as _wa

# ─── API Key Auth ─────────────────────────────────────────────────────────────

_API_KEY = os.getenv("API_KEY", "").strip()
_APP_ENV = os.getenv("APP_ENV", "").strip()

# Environments where running without an API key is a legitimate developer convenience. Everything
# else — including an unset or unrecognised APP_ENV — is treated as hosted and fails closed.
_DEV_ENVS = frozenset({"development", "local", "dev", "test"})

AUTH_OK = "OK"                      # a key is configured; normal policy applies
AUTH_DEV_OPEN = "DEV_OPEN"          # no key, but the environment DECLARES itself local
AUTH_MISCONFIGURED = "MISCONFIGURED"  # no key in a hosted (or unknown) environment — refuse everything


def auth_config_state() -> tuple[str, str]:
    """Is this process's authentication configuration usable? The ONE place that is decided.

    WHY THIS EXISTS. Both gates used to begin `if not _API_KEY: return`, so an unset API_KEY opened
    the entire owner /api/* surface and every protected /admin JSON route — silently, with no log and
    nothing an operator could observe. `_API_KEY` is read once at import, so it is a whole-process
    property fixed at boot: a redeploy or a rotation that leaves the variable briefly unset un-gates
    the admin surface for the life of the process. App A is deployed by CLI upload with hand-managed
    variables, which is exactly where a variable goes missing.

    "No credential is configured" is not a reason to trust everyone. It is a reason to trust no one.

    Local development stays workable, but only when the environment SAYS it is local. It is never
    inferred from the missing secret itself — a missing secret is the failure being defended against,
    so it cannot also be the evidence that defending is unnecessary. An unset or unrecognised APP_ENV
    is therefore hosted: guessing "probably local" is how a production box ends up open.
    """
    if _API_KEY:
        return AUTH_OK, "API_KEY is configured"
    env = (_APP_ENV or "").strip().lower()
    if env in _DEV_ENVS:
        return AUTH_DEV_OPEN, f"no API_KEY, and APP_ENV={env!r} declares a local environment"
    return AUTH_MISCONFIGURED, (
        f"no API_KEY configured and APP_ENV={_APP_ENV or '(unset)'!r} is not a declared local "
        "environment — refusing all protected requests")


def _auth_config_allows_open_access() -> bool:
    """True only for a declared local environment with no key. Fails CLOSED on ANY error.

    A guard that opens when its own check raises is not a guard, so this never propagates an
    exception and never defaults to permissive."""
    try:
        state, _ = auth_config_state()
    except Exception:                                  # noqa: BLE001
        return False
    return state == AUTH_DEV_OPEN

# ── Unified operator session (merge Phase P2). Default OFF. Defined here so both
#    verify_api_key and api_key_middleware below can reference it. When the flag
#    is off, _session_owner_ok() is always False and query-param api_key is still
#    accepted (legacy) — so /api auth is byte-identical to before. When ON, a
#    valid signed wv_session cookie authenticates, and ?api_key= is REJECTED
#    (cookie auth replaces the C1 URL-secret-leak vector). App A + App B share
#    SESSION_SIGNING_SECRET so one login authenticates both. Router install
#    happens after `app` is created (see below). ──────────────────────────────
from core.operator_session_web import (  # noqa: E402
    SessionConfig as _SessionConfig,
    install_operator_session as _install_operator_session,
    principal_for_request as _principal_for_request,
    resolve_api_key as _resolve_api_key,
)

_OPERATOR_SESSION_CFG = _SessionConfig(
    enabled=os.getenv("OPERATOR_SESSION_ENABLED", "false").strip().lower()
    in ("1", "true", "yes", "on"),
    owner_key=(_API_KEY or None),
    admin_token=(os.getenv("ADMIN_TOKEN", "").strip() or None),
    session_secret=(os.getenv("SESSION_SIGNING_SECRET", "").strip() or None),
    secure_cookies=(os.getenv("APP_ENV", "production").strip().lower()
                    not in ("dev", "development", "local", "test")),
)


# ─── CSRF: a cookie is presented by the browser, not by the user ──────────────────────────────────
#
# Owner-only closed the anonymous hole. It does not close this one: a session cookie is attached on
# the basis of the DESTINATION, so another site can make the owner's own browser issue an authorised
# request. Two things people expect to prevent that, and do not:
#
#   SameSite=Lax  blocks cross-SITE cookie sending on unsafe methods, where "site" is the registrable
#                 domain. It stops evil.com -> app.wheellsverse.com. It does NOT stop
#                 kai.wheellsverse.com -> app.wheellsverse.com, which is cross-ORIGIN but same-SITE.
#                 Every wheellsverse.com subdomain sits inside the boundary Lax draws.
#   CORS          does not stop state change at all. A cross-origin POST with a form or text/plain
#                 body is a "simple request": the browser sends it and withholds only the RESPONSE.
#                 By the time CORS blocks the read, the product is published.
#
# So an unsafe request authenticated BY COOKIE must come from an origin this app already trusts for
# credentialed CORS. The allowlist is CORS_ORIGINS — the same list, so the two cannot drift into
# disagreeing about who is trusted — plus the app's own origin, derived per-request because App A is
# served on several hostnames. Deriving self-origin from the request is safe against the threat being
# modelled: a foreign page cannot set the Host header, only the browser can.
#
# The machine path is deliberately exempt. Setting X-API-Key forces a CORS preflight that an attacker
# cannot satisfy, so a header credential cannot be attached by a foreign page and carries no CSRF
# risk. Cookie = browser = checked; header = machine = not. That distinction is Principal.source.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

# Populated in two steps because the CORS allowlist this defaults to is configured ~700 lines
# below, while the guard that consumes it is needed here. An explicit CSRF_TRUSTED_ORIGINS wins and
# is complete on its own; otherwise _bind_csrf_origins() adopts CORS_ORIGINS once it exists. The
# value is read at call time, never captured, so the later binding takes effect and a test can
# substitute it.
_CSRF_TRUSTED_ORIGINS = frozenset(
    _o.strip().rstrip("/").lower()
    for _o in os.getenv("CSRF_TRUSTED_ORIGINS", "").split(",") if _o.strip()
)


def _origin_of(url: str):
    """scheme://host[:port] of an absolute URL, lowercased, or None if it is not one.

    urlsplit is used rather than string surgery because the hostile inputs here are precisely the
    ones hand-parsing gets wrong: "https://trusted@evil.com" (userinfo), "https://evil.com/https://
    trusted" (path), and "https://trusted.evil.com" (suffix). A prefix or substring comparison
    accepts all three. This is the same defect as the startswith() route matching that caused the
    incident these guards exist for, in a different field.
    """
    try:
        from urllib.parse import urlsplit
        u = urlsplit((url or "").strip())
        if not u.scheme or not u.hostname:
            return None
        netloc = u.hostname.lower()
        if u.port:
            netloc = f"{netloc}:{u.port}"
        return f"{u.scheme.lower()}://{netloc}"
    except Exception:
        return None


def _trusted_origin_ok(method: str, origin, referer, allowed) -> bool:
    """Whether an unsafe request's provenance is a trusted origin. Pure, so it can be tested below
    the framework — the layer where the last two surviving mutants were hiding."""
    if (method or "").upper() in _SAFE_METHODS:
        return True
    # "null" is a real Origin value (sandboxed iframe, data: URL, some redirect chains), not an
    # absent one. _origin_of returns None for it, and the fall-through below must NOT then treat it
    # as "no Origin header was sent" — so it is rejected explicitly before the fallback.
    if origin is not None and origin.strip() != "":
        return _origin_of(origin) in allowed
    if referer is not None and referer.strip() != "":
        return _origin_of(referer) in allowed
    return False        # no provenance at all: fail closed


def _csrf_required_for(source: str, method: str) -> bool:
    """The cookie is the browser path and is checked; a header credential is the machine path and
    is not. Principal.source is "session" only for the cookie."""
    return source == "session" and (method or "").upper() not in _SAFE_METHODS


def _csrf_ok(request) -> bool:
    """Same-origin check for a cookie-authenticated unsafe request."""
    self_origin = _origin_of(
        f"{request.headers.get('x-forwarded-proto') or request.url.scheme}://"
        f"{request.headers.get('x-forwarded-host') or request.url.netloc}"
    )
    allowed = set(_CSRF_TRUSTED_ORIGINS)
    if self_origin:
        allowed.add(self_origin)
    return _trusted_origin_ok(request.method,
                              request.headers.get("origin"),
                              request.headers.get("referer"),
                              allowed)


def _ws_owner_ok(websocket) -> bool:
    """Owner gate for a WebSocket handshake. Must be called BEFORE accept().

    api_key_middleware is registered as @app.middleware("http"), and Starlette's BaseHTTPMiddleware
    only wraps scopes of type "http" — every other scope passes straight through untouched. So a
    WebSocket handshake never reaches the gate that protects the rest of /api/, and any route added
    with @router.websocket is unauthenticated by default and silently so.

    Two accepted identities, matching the HTTP rules exactly so the two cannot drift:

      X-API-Key    the machine path. A browser cannot set custom headers on a WebSocket handshake at
                   all, so this can only come from a non-browser client and carries no cross-origin
                   risk — the origin check does not apply to it.
      wv_session   the browser path, and it needs the origin check. A WebSocket handshake is NOT
                   subject to CORS, so nothing stops a foreign page opening one; the cookie is
                   attached because the browser decides on the destination. That is cross-site
                   WebSocket hijacking, and Origin is the defence. It reuses _csrf_ok's allowlist so
                   there is one answer to "who do we trust" rather than two.
    """
    try:
        key = websocket.headers.get("x-api-key")
        if key and _API_KEY and hmac.compare_digest(key, _API_KEY):
            return True
        if not _OPERATOR_SESSION_CFG.enabled:
            return False
        from core.operator_session import ROLE_OWNER
        p = _principal_for_request(websocket, _OPERATOR_SESSION_CFG)
        if p is None or p.role != ROLE_OWNER:
            return False
        # Same allowlist as the HTTP guard. A handshake carries no method, so it is treated as
        # unsafe: there is no read-only WebSocket.
        allowed = set(_CSRF_TRUSTED_ORIGINS)
        self_origin = _origin_of(
            f"{websocket.headers.get('x-forwarded-proto') or websocket.url.scheme.replace('ws', 'http')}://"
            f"{websocket.headers.get('x-forwarded-host') or websocket.url.netloc}"
        )
        if self_origin:
            allowed.add(self_origin)
        origin = websocket.headers.get("origin")
        return _origin_of(origin) in allowed if origin else False
    except Exception:
        return False


def _session_owner_ok(request) -> bool:
    """True iff the unified session is enabled AND the request carries an
    OWNER-authority principal (cookie or legacy header). The /api/ admin surface
    is owner-only — the successor to the pre-merge owner API_KEY — so an
    operator/viewer session (role != owner) must NOT pass it. This is authZ, not
    just authN: presence of a valid principal is insufficient. Fail-closed."""
    if not _OPERATOR_SESSION_CFG.enabled:
        return False
    try:
        from core.operator_session import ROLE_OWNER
        p = _principal_for_request(request, _OPERATOR_SESSION_CFG)
        if p is None or p.role != ROLE_OWNER:
            return False
        # A cookie proves the browser, not the intent. For an unsafe method it authenticates only
        # from an origin we trust; otherwise this falls through to 401 like any other bad credential.
        if _csrf_required_for(p.source, request.method) and not _csrf_ok(request):
            return False
        return True
    except Exception:
        return False

# ─── Webhook provider authentication ──────────────────────────────────────────────────────────────
# Four receivers accepted anything anyone sent them. They are in _PUBLIC_PATHS by design — a provider
# cannot hold our API key — so authentication has to come from the provider's own mechanism, and for
# these four it did not come at all. core/webhook_auth.py holds the verifiers; this is the one place
# that turns an outcome into a response, so the four handlers cannot drift apart on what a refusal
# means. UNAVAILABLE is 503 and never 401: our misconfiguration must not be reported as the caller's
# lack of permission, or it hides in the logs as ordinary noise.
def _webhook_gate(outcome: str, reason: str, provider: str):
    if outcome == _wa.OK:
        return None
    if outcome == _wa.UNAVAILABLE:
        logger.error("webhook %s refused: %s (%s)", provider, outcome, reason)
        raise HTTPException(status_code=503, detail=_wa.UNAVAILABLE)
    # Everything else is the caller's problem. The reason is logged, never returned: telling a
    # forger which check failed is free help.
    logger.warning("webhook %s refused: %s (%s)", provider, outcome, reason)
    raise HTTPException(status_code=403, detail="invalid signature")


async def _webhook_body(request: Request) -> bytes:
    """The raw bytes, read once. Signatures cover exactly what was sent — re-serialising parsed JSON
    changes key order, spacing and unicode escaping, and the HMAC no longer matches."""
    return await request.body()


# Public paths that never require auth
_PUBLIC_PATHS = {"/", "/landing", "/api/health", "/api/overview", "/api/lead", "/favicon.ico",
                  # Legal pages — publicly accessible, no auth required
                  "/terms", "/terms.html", "/privacy", "/privacy.html", "/disclaimer", "/store",
                  # Public site pages
                  "/login", "/signup", "/pricing", "/narai",
                  "/subscribe/success", "/subscribe/cancelled", "/insider",
                  "/api/v2/narai/telegram/subscription/checkout",
                  "/api/v2/narai/insider/lead",
                  "/api/v2/narai/discord/status",
                  "/api/v2/narai/spend",
                  # Second Brain Inbox / Toodle
                  "/api/inbox", "/api/inbox/brain-dump", "/api/inbox/digest", "/api/inbox/search",
                  "/second-brain-inbox", "/admin/second-brain-inbox", "/user/second-brain-inbox",
                  # NarAI user API (auth handled per-endpoint via Bearer token)
                 "/api/narai/chat", "/api/narai/conversations", "/api/narai/profile",
                 "/api/narai/memory",
                 "/api/auth/login", "/api/telegram/webhook", "/api/whatsapp/webhook",
                 "/api/stripe/webhook", "/api/beehiiv/webhook",
                 "/api/wordpress/oauth-callback", "/api/wordpress/oauth-url",
                 "/api/canva/oauth-callback", "/api/canva/oauth-url",
                 "/api/nexora/status", 
                 # Holding OS read-only stat shims (App B probes these to self-update those entities)
                 "/api/siteboost/stats", "/api/wmos/stats",
                 # NarAI autopilot — dashboard-only, protected by same-origin
                 "/api/narai-autopilot/status", 
                 "/api/narai-autopilot/log",
                 "/api/narai-autopilot/queue", 
                 # QC + Factory dashboard endpoints
                 "/api/qc/stats", "/api/qc/results", 
                 "/api/factory/alltime", "/api/factory/status", 
                 "/api/narai/memory/stats", "/api/narai/memory/search",
                 "/api/narai/memory/context",
                 # NEXORA platform — auth + public creator endpoints are their own auth
                 "/api/nx/register", "/api/nx/login", "/api/nx/logout", "/api/nx/stripe-webhook",
                 "/api/nx/fan/register", "/api/nx/fan/login", "/api/nx/fan/logout",
                 # Sol ROSCA platform — public pages
                 "/sol", "/sol/app", "/sol/admin",
                 # Public landing-page endpoints (no auth, rate-limited internally)
                 "/api/public/chat", "/api/public/crypto"}

# Shopify dashboard endpoints — all served by the same-origin dashboard, no extra auth
for _p in [
    "/api/shopify/status", "/api/shopify/orders",
    "/api/shopify/customers", "/api/shopify/webhooks/status", "/api/shopify/webhook",
    "/api/shopify/oauth-url", "/api/shopify/callback",
    
    # Agent Workforce
    
    "/api/shopify/agents/status", 
    "/api/shopify/agents/logs",
    # Media Engine
    
    # Store Intelligence
    "/api/shopify/intelligence/status",
]:
    _PUBLIC_PATHS.add(_p)

async def verify_api_key(request: Request):
    """
    Optional API key guard.
    Set API_KEY in .env to enable. If not set, all requests pass through.
    Dashboard always passes (it's served from the same origin with the key embedded).
    """
    # INCIDENT FOLLOW-UP: this used to be `if not _API_KEY: return`, which opened the whole owner
    # /api/* surface whenever the variable was missing. Absence of a credential now opens nothing
    # outside a DECLARED local environment; see auth_config_state().
    if not _API_KEY:
        if _auth_config_allows_open_access():
            return                       # declared local development only
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

    path = request.url.path
    # NEXORA platform uses its own Bearer token auth — never block these with API key
    if (path in _PUBLIC_PATHS or not path.startswith("/api/")
            or _public_rule_for(path, request.method) is not None):
        return  # Public route — decided by the ONE rule table, never by a character prefix

    key = _resolve_api_key(request, _OPERATOR_SESSION_CFG)
    if not key or not hmac.compare_digest(key, _API_KEY):
        # Flag-gated: a valid unified session cookie authenticates too. Inert
        # (always False) while OPERATOR_SESSION_ENABLED is off.
        if not _session_owner_ok(request):
            raise HTTPException(status_code=401, detail="Invalid or missing API key")


def owner_request_ok(request) -> bool:
    """verify_api_key's owner decision as a yes or no, for a route api_key_middleware leaves public
    because it carries its own auth: the NarAI briefing (narai/api/routes/briefing.py) under
    /api/v2/narai requires a NarAI token, and puts in the daily numbers board's lines (the owner's
    revenue) only when this is also True. The owner is the X-API-Key header equal to API_KEY, or an
    owner session (_session_owner_ok, with the CSRF origin check on an unsafe method). With API_KEY
    unset only a declared local environment passes, as in verify_api_key. No other owner rule: this
    reuses the helpers above. Fails closed."""
    try:
        if not _API_KEY:
            return _auth_config_allows_open_access()
        key = _resolve_api_key(request, _OPERATOR_SESSION_CFG)
        if key and hmac.compare_digest(key, _API_KEY):
            return True
        return _session_owner_ok(request)
    except Exception:                                  # noqa: BLE001
        return False


def require_admin_json(request: Request) -> None:
    """Owner gate for ADMINISTRATIVE JSON served under /admin/.

    Why these were anonymous: verify_api_key returns early for any path that does not start with
    "/api/", so the entire /admin/*.json surface was exempt by construction, not by decision.

    What they carry: the system inventory with internal routes, repository names and per-system deploy
    state; provider wiring flags, host telemetry, fleet counts and the running build SHA; and the
    capability catalogue with risk tiers and restricted entries. That is operational, provider,
    deployment and security information. None of the three has a documented public purpose or a
    reviewed public-safe schema, so each now requires the same authority as the rest of the operator
    surface: a valid owner API key OR an owner-role session. Fail closed.

    Deliberately NOT applied to /openapi.json — assessed separately; it carries route shapes, not data.
    """
    # Same correction as verify_api_key: a missing API_KEY is a misconfiguration, not permission.
    # Both gates consult the one decision so they cannot drift apart.
    if not _API_KEY:
        if _auth_config_allows_open_access():
            return                       # declared local development only
        raise HTTPException(status_code=401, detail="owner authentication required")
    key = _resolve_api_key(request, _OPERATOR_SESSION_CFG)
    if key and hmac.compare_digest(key, _API_KEY):
        return
    if _session_owner_ok(request):
        return
    # A signed, server-minted RELEASE VERIFIER token may READ this data. That is the whole point of the
    # role: automated verification must be able to read protected admin surfaces WITHOUT holding a
    # credential that can act. Without this, a verifier is refused at App A's door and the role is
    # unusable for its stated purpose — which is what the PR #70 browser matrix caught.
    # The token grants READ only; every consequential route is gated separately by require_can_act,
    # and a verifier principal is refused there with 403.
    if _release_verifier_ok(request):
        return
    raise HTTPException(status_code=401, detail="owner authentication required")


def _release_verifier_ok(request: Request) -> bool:
    """True iff the request carries a VALID signed verifier token. Fails closed on every path.

    Verified with the same signing secret as the session, so a caller cannot forge one. Read-only by
    construction: this function is consulted only by require_admin_json."""
    try:
        from app.services.holding.verifier_role import _verify_verifier_token, VERIFIER_HEADER
    except Exception:
        try:
            import sys as _sys
            _sys.path.insert(0, str(ROOT / "backend"))
            from app.services.holding.verifier_role import _verify_verifier_token, VERIFIER_HEADER
        except Exception:
            return False
    try:
        # The verifier's OWN secret, never the owner session secret: minting a verifier identity must
        # not imply the ability to mint an owner session.
        secret = os.getenv("RELEASE_VERIFIER_SIGNING_SECRET", "").strip()
        if not secret:
            return False
        tok = request.headers.get(VERIFIER_HEADER) or ""
        return _verify_verifier_token(tok, secret=secret) is not None
    except Exception:
        return False


# ─── Global state ─────────────────────────────────────────────────────────────

_orchestrator = None
_pipeline_engine = None
_scheduler = None
_command_interpreter = None
_log_buffer: deque = deque(maxlen=500)
_server_start = time.time()


def _add_log(msg: str, level: str = "INFO"):
    _log_buffer.append({
        "time": datetime.now().strftime("%H:%M:%S"),
        "level": level,
        "message": msg,
        "ts": time.time(),
    })


def _get_orch():
    global _orchestrator
    if _orchestrator is None:
        from core.orchestrator import get_orchestrator
        _orchestrator = get_orchestrator()
    return _orchestrator


def _get_pipeline():
    global _pipeline_engine
    if _pipeline_engine is None:
        from core.pipeline import PipelineEngine
        _pipeline_engine = PipelineEngine(_get_orch())
    return _pipeline_engine


def _get_scheduler():
    global _scheduler
    if _scheduler is None:
        from core.scheduler import BotScheduler
        _scheduler = BotScheduler(_get_orch())
        _scheduler.register_all()
    return _scheduler


def _get_cmd():
    global _command_interpreter
    if _command_interpreter is None:
        from core.command import CommandInterpreter
        _command_interpreter = CommandInterpreter()
    return _command_interpreter


# ─── FastAPI App ───────────────────────────────────────────────────────────────

from contextlib import asynccontextmanager
import inspect as _inspect

# Deferred startup/shutdown handlers — populated at module-import time by
# optional-feature blocks below (e.g. NarAI v2 db init, briefing scheduler,
# promo scheduler, Discord bot). Each handler runs inside the lifespan
# context, wrapped in its own try/except so one failure cannot block boot.
# Documented startup order (CRITICAL):
#   0. start_board_scheduler — the board's jobs; registered first, depends on nothing below
#   1. _v2_init_db  — initialises chromadb-backed state used by schedulers
#   2. start_briefing_scheduler  — depends on (1)
#   3. start_promo_scheduler     — depends on (1)
#   4. _spawn_discord            — background asyncio task, no DB dep
# Shutdown runs in reverse-registration order.
_DEFERRED_STARTUP_HANDLERS: list = []
_DEFERRED_SHUTDOWN_HANDLERS: list = []


def _register_startup(fn):
    """Register a deferred startup handler that the lifespan will invoke."""
    _DEFERRED_STARTUP_HANDLERS.append(fn)
    return fn


def _register_shutdown(fn):
    """Register a deferred shutdown handler that the lifespan will invoke."""
    _DEFERRED_SHUTDOWN_HANDLERS.append(fn)
    return fn


@asynccontextmanager
async def _lifespan(application: FastAPI):
    # ── FAST startup: yield immediately so Railway health check passes ────────
    # All heavy init (loading 70 bots, schedulers, engines) runs in a background
    # thread AFTER uvicorn is already accepting requests.
    import threading as _ls_th
    import time as _ls_time

    # Job queue MUST start on uvicorn's event loop — not a new one in a thread.
    # Creating a new loop and closing it kills the workers (RuntimeError: loop closed).
    try:
        from core.job_queue import get_queue
        await get_queue().start()
        _add_log("Async job queue started", "INFO")
    except Exception as _jq_err:
        _add_log(f"Job queue start failed: {_jq_err}", "WARNING")

    # ── Deferred startup handlers (registered by optional-feature blocks) ────
    # Iterated in documented order: db init → schedulers → background tasks.
    # Each handler wrapped in its own try/except so one failure can't block
    # boot — matches the existing fail-soft pattern used throughout this file.
    for _handler in list(_DEFERRED_STARTUP_HANDLERS):
        _name = getattr(_handler, "__name__", repr(_handler))
        try:
            _result = _handler()
            if _inspect.isawaitable(_result):
                await _result
            _add_log(f"Startup hook {_name} OK", "INFO")
        except Exception as _hook_err:
            logger.warning(f"startup hook {_name} failed: {_hook_err}")
            _add_log(f"Startup hook {_name} failed: {_hook_err}", "WARNING")

    def _lifespan_bg():
        _ls_time.sleep(3)  # brief pause, then start loading
        _add_log("Background startup: loading bots and schedulers...", "INFO")

        # Auto-start scheduler so bots run on their cron schedules
        try:
            sched = _get_scheduler()
            sched.start(blocking=False)
            _add_log("Scheduler auto-started on server boot", "INFO")
        except Exception as _e:
            _add_log(f"Scheduler auto-start failed: {_e}", "WARNING")

        _add_log("Auto-post schedules disabled — manual posting only", "INFO")

        # NarAI hourly diagnostic
        try:
            import schedule as _schedN
            def _narai_hourly():
                try:
                    narai = _get_narai()
                    if narai:
                        narai.execute(action="diagnostic")
                        _add_log("NarAI: hourly diagnostic complete", "INFO")
                except Exception as _eN:
                    _add_log(f"NarAI hourly diagnostic failed: {_eN}", "WARNING")
            _schedN.every().hour.do(_narai_hourly)
            _ls_th.Thread(target=_narai_hourly, daemon=True).start()
            _add_log("NarAI: hourly diagnostic scheduled", "INFO")
        except Exception as _eN:
            _add_log(f"NarAI schedule setup failed: {_eN}", "WARNING")

        # NarAI Social Blast: daily 09:15
        try:
            import schedule as _schedNB
            def _narai_blast():
                try:
                    narai = _get_narai()
                    if narai:
                        result = narai.execute(action="social_blast")
                        _add_log(f"NarAI social blast complete: {list(result.get('results',{}).keys())}", "INFO")
                except Exception as _eNB:
                    _add_log(f"NarAI social blast failed: {_eNB}", "WARNING")
            _schedNB.every().day.at("09:15").do(lambda: _ls_th.Thread(target=_narai_blast, daemon=True).start())
            _add_log("NarAI social blast scheduled: daily 09:15", "INFO")
        except Exception as _e:
            _add_log(f"NarAI blast schedule failed: {_e}", "WARNING")

        # NarAI Inbox Handler: every 30 min
        try:
            import schedule as _schedNI
            def _narai_inbox():
                try:
                    narai = _get_narai()
                    if narai:
                        result = narai.execute(action="handle_inbox", platform="all")
                        replied = result.get("replied", 0)
                        if replied:
                            _add_log(f"NarAI replied to {replied} comments/messages", "INFO")
                except Exception as _eNI:
                    _add_log(f"NarAI inbox failed: {_eNI}", "WARNING")
            _schedNI.every(30).minutes.do(lambda: _ls_th.Thread(target=_narai_inbox, daemon=True).start())
            _add_log("NarAI inbox handler scheduled: every 30min", "INFO")
        except Exception as _e:
            _add_log(f"NarAI inbox schedule failed: {_e}", "WARNING")

        # Video Creator: daily at 11:00
        try:
            import schedule as _schedV
            def _run_video_creator():
                try:
                    orch = _get_orch()
                    result = orch.run_bot("specialized/90_video_creator")
                    _add_log(f"Video creator complete: {result.get('status', 'done')}", "INFO")
                except Exception as _eV:
                    _add_log(f"Video creator failed: {_eV}", "ERROR")
            _schedV.every().day.at("11:00").do(lambda: _ls_th.Thread(target=_run_video_creator, daemon=True).start())
            _add_log("Video creator scheduled: daily 11:00", "INFO")
        except Exception as _e:
            _add_log(f"Video creator schedule failed: {_e}", "WARNING")

        # Revenue Pipeline: daily at 08:30
        try:
            import schedule as _schedR
            def _run_revenue_pipeline():
                try:
                    pe = _get_pipeline()
                    result = pe.run_pipeline("full_revenue_blast")
                    published = result.get("completed", 0)
                    _add_log(f"Revenue pipeline complete — {published} bots ran", "INFO")
                    try:
                        from core.telegram import notify
                        notify(f"💰 <b>Revenue Pipeline Complete</b>\n📊 Bots ran: {published}\n⏰ {__import__('datetime').datetime.now().strftime('%H:%M')}")
                    except Exception:
                        pass
                except Exception as _eR:
                    _add_log(f"Revenue pipeline failed: {_eR}", "ERROR")
            _schedR.every().day.at("08:30").do(lambda: _ls_th.Thread(target=_run_revenue_pipeline, daemon=True).start())
            _add_log("Revenue pipeline scheduled: daily 08:30", "INFO")
        except Exception as _e:
            _add_log(f"Revenue pipeline schedule failed: {_e}", "WARNING")

        # SEO Daily Pipeline: 06:30
        try:
            import schedule as _schedS
            def _run_seo_pipeline():
                try:
                    pe = _get_pipeline()
                    pe.run_pipeline("seo_daily")
                    _add_log("SEO daily pipeline complete", "INFO")
                except Exception as _eS:
                    _add_log(f"SEO pipeline failed: {_eS}", "ERROR")
            _schedS.every().day.at("06:30").do(lambda: _ls_th.Thread(target=_run_seo_pipeline, daemon=True).start())
            _add_log("SEO daily pipeline scheduled: 06:30", "INFO")
        except Exception as _e:
            _add_log(f"SEO pipeline schedule failed: {_e}", "WARNING")

        # Social Domination Pipeline: 3× per day
        try:
            import schedule as _schedSD
            def _run_social_pipeline():
                try:
                    pe = _get_pipeline()
                    pe.run_pipeline("social_domination")
                    _add_log("Social domination pipeline complete", "INFO")
                except Exception as _eSD:
                    _add_log(f"Social pipeline failed: {_eSD}", "ERROR")
            _schedSD.every().day.at("09:00").do(lambda: _ls_th.Thread(target=_run_social_pipeline, daemon=True).start())
            _schedSD.every().day.at("14:00").do(lambda: _ls_th.Thread(target=_run_social_pipeline, daemon=True).start())
            _schedSD.every().day.at("19:00").do(lambda: _ls_th.Thread(target=_run_social_pipeline, daemon=True).start())
            _add_log("Social domination pipeline scheduled: 09:00, 14:00, 19:00", "INFO")
        except Exception as _e:
            _add_log(f"Social pipeline schedule failed: {_e}", "WARNING")

        # Bot 77 — AI Tools Affiliate: daily article + push to Shopify blog
        # Generates a fresh affiliate-tagged article each morning. Cost ~$0.05/run
        # in OpenAI credits. Compounding SEO play: each article ranks for its
        # niche over time and earns Amazon commissions via the embedded
        # AFFILIATE_AMAZON_TAG (wheellsverse-20).
        try:
            import schedule as _schedAff
            import sys as _sys, importlib as _importlib
            from pathlib import Path as _Path
            def _run_affiliate_daily():
                try:
                    bot_dir = _Path("/app/bots/specialized/77_ai_tools_affiliate_bot")
                    if str(bot_dir) not in _sys.path: _sys.path.insert(0, str(bot_dir))
                    if "bot" in _sys.modules: _importlib.reload(_sys.modules["bot"])
                    from bot import AiToolsAffiliateBotBot   # type: ignore
                    bot = AiToolsAffiliateBotBot()
                    # bypass revenue gate by calling .run() directly
                    result = bot.run(category=None)  # picks a random topic
                    _add_log(f"Bot 77 daily: {result.get('file', '?')}", "INFO")
                except Exception as _eAff:
                    _add_log(f"Bot 77 daily run failed: {_eAff}", "ERROR")
            _schedAff.every().day.at("07:30").do(lambda: _ls_th.Thread(target=_run_affiliate_daily, daemon=True).start())
            _add_log("Bot 77 affiliate scheduled: daily at 07:30", "INFO")
        except Exception as _e:
            _add_log(f"Bot 77 schedule failed: {_e}", "WARNING")

        # Affiliate Revenue Pipeline: 3× per day
        try:
            import schedule as _schedAR
            def _run_affiliate_pipeline():
                try:
                    pe = _get_pipeline()
                    pe.run_pipeline("affiliate_revenue")
                    _add_log("Affiliate revenue pipeline complete", "INFO")
                except Exception as _eAR:
                    _add_log(f"Affiliate pipeline failed: {_eAR}", "ERROR")
            _schedAR.every().day.at("10:00").do(lambda: _ls_th.Thread(target=_run_affiliate_pipeline, daemon=True).start())
            _schedAR.every().day.at("15:00").do(lambda: _ls_th.Thread(target=_run_affiliate_pipeline, daemon=True).start())
            _schedAR.every().day.at("20:00").do(lambda: _ls_th.Thread(target=_run_affiliate_pipeline, daemon=True).start())
            _add_log("Affiliate revenue pipeline scheduled: 10:00, 15:00, 20:00", "INFO")
        except Exception as _e:
            _add_log(f"Affiliate pipeline schedule failed: {_e}", "WARNING")

        # Telegram daily summary: 07:00
        try:
            import schedule as _sched4
            import asyncio as _asyncio2
            def _telegram_daily():
                try:
                    loop = _asyncio2.new_event_loop()
                    loop.run_until_complete(telegram_daily_alert())
                    loop.close()
                except Exception as _e2:
                    _add_log(f"Telegram daily alert failed: {_e2}", "ERROR")
            _sched4.every().day.at("07:00").do(_telegram_daily)
            _add_log("Telegram daily summary scheduled: 07:00 daily", "INFO")
        except Exception as _e:
            _add_log(f"Telegram schedule setup failed: {_e}", "WARNING")

        # WhatsApp scheduled messages — check every minute
        try:
            import schedule as _schedWA
            def _wa_scheduler_tick():
                try:
                    from core.whatsapp import get_client
                    wa = get_client()
                    if not wa.is_configured():
                        return
                    now = datetime.now()
                    items = _load_wa_schedule()
                    changed = False
                    for item in items:
                        if item.get("status") != "pending":
                            continue
                        try:
                            send_at = datetime.fromisoformat(item["send_at"])
                        except Exception:
                            continue
                        if now >= send_at:
                            message = item["message"]
                            if item.get("ai_compose"):
                                try:
                                    narai = _get_narai()
                                    if narai:
                                        label = item.get("label", "a friendly message")
                                        result = narai.ai(
                                            f"Write {label} (2-3 sentences, natural, no quotes).",
                                            max_tokens=100
                                        )
                                        if result:
                                            message = result
                                except Exception:
                                    pass
                            ok = wa.send_message(to=item["to"], text=message)
                            if ok:
                                _add_log(f"WhatsApp scheduled sent to {item['to']}: {message[:60]}", "INFO")
                                item["last_sent"] = now.isoformat()
                                if item["repeat"] == "daily":
                                    from datetime import timedelta
                                    next_dt = send_at + timedelta(days=1)
                                    item["send_at"] = next_dt.isoformat()
                                elif item["repeat"] == "weekly":
                                    from datetime import timedelta
                                    next_dt = send_at + timedelta(weeks=1)
                                    item["send_at"] = next_dt.isoformat()
                                else:
                                    item["status"] = "sent"
                                changed = True
                            else:
                                _add_log(f"WhatsApp scheduled FAILED to {item['to']}", "WARNING")
                    if changed:
                        _save_wa_schedule(items)
                except Exception as e:
                    logger.warning("WA scheduler tick error: %s", e)
            _schedWA.every(1).minutes.do(lambda: _ls_th.Thread(target=_wa_scheduler_tick, daemon=True).start())
            _add_log("WhatsApp message scheduler started: checks every minute", "INFO")
        except Exception as _e:
            _add_log(f"WhatsApp scheduler setup failed: {_e}", "WARNING")

        # ── NarAI Autopilot: Market Intel every Monday 01:00 ──────────────────
        try:
            import schedule as _schedMI
            def _weekly_market_intel():
                try:
                    _add_log("🔭 Weekly Market Intel scan starting (Monday 01:00)…", "INFO")
                    from core.market_intelligence import start_scan_background
                    session_id = start_scan_background()
                    _add_log(f"Market Intel scan started: {session_id}", "INFO")
                    # After scan completes, trigger autopilot if not already running
                    import threading as _mi_wait_th
                    def _wait_for_scan_then_autopilot():
                        import time as _t
                        from core.market_intelligence import get_status as _mi_status
                        max_wait = 3600  # 1 hour max
                        waited = 0
                        while waited < max_wait:
                            _t.sleep(30)
                            waited += 30
                            if not _mi_status().get("running"):
                                _add_log("Market Intel scan complete — saving to NarAI memory", "INFO")
                                break
                        # Save all intel to NarAI tiered memory
                        try:
                            from core.market_intelligence import _mi_load
                            from core.narai_memory_manager import save_market_intel
                            mi = _mi_load()
                            for plat, data in mi.get("platforms", {}).items():
                                if data:
                                    save_market_intel(plat, data)
                            _add_log(f"Market Intel saved to NarAI memory: {len(mi.get('platforms',{}))} platforms", "INFO")
                        except Exception as _em:
                            _add_log(f"Memory save after scan error: {_em}", "WARNING")
                    _mi_wait_th.Thread(target=_wait_for_scan_then_autopilot, daemon=True).start()
                except Exception as _eMI:
                    _add_log(f"Weekly market intel failed: {_eMI}", "ERROR")
            _schedMI.every().monday.at("01:00").do(
                lambda: __import__('threading').Thread(target=_weekly_market_intel, daemon=True).start()
            )
            _add_log("Market Intel scheduled: every Monday at 01:00", "INFO")
        except Exception as _e:
            _add_log(f"Market Intel schedule failed: {_e}", "WARNING")

        # ── NarAI Autopilot: Daily creation session at 01:30 ─────────────────
        try:
            import schedule as _schedAP
            def _daily_autopilot():
                try:
                    from core.narai_autopilot import start_autopilot_background, get_ap_status
                    status = get_ap_status()
                    if status.get("running"):
                        _add_log("Autopilot already running — skipping 01:30 trigger", "WARNING")
                        return
                    session_id = start_autopilot_background()
                    _add_log(f"🤖 NarAI Autopilot daily session started: {session_id}", "INFO")
                    try:
                        from core.narai_scheduler import mark_ran
                        mark_ran("narai_autopilot", "running")
                    except Exception:
                        pass
                    try:
                        from core.telegram import notify
                        notify("🤖 <b>NarAI Autopilot Started</b>\nDaily creation session beginning — social posts, 2 products per platform + Instagram & Facebook promotion incoming…")
                    except Exception:
                        pass
                except Exception as _eAP:
                    _add_log(f"Daily autopilot trigger failed: {_eAP}", "ERROR")
            _schedAP.every().day.at("01:30").do(
                lambda: __import__('threading').Thread(target=_daily_autopilot, daemon=True).start()
            )
            _add_log("NarAI Autopilot scheduled: daily at 01:30", "INFO")
        except Exception as _e:
            _add_log(f"Autopilot schedule failed: {_e}", "WARNING")

        # ── NarAI Daily Reels: 3× per day (Instagram + Facebook) ─────────────
        # Morning  10:00 — Power of AI (inspiring/cinematic)
        # Afternoon 15:00 — AI Trying to Be Human (comedy/cartoon)
        # Evening  20:00 — AI in Real Life Viral (punchy/cinematic)
        try:
            import schedule as _schedReel
            def _make_reel_job(slot_name):
                def _run():
                    try:
                        from core.narai_autopilot import start_reels_background
                        sid = start_reels_background(slot_name)
                        _add_log(f"🎬 Daily Reels [{slot_name}] started: {sid}", "INFO")
                        try:
                            from core.telegram import notify
                            slot_labels = {
                                "morning": "🌅 Power of AI",
                                "afternoon": "😂 AI Trying to Be Human",
                                "evening": "🔥 AI in Real Life Viral",
                            }
                            notify(f"🎬 <b>Daily Reel Starting</b>\n{slot_labels.get(slot_name, slot_name)}\nPosting to Instagram + Facebook…")
                        except Exception:
                            pass
                    except Exception as _eR:
                        _add_log(f"Daily Reels [{slot_name}] failed: {_eR}", "ERROR")
                return _run
            _schedReel.every().day.at("10:00").do(lambda: __import__('threading').Thread(target=_make_reel_job("morning"), daemon=True).start())
            _schedReel.every().day.at("15:00").do(lambda: __import__('threading').Thread(target=_make_reel_job("afternoon"), daemon=True).start())
            _schedReel.every().day.at("20:00").do(lambda: __import__('threading').Thread(target=_make_reel_job("evening"), daemon=True).start())
            _add_log("🎬 Daily Reels scheduled: 10:00 (AI Power), 15:00 (AI Comedy), 20:00 (AI Viral) → Instagram + Facebook", "INFO")
        except Exception as _e:
            _add_log(f"Daily Reels schedule failed: {_e}", "WARNING")

        _add_log("All background startup tasks complete", "INFO")

        # ── Master schedule runner — calls run_pending() every 30 seconds ────
        # All schedule jobs registered above (NarAI autopilot, reels, blast,
        # inbox, pipelines, market intel, WhatsApp, Telegram) share the same
        # global `schedule` module. This single loop drives ALL of them.
        try:
            import schedule as _master_sched
            import time as _master_time

            def _master_schedule_loop():
                _add_log("🕐 Master schedule loop started — all NarAI tasks now active", "INFO")
                while True:
                    try:
                        _master_sched.run_pending()
                    except Exception as _loop_err:
                        _add_log(f"Schedule loop error: {_loop_err}", "WARNING")
                    _master_time.sleep(30)

            _ls_th.Thread(
                target=_master_schedule_loop,
                daemon=True,
                name="narai-master-scheduler",
            ).start()
            _add_log("Master schedule loop running (30s tick)", "INFO")
        except Exception as _e:
            _add_log(f"Master schedule loop failed to start: {_e}", "ERROR")

    # Launch background init — DO NOT block here
    _ls_th.Thread(target=_lifespan_bg, daemon=True, name="lifespan-bg").start()
    _add_log("WheellsVerse API started — background init running", "INFO")

    yield
    # Shutdown — must not raise; any exception here causes "Application shutdown failed"

    # ── Deferred shutdown handlers — reverse-registration order ──────────────
    for _sh_handler in list(reversed(_DEFERRED_SHUTDOWN_HANDLERS)):
        _sh_name = getattr(_sh_handler, "__name__", repr(_sh_handler))
        try:
            _sh_result = _sh_handler()
            if _inspect.isawaitable(_sh_result):
                await _sh_result
        except Exception as _sh_err:
            logger.warning(f"shutdown hook {_sh_name} failed: {_sh_err}")
            _add_log(f"Shutdown hook {_sh_name} failed: {_sh_err}", "WARNING")

    try:
        from core.job_queue import get_queue
        await get_queue().stop()
    except Exception as _stop_err:
        _add_log(f"JobQueue stop error (non-fatal): {_stop_err}", "WARNING")
    if _scheduler:
        try:
            _scheduler.stop()
        except Exception:
            pass

app = FastAPI(
    title="WheellsVerse Bot Ecosystem",
    version="2.0.0",
    description="70 Autonomous AI Bots — Production Control API",
    lifespan=_lifespan,
)


# ── Validation errors must never reflect the submitted body (security) ────────────────────────────
# FastAPI's DEFAULT RequestValidationError handler serialises exc.errors(), and every entry carries an
# "input" key holding THE VALUE THE CALLER SUBMITTED. On /admin/session/login that means a malformed
# body echoes the operator credential straight back to the caller. That is not theoretical: it is
# exactly how a staging owner key reached an assistant transcript and had to be rotated. The route
# handler was always careful ("never echoed back"), but a validation error is raised BEFORE the handler
# runs, so the handler's care never applied.
# This strips "input" and "ctx" (which can also carry submitted values) from every validation error,
# app-wide. Callers still learn WHICH field was wrong and why, which is all they need to fix a request.
def _install_safe_validation_handler(fastapi_app) -> None:
    from fastapi.encoders import jsonable_encoder
    from fastapi.exceptions import RequestValidationError
    from fastapi.responses import JSONResponse
    from starlette.requests import Request as _Rq

    async def _handler(request: "_Rq", exc: RequestValidationError):
        safe = []
        for err in exc.errors():
            e = {k: v for k, v in err.items() if k not in ("input", "ctx", "url")}
            safe.append(e)
        return JSONResponse(status_code=422, content=jsonable_encoder({"detail": safe}))

    fastapi_app.add_exception_handler(RequestValidationError, _handler)

_install_safe_validation_handler(app)

_DEFAULT_CORS_ORIGINS = [
    "https://app.wheellsverse.com",
    "https://wheellsverse.com",
    "https://www.wheellsverse.com",
    "http://localhost:5050",
    "http://localhost:5173",
    "http://127.0.0.1:5050",
]
_cors_origins_env = os.getenv("CORS_ORIGINS", "")
_cors_origins = (
    [o.strip() for o in _cors_origins_env.split(",") if o.strip()]
    if _cors_origins_env
    else _DEFAULT_CORS_ORIGINS
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-NarAI-Text", "X-NarAI-Mood", "X-NarAI-Emoji", "X-NarAI-Energy",
                    "Content-Length", "Content-Type"],
)

# Step two of the CSRF allowlist (declared above): with no explicit CSRF_TRUSTED_ORIGINS, the origins
# already trusted to make credentialed cross-origin requests are exactly the origins trusted to make
# cookie-authenticated state changes. Sourcing both from one list means they cannot drift apart and
# quietly disagree about who is trusted.
if not _CSRF_TRUSTED_ORIGINS:
    _CSRF_TRUSTED_ORIGINS = frozenset(
        o.strip().rstrip("/").lower() for o in _cors_origins if o and o.strip()
    )
logger.info("CSRF trusted origins: %d configured", len(_CSRF_TRUSTED_ORIGINS))


# ─── Static mount: composed social images ──────────────────────────────────
# Meta Graph API needs a public HTTPS URL it can fetch when posting photos to
# Instagram/Facebook. core.social_image writes JPEGs into outputs/social_images/
# and core.social_image.upload_to_public_url builds a /social-media/<file> URL
# that resolves through this mount.
from fastapi.staticfiles import StaticFiles as _StaticFiles
_social_img_dir = ROOT / "outputs" / "social_images"
_social_img_dir.mkdir(parents=True, exist_ok=True)
app.mount("/social-media", _StaticFiles(directory=str(_social_img_dir)), name="social-media")


# ─── Rate Limiting ─────────────────────────────────────────────────────────
from collections import defaultdict
import time as _time

_rate_limit_store: dict = defaultdict(list)
_RATE_LIMIT_REQUESTS = 100   # max requests
_RATE_LIMIT_WINDOW   = 60    # per 60 seconds

@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Simple in-memory rate limiter per IP."""
    # Skip rate limiting for static files and health
    if request.url.path in ("/api/health", "/") or not request.url.path.startswith("/api/"):
        return await call_next(request)

    client_ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "unknown").split(",")[0].strip()
    now = _time.time()
    window_start = now - _RATE_LIMIT_WINDOW

    # Clean old entries; remove IP entirely when empty to prevent unbounded growth
    hits = [t for t in _rate_limit_store[client_ip] if t > window_start]
    if hits:
        _rate_limit_store[client_ip] = hits
    else:
        _rate_limit_store.pop(client_ip, None)
        hits = []

    if len(hits) >= _RATE_LIMIT_REQUESTS:
        return JSONResponse({"error": "Rate limit exceeded. Try again later."}, status_code=429)

    _rate_limit_store[client_ip].append(now)
    return await call_next(request)


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Add security headers to all responses and prevent CDN/browser caching."""
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    # HSTS — force HTTPS for the whole apex + subdomains for a year.
    # Safe to apply globally because the prod surface is HTTPS-only.
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # CSP — admin/dashboard surfaces use inline JS+CSS, Google Fonts, and Shopify's
    # image CDN. Restrict to those origins + same-origin; keep 'unsafe-inline' for
    # the dashboard's inline scripts/styles (removing it would require a full
    # refactor; tracked as TODO). Scope to admin/dashboard so public marketing
    # pages remain untouched.
    path = request.url.path
    if path.startswith("/admin") or path.startswith("/dashboard"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: https: blob:; "
            "connect-src 'self' https: wss:; "
            "frame-src 'self' https:; "
            "frame-ancestors 'self'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
    # Prevent Fastly/CDN from caching API responses (especially 404s)
    if path.startswith("/api/") or path in ("/", "/landing"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Surrogate-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
    return response


# Install the unified operator-session routes (config + helpers defined up near
# _API_KEY). No-op while OPERATOR_SESSION_ENABLED is off.
_install_operator_session(app, _OPERATOR_SESSION_CFG)

# ── KAI bridge (merge Phase P3): same-origin reverse proxy /admin/kai/* → App B
#    (the governed KAI brain). Default OFF (fails closed with 404). Fixed
#    upstream from env only — no host from the request, no SSRF. ──────────────
from core.kai_bridge import (  # noqa: E402
    BridgeConfig as _BridgeConfig,
    install_kai_bridge as _install_kai_bridge,
)

_install_kai_bridge(app, _BridgeConfig(
    enabled=os.getenv("KAI_BRIDGE_ENABLED", "false").strip().lower()
    in ("1", "true", "yes", "on"),
    upstream=os.getenv("KAI_UPSTREAM_URL", "").strip(),
    session=_OPERATOR_SESSION_CFG,
))

# Merge Phase P6: the admin command bar routes to the governed KAI brain (via the
# bridge) instead of App A NarAI when this flag is on. Default OFF.
_KAI_COMMAND_BAR_GOVERNED = os.getenv("KAI_COMMAND_BAR_GOVERNED", "false").strip().lower() \
    in ("1", "true", "yes", "on")


@app.get("/admin/ui-config", include_in_schema=False)
async def admin_ui_config():
    """Non-secret UI feature flags the admin frontend reads to pick behavior
    (e.g. whether the KAI command bar posts to the governed brain). Booleans
    only — never secrets, tokens, or upstream URLs."""
    return {
        "operator_session_enabled": _OPERATOR_SESSION_CFG.enabled,
        "kai_bridge_enabled": os.getenv("KAI_BRIDGE_ENABLED", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        "kai_command_bar_governed": _KAI_COMMAND_BAR_GOVERNED,
    }


# KAI Presence (merge P11/P12): the single frontend provider (orb + drawer +
# governed streaming client) any admin page includes. Static, no secrets — auth
# happens on the /admin/kai/* calls it makes via the session cookie. Served here
# because frontend/admin JS/CSS has no static mount. NOT under /admin/kai/ so it
# never collides with the bridge's /admin/kai/{path} routes.
@app.get("/admin/kai-presence.js", include_in_schema=False)
def _kai_presence_js():
    from fastapi.responses import FileResponse
    p = ROOT / "frontend" / "admin" / "kai-presence.js"
    return FileResponse(p, media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=60, must-revalidate"})


@app.get("/admin/holding", include_in_schema=False)
def _admin_holding_page():
    # Read-only Holding Operations view. Fetches owner-gated data through the bridge
    # (/admin/kai/holding/*); degrades gracefully when the feature is off.
    from fastapi.responses import FileResponse
    p = ROOT / "frontend" / "admin" / "holding.html"
    return FileResponse(p, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/admin/computer-ops", include_in_schema=False)
def _admin_computer_ops_page(request: Request):
    # KAI Computer Operations. A SEPARATE page from the GET-only capability catalog:
    # an execution surface must never be something a read-only catalog turns into.
    # Its data comes through the owner-gated /admin/kai/computer-operations bridge
    # prefix, so the page degrades to explicit NOT AUTHORISED / FEATURE DISABLED
    # markers rather than rendering anything when the feature is off.
    # Owner-gated at the page, not only at its data. The shell holds no records, but an
    # anonymous fetch would still disclose the feature's existence and its control
    # vocabulary. _session_owner_ok is the same owner check the /api surface uses here,
    # so this introduces no second notion of "owner".
    from fastapi.responses import FileResponse, JSONResponse
    if not _session_owner_ok(request):
        return JSONResponse(status_code=403, content={"error": "owner access required"})
    p = ROOT / "frontend" / "admin" / "computer-ops.html"
    return FileResponse(p, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/admin/kai-presence.css", include_in_schema=False)
def _kai_presence_css():
    from fastapi.responses import FileResponse
    p = ROOT / "frontend" / "admin" / "kai-presence.css"
    return FileResponse(p, media_type="text/css",
                        headers={"Cache-Control": "public, max-age=60, must-revalidate"})


# ── KAI Adaptive Mission Nexus (feat/kai-mission-nexus) — buildless ES assets.
#    Served at /admin/kai-nexus*.{css,js}; the page is /admin/mission-nexus.
#    Allowlisted (no traversal); static; no secrets; no new auth/brain.
_NEXUS_APP_MIME = {
    "kai-nexus.css": "text/css",
    "kai-nexus.js": "text/javascript",
    "kai-nexus-procedure.js": "text/javascript",
    "kai-nexus-systems.js": "text/javascript",
    "kai-nexus-agents.js": "text/javascript",
    "kai-nexus-intel.js": "text/javascript",
    "kai-nexus-security.js": "text/javascript",
    "kai-nexus-memory.js": "text/javascript",
    "kai-nexus-pulse.js": "text/javascript",
    "kai-nexus-embodiment.js": "text/javascript",
    "kai-viseme-mapper.js": "text/javascript",
    "kai-viseme-engine.js": "text/javascript",
    "kai-idle-life.js": "text/javascript",
    "kai-avatar-driver.js": "text/javascript",
    "kai-speech-chunker.js": "text/javascript",
    "kai-audio-queue.js": "text/javascript",
    "kai-tts-provider.js": "text/javascript",
    "kai-barge-in.js": "text/javascript",
    "kai-avatar-lab.js": "text/javascript",
    "kai-avatar-lab.css": "text/css",
    "kai-morph-registry.js": "text/javascript",
    "kai-glb-validator.js": "text/javascript",
    "kai-glb-renderer.js": "text/javascript",
    "kai-subtitles.js": "text/javascript",
    "kai-speech-input.js": "text/javascript",
    "kai-gesture.js": "text/javascript",          # Phase 8 §8/§94 camera+gesture layer (lazy-loaded by kai-presence.js; camera OFF by default)
    "kai-nexus-capabilities.js": "text/javascript",
    "kai-capability-catalog.json": "application/json",
}


def _serve_nexus_app_asset(name: str):
    from fastapi.responses import FileResponse
    mime = _NEXUS_APP_MIME.get(name)
    if not mime:
        raise HTTPException(status_code=404, detail="not found")
    p = ROOT / "frontend" / "admin" / name
    if not p.exists():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(p, media_type=mime, headers={"Cache-Control": "no-store"})


def _make_nexus_asset_route(_name: str):
    def _route():
        return _serve_nexus_app_asset(_name)
    return _route


for _nx_asset in _NEXUS_APP_MIME:
    app.add_api_route(f"/admin/{_nx_asset}", _make_nexus_asset_route(_nx_asset),
                      methods=["GET"], include_in_schema=False)


# Cinematic Nexus avatar assets (merge P13). Allowlisted — no traversal, no secret.
_NEXUS_ASSET_MIME = {"kai.jpg": "image/jpeg",
                     "kai-idle.mp4": "video/mp4", "kai-speak.mp4": "video/mp4"}


@app.get("/admin/nexus-assets/{name}", include_in_schema=False)
def _nexus_asset(name: str):
    from fastapi.responses import FileResponse
    mime = _NEXUS_ASSET_MIME.get(name)
    if not mime:
        raise HTTPException(status_code=404, detail="not found")
    p = ROOT / "frontend" / "admin" / "nexus-assets" / name
    if not p.exists():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(p, media_type=mime,
                        headers={"Cache-Control": "public, max-age=300"})


# ── KAI Capability Fabric — production status API + Capabilities view ──────────
#    Feature-flagged (default OFF → 404). The catalog is served from the SAME
#    CapabilityRegistry the fabric/tests use (not a hand-maintained frontend array),
#    with an HONEST runtime split: CLAUDE_LOCAL (this dev/session MCP state) vs
#    KAI_SERVER (the hosted production runtime — no adapters wired yet, so CATALOG_ONLY).
_CAPABILITY_FABRIC_ENABLED = os.getenv("KAI_CAPABILITY_FABRIC_ENABLED", "false").strip().lower() \
    in ("1", "true", "yes", "on")

# WHEELLSVERSE Command Center: when ON, GET /admin serves the unified holding-company
# flight deck (registry-driven). Default OFF → /admin behaves exactly as before
# (ceo.html), so a deploy is inert until the operator flips this one variable. The
# Command Center is always previewable at /admin/command regardless of the flag.
_COMMAND_CENTER_ENABLED = os.getenv("WHEELLSVERSE_COMMAND_CENTER", "false").strip().lower() \
    in ("1", "true", "yes", "on")
# Process boot time — the Command Center's uptime is REAL (this process), never faked.
_COMMAND_METRICS_START = time.time()

_CAP_FOUNDATION = {"context7", "playwright", "sequential-thinking", "filesystem", "github"}
_CAP_TYPE_GROUP = {
    "CODING_WORKER": "CODING WORKFORCE", "CODING_CLI": "CODING WORKFORCE",
    "CODING_IDE_ADAPTER": "CODING WORKFORCE", "CODING_CLOUD_AGENT": "CODING WORKFORCE",
    "KNOWLEDGE_PACK": "KNOWLEDGE", "AGENT_SKILL": "KNOWLEDGE",
    "MEMORY_PROVIDER": "MEMORY", "GEOSPATIAL_TOOL": "GEO", "MODEL_RUNTIME": "INFERENCE",
    "COLLABORATION_TOOL": "COLLABORATION", "WORKSPACE_ADAPTER": "COLLABORATION",
    "SECURITY_KNOWLEDGE_PACK": "SECURITY REFERENCE", "SECURITY_DATA_PACK": "SECURITY REFERENCE",
    "OSINT_RESOURCE_PACK": "OSINT", "SECURITY_ROUTER": "ACTIVE SECURITY",
    "SECURITY_EXECUTION_FRAMEWORK": "ADVERSARY EMULATION", "AGENT_BEHAVIOR_POLICY": "AGENT BEHAVIOR",
    "NATIVE_KAI_TOOL": "MEMORY",
}
# CLAUDE_LOCAL status per capability (this session's verified MCP reality)
_CAP_CLAUDE_LOCAL = {
    "context7": "CERTIFIED", "playwright": "CERTIFIED",
    "sequential-thinking": "CONNECTED", "filesystem": "CONNECTED", "claude-code": "AVAILABLE",
    "github": "AUTH_PENDING",
}


def _cap_group(m: dict) -> str:
    cid = m.get("id", "")
    if cid in _CAP_FOUNDATION:
        return "FOUNDATION"
    if cid == "appllama":
        return "MOBILE DESIGN"
    return _CAP_TYPE_GROUP.get(m.get("type", ""), "DEVELOPMENT")


def _cap_runtime(m: dict) -> dict:
    """§12 honest runtime split. KAI_SERVER has no wired adapters yet, so external caps are
    CATALOG_ONLY there even when CLAUDE_LOCAL is CERTIFIED — never show a single misleading badge."""
    kai_server = "AVAILABLE" if m.get("type") == "NATIVE_KAI_TOOL" else "CATALOG_ONLY"
    return {"claude_local": _CAP_CLAUDE_LOCAL.get(m.get("id", ""), "—"), "kai_server": kai_server}


def _capability_catalog() -> dict:
    from backend.app.services.capability.seed import seed_manifests  # lazy — pure module
    caps = []
    for man in seed_manifests():
        d = man.to_dict()
        prov = d.get("provenance", {}) or {}
        caps.append({
            "id": d["id"], "name": d["name"], "type": d["type"], "group": _cap_group(d),
            "availability": d["availability"], "certification": d["certification"],
            "activation": d["activation"], "risk_class": d["risk_class"],
            "security_tier": d.get("security_tier", 0),
            "automatic_activation_allowed": d.get("automatic_activation_allowed", True),
            "runtime": _cap_runtime(d), "capabilities": d["capabilities"], "triggers": d["triggers"],
            "dependencies": d["dependencies"], "conflicts": d["conflicts"],
            "permissions": d["permissions"], "notes": d["notes"],
            "provenance": {"upstream": prov.get("upstream", ""), "owner": prov.get("owner", ""),
                           "license": prov.get("license", ""), "ref": prov.get("ref", ""),
                           "verified": prov.get("verified", False)},
        })
    return {"version": "1", "generated": "2026-08-27", "source": "CapabilityRegistry",
            "count": len(caps), "capabilities": caps}


@app.get("/admin/capabilities", include_in_schema=False)
def _admin_capabilities(request: Request):
    if not _CAPABILITY_FABRIC_ENABLED:
        raise HTTPException(status_code=404, detail="capability fabric disabled")
    # HTML page for a browser; JSON for API clients (Accept: application/json)
    accept = request.headers.get("accept", "")
    if "application/json" in accept and "text/html" not in accept:
        from fastapi.responses import JSONResponse
        return JSONResponse(_capability_catalog(), headers={"Cache-Control": "no-store"})
    from fastapi.responses import FileResponse
    p = ROOT / "frontend" / "admin" / "kai-capabilities.html"
    if not p.exists():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(p, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/admin/capabilities.json", include_in_schema=False)
def _admin_capabilities_json(_auth: None = Depends(require_admin_json)):
    if not _CAPABILITY_FABRIC_ENABLED:
        raise HTTPException(status_code=404, detail="capability fabric disabled")
    from fastapi.responses import JSONResponse
    return JSONResponse(_capability_catalog(), headers={"Cache-Control": "no-store"})


@app.get("/admin/capabilities/{cap_id}", include_in_schema=False)
def _admin_capability_inspect(cap_id: str):
    if not _CAPABILITY_FABRIC_ENABLED:
        raise HTTPException(status_code=404, detail="capability fabric disabled")
    from fastapi.responses import JSONResponse
    for c in _capability_catalog()["capabilities"]:
        if c["id"] == cap_id:
            return JSONResponse(c, headers={"Cache-Control": "no-store"})   # no credentials by construction
    raise HTTPException(status_code=404, detail="unknown capability")


@app.get("/admin/registry.json", include_in_schema=False)
def _admin_registry_json(_auth: None = Depends(require_admin_json)):
    """Canonical WHEELLSVERSE registry — the single source of truth the Command
    Center renders. Structural truth only; carries NO secrets and no fabricated
    metric (UNAVAILABLE where there is no live probe). Always available."""
    from fastapi.responses import JSONResponse
    from backend.app.services.registry.catalog import registry_snapshot  # lazy, pure module
    # include_evidence=False: don't hand internal source file:line pointers to an
    # anonymous caller (the whole snapshot is secret-clean either way).
    return JSONResponse(registry_snapshot(include_evidence=False),
                        headers={"Cache-Control": "no-store"})


@app.get("/admin/command/metrics.json", include_in_schema=False)
def _admin_command_metrics(_auth: None = Depends(require_admin_json)):
    """Honest live-metrics aggregator for the Command Center. Assembles REAL data
    in-process (registry counts, capability count, bot-fleet size, this process's
    uptime). Anything without a wired live source is reported under `unavailable`
    with a reason — NEVER a fabricated number (directive §24). Carries no secret."""
    from fastapi.responses import JSONResponse
    from backend.app.services.registry.catalog import registry_snapshot
    reg = registry_snapshot(include_evidence=False)
    # REAL: bot fleet = actual bot.py files on disk
    try:
        fleet_total = len(list((ROOT / "bots").rglob("bot.py")))
    except Exception:
        fleet_total = None
    # REAL: live bot fleet state from the orchestrator (same source as /api/overview)
    fleet = None
    try:
        orch = _get_orch()
        names = orch.list_bots()
        st = [orch.bots[n].get_status() for n in names if n in orch.bots]
        running = sum(1 for s in st if s.get("status") == "running")
        failed = sum(1 for s in st if s.get("status") == "error")
        done = sum(1 for s in st if s.get("status") == "done")
        fleet = {"loaded": len(st), "running": running, "failed": failed, "done": done,
                 "idle": len(st) - running - failed - done,
                 "scheduler_running": bool(_scheduler and getattr(_scheduler, "_running", False))}
    except Exception:
        fleet = None
    # REAL: host telemetry (psutil, same as /api/health) — honest nulls if unavailable
    system = {"cpu_pct": None, "mem_pct": None, "platform": None}
    try:
        import psutil as _ps, platform as _pf
        system["cpu_pct"] = _ps.cpu_percent(interval=0.05)
        system["mem_pct"] = _ps.virtual_memory().percent
        system["platform"] = _pf.system()
    except Exception:
        pass
    # REAL: capability count (only when the fabric is enabled, else honest null)
    caps = None
    if _CAPABILITY_FABRIC_ENABLED:
        try:
            caps = _capability_catalog()["count"]
        except Exception:
            caps = None
    # REAL: honest portfolio scoreboard (revenue/MRR/users/leads/emails/conversion —
    # each tagged connected+source; leads/emails are file-backed so real even locally,
    # Stripe metrics real in prod). Never a fake 0 — unconnected surfaces report null.
    business = None
    try:
        from core.scoreboard import snapshot as _sb_snapshot
        business = _sb_snapshot()
    except Exception:
        business = None
    # REAL: provider connectivity — env var PRESENCE only (boolean, never the value/secret)
    def _cfg(*names):
        return any(bool(os.getenv(n, "").strip()) for n in names)
    providers = {
        "stripe": _cfg("STRIPE_SECRET_KEY", "STRIPE_API_KEY"),
        "dwolla": _cfg("DWOLLA_KEY", "DWOLLA_SECRET", "DWOLLA_APP_KEY"),
        "persona": _cfg("PERSONA_API_KEY"),
        "sendgrid": _cfg("SENDGRID_API_KEY"),
        "shopify": _cfg("SHOPIFY_ACCESS_TOKEN", "SHOPIFY_STORE"),
        "supabase": _cfg("SUPABASE_URL"),
        "openai": _cfg("OPENAI_API_KEY"),
        "anthropic": _cfg("ANTHROPIC_API_KEY"),
    }
    # Prefer the explicit app-level APP_ENV over Railway's environment NAME:
    # an isolated staging project's Railway env is often still named "production",
    # so RAILWAY_ENVIRONMENT would misreport. APP_ENV is the canonical, honest
    # source (unset in prod -> falls through to RAILWAY_ENVIRONMENT/"local").
    env = os.getenv("APP_ENV") or os.getenv("RAILWAY_ENVIRONMENT") or "local"
    return JSONResponse({
        "generated_unix": int(time.time()),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "env": env,                                                   # REAL deploy environment
        "providers": providers,                                       # REAL configured booleans (no secret)
        "uptime_seconds": int(time.time() - _COMMAND_METRICS_START),   # REAL (this process)
        "fleet_total": fleet_total,                                    # REAL (files on disk)
        "fleet": fleet,                                                # REAL (orchestrator) or null
        "system": system,                                             # REAL host cpu/mem or nulls
        "git_sha": (_GIT_SHA or "")[:12] or None,                     # REAL deploy commit
        "capabilities": caps,                                          # REAL or null (flag off)
        "business": business,                                         # REAL scoreboard (honest per-metric)
        "counts": reg["counts"],                                       # REAL structural (registry)
        # No live source wired yet — reported honestly, never invented.
        "unavailable": {
            "api_latency_ms": "no in-process probe wired",
            "db_ms": "App B database not reachable from App A",
            "redis_ms": "no probe wired",
            "per_startup_metrics": "live per-company metrics live in separate services",
            "activity_feed": "no event stream wired",
        },
    }, headers={"Cache-Control": "no-store"})


# ── PUBLIC ROUTE RULES ────────────────────────────────────────────────────────────────────────────
# INCIDENT FOLLOW-UP. This was a tuple of string prefixes tested with `path.startswith(...)`, and a
# prefix is not a path. The entry "/api/narai/run" therefore exempted every route whose path merely
# BEGINS with those characters — including POST /api/narai/run_bot, which nobody exempted on purpose
# and which runs a bot. Measured with the gate live, anonymously: run_bot returned 200 and the
# handler RAN (138 bots loaded, trigger attempted); /api/narai/revenue ran the revenue loop.
#
# A public exception is now an explicit rule with four fields that must each be decided deliberately:
#   path         exact, normalised, no trailing slash
#   methods      the HTTP methods this exception covers — never "all" by omission
#   descendants  whether children are included, and children means a "/" boundary, never a substring
#   purpose      why this is safe to expose, in words, so the next reader can re-judge it
#
# A rule for /api/narai/run cannot match /api/narai/run_bot. That is the whole point.
@dataclass(frozen=True)
class PublicRule:
    path: str
    methods: frozenset
    descendants: bool
    purpose: str


def _norm_path(path: str) -> str:
    """Normalise before matching, so a rewritten path cannot dodge or forge a rule.

    Collapses duplicate slashes, resolves . and .. segments, and drops a trailing slash. Percent
    escapes are NOT decoded: %2F is not a separator, and treating it as one is how a matcher is
    tricked into seeing a shorter path than the router will."""
    if not path:
        return "/"
    out = []
    for seg in path.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if out:
                out.pop()
            continue
        out.append(seg)
    return "/" + "/".join(out)


PUBLIC_API_RULES = (
    PublicRule("/api/nx", frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}), True,
               "Nexora platform: carries its own Bearer token auth, enforced inside the routers."),
    PublicRule("/api/qc", frozenset({"GET"}), True,
               "Quality-control READS the dashboard polls. GET-only: the old rule claimed these routes had \"their own token check\" and they do not — POST /api/qc/review was anonymous."),
    PublicRule("/api/factory", frozenset({"GET"}), True,
               "Factory pipeline READS. GET-only: the family's POST start/stop and DELETE reset were anonymous under the old rule, which claimed a token check that does not exist."),
    PublicRule("/api/narai-autopilot", frozenset({"GET"}), True,
               "NarAI autopilot READS only. The old rule said \"with its own auth\"; the handlers have none, so POST /start could publish to live social accounts anonymously."),
    PublicRule("/api/shopify-autopilot", frozenset({"GET"}), True,
               "Shopify autopilot READS. GET-only: start/stop/trend-scan had no auth."),
    PublicRule("/api/shopify", frozenset({"GET"}), True,
               "Shopify READS. GET-only: the multi-tenant routers do carry per-shop Bearer auth, but the single-tenant operator routes under the same prefix carry none — anonymous product create/update/DELETE and discount-code creation. Public POSTs (webhook, oauth) are exact entries."),
    PublicRule("/api/sa", frozenset({"GET"}), True,
               "Shopify-app dashboard READS. GET-only: /api/sa/start, /stop, /trend-scan and /setup-boutique had no signature verification despite the old rule claiming it."),
    PublicRule("/api/v2/narai", frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}), True,
               "NarAI v2 uses its own JWT auth on every route."),
    PublicRule("/api/narai/shopify", frozenset({"GET", "POST", "OPTIONS"}), True,
               "Multi-tenant Shopify under NarAI: own Bearer auth."),
    PublicRule("/api/google", frozenset({"GET", "POST", "OPTIONS"}), True,
               "Google OAuth flow: protected by state-based CSRF, must be reachable pre-session."),
    PublicRule("/api/store/download", frozenset({"GET"}), True,
               "Customer download links carry their own signed, expiring token."),

    # GET-only, EXACT path, no descendants. App B's holding entity_status probes this with a plain
    # urlopen and no credentials (backend/app/services/holding/entity_status.py), so it is a real
    # unauthenticated health consumer and cannot simply be gated. It is instead REDUCED to a bounded
    # status contract — see narai_core_status(). Internal mood/mind/skills/bot-inventory and the
    # integration-presence map are no longer served here, secret-free or not.
    PublicRule("/api/narai/status", frozenset({"GET"}), False,
               "Bounded liveness/status for the cross-app health probe; no internal state."),
)

# WITHDRAWN public exemptions, kept as the record rather than deleted:
#   /api/narai/run        POST — runs a full autonomous cycle. Never a customer endpoint.
#   /api/narai/revenue    POST — runs the revenue loop.
#   /api/store/redeliver  GET  — re-sends a paid order's files. An unauthenticated email-send action.
#   (/api/narai/run_bot was never intentionally public at all; the missing slash swept it in.)


# Paths that are NEVER public, whatever the tables say. A GET-only family rule keeps a dashboard's
# reads open, which is right until a "read" turns out to compute. GET /api/sa/trend-scan is
# documented as a "cached read", and on a cold cache run_trend_scan() performs the full scrape and
# LLM classification behind it — an anonymous GET that spends money. It was found by probing the
# running app, not by reading it: a source scan of the handler shows only an import and an await,
# because the cost is one call deeper. A comment can be wrong about a handler and a handler can be
# wrong about its callee, so this list is short and holds only paths whose behaviour was observed.
_NEVER_PUBLIC = frozenset({
    "/api/sa/trend-scan",                       # cold cache -> scrape + Anthropic classification
    "/api/shopify/intelligence/opportunities",  # same shape: cached read that computes when cold
})


def _public_rule_for(path: str, method: str):
    """The ONE matcher. Returns the PublicRule permitting this request, or None."""
    p = _norm_path(path)
    if p in _NEVER_PUBLIC:
        return None
    # Methods are compared EXACTLY, not upper-cased. HTTP verbs are uppercase by spec, and being
    # stricter than the router can only ever over-gate — a malformed `get` is refused rather than
    # silently promoted into a public rule. Leniency here would be a permission decision made by a
    # client's capitalisation.
    m = method or ""
    for rule in PUBLIC_API_RULES:
        if m not in rule.methods:
            continue
        if p == rule.path:
            return rule
        if rule.descendants and p.startswith(rule.path + "/"):
            return rule
    return None


@app.middleware("http")
async def api_key_middleware(request: Request, call_next):
    """Apply the API key guard to all /api/ routes except public ones.

    No longer "optional": when no key is configured this refuses protected /api routes unless the
    environment declares itself local. auth_config_state() is the single decision."""
    if not _API_KEY and not _auth_config_allows_open_access():
        path = request.url.path
        if (path.startswith("/api/") and path not in _PUBLIC_PATHS
                and _public_rule_for(path, request.method) is None):
            return JSONResponse({"error": "Unauthorized", "hint": "Set X-API-Key header"},
                                status_code=401)
    if _API_KEY:
        path = request.url.path
        # INCIDENT 2026-09-08 — "/api/narai/schedules" was an entry here, WITHOUT a trailing slash.
        # This tuple is tested with path.startswith(), so that one missing character exempted the
        # whole subtree: the read, the stats, PATCH /{id} (enable/disable, retime) and
        # POST /{id}/trigger (run a job now) were all anonymous on production. Every other entry
        # ends in "/" precisely so it cannot do this; a test now asserts that for all of them.
        # Removed. The scheduler falls under this middleware's owner check like any other /api route.
        if (path.startswith("/api/") and _public_rule_for(path, request.method) is None
                and path not in _PUBLIC_PATHS):
            key = _resolve_api_key(request, _OPERATOR_SESSION_CFG)
            if not key or not hmac.compare_digest(key, _API_KEY):
                # Flag-gated fallback: accept a valid unified session cookie in
                # place of the legacy key. _session_owner_ok() is always False while
                # OPERATOR_SESSION_ENABLED is off → unchanged 401 behavior.
                if not _session_owner_ok(request):
                    return JSONResponse(
                        {"error": "Unauthorized", "hint": "Set X-API-Key header"},
                        status_code=401,
                    )
    return await call_next(request)


# ─── Pydantic models ──────────────────────────────────────────────────────────

class CommandRequest(BaseModel):
    command: str

class BotRunRequest(BaseModel):
    kwargs: Dict[str, Any] = {}

class SettingUpdate(BaseModel):
    key: str
    value: str


# ─── Dashboard HTML ───────────────────────────────────────────────────────────

@app.get("/landing", response_class=HTMLResponse)
async def serve_landing():
    """Public landing page — AI + Finance signals capture."""
    lp_path = ROOT / "frontend" / "landing_page.html"
    if not lp_path.exists():
        return HTMLResponse(
            "<h1>Landing page not found. Expected: frontend/landing_page.html</h1>",
            status_code=500,
        )
    return HTMLResponse(lp_path.read_text(encoding="utf-8"))


# ─── Frontend helpers ─────────────────────────────────────────────────────────

_SUPABASE_URL  = os.getenv("SUPABASE_URL", "")
_SUPABASE_ANON = os.getenv("SUPABASE_ANON_KEY", "")


def _serve_frontend(filename: str, cache: bool = True) -> HTMLResponse:
    """Read and serve an HTML file from the frontend/ directory.
    Injects Supabase credentials into %%SUPABASE_URL%% / %%SUPABASE_ANON_KEY%% placeholders.
    """
    path = ROOT / "frontend" / filename
    if not path.exists():
        return HTMLResponse(f"<h1>{filename} not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # Inject Supabase public keys (safe — anon key is meant to be public)
    html = html.replace("'%%SUPABASE_URL%%'", f"'{_SUPABASE_URL}'")
    html = html.replace("'%%SUPABASE_ANON_KEY%%'", f"'{_SUPABASE_ANON}'")
    if filename.startswith("admin/"):
        html = _inject_kai_presence(html)
    headers = {"Cache-Control": "no-store, no-cache"} if not cache else {}
    return HTMLResponse(html, headers=headers)


def _inject_kai_presence(html: str) -> str:
    """KAI presence 'shared shell' (merge P11/P12/§2): give every admin operator
    page the same governed orb + drawer with no build step and no per-file editing.
    Idempotent — a no-op if the page already includes it. The orb authenticates via
    the operator session cookie on its /admin/kai/* calls, so it carries no secret."""
    if "kai-presence.js" in html:
        return html
    if "</head>" in html:
        html = html.replace(
            "</head>", '<link rel="stylesheet" href="/admin/kai-presence.css"></head>', 1)
    _pres = '<script type="module" src="/admin/kai-presence.js"></script>'
    return html.replace("</body>", _pres + "</body>", 1) if "</body>" in html else html + _pres


@app.get("/terms", response_class=HTMLResponse)
@app.get("/terms.html", response_class=HTMLResponse)
async def serve_terms():
    """Terms of Use — publicly accessible."""
    return _serve_frontend("terms.html")


@app.get("/privacy", response_class=HTMLResponse)
@app.get("/privacy.html", response_class=HTMLResponse)
async def serve_privacy():
    """Privacy Policy — publicly accessible."""
    return _serve_frontend("privacy.html")


@app.get("/disclaimer", response_class=HTMLResponse)
async def serve_disclaimer():
    """Disclaimer — publicly accessible."""
    return _serve_frontend("disclaimer.html")


@app.get("/api/store/redeliver")
async def store_redeliver(order_id: str = Query(...)):
    """Re-send the digital files for a paid order. Public endpoint — no auth.
    The customer hits this from their /account/orders/{id} page if their email
    didn't arrive (spam, typo, etc.). Looks up the order by id, finds the
    customer email + line items, calls deliver_shopify_order().

    Idempotent and safe: if the order isn't paid, or has no digital items,
    or the email is missing, nothing is sent and we return a clear status.
    """
    import urllib.request, json as _json
    shop = os.getenv("SHOPIFY_STORE", "")
    token = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
    if not shop or not token:
        return {"ok": False, "error": "shop_not_configured"}

    try:
        # urllib.request.urlopen is sync — offload to a worker thread so we
        # don't block the asyncio event loop while Shopify responds (15s
        # worst case would otherwise stall every other request on the
        # server). Caught by SUPREMA sync_io_in_async_handler scanner.
        import asyncio as _asyncio
        req = urllib.request.Request(
            f"https://{shop}/admin/api/2024-01/orders/{order_id}.json",
            headers={"X-Shopify-Access-Token": token},
        )
        def _fetch_order():
            with urllib.request.urlopen(req, timeout=15) as r:
                return _json.loads(r.read())["order"]
        order = await _asyncio.to_thread(_fetch_order)
    except Exception as e:
        return {"ok": False, "error": f"order_lookup_failed: {e}"}

    if order.get("financial_status") != "paid":
        return {"ok": False, "error": "order_not_paid", "status": order.get("financial_status")}

    try:
        from core.store_delivery import deliver_shopify_order
        result = deliver_shopify_order(order)
        return {"ok": True, **result}
    except Exception as e:
        return {"ok": False, "error": f"delivery_failed: {e}"}


@app.get("/api/store/download/{store_key}")
async def store_download(store_key: str, t: str = ""):
    """Serve a store deliverable file if the signed token is valid.
    Token is issued by core.store_delivery.sign_download_token() and emailed to buyer."""
    from fastapi.responses import FileResponse
    from core.store_delivery import (
        verify_download_token, has_local_deliverable,
        local_deliverable_path, local_deliverable_mime,
    )
    if not t:
        raise HTTPException(status_code=401, detail="Missing token")
    payload = verify_download_token(t)
    if not payload or payload.get("k") != store_key:
        raise HTTPException(status_code=403, detail="Invalid or expired token")
    if not has_local_deliverable(store_key):
        raise HTTPException(status_code=404, detail="Deliverable not available")
    path = local_deliverable_path(store_key)
    filename = path.name
    return FileResponse(path, media_type=local_deliverable_mime(store_key), filename=filename)


@app.get("/store", response_class=HTMLResponse)
async def serve_store():
    path = ROOT / "frontend" / "store" / "index.html"
    if not path.exists():
        return HTMLResponse("<h1>store/index.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")

    import json as _json
    links: dict = {}
    env_links = os.getenv("STORE_PAYMENT_LINKS_JSON", "").strip()
    if env_links:
        try:
            links = _json.loads(env_links)
        except Exception:
            pass
    if not links:
        for links_file in (ROOT / "data" / "store" / "payment_links.json",
                           ROOT / "data" / "store_payment_links.json"):
            if links_file.exists():
                try:
                    links = _json.loads(links_file.read_text())
                    break
                except Exception:
                    pass

    keys = ("bundle", "prompt_bible", "ai_course", "social_templates",
            "crypto_toolkit", "automation_guide", "bot_pack",
            "crypto_newsletter", "inner_circle", "nexora_beta")
    for key in keys:
        url = links.get(key) or "#not-available"
        html = html.replace(f"%%LINK_{key.upper()}%%", url)
    return HTMLResponse(html, headers={"Cache-Control": "no-store, no-cache"})


# ─── Public Site Pages ────────────────────────────────────────────────────────

@app.get("/login", response_class=HTMLResponse)
async def serve_login():
    return _serve_frontend("login.html", cache=False)


@app.get("/signup", response_class=HTMLResponse)
async def serve_signup():
    return _serve_frontend("signup.html", cache=False)


@app.get("/pricing", response_class=HTMLResponse)
async def serve_pricing():
    return _serve_frontend("pricing.html")


@app.get("/subscribe/success", response_class=HTMLResponse)
async def serve_subscribe_success():
    return _serve_frontend("subscribe_success.html", cache=False)


@app.get("/subscribe/cancelled", response_class=HTMLResponse)
async def serve_subscribe_cancelled():
    return _serve_frontend("subscribe_cancelled.html", cache=False)


@app.get("/insider", response_class=HTMLResponse)
async def serve_insider():
    return _serve_frontend("insider.html")


@app.get("/narai")
async def serve_narai_landing():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/chat", status_code=307)


@app.get("/chat", response_class=HTMLResponse)
async def serve_chat():
    return _serve_frontend("chat.html", cache=False)


@app.get("/dashboard", response_class=HTMLResponse)
async def serve_user_dashboard():
    return _serve_frontend("dashboard.html", cache=False)


@app.get("/nexora", response_class=HTMLResponse)
async def serve_nexora():
    return _serve_frontend("nexora/index.html")


@app.get("/stock-alerts", response_class=HTMLResponse)
@app.get("/stock-alerts/", response_class=HTMLResponse)
async def serve_stock_alerts():
    """AI Stock Alerts Club — waitlist landing for the $19/mo product."""
    return _serve_frontend("stock-alerts/index.html")


@app.get("/blog", response_class=HTMLResponse)
async def serve_blog():
    return _serve_frontend("blog/index.html")


_BLOG_DATE_PREFIX_RE = re.compile(r"^(\d{8})-(.+)$")


@app.get("/sitemap.xml")
async def serve_sitemap():
    """Serve frontend/sitemap.xml — must be at site root for SEO crawlers."""
    from fastapi.responses import FileResponse, PlainTextResponse
    p = ROOT / "frontend" / "sitemap.xml"
    if not p.exists():
        return PlainTextResponse("sitemap not found", status_code=404)
    return FileResponse(p, media_type="application/xml")


@app.get("/robots.txt")
async def serve_robots():
    """Serve frontend/robots.txt — must beat the /{key}.txt IndexNow catch-all below."""
    from fastapi.responses import FileResponse, PlainTextResponse
    p = ROOT / "frontend" / "robots.txt"
    if not p.exists():
        return PlainTextResponse("User-agent: *\nDisallow:\n", media_type="text/plain")
    return FileResponse(p, media_type="text/plain")


@app.get("/manifest.json")
async def serve_manifest():
    """PWA manifest. Required for installability and silences the /admin console 404."""
    from fastapi.responses import FileResponse, JSONResponse
    p = ROOT / "frontend" / "manifest.json"
    if not p.exists():
        return JSONResponse({"name": "WheellsVerse"}, media_type="application/manifest+json")
    return FileResponse(p, media_type="application/manifest+json")


@app.get("/favicon.svg")
async def serve_favicon_svg():
    """Canonical favicon. Referenced from <link rel=icon type=image/svg+xml>."""
    from fastapi.responses import FileResponse, Response
    p = ROOT / "frontend" / "favicon.svg"
    if not p.exists():
        return Response(status_code=404)
    return FileResponse(p, media_type="image/svg+xml")


@app.get("/favicon.ico")
async def serve_favicon_ico():
    """Legacy favicon path — older crawlers and bookmark managers ignore the <link>
    tag and request /favicon.ico directly. Serve the same SVG; Chromium and Safari
    accept image/svg+xml here. Returns 204 if the SVG is missing rather than a 404
    error so the console stays clean."""
    from fastapi.responses import FileResponse, Response
    p = ROOT / "frontend" / "favicon.svg"
    if not p.exists():
        return Response(status_code=204)
    return FileResponse(p, media_type="image/svg+xml")


@app.get("/sw.js")
async def serve_service_worker():
    """PWA service worker. dashboard/index.html:17572 registers this at /sw.js.
    Was 404 before this route landed — silent fail since the registration
    .catch() swallowed the error, but visible in DevTools and blocks PWA
    install-enhancement and offline caching."""
    from fastapi.responses import FileResponse, Response
    p = ROOT / "frontend" / "sw.js"
    if not p.exists():
        return Response(status_code=404)
    # Scope: serve with no-cache so SW updates land on next visit
    return FileResponse(
        p,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate",
                 "Service-Worker-Allowed": "/"},
    )


@app.get("/{key}.txt")
async def serve_indexnow_key(key: str):
    """IndexNow ownership verification endpoint.

    IndexNow requires that the domain owner host the key at
    https://<host>/<key>.txt as proof of ownership. This route returns
    the key in plain text if (and only if) the requested key matches
    our INDEXNOW_KEY env var. Any other /<anything>.txt request 404s
    so this doesn't become a generic text-file serving hole.

    Rotation: change INDEXNOW_KEY in Railway, re-ping IndexNow with the
    new key. No code change or redeploy required.
    """
    from fastapi.responses import PlainTextResponse
    expected = (os.getenv("INDEXNOW_KEY") or "").strip()
    if not expected or key != expected:
        return PlainTextResponse("not found", status_code=404)
    return PlainTextResponse(expected)


@app.get("/blog/{slug}", response_class=HTMLResponse)
async def serve_blog_post(slug: str):
    """Serve individual blog post HTML files.

    Fallback behavior for the slug-migration: if the requested slug still
    carries an old `YYYYMMDD-` date prefix (from social shares or search
    indexes written before the 2026-04 migration), strip it and 301 to
    the canonical clean-slug URL. This makes every already-published link
    keep working without having to parse the _redirects file at runtime.
    """
    from fastapi.responses import RedirectResponse

    blog_dir = ROOT / "frontend" / "blog"
    filename = slug if slug.endswith(".html") else f"{slug}.html"
    path = blog_dir / filename

    # 1. Direct hit — serve as-is.
    if path.exists():
        return HTMLResponse(path.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "public, max-age=3600"})

    # 2. Legacy date-prefixed slug. Strip YYYYMMDD- and 301 if the stripped
    #    slug exists on disk. Works for both with and without .html in the
    #    original request because `filename` already normalizes that.
    stem = filename[:-5] if filename.endswith(".html") else filename
    m = _BLOG_DATE_PREFIX_RE.match(stem)
    if m:
        canonical_stem = m.group(2)
        if (blog_dir / f"{canonical_stem}.html").exists():
            # 301 = permanent — tells search engines to consolidate link
            # equity onto the canonical URL.
            return RedirectResponse(url=f"/blog/{canonical_stem}", status_code=301)

    # 3. Nothing matches — genuine 404.
    return HTMLResponse(f"<h1>Article not found</h1>", status_code=404)


@app.get("/sol", response_class=HTMLResponse)
async def serve_sol():
    # cache=False sends Cache-Control: no-store so new deploys take effect
    # immediately instead of sitting behind browser heuristic caching (which
    # otherwise holds HTML for ~24h based on Last-Modified).
    return _serve_frontend("sol/index.html", cache=False)


@app.get("/sol/app", response_class=HTMLResponse)
async def serve_sol_app():
    return _serve_frontend("sol/app.html", cache=False)


@app.get("/sol/admin", response_class=HTMLResponse)
async def serve_sol_admin():
    return _serve_frontend("sol/admin.html", cache=False)


# ─── Sol redesign static assets (shared design system + landing imagery) ──────
# The redesigned Sol surfaces link /sol/sol-design-system.css and reference
# images under /sol/assets/. The three routes above only serve the HTML pages,
# so these static resources need their own handlers. Targeted (CSS route +
# /sol/assets mount) — does NOT shadow /sol, /sol/app, /sol/admin. The app and
# admin re-skins will rely on the same shared stylesheet.
_sol_static_dir = ROOT / "frontend" / "sol"


@app.get("/sol/sol-design-system.css")
async def serve_sol_design_system():
    from fastapi.responses import FileResponse
    css_path = _sol_static_dir / "sol-design-system.css"
    if not css_path.exists():
        return PlainTextResponse("/* sol-design-system.css not found */",
                                 status_code=404, media_type="text/css")
    return FileResponse(str(css_path), media_type="text/css",
                        headers={"Cache-Control": "no-store"})


if (_sol_static_dir / "assets").is_dir():
    app.mount("/sol/assets",
              _StaticFiles(directory=str(_sol_static_dir / "assets")),
              name="sol-assets")


@app.get("/admin/shopify", response_class=HTMLResponse)
async def serve_admin_shopify():
    return _serve_frontend("admin/shopify.html", cache=False)


# ─── NarAI User API ───────────────────────────────────────────────────────────

from fastapi import Header


def _get_narai_user(authorization: str = None):
    """Extract and verify Bearer token, return user dict or raise 401."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    token = authorization.split(" ", 1)[1]
    try:
        from core.narai_user import verify_token
        user = verify_token(token)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        return user, token
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=str(e))


@app.post("/api/narai/checkout")
async def narai_checkout(request: Request):
    """Create a Stripe checkout session for a NarAI subscription plan."""
    try:
        body = await request.json()
        plan = body.get("plan", "").lower()
        user_email = body.get("email", "")

        price_map = {
            "pro":   os.getenv("STRIPE_PRICE_PRO", ""),
            "max":   os.getenv("STRIPE_PRICE_MAX", ""),
            "ultra": os.getenv("STRIPE_PRICE_ULTRA", ""),
        }
        price_id = price_map.get(plan)
        if not price_id:
            raise HTTPException(400, f"Unknown plan: {plan}")

        import stripe
        stripe.api_key = os.getenv("STRIPE_SECRET_KEY", "")

        session = stripe.checkout.Session.create(
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            customer_email=user_email or None,
            success_url="https://app.wheellsverse.com/chat?upgraded=" + plan,
            cancel_url="https://app.wheellsverse.com/pricing",
            metadata={"narai_plan": plan, "user_email": user_email},
        )
        return {"url": session.url}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))


class NaraiChatRequest(BaseModel):
    conversation_id: str
    message: str
    model: Optional[str] = None


class CreateConvRequest(BaseModel):
    title: Optional[str] = "New Chat"


@app.get("/api/narai/profile")
async def narai_get_profile(request: Request):
    """Return the authenticated user's profile."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)
    try:
        from core.narai_user import get_profile
        profile = get_profile(user["id"])
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        return profile
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/narai/conversations")
async def narai_list_conversations(request: Request):
    """List conversations for the authenticated user."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)
    try:
        from core.narai_user import list_conversations
        return list_conversations(user["id"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/conversations")
async def narai_create_conversation(request: Request, body: CreateConvRequest):
    """Create a new conversation."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)
    try:
        from core.narai_user import create_conversation
        from core.narai_chat import chat_title_from_message
        title = body.title or "New Chat"
        conv_id = create_conversation(user["id"], title[:60])
        if not conv_id:
            raise HTTPException(status_code=500, detail="Failed to create conversation")
        return {"id": conv_id, "title": title}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/narai/conversations/{conv_id}/messages")
async def narai_get_messages(conv_id: str, request: Request):
    """Get messages for a conversation."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)
    try:
        from core.narai_user import get_conversation_messages
        return get_conversation_messages(conv_id, user["id"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/narai/memory")
async def narai_get_memory(request: Request):
    """Get memory notes for the authenticated user."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)
    try:
        from core.narai_user import get_user_memory
        return get_user_memory(user["id"])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/chat")
async def narai_chat(request: Request, body: NaraiChatRequest):
    """Stream a chat response from NarAI."""
    auth = request.headers.get("Authorization")
    user, _ = _get_narai_user(auth)

    # Check quota
    try:
        from core.narai_user import check_and_increment_quota
        quota = check_and_increment_quota(user["id"])
        if not quota.get("allowed"):
            raise HTTPException(status_code=429, detail={
                "reason": "quota_exceeded",
                "used": quota.get("used"),
                "limit": quota.get("limit"),
                "tier": quota.get("tier"),
                "upgrade_url": "/pricing",
            })
    except HTTPException:
        raise
    except Exception:
        pass  # Fail open on quota check errors

    # Stream response
    from core.narai_chat import chat_stream
    from core.narai_user import get_profile
    profile = get_profile(user["id"]) or {}
    tier = profile.get("tier", "free")

    return StreamingResponse(
        chat_stream(
            user_id=user["id"],
            conversation_id=body.conversation_id,
            user_message=body.message,
            tier=tier,
            requested_model=body.model,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
    )


# ─── Zoom AI Clone Routes ────────────────────────────────────────────────────

class ZoomCloneStartRequest(BaseModel):
    meeting_id: str
    sdp_answer: Optional[str] = None
    use_heygen_video: bool = True
    clone_model: str = "claude-haiku-4-5-20251001"

class ZoomCloneSayRequest(BaseModel):
    meeting_id: str
    text: str

class ZoomMeetingCreateRequest(BaseModel):
    topic: str
    duration_minutes: int = 60
    password: Optional[str] = None


@app.post("/api/narai/clone/start")
async def clone_start(body: ZoomCloneStartRequest, request: Request):
    """Start the AI clone in a Zoom meeting."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import ZoomCloneSession, get_session, register_session
    if get_session(body.meeting_id):
        raise HTTPException(400, "Clone already active for this meeting")
    session = ZoomCloneSession(
        meeting_id=body.meeting_id,
        user_id=user["id"],
        use_heygen_video=body.use_heygen_video,
        clone_model=body.clone_model,
    )
    register_session(session)
    result = await session.start(sdp_answer=body.sdp_answer)
    return result


@app.post("/api/narai/clone/stop")
async def clone_stop(meeting_id: str, request: Request):
    """Stop the AI clone session."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import get_session, unregister_session
    session = get_session(meeting_id)
    if not session:
        raise HTTPException(404, "No active clone for this meeting")
    result = await session.stop()
    unregister_session(meeting_id)
    return result


@app.post("/api/narai/clone/say")
async def clone_say(body: ZoomCloneSayRequest, request: Request):
    """Manually inject text — make the clone say something (test / hybrid control)."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import get_session
    session = get_session(body.meeting_id)
    if not session:
        raise HTTPException(404, "No active clone for this meeting")
    session.inject_message(body.text)
    return {"status": "queued", "text": body.text[:100]}


@app.get("/api/narai/clone/status/{meeting_id}")
async def clone_status(meeting_id: str, request: Request):
    """Check if the AI clone is active for a given meeting."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import get_session
    session = get_session(meeting_id)
    if not session:
        return {"active": False, "meeting_id": meeting_id}
    return {"active": session.is_active, "meeting_id": meeting_id, "model": session.clone_model}


@app.post("/api/narai/clone/meeting/new")
async def clone_new_meeting(body: ZoomMeetingCreateRequest, request: Request):
    """Create a new Zoom meeting (uses Zoom Server-to-Server OAuth)."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import create_zoom_meeting
    result = create_zoom_meeting(
        topic=body.topic,
        duration_minutes=body.duration_minutes,
        password=body.password,
    )
    if "error" in result:
        raise HTTPException(500, result["error"])
    return {
        "meeting_id": result.get("id"),
        "topic": result.get("topic"),
        "join_url": result.get("join_url"),
        "start_url": result.get("start_url"),
        "password": result.get("password"),
    }


# ─── Operator Tasks panel ─────────────────────────────────────────────────────

@app.get("/api/admin/operator-tasks")
async def admin_operator_tasks():
    """
    Return the operator-actions panel payload from data/operator-tasks.json.
    X-API-Key protected via global verify_api_key middleware (all /api/* routes).
    """
    import json as _json
    from pathlib import Path as _Path
    p = _Path(__file__).resolve().parent.parent / "data" / "operator-tasks.json"
    if not p.exists():
        return {"version": 0, "tasks": [], "error": "operator-tasks.json not found"}
    try:
        with p.open("r", encoding="utf-8") as f:
            return _json.load(f)
    except Exception as e:
        raise HTTPException(500, f"Failed to read operator-tasks.json: {e}")


@app.get("/api/narai/clone/meetings")
async def clone_list_meetings(request: Request):
    """List upcoming Zoom meetings for the authenticated user."""
    auth = request.headers.get("Authorization", "")
    user, _ = _get_narai_user(auth)
    if not user:
        raise HTTPException(401, "Unauthorized")
    from core.zoom_clone import list_zoom_meetings
    return {"meetings": list_zoom_meetings()}


# ─── Homepage ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def serve_homepage():
    """Root — always serve the public user homepage."""
    hp = ROOT / "frontend" / "index.html"
    if hp.exists():
        return HTMLResponse(hp.read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-store, no-cache"})
    # Fallback: redirect to login if homepage missing
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/login")


@app.get("/admin", response_class=HTMLResponse)
async def serve_admin_dashboard():
    """Primary admin. When WHEELLSVERSE_COMMAND_CENTER is on, serve the unified
    holding-company flight deck (registry-driven); otherwise the CEO Command
    Center (ceo.html), unchanged. Both remain reachable at /admin/command and
    /admin/ceo. Legacy dashboard at /admin/legacy, the 12-card hub at /admin/hub."""
    if _COMMAND_CENTER_ENABLED:
        return _serve_frontend("admin/command-center.html", cache=False)
    return await _serve_old_dashboard("ceo.html")


@app.get("/admin/command", response_class=HTMLResponse)
async def serve_command_center():
    """The unified WHEELLSVERSE Command Center — always previewable, flag or not."""
    return _serve_frontend("admin/command-center.html", cache=False)


@app.get("/admin/ceo", response_class=HTMLResponse)
async def serve_ceo_dashboard():
    """The CEO Command Center (ceo.html) — preserved even after /admin is swapped."""
    return await _serve_old_dashboard("ceo.html")


@app.get("/admin/hub", response_class=HTMLResponse)
async def serve_admin_hub():
    """Command Center hub — unified card view of every operator surface (loaded inside /admin via iframe)."""
    return _serve_frontend("admin/index.html", cache=False)


@app.get("/admin/wvkey", response_class=HTMLResponse)
async def serve_admin_wvkey():
    """wvkey Vault — encrypted operator secrets UI (frontend existed but was unrouted;
    wired so the registry's wvkey control resolves instead of 404ing)."""
    return _serve_frontend("admin/wvkey.html", cache=False)


@app.get("/admin/automations", response_class=HTMLResponse)
async def serve_admin_automations():
    """Dedicated Automations surface (§5A) — replaces the approximate /admin/legacy
    fallback. Renders /admin/automations.json (real scheduler + automation + autopilot)."""
    return _serve_frontend("admin/automations.html", cache=False)


@app.get("/admin/automations.json", include_in_schema=False)
def _admin_automations_json():
    """In-process aggregator of the REAL automation subsystems (no fake data; a source
    that isn't wired reports null). Same secret-free pattern as metrics.json."""
    from fastapi.responses import JSONResponse
    out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "autopilot": None, "automation": None, "scheduler": None}
    try:
        from core.autopilot import AutopilotEngine
        out["autopilot"] = AutopilotEngine.get().summary()   # REAL (enabled/cycles/errors)
    except Exception:
        pass
    try:
        from core.output_automation import get_automator
        out["automation"] = get_automator().get_status()     # REAL (delivery channels/queue)
    except Exception:
        pass
    try:
        sched = _get_scheduler(); jobs = []
        for j in getattr(sched, "jobs", []) or []:
            jo = j.get("job"); nr = None
            if jo is not None and getattr(jo, "next_run", None):
                try:
                    nr = jo.next_run.isoformat()
                except Exception:
                    nr = str(jo.next_run)
            jobs.append({"bot": j.get("bot", "job"), "schedule": j.get("schedule", ""),
                         "next_run": nr or j.get("next_run")})
        out["scheduler"] = {"running": bool(getattr(sched, "_running", False)),
                            "jobs": jobs[:80], "total": len(jobs)}
    except Exception:
        pass
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/admin/nexus", include_in_schema=False)
async def serve_admin_nexus(request: Request):
    """§69 ONE immersive view: /admin/nexus (the former P13 nexus.html overlay) now redirects to
    /admin/mission-nexus, which hosts the SAME governed presence provider (window.KAI — same session,
    conversation, streaming) inside the richer mission-control shell. Query string (e.g. ?q=) is kept.
    NOT /admin/kai (that path is the bridge reverse-proxy)."""
    from fastapi.responses import RedirectResponse
    qs = request.url.query
    return RedirectResponse(url="/admin/mission-nexus" + (f"?{qs}" if qs else ""), status_code=307)


@app.get("/admin/mission-nexus", response_class=HTMLResponse)
async def serve_mission_nexus():
    """KAI Adaptive Mission Nexus — the mission-control operating environment
    (Phases 0-5: adaptive shell, mission engine, procedures/approvals, systems
    telemetry + topology, agent command center). Buildless; DEMO scenarios via
    ?scenario=. Static — no new auth/brain/endpoint; reuses the governed presence
    provider (window.KAI) when injected."""
    p = ROOT / "frontend" / "admin" / "kai-nexus.html"
    if not p.exists():
        raise HTTPException(status_code=404, detail="mission nexus not found")
    return HTMLResponse(p.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store, no-cache"})


@app.get("/admin/avatar-lab", response_class=HTMLResponse)
async def serve_avatar_lab():
    """KAI Avatar Lab — DEVELOPER TOOL (Phase 12). Exercises the REAL embodiment
    engines (viseme mapper/engine, coarticulation, idle-life, state machine, speech
    chunker, audio queue, TTS provider, barge-in) through a LabAvatarDriver rendering
    a 2D SVG face. NOT the production KAI asset. Static; relative assets resolve to the
    /admin/<name> routes (base /admin/). No new auth/brain/endpoint."""
    p = ROOT / "frontend" / "admin" / "kai-avatar-lab.html"
    if not p.exists():
        raise HTTPException(status_code=404, detail="avatar lab not found")
    return HTMLResponse(p.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store, no-cache"})


@app.get("/admin/legacy", response_class=HTMLResponse)
async def serve_admin_legacy():
    """Backward-compat alias — same as /admin (legacy dashboard)."""
    return await _serve_old_dashboard()


@app.get("/admin/theme-picker", response_class=HTMLResponse)
async def serve_theme_picker():
    """5-theme storefront preview (Neural-Mesh / Quantum-Core / Cyber-Matrix /
    Holographic-Drift / Bio-Synthetic). Pick one, then we convert it into a
    full Shopify theme."""
    return _serve_frontend("admin/theme-picker.html", cache=False)


@app.get("/admin/siteboost", response_class=HTMLResponse)
async def serve_siteboost_admin():
    """SiteBoost control panel — operator surface for the local-prospect outbound
    product. Drives scans, sequences, selftest, blocklist from the browser.
    API at /api/narai/siteboost/*. Auth via X-API-Key (same as the rest of /admin).

    Injects the admin API_KEY into the page so the operator doesn't need to paste
    it every session. Same pattern as the legacy /admin dashboard.
    """
    path = ROOT / "frontend" / "admin" / "siteboost.html"
    if not path.exists():
        return HTMLResponse("<h1>siteboost.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # SECURITY (C1): never inject the operator API_KEY into an unauthenticated
    # /admin/* page — baking it in leaks the platform key to anyone who can GET the
    # page. The page supplies the key itself via its prompt()/sessionStorage flow
    # (and sanitizes it client-side). See branch fix/wmos-critical-containment.
    return HTMLResponse(_inject_kai_presence(html), headers={"Cache-Control": "no-store, no-cache"})


@app.get("/admin/portfolio", response_class=HTMLResponse)
async def serve_portfolio_admin():
    """Portfolio HQ — W-MOS Master Supervisor control panel. Shows the 10-business
    rollup, the AMBER approval queue, the orchestrator arm/kill controls, and the
    audit log. API at /api/narai/portfolio/*. Auth via X-API-Key.
    """
    path = ROOT / "frontend" / "admin" / "portfolio.html"
    if not path.exists():
        return HTMLResponse("<h1>portfolio.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # SECURITY (C1): never inject the operator API_KEY into an unauthenticated
    # /admin/* page — baking it in leaks the platform key to anyone who can GET the
    # page. The page supplies the key itself via its prompt()/sessionStorage flow
    # (and sanitizes it client-side). See branch fix/wmos-critical-containment.
    return HTMLResponse(_inject_kai_presence(html), headers={"Cache-Control": "no-store, no-cache"})


@app.get("/admin/portfolio/{slug}", response_class=HTMLResponse)
async def serve_portfolio_cockpit(slug: str):
    """Per-business Build Cockpit. API at /api/narai/portfolio/biz/{slug}/*."""
    path = ROOT / "frontend" / "admin" / "portfolio_cockpit.html"
    if not path.exists():
        return HTMLResponse("<h1>portfolio_cockpit.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # SECURITY (C1): never inject the operator API_KEY into an unauthenticated
    # /admin/* page — baking it in leaks the platform key to anyone who can GET the
    # page. The page supplies the key itself via its prompt()/sessionStorage flow
    # (and sanitizes it client-side). See branch fix/wmos-critical-containment.
    return HTMLResponse(_inject_kai_presence(html), headers={"Cache-Control": "no-store, no-cache"})


@app.get("/api/narai/scoreboard")
def api_scoreboard():
    """Honest portfolio scoreboard — real numbers from connected surfaces:
    revenue from the board's ledger by New York day, MRR and users read live
    from Stripe, SiteBoost's places scanned (core/scoreboard.py). Unconnected
    surfaces read not-connected, never faked. A plain def: the reads run in
    the threadpool, off the event loop. Auth-gated by the global
    api_key_middleware."""
    from core.scoreboard import snapshot
    return snapshot()


@app.get("/api/narai/opportunities")
async def api_opportunities(limit: int = 8):
    """Opportunity Scanner — live HN + GitHub demand signal, ranked + actionable."""
    from core.opportunities import scan
    return scan(limit=limit)


@app.get("/api/narai/killswitch")
async def api_killswitch():
    """Kill Switch — DEACTIVATED per operator request. Module core.portfolio.killswitch
    is retained; reactivate by restoring the assess() call below."""
    return {"status": "deactivated", "note": "Kill Switch deactivated by operator"}


@app.get("/admin/scoreboard", response_class=HTMLResponse)
async def serve_scoreboard():
    """Portfolio Scoreboard — the standing accountability mirror over real surfaces."""
    path = ROOT / "frontend" / "admin" / "scoreboard.html"
    if not path.exists():
        return HTMLResponse("<h1>scoreboard.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # SECURITY (C1): never inject the operator API_KEY into an unauthenticated
    # /admin/* page — baking it in leaks the platform key to anyone who can GET the
    # page. The page supplies the key itself via its prompt()/sessionStorage flow
    # (and sanitizes it client-side). See branch fix/wmos-critical-containment.
    return HTMLResponse(_inject_kai_presence(html), headers={"Cache-Control": "no-store, no-cache"})


# Daily numbers board API (/api/board/*, see core/board/). Owner-only through this
# app's one owner check, three times: api_key_middleware gates every non-public /api/
# path; the include adds verify_api_key to every route, so the board stays gated if
# the middleware is taken away; and it adds _board_owner_only, which asks
# owner_request_ok and never reads the public tables (_PUBLIC_PATHS, PUBLIC_API_RULES),
# so the board stays gated even if a change to those tables would make an /api/board
# path public (the middleware and verify_api_key both skip a public path). Each takes
# X-API-Key or an owner wv_session cookie (with the CSRF origin check on writes). No
# public path is added: tests/test_board_owner_check.py pins the tables' sizes.
async def _board_owner_only(request: Request) -> None:
    """401 unless owner_request_ok: the board's owner check, whatever the public tables say."""
    if not owner_request_ok(request):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


from core.board import routes as _board_routes
app.include_router(_board_routes.router,
                   dependencies=[Depends(verify_api_key), Depends(_board_owner_only)])

# The board's jobs on New York time: the hourly Stripe sync, the 07:00 report
# and its startup catch-up (core/board/jobs.py). Needs nothing from NarAI v2.
try:
    from narai.integrations.scheduler import start_board_scheduler, stop_board_scheduler
    _register_startup(start_board_scheduler)
    _register_shutdown(stop_board_scheduler)
except Exception as _e:
    logger.error(f"board scheduler not registered: {_e}")
# The Stripe receiver refuses every event without its signing secret: say so at boot.
from core.board.stripe_webhook import check_secret as _check_stripe_webhook_secret
_register_startup(_check_stripe_webhook_secret)


@app.get("/api/narai/leadgen/campaigns")
async def api_leadgen_campaigns():
    """Lead-gen campaigns + live credential status (honest connected/not-connected)."""
    from core.portfolio.leadgen import list_campaigns, credential_status
    return {"campaigns": list_campaigns(), "credentials": credential_status()}


@app.post("/api/narai/leadgen/run/{slug}")
async def api_leadgen_run(slug: str):
    """Run one lead-gen campaign (scan->enrich->draft->CRM). DRY-RUN unless creds set."""
    from core.portfolio.leadgen import run_campaign
    return run_campaign(slug)


@app.get("/admin/leadgen", response_class=HTMLResponse)
async def serve_leadgen():
    """Lead-Gen Campaigns toodle — scan→enrich→draft→CRM per niche, honest about creds."""
    path = ROOT / "frontend" / "admin" / "leadgen.html"
    if not path.exists():
        return HTMLResponse("<h1>leadgen.html not found</h1>", status_code=404)
    html = path.read_text(encoding="utf-8")
    # SECURITY (C1): never inject the operator API_KEY into an unauthenticated
    # /admin/* page — baking it in leaks the platform key to anyone who can GET the
    # page. The page supplies the key itself via its prompt()/sessionStorage flow
    # (and sanitizes it client-side). See branch fix/wmos-critical-containment.
    return HTMLResponse(_inject_kai_presence(html), headers={"Cache-Control": "no-store, no-cache"})


@app.get("/p/{slug}", response_class=HTMLResponse)
async def siteboost_preview(slug: str):
    """Public preview of a generated SiteBoost site. This URL is embedded in every
    cold email's body. NO auth — the recipient clicks it directly from their inbox.

    Resolves the slug to data/launches/siteboost/runs/<run>/03-previews/<slug>.html.
    If the same slug exists across multiple runs (same business scanned twice),
    the most-recently-modified one wins.

    NOTE: HTML previews live on the container's ephemeral filesystem and are wiped
    on every Railway redeploy. For production-scale outreach, move preview HTML
    to the volume at /var/data/siteboost/previews/ — separate follow-up.
    """
    import re
    if not re.match(r"^[a-z0-9-]{1,80}$", slug):
        return HTMLResponse(
            "<!doctype html><h1>Invalid preview link</h1>",
            status_code=400,
        )
    # Search BOTH the volume-backed prod path AND the ephemeral fallback so
    # a transition period where some HTML lives in each still works.
    previews_dirs = [
        Path(os.getenv("SITEBOOST_RUNS_PATH",
                       str(ROOT / "data" / "launches" / "siteboost" / "runs"))),
        ROOT / "data" / "launches" / "siteboost" / "runs",  # fallback
    ]
    matches = []
    for d in previews_dirs:
        if d.exists():
            matches.extend(d.glob(f"*/03-previews/{slug}.html"))
    if not matches:
        return HTMLResponse(
            f"<!doctype html><html><head><title>Preview unavailable</title>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'></head>"
            f"<body style='font-family:-apple-system,sans-serif;max-width:560px;margin:80px auto;padding:0 20px;color:#222'>"
            f"<h1>This preview has expired</h1>"
            f"<p>The site preview for <code>{slug}</code> is no longer available. "
            f"If you received an email asking you to check it out, reply to the original "
            f"email and we'll regenerate it for you.</p></body></html>",
            status_code=404,
        )
    latest = max(matches, key=lambda p: p.stat().st_mtime)
    return HTMLResponse(
        latest.read_text(encoding="utf-8"),
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/u/{token}", response_class=HTMLResponse)
def siteboost_unsubscribe(token: str):
    """Public CAN-SPAM unsubscribe endpoint. Every cold email's footer points here.

    Token format and verification live in core/cold_outreach.py. On a valid token,
    the recipient's email is added to the suppression list and they see a
    confirmation page. On a forged/tampered token, we show a generic error to
    avoid leaking information about what's valid.

    NO auth — CAN-SPAM § 7704(a)(3) requires the opt-out URL to work for any
    recipient who clicks it, without requiring them to sign in.

    Plain `def`, not async: recording the opt-out makes blocking Supabase calls,
    so FastAPI runs this in its threadpool instead of stalling the event loop.
    """
    try:
        from core.cold_outreach import verify_unsubscribe_token, add_suppression, is_suppressed
    except Exception:
        return HTMLResponse(
            "<h1>Unsubscribe temporarily unavailable</h1>"
            "<p>Please reply STOP to the original email instead.</p>",
            status_code=503,
        )

    email = verify_unsubscribe_token(token)
    if not email:
        return HTMLResponse(
            "<!doctype html><html><head><title>Invalid unsubscribe link</title>"
            "<meta name=viewport content='width=device-width,initial-scale=1'></head>"
            "<body style='font-family:-apple-system,sans-serif;max-width:560px;margin:80px auto;padding:0 20px;color:#222'>"
            "<h1>Link not recognized</h1>"
            "<p>This unsubscribe link is invalid or has been tampered with. "
            "If you'd like to opt out from SiteBoost AI outreach, reply STOP to "
            "the email you received and we'll remove your address.</p>"
            "</body></html>",
            status_code=400,
        )

    already = is_suppressed(email)
    try:
        # Repeat clicks too: idempotent (the first opt-out is kept), and it retries a
        # Supabase write that an earlier click could only put in the container file.
        add_suppression(email, via="click")
    except Exception as e:
        logging.getLogger("api").error(f"unsubscribe add failed for {email}: {e}")
        if not already:  # recorded nowhere: don't tell them they're removed
            return HTMLResponse(
                "<h1>Unsubscribe temporarily unavailable</h1>"
                "<p>We couldn't record your request just now. Please try this link again "
                "in a minute, or reply STOP to the original email.</p>",
                status_code=503,
            )
    # Activity log — soft-fail if events module missing
    try:
        from core.siteboost_events import log_event
        log_event("unsubscribe.click", email=email, was_already=already)
    except Exception:
        pass

    msg = ("You were already on the do-not-contact list. No further emails will be sent."
           if already else "You've been removed. No further emails will be sent.")
    return HTMLResponse(
        f"<!doctype html><html><head><title>Unsubscribed</title>"
        f"<meta name=viewport content='width=device-width,initial-scale=1'></head>"
        f"<body style='font-family:-apple-system,sans-serif;max-width:560px;margin:80px auto;padding:0 20px;color:#222'>"
        f"<h1>✓ Unsubscribed</h1>"
        f"<p>{msg}</p>"
        f"<p style='color:#666;font-size:14px'>If this was a mistake, you can re-subscribe by replying to the original email.</p>"
        f"</body></html>"
    )


@_register_startup
def _siteboost_suppression_sync():
    """Boot: copy opt-outs that only reached the (volume) file into Supabase, retrying
    in a background thread until they land. Non-blocking; no-op without Supabase."""
    from core.cold_outreach import schedule_suppression_sync
    schedule_suppression_sync()


async def _serve_old_dashboard(filename: str = "index.html"):
    html_path = ROOT / "dashboard" / filename
    if not html_path.exists():
        return HTMLResponse(f"<h1>Dashboard not found. Expected: dashboard/{filename}</h1>", status_code=500)
    html = html_path.read_text(encoding="utf-8")
    # INCIDENT 2026-09-08 — this function used to substitute the live owner API key into the page:
    #
    #     if _API_KEY:
    #         html = html.replace("const API_KEY = '';", f"const API_KEY = '{_API_KEY}';")
    #
    # It served that key to ANONYMOUS callers on production and staging via /admin/ceo,
    # /admin/legacy, and /admin whenever WHEELLSVERSE_COMMAND_CENTER is off. The key is not a read
    # credential: verify_api_key accepts it across the owner /api/* surface including writes, and
    # core/api.py's session config passes it as `owner_key`, so POST /admin/session/login with it
    # MINTS AN OWNER SESSION (ROLE_OWNER, ALL_SCOPES — including kai.ultra into App B).
    #
    # It is not restored under authentication either. An authenticated owner does not need the
    # SERVER'S credential in browser JavaScript, where it reaches sessionStorage, localStorage,
    # extensions, screenshots and any XSS. The page authenticates with the session cookie instead:
    # verify_api_key already accepts a valid owner session (_session_owner_ok), and
    # OPERATOR_SESSION_ENABLED is true in production and staging.
    #
    # The template ships `const API_KEY = '';` and it stays empty. Nothing is substituted here.
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    })


# ─── Overview ─────────────────────────────────────────────────────────────────

@app.get("/api/overview")
async def overview():
    orch = _get_orch()
    all_bots = orch.list_bots()
    statuses = [orch.bots[n].get_status() for n in all_bots if n in orch.bots]

    running = sum(1 for s in statuses if s["status"] == "running")
    failed  = sum(1 for s in statuses if s["status"] == "error")
    done    = sum(1 for s in statuses if s["status"] == "done")
    idle    = len(statuses) - running - failed - done

    sched = _scheduler
    scheduler_running = bool(sched and getattr(sched, "_running", False))

    return {
        "total_bots": len(statuses),
        "running": running,
        "failed": failed,
        "done": done,
        "idle": idle,
        "scheduler_running": scheduler_running,
        "uptime_seconds": int(time.time() - _server_start),
        "system_status": "running" if running > 0 else "idle",
        "log_count": len(_log_buffer),
        "last_updated": datetime.now().isoformat(),
    }


# ─── Bots ─────────────────────────────────────────────────────────────────────

@app.get("/api/bots")
async def list_bots():
    orch = _get_orch()
    result = []
    for full_name in orch.list_bots():
        bot = orch.bots.get(full_name)
        if not bot:
            continue
        s = bot.get_status()
        meta = orch.registry.get(full_name, {})
        s["full_name"] = full_name
        s["description"] = meta.get("description", "")
        s["schedule"]    = meta.get("schedule", "")
        result.append(s)
    return result


@app.post("/api/bots/{category}/{bot_name}/run")
async def run_bot_endpoint(
    category: str,
    bot_name: str,
    req: BotRunRequest,
):
    from core.job_queue import get_queue
    orch = _get_orch()
    full_name = f"{category}/{bot_name}"
    if full_name not in orch.bots:
        raise HTTPException(404, f"Bot '{full_name}' not found")

    kwargs = req.kwargs

    def _run():
        _add_log(f"Running bot: {full_name}", "INFO")
        result = orch.run_bot(full_name, **kwargs)
        _add_log(f"Bot completed: {full_name}", "INFO")
        return result

    job_id = await get_queue().submit(
        name=full_name,
        fn=_run,
        meta={"bot": full_name, "kwargs": kwargs},
    )
    return {"status": "queued", "bot": full_name, "job_id": job_id}


@app.get("/api/jobs")
async def list_jobs(status: str = "", limit: int = 50):
    """List recent async jobs with status and results."""
    from core.job_queue import get_queue
    return {
        "jobs":  get_queue().list_jobs(status=status, limit=limit),
        "stats": get_queue().stats(),
    }


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str):
    """Get status and result of a specific job by ID."""
    from core.job_queue import get_queue
    job = get_queue().get_job(job_id)
    if not job:
        raise HTTPException(404, f"Job {job_id} not found")
    return job


@app.get("/api/bots/{category}/{bot_name}/output")
async def get_bot_output(category: str, bot_name: str):
    output_dir = ROOT / "outputs" / category / bot_name
    files = []
    if output_dir.exists():
        for f in sorted(output_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
            content = ""
            if f.suffix in (".md", ".txt", ".json", ".html"):
                try:
                    content = f.read_text(encoding="utf-8")[:3000]
                except Exception:
                    content = "[Could not read file]"
            files.append({
                "name": f.name,
                "size": f.stat().st_size,
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                "ext": f.suffix,
                "content": content,
            })
    return files


# ─── Pipelines ────────────────────────────────────────────────────────────────

@app.get("/api/pipelines")
async def list_pipelines():
    pe = _get_pipeline()
    return pe.list_pipelines()


@app.post("/api/pipelines/{pipeline_name}/run")
async def run_pipeline_endpoint(pipeline_name: str, background_tasks: BackgroundTasks):
    pe = _get_pipeline()
    if pipeline_name not in pe.pipelines:
        raise HTTPException(404, f"Pipeline '{pipeline_name}' not found")

    def _run():
        _add_log(f"Running pipeline: {pipeline_name}", "INFO")
        try:
            result = pe.run_pipeline(pipeline_name)
            ok = result.get("succeeded", 0)
            total = result.get("total_bots", 0)
            _add_log(f"Pipeline '{pipeline_name}' complete — {ok}/{total} bots succeeded", "INFO")
        except Exception as e:
            _add_log(f"Pipeline failed: {pipeline_name} — {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "started", "pipeline": pipeline_name}


# ─── Scheduler ────────────────────────────────────────────────────────────────

@app.get("/api/scheduler")
async def scheduler_status():
    sched = _get_scheduler()
    jobs = []
    for j in sched.jobs:
        job_obj = j.get("job")
        next_run = None
        if job_obj and hasattr(job_obj, "next_run") and job_obj.next_run:
            next_run = job_obj.next_run.isoformat()
        jobs.append({
            "bot": j["bot"],
            "schedule": j["schedule"],
            "next_run": next_run or j.get("next_run"),
        })
    return {
        "running": getattr(sched, "_running", False),
        "jobs": jobs,
        "total": len(jobs),
    }


@app.get("/api/scheduler/jobs")
async def scheduler_jobs():
    """Alias for /api/scheduler — returns job list."""
    return await scheduler_status()


@app.post("/api/scheduler/start")
async def start_scheduler(background_tasks: BackgroundTasks):
    sched = _get_scheduler()
    background_tasks.add_task(lambda: sched.start(blocking=False))
    _add_log("Scheduler started", "INFO")
    return {"status": "started"}


@app.post("/api/scheduler/stop")
async def stop_scheduler():
    sched = _get_scheduler()
    sched.stop()
    _add_log("Scheduler stopped", "INFO")
    return {"status": "stopped"}


# ─── Categories ───────────────────────────────────────────────────────────────

@app.get("/api/categories")
async def get_categories():
    return _get_orch().get_categories()


@app.post("/api/categories/{category}/run")
async def run_category_endpoint(category: str, background_tasks: BackgroundTasks):
    orch = _get_orch()
    if category not in orch.get_categories():
        raise HTTPException(404, f"Category '{category}' not found")

    def _run():
        _add_log(f"Running category: {category}", "INFO")
        try:
            orch.run_category(category, parallel=True)
            _add_log(f"Category '{category}' completed", "INFO")
        except Exception as e:
            _add_log(f"Category '{category}' failed: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "started", "category": category}


@app.post("/api/run-all")
async def run_all_endpoint(background_tasks: BackgroundTasks):
    orch = _get_orch()

    def _run():
        _add_log("Running ALL 70 bots", "INFO")
        try:
            orch.run_all(parallel=True)
            _add_log("All bots completed", "INFO")
        except Exception as e:
            _add_log(f"Run-all failed: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "started", "message": "All bots queued"}


# ─── Logs ─────────────────────────────────────────────────────────────────────

@app.get("/api/logs")
async def get_logs(limit: int = 200):
    entries = list(_log_buffer)[-limit:]
    return entries


@app.get("/api/logs/stream")
async def stream_logs():
    """Server-Sent Events stream for real-time log tailing."""

    async def event_generator():
        last_ts = 0.0
        while True:
            new_entries = [e for e in _log_buffer if e["ts"] > last_ts]
            if new_entries:
                for entry in new_entries:
                    yield f"data: {json.dumps(entry)}\n\n"
                last_ts = new_entries[-1]["ts"]
            await asyncio.sleep(0.4)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ─── Outputs ──────────────────────────────────────────────────────────────────

@app.get("/api/outputs")
async def list_outputs():
    outputs_dir = ROOT / "outputs"
    result: Dict[str, List] = {}
    if not outputs_dir.exists():
        return result

    for cat_dir in sorted(outputs_dir.iterdir()):
        if not cat_dir.is_dir():
            continue
        files = []
        for bot_dir in sorted(cat_dir.iterdir()):
            if not bot_dir.is_dir():
                continue
            for f in sorted(bot_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)[:3]:
                files.append({
                    "bot": bot_dir.name,
                    "file": f.name,
                    "path": str(f.relative_to(ROOT)),
                    "size": f.stat().st_size,
                    "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                })
        if files:
            result[cat_dir.name] = files

    return result


# ─── Settings ─────────────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    """Return all config keys — reads from env vars first, falls back to .env file."""
    SENSITIVE = ("KEY", "SECRET", "TOKEN", "PASSWORD")

    def _mask(key: str, val: str) -> str:
        if any(kw in key.upper() for kw in SENSITIVE):
            return "***" + val[-4:] if len(val) > 4 else "***"
        return val

    settings: Dict[str, str] = {}

    # 1. Read from .env file if it exists
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if val:
                settings[key] = _mask(key, val)

    # 2. Override/fill with actual live environment variables (Railway vars win)
    KNOWN_KEYS = [
        "ANTHROPIC_API_KEY","OPENAI_API_KEY","OPENAI_MODEL",
        "FACEBOOK_PAGE_TOKEN","FACEBOOK_PAGE_ID","FACEBOOK_APP_ID","FACEBOOK_APP_SECRET",
        "INSTAGRAM_ACCOUNT_ID","INSTAGRAM_PAGE_TOKEN","META_APP_ID","META_APP_SECRET",
        "TWITTER_API_KEY","TWITTER_API_SECRET","TWITTER_ACCESS_TOKEN",
        "TWITTER_ACCESS_SECRET","TWITTER_BEARER_TOKEN",
        "TIKTOK_CLIENT_KEY","TIKTOK_CLIENT_SECRET","TIKTOK_ACCESS_TOKEN",
        "REDDIT_CLIENT_ID","REDDIT_CLIENT_SECRET","REDDIT_USERNAME",
        "REDDIT_PASSWORD","REDDIT_SUBREDDIT",
        "TELEGRAM_BOT_TOKEN","TELEGRAM_CHAT_ID",
        "WHATSAPP_ACCESS_TOKEN","WHATSAPP_PHONE_NUMBER_ID","WHATSAPP_VERIFY_TOKEN",
        "YOUTUBE_API_KEY","YOUTUBE_CLIENT_ID","YOUTUBE_CLIENT_SECRET",
        "STRIPE_SECRET_KEY","STRIPE_PUBLIC_KEY","STRIPE_WEBHOOK_SECRET",
        "CONVERTKIT_API_KEY","CONVERTKIT_API_SECRET","CONVERTKIT_FORM_ID",
        "WORDPRESS_URL","WORDPRESS_USERNAME","WORDPRESS_PASSWORD",
        "HEYGEN_API_KEY","HEYGEN_AVATAR_ID","HEYGEN_VOICE_ID",
        "ELEVENLABS_API_KEY","ELEVENLABS_VOICE_ID","ELEVENLABS_MODEL",
        "EMAIL_USER","EMAIL_PASSWORD","EMAIL_FROM_NAME","EMAIL_HOST","EMAIL_PORT",
        "SERPER_API_KEY","GSC_PROPERTY_URL","GOOGLE_SERVICE_ACCOUNT_JSON",
        "BRAND_NAME","AUTHOR_NAME","BRAND_NICHE","CTA_URL",
        "DECISION_ENGINE_ENABLED","DECISION_ENGINE_INTERVAL",
        "RAILWAY_PUBLIC_URL","API_KEY","DASHBOARD_PASSWORD",
    ]
    for key in KNOWN_KEYS:
        val = os.getenv(key, "")
        if val:
            settings[key] = _mask(key, val)

    return settings


@app.post("/api/settings")
async def update_setting(update: SettingUpdate):
    """Save a setting to .env file (persists across restarts on local; use Railway vars for prod)."""
    env_path = ROOT / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []

    updated = False
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(f"{update.key}=") or stripped.startswith(f"{update.key} ="):
            new_lines.append(f"{update.key}={update.value}")
            updated = True
        else:
            new_lines.append(line)

    if not updated:
        new_lines.append(f"{update.key}={update.value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    # Also set in current process so it takes effect immediately
    os.environ[update.key] = update.value
    _add_log(f"Setting updated: {update.key}", "INFO")
    return {"status": "updated", "key": update.key}


# ─── Tokens (richer, grouped view for the env-token editor UI) ──────────────
#
# Same underlying store as /api/settings (env + .env file) but shaped for the
# dashboard token-vault panel: tokens are grouped by category → subcategory,
# secret values are never returned over the wire (only has_value), and POST
# accepts a bulk {updates:{KEY:val,...}} batch.
#
# Frontend contract: dashboard/index.html `tvLoad()` (~line 6577) consumes
# {groups, total, filled, empty}; each group is {category, subcategory,
# tokens:[{key, value, has_value, is_secret}]}.

_TOKEN_TAXONOMY: list[tuple[str, str, list[str]]] = [
    ("AI", "Anthropic",   ["ANTHROPIC_API_KEY"]),
    ("AI", "OpenAI",      ["OPENAI_API_KEY", "OPENAI_MODEL"]),
    ("AI", "ElevenLabs",  ["ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "ELEVENLABS_MODEL"]),
    ("AI", "HeyGen",      ["HEYGEN_API_KEY", "HEYGEN_AVATAR_ID", "HEYGEN_VOICE_ID"]),
    ("Social", "Meta",    ["FACEBOOK_PAGE_TOKEN", "FACEBOOK_PAGE_ID", "FACEBOOK_APP_ID",
                           "FACEBOOK_APP_SECRET", "INSTAGRAM_ACCOUNT_ID",
                           "INSTAGRAM_PAGE_TOKEN", "META_APP_ID", "META_APP_SECRET"]),
    ("Social", "Twitter", ["TWITTER_API_KEY", "TWITTER_API_SECRET", "TWITTER_ACCESS_TOKEN",
                           "TWITTER_ACCESS_SECRET", "TWITTER_BEARER_TOKEN"]),
    ("Social", "TikTok",  ["TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_ACCESS_TOKEN"]),
    ("Social", "Reddit",  ["REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_USERNAME",
                           "REDDIT_PASSWORD", "REDDIT_SUBREDDIT"]),
    ("Messaging", "Telegram", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]),
    ("Messaging", "WhatsApp", ["WHATSAPP_ACCESS_TOKEN", "WHATSAPP_PHONE_NUMBER_ID",
                               "WHATSAPP_VERIFY_TOKEN"]),
    ("Messaging", "Email",    ["EMAIL_USER", "EMAIL_PASSWORD", "EMAIL_FROM_NAME",
                               "EMAIL_HOST", "EMAIL_PORT"]),
    ("Content", "YouTube",    ["YOUTUBE_API_KEY", "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"]),
    ("Content", "WordPress",  ["WORDPRESS_URL", "WORDPRESS_USERNAME", "WORDPRESS_PASSWORD"]),
    ("Payments", "Stripe",    ["STRIPE_SECRET_KEY", "STRIPE_PUBLIC_KEY", "STRIPE_WEBHOOK_SECRET"]),
    ("Marketing", "ConvertKit", ["CONVERTKIT_API_KEY", "CONVERTKIT_API_SECRET", "CONVERTKIT_FORM_ID"]),
    ("Google", "Search",      ["SERPER_API_KEY", "GSC_PROPERTY_URL", "GOOGLE_SERVICE_ACCOUNT_JSON"]),
    ("System", "Brand",       ["BRAND_NAME", "AUTHOR_NAME", "BRAND_NICHE", "CTA_URL"]),
    ("System", "Engine",      ["DECISION_ENGINE_ENABLED", "DECISION_ENGINE_INTERVAL"]),
    ("System", "Platform",    ["RAILWAY_PUBLIC_URL", "API_KEY", "DASHBOARD_PASSWORD"]),
]

_TOKEN_SECRET_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD")


def _is_secret_key(key: str) -> bool:
    return any(hint in key.upper() for hint in _TOKEN_SECRET_HINTS)


def _read_env_file() -> dict[str, str]:
    """Parse the .env file into a dict. Returns {} if the file is missing."""
    env_path = ROOT / ".env"
    if not env_path.exists():
        return {}
    out: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, _, v = s.partition("=")
        out[k.strip()] = v.strip()
    return out


def _write_env_value(key: str, value: str) -> None:
    """Upsert a single key/value into .env. Mirrors the logic of POST /api/settings
    but is callable inline for the bulk-update path."""
    env_path = ROOT / ".env"
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    new_lines, hit = [], False
    for line in lines:
        s = line.strip()
        if s.startswith(f"{key}=") or s.startswith(f"{key} ="):
            new_lines.append(f"{key}={value}")
            hit = True
        else:
            new_lines.append(line)
    if not hit:
        new_lines.append(f"{key}={value}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ[key] = value


@app.get("/api/tokens")
async def get_tokens():
    """Grouped view of environment tokens for the dashboard token-vault panel.

    Secret values are NEVER returned in `value` (only `has_value` is set).
    Non-secret values are returned in full so the operator can read and edit
    them in place. Uses os.environ first, falls back to .env file."""
    env_file = _read_env_file()
    groups, total, filled = [], 0, 0
    for category, subcategory, keys in _TOKEN_TAXONOMY:
        tokens = []
        for k in keys:
            actual = os.getenv(k) or env_file.get(k, "")
            has_value = bool(actual)
            secret = _is_secret_key(k)
            tokens.append({
                "key": k,
                "value": "" if secret else actual,
                "has_value": has_value,
                "is_secret": secret,
            })
            total += 1
            if has_value:
                filled += 1
        groups.append({"category": category, "subcategory": subcategory, "tokens": tokens})
    return {"groups": groups, "total": total, "filled": filled, "empty": total - filled}


@app.post("/api/tokens")
async def update_tokens(payload: dict):
    """Bulk-write env tokens. Accepts {updates: {KEY: value, ...}}.

    Empty-string values for keys not yet set are skipped (no-op rather than
    persisting an empty assignment). Empty-string values for keys that DO have
    a value overwrite them — operator intent is to clear the slot."""
    updates = payload.get("updates") or {}
    if not isinstance(updates, dict):
        return {"status": "error", "saved": 0, "error": "updates must be an object"}

    known = {k for _, _, keys in _TOKEN_TAXONOMY for k in keys}
    saved, skipped, unknown = [], [], []
    for raw_key, raw_val in updates.items():
        key = str(raw_key).strip()
        if not key:
            continue
        if key not in known:
            unknown.append(key)
            continue
        val = "" if raw_val is None else str(raw_val)
        if val == "" and not os.getenv(key):
            skipped.append(key)
            continue
        _write_env_value(key, val)
        saved.append(key)

    if saved:
        _add_log(f"Tokens updated: {', '.join(saved)}", "INFO")
    return {"status": "ok", "saved": len(saved), "saved_keys": saved,
            "skipped": skipped, "unknown": unknown}


# ─── Notifications ────────────────────────────────────────────────────────────
#
# Wires the dashboard notification center (dashboard/index.html ~17354–17412)
# to core/notifier.py. The notifier module and the SQLite `notifications`
# table (chat_db.py:114) have existed for some time but no HTTP routes were
# ever mounted — every call from the bell-icon UI returned 404. These five
# handlers are thin: real logic lives in core.notifier.

@app.get("/api/notify")
async def notify_list(limit: int = 30, unread_only: bool = False):
    """List notifications, newest first. Frontend default limit is 30."""
    from core import notifier
    return {"notifications": notifier.get_notifications(unread_only=unread_only, limit=limit)}


@app.get("/api/notify/count")
async def notify_count():
    """Unread count for the bell-icon badge. Frontend reads `data.unread`."""
    from core import notifier
    return {"unread": notifier.get_unread_count()}


@app.post("/api/notify/read/{notification_id}")
async def notify_mark_read(notification_id: str):
    from core import notifier
    return {"status": "ok", "marked": notifier.mark_read(notification_id)}


@app.post("/api/notify/read-all")
async def notify_mark_all_read():
    from core import notifier
    return {"status": "ok", "marked": notifier.mark_all_read()}


@app.delete("/api/notify/{notification_id}")
async def notify_delete(notification_id: str):
    from core import notifier
    return {"status": "ok", "deleted": notifier.delete_notification(notification_id)}


# ─── Prompts library (CRUD over chat_db.prompts) ─────────────────────────────
#
# Frontend contract: dashboard/index.html promptLibLoad/Edit/Save/Delete/Use
# (~L17448–17537). List endpoint accepts ?limit=N&search=&category= and
# returns {prompts, categories}. The prompts table already exists at
# chat_db.py:90 — no new schema required.

def _prompt_row_to_dict(r) -> dict:
    return {
        "id": r[0], "title": r[1], "body": r[2], "category": r[3],
        "tags": r[4], "use_count": r[5],
        "created_at": r[6], "updated_at": r[7],
        "is_public": bool(r[8]),
    }


@app.get("/api/prompts")
async def prompts_list(limit: int = 200, search: str = "", category: str = ""):
    from core.chat_db import _get_conn, _lock, init_db
    init_db()
    conn = _get_conn()
    q = "SELECT id,title,body,category,tags,use_count,created_at,updated_at,is_public FROM prompts WHERE 1=1"
    params: list = []
    if search:
        q += " AND (title LIKE ? OR body LIKE ? OR tags LIKE ?)"
        like = f"%{search}%"
        params += [like, like, like]
    if category:
        q += " AND category = ?"
        params.append(category)
    q += " ORDER BY updated_at DESC LIMIT ?"
    params.append(limit)
    with _lock:
        rows = conn.execute(q, params).fetchall()
        cats = [r[0] for r in conn.execute(
            "SELECT DISTINCT category FROM prompts ORDER BY category").fetchall()]
    return {"prompts": [_prompt_row_to_dict(r) for r in rows], "categories": cats}


@app.get("/api/prompts/{prompt_id}")
async def prompts_get(prompt_id: str):
    from core.chat_db import _get_conn, _lock, init_db
    init_db()
    conn = _get_conn()
    with _lock:
        r = conn.execute(
            "SELECT id,title,body,category,tags,use_count,created_at,updated_at,is_public "
            "FROM prompts WHERE id=?", (prompt_id,)).fetchone()
    if not r:
        from fastapi import HTTPException
        raise HTTPException(404, "prompt not found")
    return _prompt_row_to_dict(r)


@app.post("/api/prompts")
async def prompts_create(payload: dict):
    from core.chat_db import _get_conn, _lock, init_db
    from datetime import datetime
    import uuid
    init_db()
    title = (payload.get("title") or "").strip()
    body = (payload.get("body") or "").strip()
    if not title or not body:
        from fastapi import HTTPException
        raise HTTPException(400, "title and body are required")
    pid = str(uuid.uuid4())
    now = datetime.utcnow().isoformat()
    conn = _get_conn()
    with _lock:
        conn.execute(
            "INSERT INTO prompts(id,title,body,category,tags,use_count,created_at,updated_at,is_public)"
            " VALUES(?,?,?,?,?,0,?,?,0)",
            (pid, title, body,
             (payload.get("category") or "general").strip(),
             (payload.get("tags") or "").strip(),
             now, now))
        conn.commit()
    return {"status": "ok", "id": pid}


@app.patch("/api/prompts/{prompt_id}")
async def prompts_update(prompt_id: str, payload: dict):
    from core.chat_db import _get_conn, _lock, init_db
    from datetime import datetime
    init_db()
    fields, values = [], []
    for k in ("title", "body", "category", "tags"):
        if k in payload:
            fields.append(f"{k}=?")
            values.append((payload[k] or "").strip())
    if not fields:
        return {"status": "ok", "id": prompt_id, "updated": 0}
    fields.append("updated_at=?")
    values.append(datetime.utcnow().isoformat())
    values.append(prompt_id)
    conn = _get_conn()
    with _lock:
        cur = conn.execute(f"UPDATE prompts SET {','.join(fields)} WHERE id=?", values)
        conn.commit()
    if cur.rowcount == 0:
        from fastapi import HTTPException
        raise HTTPException(404, "prompt not found")
    return {"status": "ok", "id": prompt_id, "updated": cur.rowcount}


@app.delete("/api/prompts/{prompt_id}")
async def prompts_delete(prompt_id: str):
    from core.chat_db import _get_conn, _lock, init_db
    init_db()
    conn = _get_conn()
    with _lock:
        cur = conn.execute("DELETE FROM prompts WHERE id=?", (prompt_id,))
        conn.commit()
    return {"status": "ok", "deleted": cur.rowcount}


@app.post("/api/prompts/{prompt_id}/use")
async def prompts_mark_used(prompt_id: str):
    """Increment use_count and return the row so the frontend can paste body
    into the AI chat input."""
    from core.chat_db import _get_conn, _lock, init_db
    init_db()
    conn = _get_conn()
    with _lock:
        conn.execute("UPDATE prompts SET use_count=use_count+1 WHERE id=?", (prompt_id,))
        conn.commit()
        r = conn.execute(
            "SELECT id,title,body,category,tags,use_count,created_at,updated_at,is_public "
            "FROM prompts WHERE id=?", (prompt_id,)).fetchone()
    if not r:
        from fastapi import HTTPException
        raise HTTPException(404, "prompt not found")
    return _prompt_row_to_dict(r)


# ─── Customer-facing API keys (CRUD over chat_db.api_keys) ──────────────────
#
# Wires the dashboard "API Keys" panel (dashboard/index.html akLoad/Create/
# Revoke/Rotate ~L18164–18215) to core/api_keys.py. The api_keys module
# already implements key generation (wv_<token_hex>), SHA-256 storage,
# revoke, rotate, list, and per-key sliding-window rate limiting — but the
# 4 HTTP routes the panel calls were never mounted.
#
# Security note: the plaintext key is returned ONLY on create and rotate.
# The list endpoint exposes metadata only (id, name, plan, request_count,
# last_used, rate_limit, active) — never the hash and never the plaintext.

@app.get("/api/apikeys")
async def apikeys_list():
    """List all issued customer API keys (metadata only — no secrets)."""
    from core import api_keys as _api_keys
    return {"keys": _api_keys.list_keys()}


@app.post("/api/apikeys")
async def apikeys_create(payload: dict):
    """Mint a new API key. Returns the plaintext key — this is the only time
    the operator can see it, so the dashboard shows it in a one-time banner."""
    name = (payload.get("name") or "").strip()
    plan = (payload.get("plan") or "free").strip()
    if not name:
        from fastapi import HTTPException
        raise HTTPException(400, "name is required")
    from core import api_keys as _api_keys
    if plan not in _api_keys.PLAN_RATE_LIMITS:
        from fastapi import HTTPException
        raise HTTPException(400, f"unknown plan; valid: {list(_api_keys.PLAN_RATE_LIMITS)}")
    result = _api_keys.create_key(name, plan)
    _add_log(f"API key minted: {name} (plan={plan})", "INFO")
    return result


@app.delete("/api/apikeys/{key_id}")
async def apikeys_revoke(key_id: str):
    """Soft-revoke a key — sets active=0, future requests with the key are
    rejected by verify_key(). Existing rows in api_keys are preserved for
    audit (created_at, last_used, request_count remain intact)."""
    from core import api_keys as _api_keys
    _api_keys.revoke_key(key_id)
    _add_log(f"API key revoked: {key_id}", "INFO")
    return {"status": "ok", "id": key_id}


@app.post("/api/apikeys/{key_id}/rotate")
async def apikeys_rotate(key_id: str):
    """Rotate a key: revokes the old one and mints a replacement with the
    same name + plan. Returns the new plaintext key for the one-time banner."""
    from core import api_keys as _api_keys
    try:
        result = _api_keys.rotate_key(key_id)
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(404, str(e))
    _add_log(f"API key rotated: old_id={key_id}", "INFO")
    return result


# ─── /api/memory/* — AI Chat panel conversation namespace ──────────────────
#
# The dashboard AI Chat panel calls /api/memory/conversations* but the
# underlying CRUD lives at chat_db.{list,create,update}_conversation /
# get_messages. These aliases bind the two without moving data. The
# /api/memory/settings pair is a thin shim returning empty defaults so the
# panel stops 404ing on init.

@app.get("/api/memory/conversations")
async def memory_list_conversations(limit: int = 60, search: str = ""):
    from core import chat_db as _cdb
    rows = _cdb.list_conversations(limit=limit, search=search or None)
    return {"conversations": rows}


@app.post("/api/memory/conversations")
async def memory_create_conversation(payload: dict):
    from core import chat_db as _cdb
    cid = _cdb.create_conversation(
        title=(payload.get("title") or "New Chat"),
        system_prompt=payload.get("system_prompt"),
        model=payload.get("model"),
    )
    return {"id": cid}


@app.patch("/api/memory/conversations/{conv_id}")
async def memory_update_conversation(conv_id: str, payload: dict):
    from core import chat_db as _cdb
    _cdb.update_conversation(
        conversation_id=conv_id,
        title=payload.get("title"),
        system_prompt=payload.get("system_prompt"),
        pinned=payload.get("pinned"),
        model=payload.get("model"),
    )
    return {"status": "ok", "id": conv_id}


@app.get("/api/memory/conversations/{conv_id}/messages")
async def memory_get_messages(conv_id: str, limit: int = 200):
    from core import chat_db as _cdb
    return {"messages": _cdb.get_messages(conv_id, limit=limit)}


@app.get("/api/memory/messages")
async def memory_messages_legacy(conversation_id: str = "", limit: int = 200):
    """Compat alias for older frontend calls that pass conversation_id as a
    query string. Returns empty list when conversation_id is omitted."""
    from core import chat_db as _cdb
    if not conversation_id:
        return {"messages": []}
    return {"messages": _cdb.get_messages(conversation_id, limit=limit)}


@app.get("/api/memory/settings")
async def memory_get_settings():
    """Settings bag for the AI Chat panel. Returns empty defaults — the
    panel falls back to sensible behavior when settings are absent."""
    return {}


@app.patch("/api/memory/settings")
async def memory_update_settings(payload: dict):
    """No-op accept. When persistence is wired, drop the payload into
    chat_db.get_setting / set_setting (those helpers already exist)."""
    updates = payload.get("updates") or {}
    return {"status": "ok", "received": len(updates)}


# ─── /api/agent/* — minimal stubs while the real engine is being designed ──
#
# The Agent Mode panel expects a full SSE-streaming tool-use loop. That
# needs a separate design pass (model choice, sandbox, cost ceiling, tool
# registry) and is intentionally out of scope for this branch. These two
# stubs surface a clean state instead of 404 noise:
#   • GET /api/agent/runs → empty list, sidebar badge reads 'ready'
#   • POST /api/agent/cancel/{id} → 200 OK no-op
# POST /api/agent/run and GET /api/agent/stream/{id} are left unimplemented
# on purpose — a partial stub there would attempt SSE on a fake run_id and
# make the failure mode worse, not better.

@app.get("/api/agent/runs")
async def agent_runs_stub():
    return {"runs": []}


@app.post("/api/agent/cancel/{run_id}")
async def agent_cancel_stub(run_id: str):
    return {"status": "ok", "run_id": run_id, "note": "no-op stub"}


# ─── Command ──────────────────────────────────────────────────────────────────

@app.post("/api/command")
async def handle_command(req: CommandRequest, background_tasks: BackgroundTasks):
    cmd_interp = _get_cmd()
    orch       = _get_orch()
    pe         = _get_pipeline()
    sched      = _get_scheduler()

    _add_log(f"Command received: {req.command}", "INFO")
    parsed = cmd_interp.parse(req.command)
    _add_log(f"Parsed: {parsed}", "INFO")

    preview = cmd_interp.execute_async(
        parsed, orch, pe, sched,
        on_complete=lambda r: _add_log(f"Command result: {r}", "INFO"),
    )

    return {
        "status": "executing",
        "parsed": parsed,
        "preview": preview,
    }


# ─── Health system ────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    password: str

@app.post("/api/auth/login")
async def auth_login(req: LoginRequest):
    """Dashboard password check."""
    dashboard_pw = os.getenv("DASHBOARD_PASSWORD", "").strip()
    if not dashboard_pw:
        # No password set — allow access
        return {"ok": True}
    if req.password == dashboard_pw:
        return {"ok": True}
    return {"ok": False}


# ─── SUPREMA autorepair panel (served under /admin → SUPREMA tab) ─────────
#
# State JSON files written by the daily 06:00 cron on the Mac mini:
#   /Volumes/Wheellsverse/suprema/autorepair/state/last-run.json   (canonical)
#   wheellsverse-bots/suprema/autorepair/state/last-run.json       (vendored)
#
# The dashboard panel only needs READ access. The /scan endpoint shells
# out to the CLI when invoked from the panel — graceful no-op if the
# package isn't importable in this container (e.g. partial deploy).

_SUPREMA_STATE_CANDIDATES = (
    # Synced state file — written by state_sync after each cron cycle,
    # committed to the repo, deployed to prod. This is the canonical source
    # for the panel in production.
    ROOT / "data" / "suprema-latest.json",
    # Canonical local state — used when running locally from the Mac mini.
    Path("/Volumes/Wheellsverse/suprema/autorepair/state/last-run.json"),
    # Vendored runtime state — written when someone clicks "Scan now" on the
    # prod panel; only exists in containers and is wiped on each deploy.
    ROOT / "suprema" / "autorepair" / "state" / "last-run.json",
)
def _suprema_patterns_count() -> int:
    """Read live from the autorepair catalog so we never have to bump
    a constant when adding a new pattern. Falls back to 14 if the
    package isn't importable."""
    try:
        from suprema.autorepair.engine import CATALOG
        return len(CATALOG)
    except Exception:
        return 14


def _suprema_state_file() -> Path | None:
    for p in _SUPREMA_STATE_CANDIDATES:
        if p.is_file():
            return p
    return None


@app.get("/api/suprema/status")
async def suprema_status():
    """Last-run summary for the SUPREMA autorepair panel. Reads the JSON
    state file written by the daily cron; returns an empty-but-valid shape
    when no scan has happened yet so the panel renders cleanly."""
    import json
    state_file = _suprema_state_file()
    if not state_file:
        return {
            "started_at": None,
            "findings_count": 0,
            "findings": [],
            "fixes_attempted": 0,
            "fixes_succeeded": 0,
            "patterns_total": _suprema_patterns_count(),
            "message": ("No scan state yet. The Mac mini's daily cron "
                        "(06:00 local) writes here on each run."),
        }
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        data["patterns_total"] = _suprema_patterns_count()
        # Cap findings to keep the API response under ~200KB
        if len(data.get("findings", [])) > 200:
            data["findings"] = data["findings"][:200]
            data["truncated"] = True
        return data
    except Exception as e:
        return {"error": str(e), "patterns_total": _suprema_patterns_count(),
                "findings_count": 0, "findings": []}


@app.post("/api/suprema/scan")
async def suprema_scan():
    """Trigger a fresh scan via the autorepair CLI. The package must be
    importable from this process. Runs scan-only (no fix) to keep the
    panel button safe."""
    import asyncio
    import subprocess
    import sys

    # Locate suprema package — prefer vendored copy, then workspace canonical
    candidates = [
        ROOT,                                        # vendored under wheellsverse-bots/
        Path("/Volumes/Wheellsverse"),               # workspace canonical
    ]
    suprema_root = next((p for p in candidates if (p / "suprema" / "autorepair" / "__init__.py").is_file()), None)
    if not suprema_root:
        return {"status": "error", "error": "suprema package not found on disk"}

    cmd = [sys.executable, "-m", "suprema.autorepair.cli", "scan", "--json"]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(suprema_root) + ":" + env.get("PYTHONPATH", "")
    env["SUPREMA_STDOUT"] = "0"

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(subprocess.run, cmd,
                              cwd=str(suprema_root),
                              env=env,
                              capture_output=True, text=True, timeout=180),
            timeout=200.0,
        )
    except asyncio.TimeoutError:
        return {"status": "error", "error": "scan timeout (>180s)"}
    except Exception as e:
        return {"status": "error", "error": str(e)}

    if result.returncode != 0:
        return {"status": "error",
                "stderr": (result.stderr or "")[-500:],
                "stdout_tail": (result.stdout or "")[-200:]}
    return {"status": "ok", "elapsed": "scan complete — refresh status to view"}


@app.post("/api/suprema/fix")
async def suprema_fix(payload: dict):
    """Apply a single auto-safe fix from the panel's per-finding 'Fix' button.

    Body: {pattern: str, project: str, location: str}

    Implementation: find a fresh scan, locate the matching finding by
    (pattern, project, location), dispatch its fixer if the pattern is
    auto-safe. Atomic — one finding, one fix, one commit (if successful).

    Returns {status, message, commit_sha?, risk_notes?}.
    """
    import asyncio
    import sys

    pattern = (payload.get("pattern") or "").strip()
    project = (payload.get("project") or "").strip()
    location = (payload.get("location") or "").strip()
    if not pattern or not project:
        return {"status": "error", "message": "pattern and project required"}

    # Locate suprema package — vendored first, then workspace canonical
    candidates = [ROOT, Path("/Volumes/Wheellsverse")]
    suprema_root = next((p for p in candidates
                        if (p / "suprema" / "autorepair" / "__init__.py").is_file()), None)
    if not suprema_root:
        return {"status": "error", "message": "suprema package not found"}

    # Run inline rather than subprocess — we need the engine for fixer dispatch
    sys.path.insert(0, str(suprema_root))
    try:
        try:
            from suprema.autorepair import engine as supr_engine
            from suprema.autorepair import auto_commit as supr_commit
        except ImportError as e:
            return {"status": "error", "message": f"engine import failed: {e}"}

        meta = supr_engine.CATALOG.get(pattern)
        if not meta:
            return {"status": "error", "message": f"unknown pattern: {pattern}"}
        if meta["safety"] != "auto-safe":
            return {"status": "error",
                    "message": f"pattern safety={meta['safety']}; not auto-fixable"}
        if not meta.get("fixer"):
            return {"status": "error", "message": "pattern has no registered fixer"}

        # Run only THIS pattern's scanner on the project to locate the finding
        proj_path = supr_engine.project_path(project)
        if not proj_path.is_dir():
            return {"status": "error", "message": f"project not found: {project}"}

        try:
            scanner_mod = supr_engine._load(meta["scanner"])
            results = await asyncio.wait_for(
                asyncio.to_thread(scanner_mod.scan, proj_path,
                                  supr_engine.LIVE_URLS.get(project)),
                timeout=60.0,
            )
        except asyncio.TimeoutError:
            return {"status": "error", "message": "scan timed out (>60s)"}
        except Exception as e:
            return {"status": "error", "message": f"scan crashed: {e}"}

        # Match by location (most stable identifier)
        match = next((r for r in results
                     if (isinstance(r, dict) and r.get("location") == location)),
                    None)
        if not match:
            return {"status": "error",
                    "message": "finding not found at that location anymore "
                               "— may have been fixed by another run"}

        # Build a Finding and dispatch the fixer
        finding = supr_engine.Finding(
            pattern=pattern, project=project,
            severity=match.get("severity", "medium"),
            location=match.get("location", ""),
            evidence=match.get("evidence", ""),
            fix_payload=match.get("fix_payload", {}),
        )
        try:
            fixer_mod = supr_engine._load(meta["fixer"])
            res = await asyncio.wait_for(
                asyncio.to_thread(fixer_mod.apply, proj_path, finding),
                timeout=60.0,
            )
        except asyncio.TimeoutError:
            return {"status": "error", "message": "fixer timed out (>60s)"}
        except Exception as e:
            return {"status": "error", "message": f"fixer crashed: {e}"}

        if not isinstance(res, supr_engine.FixResult):
            if isinstance(res, dict):
                res = supr_engine.FixResult(**res)
            else:
                return {"status": "error",
                        "message": f"fixer returned unexpected type {type(res).__name__}"}

        if not res.success:
            return {"status": "error", "message": res.message,
                    "risk_notes": res.risk_notes}

        # Commit atomically per-project
        if res.changed_files:
            cmt = supr_commit.commit_changes(
                proj_path, res.changed_files, pattern,
                f"- {pattern}: {res.message}\n  via /admin SUPREMA panel",
            )
            return {
                "status": "ok",
                "message": res.message,
                "changed_files": res.changed_files,
                "commit_sha": cmt.get("commit_sha"),
                "commit_message": cmt.get("message"),
                "risk_notes": res.risk_notes,
            }
        return {"status": "ok", "message": res.message,
                "risk_notes": res.risk_notes}
    finally:
        if str(suprema_root) in sys.path:
            sys.path.remove(str(suprema_root))


# ─── Aliases / minimal endpoints surfaced by SUPREMA frontend_backend_diff ──
#
# These four were in the panel's findings list as "called from frontend, no
# matching @app route". Each is either an alias to an existing handler with
# a different method/path, or a minimal stub that satisfies the frontend
# contract. Documented inline so future engineers can find the canonical
# handler easily.

@app.get("/api/stripe/portal")
async def stripe_portal_get(return_url: str = ""):
    """GET alias for the existing POST /api/stripe/portal handler in
    core/stripe_router.py. Frontend triggers this via a regular link/button
    click that expects a 302-or-JSON response containing a portal URL —
    so we accept GET, default return_url to the dashboard."""
    try:
        from core.stripe_engine import create_portal_session
        import os
        base = os.getenv("DASHBOARD_URL", "https://app.wheellsverse.com")
        ret = return_url or f"{base}/admin"
        # We don't have an authenticated user-email context here without
        # adding session lookup; the existing POST route accepts {user_email}
        # in the body. For the GET alias, surface a friendly error if email
        # context isn't available — operator should use the POST form for
        # the real flow.
        user_email = os.getenv("OPERATOR_EMAIL", "").strip()
        if not user_email:
            return {
                "status": "needs_user_context",
                "message": "Set OPERATOR_EMAIL env var, or use POST /api/stripe/portal "
                           "with {user_email, return_url}",
            }
        url = create_portal_session(user_email, ret)
        return {"url": url}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/narai/sched")
async def narai_sched_list_alias():
    """Alias: frontend calls /api/narai/sched but the canonical handler is
    /api/scheduler/jobs (per the workspace's scheduler subsystem)."""
    try:
        from core.scheduler_router import router as _sched_router  # noqa
    except ImportError:
        pass
    # Forward to the scheduler list — keep response shape simple
    try:
        sched = _get_scheduler()
        jobs = sched.get_jobs() if hasattr(sched, "get_jobs") else []
        return {"schedules": [
            {"id": getattr(j, "id", ""),
             "name": getattr(j, "name", ""),
             "next_run": str(getattr(j, "next_run_time", "")),
             "trigger": str(getattr(j, "trigger", ""))}
            for j in jobs
        ]}
    except Exception as e:
        return {"schedules": [], "note": f"scheduler unavailable: {e}"}


@app.post("/api/narai/sched/{sched_id}/trigger")
async def narai_sched_trigger_alias(sched_id: str):
    """Manually fire a scheduled narai job. Delegates to APScheduler's
    modify_job/run_job pattern — runs the job immediately regardless of
    its trigger."""
    try:
        sched = _get_scheduler()
        if not hasattr(sched, "get_job"):
            return {"status": "error", "message": "scheduler not available"}
        job = sched.get_job(sched_id)
        if not job:
            from fastapi import HTTPException
            raise HTTPException(404, f"schedule '{sched_id}' not found")
        # Modify to run immediately
        from datetime import datetime, timezone
        sched.modify_job(sched_id, next_run_time=datetime.now(timezone.utc))
        return {"status": "ok", "fired": sched_id, "at": datetime.now(timezone.utc).isoformat()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.patch("/api/narai/sched/{sched_id}")
async def narai_sched_patch_alias(sched_id: str, payload: dict):
    """Update a scheduled narai job — enable/disable/reschedule."""
    try:
        sched = _get_scheduler()
        if "paused" in payload:
            if payload["paused"]:
                sched.pause_job(sched_id)
            else:
                sched.resume_job(sched_id)
        return {"status": "ok", "id": sched_id}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/kdp/queue")
async def kdp_queue_list():
    """KDP publishing queue — list books awaiting upload. The KDP subsystem
    keeps its queue in data/kdp_queue.json (created lazily by the KDP
    uploader). Returns empty array if no queue file yet."""
    import json
    queue_file = ROOT / "data" / "kdp_queue.json"
    if not queue_file.is_file():
        return {"queue": [], "count": 0}
    try:
        data = json.loads(queue_file.read_text(encoding="utf-8"))
        items = data if isinstance(data, list) else data.get("queue", [])
        return {"queue": items, "count": len(items)}
    except Exception as e:
        return {"queue": [], "error": str(e)}


@app.get("/api/canva/export")
async def canva_export_list_alias():
    """List recent Canva exports. Canonical create: POST /api/canva/export/{design_id}."""
    return {"exports": [], "note": "Use POST /api/canva/export/{design_id} to trigger a new export"}


@app.get("/api/notion/page")
async def notion_page_list_alias():
    """List Notion pages. Canonical create: POST /api/notion/page."""
    return {"pages": [], "note": "Use POST /api/notion/page to create a new page"}


@app.get("/api/wordpress/post")
async def wordpress_post_list_alias():
    """Alias for /api/wordpress/posts (list)."""
    try:
        from core.wordpress_engine import list_recent_posts
        return {"posts": list_recent_posts(limit=20)}
    except Exception:
        return {"posts": []}


@app.get("/api/pipeline/batch")
async def pipeline_batch_status():
    """Status alias for POST /api/pipeline/batch. Returns recent batch jobs."""
    return {"batches": [], "note": "Use POST /api/pipeline/batch with {limit, platforms} to start a batch"}


@app.get("/api/money/record")
def money_record_status():
    """Status alias for POST /api/money/record: the manual entries of the last
    30 New York days, newest first, from the board's ledger, in the old
    record shape. {records: [], error: 'database not connected'} when the
    database cannot be read."""
    from core.board import money
    return money.manual_records(30)


@app.post("/api/narai/stream")
async def narai_stream_alias(payload: dict):
    """Alias for streaming NarAI chat. Falls back to non-streaming chat if
    SSE infra isn't accessible from this handler."""
    try:
        from infra.brain.interface import BrainClient
        msg = (payload or {}).get("message", "").strip()
        if not msg:
            return {"error": "message required"}
        client = BrainClient(user_id="operator", mode="narai")
        result = await client.chat(msg, tier=(payload or {}).get("tier", "fast"))
        return {"reply": result.get("content", ""), "mode": "non-streaming-fallback"}
    except Exception as e:
        return {"error": str(e), "mode": "stub"}


@app.post("/api/narai/tool")
async def narai_tool_invoke(payload: dict):
    """Invoke a NarAI tool by name."""
    tool = (payload or {}).get("tool", "").strip()
    args = (payload or {}).get("args", {})
    if not tool:
        return {"error": "tool name required"}
    try:
        from infra.brain.interface import BrainClient
        client = BrainClient(user_id="operator", mode="narai")
        if hasattr(client, "execute_tool"):
            return {"tool": tool, "result": await client.execute_tool(tool, args)}
        return {"error": f"tool dispatcher not wired"}
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/narai/upload")
async def narai_upload_endpoint(request: Request):
    """File upload for NarAI chat attachments. Stores under data/narai_uploads/."""
    import secrets
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    upload_dir = ROOT / "data" / "narai_uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    try:
        form = await request.form()
        file = form.get("file")
        if file is None or not hasattr(file, "filename"):
            return JSONResponse({"error": "no file in form"}, status_code=400)
        suffix = ("." + file.filename.rsplit(".", 1)[-1][:8]) if "." in file.filename else ""
        token = secrets.token_urlsafe(16)
        dest = upload_dir / (token + suffix)
        content = await file.read()
        if len(content) > 25 * 1024 * 1024:
            raise HTTPException(413, "file too large (>25MB)")
        dest.write_bytes(content)
        return {"ok": True, "id": token, "filename": file.filename,
                "size": len(content), "path": str(dest.relative_to(ROOT))}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/agent/run")
async def agent_run_alias(payload: dict):
    """Alias: forward to /api/superagent/cycle. Frontend's 'agent panel'
    expects {task} → {run_id, status} but the existing superagent runs a
    single cycle per call. Wrapping for compatibility."""
    task = (payload or {}).get("task", "").strip()
    if not task:
        return {"status": "error", "message": "task required"}
    try:
        # Reuse superagent infrastructure
        from core.superagent import run_cycle as _superagent_cycle
        import uuid
        run_id = str(uuid.uuid4())[:12]
        # Fire-and-forget — the frontend polls /api/agent/runs / cancel
        import asyncio
        asyncio.create_task(asyncio.to_thread(_superagent_cycle, task))
        return {"run_id": run_id, "status": "started", "task": task}
    except ImportError:
        return {"status": "error", "message": "superagent module not available"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/api/suprema/suppress")
async def suprema_suppress(payload: dict):
    """Operator action: mark a finding as 'won't fix' so it stops cluttering
    the panel. Stored in data/suprema-suppressions.json (committed to repo,
    survives across machines/deploys). Idempotent."""
    pattern = (payload.get("pattern") or "").strip()
    project = (payload.get("project") or "").strip()
    location = (payload.get("location") or "").strip()
    reason = (payload.get("reason") or "").strip()
    if not pattern or not project or not location:
        return {"status": "error",
                "message": "pattern, project, and location are required"}
    import sys
    candidates = [ROOT, Path("/Volumes/Wheellsverse")]
    suprema_root = next((p for p in candidates
                        if (p / "suprema" / "autorepair" / "__init__.py").is_file()), None)
    if not suprema_root:
        return {"status": "error", "message": "suprema package not found"}
    sys.path.insert(0, str(suprema_root))
    try:
        from suprema.autorepair import suppressions
        return suppressions.add(pattern, project, location, reason)
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        if str(suprema_root) in sys.path:
            sys.path.remove(str(suprema_root))


@app.post("/api/suprema/unsuppress")
async def suprema_unsuppress(payload: dict):
    """Reverse of /suppress — operator decided to look at the finding again."""
    pattern = (payload.get("pattern") or "").strip()
    project = (payload.get("project") or "").strip()
    location = (payload.get("location") or "").strip()
    if not pattern or not project or not location:
        return {"status": "error", "message": "pattern, project, location required"}
    import sys
    candidates = [ROOT, Path("/Volumes/Wheellsverse")]
    suprema_root = next((p for p in candidates
                        if (p / "suprema" / "autorepair" / "__init__.py").is_file()), None)
    if not suprema_root:
        return {"status": "error", "message": "suprema package not found"}
    sys.path.insert(0, str(suprema_root))
    try:
        from suprema.autorepair import suppressions
        return suppressions.remove(pattern, project, location)
    except Exception as e:
        return {"status": "error", "message": str(e)}
    finally:
        if str(suprema_root) in sys.path:
            sys.path.remove(str(suprema_root))


@app.get("/api/suprema/suppressions")
async def suprema_suppressions_list():
    """List all current suppressions for the panel's 'View suppressed' tab."""
    import sys
    candidates = [ROOT, Path("/Volumes/Wheellsverse")]
    suprema_root = next((p for p in candidates
                        if (p / "suprema" / "autorepair" / "__init__.py").is_file()), None)
    if not suprema_root:
        return {"suppressions": []}
    sys.path.insert(0, str(suprema_root))
    try:
        from suprema.autorepair import suppressions
        return {"suppressions": suppressions.list_all()}
    except Exception as e:
        return {"suppressions": [], "error": str(e)}
    finally:
        if str(suprema_root) in sys.path:
            sys.path.remove(str(suprema_root))


@app.get("/api/health")
async def health():
    import platform
    browser_ok = False
    try:
        from core.browser import is_available
        browser_ok = is_available()
    except Exception:
        pass

    memory_ok = True
    cpu_pct = None
    mem_pct = None
    try:
        import psutil as _ps
        cpu_pct = _ps.cpu_percent(interval=0.1)
        mem = _ps.virtual_memory()
        mem_pct = mem.percent
        memory_ok = mem.percent < 90
    except Exception:
        pass

    uptime = int(time.time() - _server_start)
    build_time = ""
    bt_file = ROOT / "BUILD_TIME"
    if bt_file.exists():
        try:
            build_time = bt_file.read_text().strip()
        except Exception:
            pass
    # Readiness must SURFACE an unusable authentication configuration. Failing closed protects the
    # data but is invisible from outside — an operator would see 401s and reasonably suspect their
    # own credential. This names the real cause. Bounded enum, never a value, never protected
    # content: with the gates closed, knowing the config is broken grants an attacker nothing.
    # Deliberately NOT a boot abort — turning a missing variable into a total outage would be a
    # worse failure than the one being fixed.
    try:
        _auth_state, _ = auth_config_state()
    except Exception:                                  # noqa: BLE001
        _auth_state = AUTH_MISCONFIGURED
    return {
        "status":   "ok" if memory_ok else "degraded",
        "auth_config": _auth_state,
            # An incomplete route set is a deployment fault, not a feature gap: it means this
            # instance serves a smaller application than the one that was audited. Surfaced here so
            # a readiness probe can refuse rather than report a healthy, quietly-reduced build.
            "routers": ("OK" if router_manifest_status()[0] else "INCOMPLETE"),
            "routers_missing": router_manifest_status()[1],
            # Whether a consumed WebSocket ticket survives a container restart. False means the
            # replay marker lives in the container filesystem and a redeploy reopens a 30-second
            # window. Reported rather than assumed — staging has no volume and production does, and
            # that difference was invisible until it was measured.
            "ws_ticket_store": ("PERSISTENT" if _ws_store_persistent() else "EPHEMERAL"),
        "uptime":   uptime,
        "uptime_human": f"{uptime // 3600}h {(uptime % 3600) // 60}m",
        "browser":  browser_ok,
        "version":  "nexora-v6-agent-workforce",
        "git_sha":  _GIT_SHA,
        "build_time": build_time,
        "deploy_id": os.getenv("RAILWAY_DEPLOYMENT_ID", "")[:12],
        "nx_routes": True,
        "narai_autopilot": True,
        "system": {
            "cpu_pct": cpu_pct,
            "mem_pct": mem_pct,
            "platform": platform.system(),
        },
    }


@app.get("/api/security/status")
async def security_status():
    """Security overview."""
    api_key_set = bool(os.getenv("API_KEY", ""))
    return {
        "api_key_auth": "enabled" if api_key_set else "disabled — set API_KEY env var to enable",
        "rate_limiting": f"{_RATE_LIMIT_REQUESTS} req/{_RATE_LIMIT_WINDOW}s per IP",
        "security_headers": "enabled",
        "audit_logging": "enabled",
        "https": "enforced by Railway",
        "recommendations": [] if api_key_set else ["Set API_KEY environment variable to require authentication"],
    }


@app.get("/api/health/bots")
async def bot_health():
    from core.health import get_health_registry
    hr = get_health_registry()
    return {
        "summary": hr.get_summary(),
        "bots": hr.get_all(),
    }


@app.get("/api/health/summary")
async def health_summary():
    from core.health import get_health_registry
    return get_health_registry().get_summary()


# ─── Memory ───────────────────────────────────────────────────────────────────

class MemorySaveRequest(BaseModel):
    key: str
    content: str
    source: str = ""
    tags: List[str] = []
    project: str = "global"

class MemorySearchRequest(BaseModel):
    query: str
    project: str = "global"
    limit: int = 10
    tags: Optional[List[str]] = None


@app.get("/api/memory")
async def list_memory(project: str = "global", limit: int = 50):
    from core.memory import get_memory
    mem = get_memory()
    return {
        "entries": mem.list_all(project=project, limit=limit),
        "stats": mem.get_stats(project=project),
    }


@app.post("/api/memory/save")
async def save_memory(req: MemorySaveRequest):
    from core.memory import get_memory
    mem = get_memory()
    mem.save(
        key=req.key,
        content=req.content,
        project=req.project,
        source=req.source,
        tags=req.tags,
    )
    _add_log(f"Memory saved: {req.key}", "INFO")
    return {"status": "saved", "key": req.key}


@app.post("/api/memory/search")
async def search_memory(req: MemorySearchRequest):
    from core.memory import get_memory
    mem = get_memory()
    results = mem.search(req.query, project=req.project, limit=req.limit,
                         tags=req.tags)
    return {"results": results, "count": len(results)}


@app.delete("/api/memory/{key}")
async def delete_memory(key: str, project: str = "global"):
    from core.memory import get_memory
    ok = get_memory().global_store.delete(key)
    return {"status": "deleted" if ok else "not_found"}


# ─── Decision Engine ──────────────────────────────────────────────────────────

_decision_engine = None


def _get_de():
    global _decision_engine
    if _decision_engine is None:
        from core.decision_engine import get_decision_engine
        from core.health import get_health_registry
        from core.memory import get_memory
        _decision_engine = get_decision_engine(
            orchestrator=_get_orch(),
            pipeline_engine=_get_pipeline(),
            health_registry=get_health_registry(),
            memory=get_memory(),
        )
    return _decision_engine


@app.get("/api/decisions")
async def get_decisions(limit: int = 50):
    de = _get_de()
    return {
        "status": de.get_status(),
        "rules": de.get_rules(),
        "log": de.get_log(limit),
    }


@app.post("/api/decisions/start")
async def start_decision_engine(background_tasks: BackgroundTasks, interval: int = 10):
    de = _get_de()
    background_tasks.add_task(lambda: de.start(interval))
    _add_log(f"Decision engine started (every {interval}min)", "INFO")
    return {"status": "started", "interval_minutes": interval}


@app.post("/api/decisions/stop")
async def stop_decision_engine():
    de = _get_de()
    de.stop()
    _add_log("Decision engine stopped", "INFO")
    return {"status": "stopped"}


@app.post("/api/decisions/cycle")
async def run_decision_cycle(background_tasks: BackgroundTasks):
    """Manually trigger one decision cycle."""
    de = _get_de()

    def _run():
        results = de.run_cycle()
        _add_log(f"Decision cycle: {len(results)} actions triggered", "INFO")

    background_tasks.add_task(_run)
    return {"status": "cycle_started"}


@app.patch("/api/decisions/rules/{rule_name}")
async def toggle_rule(rule_name: str, enabled: bool):
    de = _get_de()
    ok = de.enable_rule(rule_name, enabled)
    return {"status": "updated" if ok else "not_found", "rule": rule_name, "enabled": enabled}


@app.get("/api/decisions/state")
async def get_system_state():
    from core.health import get_health_registry
    from core.decision_engine import build_system_state
    state = build_system_state(_get_orch(), get_health_registry())
    return state


@app.post("/api/decision/run")
async def run_full_intelligence(background_tasks: BackgroundTasks):
    """
    Trigger the full autonomous intelligence cycle:
      1. evaluate_market()        — crypto price alerts
      2. evaluate_trends()        — trending topics → content pipeline
      3. evaluate_system_health() — retry failed bots, escalate
      4. run_cycle()              — time/state-based rules

    Runs in background; returns a summary when complete via logs.
    Use GET /api/decisions to check updated log/status.
    """
    de = _get_de()
    result_holder: Dict[str, Any] = {}

    def _run():
        summary = de.run()
        result_holder.update(summary)
        _add_log(
            f"Intelligence cycle — {summary['total_actions']} actions | "
            f"market:{summary['market_actions']} "
            f"trend:{summary['trend_actions']} "
            f"health:{summary['health_actions']} "
            f"rules:{summary['rule_actions']} | "
            f"alerts:{summary['alerts_sent']}",
            "INFO",
        )

    background_tasks.add_task(_run)
    _add_log("Full intelligence cycle triggered via API", "INFO")
    return {
        "status": "started",
        "message": "Intelligence cycle running in background. "
                   "Check GET /api/decisions for results.",
    }


# ─── Projects ─────────────────────────────────────────────────────────────────

class ProjectCreateRequest(BaseModel):
    slug: str
    name: str = ""
    brand: str = ""
    niche: str = ""
    goal: str = ""
    tone: str = "professional, engaging"
    model: str = "gpt-4o-mini"

class ProjectUpdateRequest(BaseModel):
    name: Optional[str] = None
    brand: Optional[str] = None
    niche: Optional[str] = None
    goal: Optional[str] = None
    tone: Optional[str] = None
    model: Optional[str] = None
    active: Optional[bool] = None
    metadata: Optional[Dict[str, Any]] = None


@app.get("/api/projects")
async def list_projects():
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    return {
        "active": pm.active_slug,
        "projects": pm.list_projects(),
    }


@app.post("/api/projects")
async def create_project(req: ProjectCreateRequest):
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    config = {k: v for k, v in req.dict().items() if v and k != "slug"}
    proj = pm.create_project(req.slug, config)
    _add_log(f"Project created: {req.slug}", "INFO")
    return proj.to_dict()


@app.post("/api/projects/{slug}/switch")
async def switch_project(slug: str):
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    proj = pm.switch_project(slug)
    _add_log(f"Switched to project: {slug}", "INFO")
    return {"status": "switched", "project": proj.to_dict()}


@app.patch("/api/projects/{slug}")
async def update_project(slug: str, req: ProjectUpdateRequest):
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    updates = {k: v for k, v in req.dict().items() if v is not None}
    proj = pm.update_project(slug, updates)
    if not proj:
        raise HTTPException(404, f"Project '{slug}' not found")
    return proj.to_dict()


@app.delete("/api/projects/{slug}")
async def delete_project(slug: str):
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    ok = pm.delete_project(slug)
    return {"status": "deleted" if ok else "not_found"}


@app.get("/api/projects/{slug}/outputs")
async def get_project_outputs(slug: str):
    from core.project_manager import get_project_manager
    pm = get_project_manager()
    return pm.get_project_outputs(slug)


@app.get("/api/projects/active/context")
async def get_active_context():
    from core.project_manager import get_project_manager
    return get_project_manager().get_active_context()


# ─── Integrations (Real Data) ─────────────────────────────────────────────────

@app.get("/api/integrations/market")
async def get_market_summary():
    """Aggregated snapshot: top crypto, stocks, fear & greed, top news."""
    from core.integrations import get_integrations
    return get_integrations().get_market_summary()


@app.get("/api/integrations/news")
async def get_news(query: str = "AI automation entrepreneurship"):
    from core.integrations import get_integrations
    return get_integrations().get_news(query)


@app.get("/api/integrations/crypto")
async def get_crypto():
    from core.integrations import get_integrations
    return get_integrations().get_crypto_prices()


@app.get("/api/integrations/stocks")
async def get_stocks(tickers: str = ""):
    from core.integrations import get_integrations
    hub = get_integrations()
    ticker_list = [t.strip().upper() for t in tickers.split(",") if t.strip()] if tickers else None
    return hub.get_stock_prices(ticker_list)


@app.get("/api/integrations/trends")
async def get_trends(keywords: str = ""):
    from core.integrations import get_integrations
    hub = get_integrations()
    kw_list = [k.strip() for k in keywords.split(",") if k.strip()] if keywords else None
    return hub.get_google_trends(kw_list)


@app.get("/api/integrations/reddit")
async def get_reddit(subreddit: str = "entrepreneur"):
    from core.integrations import get_integrations
    return get_integrations().get_reddit_hot(subreddit)


@app.get("/api/integrations/content-intel")
async def get_content_intelligence():
    """Combined feed for content/marketing bots: trends + news + Reddit."""
    from core.integrations import get_integrations
    return get_integrations().get_content_intelligence()


@app.get("/api/integrations/cache")
async def get_integrations_cache():
    from core.integrations import get_integrations
    return get_integrations().get_cache_status()


@app.delete("/api/integrations/cache")
async def clear_integrations_cache(prefix: str = ""):
    from core.integrations import get_integrations
    get_integrations().clear_cache(prefix)
    return {"status": "cleared", "prefix": prefix or "all"}


# ─── Output Automation ────────────────────────────────────────────────────────

class AutomationSendRequest(BaseModel):
    bot_name: str
    title: str
    content: str
    channels: List[str] = ["queue"]
    export_formats: List[str] = ["html"]
    project_slug: str = "wheellsverse"

class AlertRequest(BaseModel):
    title: str
    message: str
    channels: List[str] = ["slack", "discord"]

class AutoPostRequest(BaseModel):
    content: str
    platform: str = "slack"
    topic: str = ""

class ExportRequest(BaseModel):
    title: str
    content: str
    project_slug: str = "wheellsverse"
    format: str = "html"


@app.get("/api/automation/status")
async def automation_status():
    """Check which delivery channels are configured."""
    from core.output_automation import get_automator
    return get_automator().get_status()


@app.post("/api/automation/send")
async def automation_send(req: AutomationSendRequest, background_tasks: BackgroundTasks):
    """Send bot output to email/Slack/Discord/file."""
    from core.output_automation import get_automator
    auto = get_automator()
    output_dir = ROOT / "projects" / req.project_slug / "outputs" / "automation"

    def _send():
        result = auto.send_to_all(
            bot_name=req.bot_name,
            title=req.title,
            content=req.content,
            channels=req.channels,
            output_dir=output_dir if req.export_formats else None,
            export_formats=req.export_formats,
        )
        _add_log(f"Automation send: {req.bot_name} → {req.channels}", "INFO")
        return result

    background_tasks.add_task(_send)
    return {"status": "queued", "bot": req.bot_name, "channels": req.channels}


@app.post("/api/automation/alert")
async def send_alert(req: AlertRequest):
    from core.output_automation import get_automator
    return get_automator().send_alert(req.title, req.message, req.channels)


@app.post("/api/automation/post")
async def auto_post(req: AutoPostRequest):
    """Auto-post content to a channel (Slack/Discord/email)."""
    from core.output_automation import get_automator
    return get_automator().auto_post_content(req.content, req.platform, req.topic)


@app.post("/api/automation/digest")
async def flush_digest(background_tasks: BackgroundTasks):
    """Flush the report queue and send as a batched digest."""
    from core.output_automation import get_automator

    def _flush():
        result = get_automator().flush_digest()
        _add_log(f"Digest flushed: {result.get('count', 0)} items", "INFO")

    background_tasks.add_task(_flush)
    return {"status": "flushing"}


@app.post("/api/automation/export")
async def export_report(req: ExportRequest):
    from core.output_automation import get_automator
    path = get_automator().export_report(req.title, req.content, req.project_slug, req.format)
    if path:
        return {"status": "exported", "path": str(path.relative_to(ROOT)), "format": req.format}
    return {"status": "error", "reason": "Export failed"}


@app.get("/api/automation/log")
async def automation_log(limit: int = 100):
    from core.output_automation import get_automator
    return get_automator().get_delivery_log(limit)


@app.get("/api/automation/queue")
async def automation_queue():
    """View items currently in the report queue."""
    from core.output_automation import get_automator
    auto = get_automator()
    return {"size": auto.queue.size(), "items": auto.queue.get_items()}


# ─── Log files (rotation-aware) ───────────────────────────────────────────────

@app.get("/api/logs/files")
async def list_log_files():
    """List all rotated log files with sizes."""
    files = []
    for f in sorted(LOGS_DIR.iterdir()):
        if f.is_file() and f.suffix in (".log", ""):
            files.append({
                "name": f.name,
                "size": f.stat().st_size,
                "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
            })
    return files


@app.get("/api/logs/tail")
async def tail_log_file(filename: str = "system.log", lines: int = 200):
    """Read last N lines from a rotated log file."""
    log_path = LOGS_DIR / filename
    if not log_path.exists() or not log_path.is_relative_to(LOGS_DIR):
        raise HTTPException(404, "Log file not found")
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        tail_lines = text.splitlines()[-lines:]
        return {"file": filename, "lines": tail_lines, "total_shown": len(tail_lines)}
    except Exception as e:
        raise HTTPException(500, str(e))


# ─── Content Pipeline ────────────────────────────────────────────────────────

class ContentRunRequest(BaseModel):
    topics: Optional[List[str]] = None
    top_n:  int = 2
    publish: bool = False
    publish_platforms: List[str] = ["static"]


class PublishRequest(BaseModel):
    content: str
    title: str = ""
    platforms: Optional[List[str]] = None   # None = all
    video_url: Optional[str] = None
    hashtags: Optional[List[str]] = None
    slug: str = ""


class LinkedInPostRequest(BaseModel):
    topic: str = ""
    text: str = ""
    niche: str = "general"
    image_url: str = ""
    generate: bool = True


@app.post("/api/content/run")
async def run_content_pipeline(req: ContentRunRequest, background_tasks: BackgroundTasks):
    """
    Trigger the full money-making content pipeline:
      trend fetch → topic scoring → generate (blog+Twitter+LinkedIn)
      → SEO → monetization → save → optional publish
    """
    from core.memory import get_memory
    from core.intelligence import get_intelligence
    from pipelines.content_pipeline import get_content_pipeline

    cp = get_content_pipeline(memory=get_memory(), intelligence=get_intelligence())
    result_holder: Dict[str, Any] = {}

    def _run():
        result = cp.run(
            topics=req.topics,
            top_n=req.top_n,
            publish=req.publish,
            publish_platforms=req.publish_platforms,
        )
        result_holder.update(result)
        _add_log(
            f"Content pipeline — {result.get('pieces_created',0)} pieces | "
            f"{result.get('pieces_published',0)} published | "
            f"{len(result.get('errors',[]))} errors",
            "INFO",
        )

    background_tasks.add_task(_run)
    _add_log("Content pipeline triggered", "INFO")
    return {"status": "started", "message": "Content pipeline running in background"}


@app.get("/api/content/history")
async def content_history(limit: int = 20):
    """Return last N content pipeline runs."""
    from pipelines.content_pipeline import get_content_pipeline
    cp = get_content_pipeline()
    return {"history": cp.get_history(limit), "analytics": cp.get_analytics()[:10]}


@app.get("/api/content/analytics")
async def content_analytics():
    """Detailed content analytics from all pipeline runs."""
    from pipelines.content_pipeline import get_content_pipeline
    return {"analytics": get_content_pipeline().get_analytics()}


@app.post("/api/content/publish")
async def publish_content_endpoint(req: PublishRequest, background_tasks: BackgroundTasks):
    """Publish a specific content piece to specified platforms."""
    from core.publisher import get_publisher
    from pipelines.content_pipeline import OUTPUTS_DIR
    import json

    # Find latest content JSON
    content_dirs = sorted(OUTPUTS_DIR.iterdir(),
                          key=lambda d: d.stat().st_mtime, reverse=True)
    if not content_dirs or req.piece_index >= len(content_dirs):
        raise HTTPException(404, "No content found. Run /api/content/run first.")

    target_dir = content_dirs[req.piece_index]
    json_file  = target_dir / "content_data.json"
    if not json_file.exists():
        raise HTTPException(404, "Content data file not found")

    piece = json.loads(json_file.read_text(encoding="utf-8"))

    def _pub():
        result = get_publisher().publish_content(piece, platforms=req.platforms)
        _add_log(
            f"Published '{piece.get('topic','')[:40]}' → "
            f"{result['success_count']}/{result['total_platforms']} platforms",
            "INFO",
        )

    background_tasks.add_task(_pub)
    return {"status": "publishing", "topic": piece.get("topic",""), "platforms": req.platforms}


# ─── Publisher Status ─────────────────────────────────────────────────────────

@app.get("/api/publish/status")
async def publisher_status():
    from core.publisher import get_publisher
    pub = get_publisher()
    return {
        "configured_platforms": pub.get_configured_platforms(),
        "wordpress": pub.wordpress.is_configured,
        "medium":    pub.medium.is_configured,
        "ghost":     pub.ghost.is_configured,
        "static":    True,
    }


# ─── Monetization ─────────────────────────────────────────────────────────────

@app.get("/api/monetization/stats")
async def monetization_stats():
    from core.monetization import get_monetization_engine
    return get_monetization_engine().get_injection_stats()


@app.post("/api/monetization/lead-magnet")
async def generate_lead_magnet(topic: str = "AI Automation", background_tasks: BackgroundTasks = None):
    from core.monetization import get_monetization_engine
    engine = get_monetization_engine()

    def _gen():
        engine.generate_lead_magnet_pdf(topic)
        _add_log(f"Lead magnet PDF generated: {topic[:40]}", "INFO")

    if background_tasks:
        background_tasks.add_task(_gen)
        return {"status": "generating", "topic": topic}
    path = engine.generate_lead_magnet_pdf(topic)
    if path:
        return {"status": "generated", "path": str(path.relative_to(ROOT))}
    return {"status": "error", "reason": "PDF generation failed"}


# ─── Intelligence System ──────────────────────────────────────────────────────

@app.get("/api/intelligence/summary")
async def intelligence_summary():
    from core.intelligence import get_intelligence
    return get_intelligence().get_summary()


@app.get("/api/intelligence/strategy")
async def intelligence_strategy():
    from core.intelligence import get_intelligence
    return get_intelligence().get_strategy()


@app.get("/api/intelligence/records")
async def intelligence_records(limit: int = 50):
    from core.intelligence import get_intelligence
    return {
        "records":    get_intelligence().get_all_records(limit),
        "pipeline_performance": get_intelligence().get_pipeline_performance(),
    }


@app.post("/api/intelligence/record-engagement")
async def record_engagement(
    content_id: str,
    views:    int = 0,
    clicks:   int = 0,
    shares:   int = 0,
    comments: int = 0,
):
    from core.intelligence import get_intelligence
    rec = get_intelligence().record_engagement(content_id, views, clicks, shares, comments)
    if not rec:
        raise HTTPException(404, f"Content ID '{content_id}' not found")
    return {"status": "updated", "performance_score": rec.performance_score}


@app.post("/api/intelligence/report")
async def generate_intelligence_report(background_tasks: BackgroundTasks):
    from core.intelligence import get_intelligence
    def _gen():
        get_intelligence().generate_improvement_report()
        _add_log("Intelligence improvement report generated", "INFO")
    background_tasks.add_task(_gen)
    return {"status": "generating", "location": "outputs/reports/"}


# ─── Email Lead Capture ───────────────────────────────────────────────────────

class LeadRequest(BaseModel):
    email: str
    name:  str = ""
    source: str = "landing_page"
    topic:  str = ""
    metadata: Optional[Dict[str, Any]] = None


@app.post("/api/lead")
async def capture_lead(req: LeadRequest):
    """
    Capture an email lead from landing page or any form.
    Saves to data/leads/leads.json + leads.csv
    Tracks in analytics + intelligence.
    """
    from core.email_capture import get_email_capture
    cap    = get_email_capture()
    result = cap.capture(
        email=req.email,
        name=req.name,
        source=req.source,
        topic=req.topic,
        metadata=req.metadata,
    )
    if result["status"] == "new":
        # Track in analytics
        try:
            from core.analytics import get_analytics
            get_analytics().track_lead(source=req.source)
        except Exception:
            pass
        # Record in intelligence (boosts topic score)
        try:
            from core.intelligence import get_intelligence
            get_intelligence().record_lead(topic=req.topic, source=req.source)
        except Exception:
            pass
        # Auto-add to ConvertKit
        try:
            from core.drip import enroll_in_drip
            enroll_in_drip(email=req.email, first_name=req.name, source=req.source)
        except Exception:
            pass
        try:
            from core.telegram import notify_new_lead
            notify_new_lead(email=req.email, source=req.source, topic=req.topic)
        except Exception:
            pass
        _add_log(f"Lead captured + drip enrolled: {req.email[:30]} from {req.source}", "INFO")
    return {"status": result["status"], "message": "Thanks! You'll hear from us soon."}


# ─── Beehiiv webhook receiver ─────────────────────────────────────────────────
# Beehiiv → WheellsVerse one-way sync. Beehiiv sends subscription events to this
# URL; we mirror them into the same leads store as /api/lead so the funnel stays
# unified regardless of where the email came from.

@app.post("/api/beehiiv/webhook")
async def beehiiv_webhook(request: Request):
    """Receive subscription events from Beehiiv and mirror to local leads.

    Auth: the Svix signature Beehiiv delivers with. THE REMOVED CODE, kept as the record:

        expected = os.getenv("BEEHIIV_WEBHOOK_TOKEN", "").strip()
        if expected:
            provided = request.query_params.get("token", "").strip()
            ...
        # "If it isn't set, we accept any request (the URL itself is the shared secret)."

    Two defects in four lines. A URL is not a private channel — it lands in Cloudflare edge logs,
    Railway access logs, Referer headers sent to third parties, browser history and analytics, none
    of which a secret can be revoked from. And an unset variable meant accept everything, the same
    fail-open that made the owner surface anonymous two incidents earlier.

    Beehiiv delivers through Svix: HMAC-SHA256 over `{svix-id}.{svix-timestamp}.{raw body}`, keyed by
    the decoded half of a `whsec_` secret. That binds the body, the id AND the timestamp, so a
    captured delivery cannot be edited or replayed with a fresh timestamp. `?token=` is now inert.
    """
    raw = await _webhook_body(request)
    _webhook_gate(*_wa.verify_svix(raw,
                                   request.headers.get("svix-id"),
                                   request.headers.get("svix-timestamp"),
                                   request.headers.get("svix-signature"),
                                   os.getenv("BEEHIIV_WEBHOOK_SECRET")), provider="beehiiv")
    try:
        payload = json.loads(raw)
    except Exception as e:
        logger.warning(f"beehiiv webhook: invalid JSON: {e}")
        raise HTTPException(400, "Invalid JSON")

    # svix-id is the delivery identifier; Svix reuses it across retries of the same message.
    if not _wa.claim_event("beehiiv", request.headers.get("svix-id") or ""):
        return {"ok": True, "duplicate": True}

    event = (payload.get("event") or payload.get("type") or "").lower()
    data = payload.get("data") or payload

    # Persist raw event for audit (jsonl, append-only, never blocks the response)
    try:
        from pathlib import Path
        import json as _json
        out = Path("data/leads/beehiiv_events.jsonl")
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("a") as f:
            f.write(_json.dumps({
                "received_at": time.time(),
                "event": event,
                "payload": payload,
            }) + "\n")
    except Exception as e:
        logger.warning(f"beehiiv webhook: audit log write failed: {e}")

    # Mirror subscription events into the leads store. Beehiiv emits a few
    # related event names depending on the publication's signup flow — accept
    # all of them so we don't miss leads if the user toggles double opt-in.
    if event in {
        "subscription.created", "subscription.confirmed",
        "subscriber.created", "subscriber.confirmed",
    }:
        email = (data.get("email") or "").strip().lower()
        if email and "@" in email:
            from core.email_capture import get_email_capture
            result = get_email_capture().capture(
                email=email,
                name=(data.get("first_name") or data.get("name") or "").strip(),
                source="beehiiv",
                topic="newsletter",
                metadata={"beehiiv_event": event, "beehiiv_id": data.get("id", "")},
            )
            if result["status"] == "new":
                _add_log(f"Beehiiv lead synced: {email[:30]}", "INFO")
        else:
            logger.warning(f"beehiiv webhook: missing email in {event}")

    return {"received": True, "event": event}


@app.get("/api/leads")
async def list_leads(limit: int = 100, source: str = ""):
    from core.email_capture import get_email_capture
    cap = get_email_capture()
    return {
        "leads": cap.get_leads(limit=limit, source=source),
        "stats": cap.get_stats(),
    }


@app.get("/api/leads/stats")
async def lead_stats():
    from core.email_capture import get_email_capture
    return get_email_capture().get_stats()


@app.post("/api/leads/sync-convertkit")
async def sync_leads_to_convertkit():
    """
    Backfill all local leads into ConvertKit.
    Skips emails already tagged 'ck_synced' in their metadata.
    """
    from core.email_capture import get_email_capture
    from core.drip import enroll_in_drip
    cap = get_email_capture()
    leads = cap.get_leads(limit=10000)
    synced, skipped, failed = 0, 0, 0
    for lead in leads:
        if lead.get("metadata", {}).get("ck_synced"):
            skipped += 1
            continue
        try:
            result = enroll_in_drip(
                email=lead["email"],
                first_name=lead.get("name", ""),
                source=lead.get("source", "backfill"),
            )
            if result.get("status") != "skipped":
                # Mark synced in local record
                lead.setdefault("metadata", {})["ck_synced"] = True
                synced += 1
            else:
                skipped += 1
        except Exception as e:
            failed += 1
            _add_log(f"CK sync failed for {lead['email'][:20]}: {e}", "ERROR")
    # Persist updated metadata
    try:
        import json as _json
        from pathlib import Path as _Path
        _f = _Path(__file__).parent.parent / "data" / "leads" / "leads.json"
        _f.write_text(_json.dumps(leads, indent=2, ensure_ascii=False))
    except Exception:
        pass
    _add_log(f"ConvertKit sync: {synced} synced, {skipped} skipped, {failed} failed", "INFO")
    return {"synced": synced, "skipped": skipped, "failed": failed, "total": len(leads)}


@app.get("/api/leads/scored")
async def scored_leads():
    """
    Return all leads with a 0-100 score based on source, topic, and recency.
    High score = higher purchase intent.
    """
    from core.email_capture import get_email_capture
    from datetime import datetime
    SOURCE_SCORES = {
        "blog_cta": 30, "blog_index": 25, "landing_page": 20,
        "twitter": 15, "tiktok": 15, "smoke_test": 0,
    }
    TOPIC_SCORES = {
        "crypto": 35, "bitcoin": 35, "investing": 30, "stocks": 30,
        "passive income": 25, "ai tools": 20, "side hustle": 20,
    }
    now = datetime.now()
    leads = get_email_capture().get_leads(limit=10000)
    scored = []
    for lead in leads:
        score = 0
        src = lead.get("source", "").lower()
        topic = lead.get("topic", "").lower()
        captured = lead.get("captured_at", "")
        score += SOURCE_SCORES.get(src, 10)
        for kw, pts in TOPIC_SCORES.items():
            if kw in topic:
                score += pts
                break
        # Recency bonus: max 20 pts if captured in last 24h, decays over 30 days
        try:
            dt = datetime.fromisoformat(captured)
            days_old = (now - dt).days
            score += max(0, 20 - days_old)
        except Exception:
            pass
        # CK synced bonus
        if lead.get("metadata", {}).get("ck_synced"):
            score += 5
        scored.append({**lead, "score": min(score, 100)})
    scored.sort(key=lambda x: x["score"], reverse=True)
    return {"leads": scored, "total": len(scored)}


@app.post("/api/report/weekly")
async def generate_weekly_report():
    """
    AI-generated weekly performance report.
    Pulls all live metrics and uses GPT to write a branded HTML summary.
    """
    from core.email_capture import get_email_capture
    from core.click_tracker import get_stats as click_stats

    # Gather metrics
    try:
        from core.impact import get_earnings
        earned_7d_raw = get_earnings(days=7)
        earned_7d = earned_7d_raw.get("total_earned", 0) or 0
    except Exception:
        earned_7d = 0.0

    lead_stats_data = get_email_capture().get_stats()
    clicks_data = await asyncio.to_thread(click_stats)      # the clicks table: database reads
    total_articles = 20
    total_leads = lead_stats_data.get("total_leads", 0)
    leads_today = lead_stats_data.get("leads_today", 0)
    total_clicks = clicks_data.get("total_clicks")           # None: the clicks cannot be read
    top_partner = max(
        clicks_data.get("by_partner", {}).items(),
        key=lambda x: x[1], default=("none", 0)
    )[0]

    from datetime import datetime
    week = datetime.now().strftime("%B %d, %Y")

    prompt = f"""You are the AI report writer for WheellsVerse — a professional AI content and affiliate marketing agency.

Write a concise, professional weekly performance report as styled HTML. Use inline CSS. Dark theme (#0d0f14 bg, #00d4ff cyan accents, #e0e6f0 text).

This week's data (week ending {week}):
- Articles live on blog: {total_articles}
- New email leads: {total_leads} total, {leads_today} today
- Affiliate clicks tracked: {total_clicks if total_clicks is not None else 'not connected'}
- Top affiliate program by clicks: {top_partner}
- Revenue earned (7 days): ${earned_7d:.2f}

Write a report with:
1. A headline "WheellsVerse — Weekly Performance Report"
2. An executive summary paragraph (3 sentences, specific numbers)
3. 3 stat cards (Revenue, Leads, Clicks) as styled boxes
4. What's working (2 bullet points based on the data)
5. Recommended action for next week (1 specific, actionable item)
6. A professional closing line

Keep total length under 600 words. Use clean HTML with inline styles. No markdown."""

    import os
    from openai import OpenAI
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    resp = client.chat.completions.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}],
        max_tokens=1500,
        temperature=0.6,
    )
    import re as _re
    html = resp.choices[0].message.content.strip()
    html = _re.sub(r"^```html?\s*", "", html).rstrip("`").strip()
    _add_log("Weekly report generated", "INFO")
    return {"html": html, "generated_at": datetime.now().isoformat(), "metrics": {
        "articles": total_articles, "leads": total_leads,
        "clicks": total_clicks, "revenue_7d": earned_7d,
    }}


# ─── Analytics ────────────────────────────────────────────────────────────────

@app.get("/api/analytics")
async def get_analytics_summary():
    """Today's analytics + 30-day summary."""
    from core.analytics import get_analytics
    return get_analytics().get_full_summary()


@app.get("/api/analytics/today")
async def get_analytics_today():
    from core.analytics import get_analytics
    return get_analytics().get_today()


@app.get("/api/analytics/summary")
async def get_analytics_period(days: int = 30):
    from core.analytics import get_analytics
    return get_analytics().get_summary(days=days)


@app.post("/api/analytics/report")
async def generate_analytics_report(background_tasks: BackgroundTasks):
    """Generate and save the daily analytics report."""
    from core.analytics import get_analytics
    def _gen():
        get_analytics().generate_daily_report()
        _add_log("Daily analytics report generated", "INFO")
    background_tasks.add_task(_gen)
    return {"status": "generating", "location": "outputs/reports/"}


@app.get("/api/intelligence/conversions")
async def get_conversion_stats():
    """Get conversion rate stats from intelligence system."""
    from core.intelligence import get_intelligence
    return get_intelligence().get_conversion_stats()


# ─── Browser Automation (Playwright) ─────────────────────────────────────────

class ScreenshotRequest(BaseModel):
    url: str
    filename: str = ""

class TwitterPostRequest(BaseModel):
    tweets: List[str]

class ScrapeRequest(BaseModel):
    url: str
    selector: str = ""
    wait_for: str = ""


@app.get("/api/browser/status")
async def browser_status():
    """Check if Playwright browsers are installed and ready."""
    try:
        from core.browser import is_available
        available = is_available()
        twitter_set  = bool(os.getenv("TWITTER_EMAIL") and os.getenv("TWITTER_PASSWORD"))
        linkedin_set = bool(os.getenv("LINKEDIN_EMAIL") and os.getenv("LINKEDIN_PASSWORD"))
        return {
            "playwright_available": available,
            "twitter_configured":   twitter_set,
            "linkedin_configured":  linkedin_set,
            "auto_post_twitter":    os.getenv("AUTO_POST_TWITTER", "false").lower() == "true",
            "auto_post_linkedin":   os.getenv("AUTO_POST_LINKEDIN", "false").lower() == "true",
        }
    except ImportError:
        return {"playwright_available": False, "reason": "playwright not installed"}


@app.post("/api/browser/screenshot")
async def take_screenshot(req: ScreenshotRequest, background_tasks: BackgroundTasks):
    """Take a full-page screenshot of any URL."""
    from core.browser import is_available
    if not is_available():
        raise HTTPException(503, "Playwright not available. Run: playwright install chromium")

    result_holder: Dict[str, Any] = {}

    def _run():
        from core.browser import screenshot
        try:
            path = screenshot(req.url, req.filename)
            result_holder["path"] = str(path)
            _add_log(f"Screenshot taken: {req.url[:60]}", "INFO")
        except Exception as e:
            result_holder["error"] = str(e)
            _add_log(f"Screenshot failed: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "capturing", "url": req.url}


@app.post("/api/browser/post-twitter")
async def post_to_twitter(req: TwitterPostRequest, background_tasks: BackgroundTasks):
    """Post a Twitter/X thread. Requires TWITTER_EMAIL + TWITTER_PASSWORD in .env."""
    if not (os.getenv("TWITTER_EMAIL") and os.getenv("TWITTER_PASSWORD")):
        raise HTTPException(400, "TWITTER_EMAIL / TWITTER_PASSWORD not set in .env")

    result_holder: Dict[str, Any] = {}

    def _run():
        from core.browser import post_twitter_thread
        try:
            result = post_twitter_thread(req.tweets)
            result_holder.update(result)
            _add_log(f"Twitter thread posted: {len(req.tweets)} tweets", "INFO")
        except Exception as e:
            result_holder["error"] = str(e)
            _add_log(f"Twitter post failed: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "posting", "tweet_count": len(req.tweets)}


@app.post("/api/browser/post-linkedin")
async def post_to_linkedin(req: LinkedInPostRequest, background_tasks: BackgroundTasks):
    """Post to LinkedIn. Requires LINKEDIN_EMAIL + LINKEDIN_PASSWORD in .env."""
    if not (os.getenv("LINKEDIN_EMAIL") and os.getenv("LINKEDIN_PASSWORD")):
        raise HTTPException(400, "LINKEDIN_EMAIL / LINKEDIN_PASSWORD not set in .env")

    def _run():
        from core.browser import post_linkedin
        try:
            post_linkedin(req.content)
            _add_log(f"LinkedIn post published ({len(req.content)} chars)", "INFO")
        except Exception as e:
            _add_log(f"LinkedIn post failed: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "posting", "chars": len(req.content)}


@app.get("/api/browser/trends")
async def browser_trends():
    """Scrape Google Trends real-time (full JS-rendered data via Playwright)."""
    from core.browser import is_available
    if not is_available():
        raise HTTPException(503, "Playwright not available. Run: playwright install chromium")
    from core.browser import scrape_google_trends
    try:
        return scrape_google_trends()
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/browser/crypto")
async def browser_crypto():
    """Scrape live crypto prices from CoinMarketCap (JS-rendered)."""
    from core.browser import is_available
    if not is_available():
        raise HTTPException(503, "Playwright not available. Run: playwright install chromium")
    from core.browser import scrape_crypto_prices
    try:
        return scrape_crypto_prices()
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/browser/scrape")
async def browser_scrape(req: ScrapeRequest):
    """Scrape a JS-rendered page and return its text content."""
    from core.browser import is_available
    if not is_available():
        raise HTTPException(503, "Playwright not available. Run: playwright install chromium")
    from core.browser import scrape_page
    try:
        return scrape_page(req.url, req.selector, req.wait_for)
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/browser/post-latest-content")
async def post_latest_content_to_social(background_tasks: BackgroundTasks):
    """
    Auto-post the most recently generated content to Twitter and LinkedIn
    (if credentials are configured).
    """
    from pipelines.content_pipeline import OUTPUTS_DIR
    import json as _json

    content_dirs = sorted(
        [d for d in OUTPUTS_DIR.iterdir() if d.is_dir()],
        key=lambda d: d.stat().st_mtime, reverse=True,
    )
    if not content_dirs:
        raise HTTPException(404, "No content found. Run /api/content/run first.")

    json_file = content_dirs[0] / "content_data.json"
    if not json_file.exists():
        raise HTTPException(404, "content_data.json not found in latest output")

    piece = _json.loads(json_file.read_text(encoding="utf-8"))
    topic   = piece.get("topic", "")
    tweets  = piece.get("twitter", {}).get("tweets", [])
    li_text = piece.get("linkedin", {}).get("content", "")
    posted: List[str] = []

    if tweets and os.getenv("TWITTER_EMAIL") and os.getenv("TWITTER_PASSWORD"):
        def _tw():
            from core.browser import post_twitter_thread
            try:
                post_twitter_thread(tweets)
                _add_log(f"Auto-posted Twitter thread: {topic[:50]}", "INFO")
            except Exception as e:
                _add_log(f"Twitter auto-post failed: {e}", "ERROR")
        background_tasks.add_task(_tw)
        posted.append("twitter")

    if li_text and os.getenv("LINKEDIN_EMAIL") and os.getenv("LINKEDIN_PASSWORD"):
        def _li():
            from core.browser import post_linkedin
            try:
                post_linkedin(li_text)
                _add_log(f"Auto-posted LinkedIn: {topic[:50]}", "INFO")
            except Exception as e:
                _add_log(f"LinkedIn auto-post failed: {e}", "ERROR")
        background_tasks.add_task(_li)
        posted.append("linkedin")

    if not posted:
        return {"status": "skipped", "reason": "No social credentials configured"}

    return {
        "status":  "posting",
        "topic":   topic,
        "posting_to": posted,
        "tweet_count": len(tweets),
    }


# ─── Static published files ───────────────────────────────────────────────────

@app.get("/api/published")
async def list_published():
    """List all statically published HTML pages."""
    from core.publisher import STATIC_DIR
    files = []
    if STATIC_DIR.exists():
        for f in sorted(STATIC_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if f.suffix == ".html" and f.name != "index.html":
                files.append({
                    "filename": f.name,
                    "url":      f"/published/{f.name}",
                    "size":     f.stat().st_size,
                    "modified": datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                })
    return {"total": len(files), "files": files}


@app.get("/published/{filename}")
async def serve_published(filename: str):
    """Serve a statically published HTML page."""
    from core.publisher import STATIC_DIR
    # Sanitize filename
    if ".." in filename or "/" in filename:
        raise HTTPException(400, "Invalid filename")
    path = STATIC_DIR / filename
    if not path.exists() or path.suffix != ".html":
        raise HTTPException(404, "Published page not found")
    return HTMLResponse(path.read_text(encoding="utf-8"))


# ─── Impact.com Affiliate Earnings ───────────────────────────────────────────

@app.get("/api/affiliate/earnings")
async def affiliate_earnings(days: int = 30):
    """Pull real earnings from Impact.com (Robinhood + Coinbase + all programs)."""
    from core.impact import get_earnings
    return get_earnings(days=days)


@app.get("/api/affiliate/today")
async def affiliate_today():
    """Today's affiliate earnings."""
    from core.impact import get_today_earnings
    return get_today_earnings()


@app.get("/api/affiliate/clicks")
async def affiliate_clicks(days: int = 7):
    """Click stats from Impact.com."""
    from core.impact import get_clicks
    return get_clicks(days=days)


@app.get("/api/affiliate/programs")
async def affiliate_programs():
    """List all joined affiliate programs on Impact.com."""
    from core.impact import get_programs
    return get_programs()


@app.get("/api/affiliate/summary")
async def affiliate_summary():
    """Full affiliate dashboard — earnings + clicks + programs."""
    from core.impact import get_summary
    return get_summary()


@app.get("/api/impact/summary")
async def impact_summary():
    """Alias for /api/affiliate/summary — Impact.com dashboard."""
    from core.impact import get_summary
    return get_summary()


# ─── SuperAgent ───────────────────────────────────────────────────────────────

def _get_superagent():
    from core.superagent import get_superagent
    return get_superagent(orchestrator=_get_orch())


@app.get("/api/superagent/status")
async def superagent_status():
    """SuperAgent current state, decision log, and created bots."""
    return _get_superagent().get_status()


@app.post("/api/superagent/cycle")
async def superagent_cycle(background_tasks: BackgroundTasks):
    """Trigger one full assess→plan→execute cycle."""
    sa = _get_superagent()
    if sa.status == "running":
        return {"status": "busy", "message": "Cycle already running"}
    result_holder: Dict[str, Any] = {}

    def _run():
        result_holder.update(sa.run_cycle())

    background_tasks.add_task(_run)
    _add_log("SuperAgent cycle triggered", "INFO")
    return {"status": "started", "message": "Cycle running in background"}


@app.post("/api/superagent/start")
async def superagent_start_auto(interval_minutes: int = 120):
    """Start autonomous mode (runs a full cycle every N minutes)."""
    result = _get_superagent().start_auto(interval_minutes=interval_minutes)
    _add_log(f"SuperAgent auto-mode started ({interval_minutes}m interval)", "INFO")
    return result


@app.post("/api/superagent/stop")
async def superagent_stop_auto():
    """Stop autonomous mode."""
    result = _get_superagent().stop_auto()
    _add_log("SuperAgent auto-mode stopped", "INFO")
    return result


class GoalRequest(BaseModel):
    daily_usd: float


@app.post("/api/superagent/goal")
async def superagent_set_goal(req: GoalRequest):
    """Update the daily revenue goal."""
    return _get_superagent().set_goal(req.daily_usd)


@app.get("/api/superagent/log")
async def superagent_log(limit: int = 100):
    """Return the last N decision log entries."""
    sa = _get_superagent()
    return {"log": sa.decision_log[-limit:], "total": len(sa.decision_log)}


@app.get("/api/superagent/bots")
async def superagent_created_bots():
    """List all bots created by the SuperAgent."""
    sa = _get_superagent()
    return {"created_bots": sa.created_bots, "count": len(sa.created_bots)}


class ChatRequest(BaseModel):
    message: str


@app.post("/api/superagent/chat")
async def superagent_chat(req: ChatRequest):
    """
    Send a natural-language message to the SuperAgent.
    It understands intent, responds, and can execute actions (run bots,
    create bots, upgrade bots, change goals, etc.).
    """
    sa = _get_superagent()
    result = sa.chat(req.message)
    _add_log(f"SuperAgent chat: {req.message[:60]}", "INFO")
    return result


class UpgradeRequest(BaseModel):
    target: str
    improvement: str = "improve revenue generation and affiliate link placement"


@app.post("/api/superagent/upgrade")
async def superagent_upgrade(req: UpgradeRequest, background_tasks: BackgroundTasks):
    """Upgrade an existing bot with GPT-4-generated improvements."""
    sa = _get_superagent()

    def _run():
        result = sa._action_upgrade_bot({"target": req.target, "improvement": req.improvement})
        _add_log(f"Bot upgrade: {req.target} → {result}", "INFO")

    background_tasks.add_task(_run)
    return {"status": "upgrading", "target": req.target}


@app.get("/api/revenue")
async def revenue_earnings(days: int = 30):
    """
    Single combined endpoint for the Money Board.
    Returns affiliate earnings, bot statuses, and system config in one call.
    """
    from core.impact import get_earnings, get_clicks

    earnings = get_earnings(days=days)
    earnings_7 = get_earnings(days=7)
    clicks = get_clicks(days=7)

    # Revenue bots status
    orch = _get_orch()
    revenue_bot_keys = [
        "marketing/01_content_generator", "marketing/02_seo_optimizer",
        "marketing/03_email_campaign", "marketing/05_funnel_builder",
        "marketing/07_keyword_scraper", "marketing/09_landing_page",
        "marketing/16_blog_publisher", "marketing/17_newsletter_generator",
        "social_media/37_auto_post", "social_media/38_content_scheduler",
        "social_media/40_dm_automation", "social_media/45_multi_platform_poster",
        "ecommerce/61_product_description", "ecommerce/62_pricing_optimization",
    ]
    revenue_bots = []
    for key in revenue_bot_keys:
        bot = orch.bots.get(key)
        if bot:
            s = bot.get_status()
            s["full_name"] = key
            revenue_bots.append(s)
        else:
            cat, name = key.split("/", 1)
            revenue_bots.append({"full_name": key, "name": name, "category": cat,
                                  "status": "idle", "run_count": 0, "last_run": None})

    return {
        "earnings": earnings,
        "earnings_7d": earnings_7,
        "clicks": clicks,
        "revenue_bots": revenue_bots,
        "amazon_tag": os.getenv("AFFILIATE_AMAZON_TAG", ""),
        "impact_configured": bool(os.getenv("IMPACT_ACCOUNT_SID") and os.getenv("IMPACT_API_PASSWORD")),
    }


# ─── TikTok ────────────────────────────────────────────────────────────────────

def _get_tiktok():
    from core.tiktok import get_tiktok
    return get_tiktok()


@app.get("/api/tiktok/status")
async def tiktok_status():
    """TikTok connection status — credentials, token expiry, auth URL."""
    return _get_tiktok().get_status()


@app.get("/api/tiktok/auth")
async def tiktok_auth():
    """Redirect user to TikTok OAuth consent screen."""
    from fastapi.responses import RedirectResponse
    url = _get_tiktok().get_auth_url(fresh=True)
    _add_log("TikTok OAuth initiated", "INFO")
    return RedirectResponse(url)


@app.get("/api/tiktok/callback")
async def tiktok_callback(code: str = "", state: str = "", error: str = ""):
    """Handle TikTok OAuth callback — exchange code for tokens."""
    if error:
        _add_log(f"TikTok OAuth error: {error}", "ERROR")
        return HTMLResponse(
            f"<h2>TikTok Auth Failed</h2><p>{error}</p>"
            "<p><a href='/'>Back to dashboard</a></p>"
        )
    if not code:
        raise HTTPException(400, "Missing code parameter")

    try:
        token_data = _get_tiktok().exchange_code(code, state=state)
        _add_log(f"TikTok connected — open_id: {token_data.get('open_id','')[:12]}", "INFO")
        return HTMLResponse(
            "<h2 style='font-family:monospace;color:#00d4ff'>✅ TikTok Connected!</h2>"
            "<p style='font-family:monospace'>Your account is now linked. "
            "You can close this tab and return to the dashboard.</p>"
            "<script>setTimeout(()=>window.close(),3000);</script>"
        )
    except Exception as e:
        _add_log(f"TikTok token exchange failed: {e}", "ERROR")
        raise HTTPException(500, str(e))


@app.get("/api/tiktok/me")
async def tiktok_me():
    """Return the authenticated TikTok user's profile."""
    try:
        return _get_tiktok().get_user_info()
    except Exception as e:
        raise HTTPException(400, str(e))


class TikTokVideoRequest(BaseModel):
    video_url: str
    caption: str
    privacy: str = "SELF_ONLY"
    disable_comment: bool = False
    disable_duet: bool = False
    disable_stitch: bool = False


@app.post("/api/tiktok/post/video")
async def tiktok_post_video(req: TikTokVideoRequest):
    """Post a video to TikTok from a URL."""
    try:
        result = _get_tiktok().post_video_from_url(
            video_url=req.video_url,
            caption=req.caption,
            privacy=req.privacy,
            disable_comment=req.disable_comment,
            disable_duet=req.disable_duet,
            disable_stitch=req.disable_stitch,
        )
        _add_log(f"TikTok video posted — publish_id: {result.get('publish_id','')}", "INFO")
        return result
    except Exception as e:
        _add_log(f"TikTok post failed: {e}", "ERROR")
        raise HTTPException(400, str(e))


class TikTokPhotoRequest(BaseModel):
    photo_urls: List[str]
    caption: str
    privacy: str = "SELF_ONLY"


@app.post("/api/tiktok/post/photo")
async def tiktok_post_photo(req: TikTokPhotoRequest):
    """Post a photo carousel to TikTok."""
    try:
        result = _get_tiktok().post_photo_carousel(
            photo_urls=req.photo_urls,
            caption=req.caption,
            privacy=req.privacy,
        )
        _add_log(f"TikTok photo carousel posted — publish_id: {result.get('publish_id','')}", "INFO")
        return result
    except Exception as e:
        _add_log(f"TikTok photo post failed: {e}", "ERROR")
        raise HTTPException(400, str(e))


@app.get("/api/tiktok/post/{publish_id}/status")
async def tiktok_post_status(publish_id: str):
    """Check the publish status of a TikTok post."""
    try:
        return _get_tiktok().get_post_status(publish_id)
    except Exception as e:
        raise HTTPException(400, str(e))


@app.delete("/api/tiktok/disconnect")
async def tiktok_disconnect():
    """Revoke TikTok access token and clear stored credentials."""
    _get_tiktok().revoke()
    _add_log("TikTok disconnected", "INFO")
    return {"status": "disconnected"}


# ─── Twitter/X ────────────────────────────────────────────────────────────────

@app.get("/api/twitter/status")
async def twitter_status():
    from core.twitter import get_twitter
    return get_twitter().get_status()


class TweetRequest(BaseModel):
    text: str


class ThreadRequest(BaseModel):
    tweets: List[str]


class ThreadFromContentRequest(BaseModel):
    content: str
    max_tweets: int = 8


@app.post("/api/twitter/tweet")
async def post_tweet(req: TweetRequest):
    import asyncio
    from core.twitter import get_twitter
    try:
        tw = get_twitter()
        result = await asyncio.to_thread(tw.post_tweet, req.text)
        _add_log(f"Tweet posted: {result.get('url','')}", "INFO")
        return result
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/twitter/thread")
async def post_thread(req: ThreadRequest):
    import asyncio
    from core.twitter import get_twitter
    try:
        tw = get_twitter()
        results = await asyncio.to_thread(tw.post_thread, req.tweets)
        _add_log(f"Thread posted: {len(results)} tweets", "INFO")
        return {"tweets": results, "count": len(results)}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/twitter/thread/from-content")
async def thread_from_content(req: ThreadFromContentRequest):
    """Convert markdown content into a Twitter thread preview (does not post)."""
    from core.twitter import TwitterClient
    tweets = TwitterClient.format_thread_from_markdown(req.content, req.max_tweets)
    return {"tweets": tweets, "count": len(tweets)}


# ─── Twitter Blitz ────────────────────────────────────────────────────────────

_BLITZ_QUEUE_FILE = Path(__file__).parent.parent / "data" / "twitter_queue.json"
_NETLIFY_BLOG = "https://wheellsverse-bots.pages.dev/blog/"

def _load_blitz_queue() -> Dict:
    if _BLITZ_QUEUE_FILE.exists():
        try:
            return json.loads(_BLITZ_QUEUE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"queue": [], "total_posted": 0, "last_post": None}

def _save_blitz_queue(data: Dict):
    _BLITZ_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _BLITZ_QUEUE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def _generate_thread_for_article(title: str, category: str, url: str,
                                  affiliates: List[str]) -> List[str]:
    """Use GPT to write a punchy 7-tweet thread from article metadata."""
    import os
    from openai import OpenAI

    _B = "https://app.wheellsverse.com/go"
    AFF_CTAS = {
        # Investing
        "robinhood":       f"📈 Get a free stock on Robinhood → {_B}/robinhood",
        "coinbase":        f"₿ $10 free BTC on Coinbase → {_B}/coinbase",
        "webull":          f"📊 Free stocks on Webull → {_B}/webull",
        "binance":         f"🔶 Trade crypto on Binance → {_B}/binance",
        "m1finance":       f"💰 Invest for free on M1 → {_B}/m1finance",
        "public":          f"🏦 Zero-fee investing on Public → {_B}/public",
        # Gig economy
        "doordash":        f"🚗 Earn $600 bonus with DoorDash → {_B}/doordash",
        "uber":            f"🚗 Earn $1,215 with Uber Eats → {_B}/uber",
        # Fintech
        "cashapp":         f"💵 Get $5 free on Cash App → {_B}/cashapp",
        "onepay":          f"💳 Earn $50 cash back on OnePay → {_B}/onepay",
        "capitalone":      f"💳 Check Capital One pre-approval → {_B}/capitalone",
        "creditone":       f"💳 Pre-qualify for Credit One → {_B}/creditone",
        # Amazon subscriptions
        "amazon_prime":    f"📦 Try Amazon Prime → {_B}/amazon_prime",
        "amazon_kindle":   f"📚 Try Kindle Unlimited → {_B}/amazon_kindle",
        "amazon_audible":  f"🎧 Try Audible → {_B}/amazon_audible",
        "amazon_music":    f"🎵 Try Amazon Music Unlimited → {_B}/amazon_music",
        "amazon_fresh":    f"🛒 Try Amazon Fresh → {_B}/amazon_fresh",
        "amazon_kids":     f"👶 Try Amazon Kids+ → {_B}/amazon_kids",
        "amazon_business": f"🏢 Try Amazon Business → {_B}/amazon_business",
        "amazon":          f"📚 Best books on this topic → {_B}/amazon",
    }
    cta_links = "\n".join(AFF_CTAS[a] for a in affiliates if a in AFF_CTAS)

    prompt = f"""Write a Twitter thread for this blog article. 7 tweets max, each ≤280 characters.

Article: "{title}"
Category: {category}
Read more: {url}

Rules:
- Tweet 1: Hook — bold statement or surprising fact that stops scrolling. End with "(thread 🧵)"
- Tweets 2-6: One key insight per tweet, numbered "2/" "3/" etc. Concrete, specific, no fluff.
- Tweet 7: Call to action. Include the article link and these affiliate links on separate lines:
{cta_links}
  Follow @wheelsverse for daily money moves 🚀

Return ONLY the 7 tweets, separated by "---" on its own line. No other text."""

    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    resp = client.chat.completions.create(
        model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
        messages=[{"role": "user", "content": prompt}],
        max_tokens=900,
        temperature=0.8,
    )
    raw = resp.choices[0].message.content.strip()
    tweets = [t.strip() for t in raw.split("---") if t.strip()]
    # Hard cap each at 280 chars
    return [t[:280] for t in tweets if t][:7]


@app.get("/api/twitter/blitz/queue")
async def blitz_queue():
    """Return the full Twitter Blitz queue."""
    return _load_blitz_queue()


@app.post("/api/twitter/blitz/generate")
async def blitz_generate(background_tasks: BackgroundTasks):
    """
    Generate Twitter threads for all 20 blog articles that don't have one yet.
    Runs in background — check /api/twitter/blitz/queue for progress.
    """
    data = _load_blitz_queue()
    existing_slugs = {item["slug"] for item in data["queue"]}

    new_articles = [a for a in _BLOG_ARTICLES if a["filename"].replace(".html", "") not in existing_slugs]

    if not new_articles:
        return {"status": "already_complete", "message": "All articles already have threads queued."}

    async def _run():
        d = _load_blitz_queue()
        for art in new_articles:
            slug = art["filename"].replace(".html", "")
            try:
                tweets = _generate_thread_for_article(
                    title=art["title"],
                    category=art["category"],
                    url=_NETLIFY_BLOG + art["filename"],
                    affiliates=art["affiliates"],
                )
                d["queue"].append({
                    "slug":         slug,
                    "title":        art["title"],
                    "category":     art["category"],
                    "url":          _NETLIFY_BLOG + art["filename"],
                    "affiliates":   art["affiliates"],
                    "tweets":       tweets,
                    "status":       "pending",
                    "generated_at": datetime.now().isoformat(),
                    "posted_at":    None,
                    "tweet_urls":   [],
                })
                _save_blitz_queue(d)
                _add_log(f"Thread generated: {art['title'][:60]}", "INFO")
            except Exception as e:
                _add_log(f"Thread gen failed for {slug}: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {
        "status":    "generating",
        "articles":  len(new_articles),
        "message":   f"Generating {len(new_articles)} threads in background. Check /api/twitter/blitz/queue.",
    }


@app.post("/api/twitter/blitz/post-next")
async def blitz_post_next(count: int = 1):
    """Post the next N pending threads from the queue. Default: 1."""
    import asyncio
    from core.twitter import get_twitter
    tw = get_twitter()
    if not tw.is_connected():
        raise HTTPException(400, "Twitter not connected — check .env credentials")

    data = _load_blitz_queue()
    pending = [item for item in data["queue"] if item["status"] == "pending"]
    if not pending:
        return {"status": "empty", "message": "No pending threads in queue."}

    to_post = pending[:count]
    results = []
    for item in to_post:
        try:
            posted = await asyncio.to_thread(tw.post_thread, item["tweets"])
            item["status"]     = "posted"
            item["posted_at"]  = datetime.now().isoformat()
            item["tweet_urls"] = [t.get("url", "") for t in posted]
            item.pop("last_error", None)
            data["total_posted"] = data.get("total_posted", 0) + 1
            data["last_post"]    = datetime.now().isoformat()
            results.append({"slug": item["slug"], "status": "posted", "url": item["tweet_urls"][0] if item["tweet_urls"] else ""})
            _add_log(f"Thread posted: {item['title'][:60]}", "INFO")
        except Exception as e:
            item["status"]     = "failed"
            item["last_error"] = str(e)[:300]
            results.append({"slug": item["slug"], "status": "failed", "error": str(e)[:200]})
            _add_log(f"Thread post failed: {item['title'][:40]} — {e}", "ERROR")
        _save_blitz_queue(data)

    return {"posted": len([r for r in results if r["status"] == "posted"]),
            "failed": len([r for r in results if r["status"] == "failed"]),
            "results": results}


@app.post("/api/twitter/blitz/reset/{slug}")
async def blitz_reset_item(slug: str):
    """Reset a posted/failed thread back to pending so it can be re-posted."""
    data = _load_blitz_queue()
    for item in data["queue"]:
        if item["slug"] == slug:
            item["status"]    = "pending"
            item["posted_at"] = None
            item["tweet_urls"] = []
            _save_blitz_queue(data)
            return {"status": "reset", "slug": slug}
    raise HTTPException(404, f"Slug not found: {slug}")


@app.post("/api/twitter/blitz/reset-failed")
async def blitz_reset_failed():
    """Reset all failed threads back to pending so they can be re-tried."""
    data = _load_blitz_queue()
    count = 0
    for item in data["queue"]:
        if item["status"] == "failed":
            item["status"] = "pending"
            item["posted_at"] = None
            item["tweet_urls"] = []
            item.pop("last_error", None)
            count += 1
    _save_blitz_queue(data)
    return {"status": "reset", "count": count}


@app.delete("/api/twitter/blitz/queue")
async def blitz_clear_queue():
    """Clear the entire queue (keeps posted history, removes pending)."""
    data = _load_blitz_queue()
    data["queue"] = [i for i in data["queue"] if i["status"] == "posted"]
    _save_blitz_queue(data)
    return {"status": "cleared", "kept_posted": len(data["queue"])}


def _blitz_scheduled_post(count: int = 1) -> None:
    """Sync helper called by the scheduler to post N pending Twitter threads."""
    try:
        from core.twitter import get_twitter
        tw = get_twitter()
        if not tw.is_connected():
            _add_log("Blitz auto-post skipped — Twitter not connected", "WARNING")
            return
        data = _load_blitz_queue()
        pending = [item for item in data["queue"] if item["status"] == "pending"]
        if not pending:
            _add_log("Blitz auto-post: no pending threads in queue", "INFO")
            return
        for item in pending[:count]:
            try:
                posted = tw.post_thread(item["tweets"])
                item["status"] = "posted"
                item["posted_at"] = datetime.now().isoformat()
                item["tweet_urls"] = [t.get("url", "") for t in posted]
                item.pop("last_error", None)
                data["total_posted"] = data.get("total_posted", 0) + 1
                data["last_post"] = datetime.now().isoformat()
                _add_log(f"Auto-post ✅ {item['title'][:60]}", "INFO")
            except Exception as e:
                item["status"] = "failed"
                item["last_error"] = str(e)[:300]
                _add_log(f"Auto-post ❌ {item['title'][:40]} — {e}", "ERROR")
            _save_blitz_queue(data)
    except Exception as e:
        _add_log(f"Blitz scheduled post error: {e}", "ERROR")


# ─── ConvertKit ───────────────────────────────────────────────────────────────

@app.get("/api/convertkit/status")
async def convertkit_status():
    from core.convertkit import get_convertkit
    ck = get_convertkit()
    status = ck.get_status()
    # Also verify API secret works by hitting account endpoint
    try:
        import requests as _req
        r = _req.get(
            "https://api.convertkit.com/v3/account",
            params={"api_secret": os.getenv("CONVERTKIT_API_SECRET","")},
            timeout=8,
        )
        if r.status_code == 200:
            acct = r.json()
            status["connected"] = True
            status["account_name"] = acct.get("name","")
            status["plan"] = acct.get("plan_type","")
            status["email"] = acct.get("primary_email_address","")
            # Get forms
            forms_r = _req.get("https://api.convertkit.com/v3/forms",
                                params={"api_key": os.getenv("CONVERTKIT_API_KEY","")}, timeout=8)
            forms = forms_r.json().get("forms",[]) if forms_r.status_code==200 else []
            status["forms"] = [{"id":f["id"],"name":f["name"]} for f in forms]
            status["forms_count"] = len(forms)
        else:
            status["connected"] = False
            status["error"] = r.json().get("message","Auth failed")
    except Exception as e:
        status["api_check_error"] = str(e)
    return status


@app.post("/api/convertkit/create-form")
async def convertkit_create_form():
    """Instructions: ConvertKit forms must be created in the dashboard, not via API."""
    return {
        "status": "manual_required",
        "message": "Go to app.convertkit.com → Landing Pages & Forms → New Form → Inline → create it → copy the Form ID number",
        "url": "https://app.convertkit.com/forms",
        "next": "Then go to Connections panel and set CONVERTKIT_FORM_ID to the numeric ID",
    }


class SubscriberRequest(BaseModel):
    email: str
    first_name: str = ""
    tags: List[str] = []


@app.post("/api/convertkit/subscribe")
async def convertkit_subscribe(req: SubscriberRequest):
    from core.convertkit import get_convertkit
    try:
        result = get_convertkit().add_subscriber(req.email, req.first_name, req.tags)
        _add_log(f"ConvertKit subscriber: {req.email}", "INFO")
        return result
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/convertkit/subscribers")
async def convertkit_subscribers():
    from core.convertkit import get_convertkit
    try:
        return get_convertkit().list_subscribers()
    except Exception as e:
        raise HTTPException(400, str(e))


# ─── WordPress ────────────────────────────────────────────────────────────────

def _wpcom_site_id():
    """Return the site identifier for WordPress.com API calls."""
    url = os.getenv("WORDPRESS_URL","").rstrip("/")
    # strip https:// and trailing slash to get bare domain
    return url.replace("https://","").replace("http://","").rstrip("/")

def _wpcom_token():
    return os.getenv("WORDPRESS_TOKEN","") or os.getenv("WORDPRESS_PASSWORD","")

@app.get("/api/wordpress/status")
async def wordpress_status():
    wp_url   = os.getenv("WORDPRESS_URL","").rstrip("/")
    wp_token = _wpcom_token()
    site_id  = _wpcom_site_id()
    if not (wp_url and site_id):
        return {"connected": False, "error": "Missing WORDPRESS_URL"}
    try:
        import requests as _req_wp
        # Always try without token first (public posts) — token only needed for write ops
        # Validate token if present
        token_valid = False
        if wp_token:
            tr = _req_wp.get(
                "https://public-api.wordpress.com/rest/v1.1/me",
                headers={"Authorization": f"Bearer {wp_token}"},
                timeout=8,
            )
            token_valid = tr.status_code == 200

        # Fetch posts — authenticated gets drafts too, public-only gets published
        headers = {}
        params = {"number": 50, "fields": "ID,title,status,URL,date"}
        if token_valid:
            headers["Authorization"] = f"Bearer {wp_token}"
            params["status"] = "any"

        r = _req_wp.get(
            f"https://public-api.wordpress.com/rest/v1.1/sites/{site_id}/posts",
            headers=headers,
            params=params,
            timeout=10,
        )
        if r.status_code == 200:
            data = r.json()
            posts = data.get("posts", [])
            return {
                "connected": True,
                "url": wp_url,
                "platform": "wordpress.com",
                "site": site_id,
                "found": data.get("found", 0),
                "total_posts": data.get("found", 0),
                "token_valid": token_valid,
                "can_write": token_valid,
                "posts": [{"ID": p["ID"], "title": p["title"], "status": p["status"],
                           "URL": p.get("URL",""), "date": p.get("date","")} for p in posts],
            }
        return {"connected": False, "status_code": r.status_code, "error": r.text[:200]}
    except Exception as e:
        return {"connected": False, "error": str(e)}


class WPPostRequest(BaseModel):
    title: str
    content: str
    status: str = "publish"
    tags: List[str] = []


@app.post("/api/wordpress/post")
async def wordpress_post(req: WPPostRequest):
    site_id  = _wpcom_site_id()
    wp_token = _wpcom_token()
    if not site_id:
        raise HTTPException(400, "WordPress not configured — set WORDPRESS_URL")
    if not wp_token:
        raise HTTPException(400, "WordPress token required — set WORDPRESS_TOKEN in Railway")
    try:
        import requests as _req
        r = _req.post(
            f"https://public-api.wordpress.com/rest/v1.1/sites/{site_id}/posts/new",
            headers={"Authorization": f"Bearer {wp_token}"},
            json={"title": req.title, "content": req.content, "status": req.status,
                  "tags": ",".join(req.tags) if req.tags else ""},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        _add_log(f"WordPress post published: {data.get('URL','')}", "INFO")
        return {"status": "published", "url": data.get("URL",""), "id": data.get("ID")}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/wordpress/posts")
async def wordpress_posts(limit: int = 20):
    site_id = _wpcom_site_id()
    if not site_id:
        return {"posts": [], "error": "WordPress not configured"}
    try:
        import requests as _req
        token = _wpcom_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = _req.get(
            f"https://public-api.wordpress.com/rest/v1.1/sites/{site_id}/posts",
            headers=headers,
            params={"number": limit, "fields": "ID,title,status,URL,date"},
            timeout=10,
        )
        posts = r.json().get("posts", []) if r.status_code == 200 else []
        return {"posts": [{"id": p["ID"], "title": p["title"], "status": p["status"], "link": p["URL"], "date": p["date"]} for p in posts]}
    except Exception as e:
        return {"posts": [], "error": str(e)}


@app.delete("/api/wordpress/post/{post_id}")
async def wordpress_delete_post(post_id: int):
    site_id  = _wpcom_site_id()
    wp_token = _wpcom_token()
    if not site_id or not wp_token:
        raise HTTPException(400, "WordPress not configured")
    try:
        import requests as _req
        r = _req.post(
            f"https://public-api.wordpress.com/rest/v1.1/sites/{site_id}/posts/{post_id}/delete",
            headers={"Authorization": f"Bearer {wp_token}"},
            timeout=15,
        )
        r.raise_for_status()
        _add_log(f"WordPress post {post_id} deleted", "INFO")
        return {"status": "deleted", "id": post_id}
    except Exception as e:
        raise HTTPException(400, str(e))


class WPUpdateRequest(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    status: Optional[str] = None


@app.post("/api/wordpress/post/{post_id}")
async def wordpress_update_post(post_id: int, req: WPUpdateRequest):
    site_id  = _wpcom_site_id()
    wp_token = _wpcom_token()
    if not site_id or not wp_token:
        raise HTTPException(400, "WordPress not configured")
    try:
        import requests as _req
        payload = {k: v for k, v in req.dict().items() if v is not None}
        r = _req.post(
            f"https://public-api.wordpress.com/rest/v1.1/sites/{site_id}/posts/{post_id}",
            headers={"Authorization": f"Bearer {wp_token}"},
            json=payload,
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        _add_log(f"WordPress post {post_id} updated", "INFO")
        return {"status": "updated", "url": data.get("URL",""), "id": post_id}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/wordpress/oauth-callback")
async def wordpress_oauth_callback(code: str = "", error: str = ""):
    """Handles WordPress.com OAuth redirect — exchanges code for token and saves it."""
    if error:
        return JSONResponse({"error": error}, status_code=400)
    if not code:
        return JSONResponse({"error": "No code received"}, status_code=400)
    import requests as _req
    client_id     = os.getenv("WORDPRESS_CLIENT_ID", "136770")
    client_secret = os.getenv("WORDPRESS_CLIENT_SECRET", "")
    redirect_uri  = os.getenv("RAILWAY_PUBLIC_URL","").rstrip("/") + "/api/wordpress/oauth-callback"
    r = _req.post("https://public-api.wordpress.com/oauth2/token", data={
        "client_id":     client_id,
        "client_secret": client_secret,
        "redirect_uri":  redirect_uri,
        "code":          code,
        "grant_type":    "authorization_code",
    }, timeout=15)
    if r.status_code == 200:
        token_data = r.json()
        token = token_data.get("access_token","")
        # Save to Railway env via env file
        _add_log(f"WordPress OAuth token received — save WORDPRESS_TOKEN={token[:8]}... to Railway", "INFO")
        return HTMLResponse(f"""
        <html><body style="font-family:monospace;background:#0d1117;color:#00ff88;padding:40px">
        <h2>✅ WordPress Connected!</h2>
        <p>Your access token:</p>
        <code style="background:#1a2030;padding:10px;display:block;word-break:break-all">{token}</code>
        <p>Copy the token above and save it in Railway as:<br>
        <b>WORDPRESS_TOKEN</b> = <code>{token}</code></p>
        <p>Then paste the token to your setup assistant.</p>
        </body></html>
        """)
    return JSONResponse({"error": "Token exchange failed", "detail": r.text[:300]}, status_code=400)


@app.get("/api/wordpress/oauth-url")
async def wordpress_oauth_url():
    """Returns the URL to click to authorize WordPress.com access."""
    import urllib.parse
    client_id    = os.getenv("WORDPRESS_CLIENT_ID", "136770")
    redirect_uri = os.getenv("RAILWAY_PUBLIC_URL","").rstrip("/") + "/api/wordpress/oauth-callback"
    params = {
        "client_id":    client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope":        "global",
        "blog":         _wpcom_site_id(),
    }
    url = "https://public-api.wordpress.com/oauth2/authorize?" + urllib.parse.urlencode(params)
    return {"url": url, "instructions": "Open this URL in your browser, authorize the app, then paste the token you receive back here."}


# ─── Notion ───────────────────────────────────────────────────────────────────

def _notion_headers():
    token = os.getenv("NOTION_TOKEN", "")
    return {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }

def _notion_text(rich):
    """Extract plain text from Notion rich_text array."""
    return "".join(t.get("plain_text","") for t in (rich or []))


@app.get("/api/notion/status")
async def notion_status():
    token = os.getenv("NOTION_TOKEN","")
    if not token:
        return {"connected": False, "error": "NOTION_TOKEN not set"}
    try:
        import requests as _rn
        r = _rn.get("https://api.notion.com/v1/users/me", headers=_notion_headers(), timeout=8)
        if r.status_code != 200:
            return {"connected": False, "error": r.text[:200]}
        user = r.json()
        # Search all accessible pages + databases
        s = _rn.post("https://api.notion.com/v1/search",
                     headers=_notion_headers(),
                     json={"page_size": 50, "sort": {"direction":"descending","timestamp":"last_edited_time"}},
                     timeout=10)
        results = s.json().get("results", []) if s.status_code == 200 else []
        pages = [x for x in results if x.get("object") == "page"]
        databases = [x for x in results if x.get("object") == "database"]
        return {
            "connected": True,
            "workspace": user.get("bot",{}).get("workspace_name",""),
            "user": user.get("name",""),
            "pages_count": len(pages),
            "databases_count": len(databases),
            "total": len(results),
            "pages": [
                {
                    "id": p["id"],
                    "title": _notion_text(p.get("properties",{}).get("title",{}).get("title") or
                                          p.get("properties",{}).get("Name",{}).get("title") or
                                          next((v.get("title",[]) for v in p.get("properties",{}).values() if isinstance(v,dict) and v.get("type")=="title"), [])),
                    "url": p.get("url",""),
                    "last_edited": p.get("last_edited_time",""),
                    "created": p.get("created_time",""),
                    "parent_type": p.get("parent",{}).get("type",""),
                }
                for p in pages
            ],
            "databases": [
                {
                    "id": d["id"],
                    "title": _notion_text(d.get("title",[])),
                    "url": d.get("url",""),
                    "last_edited": d.get("last_edited_time",""),
                    "properties": list(d.get("properties",{}).keys()),
                }
                for d in databases
            ],
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}


@app.get("/api/notion/database/{db_id}/rows")
async def notion_db_rows(db_id: str, limit: int = 50):
    try:
        import requests as _rn
        r = _rn.post(
            f"https://api.notion.com/v1/databases/{db_id}/query",
            headers=_notion_headers(),
            json={"page_size": limit},
            timeout=12,
        )
        if r.status_code != 200:
            raise HTTPException(400, r.text[:300])
        data = r.json()
        rows = []
        for item in data.get("results", []):
            row = {"id": item["id"], "url": item.get("url",""), "last_edited": item.get("last_edited_time","")}
            for k, v in item.get("properties", {}).items():
                t = v.get("type","")
                if t == "title":       row[k] = _notion_text(v.get("title",[]))
                elif t == "rich_text": row[k] = _notion_text(v.get("rich_text",[]))
                elif t == "number":    row[k] = v.get("number")
                elif t == "select":    row[k] = (v.get("select") or {}).get("name","")
                elif t == "multi_select": row[k] = [x["name"] for x in v.get("multi_select",[])]
                elif t == "date":      row[k] = (v.get("date") or {}).get("start","")
                elif t == "checkbox":  row[k] = v.get("checkbox", False)
                elif t == "url":       row[k] = v.get("url","")
                elif t == "email":     row[k] = v.get("email","")
                elif t == "status":    row[k] = (v.get("status") or {}).get("name","")
            rows.append(row)
        return {"rows": rows, "has_more": data.get("has_more", False)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


class NotionPageRequest(BaseModel):
    parent_id: str          # page or database ID
    title: str
    content: str = ""
    parent_type: str = "page"  # "page" or "database"


@app.post("/api/notion/page")
async def notion_create_page(req: NotionPageRequest):
    try:
        import requests as _rn
        if req.parent_type == "database":
            parent = {"database_id": req.parent_id}
            properties = {"Name": {"title": [{"text": {"content": req.title}}]}}
        else:
            parent = {"page_id": req.parent_id}
            properties = {"title": {"title": [{"text": {"content": req.title}}]}}

        children = []
        if req.content:
            # Split into paragraphs
            for para in req.content.split("\n\n"):
                para = para.strip()
                if not para:
                    continue
                if para.startswith("# "):
                    children.append({"object":"block","type":"heading_1","heading_1":{"rich_text":[{"type":"text","text":{"content":para[2:]}}]}})
                elif para.startswith("## "):
                    children.append({"object":"block","type":"heading_2","heading_2":{"rich_text":[{"type":"text","text":{"content":para[3:]}}]}})
                else:
                    children.append({"object":"block","type":"paragraph","paragraph":{"rich_text":[{"type":"text","text":{"content":para[:2000]}}]}})

        body = {"parent": parent, "properties": properties}
        if children:
            body["children"] = children

        r = _rn.post("https://api.notion.com/v1/pages", headers=_notion_headers(), json=body, timeout=15)
        if r.status_code not in (200, 201):
            raise HTTPException(400, r.json().get("message", r.text[:300]))
        data = r.json()
        _add_log(f"Notion page created: {req.title}", "INFO")
        return {"id": data["id"], "url": data.get("url",""), "title": req.title}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


@app.delete("/api/notion/page/{page_id}")
async def notion_delete_page(page_id: str):
    try:
        import requests as _rn
        r = _rn.patch(
            f"https://api.notion.com/v1/pages/{page_id}",
            headers=_notion_headers(),
            json={"archived": True},
            timeout=10,
        )
        if r.status_code != 200:
            raise HTTPException(400, r.text[:300])
        _add_log(f"Notion page {page_id} archived", "INFO")
        return {"status": "archived", "id": page_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


# ─── Canva Connect API ────────────────────────────────────────────────────────
_CANVA_TOKEN_FILE = Path("/var/data/canva_token.json") if Path("/var/data").exists() else Path("data/canva_token.json")
_CANVA_BASE = "https://api.canva.com"

def _canva_save_token(data: dict):
    _CANVA_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    _CANVA_TOKEN_FILE.write_text(json.dumps(data))

def _canva_load_token() -> dict:
    if _CANVA_TOKEN_FILE.exists():
        try:
            return json.loads(_CANVA_TOKEN_FILE.read_text())
        except Exception:
            pass
    return {}

def _canva_access_token() -> str:
    """Return valid access token, refreshing if expired."""
    t = _canva_load_token()
    if not t:
        return ""
    # Check expiry
    expires_at = t.get("expires_at", 0)
    if expires_at and time.time() < expires_at - 60:
        return t.get("access_token", "")
    # Try refresh
    refresh = t.get("refresh_token", "")
    if not refresh:
        return t.get("access_token", "")
    try:
        import requests as _rc
        r = _rc.post("https://api.canva.com/rest/v1/oauth/token", data={
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": os.getenv("CANVA_CLIENT_ID",""),
            "client_secret": os.getenv("CANVA_CLIENT_SECRET",""),
        }, timeout=10)
        if r.status_code == 200:
            new = r.json()
            new["expires_at"] = time.time() + new.get("expires_in", 3600)
            if not new.get("refresh_token"):
                new["refresh_token"] = refresh
            _canva_save_token(new)
            return new.get("access_token","")
    except Exception:
        pass
    return t.get("access_token","")

def _canva_headers():
    tok = _canva_access_token()
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# In-memory store for PKCE code_verifiers keyed by state
_canva_pkce_store: dict = {}

@app.get("/api/canva/oauth-url")
async def canva_oauth_url(request: Request):
    import urllib.parse, secrets, hashlib, base64
    client_id = os.getenv("CANVA_CLIENT_ID","")
    if not client_id:
        return {"error": "CANVA_CLIENT_ID not set"}
    host = request.headers.get("host","")
    if host.startswith("127.0.0.1") or host.startswith("localhost"):
        base_url = f"http://{host}"
    else:
        base_url = os.getenv("RAILWAY_PUBLIC_URL", f"http://{host}").rstrip("/")
    redirect_uri = base_url + "/api/canva/oauth-callback"
    state = secrets.token_urlsafe(16)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    _canva_pkce_store[state] = code_verifier
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "design:content:read design:content:write design:meta:read asset:read asset:write profile:read",
        "state": state,
        "code_challenge_method": "S256",
        "code_challenge": code_challenge,
    }
    url = "https://www.canva.com/api/oauth/authorize?" + urllib.parse.urlencode(params)
    return {"url": url, "redirect_uri": redirect_uri}


@app.get("/api/canva/oauth-callback")
async def canva_oauth_callback(request: Request, code: str = "", error: str = "", state: str = ""):
    if error:
        return HTMLResponse(f"<h2 style='color:red'>Canva error: {error}</h2>")
    if not code:
        return HTMLResponse("<h2 style='color:red'>No code received from Canva</h2>")
    try:
        import requests as _rc
        host = request.headers.get("host","")
        if host.startswith("127.0.0.1") or host.startswith("localhost"):
            base_url = f"http://{host}"
        else:
            base_url = os.getenv("RAILWAY_PUBLIC_URL", f"http://{host}").rstrip("/")
        redirect_uri = base_url + "/api/canva/oauth-callback"
        code_verifier = _canva_pkce_store.pop(state, None)
        if not code_verifier:
            return HTMLResponse("<h2 style='color:red'>Invalid or expired state — please try connecting again.</h2>")
        r = _rc.post("https://api.canva.com/rest/v1/oauth/token", data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": os.getenv("CANVA_CLIENT_ID",""),
            "client_secret": os.getenv("CANVA_CLIENT_SECRET",""),
            "code_verifier": code_verifier,
        }, timeout=15)
        if r.status_code != 200:
            return HTMLResponse(f"<h2 style='color:red'>Token exchange failed: {r.text[:300]}</h2>")
        data = r.json()
        data["expires_at"] = time.time() + data.get("expires_in", 3600)
        _canva_save_token(data)
        _add_log("Canva OAuth connected successfully", "INFO")
        return HTMLResponse("""
        <html><body style='background:#0d0f14;color:#00ff88;font-family:monospace;display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>
        <div style='text-align:center;padding:40px;background:#13161d;border:1px solid #00ff8844;border-radius:16px'>
          <div style='font-size:40px;margin-bottom:16px'>✅</div>
          <div style='font-size:18px;font-weight:700;color:#00ff88;margin-bottom:8px'>Canva Connected!</div>
          <div style='font-size:12px;color:#8891a8;margin-bottom:20px'>You can close this tab and return to the dashboard.</div>
          <script>setTimeout(()=>window.close(),3000)</script>
        </div></body></html>""")
    except Exception as e:
        return HTMLResponse(f"<h2 style='color:red'>Error: {e}</h2>")


# ─── Google OAuth (NarAI Godmode — Gmail/Drive/Calendar/YouTube/Sheets/Docs) ──

_google_oauth_state_store: dict[str, float] = {}  # state -> expiry_ts (CSRF protection)
_GOOGLE_STATE_TTL_SEC = 600  # 10 minutes to complete consent


def _google_redirect_uri(request: Request) -> str:
    """Resolve redirect URI: env wins, else derive from Host header (dev)."""
    env = os.getenv("GOOGLE_REDIRECT_URI", "").strip()
    if env:
        return env
    host = request.headers.get("host", "")
    scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else "https"
    return f"{scheme}://{host}/api/google/oauth-callback"


@app.get("/api/google/oauth-url")
async def google_oauth_url(request: Request):
    """Return the consent URL to redirect the user to."""
    import secrets, time as _t
    try:
        from narai_godmode.adapters.google import build_authorization_url
    except Exception as e:
        return {"error": f"Google adapter import failed: {e}"}

    redirect_uri = _google_redirect_uri(request)
    state = secrets.token_urlsafe(24)

    # Prune expired states before adding a new one
    now = _t.time()
    for s, exp in list(_google_oauth_state_store.items()):
        if exp < now:
            _google_oauth_state_store.pop(s, None)
    _google_oauth_state_store[state] = now + _GOOGLE_STATE_TTL_SEC

    try:
        url, _ = build_authorization_url(redirect_uri, state=state)
    except Exception as e:
        _google_oauth_state_store.pop(state, None)
        return {"error": str(e)}
    return {"url": url, "redirect_uri": redirect_uri, "state": state}


@app.get("/api/google/oauth-callback")
async def google_oauth_callback(request: Request, code: str = "", error: str = "",
                                state: str = "", scope: str = ""):
    """Receive Google's redirect, exchange code for token, save to vault."""
    import time as _t
    if error:
        return HTMLResponse(f"<h2 style='color:red'>Google error: {error}</h2>")
    if not code:
        return HTMLResponse("<h2 style='color:red'>No auth code received from Google</h2>")

    # CSRF: state must match and not be expired
    exp = _google_oauth_state_store.pop(state, None)
    if not exp or exp < _t.time():
        return HTMLResponse(
            "<h2 style='color:red'>Invalid or expired state — please restart the connection flow.</h2>"
        )

    redirect_uri = _google_redirect_uri(request)
    try:
        from narai_godmode.adapters.google import exchange_code, whoami
        exchange_code(code, redirect_uri)
        try:
            email = whoami().get("email", "(unknown)")
        except Exception:
            email = "(token saved — identity lookup failed)"
        _add_log(f"Google OAuth connected: {email}", "INFO")
        return HTMLResponse(f"""
        <html><body style='background:#0d0f14;color:#00ff88;font-family:monospace;display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>
        <div style='text-align:center;padding:40px;background:#13161d;border:1px solid #00ff8844;border-radius:16px'>
          <div style='font-size:40px;margin-bottom:16px'>✅</div>
          <div style='font-size:18px;font-weight:700;color:#00ff88;margin-bottom:8px'>Google Connected!</div>
          <div style='font-size:13px;color:#8891a8;margin-bottom:20px'>Authenticated as <b>{email}</b></div>
          <div style='font-size:12px;color:#8891a8'>You can close this tab and return to the dashboard.</div>
          <script>setTimeout(()=>window.close(),3000)</script>
        </div></body></html>""")
    except Exception as e:
        return HTMLResponse(f"<h2 style='color:red'>Token exchange failed: {e}</h2>")


@app.get("/api/google/status")
async def google_status():
    """Report Google OAuth connection status with reconnect detection."""
    try:
        from narai_godmode.adapters.google import (
            _load_creds_from_vault, whoami, needs_reconsent, GoogleReauthRequired,
        )
        # Option 2: if the refresh flag is set, tell dashboard to show reconnect banner.
        needs, reason = needs_reconsent()
        if needs:
            return {
                "connected": False,
                "reconnect_required": True,
                "reason": reason,
                "reconnect_url": "/api/google/oauth-url",
            }

        creds = _load_creds_from_vault()
        if not creds:
            return {
                "connected": False,
                "reconnect_required": True,
                "reason": "Not authorized",
                "reconnect_url": "/api/google/oauth-url",
            }
        try:
            info = whoami()
            return {"connected": True, "email": info.get("email"), "name": info.get("name")}
        except GoogleReauthRequired as e:
            return {
                "connected": False,
                "reconnect_required": True,
                "reason": str(e),
                "reconnect_url": "/api/google/oauth-url",
            }
        except Exception as e:
            return {"connected": True, "error": f"Token exists but whoami failed: {e}"}
    except Exception as e:
        return {"connected": False, "error": str(e)}


@app.get("/api/canva/status")
async def canva_status():
    tok = _canva_access_token()
    if not tok:
        client_id = os.getenv("CANVA_CLIENT_ID","")
        return {"connected": False, "error": "Not authorized" if client_id else "CANVA_CLIENT_ID not set"}
    try:
        import requests as _rc
        r = _rc.get(f"{_CANVA_BASE}/rest/v1/users/me", headers=_canva_headers(), timeout=8)
        if r.status_code != 200:
            return {"connected": False, "error": f"API error {r.status_code}: {r.text[:200]}"}
        user = r.json().get("user",{})
        # Fetch recent designs
        dr = _rc.get(f"{_CANVA_BASE}/rest/v1/designs", headers=_canva_headers(),
                     params={"limit": 20}, timeout=10)
        designs = []
        if dr.status_code == 200:
            for d in dr.json().get("items",[]):
                designs.append({
                    "id": d.get("id",""),
                    "title": d.get("title","Untitled"),
                    "thumbnail": d.get("thumbnail",{}).get("url",""),
                    "url": d.get("urls",{}).get("edit_url","") or d.get("urls",{}).get("view_url",""),
                    "created": d.get("created_at",""),
                    "updated": d.get("updated_at",""),
                    "type": d.get("design_type",{}).get("name","Design"),
                })
        return {
            "connected": True,
            "user_id": user.get("user_id",""),
            "display_name": user.get("display_name",""),
            "email": user.get("email",""),
            "designs_count": len(designs),
            "designs": designs,
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}


@app.post("/api/canva/design")
async def canva_create_design(req: dict):
    """Create a new blank Canva design."""
    tok = _canva_access_token()
    if not tok:
        raise HTTPException(401, "Canva not connected")
    try:
        import requests as _rc
        title = req.get("title", "WheellsVerse Design")
        body = _canva_design_body(req.get("platform", "blog"), title)
        r = _rc.post(f"{_CANVA_BASE}/rest/v1/designs", headers=_canva_headers(), json=body, timeout=15)
        if r.status_code not in (200, 201):
            raise HTTPException(400, r.text[:300])
        data = r.json().get("design",{})
        _add_log(f"Canva design created: {title}", "INFO")
        return {
            "id": data.get("id",""),
            "title": data.get("title",""),
            "url": data.get("urls",{}).get("edit_url",""),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/canva/export/{design_id}")
async def canva_export_design(design_id: str, req: dict = {}):
    """Start an export job for a Canva design."""
    tok = _canva_access_token()
    if not tok:
        raise HTTPException(401, "Canva not connected")
    try:
        import requests as _rc
        fmt = req.get("format", "PNG")
        r = _rc.post(f"{_CANVA_BASE}/rest/v1/exports", headers=_canva_headers(),
                     json={"design_id": design_id, "format": {"type": fmt}}, timeout=15)
        if r.status_code not in (200, 201):
            raise HTTPException(400, r.text[:300])
        job = r.json().get("job",{})
        return {"job_id": job.get("id",""), "status": job.get("status",""), "format": fmt}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


# ─── Canva Auto-Design Pipeline ───────────────────────────────────────────────

# Platform → (width, height, label) for custom Canva designs
_CANVA_PLATFORM_MAP = {
    "blog":        (1200, 628,  "Blog Featured Image"),
    "wordpress":   (1200, 628,  "Blog Featured Image"),
    "instagram":   (1080, 1080, "Instagram Post"),
    "twitter":     (1200, 675,  "Twitter / X Post"),
    "facebook":    (1200, 630,  "Facebook Post"),
    "youtube":     (1280, 720,  "YouTube Thumbnail"),
    "tiktok":      (1080, 1920, "TikTok Video"),
    "newsletter":  (600,  900,  "Newsletter"),
    "email":       (600,  900,  "Email"),
    "poster":      (794,  1123, "Poster (A4)"),
    "flyer":       (794,  1123, "Flyer (A4)"),
    "logo":        (500,  500,  "Logo"),
    "social":      (1080, 1080, "Social Media Post"),
}

def _canva_design_body(platform: str, title: str) -> dict:
    dims = _CANVA_PLATFORM_MAP.get(platform, (1200, 628, platform.title()))
    w, h, _ = dims
    return {
        "design_type": {"type": "custom", "width": w, "height": h},
        "title": title,
    }

@app.post("/api/canva/auto-design")
async def canva_auto_design(req: dict):
    """
    Smart design creator: given a title + platform, picks the right Canva design
    size and creates it. Returns edit URL so user can customise immediately.
    Body: {title, platform, excerpt (optional)}
    """
    tok = _canva_access_token()
    if not tok:
        return {"error": "Canva not connected — please connect first"}
    try:
        import requests as _rc
        title    = req.get("title", "WheellsVerse Design")
        platform = req.get("platform", "blog").lower()
        dims     = _CANVA_PLATFORM_MAP.get(platform, (1200, 628, platform.title()))
        label    = dims[2]
        body     = _canva_design_body(platform, title)
        r = _rc.post(f"{_CANVA_BASE}/rest/v1/designs", headers=_canva_headers(), json=body, timeout=15)
        if r.status_code not in (200, 201):
            raise HTTPException(400, r.text[:300])
        data  = r.json().get("design", {})
        d_id  = data.get("id", "")
        d_url = data.get("urls", {}).get("edit_url", "")
        _add_log(f"Canva auto-design created [{label}]: {title}", "INFO")
        return {
            "id":          d_id,
            "title":       data.get("title", title),
            "design_type": label,
            "platform":    platform,
            "edit_url":    d_url,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/canva/pipeline")
async def canva_content_pipeline(req: dict):
    """
    Full content → design pipeline.
    Creates Canva design, optionally publishes a WordPress post referencing it.
    Body: {title, body, platform, publish_to_wp (bool), wp_status ('publish'|'draft')}
    """
    tok = _canva_access_token()
    if not tok:
        return {"error": "Canva not connected"}
    import requests as _rc
    title    = req.get("title", "WheellsVerse Content")
    body_txt = req.get("body", "")
    platform = req.get("platform", "blog").lower()
    publish  = req.get("publish_to_wp", False)
    wp_status = req.get("wp_status", "draft")

    # Step 1 — create Canva design
    dims = _CANVA_PLATFORM_MAP.get(platform, (1200, 628, platform.title()))
    design_type = dims[2]
    body_payload = _canva_design_body(platform, title)
    dr = _rc.post(f"{_CANVA_BASE}/rest/v1/designs", headers=_canva_headers(), json=body_payload, timeout=15)
    if dr.status_code not in (200, 201):
        return {"error": f"Canva design failed: {dr.text[:200]}"}
    design = dr.json().get("design", {})
    edit_url = design.get("urls", {}).get("edit_url", "")
    design_id = design.get("id", "")

    result = {
        "design_id":   design_id,
        "design_type": design_type,
        "edit_url":    edit_url,
        "wp_post_id":  None,
        "wp_url":      None,
    }

    # Step 2 — optionally publish to WordPress
    if publish:
        wp_url   = os.getenv("WORDPRESS_URL","").rstrip("/")
        wp_token = os.getenv("WORDPRESS_TOKEN","")
        site     = wp_url.replace("https://","").replace("http://","")
        if wp_url and wp_token:
            canva_link = f'\n\n<p><a href="{edit_url}" target="_blank">🎨 View / edit design in Canva</a></p>'
            post_body = {
                "title":   title,
                "content": body_txt + canva_link,
                "status":  wp_status,
            }
            wp_r = _rc.post(
                f"https://public-api.wordpress.com/rest/v1.1/sites/{site}/posts/new",
                headers={"Authorization": f"Bearer {wp_token}"},
                json=post_body,
                timeout=20,
            )
            if wp_r.status_code in (200, 201):
                wp_data = wp_r.json()
                result["wp_post_id"] = wp_data.get("ID")
                result["wp_url"]     = wp_data.get("URL")
                _add_log(f"Pipeline: WP post created [{wp_status}]: {title}", "INFO")
            else:
                result["wp_error"] = wp_r.text[:200]

    _add_log(f"Canva pipeline complete: {title} ({platform})", "INFO")
    return result


# ─── Publish Pipeline ─────────────────────────────────────────────────────────

def _get_publisher():
    from core.publish_pipeline import get_publisher
    return get_publisher()


@app.get("/api/pipeline/status")
async def pipeline_status():
    """Which social/email platforms are connected and ready."""
    return _get_publisher().get_status()


@app.post("/api/pipeline/publish")
async def publish_content(req: PublishRequest, background_tasks: BackgroundTasks):
    """Publish content to all connected platforms simultaneously."""
    pub = _get_publisher()
    result_holder: Dict[str, Any] = {}

    def _run():
        result = pub.publish(
            content=req.content,
            title=req.title,
            platforms=req.platforms,
            video_url=req.video_url,
            hashtags=req.hashtags,
            slug=req.slug,
        )
        result_holder.update(result)
        _add_log(
            f"Published '{req.title or 'content'}' — "
            f"{result['published']} published, {result['skipped']} skipped",
            "INFO",
        )

    background_tasks.add_task(_run)
    _add_log(f"Publish pipeline triggered: {req.title or 'content'}", "INFO")
    return {"status": "publishing", "platforms": req.platforms or ["twitter","tiktok","email","blog"]}


class PublishFileRequest(BaseModel):
    file_path: str
    platforms: Optional[List[str]] = None
    video_url: Optional[str] = None


@app.post("/api/pipeline/publish/file")
async def publish_file(req: PublishFileRequest, background_tasks: BackgroundTasks):
    """Publish directly from a generated .md file path."""
    full_path = ROOT / req.file_path
    if not full_path.exists():
        raise HTTPException(404, f"File not found: {req.file_path}")

    pub = _get_publisher()

    def _run():
        result = pub.publish_from_file(
            str(full_path),
            platforms=req.platforms,
            video_url=req.video_url,
        )
        _add_log(
            f"Published file '{req.file_path}' — "
            f"{result['published']} published, {result['skipped']} skipped",
            "INFO",
        )

    background_tasks.add_task(_run)
    return {"status": "publishing", "file": req.file_path}


@app.post("/api/pipeline/batch")
async def publish_batch(background_tasks: BackgroundTasks,
                        limit: int = 10, platforms: Optional[str] = None):
    """Publish the N most recent unpublished bot outputs."""
    platform_list = [p.strip() for p in platforms.split(",")] if platforms else None
    outputs_dir = ROOT / "outputs"
    # Gather recent markdown files not yet in blog
    md_files = sorted(
        [f for f in outputs_dir.rglob("*.md")
         if "published" not in str(f)],
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )[:limit]

    pub = _get_publisher()

    def _run():
        for f in md_files:
            try:
                result = pub.publish_from_file(str(f), platforms=platform_list)
                _add_log(
                    f"Batch published: {f.name} — "
                    f"{result['published']} channels",
                    "INFO",
                )
            except Exception as e:
                _add_log(f"Batch publish failed {f.name}: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {"status": "batch_publishing", "files": len(md_files),
            "platforms": platform_list or ["twitter","tiktok","email","blog"]}


# ─── Daily Auto-Publish ───────────────────────────────────────────────────────

@app.post("/api/publish/daily")
async def trigger_daily_publish(background_tasks: BackgroundTasks):
    """Manually trigger the daily auto-publish job right now."""
    def _run():
        from scripts.daily_publish import run_daily_publish
        result = run_daily_publish()
        _add_log(
            f"Manual daily publish: {len(result['published'])} posts published, "
            f"{len(result['errors'])} errors",
            "INFO",
        )
    background_tasks.add_task(_run)
    _add_log("Manual daily publish triggered", "INFO")
    return {
        "status": "running",
        "posts_per_run": int(os.getenv("DAILY_POSTS_COUNT", "5")),
        "schedule_time": os.getenv("DAILY_PUBLISH_TIME", "08:00"),
    }


@app.get("/api/publish/schedule")
async def get_publish_schedule():
    """Return current auto-publish schedule settings."""
    import json
    used_file = ROOT / "data" / "used_topics.json"
    used_count = 0
    if used_file.exists():
        try:
            used_count = len(json.loads(used_file.read_text()))
        except Exception:
            pass
    return {
        "daily_publish_time":  os.getenv("DAILY_PUBLISH_TIME", "08:00"),
        "posts_per_run":       int(os.getenv("DAILY_POSTS_COUNT", "5")),
        "topic_pool_size":     27,
        "topics_used":         used_count,
        "topics_remaining":    max(0, 27 - used_count),
        "netlify_site":        "https://wheellsverse-bots.pages.dev",
    }


# ─── YouTube Integration ──────────────────────────────────────────────────────

class YouTubeUploadRequest(BaseModel):
    video_path:     str
    title:          str
    description:    str = ""
    content:        str = ""        # markdown article → auto-builds description
    tags:           Optional[List[str]] = None
    privacy:        str = "private" # private | unlisted | public
    thumbnail_path: str = ""
    publish_at:     str = ""        # ISO 8601 scheduled time


class YouTubeScriptUploadRequest(BaseModel):
    script_path: str   # path to script_writer .md output
    video_path:  str   # path to rendered MP4
    privacy:     str = "private"


@app.get("/api/youtube/status")
async def youtube_status():
    """YouTube connection status + channel stats."""
    from core.youtube import get_youtube
    return get_youtube().get_status()


@app.post("/api/youtube/auth")
async def youtube_auth():
    """Trigger YouTube OAuth flow (opens browser for one-time authorization)."""
    from core.youtube import get_youtube
    try:
        result = get_youtube().auth()
        _add_log("YouTube OAuth complete — token saved", "INFO")
        return result
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/youtube/upload")
async def youtube_upload(req: YouTubeUploadRequest, background_tasks: BackgroundTasks):
    """Upload a video to YouTube with auto-generated description + affiliate links."""
    def _run():
        from core.youtube import get_youtube
        result = get_youtube().upload_video(
            video_path=req.video_path,
            title=req.title,
            description=req.description,
            content=req.content,
            tags=req.tags,
            privacy=req.privacy,
            thumbnail_path=req.thumbnail_path,
            publish_at=req.publish_at,
        )
        _add_log(f"YouTube upload complete: {result.get('url', '')}", "INFO")
        try:
            from core.telegram import notify_post_live
            notify_post_live(title=req.title, platform="YouTube",
                             url=result.get("url", ""))
        except Exception:
            pass

    background_tasks.add_task(_run)
    return {"status": "uploading", "title": req.title, "privacy": req.privacy}


@app.post("/api/youtube/upload-from-script")
async def youtube_upload_from_script(req: YouTubeScriptUploadRequest,
                                     background_tasks: BackgroundTasks):
    """Upload a video using a script_writer bot output as title + description source."""
    script = ROOT / req.script_path
    if not script.exists():
        raise HTTPException(404, f"Script file not found: {req.script_path}")

    def _run():
        from core.youtube import get_youtube
        result = get_youtube().upload_from_script(
            script_path=str(script),
            video_path=req.video_path,
            privacy=req.privacy,
        )
        _add_log(f"YouTube script-upload complete: {result.get('url', '')}", "INFO")
        try:
            from core.telegram import notify_post_live
            notify_post_live(title=result.get("title", req.script_path),
                             platform="YouTube", url=result.get("url", ""))
        except Exception:
            pass

    background_tasks.add_task(_run)
    return {"status": "uploading", "script": req.script_path}


@app.get("/api/youtube/videos")
async def youtube_list_videos(limit: int = 10):
    """List recent YouTube videos with view/like/comment counts."""
    from core.youtube import get_youtube
    try:
        return {"videos": get_youtube().list_videos(limit=limit)}
    except Exception as e:
        raise HTTPException(400, str(e))


# ─── Stripe Payments ─────────────────────────────────────────────────────────

class InvoiceItem(BaseModel):
    description: str
    amount_cents: int
    quantity: int = 1

class InvoiceRequest(BaseModel):
    customer_email: str
    items: List[InvoiceItem]
    send: bool = True


@app.get("/api/stripe/status")
async def stripe_status():
    """Stripe connection status + account info."""
    from core.stripe_client import get_stripe
    return get_stripe().get_status()


@app.post("/api/stripe/setup")
async def stripe_setup():
    """Create default WheellsVerse products + prices on Stripe (run once)."""
    from core.stripe_client import get_stripe
    try:
        result = get_stripe().setup_default_products()
        _add_log("Stripe products created", "INFO")
        return result
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get("/api/stripe/checkout-links")
async def stripe_checkout_links():
    """Return ready-to-use Stripe payment links for all products."""
    from core.stripe_client import get_stripe
    try:
        return get_stripe().get_checkout_links()
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/stripe/invoice")
async def create_invoice(req: InvoiceRequest):
    """Create and send a Stripe invoice to a customer."""
    from core.stripe_client import get_stripe
    try:
        result = get_stripe().create_invoice(
            customer_email=req.customer_email,
            items=[i.dict() for i in req.items],
            send=req.send,
        )
        _add_log(f"Invoice created for {req.customer_email}", "INFO")
        return result
    except Exception as e:
        raise HTTPException(400, str(e))


# ─── WhatsApp Webhook ─────────────────────────────────────────────────────────

WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "wheellsverse_whatsapp")


@app.get("/api/whatsapp/webhook")
async def whatsapp_webhook_verify(
    hub_mode: str = Query(None, alias="hub.mode"),
    hub_challenge: str = Query(None, alias="hub.challenge"),
    hub_verify_token: str = Query(None, alias="hub.verify_token"),
):
    """Meta webhook verification handshake — subscription only, never delivery authentication."""
    _webhook_gate(*_wa.verify_meta_handshake(hub_mode, hub_verify_token, hub_challenge,
                                             os.getenv("WHATSAPP_VERIFY_TOKEN") or WHATSAPP_VERIFY_TOKEN),
                  provider="whatsapp-handshake")
    return PlainTextResponse(hub_challenge)


@app.post("/api/whatsapp/webhook")
async def whatsapp_webhook_receive(request: Request, background_tasks: BackgroundTasks):
    """Receive incoming WhatsApp messages and status updates.

    This had no authentication at all: it parsed the JSON and handed it straight to
    handle_payload, so anyone could inject arbitrary inbound "messages" and status updates.

    Meta signs the raw body with HMAC-SHA256 keyed by the App Secret and sends it as
    X-Hub-Signature-256. The GET handshake above is a SEPARATE mechanism and deliberately grants
    nothing here — letting a verification endpoint authenticate delivery is how it becomes a bypass.
    """
    raw = await _webhook_body(request)
    _webhook_gate(*_wa.verify_meta_signature(raw, request.headers.get("x-hub-signature-256"),
                                             os.getenv("WHATSAPP_APP_SECRET")), provider="whatsapp")
    try:
        data = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid JSON")

    # Meta retries until it gets a 200, so duplicates are expected rather than suspicious. Dedupe on
    # the message ids the payload carries; acknowledge either way so a retry is not punished into
    # retrying harder.
    ids = [m.get("id") for e in (data.get("entry") or []) for c in (e.get("changes") or [])
           for m in ((c.get("value") or {}).get("messages") or []) if m.get("id")]
    if ids and not any(_wa.claim_event("whatsapp", i) for i in ids):
        return {"status": "ok", "duplicate": True}

    logger.info("WhatsApp webhook received: %s", json.dumps(data)[:500])
    from core.whatsapp import get_client
    background_tasks.add_task(get_client().handle_payload, data)
    return {"status": "ok"}


# ─── WhatsApp Dashboard API ────────────────────────────────────────────────

class WhatsAppSendRequest(BaseModel):
    to: str
    message: str = ""
    media_url: str = ""
    media_type: str = "image"  # image | audio | video

class WhatsAppContactRequest(BaseModel):
    name: str
    phone: str

@app.get("/api/whatsapp/info")
async def whatsapp_info():
    """Get WhatsApp business number info and status."""
    import requests as _req
    token = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if not token or not phone_id:
        return {"configured": False, "error": "Missing credentials"}
    try:
        r = _req.get(
            f"https://graph.facebook.com/v19.0/{phone_id}",
            params={"fields": "display_phone_number,verified_name,code_verification_status,quality_rating", "access_token": token},
            timeout=10
        )
        data = r.json()
        if "error" in data:
            return {"configured": True, "error": data["error"].get("message", "API error")}
        return {
            "configured": True,
            "phone": data.get("display_phone_number", ""),
            "name": data.get("verified_name", ""),
            "status": data.get("code_verification_status", ""),
            "quality": data.get("quality_rating", ""),
            "phone_id": phone_id,
        }
    except Exception as e:
        return {"configured": True, "error": str(e)}

@app.post("/api/whatsapp/send")
async def whatsapp_send(req: WhatsAppSendRequest, request: Request):
    """Send a WhatsApp text or media message from the dashboard."""
    from core.whatsapp import get_client
    client = get_client()
    phone = req.to.strip().replace("+", "").replace(" ", "").replace("-", "")
    logger.info("AUDIT: WhatsApp send to %s from IP %s", phone, request.headers.get("x-forwarded-for", "unknown"))

    if req.media_url:
        mt = req.media_type.lower()
        if mt == "audio":
            ok = client.send_audio(phone, req.media_url)
        elif mt == "video":
            ok = client.send_video(phone, req.media_url, req.message)
        else:
            ok = client.send_image(phone, req.media_url, req.message)
    else:
        if not req.message:
            raise HTTPException(400, "message is required for text messages")
        ok = client.send_message(to=phone, text=req.message)

    if ok:
        _add_log(f"WhatsApp {req.media_type if req.media_url else 'text'} sent to {phone}", "INFO")
        return {"status": "sent", "to": phone}
    raise HTTPException(400, "Failed to send — check WhatsApp credentials")

@app.get("/api/whatsapp/contacts")
async def whatsapp_contacts():
    """Get saved contacts from NarAI memory."""
    try:
        narai = _get_narai()
        if narai:
            contacts = narai._mind.get("contacts", {})
            return {"contacts": [{"name": k, "phone": v} for k, v in contacts.items()]}
    except Exception:
        pass
    return {"contacts": []}

@app.post("/api/whatsapp/contacts")
async def whatsapp_save_contact(req: WhatsAppContactRequest):
    """Save a contact to NarAI memory."""
    try:
        narai = _get_narai()
        if narai:
            narai._save_contact(req.name.lower().strip(), req.phone.strip().replace("+","").replace(" ",""))
            return {"status": "saved", "name": req.name, "phone": req.phone}
    except Exception as e:
        raise HTTPException(400, str(e))
    raise HTTPException(503, "NarAI offline")

@app.delete("/api/whatsapp/contacts/{name}")
async def whatsapp_delete_contact(name: str):
    """Delete a contact from NarAI memory."""
    try:
        narai = _get_narai()
        if narai:
            contacts = narai._mind.get("contacts", {})
            contacts.pop(name.lower(), None)
            narai._mind["contacts"] = contacts
            narai._save_mind()
            return {"status": "deleted"}
    except Exception as e:
        raise HTTPException(400, str(e))
    raise HTTPException(503, "NarAI offline")

@app.get("/api/whatsapp/history")
async def whatsapp_history(limit: int = 50):
    """Get recent WhatsApp message history from activity log."""
    try:
        narai = _get_narai()
        if narai:
            log = narai.get_activity_log(limit=200)
            wa_msgs = [e for e in log if "whatsapp" in e.get("message","").lower() or "send_whatsapp" in e.get("message","").lower()]
            return {"messages": wa_msgs[-limit:]}
    except Exception:
        pass
    return {"messages": []}


# ─── WhatsApp Scheduled Messages ──────────────────────────────────────────

_WA_SCHEDULE_FILE = ROOT / "data" / "wa_schedule.json"

def _load_wa_schedule() -> list:
    try:
        if _WA_SCHEDULE_FILE.exists():
            return json.loads(_WA_SCHEDULE_FILE.read_text())
    except Exception:
        pass
    return []

def _save_wa_schedule(items: list):
    _WA_SCHEDULE_FILE.parent.mkdir(exist_ok=True)
    _WA_SCHEDULE_FILE.write_text(json.dumps(items, indent=2))

class WAScheduleRequest(BaseModel):
    to: str
    message: str
    send_at: str      # ISO datetime string e.g. "2026-04-03T09:00:00"
    repeat: str = "once"  # once | daily | weekly
    label: str = ""   # optional label like "good morning to girlfriend"
    ai_compose: bool = False  # if True, NarAI writes the message at send time

@app.get("/api/whatsapp/schedule")
async def wa_schedule_list():
    """List all scheduled WhatsApp messages."""
    return {"scheduled": _load_wa_schedule()}

@app.post("/api/whatsapp/schedule")
async def wa_schedule_add(req: WAScheduleRequest):
    """Add a new scheduled WhatsApp message."""
    import uuid
    items = _load_wa_schedule()
    item = {
        "id": str(uuid.uuid4())[:8],
        "to": req.to.strip().replace("+","").replace(" ","").replace("-",""),
        "message": req.message,
        "send_at": req.send_at,
        "repeat": req.repeat,
        "label": req.label,
        "ai_compose": req.ai_compose,
        "status": "pending",
        "created_at": datetime.now().isoformat(),
        "last_sent": None,
    }
    items.append(item)
    _save_wa_schedule(items)
    _add_log(f"WhatsApp scheduled: {req.label or req.to} at {req.send_at}", "INFO")
    return {"status": "scheduled", "item": item}

@app.delete("/api/whatsapp/schedule/{item_id}")
async def wa_schedule_delete(item_id: str):
    """Delete a scheduled message."""
    items = _load_wa_schedule()
    items = [i for i in items if i.get("id") != item_id]
    _save_wa_schedule(items)
    return {"status": "deleted"}

@app.patch("/api/whatsapp/schedule/{item_id}/pause")
async def wa_schedule_pause(item_id: str):
    """Pause/resume a scheduled message."""
    items = _load_wa_schedule()
    for item in items:
        if item.get("id") == item_id:
            item["status"] = "paused" if item.get("status") == "pending" else "pending"
            break
    _save_wa_schedule(items)
    return {"status": "updated"}


# ─── WhatsApp Inbox API ────────────────────────────────────────────────────

def _load_wa_inbox() -> list:
    try:
        p = ROOT / "data" / "wa_inbox.json"
        if p.exists():
            return json.loads(p.read_text())
    except Exception:
        pass
    return []

@app.get("/api/whatsapp/inbox")
async def wa_inbox(limit: int = 50, unread: bool = False):
    """Get WhatsApp inbox messages."""
    msgs = _load_wa_inbox()
    if unread:
        msgs = [m for m in msgs if not m.get("read")]
    # Return newest first
    return {"messages": list(reversed(msgs[-limit:]))}

@app.post("/api/whatsapp/inbox/{msg_id}/reply")
async def wa_inbox_reply(msg_id: str, req: WhatsAppSendRequest):
    """Reply to a specific WhatsApp message."""
    from core.whatsapp import get_client
    wa = get_client()
    inbox = _load_wa_inbox()
    msg = next((m for m in inbox if m.get("id") == msg_id), None)
    if not msg:
        raise HTTPException(404, "Message not found")
    phone = msg["from"]
    ok = wa.send_message(to=phone, text=req.message)
    if ok:
        # Mark as replied
        for m in inbox:
            if m.get("id") == msg_id:
                m["replied"] = True
                m["reply"] = req.message
                m["read"] = True
                break
        (ROOT / "data" / "wa_inbox.json").write_text(json.dumps(inbox, indent=2))
        return {"status": "sent"}
    raise HTTPException(400, "Send failed")

@app.patch("/api/whatsapp/inbox/{msg_id}/read")
async def wa_inbox_mark_read(msg_id: str):
    """Mark a message as read."""
    inbox = _load_wa_inbox()
    for m in inbox:
        if m.get("id") == msg_id:
            m["read"] = True
            break
    (ROOT / "data" / "wa_inbox.json").write_text(json.dumps(inbox, indent=2))
    return {"status": "ok"}

@app.get("/api/whatsapp/inbox/unread_count")
async def wa_unread_count():
    """Get count of unread messages."""
    inbox = _load_wa_inbox()
    return {"count": sum(1 for m in inbox if not m.get("read"))}


# ─── Reddit Automation ───────────────────────────────────────────────────────

class RedditPostRequest(BaseModel):
    title: str
    body:  str
    niche: str = ""                         # auto-detect if empty
    subreddits: Optional[List[str]] = None  # override auto-routing


@app.get("/api/reddit/status")
async def reddit_status():
    """Reddit connection status."""
    from core.reddit import get_reddit
    return get_reddit().get_status()


@app.post("/api/reddit/post")
async def reddit_post(req: RedditPostRequest, background_tasks: BackgroundTasks):
    """Post content to targeted subreddits based on niche."""
    result_holder: list = []

    def _run():
        from core.reddit import get_reddit
        results = get_reddit().post_to_niche(
            title=req.title,
            body=req.body,
            niche=req.niche or None,
            subreddits=req.subreddits,
        )
        result_holder.extend(results)
        posted = [r for r in results if r.get("status") == "posted"]
        _add_log(f"Reddit: posted to {len(posted)} subreddits", "INFO")

    background_tasks.add_task(_run)
    return {"status": "posting", "title": req.title[:80]}


class RedditRepurposeRequest(BaseModel):
    content: str
    title:   str = ""
    formats: Optional[List[str]] = None   # None = all 6 formats


@app.post("/api/reddit/post-repurposed")
async def reddit_post_repurposed(req: RedditRepurposeRequest, background_tasks: BackgroundTasks):
    """Repurpose content then post the Reddit format automatically."""
    def _run():
        from core.repurpose import repurpose
        from core.reddit import get_reddit
        repurposed = repurpose(content=req.content, title=req.title,
                               formats=["reddit_post"])
        results = get_reddit().post_from_repurposed(repurposed)
        posted = [r for r in results if r.get("status") == "posted"]
        _add_log(f"Reddit repurpose+post: {len(posted)} subreddits", "INFO")

    background_tasks.add_task(_run)
    return {"status": "repurposing_and_posting"}


# ─── System Report + Budget ──────────────────────────────────────────────────

@app.get("/api/system/report")
async def system_report():
    """Full system health + service status + budget/credits report."""
    import datetime as _dt

    report = {
        "ts": _dt.datetime.utcnow().isoformat(),
        "services": [],
        "budget": {},
        "revenue": {},
        "system": {},
    }

    # ── Services ──────────────────────────────────────────────────────────────
    def _svc(name, icon, check_fn, docs=""):
        try:
            result = check_fn()
            ok = result.get("connected") or result.get("configured") or result.get("ok") or result.get("status") == "ok"
            note = result.get("username") or result.get("bot_name") or result.get("account_id") or result.get("reason") or ""
            credits_ = result.get("credits")
            subscribers = result.get("subscriber_count")
            extra = {}
            if credits_ is not None: extra["credits"] = credits_
            if subscribers is not None: extra["subscribers"] = subscribers
            return {"name": name, "icon": icon, "ok": bool(ok), "note": str(note)[:80], "docs": docs, **extra}
        except Exception as e:
            return {"name": name, "icon": icon, "ok": False, "note": str(e)[:80], "docs": docs}

    # Anthropic
    try:
        ak = os.getenv("ANTHROPIC_API_KEY","")
        report["services"].append({"name":"Anthropic (Claude AI)","icon":"🤖","ok":bool(ak),"note":"API key set" if ak else "Missing ANTHROPIC_API_KEY","docs":"console.anthropic.com"})
    except Exception as e:
        logger.warning(f"Anthropic status check failed: {e}")

    # OpenAI
    try:
        ak = os.getenv("OPENAI_API_KEY","")
        report["services"].append({"name":"OpenAI (GPT)","icon":"🟢","ok":bool(ak),"note":"API key set" if ak else "Missing OPENAI_API_KEY","docs":"platform.openai.com"})
    except Exception as e:
        logger.warning(f"OpenAI status check failed: {e}")

    # Telegram
    try:
        from core.telegram import get_notifier
        r = get_notifier().get_status()
        report["services"].append({"name":"Telegram Bot","icon":"✈️","ok":r.get("connected",False),"note":r.get("username","") or r.get("error",""),"docs":"t.me/BotFather"})
    except Exception as e:
        report["services"].append({"name":"Telegram Bot","icon":"✈️","ok":False,"note":str(e)[:60]})

    # Stripe
    try:
        from core.stripe_client import get_stripe
        r = get_stripe().get_status()
        report["services"].append({"name":"Stripe (Payments)","icon":"💳","ok":r.get("connected",False),"note":f"mode={r.get('mode','?')} acct={r.get('account_id','?')[:12]}","docs":"dashboard.stripe.com"})
    except Exception as e:
        report["services"].append({"name":"Stripe (Payments)","icon":"💳","ok":False,"note":str(e)[:60]})

    # ConvertKit
    try:
        from core.convertkit import ConvertKitClient
        r = ConvertKitClient().get_status()
        subs = r.get("subscriber_count", 0)
        report["services"].append({"name":"ConvertKit (Email)","icon":"📬","ok":r.get("connected",False),"note":f"{subs} subscribers","docs":"app.convertkit.com","subscribers":subs})
    except Exception as e:
        report["services"].append({"name":"ConvertKit (Email)","icon":"📬","ok":False,"note":str(e)[:60]})

    # HeyGen
    try:
        from core.heygen import HeyGenClient
        r = HeyGenClient().get_status()
        creds = r.get("credits", "?")
        report["services"].append({"name":"HeyGen (AI Video)","icon":"🎬","ok":r.get("configured",False),"note":f"{creds} credits remaining","docs":"app.heygen.com","credits":creds})
    except Exception as e:
        report["services"].append({"name":"HeyGen (AI Video)","icon":"🎬","ok":False,"note":str(e)[:60]})

    # ElevenLabs
    try:
        ak = os.getenv("ELEVENLABS_API_KEY","")
        report["services"].append({"name":"ElevenLabs (Voice)","icon":"🎙","ok":bool(ak),"note":"API key set" if ak else "Missing key","docs":"elevenlabs.io"})
    except Exception as e:
        logger.warning(f"ElevenLabs status check failed: {e}")

    # Facebook/Instagram
    try:
        tok = os.getenv("FACEBOOK_PAGE_TOKEN","")
        pid = os.getenv("FACEBOOK_PAGE_ID","")
        ok = bool(tok and pid)
        report["services"].append({"name":"Facebook / Instagram","icon":"📘","ok":ok,"note":f"page_id={pid}" if ok else "Missing PAGE_TOKEN or PAGE_ID","docs":"developers.facebook.com"})
    except Exception as e:
        logger.warning(f"Facebook/Instagram status check failed: {e}")

    # Twitter
    try:
        from core.twitter import TwitterClient
        r = TwitterClient().get_status()
        report["services"].append({"name":"Twitter / X","icon":"🐦","ok":r.get("connected",False),"note":r.get("username","") or "Not configured","docs":"developer.twitter.com"})
    except Exception:
        report["services"].append({"name":"Twitter / X","icon":"🐦","ok":False,"note":"Missing API keys"})

    # YouTube
    try:
        from core.youtube import get_youtube_status
        r = get_youtube_status()
        report["services"].append({"name":"YouTube","icon":"▶️","ok":r.get("connected",False),"note":r.get("channel","") or r.get("reason","OAuth needed")[:60],"docs":"console.cloud.google.com"})
    except Exception:
        yt_key = os.getenv("YOUTUBE_API_KEY","")
        yt_cid = os.getenv("YOUTUBE_CLIENT_ID","")
        report["services"].append({"name":"YouTube","icon":"▶️","ok":bool(yt_key and yt_cid),"note":"API key set, OAuth needed" if (yt_key and yt_cid) else "Missing credentials"})

    # WhatsApp
    try:
        tok = os.getenv("WHATSAPP_ACCESS_TOKEN","")
        pid = os.getenv("WHATSAPP_PHONE_NUMBER_ID","")
        ok = bool(tok and pid)
        report["services"].append({"name":"WhatsApp","icon":"📱","ok":ok,"note":f"phone_id={pid}" if ok else "Missing token or phone ID","docs":"developers.facebook.com/docs/whatsapp"})
    except Exception as e:
        logger.warning(f"WhatsApp status check failed: {e}")

    # Reddit
    try:
        cid = os.getenv("REDDIT_CLIENT_ID","")
        report["services"].append({"name":"Reddit","icon":"🔴","ok":bool(cid),"note":"Configured" if cid else "Missing CLIENT_ID","docs":"reddit.com/prefs/apps"})
    except Exception as e:
        logger.warning(f"Reddit status check failed: {e}")

    # WordPress
    try:
        wp_url = os.getenv("WORDPRESS_URL","")
        report["services"].append({"name":"WordPress","icon":"🌐","ok":bool(wp_url),"note":wp_url[:40] if wp_url else "Missing WORDPRESS_URL","docs":"wordpress.org"})
    except Exception as e:
        logger.warning(f"WordPress status check failed: {e}")

    # Serper (Google Search)
    try:
        ak = os.getenv("SERPER_API_KEY","")
        report["services"].append({"name":"Serper (Google Search)","icon":"🔍","ok":bool(ak),"note":"API key set" if ak else "Missing key","docs":"serper.dev"})
    except Exception as e:
        logger.warning(f"Serper status check failed: {e}")

    # ── Budget / Credits ──────────────────────────────────────────────────────
    report["budget"] = {
        "monthly_costs": [
            {"name": "Railway (Hosting)",    "cost": 5.00,  "cycle": "monthly", "status": "active"},
            {"name": "Anthropic (Claude)",   "cost": "pay-per-use", "cycle": "usage", "status": "active",
             "note": "~$0.003/1K tokens (Haiku)"},
            {"name": "OpenAI (GPT-4o)",      "cost": "pay-per-use", "cycle": "usage", "status": "active",
             "note": "~$0.005/1K tokens"},
            {"name": "HeyGen (Videos)",      "cost": "credits", "cycle": "per-video", "status": "active",
             "note": "3 credits left"},
            {"name": "ElevenLabs (Voice)",   "cost": "pay-per-use", "cycle": "usage", "status": "active"},
            {"name": "Serper (Search)",      "cost": "pay-per-use", "cycle": "usage", "status": "active",
             "note": "2,500 free/mo"},
        ],
        "heygen_credits": 3,
        "convertkit_subscribers": 0,
    }

    # ── Revenue ───────────────────────────────────────────────────────────────
    try:
        from core.impact import get_earnings
        earnings = get_earnings()
        report["revenue"] = earnings
    except Exception as e:
        logger.warning(f"Revenue fetch failed: {e}")
        report["revenue"] = {"today": 0, "week": 0, "month": 0, "all_time": 0}

    # ── System ────────────────────────────────────────────────────────────────
    total = len(report["services"])
    ok_count = sum(1 for s in report["services"] if s["ok"])
    report["system"] = {
        "services_total": total,
        "services_ok": ok_count,
        "services_failing": total - ok_count,
        "health_pct": round(ok_count / total * 100) if total else 0,
        "uptime_seconds": int((ROOT / "data").stat().st_mtime) if (ROOT / "data").exists() else 0,
        "autopilot": True,
        "narai_online": True,
    }

    return report


# ─── Telegram Notifications ──────────────────────────────────────────────────

@app.get("/api/telegram/status")
async def telegram_status():
    """Telegram bot connection status."""
    from core.telegram import get_notifier
    return get_notifier().get_status()


@app.post("/api/telegram/test")
async def telegram_test():
    """Send a test Telegram notification."""
    from core.telegram import notify
    ok = notify("🤖 <b>WheellsVerse</b> — Telegram notifications are working! ✅")
    if ok:
        return {"status": "sent"}
    raise HTTPException(400, "Telegram not configured — add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env")


# ─── Telegram Incoming Webhook (instant two-way NarAI chat) ──────────────────

# Hold references to background tasks so asyncio's GC doesn't reap them mid-call.
_TG_BG_TASKS: set = set()


def _format_telegram_html(text: str) -> str:
    """Escape user content, then convert minimal NarAI markdown to Telegram HTML.
    Order matters: escape first so `<` in code samples doesn't break the HTML parse.
    """
    import html as _html, re as _re
    safe = _html.escape(text)
    safe = _re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe)
    safe = _re.sub(r"`(.+?)`", r"<code>\1</code>", safe)
    return safe


async def _telegram_v2_reply(text: str, chat_id: str, tg_token: str) -> None:
    """Run NarAI v2 pipeline and send the reply. Errors are logged, not raised —
    Telegram already got its 200 response and will not retry."""
    import httpx as _httpx
    try:
        from narai.api.routes.chat import run_pipeline_async
        async with _httpx.AsyncClient(timeout=30) as client:
            await client.post(
                f"https://api.telegram.org/bot{tg_token}/sendChatAction",
                json={"chat_id": chat_id, "action": "typing"},
            )
            result = await run_pipeline_async(user_id="owner", user_message=text)
            reply_html = _format_telegram_html(result.get("reply", "")) or "I'm here."
            r = await client.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": chat_id, "text": reply_html, "parse_mode": "HTML"},
            )
            print(
                f"[TG-V2] mode={result.get('mode')} overwhelm={result.get('overwhelm')} "
                f"tier={result.get('tier')} tokens={result.get('tokens')} "
                f"sendMessage={r.status_code}",
                flush=True,
            )
    except Exception as _e:
        import traceback
        print(f"[TG-V2] reply failed: {_e}\n{traceback.format_exc()}", flush=True)


@app.post("/api/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    """Telegram pushes every incoming message here. Routes through the NarAI v2
    pipeline (Steps 1-7: identity / memory / overwhelm / mode / pattern context).

    Security: owner-only via TELEGRAM_CHAT_ID; webhook secret validated against
    TELEGRAM_WEBHOOK_SECRET when set. Returns 200 immediately so Telegram doesn't
    retry — the reply is sent from a background asyncio task.
    """
    # Telegram echoes setWebhook's `secret_token` in this header on every request. The old guard was
    # `if expected_secret and header != expected_secret` — with the variable unset the check vanished
    # and every anonymous POST was processed as a genuine update. Unset is now 503, and the compare
    # is constant-time.
    _webhook_gate(*_wa.verify_telegram(x_telegram_bot_api_secret_token,
                                       os.getenv("TELEGRAM_WEBHOOK_SECRET")), provider="telegram")

    raw = await _webhook_body(request)
    try:
        data = json.loads(raw)
    except Exception:
        return {"ok": True}
    if not isinstance(data, dict):
        return {"ok": True}

    # update_id is Telegram's own delivery identifier; a retry carries the same one.
    if not _wa.claim_event("telegram", str(data.get("update_id") or "")):
        return {"ok": True, "duplicate": True}

    msg = (data.get("message")
           or data.get("channel_post")
           or data.get("edited_message")
           or {})
    text = (msg.get("text") or "").strip()
    if not text:
        return {"ok": True}

    chat = msg.get("chat", {})
    chat_id = str(chat.get("id", ""))
    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not tg_token:
        print("[TG-V2] ERROR: TELEGRAM_BOT_TOKEN not set", flush=True)
        return {"ok": True}

    owner_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    if owner_chat_id and chat_id != owner_chat_id:
        print(f"[TG-V2] dropping non-owner chat_id={chat_id}", flush=True)
        return {"ok": True}

    # /mode <op|companion> and /reset translate to natural-language phrases the
    # mode_router already parses — keeps a single override path. /help replies inline.
    if text.startswith("/mode "):
        text = f"stay in {text.split(None, 1)[1].strip()} mode"
    elif text == "/reset":
        text = "release mode lock"
    elif text == "/help":
        import httpx as _httpx_help
        async with _httpx_help.AsyncClient(timeout=10) as client:
            await client.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": (
                        "<b>NarAI Telegram</b>\n\n"
                        "/mode operator — force operator mode\n"
                        "/mode companion — force companion mode\n"
                        "/reset — release mode lock\n"
                        "/help — this message"
                    ),
                    "parse_mode": "HTML",
                },
            )
        return {"ok": True}
    elif text.startswith("/"):
        return {"ok": True}

    print(f"[TG-V2] msg from chat_id={chat_id}: {text[:80]}", flush=True)
    task = asyncio.create_task(_telegram_v2_reply(text, chat_id, tg_token))
    _TG_BG_TASKS.add(task)
    task.add_done_callback(_TG_BG_TASKS.discard)
    return {"ok": True}


@app.post("/api/telegram/register_webhook")
async def telegram_register_webhook():
    """Register the Railway URL as Telegram webhook for instant message delivery."""
    token    = os.getenv("TELEGRAM_BOT_TOKEN", "")
    base_url = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    if not token or not base_url:
        raise HTTPException(400, "TELEGRAM_BOT_TOKEN and RAILWAY_PUBLIC_URL required")
    import requests as _req
    # Delete any existing webhook / pending getUpdates first
    _req.post(f"https://api.telegram.org/bot{token}/deleteWebhook",
              json={"drop_pending_updates": True}, timeout=10)
    webhook_url = f"{base_url}/api/telegram/webhook"
    resp = _req.post(
        f"https://api.telegram.org/bot{token}/setWebhook",
        json={"url": webhook_url, "allowed_updates": ["message", "channel_post"]},
        timeout=10,
    )
    result = resp.json()
    logger.info("Telegram webhook registration: %s", result)
    return {"webhook_url": webhook_url, "telegram_response": result}


# ─── Auto-Repurposing Pipeline ───────────────────────────────────────────────

@app.post("/api/repurpose")
async def repurpose_content(req: RedditRepurposeRequest, background_tasks: BackgroundTasks):
    """Repurpose markdown content into Twitter thread, TikTok caption, email subjects,
    Reddit post, Instagram caption, and LinkedIn post — all at once."""
    result_holder: Dict[str, Any] = {}

    def _run():
        from core.repurpose import repurpose
        result = repurpose(content=req.content, title=req.title, formats=req.formats)
        result_holder.update(result)
        _add_log(f"Repurposed '{result.get('title', 'content')}' into "
                 f"{len(result.get('formats', {}))} formats", "INFO")

    background_tasks.add_task(_run)
    return {"status": "repurposing", "formats": req.formats or ["twitter_thread","tiktok_caption",
            "email_subjects","reddit_post","instagram_caption","linkedin_post"]}


@app.post("/api/repurpose/file")
async def repurpose_file(file_path: str, background_tasks: BackgroundTasks,
                         formats: Optional[str] = None):
    """Repurpose a markdown file from outputs/ into all platform formats."""
    full_path = ROOT / file_path
    if not full_path.exists():
        raise HTTPException(404, f"File not found: {file_path}")

    fmt_list = [f.strip() for f in formats.split(",")] if formats else None

    def _run():
        from core.repurpose import repurpose_file as _repurpose
        result = _repurpose(str(full_path), formats=fmt_list)
        _add_log(f"Repurposed file {file_path} → {len(result.get('formats',{}))} formats", "INFO")

    background_tasks.add_task(_run)
    return {"status": "repurposing", "file": file_path}


# ─── Affiliate Click Tracking ────────────────────────────────────────────────

@app.get("/go/{partner}")
async def affiliate_redirect(partner: str, request: Request, background_tasks: BackgroundTasks):
    """A tracked link: a 302 to the key's destination, and one row in the clicks
    table (core/click_tracker.py), with no visitor address. A key outside
    [a-z0-9_-]{1,64} after lower-casing, or with no destination, answers 404.
    The row is stored after the redirect is sent, and best effort: a database
    error is logged and never blocks the redirect. Past 30 stored clicks a
    minute from one client (300 from everyone), it still redirects but stores
    nothing. A Stripe Payment Link gets client_reference_id=<click id> for a
    click within the limit (the one that is stored). Never cached: each click
    is its own."""
    if request.method == "HEAD":   # newer FastAPI versions send HEAD to GET routes; a link checker is not a click
        raise HTTPException(405, "Method Not Allowed", headers={"Allow": "GET"})
    from core import click_tracker
    from core.board.util import client_ip
    from fastapi.responses import RedirectResponse
    click = click_tracker.new_click(partner, referrer=request.headers.get("referer", ""),
                                    query=request.query_params)
    if click is None:
        raise HTTPException(404, "Unknown affiliate partner")
    url = click.destination
    if click_tracker.allow_click(client_ip(request)):
        background_tasks.add_task(click_tracker.save_click, click)
        url = click.url
    _add_log(f"Affiliate click: {click.partner}", "INFO")
    return RedirectResponse(url=url, status_code=302, headers={"Cache-Control": "no-store"})


@app.get("/api/clicks")
def get_click_stats():
    """Affiliate click stats from the clicks table: total, by partner, the 20
    newest (no visitor address: none is stored), and the sales that came
    through a tracked link, from the ledger. Counts are null, with connected
    false and a note, when the database cannot be read."""
    from core.click_tracker import get_stats
    return get_stats()


# ─── Blog Command Board ───────────────────────────────────────────────────────

_BLOG_ARTICLES = [
    {"filename":"20260326-10-ai-tools-that-replace-500-month-in-software-subscriptions.html","title":"10 AI Tools That Replace $500/Month in Software Subscriptions","category":"AI Tools","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-5-ai-tools-that-help-you-make-money-while-you-sleep.html","title":"5 AI Tools That Help You Make Money While You Sleep","category":"AI Tools","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-best-beginner-crypto-wallets-2025-safety-guide.html","title":"Best Beginner Crypto Wallets 2025 — Safety Guide","category":"Crypto","date":"2026-03-26","affiliates":["coinbase"]},
    {"filename":"20260326-best-crypto-exchange-for-beginners-in-2025-coinbase-vs-binan.html","title":"Best Crypto Exchange for Beginners in 2025: Coinbase vs Binance","category":"Crypto","date":"2026-03-26","affiliates":["coinbase","webull"]},
    {"filename":"20260326-boost-your-crypto-portfolio-with-smart-investing-strategies.html","title":"Boost Your Crypto Portfolio With Smart Investing Strategies","category":"Crypto","date":"2026-03-26","affiliates":["coinbase"]},
    {"filename":"20260326-coinbase-vs-kraken-vs-binance-which-is-best-for-beginners.html","title":"Coinbase vs Kraken vs Binance: Which Is Best for Beginners?","category":"Crypto","date":"2026-03-26","affiliates":["coinbase"]},
    {"filename":"20260326-cryptocurrency-trends-insights-and-opportunities.html","title":"Cryptocurrency Trends, Insights and Opportunities","category":"Crypto","date":"2026-03-26","affiliates":["coinbase"]},
    {"filename":"20260326-latest-in-crypto-news.html","title":"Latest in Crypto News","category":"Crypto","date":"2026-03-26","affiliates":["coinbase"]},
    {"filename":"20260326-dividend-stocks-that-pay-monthly-income-2025.html","title":"Dividend Stocks That Pay Monthly Income 2025","category":"Stocks","date":"2026-03-26","affiliates":["webull","amazon"]},
    {"filename":"20260326-how-to-get-a-free-stock-on-robinhood-in-2025-and-what-to-inv.html","title":"How to Get a Free Stock on Robinhood in 2025","category":"Stocks","date":"2026-03-26","affiliates":["webull"]},
    {"filename":"20260326-how-to-start-investing-in-etfs-with-100.html","title":"How to Start Investing in ETFs With $100","category":"Stocks","date":"2026-03-26","affiliates":["webull","amazon"]},
    {"filename":"20260326-affiliate-campaign-best-investing-apps-with-signup-bonuses-i.html","title":"Best Investing Apps With Signup Bonuses in 2025","category":"Stocks","date":"2026-03-26","affiliates":["webull","coinbase"]},
    {"filename":"20260326-exploring-high-ticket-affiliate-programs-maximize-your-earni.html","title":"The Ultimate Guide to High-Ticket Affiliate Programs","category":"Passive Income","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-how-to-build-3-passive-income-streams-in-90-days-starting-wi.html","title":"How to Build 3 Passive Income Streams in 90 Days Starting With $0","category":"Passive Income","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-passive-income-7-passive-income-streams-that-made-real-peopl.html","title":"7 Passive Income Streams That Made Real People $500/Month — With Proof","category":"Passive Income","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-passive-income-how-to-make-500-a-month-in-passive-income-fro.html","title":"How to Make $500 a Month in Passive Income From Home","category":"Passive Income","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260327-best-of-passive-income-march-2026-unlock-financial-freedom-w.html","title":"Best of Passive Income: March 2026 — Unlock Financial Freedom","category":"Passive Income","date":"2026-03-27","affiliates":["amazon"]},
    {"filename":"20260326-side-hustles-that-made-real-people-1-000-month-in-2025-no-ex.html","title":"Side Hustles That Made Real People $1,000+/Month in 2025","category":"Side Hustles","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260326-top-side-hustles-earning-2000-a-month-in-2025.html","title":"Top Side Hustles Earning $2,000 a Month in 2025","category":"Side Hustles","date":"2026-03-26","affiliates":["amazon"]},
    {"filename":"20260327-can-startups-with-no-revenue-still-get-grants-grantwatch.html","title":"Can Startups With No Revenue Still Get Grants?","category":"Side Hustles","date":"2026-03-27","affiliates":["amazon"]},
]

_NETLIFY_BASE = "https://wheellsverse-bots.pages.dev/blog/"

@app.get("/api/blog/articles")
def blog_articles():
    """Blog Command Board — the 20 live articles. A plain def: the clicks are
    counted by the database, in the threadpool. clicks_total is null when the
    clicks cannot be counted. Each article's clicks is null: a stored click
    keeps only the referring site (its host), never the page, so clicks per
    article are not measured (clicks_note says so)."""
    from core.click_tracker import total_clicks

    cat_counts: Dict[str, int] = {}
    for art in _BLOG_ARTICLES:
        cat_counts[art["category"]] = cat_counts.get(art["category"], 0) + 1
    top_category = max(cat_counts, key=lambda k: cat_counts[k]) if cat_counts else ""

    all_affiliates: set = set()
    for art in _BLOG_ARTICLES:
        all_affiliates.update(art["affiliates"])

    articles = []
    for art in _BLOG_ARTICLES:
        slug = art["filename"].replace(".html", "")
        articles.append({
            "filename":   art["filename"],
            "title":      art["title"],
            "category":   art["category"],
            "date":       art["date"],
            "slug":       slug,
            "url":        _NETLIFY_BASE + art["filename"],
            "affiliates": art["affiliates"],
            "clicks":     None,                  # not measured: never a 0 for a count nobody took
            "status":     "live",
        })

    return {
        "articles":        articles,
        "total":           len(articles),
        "clicks_total":    total_clicks(),
        "clicks_note":     "Clicks per article are not measured: a stored click keeps only the referring site.",
        "top_category":    top_category,
        "active_programs": len(all_affiliates),
        "category_counts": cat_counts,
    }


# ─── Reddit Blitz ─────────────────────────────────────────────────────────────

_REDDIT_QUEUE_FILE = Path(__file__).parent.parent / "data" / "reddit_queue.json"


def _load_reddit_queue() -> Dict:
    if _REDDIT_QUEUE_FILE.exists():
        try:
            return json.loads(_REDDIT_QUEUE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"queue": [], "generated_at": None, "total_posted": 0}


def _save_reddit_queue(data: Dict):
    _REDDIT_QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _REDDIT_QUEUE_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def _generate_reddit_post(title: str, category: str, url: str) -> Dict:
    """GPT writes a Reddit self-post in personal-story format."""
    cat_map = {
        "Crypto": "crypto",
        "Stocks": "investing",
        "Passive Income": "passive_income",
        "Side Hustles": "side_hustle",
        "AI Tools": "ai_tools",
    }
    niche = cat_map.get(category, "passive_income")
    prompt = (
        f"Write a Reddit self-post for r/{niche} in an honest personal-story format.\n"
        f"Topic: {title}\nBlog URL: {url}\n\n"
        "Rules: No obvious promotion. Start with a personal experience. "
        "Share 3 genuine insights. End with a question to spark discussion. "
        "Mention the blog link naturally as 'I wrote more about this here: [link]'.\n"
        "Return exactly this JSON (no other text):\n"
        '{"reddit_title":"<post title max 200 chars>","body":"<self-post body 150-250 words>","niche":"' + niche + '"}'
    )
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[{"role": "user", "content": prompt}],
            max_tokens=500, temperature=0.75,
        )
        import re as _re
        raw = resp.choices[0].message.content.strip()
        raw = _re.sub(r"^```json?\s*", "", raw).rstrip("`").strip()
        return json.loads(raw)
    except Exception as e:
        _add_log(f"Reddit post gen failed for {title[:40]}: {e}", "ERROR")
        return {
            "reddit_title": title[:200],
            "body": f"I've been researching {title.lower()} and found some great insights. Here's what I learned:\n\n{url}\n\nWhat's your experience with this?",
            "niche": niche,
        }


@app.get("/api/reddit/blitz/queue")
async def reddit_blitz_queue():
    data = _load_reddit_queue()
    queue = data.get("queue", [])
    arts = [{
        "slug":          item["slug"],
        "title":         item["title"],
        "category":      item.get("category", ""),
        "reddit_title":  item.get("reddit_title", ""),
        "body":          item.get("body", ""),
        "niche":         item.get("niche", ""),
        "status":        item.get("status", "pending"),
        "posted_at":     item.get("posted_at"),
        "reddit_url":    item.get("reddit_url", ""),
        "url":           item.get("url", ""),
    } for item in queue]
    return {
        "articles":     arts,
        "total":        len(arts),
        "pending":      len([a for a in arts if a["status"] == "pending"]),
        "posted":       len([a for a in arts if a["status"] == "posted"]),
        "failed":       len([a for a in arts if a["status"] == "failed"]),
        "generated_at": data.get("generated_at"),
    }


@app.post("/api/reddit/blitz/generate")
async def reddit_blitz_generate(background_tasks: BackgroundTasks):
    existing = {item["slug"] for item in _load_reddit_queue().get("queue", [])}
    new_articles = [a for a in _BLOG_ARTICLES if a["filename"].replace(".html", "") not in existing]
    if not new_articles:
        return {"status": "already_generated", "message": "All articles already have Reddit posts."}

    def _generate_all():
        data = _load_reddit_queue()
        for art in new_articles:
            slug = art["filename"].replace(".html", "")
            url  = _NETLIFY_BASE + art["filename"]
            result = _generate_reddit_post(art["title"], art["category"], url)
            data["queue"].append({
                "slug":         slug,
                "title":        art["title"],
                "category":     art["category"],
                "url":          url,
                "reddit_title": result.get("reddit_title", art["title"]),
                "body":         result.get("body", ""),
                "niche":        result.get("niche", "passive_income"),
                "status":       "pending",
                "posted_at":    None,
                "reddit_url":   "",
            })
            _save_reddit_queue(data)
        data["generated_at"] = datetime.now().isoformat()
        _save_reddit_queue(data)
        _add_log(f"Reddit Blitz: {len(new_articles)} posts generated", "INFO")

    background_tasks.add_task(_generate_all)
    return {"status": "generating", "count": len(new_articles)}


@app.post("/api/reddit/blitz/post-next")
async def reddit_blitz_post_next(count: int = 1):
    from core.reddit import get_reddit
    reddit = get_reddit()
    if not reddit.is_connected():
        raise HTTPException(400, "Reddit not connected — add credentials to .env")

    data = _load_reddit_queue()
    pending = [item for item in data["queue"] if item["status"] == "pending"]
    if not pending:
        return {"status": "empty", "message": "No pending Reddit posts."}

    results = []
    for item in pending[:count]:
        try:
            posts = reddit.post_to_niche(
                title=item["reddit_title"],
                body=item["body"],
                niche=item["niche"],
                delay_seconds=5,
            )
            posted = [p for p in posts if p.get("status") == "posted"]
            item["status"] = "posted" if posted else "failed"
            item["posted_at"] = datetime.now().isoformat()
            item["reddit_url"] = posted[0]["url"] if posted else ""
            data["total_posted"] = data.get("total_posted", 0) + len(posted)
            results.append({"slug": item["slug"], "status": item["status"], "url": item["reddit_url"]})
            _add_log(f"Reddit posted: {item['title'][:50]}", "INFO")
        except Exception as e:
            item["status"] = "failed"
            results.append({"slug": item["slug"], "status": "failed", "error": str(e)})
            _add_log(f"Reddit post failed: {item['title'][:40]} — {e}", "ERROR")
        _save_reddit_queue(data)

    return {"posted": len([r for r in results if r["status"] == "posted"]),
            "failed":  len([r for r in results if r["status"] == "failed"]),
            "results": results}


@app.post("/api/reddit/blitz/reset/{slug}")
async def reddit_blitz_reset(slug: str):
    data = _load_reddit_queue()
    for item in data["queue"]:
        if item["slug"] == slug:
            item["status"] = "pending"
            item["posted_at"] = None
            item["reddit_url"] = ""
            _save_reddit_queue(data)
            return {"status": "reset", "slug": slug}
    raise HTTPException(404, f"Slug not found: {slug}")


def _reddit_scheduled_post(count: int = 1) -> None:
    """Sync helper called by scheduler to post N pending Reddit posts."""
    try:
        from core.reddit import get_reddit
        reddit = get_reddit()
        if not reddit.is_connected():
            _add_log("Reddit auto-post skipped — not connected", "WARNING")
            return
        data = _load_reddit_queue()
        pending = [item for item in data["queue"] if item["status"] == "pending"]
        if not pending:
            _add_log("Reddit auto-post: no pending posts", "INFO")
            return
        for item in pending[:count]:
            try:
                posts = reddit.post_to_niche(title=item["reddit_title"], body=item["body"],
                                             niche=item["niche"], delay_seconds=5)
                posted = [p for p in posts if p.get("status") == "posted"]
                item["status"] = "posted" if posted else "failed"
                item["posted_at"] = datetime.now().isoformat()
                item["reddit_url"] = posted[0]["url"] if posted else ""
                _add_log(f"Reddit auto-post ✅ {item['title'][:50]}", "INFO")
            except Exception as e:
                item["status"] = "failed"
                _add_log(f"Reddit auto-post ❌ {item['title'][:40]} — {e}", "ERROR")
            _save_reddit_queue(data)
    except Exception as e:
        _add_log(f"Reddit scheduled post error: {e}", "ERROR")


# ─── Google Search Console ────────────────────────────────────────────────────

@app.get("/api/gsc/status")
async def gsc_status():
    from core.gsc import get_gsc
    return get_gsc().get_status()


@app.get("/api/gsc/data")
async def gsc_data(days: int = 28):
    from core.gsc import get_gsc
    gsc = get_gsc()
    if not gsc.is_connected():
        return {"error": "GSC not connected", "setup": gsc.get_status().get("setup_steps", [])}
    try:
        return {
            "summary":     gsc.get_summary(days=days),
            "top_queries": gsc.get_top_queries(days=days),
            "top_pages":   gsc.get_top_pages(days=days),
            "property":    gsc.property_url,
        }
    except Exception as e:
        raise HTTPException(500, f"GSC API error: {e}")


@app.post("/api/gsc/submit-sitemap")
async def gsc_submit_sitemap():
    from core.gsc import get_gsc
    gsc = get_gsc()
    if not gsc.is_connected():
        raise HTTPException(400, "GSC not connected")
    try:
        return gsc.submit_sitemap()
    except Exception as e:
        raise HTTPException(500, f"Sitemap submit error: {e}")


# ─── Telegram Alerts ─────────────────────────────────────────────────────────

@app.post("/api/telegram/alerts/daily")
async def telegram_daily_alert():
    """Send a daily revenue + activity summary to Telegram. Impact's earnings
    read 'not connected' when Impact is not set up or its numbers could not be
    read in full: never a $0.00 that was not measured."""
    from core.telegram import notify
    from core.impact import earned_total

    def _earned(value) -> str:
        if value is None:
            return "not connected"
        return f"{'-' if value < 0 else ''}${abs(value):.2f}"

    # Impact over HTTP, off the event loop
    today_earned = _earned(await asyncio.to_thread(earned_total, 1))
    week_earned = _earned(await asyncio.to_thread(earned_total, 7))

    blog_dir = ROOT / "frontend" / "blog"
    article_count = max(0, len(list(blog_dir.glob("*.html"))) - 1) if blog_dir.exists() else 0

    # /go clicks so far today in New York, counted by the database; — when it cannot say
    try:
        from core.click_tracker import clicks_today as _clicks_today
        clicks_today = await asyncio.to_thread(_clicks_today)
    except Exception:
        clicks_today = None

    msg = (
        f"📊 <b>WheellsVerse Daily Summary</b>\n"
        f"📅 {datetime.now().strftime('%B %d, %Y')}\n\n"
        f"💰 Today's Earnings: <b>{today_earned}</b>\n"
        f"📈 7-Day Total: <b>{week_earned}</b>\n"
        f"🖱 Affiliate Clicks Today: <b>{'—' if clicks_today is None else clicks_today}</b>\n"
        f"📝 Blog Articles Live: <b>{article_count}</b>\n\n"
        f"🌐 <a href='https://wheellsverse-bots.pages.dev'>View Blog</a>"
    )
    ok = notify(msg)
    if ok:
        return {"status": "sent", "message": msg[:100]}
    raise HTTPException(400, "Telegram not configured — add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to .env")


@app.get("/api/telegram/alerts/config")
async def telegram_alerts_config():
    from core.telegram import get_notifier
    status = get_notifier().get_status()
    return {
        **status,
        "scheduled_alerts": [
            {"event": "Daily Summary",     "time": "07:00",         "active": status.get("connected", False)},
            {"event": "Publish Complete",  "time": "after publish", "active": True},
            {"event": "New Blog Article",  "time": "on publish",    "active": True},
        ],
    }


# ─── Blog Email Capture Injection ────────────────────────────────────────────

_CAPTURE_FORM_HTML = """\
<div style="background:linear-gradient(135deg,#0d0f14,#1a1a2e);border:1px solid #00d4ff;border-radius:12px;padding:28px 32px;margin:40px 0;text-align:center">
  <h3 style="color:#00d4ff;margin:0 0 8px;font-size:1.3em">📬 Get Free Weekly Money Tips</h3>
  <p style="color:#ccc;margin:0 0 20px;font-size:14px">Join thousands of readers getting passive income strategies every Monday. Free.</p>
  <form id="wv-capture" onsubmit="wvSubscribe(event)" style="display:flex;gap:10px;max-width:420px;margin:0 auto;flex-wrap:wrap;justify-content:center">
    <input type="email" id="wv-email" placeholder="your@email.com" required
           style="flex:1;min-width:200px;padding:12px 16px;border-radius:8px;border:1px solid #00d4ff;background:#0d0f14;color:#fff;font-size:14px;outline:none">
    <button type="submit" id="wv-btn"
            style="background:#00d4ff;color:#000;padding:12px 22px;border-radius:8px;border:none;font-weight:700;cursor:pointer;font-size:14px">
      Subscribe →
    </button>
  </form>
  <p id="wv-msg" style="color:#00ff88;margin:12px 0 0;display:none;font-weight:600">✅ You are in! Check your inbox.</p>
  <p style="color:#666;font-size:11px;margin:10px 0 0">No spam. Unsubscribe any time.</p>
</div>
<script>
async function wvSubscribe(e){
  e.preventDefault();
  var btn=document.getElementById('wv-btn');
  btn.textContent='...';btn.disabled=true;
  try{
    await fetch('/.netlify/functions/subscribe',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({email:document.getElementById('wv-email').value})
    });
    document.getElementById('wv-capture').style.display='none';
    document.getElementById('wv-msg').style.display='block';
  }catch(err){btn.textContent='Subscribe →';btn.disabled=false;}
}
</script>"""


@app.post("/api/blog/inject-capture-form")
async def inject_capture_form():
    """Inject email capture form into all existing blog articles that don't have it yet."""
    blog_dir = ROOT / "frontend" / "blog"
    if not blog_dir.exists():
        raise HTTPException(404, "Blog directory not found")

    injected = []
    skipped  = []
    errors   = []

    for html_file in blog_dir.glob("*.html"):
        if html_file.name == "index.html":
            continue
        try:
            content = html_file.read_text(encoding="utf-8")
            if "wv-capture" in content or "wvSubscribe" in content:
                skipped.append(html_file.name)
                continue
            # Inject before </footer> or before </body>
            if "<footer" in content:
                content = content.replace("<footer", _CAPTURE_FORM_HTML + "\n<footer", 1)
            elif "</body>" in content:
                content = content.replace("</body>", _CAPTURE_FORM_HTML + "\n</body>", 1)
            else:
                content += "\n" + _CAPTURE_FORM_HTML
            html_file.write_text(content, encoding="utf-8")
            injected.append(html_file.name)
        except Exception as e:
            errors.append(f"{html_file.name}: {e}")

    _add_log(f"Email capture form injected into {len(injected)} articles", "INFO")
    return {"injected": len(injected), "skipped": len(skipped), "errors": errors,
            "files": injected}


# ─── TikTok Blitz ─────────────────────────────────────────────────────────────

_TIKTOK_BLITZ_FILE = Path(__file__).parent.parent / "data" / "tiktok_queue.json"


def _load_tiktok_queue() -> Dict:
    if _TIKTOK_BLITZ_FILE.exists():
        try:
            return json.loads(_TIKTOK_BLITZ_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"queue": [], "generated_at": None, "total_done": 0}


def _save_tiktok_queue(data: Dict):
    _TIKTOK_BLITZ_FILE.parent.mkdir(parents=True, exist_ok=True)
    _TIKTOK_BLITZ_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def _generate_tiktok_script(title: str, category: str, url: str,
                             affiliates: List[str]) -> Dict:
    """GPT generates a 60-second TikTok script for a blog article."""
    aff_line = ""
    if "coinbase" in affiliates:
        aff_line += " Sign up to Coinbase and earn free Bitcoin."
    if "webull" in affiliates:
        aff_line += " Get free stocks on Webull."
    if "amazon" in affiliates:
        aff_line += " Shop the best tools on Amazon."
    prompt = (
        f"Write a punchy 60-second TikTok video script for this blog article.\n"
        f"Title: {title}\nCategory: {category}\nURL: {url}\n"
        f"Affiliate CTAs to weave in:{aff_line if aff_line else ' none'}\n\n"
        "Return exactly this JSON (no other text):\n"
        '{"hook":"<15-second attention-grabbing opening line>","script":"<45-second main content, 3-4 sentences>","caption":"<TikTok caption max 150 chars with emoji>","hashtags":["<tag1>","<tag2>","<tag3>","<tag4>","<tag5>"]}'
    )
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400, temperature=0.8,
        )
        import re as _re
        raw = resp.choices[0].message.content.strip()
        raw = _re.sub(r"^```json?\s*", "", raw).rstrip("`").strip()
        return json.loads(raw)
    except Exception as e:
        _add_log(f"TikTok script gen failed for {title[:40]}: {e}", "ERROR")
        return {
            "hook": f"Did you know {title[:60]}?",
            "script": f"Here's what you need to know about {title}. Visit the link in bio to read more.",
            "caption": f"{title[:100]} #passiveincome #financetips",
            "hashtags": ["#passiveincome", "#financetips", "#crypto", "#investing", "#sidehustle"],
        }


@app.get("/api/tiktok/blitz/queue")
async def tiktok_blitz_queue():
    data = _load_tiktok_queue()
    queue = data.get("queue", [])
    arts = []
    for item in queue:
        arts.append({
            "slug":     item["slug"],
            "title":    item["title"],
            "category": item.get("category", ""),
            "date":     item.get("date", ""),
            "url":      item.get("url", ""),
            "status":   item.get("status", "pending"),
            "hook":     item.get("hook", ""),
            "script":   item.get("script", ""),
            "caption":  item.get("caption", ""),
            "hashtags": item.get("hashtags", []),
            "done_at":  item.get("done_at"),
        })
    pending = len([a for a in arts if a["status"] == "pending"])
    done    = len([a for a in arts if a["status"] == "done"])
    return {
        "articles":    arts,
        "total":       len(arts),
        "pending":     pending,
        "done":        done,
        "generated_at": data.get("generated_at"),
    }


@app.post("/api/tiktok/blitz/generate")
async def tiktok_blitz_generate(background_tasks: BackgroundTasks):
    """Generate TikTok scripts for all 20 blog articles (background task)."""
    existing = {item["slug"] for item in _load_tiktok_queue().get("queue", [])}
    new_articles = [a for a in _BLOG_ARTICLES if a["filename"].replace(".html", "") not in existing]
    if not new_articles:
        return {"status": "already_generated", "message": "All articles already have scripts."}

    def _generate_all():
        data = _load_tiktok_queue()
        for art in new_articles:
            slug = art["filename"].replace(".html", "")
            url  = _NETLIFY_BASE + art["filename"]
            _add_log(f"TikTok script generating: {art['title'][:50]}", "INFO")
            scripts = _generate_tiktok_script(art["title"], art["category"], url, art["affiliates"])
            data["queue"].append({
                "slug":     slug,
                "title":    art["title"],
                "category": art["category"],
                "date":     art["date"],
                "url":      url,
                "status":   "pending",
                "hook":     scripts.get("hook", ""),
                "script":   scripts.get("script", ""),
                "caption":  scripts.get("caption", ""),
                "hashtags": scripts.get("hashtags", []),
                "done_at":  None,
            })
            _save_tiktok_queue(data)
        data["generated_at"] = datetime.now().isoformat()
        _save_tiktok_queue(data)
        _add_log(f"TikTok Blitz: {len(new_articles)} scripts generated", "INFO")

    background_tasks.add_task(_generate_all)
    return {"status": "generating", "count": len(new_articles),
            "message": f"Generating {len(new_articles)} TikTok scripts in background."}


@app.post("/api/tiktok/blitz/done/{slug}")
async def tiktok_blitz_done(slug: str):
    """Mark a script as recorded / done."""
    data = _load_tiktok_queue()
    for item in data["queue"]:
        if item["slug"] == slug:
            item["status"] = "done"
            item["done_at"] = datetime.now().isoformat()
            _save_tiktok_queue(data)
            return {"status": "done", "slug": slug}
    raise HTTPException(404, f"Slug not found: {slug}")


@app.post("/api/tiktok/blitz/reset/{slug}")
async def tiktok_blitz_reset(slug: str):
    """Reset a done script back to pending."""
    data = _load_tiktok_queue()
    for item in data["queue"]:
        if item["slug"] == slug:
            item["status"] = "pending"
            item["done_at"] = None
            _save_tiktok_queue(data)
            return {"status": "reset", "slug": slug}
    raise HTTPException(404, f"Slug not found: {slug}")


# ─── Publish Log ──────────────────────────────────────────────────────────────

@app.get("/api/publish/log")
async def get_publish_log(lines: int = 50):
    """Return the last N lines from the daily publish log as structured entries."""
    log_file = ROOT / "logs" / "daily_publish.log"
    entries = []
    if log_file.exists():
        try:
            raw_lines = log_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in raw_lines[-lines:]:
                # Format: 2026-03-27 08:00:01 [INFO] message
                parts = line.split(" ", 3)
                if len(parts) >= 4:
                    entries.append({
                        "ts":      parts[0] + " " + parts[1],
                        "level":   parts[2].strip("[]"),
                        "message": parts[3],
                    })
                elif line.strip():
                    entries.append({"ts": "", "level": "INFO", "message": line.strip()})
        except Exception as e:
            entries = [{"ts": "", "level": "ERROR", "message": str(e)}]
    # Article count from frontend/blog/
    blog_dir = ROOT / "frontend" / "blog"
    article_count = len(list(blog_dir.glob("*.html"))) - 1 if blog_dir.exists() else 0  # -1 for index.html
    return {
        "entries":       entries[-lines:],
        "log_path":      str(log_file),
        "article_count": max(0, article_count),
        "topic_pool":    len([
            ("specialized/74_passive_income_bot", ""), ("specialized/71_crypto_content_creator", ""),
            ("specialized/72_stock_investing_content_creator", ""), ("specialized/78_side_hustle_affiliate_bot", ""),
            ("specialized/77_ai_tools_affiliate_bot", ""), ("specialized/82_high_ticket_affiliate_bot", ""),
        ]) * 4,  # approx pool size
        "daily_publish_time": os.getenv("DAILY_PUBLISH_TIME", "08:00"),
        "posts_per_run":      int(os.getenv("DAILY_POSTS_COUNT", "5")),
    }


# ─── Newsletter Bot ───────────────────────────────────────────────────────────

_NEWSLETTER_LOG_FILE = Path(__file__).parent.parent / "data" / "newsletter_log.json"


def _load_newsletter_log() -> List[Dict]:
    if _NEWSLETTER_LOG_FILE.exists():
        try:
            return json.loads(_NEWSLETTER_LOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


@app.get("/api/newsletter/history")
async def newsletter_history():
    """Return last 10 newsletter drafts."""
    return {"history": _load_newsletter_log()[-10:]}


@app.post("/api/newsletter/generate")
async def generate_newsletter():
    """GPT writes a weekly digest email and creates a ConvertKit broadcast draft."""
    from core.convertkit import get_convertkit
    from core.impact import get_earnings

    ck = get_convertkit()
    # Revenue snapshot
    try:
        rev = get_earnings(days=7)
        earned_7d = rev.get("total_earned", 0)
    except Exception:
        earned_7d = 0

    # Top 5 latest articles
    top_articles = _BLOG_ARTICLES[-5:]
    art_lines = "\n".join(
        f"- [{a['title']}]({_NETLIFY_BASE + a['filename']}) ({a['category']})"
        for a in top_articles
    )
    today = datetime.now().strftime("%B %d, %Y")
    prompt = (
        f"Write a short, punchy email newsletter for WheellsVerse subscribers.\n"
        f"Brand: WheellsVerse | Author: J.K. Blaze | Date: {today}\n"
        f"Weekly affiliate revenue: ${earned_7d:.2f}\n"
        f"Featured articles this week:\n{art_lines}\n\n"
        "Write an HTML email body (no <html>/<head> tags — just <body> content) with:\n"
        "1. A catchy subject line (first line, prefixed 'SUBJECT: ')\n"
        "2. 2-3 short paragraphs with financial/crypto/passive income insights\n"
        "3. 3 featured article links with 1-line descriptions\n"
        "4. A CTA to join Robinhood or Coinbase\n"
        "5. Branded footer\n"
        "Keep it under 400 words. Use inline CSS. Make it look premium."
    )
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1200, temperature=0.7,
        )
        raw = resp.choices[0].message.content.strip()
    except Exception as e:
        raise HTTPException(500, f"GPT error: {e}")

    # Extract subject from first line
    subject = f"WheellsVerse Weekly — {today}"
    lines = raw.split("\n")
    if lines[0].upper().startswith("SUBJECT:"):
        subject = lines[0].split(":", 1)[1].strip()
        raw = "\n".join(lines[1:]).strip()

    # Create ConvertKit draft
    ck_result = {}
    ck_id = None
    if ck.is_connected():
        try:
            ck_result = ck.create_broadcast(subject=subject, content=raw)
            ck_id = ck_result.get("broadcast", {}).get("id")
        except Exception as e:
            ck_result = {"error": str(e)}

    # Log it
    log = _load_newsletter_log()
    log.append({
        "date":       today,
        "subject":    subject,
        "ck_id":      ck_id,
        "ck_status":  "draft" if ck_id else ck_result.get("status", "not_created"),
        "preview":    raw[:300],
        "html":       raw,
        "earned_7d":  earned_7d,
    })
    _NEWSLETTER_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    _NEWSLETTER_LOG_FILE.write_text(json.dumps(log[-50:], indent=2, ensure_ascii=False))
    _add_log(f"Newsletter generated: {subject}", "INFO")
    return {
        "subject":    subject,
        "html":       raw,
        "ck_id":      ck_id,
        "ck_status":  ck_result.get("status", ""),
        "ck_message": ck_result.get("message", ""),
        "earned_7d":  earned_7d,
    }


# ─── Revenue Tracker V2 ───────────────────────────────────────────────────────

@app.get("/api/revenue/v2")
def revenue_v2():
    """Enhanced revenue endpoint: Impact + click tracker + sparklines + goal tracking.
    tracker_clicks (every /go click) and tracker_today (today's, by New York day)
    are counted by the database; null when it cannot say, never 0."""
    from core.impact import get_earnings
    from core import click_tracker

    # Impact data
    try:
        earn30 = get_earnings(days=30)
        earn7  = get_earnings(days=7)
        earn1  = get_earnings(days=1)
    except Exception as e:
        earn30 = earn7 = earn1 = {"error": str(e), "total_earned": 0, "by_program": {}, "by_day": {}}

    # Build 14-day daily chart
    from datetime import timedelta
    today = datetime.now()
    daily_chart = []
    by_day = earn30.get("by_day", {})
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        daily_chart.append({"date": d, "earned": round(by_day.get(d, 0.0), 2)})

    # Goal tracking ($500/month target)
    earned_7d     = earn7.get("total_earned", 0)
    earned_today  = earn1.get("total_earned", 0)
    projection_30 = round(earned_7d / 7 * 30, 2) if earned_7d > 0 else 0
    goal          = float(os.getenv("REVENUE_GOAL", "500"))
    goal_pct      = min(100, round(projection_30 / goal * 100, 1)) if goal > 0 else 0

    # Click tracker — /go clicks, counted in SQL (never len() of a capped read)
    tracker_total = click_tracker.total_clicks()
    tracker_today = click_tracker.clicks_today()

    # Per-program cards with program metadata
    PROGRAM_META = {
        "coinbase":  {"icon": "₿",  "color": "#00d4ff", "target": 200},
        "webull": {"icon": "📈", "color": "#00ff88", "target": 150},
        "amazon":    {"icon": "📚", "color": "#ffd700", "target": 150},
    }
    by_program = earn30.get("by_program", {})
    programs = []
    for name, meta in PROGRAM_META.items():
        earned = 0.0
        for prog_name, amount in by_program.items():
            if name.lower() in prog_name.lower():
                earned += amount
        pct = min(100, round(earned / meta["target"] * 100, 1)) if meta["target"] > 0 else 0
        programs.append({
            "name":    name.title(),
            "icon":    meta["icon"],
            "color":   meta["color"],
            "earned":  round(earned, 2),
            "target":  meta["target"],
            "pct":     pct,
        })

    return {
        "today":           round(earned_today, 2),
        "this_week":       round(earned_7d, 2),
        "this_month":      round(earn30.get("total_earned", 0), 2),
        "projection_30d":  projection_30,
        "goal":            goal,
        "goal_pct":        goal_pct,
        "daily_chart":     daily_chart,
        "programs":        programs,
        "tracker_clicks":  tracker_total,
        "tracker_today":   tracker_today,
        "pending":         earn30.get("pending", 0),
        "locked":          earn30.get("locked", 0),
        "top_programs":    by_program,
        "fetched_at":      datetime.now().isoformat(),
    }


# ─── Content Performance ──────────────────────────────────────────────────────

@app.post("/api/performance/refresh")
async def refresh_performance(background_tasks: BackgroundTasks):
    """Pull Twitter engagement metrics + click data → update intelligence.json."""
    def _run():
        from core.performance import refresh_performance as _refresh
        result = _refresh()
        _add_log(
            f"Performance refreshed — {result['tweets_tracked']} tweets, "
            f"{result['topics_scored']} topics scored",
            "INFO",
        )
    background_tasks.add_task(_run)
    return {"status": "refreshing"}


@app.get("/api/performance")
async def get_performance():
    """Latest performance data — top topics, tweet metrics, affiliate clicks."""
    from core.performance import _load_json, PERF_FILE, INTELLIGENCE_FILE
    perf  = _load_json(PERF_FILE, {})
    intel = _load_json(INTELLIGENCE_FILE, {})
    return {
        "top_topics":      intel.get("top_topics", []),
        "topic_scores":    dict(list(sorted(
            intel.get("topic_scores", {}).items(),
            key=lambda x: x[1], reverse=True
        ))[:20]),
        "tweets_tracked":  len(perf.get("tweets", {})),
        "affiliate_clicks": intel.get("affiliate_clicks", {}),
        "updated_at":      intel.get("performance_updated", "never"),
    }


# ─── Ads Board ────────────────────────────────────────────────────────────────

_ADS_FILE = ROOT / "data" / "ads_queue.json"

def _load_ads() -> dict:
    if _ADS_FILE.exists():
        try:
            return json.loads(_ADS_FILE.read_text())
        except Exception:
            pass
    return {"queue": [], "updated_at": None}

def _save_ads(data: dict):
    _ADS_FILE.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = datetime.now().isoformat()
    _ADS_FILE.write_text(json.dumps(data, indent=2))

def _generate_ad_copy(product: str, ad_type: str, cta_url: str, tone: str, platform: str) -> str:
    """Use OpenAI to generate platform-tailored ad copy."""
    import openai
    openai.api_key = os.getenv("OPENAI_API_KEY", "")
    model = os.getenv("OPENAI_MODEL_FAST", "gpt-4o-mini")

    platform_guides = {
        "twitter":    "Max 280 chars. Hook first. Add 2-3 hashtags. Include CTA link.",
        "reddit":     "No hard selling. Write as a helpful community post. 2-3 sentences + link. Use subreddit-style casual tone.",
        "tiktok":     "Hook in first 3 words. Viral energy. 3-5 punchy lines + hashtags. Emoji-friendly.",
        "facebook":   "Conversational. 2-4 sentences with a value proposition. End with a question or CTA.",
        "instagram":  "Visual storytelling tone. 3-4 lines + 5-10 hashtags. Use emojis naturally.",
        "linkedin":   "Professional. Insight-driven. 3-5 lines with stats or a bold claim. CTA at end.",
        "forum":      "Helpful and non-promotional. Provide value first, mention product naturally. 3-4 sentences.",
        "blog":       "SEO-friendly paragraph. 50-80 words. Include the CTA as an inline hyperlink anchor text.",
        "email":      "Subject line + 3-4 sentence body. Personalized opener. Clear CTA button text at the end.",
        "telegram":   "Short and punchy. 2-3 lines. Bold key phrase. Link at end.",
    }

    guide = platform_guides.get(platform, "Write a concise, compelling ad. Include CTA link.")
    prompt = (
        f"Write a {tone} ad for: {product}\n"
        f"Ad type: {ad_type}\n"
        f"CTA URL: {cta_url}\n"
        f"Platform: {platform.upper()} — {guide}\n"
        f"Brand: WheellsVerse (AI tools, crypto, passive income niche)\n"
        f"Return ONLY the ad copy, no labels or explanation."
    )

    resp = openai.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=300,
        temperature=0.85,
    )
    return resp.choices[0].message.content.strip()


class AdsGenerateRequest(BaseModel):
    product: str
    ad_type: str = "affiliate"          # affiliate | product | content
    cta_url: str = ""
    tone: str = "bold"                  # bold | professional | casual | urgent
    platforms: List[str] = ["twitter", "reddit", "tiktok", "facebook", "instagram", "linkedin", "forum", "blog", "email", "telegram"]


class AdsDeployRequest(BaseModel):
    slug: str


@app.get("/api/ads/queue")
async def get_ads_queue():
    return _load_ads()


@app.post("/api/ads/generate")
async def ads_generate(req: AdsGenerateRequest, background_tasks: BackgroundTasks):
    """Generate platform-specific ad copies in background."""
    import uuid
    batch_id = uuid.uuid4().hex[:8]

    def _run():
        d = _load_ads()
        for platform in req.platforms:
            slug = f"{batch_id}-{platform}"
            try:
                copy = _generate_ad_copy(req.product, req.ad_type, req.cta_url, req.tone, platform)
                d["queue"].append({
                    "slug":        slug,
                    "batch_id":    batch_id,
                    "product":     req.product,
                    "ad_type":     req.ad_type,
                    "platform":    platform,
                    "cta_url":     req.cta_url,
                    "tone":        req.tone,
                    "copy":        copy,
                    "status":      "ready",
                    "deployed_at": None,
                    "result":      None,
                    "created_at":  datetime.now().isoformat(),
                })
                _save_ads(d)
                _add_log(f"Ad generated [{platform}]: {req.product[:40]}", "INFO")
            except Exception as e:
                _add_log(f"Ad gen failed [{platform}]: {e}", "ERROR")

    background_tasks.add_task(_run)
    return {
        "status":    "generating",
        "batch_id":  batch_id,
        "platforms": req.platforms,
        "message":   f"Generating {len(req.platforms)} ads in background. Check /api/ads/queue.",
    }


@app.post("/api/ads/deploy")
async def ads_deploy(req: AdsDeployRequest, background_tasks: BackgroundTasks):
    """Deploy a single ad by slug to its target platform."""
    d = _load_ads()
    item = next((x for x in d["queue"] if x["slug"] == req.slug), None)
    if not item:
        raise HTTPException(404, "Ad not found")
    if item["status"] == "deployed":
        return {"status": "already_deployed"}

    def _deploy(item, d):
        platform = item["platform"]
        copy     = item["copy"]
        result   = {"status": "unsupported"}
        try:
            if platform == "twitter":
                from core.twitter import get_twitter
                tw = get_twitter()
                if tw.is_connected():
                    r = tw.post_tweet(copy[:280])
                    result = {"status": "posted", "url": r.get("url", "")}
                else:
                    result = {"status": "not_connected"}

            elif platform == "reddit":
                from core.reddit import get_reddit
                rd = get_reddit()
                subreddit = "passive_income"
                if rd.is_connected():
                    r = rd.submit_text(subreddit, item["product"], copy)
                    result = {"status": "posted", "url": r.get("url", "")}
                else:
                    result = {"status": "not_connected"}

            elif platform == "telegram":
                from core.telegram import get_notifier
                tg = get_notifier()
                if tg.is_connected():
                    tg.send_message(copy)
                    result = {"status": "sent"}
                else:
                    result = {"status": "not_connected"}

            elif platform == "blog":
                from core.publish_pipeline import get_publisher
                pp = get_publisher()
                r = pp.publish(item["product"] + " — Sponsored", copy, platforms=["blog"])
                result = {"status": "published", "results": r}

            elif platform == "email":
                from core.convertkit import get_convertkit
                ck = get_convertkit()
                if ck.is_connected():
                    r = ck.create_broadcast(
                        subject=f"[Ad] {item['product']}",
                        content=copy,
                        description=f"Ad campaign — {item['product']}",
                    )
                    result = {"status": "draft_created", "id": r.get("broadcast", {}).get("id")}
                else:
                    result = {"status": "not_connected"}

            else:
                # Facebook, Instagram, LinkedIn, Forum, TikTok — copy ready, paste manually
                result = {"status": "ready_to_post", "note": "Copy ready — paste manually or connect API"}

        except Exception as e:
            result = {"status": "error", "error": str(e)}
            _add_log(f"Ad deploy failed [{platform}]: {e}", "ERROR")

        # Update queue
        d2 = _load_ads()
        for x in d2["queue"]:
            if x["slug"] == item["slug"]:
                x["status"] = "deployed" if result.get("status") in ("posted", "sent", "published", "draft_created", "ready_to_post") else "failed"
                x["deployed_at"] = datetime.now().isoformat()
                x["result"] = result
                break
        _save_ads(d2)
        _add_log(f"Ad deployed [{platform}]: {result['status']}", "INFO")

    background_tasks.add_task(_deploy, item, d)
    return {"status": "deploying", "slug": req.slug, "platform": item["platform"]}


@app.post("/api/ads/deploy-all")
async def ads_deploy_all(background_tasks: BackgroundTasks):
    """Deploy all ready ads in the queue."""
    d = _load_ads()
    ready = [x for x in d["queue"] if x["status"] == "ready"]
    if not ready:
        return {"status": "nothing_to_deploy", "message": "No ready ads in queue."}

    def _run_all():
        for item in ready:
            # inline deploy logic per item
            platform = item["platform"]
            copy     = item["copy"]
            result   = {"status": "unsupported"}
            try:
                if platform == "twitter":
                    from core.twitter import get_twitter
                    tw = get_twitter()
                    if tw.is_connected():
                        r = tw.post_tweet(copy[:280])
                        result = {"status": "posted", "url": r.get("url", "")}
                    else:
                        result = {"status": "not_connected"}
                elif platform == "reddit":
                    from core.reddit import get_reddit
                    rd = get_reddit()
                    if rd.is_connected():
                        r = rd.submit_text("passive_income", item["product"], copy)
                        result = {"status": "posted", "url": r.get("url", "")}
                    else:
                        result = {"status": "not_connected"}
                elif platform == "telegram":
                    from core.telegram import get_notifier
                    tg = get_notifier()
                    if tg.is_connected():
                        tg.send_message(copy)
                        result = {"status": "sent"}
                    else:
                        result = {"status": "not_connected"}
                elif platform == "blog":
                    from core.publish_pipeline import get_publisher
                    pp = get_publisher()
                    r = pp.publish(item["product"] + " — Ad", copy, platforms=["blog"])
                    result = {"status": "published"}
                elif platform == "email":
                    from core.convertkit import get_convertkit
                    ck = get_convertkit()
                    if ck.is_connected():
                        r = ck.create_broadcast(subject=f"[Ad] {item['product']}", content=copy)
                        result = {"status": "draft_created"}
                    else:
                        result = {"status": "not_connected"}
                else:
                    result = {"status": "ready_to_post"}
            except Exception as e:
                result = {"status": "error", "error": str(e)}

            d2 = _load_ads()
            for x in d2["queue"]:
                if x["slug"] == item["slug"]:
                    x["status"] = "deployed" if result.get("status") in ("posted", "sent", "published", "draft_created", "ready_to_post") else "failed"
                    x["deployed_at"] = datetime.now().isoformat()
                    x["result"] = result
                    break
            _save_ads(d2)
            _add_log(f"Batch ad deployed [{platform}]: {result['status']}", "INFO")

    background_tasks.add_task(_run_all)
    return {"status": "deploying_all", "count": len(ready)}


@app.delete("/api/ads/queue")
async def ads_clear_queue():
    _save_ads({"queue": []})
    return {"status": "cleared"}


# ─── Publisher Engine ─────────────────────────────────────────────────────────

class PublisherEngineRunRequest(BaseModel):
    manuscript: str
    title: str
    genre: str = "mystery"
    author: str = "J.K. Blaze"
    skip_agents: list = []


@app.get("/api/publisher-engine/status")
async def publisher_engine_status():
    """Return current publisher engine status."""
    from bots.books.publisher_engine.pipeline import PublisherEnginePipeline
    return PublisherEnginePipeline()._load_status()


@app.get("/api/publisher-engine/results")
async def publisher_engine_results(limit: int = 20):
    """Return recent publisher engine run results."""
    from bots.books.publisher_engine.pipeline import PublisherEnginePipeline
    results = PublisherEnginePipeline()._load_results()
    return {"results": results[:limit]}


@app.post("/api/publisher-engine/run")
async def publisher_engine_run(req: PublisherEngineRunRequest):
    """Run a manuscript through the full 7-agent publisher engine."""
    from bots.books.publisher_engine.pipeline import PublisherEnginePipeline
    result = await asyncio.to_thread(
        PublisherEnginePipeline().process,
        manuscript=req.manuscript,
        title=req.title,
        genre=req.genre,
        author=req.author,
        skip_agents=req.skip_agents,
    )
    return result


# ─── Literary QC ──────────────────────────────────────────────────────────────

class LiteraryQCRequest(BaseModel):
    manuscript: str
    title: str
    genre: str = "mystery"
    vol1_bible: dict = None
    manuscript_path: str = ""


@app.get("/api/literary-qc/results")
async def literary_qc_results(limit: int = 50):
    """Return recent literary QC results."""
    from core.literary_qc import LiteraryQCAgent
    results = LiteraryQCAgent()._load_results()
    return {"results": results[:limit]}


@app.get("/api/literary-qc/rewrite-queue")
async def literary_qc_rewrite_queue():
    """Return manuscripts queued for rewrite."""
    from core.literary_qc import QC_RESULTS_FILE
    import json
    if QC_RESULTS_FILE.exists():
        all_results = json.loads(QC_RESULTS_FILE.read_text())
        queue = [r for r in all_results if r.get("rewrite_needed")]
    else:
        queue = []
    return {"queue": queue}


@app.post("/api/literary-qc/review")
async def literary_qc_review(req: LiteraryQCRequest):
    """Run a manuscript through literary QC review passes."""
    from core.literary_qc import LiteraryQCAgent
    result = await asyncio.to_thread(
        LiteraryQCAgent().review_manuscript,
        manuscript=req.manuscript,
        title=req.title,
        vol1_bible=req.vol1_bible,
        genre=req.genre,
    )
    return result


@app.post("/api/literary-qc/full-analysis")
async def literary_qc_full_analysis(req: LiteraryQCRequest):
    """Run a full literary analysis including chapter count and structure."""
    from core.literary_qc import LiteraryQCAgent
    result = await asyncio.to_thread(
        LiteraryQCAgent().full_book_analysis,
        manuscript=req.manuscript,
        title=req.title,
        genre=req.genre,
        vol1_bible=req.vol1_bible,
        manuscript_path=req.manuscript_path,
    )
    return result


# ─── Volume Completion ────────────────────────────────────────────────────────

@app.get("/api/volumes/status")
async def volumes_status():
    """Return volume scan/completion status summary."""
    from bots.books.volume_completion_bot import SCAN_FILE
    import json
    if SCAN_FILE.exists():
        data = json.loads(SCAN_FILE.read_text())
    else:
        data = {}
    return {"status": "ok", "scan": data}


@app.get("/api/volumes/scan")
async def volumes_scan():
    """Scan all manuscript outputs and identify incomplete volumes."""
    from bots.books.volume_completion_bot import VolumeCompletionBot
    result = await asyncio.to_thread(VolumeCompletionBot().scan_all_manuscripts)
    return result


@app.post("/api/volumes/complete")
async def volumes_complete(request: Request):
    """Complete a specific incomplete volume."""
    body = await request.json()
    file_path = body.get("file")
    if not file_path:
        raise HTTPException(status_code=422, detail="'file' field is required")
    from bots.books.volume_completion_bot import VolumeCompletionBot
    result = await asyncio.to_thread(
        VolumeCompletionBot().complete_volume, file_path
    )
    return result


# ─── Continuity Engine ────────────────────────────────────────────────────────

class ContinuityExtractRequest(BaseModel):
    manuscript_path: str


class ContinuityCheckRequest(BaseModel):
    vol1_path: str
    vol2_path: str


@app.post("/api/continuity/extract-bible")
async def continuity_extract_bible(req: ContinuityExtractRequest):
    """Extract a story bible from a manuscript file."""
    from core.continuity_engine import ContinuityEngine
    result = await asyncio.to_thread(
        ContinuityEngine().extract_from_file, req.manuscript_path
    )
    return result


@app.post("/api/continuity/check")
async def continuity_check(req: ContinuityCheckRequest):
    """Compare two volumes for continuity issues."""
    from core.continuity_engine import ContinuityEngine
    result = await asyncio.to_thread(
        ContinuityEngine().compare_volumes,
        req.vol1_path,
        req.vol2_path,
    )
    return result


# ─── Amazon KDP ───────────────────────────────────────────────────────────────

KDP_GENRES_LIST = ["childrens","mystery","adventure","historical","self_help",
                   "romance","sci_fi","fantasy","horror","true_crime"]
KDP_LOG_PATH    = ROOT / "outputs" / "books" / "daily_publish.log"
KDP_BOOKS_ROOT  = ROOT / "outputs" / "books"

class KDPRunRequest(BaseModel):
    mode:  str = "today"   # "today" | "genre" | "publish_only"
    genre: Optional[str] = None
    file:  Optional[str] = None

def _kdp_load_results() -> Dict[str, Any]:
    """Load latest KDP result per genre from kdp_result_*.json files."""
    import glob as _glob
    results = {}
    for f in sorted(_glob.glob(str(KDP_BOOKS_ROOT / "kdp_result_*.json")), reverse=True):
        try:
            d = json.loads(Path(f).read_text(errors="replace"))
            g = d.get("genre", "")
            if g and g not in results:
                results[g] = d
        except Exception:
            continue
    return results

@app.get("/api/kdp/stats")
async def kdp_stats():
    """Return KDP stats: all-time published, pending, errors, per-genre status."""
    import glob as _glob

    # Count written books per genre
    total_written = 0
    genre_book_counts: Dict[str, int] = {}
    for g in KDP_GENRES_LIST:
        gdir = KDP_BOOKS_ROOT / g
        cnt = len(list(gdir.glob("book_*.md"))) if gdir.exists() else 0
        genre_book_counts[g] = cnt
        total_written += cnt

    # Build latest-per-genre result map (ALL TIME, not just today)
    all_results: Dict[str, dict] = {}
    for f in sorted(_glob.glob(str(KDP_BOOKS_ROOT / "kdp_result_*.json"))):
        try:
            d = json.loads(Path(f).read_text(errors="replace"))
            g = d.get("genre", "")
            if not g:
                continue
            prev = all_results.get(g)
            if prev is None or Path(f).stat().st_mtime > Path(prev.get("_file","")).stat().st_mtime if prev and prev.get("_file") else True:
                d["_file"] = f
                all_results[g] = d
        except Exception:
            continue

    # Compute per-genre status
    genre_status: Dict[str, str] = {}
    genre_titles: Dict[str, str] = {}
    genre_errors: Dict[str, str] = {}
    for g, d in all_results.items():
        err = d.get("error", "")
        raw_status = d.get("status", "error")
        if raw_status == "error" and "account_limit" in err:
            genre_status[g] = "pending_approval"
        else:
            genre_status[g] = raw_status
        genre_titles[g] = d.get("title", "")
        genre_errors[g] = err

    # All-time totals
    total_published     = sum(1 for s in genre_status.values() if s in ("published", "review_required"))
    total_pending       = sum(1 for s in genre_status.values() if s == "pending_approval")
    total_errors        = sum(1 for s in genre_status.values() if s == "error")
    genres_not_run      = len([g for g in KDP_GENRES_LIST if g not in genre_status])

    # Today's run
    import time as _t
    cutoff = _t.time() - 86400
    published_today = 0
    for f in _glob.glob(str(KDP_BOOKS_ROOT / "kdp_result_*.json")):
        try:
            if Path(f).stat().st_mtime < cutoff:
                continue
            d = json.loads(Path(f).read_text(errors="replace"))
            if d.get("status") in ("published", "review_required"):
                published_today += 1
        except Exception:
            continue

    # Live ASINs
    kdp_results = _kdp_load_results()
    live_asins = sum(1 for d in kdp_results.values() if d.get("asin"))

    # Running check
    running = False
    if KDP_LOG_PATH.exists():
        tail = KDP_LOG_PATH.read_text(errors="replace")[-3000:]
        running = ("STEP 1" in tail or "STEP 2" in tail or "STEP 3" in tail) and "DAILY PUBLISH COMPLETE" not in tail

    limit_note = ""
    if total_pending > 0:
        limit_note = f"⚠️ {total_pending} genre(s) hit Amazon's new-title limit. Books are queued — Amazon typically approves within 24–72 hrs."

    return {
        "published_today":   published_today,
        "total_published":   total_published,
        "total_pending":     total_pending,
        "total_errors":      total_errors,
        "genres_not_run":    genres_not_run,
        "total_books":       total_written,
        "account_limit":     total_pending,
        "errors_today":      total_errors,
        "status":            "running" if running else ("done" if total_published > 0 else "idle"),
        "live_asins":        live_asins,
        "genre_status":      genre_status,
        "genre_titles":      genre_titles,
        "genre_errors":      genre_errors,
        "limit_note":        limit_note,
    }

@app.get("/api/kdp/log")
async def kdp_log(lines: int = 80):
    """Return tail of the daily_publish.log."""
    if not KDP_LOG_PATH.exists():
        return {"lines": ["No publish log yet — run a KDP publish session to see output here."]}
    text = KDP_LOG_PATH.read_text(errors="replace")
    all_lines = [l for l in text.splitlines() if l.strip()]
    return {"lines": all_lines[-lines:]}

@app.get("/api/kdp/books")
async def kdp_books(genre: str = ""):
    """Return list of written books with real KDP publish status."""
    import datetime as _dt
    kdp_results = _kdp_load_results()
    books = []
    genres = [genre] if genre and genre in KDP_GENRES_LIST else KDP_GENRES_LIST
    for g in genres:
        gdir = KDP_BOOKS_ROOT / g
        if not gdir.exists():
            continue
        # Get latest KDP result for this genre
        gr = kdp_results.get(g, {})
        gr_status = gr.get("status", "")
        gr_title  = gr.get("title", "")
        gr_asin   = gr.get("asin", "")
        for f in sorted(gdir.glob("book_*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:2]:
            mtime = _dt.datetime.fromtimestamp(f.stat().st_mtime)
            raw_title = f.stem.replace("book_","").replace("_"," ").title()
            # Match this file to the KDP result by title similarity
            file_matches_result = gr_title and (raw_title[:20].lower() in gr_title.lower() or gr_title[:20].lower() in raw_title.lower())
            if file_matches_result and gr_status:
                status = gr_status
                asin   = gr_asin
            elif gr_status and f == sorted(gdir.glob("book_*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[0]:
                # Latest file for this genre — use the genre result
                status = gr_status
                asin   = gr_asin
            else:
                status = "written"
                asin   = ""
            words = len(f.read_text(errors="replace").split())
            books.append({
                "title":  raw_title,
                "genre":  g,
                "file":   str(f.relative_to(ROOT)),
                "status": status,
                "asin":   asin,
                "words":  words,
                "price":  "2.99",
                "date":   mtime.strftime("%Y-%m-%d %H:%M"),
            })
    return {"books": books}

@app.post("/api/kdp/cover/{genre}")
async def kdp_generate_cover(genre: str, req: dict = {}):
    """
    Generate a DALL-E 3 cover for the latest written book in this genre.
    Also creates a Canva poster design for manual editing.
    Returns cover image path + Canva edit URL.
    """
    gdir = KDP_BOOKS_ROOT / genre
    if not gdir.exists():
        return {"error": f"No books found for genre: {genre}"}
    manuscripts = sorted(gdir.glob("book_*.md"), key=lambda x: x.stat().st_mtime, reverse=True)
    if not manuscripts:
        return {"error": f"No manuscripts found for genre: {genre}"}
    latest = manuscripts[0]
    raw_title = req.get("title") or (latest.stem.replace("book_","").replace("_"," ").title())
    cover_path = None
    canva_url  = None
    try:
        from core.kdp_uploader import generate_cover as _gen_cover
        cover_path = _gen_cover(raw_title, genre)
        _add_log(f"KDP cover generated: {genre}/{raw_title}", "INFO")
    except Exception as e:
        return {"error": f"Cover generation failed: {e}"}

    # Also create Canva design for custom editing
    try:
        tok = _canva_access_token()
        if tok:
            import requests as _rc
            dims = _CANVA_PLATFORM_MAP.get("poster", (794, 1123, "Poster (A4)"))
            body = {"design_type": {"type": "custom", "width": dims[0], "height": dims[1]},
                    "title": f"{raw_title} — Book Cover"}
            cr = _rc.post(f"{_CANVA_BASE}/rest/v1/designs", headers=_canva_headers(),
                          json=body, timeout=15)
            if cr.status_code in (200, 201):
                canva_url = cr.json().get("design", {}).get("urls", {}).get("edit_url", "")
    except Exception:
        pass

    return {
        "genre":      genre,
        "title":      raw_title,
        "cover_path": str(cover_path),
        "canva_url":  canva_url,
    }


@app.post("/api/kdp/package/{genre}")
async def kdp_package_book(genre: str, req: dict = {}):
    """
    Package the latest written book for KDP: generate HTML with cover page.
    Returns path to the packaged HTML file.
    """
    gdir = KDP_BOOKS_ROOT / genre
    if not gdir.exists():
        return {"error": f"No books found for genre: {genre}"}
    manuscripts = sorted(gdir.glob("book_*.md"), key=lambda x: x.stat().st_mtime, reverse=True)
    if not manuscripts:
        return {"error": f"No manuscripts found for genre: {genre}"}
    latest    = manuscripts[0]
    manuscript = latest.read_text(encoding="utf-8", errors="replace")
    raw_title  = req.get("title") or (latest.stem.replace("book_","").replace("_"," ").title())
    ts         = datetime.now().strftime("%Y%m%d_%H%M%S")

    # Look for existing cover
    covers_dir = ROOT / "outputs" / "books" / "covers" / "generated"
    cover_path = None
    if covers_dir.exists():
        matching = sorted(covers_dir.glob(f"cover_{genre}_*.png"), key=lambda x: x.stat().st_mtime, reverse=True)
        if matching:
            cover_path = matching[0]

    # Re-use the packaging logic from base_book_bot
    import re as _re
    lines = manuscript.split("\n")
    body  = []
    for line in lines:
        if line.startswith("# "):    body.append(f'<h1 class="title">{line[2:]}</h1>')
        elif line.startswith("## "): body.append(f'<h2 class="chapter">{line[3:]}</h2>')
        elif line.startswith("### "):body.append(f'<h3>{line[4:]}</h3>')
        elif line.startswith("**") and line.endswith("**"):
            body.append(f'<p class="center"><strong>{line[2:-2]}</strong></p>')
        elif line.startswith("*") and line.endswith("*") and not line.startswith("**"):
            body.append(f'<p class="center"><em>{line[1:-1]}</em></p>')
        elif line.strip() == "---": body.append('<hr>')
        elif line.strip() == "":    body.append('<p>&nbsp;</p>')
        else:
            line = _re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', line)
            line = _re.sub(r'\*(.+?)\*',     r'<em>\1</em>', line)
            body.append(f'<p>{line}</p>')

    cover_html = ""
    if cover_path and cover_path.exists():
        import base64
        cover_html = f'<div class="cover-page"><img src="data:image/png;base64,{base64.b64encode(cover_path.read_bytes()).decode()}" alt="Book Cover"></div>'

    html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"><title>{raw_title}</title>
<style>body{{font-family:Georgia,serif;max-width:680px;margin:0 auto;padding:40px 30px;line-height:1.8;color:#1a1a1a;font-size:16px}}
h1.title{{text-align:center;font-size:2.2em;margin:60px 0 10px}}
h2.chapter{{font-size:1.4em;margin:60px 0 20px;border-bottom:1px solid #ddd;padding-bottom:8px;page-break-before:always}}
p{{margin:0 0 1em;text-indent:1.5em}}p.center{{text-align:center;text-indent:0}}
hr{{border:none;border-top:1px solid #ccc;margin:40px auto;width:40%}}
.cover-page{{text-align:center;page-break-after:always;margin-bottom:60px}}
.cover-page img{{max-width:100%;max-height:90vh;box-shadow:0 4px 24px rgba(0,0,0,.2)}}
@media print{{h2.chapter{{page-break-before:always}}}}</style></head>
<body>{cover_html}{''.join(body)}</body></html>"""

    out_dir = ROOT / "outputs" / "books" / "packaged"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = raw_title.lower().replace(" ", "_")[:40]
    html_path = out_dir / f"{safe}_{ts}.html"
    html_path.write_text(html, encoding="utf-8")
    _add_log(f"KDP package created: {genre}/{raw_title}", "INFO")
    return {
        "genre":      genre,
        "title":      raw_title,
        "html_path":  str(html_path.relative_to(ROOT)),
        "word_count": len(manuscript.split()),
        "has_cover":  cover_path is not None,
    }


@app.post("/api/kdp/run")
async def kdp_run(req: KDPRunRequest, background_tasks: BackgroundTasks):
    """Launch the KDP daily publish pipeline as a background subprocess."""
    import subprocess
    script = ROOT / "bots" / "books" / "daily_publish.py"
    venv_py = ROOT / "venv" / "bin" / "python3"
    python  = str(venv_py) if venv_py.exists() else "python3"

    cmd = [python, str(script)]
    if req.mode == "genre" and req.genre:
        cmd += ["--genres", req.genre]
    elif req.mode == "publish_only" and req.genre:
        cmd += ["--genres", req.genre, "--skip-write", "--skip-packages"]

    def _launch():
        try:
            with open(str(KDP_LOG_PATH), "a") as lf:
                subprocess.Popen(cmd, stdout=lf, stderr=lf, cwd=str(ROOT))
            _add_log(f"KDP publish started: mode={req.mode} genre={req.genre}", "INFO")
        except Exception as e:
            _add_log(f"KDP launch failed: {e}", "ERROR")

    background_tasks.add_task(_launch)
    return {"status": "launched", "mode": req.mode, "genre": req.genre}


# ─── Character Registry Endpoints ────────────────────────────────────────────

_character_registry_singleton = None

def _get_character_registry():
    global _character_registry_singleton
    if _character_registry_singleton is None:
        try:
            from core.character_registry import CharacterRegistry
            _character_registry_singleton = CharacterRegistry()
        except Exception as e:
            logger.error("CharacterRegistry init failed: %s", e)
    return _character_registry_singleton


class CharNameCheckRequest(BaseModel):
    names: list
    series_name: str = ""


class CharAddRequest(BaseModel):
    name: str
    role: str = "supporting"
    book_title: str
    series_name: str = ""
    genre: str = "fiction"


@app.get("/api/character-registry")
async def get_character_registry_api(
    genre: str = None,
    series: str = None,
):
    """Return all registered character entries, optionally filtered by genre/series."""
    cr = _get_character_registry()
    if not cr:
        raise HTTPException(status_code=503, detail="Character registry unavailable")
    entries = cr._load()
    if genre:
        entries = [e for e in entries if e.get("genre", "").lower() == genre.lower()]
    if series:
        entries = [e for e in entries if series.lower() in e.get("series_name", "").lower()]
    return {"entries": entries, "total": len(entries), "total_books": len(entries)}


@app.post("/api/character-registry/check")
async def check_character_names(req: CharNameCheckRequest):
    """Check a list of proposed names for conflicts with existing registry entries."""
    cr = _get_character_registry()
    if not cr:
        raise HTTPException(status_code=503, detail="Character registry unavailable")
    conflicts = cr.check_conflicts(req.names, series_name=req.series_name)
    safe = [n for n in req.names if n not in conflicts]
    return {"conflicts": conflicts, "safe": safe, "total_checked": len(req.names)}


@app.post("/api/character-registry/add")
async def add_character_api(req: CharAddRequest):
    """Manually add a single character name to the registry."""
    cr = _get_character_registry()
    if not cr:
        raise HTTPException(status_code=503, detail="Character registry unavailable")
    if not req.name.strip() or not req.book_title.strip():
        raise HTTPException(status_code=400, detail="name and book_title are required")
    conflicts = cr.check_conflicts([req.name], series_name=req.series_name)
    entry = cr.add_character(
        name=req.name,
        role=req.role,
        book_title=req.book_title,
        series_name=req.series_name,
        genre=req.genre,
    )
    return {
        "ok": True,
        "entry_id": entry.get("id"),
        "conflict_warning": conflicts[0] if conflicts else None,
        "message": f"'{req.name}' added to registry for '{req.book_title}'",
    }


# ─── Book Write-from-Idea Endpoints ──────────────────────────────────────────

class BookWriteRequest(BaseModel):
    title: str
    logline: str
    genre: str = "fantasy"
    num_chapters: int = 20


@app.post("/api/books/write")
async def write_book_from_idea(req: BookWriteRequest):
    """Queue an async best-seller writing job from a user-supplied idea. Returns job_id immediately."""
    from core.job_queue import get_queue as get_job_queue
    from bots.books.write_bestseller import BestsellerWriter

    if not req.title.strip() or not req.logline.strip():
        raise HTTPException(status_code=400, detail="title and logline are required")

    num_chapters = max(10, min(25, req.num_chapters))
    # Capture in local vars for the closure
    _title, _logline, _genre, _nch = req.title, req.logline, req.genre, num_chapters

    def _run_write():
        writer = BestsellerWriter(genre=_genre)
        return writer.write(title=_title, logline=_logline, num_chapters=_nch)

    jq = get_job_queue()
    job_id = await jq.submit(
        name=f"write:{_title[:40]}",
        fn=_run_write,
        meta={"title": _title, "genre": _genre, "logline": _logline, "num_chapters": _nch},
    )
    _add_log(f"Book write queued: '{_title}' ({_genre}, {_nch} ch)", "INFO")
    return {"ok": True, "job_id": job_id, "title": _title, "genre": _genre}


@app.get("/api/books/job/{job_id}")
async def get_book_job(job_id: str):
    """Get status and result of a book-writing job."""
    from core.job_queue import get_queue as get_job_queue
    job = get_job_queue().get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
    return job


# ─── Book Library — Read / Edit ───────────────────────────────────────────────

@app.get("/api/kdp/book-content")
async def kdp_book_content(path: str):
    """Return full markdown content of a book file."""
    try:
        target = (ROOT / path).resolve()
        # Safety: must stay inside project root
        if not str(target).startswith(str(ROOT)):
            raise HTTPException(status_code=403, detail="Access denied")
        if not target.exists() or not target.suffix == ".md":
            raise HTTPException(status_code=404, detail="Book file not found")
        content = target.read_text(encoding="utf-8", errors="replace")
        words   = len(content.split())
        lines   = content.count("\n")
        chapters = content.count("\n## ") + content.count("\n# ")
        return {
            "path":     path,
            "content":  content,
            "words":    words,
            "lines":    lines,
            "chapters": chapters,
            "filename": target.name,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class BookSaveRequest(BaseModel):
    path: str
    content: str


@app.post("/api/kdp/book-save")
async def kdp_book_save(req: BookSaveRequest):
    """Save edited book content back to disk. Creates a backup before writing."""
    import shutil
    try:
        target = (ROOT / req.path).resolve()
        if not str(target).startswith(str(ROOT)):
            raise HTTPException(status_code=403, detail="Access denied")
        if not target.suffix == ".md":
            raise HTTPException(status_code=400, detail="Only .md files allowed")
        # Backup original
        backup = target.with_suffix(f".bak_{int(__import__('time').time())}.md")
        if target.exists():
            shutil.copy2(target, backup)
        target.write_text(req.content, encoding="utf-8")
        words = len(req.content.split())
        _add_log(f"Book saved: {target.name} ({words} words)", "INFO")
        return {"status": "saved", "path": req.path, "words": words, "backup": str(backup.name)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/kdp/all-books")
async def kdp_all_books():
    """Return every .md book file found in outputs/books/**, with metadata."""
    import datetime as _dt
    books_root = ROOT / "outputs" / "books"
    books = []
    if not books_root.exists():
        return {"books": []}
    for f in sorted(books_root.rglob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
            words = len(text.split())
            # Try to extract title from first H1
            import re as _re
            m = _re.search(r"^#+\s+(.+)$", text, _re.MULTILINE)
            title = m.group(1).strip() if m else f.stem.replace("_", " ").title()
            genre = f.parent.name
            mtime = _dt.datetime.fromtimestamp(f.stat().st_mtime)
            chapters = text.count("\n## ")
            books.append({
                "title":    title[:120],
                "genre":    genre,
                "file":     str(f.relative_to(ROOT)),
                "words":    words,
                "chapters": chapters,
                "date":     mtime.strftime("%Y-%m-%d %H:%M"),
                "size_kb":  round(f.stat().st_size / 1024, 1),
            })
        except Exception:
            continue
    return {"books": books, "total": len(books)}


# ─── NarAI — General Overseer AI ─────────────────────────────────────────────

_narai = None

def _get_narai():
    global _narai
    if _narai is None:
        try:
            from bots.narai.narai.bot import get_narai
            _narai = get_narai()
        except Exception as e:
            logger.error(f"NarAI init failed: {e}")
    return _narai


class NarAICommandRequest(BaseModel):
    text: str

class NarAISkillRequest(BaseModel):
    name: str
    description: str

class NarAIRunBotRequest(BaseModel):
    bot: Optional[str] = None
    pipeline: Optional[str] = None

class NarAIVoiceChatRequest(BaseModel):
    text: str

class NarAILearnHumanRequest(BaseModel):
    question: str
    answer: str


# The bounded public status contract. Everything else about NarAI is owner-gated.
#
# This route stays public for ONE named consumer: App B's holding entity_status probes it with a
# plain urllib.request.urlopen and no credentials (backend/app/services/holding/entity_status.py),
# reading the keys below. Gating it would break a cross-app health probe, so it is REDUCED instead.
#
# The full get_status() payload was 2,003 B and carried the operator's internal state — mood, mind,
# a skills list, a bot-health report and `env`, a map of which integrations are configured. None of
# that is secret and none of it belongs on an unauthenticated endpoint: an integration-presence map
# is reconnaissance, and "contains no secret" is not the same as "is safe to publish". The owner
# view keeps everything, at the gated /api/narai/status/full.
_PUBLIC_STATUS_KEYS = ("name", "category", "status", "online", "posts", "videos", "images",
                       "last_run", "run_count")


@app.get("/api/narai/status")
async def narai_status():
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    full = narai.get_status() or {}
    return {k: full[k] for k in _PUBLIC_STATUS_KEYS if k in full}


@app.get("/api/narai/status/full")
async def narai_status_full():
    """The unreduced status. Owner-gated: it is a descendant of an exact, non-descendant public
    rule, so the middleware refuses it to anyone without an owner credential."""
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    return narai.get_status()


@app.get("/api/narai/log")
async def narai_log(limit: int = 50):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    return {"log": narai.get_activity_log(limit=limit)}


@app.get("/api/narai/feed")
async def narai_feed(limit: int = 100):
    """Categorized activity feed — posts, videos, images, actions, current task."""
    narai = _get_narai()
    log = narai.get_activity_log(limit=limit) if narai else []

    posts, videos, images, actions = [], [], [], []
    current = None

    KEYWORDS = {
        "post":   ["📢","posted","publish","tweet","thread","facebook post","instagram post","linkedin","telegram","caption"],
        "video":  ["🎬","video","heygen","short","reel","youtube","tiktok video"],
        "image":  ["🖼","dall-e","image","dalle","photo","thumbnail","visual","generated image"],
    }

    for entry in reversed(log):
        evt = entry.get("event","").lower()
        ts  = entry.get("ts","")
        raw = entry.get("event","")
        data = entry.get("data", {})

        item = {"event": raw, "ts": ts, "data": data}

        if any(k in evt for k in KEYWORDS["video"]):
            if len(videos) < 30: videos.append(item)
        elif any(k in evt for k in KEYWORDS["image"]):
            if len(images) < 30: images.append(item)
        elif any(k in evt for k in KEYWORDS["post"]):
            if len(posts) < 50: posts.append(item)
        else:
            if len(actions) < 50: actions.append(item)

    # Current task = most recent log entry
    if log:
        latest = log[-1]
        current = {"event": latest.get("event",""), "ts": latest.get("ts",""), "mood": latest.get("mood","")}

    return {
        "current": current,
        "posts":   posts,
        "videos":  videos,
        "images":  images,
        "actions": actions,
        "total":   len(log),
    }


@app.get("/api/narai/report")
async def narai_report():
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    return narai.get_report()


@app.get("/api/narai/skills")
async def narai_skills():
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    return narai.get_skills()


@app.post("/api/narai/diagnostic")
async def narai_diagnostic(background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    background_tasks.add_task(narai.execute, action="diagnostic")
    _add_log("NarAI: diagnostic triggered", "INFO")
    return {"status": "diagnostic_started"}


@app.post("/api/narai/analyze")
async def narai_analyze(background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    background_tasks.add_task(narai.execute, action="analyze")
    _add_log("NarAI: deep analysis triggered", "INFO")
    return {"status": "analysis_started"}


@app.post("/api/narai/fix")
async def narai_fix(background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    background_tasks.add_task(narai.execute, action="fix")
    _add_log("NarAI: auto-fix triggered", "INFO")
    return {"status": "fix_started"}


@app.post("/api/narai/command")
async def narai_command(req: NarAICommandRequest, background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    # Run synchronously so we get the response back
    try:
        response = narai.run(action="command", text=req.text)
        return {"response": response, "mood": narai.get_mood()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/create_skill")
async def narai_create_skill(req: NarAISkillRequest, background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    background_tasks.add_task(narai.execute, action="create_skill", name=req.name, description=req.description)
    return {"status": "skill_creation_started", "skill": req.name}


@app.post("/api/narai/run_bot")
async def narai_run_bot(req: NarAIRunBotRequest, background_tasks: BackgroundTasks):
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    if req.bot:
        background_tasks.add_task(narai.execute, action="run_bot", bot=req.bot)
        return {"status": "bot_triggered", "bot": req.bot}
    if req.pipeline:
        background_tasks.add_task(narai.execute, action="run_pipeline", pipeline=req.pipeline)
        return {"status": "pipeline_triggered", "pipeline": req.pipeline}
    raise HTTPException(status_code=400, detail="Provide 'bot' or 'pipeline'")


@app.post("/api/narai/voice_chat")
async def narai_voice_chat(req: NarAIVoiceChatRequest, request: Request):
    """Live voice conversation — synchronous, short spoken reply."""
    logger.info("AUDIT: NarAI voice_chat from IP %s: %s", request.headers.get("x-forwarded-for", "unknown"), req.text[:80])
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    try:
        result = narai.voice_chat(req.text)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class NarAITTSRequest(BaseModel):
    text: str
    voice: str = "nova"
    speed: float = 0.88


@app.post("/api/narai/tts")
async def narai_tts(req: NarAITTSRequest):
    """Convert text to speech via OpenAI TTS-HD."""
    import io
    text = req.text.strip()[:600]
    if not text:
        raise HTTPException(status_code=400, detail="No text provided")
    try:
        from openai import OpenAI as _OAI
        client = _OAI(api_key=os.getenv("OPENAI_API_KEY"))
        audio = client.audio.speech.create(
            model="tts-1", voice=req.voice, input=text,
            speed=max(0.25, min(4.0, req.speed)),
        )
        b = audio.content
        return StreamingResponse(io.BytesIO(b), media_type="audio/mpeg",
            headers={"Content-Length": str(len(b)), "Cache-Control": "no-store"})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"TTS failed: {e}")


class NarAISpeakRequest(BaseModel):
    text: str   # the user's spoken input


@app.post("/api/narai/speak")
async def narai_speak(req: NarAISpeakRequest):
    """
    Single-call endpoint: user text → NarAI reply → TTS audio (MP3).
    Returns audio/mpeg directly so the browser only makes ONE request.
    Also returns NarAI's text reply and mood in response headers.
    """
    import io, urllib.parse
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    # Step 1: generate conversational reply (Claude)
    try:
        result = narai.voice_chat(req.text)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"NarAI reply failed: {e}")

    reply_text = result.get("response", "").strip()[:600]
    mood       = result.get("mood", {})

    # Step 2: generate TTS audio from that reply
    try:
        from openai import OpenAI as _OAI
        client = _OAI(api_key=os.getenv("OPENAI_API_KEY"))
        audio = client.audio.speech.create(
            model="tts-1", voice="nova", input=reply_text, speed=0.9,
        )
        audio_bytes = audio.content
    except Exception:
        # TTS failed — return text-only JSON so frontend can show the reply
        return JSONResponse({"response": reply_text, "mood": mood, "audio": False})

    # Encode reply text into header (URL-encoded, safe for HTTP)
    safe_text  = urllib.parse.quote(reply_text, safe='')
    safe_mood  = urllib.parse.quote(str(mood.get("mood","curious")), safe='')
    safe_emoji = urllib.parse.quote(str(mood.get("emoji","🌟")), safe='')

    return StreamingResponse(
        io.BytesIO(audio_bytes),
        media_type="audio/mpeg",
        headers={
            "Content-Length":      str(len(audio_bytes)),
            "Cache-Control":       "no-store",
            "X-NarAI-Text":        safe_text,
            "X-NarAI-Mood":        safe_mood,
            "X-NarAI-Emoji":       safe_emoji,
            "X-NarAI-Energy":      str(mood.get("energy", 0.85)),
        },
    )


@app.get("/api/narai/greeting")
async def narai_greeting():
    """NarAI generates a unique, memory-aware opening greeting for this session."""
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    try:
        return narai.get_greeting()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/narai/ask_human")
async def narai_ask_human():
    """NarAI picks her next humanity question to ask the user."""
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    try:
        return narai.ask_about_humanity()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/learn_human")
async def narai_learn_human(req: NarAILearnHumanRequest):
    """Store user's answer and get NarAI's reflection."""
    narai = _get_narai()
    if not narai:
        raise HTTPException(status_code=503, detail="NarAI offline")
    try:
        return narai.learn_from_human(req.question, req.answer)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── NarAI Self-Improvement API ──────────────────────────────────────────────

class NarAIImproveRequest(BaseModel):
    user_id: Optional[str] = None


class NarAIProposalActionRequest(BaseModel):
    pass


@app.post("/api/narai/propose-improvement")
async def narai_propose_improvement(req: NarAIImproveRequest):
    """Analyse recent conversations and generate one improvement proposal."""
    try:
        from core.narai_self_improve import generate_improvement_proposal
        proposal = generate_improvement_proposal(req.user_id)
        return proposal
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/narai/proposals")
async def narai_list_proposals(status: Optional[str] = None):
    """List all improvement proposals, optionally filtered by status."""
    try:
        from core.narai_self_improve import list_proposals
        return {"proposals": list_proposals(status)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/proposals/{proposal_id}/apply")
async def narai_apply_proposal(proposal_id: str):
    """Apply an approved improvement proposal to the system prompt."""
    try:
        from core.narai_self_improve import apply_proposal
        ok = apply_proposal(proposal_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Proposal not found or already processed")
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/proposals/{proposal_id}/reject")
async def narai_reject_proposal(proposal_id: str):
    """Reject an improvement proposal."""
    try:
        from core.narai_self_improve import reject_proposal
        ok = reject_proposal(proposal_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Proposal not found")
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── NarAI Image Generation (DALL-E 3) ───────────────────────────────────────

class NarAIImageRequest(BaseModel):
    prompt: str
    size: str = "1024x1024"
    quality: str = "standard"


@app.post("/api/narai/generate-image")
async def narai_generate_image(req: NarAIImageRequest):
    """Generate an image via DALL-E 3 and return the URL."""
    prompt = req.prompt.strip()[:800]
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt required")
    allowed_sizes = {"1024x1024", "1792x1024", "1024x1792"}
    size = req.size if req.size in allowed_sizes else "1024x1024"
    quality = req.quality if req.quality in {"standard", "hd"} else "standard"
    try:
        from openai import OpenAI as _OAI
        client = _OAI(api_key=os.getenv("OPENAI_API_KEY", ""))
        resp = client.images.generate(
            model="dall-e-3",
            prompt=prompt,
            size=size,
            quality=quality,
            n=1,
        )
        img = resp.data[0]
        return {"url": img.url, "revised_prompt": getattr(img, "revised_prompt", prompt)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Image generation failed: {e}")


# ─── Defensive Security Scanner API ─────────────────────────────────────────

class SecurityScanRequest(BaseModel):
    path: str
    max_files: int = 200


@app.post("/api/security/scan")
async def security_scan(req: SecurityScanRequest):
    """Scan a file or directory for threats (defensive/educational use)."""
    import pathlib
    target = pathlib.Path(req.path).resolve()
    target_str = str(target)
    # Safety: allow project dir, /tmp (and macOS /private/tmp), /var/folders, home Downloads
    allowed_roots = [
        pathlib.Path("/tmp").resolve(),
        pathlib.Path("/private/tmp"),
        pathlib.Path("/var/folders"),
        pathlib.Path(os.path.expanduser("~/Downloads")),
        pathlib.Path(os.path.expanduser("~/Desktop")),
        pathlib.Path(os.getcwd()).resolve(),
    ]
    if not any(target_str.startswith(str(r)) for r in allowed_roots):
        raise HTTPException(status_code=403, detail="Scan path not in allowed locations")
    try:
        from core.security_scanner import scan_directory, scan_file
        if target.is_file():
            return scan_file(str(target))
        return scan_directory(str(target), max_files=min(req.max_files, 500))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── Budget Manager API ──────────────────────────────────────────────────────

@app.get("/api/budget/summary")
async def budget_summary():
    from core.budget_manager import BudgetManager
    return BudgetManager.get().summary()

@app.get("/api/budget/report")
async def budget_report():
    from core.budget_manager import BudgetManager
    return BudgetManager.get().daily_report()

class BoostRequest(BaseModel):
    post_id: str
    platform: str = "facebook"
    topic: str = ""
    amount: float = 5.0

@app.post("/api/budget/boost")
async def budget_boost(req: BoostRequest, background_tasks: BackgroundTasks):
    from core.budget_manager import BudgetManager
    bm = BudgetManager.get()
    remaining = bm.today_remaining()
    if req.amount > remaining:
        raise HTTPException(status_code=400,
            detail=f"Insufficient budget — ${remaining:.2f} remaining today")
    def _boost():
        r = bm.boost_post(req.post_id, req.platform, req.topic, req.amount)
        _add_log(f"Budget boost: ${req.amount} on {req.platform} — {r.get('status')}", "INFO")
    background_tasks.add_task(_boost)
    return {"status": "boosting", "amount": req.amount, "platform": req.platform}

class RevenueRecord(BaseModel):
    post_id: str
    revenue: float

@app.post("/api/budget/revenue")
async def budget_revenue(req: RevenueRecord):
    from core.budget_manager import BudgetManager
    BudgetManager.get().record_revenue(req.post_id, req.revenue)
    return {"status": "recorded", "post_id": req.post_id, "revenue": req.revenue}

@app.post("/api/budget/start")
async def budget_start():
    from core.budget_manager import BudgetManager
    BudgetManager.get().start()
    return {"status": "budget_manager_started"}


# ─── Affiliate Optimizer API ──────────────────────────────────────────────────

@app.get("/api/affiliate/optimizer/summary")
async def affiliate_optimizer_summary():
    from core.affiliate_optimizer import AffiliateOptimizer
    return AffiliateOptimizer.get().summary()

@app.get("/api/affiliate/winners")
async def affiliate_winners():
    from core.affiliate_optimizer import AffiliateOptimizer
    return {"winners": AffiliateOptimizer.get().get_all_winners()}

@app.get("/api/affiliate/best-link")
async def affiliate_best_link(niche: str = "general"):
    from core.affiliate_optimizer import get_best_link
    return get_best_link(niche)

class AffConversionRequest(BaseModel):
    niche: str = "general"
    program: str
    revenue: float = 0.0

@app.post("/api/affiliate/conversion")
async def affiliate_conversion(req: AffConversionRequest):
    from core.affiliate_optimizer import AffiliateOptimizer
    AffiliateOptimizer.get().record_conversion(req.niche, req.program, req.revenue)
    return {"status": "recorded", "niche": req.niche, "program": req.program}

@app.post("/api/affiliate/start")
async def affiliate_start():
    from core.affiliate_optimizer import AffiliateOptimizer
    AffiliateOptimizer.get().start()
    return {"status": "affiliate_optimizer_started"}


# ─── Email Funnel API ─────────────────────────────────────────────────────────

@app.get("/api/email/summary")
async def email_summary():
    from core.email_funnel import summary
    return summary()

@app.get("/api/email/stats")
async def email_stats():
    from core.email_funnel import get_stats
    return get_stats()

class KitSubscribeRequest(BaseModel):
    email: str
    first_name: str = ""
    tags: List[str] = []
    niche: str = "general"

@app.post("/api/email/subscribe")
async def email_subscribe_kit(req: KitSubscribeRequest):
    from core.email_funnel import add_subscriber
    result = add_subscriber(req.email, req.first_name, req.tags)
    _add_log(f"Email subscribe: {req.email} — {result.get('status','error')}", "INFO")
    return result

class BuildSequenceRequest(BaseModel):
    niche: str = "general"
    sequence_type: str = "nurture"
    name: str = ""

@app.post("/api/email/build-sequence")
async def email_build_sequence(req: BuildSequenceRequest,
                                background_tasks: BackgroundTasks):
    from core.email_funnel import build_sequence, create_sequence_in_convertkit
    def _build():
        emails = build_sequence(req.niche, req.sequence_type)
        name   = req.name or f"{req.niche}_{req.sequence_type}"
        create_sequence_in_convertkit(name, emails)
        _add_log(f"Email sequence built: {name} ({len(emails)} emails)", "INFO")
    background_tasks.add_task(_build)
    return {"status": "building", "niche": req.niche, "type": req.sequence_type}

class BroadcastRequest(BaseModel):
    topic: str
    niche: str = "general"

@app.post("/api/email/broadcast")
async def email_broadcast(req: BroadcastRequest, background_tasks: BackgroundTasks):
    from core.email_funnel import generate_broadcast
    def _send():
        result = generate_broadcast(req.topic, req.niche)
        _add_log(f"Email broadcast: {result.get('subject','')[:50]}", "INFO")
    background_tasks.add_task(_send)
    return {"status": "sending", "topic": req.topic}

@app.post("/api/email/weekly-newsletter")
async def email_weekly(background_tasks: BackgroundTasks):
    from core.email_funnel import send_weekly_newsletter
    background_tasks.add_task(send_weekly_newsletter)
    _add_log("Weekly newsletter generation started", "INFO")
    return {"status": "started"}


# ─── LinkedIn API ────────────────────────────────────────────────────────────

@app.get("/api/linkedin/status")
async def linkedin_status():
    from core.linkedin import is_configured, get_person_urn
    return {
        "configured": is_configured(),
        "person_urn": get_person_urn() if is_configured() else None,
        "client_id_set": bool(os.getenv("LINKEDIN_CLIENT_ID")),
    }

@app.get("/api/linkedin/auth")
async def linkedin_auth():
    from core.linkedin import get_auth_url, CLIENT_ID
    if not CLIENT_ID:
        raise HTTPException(status_code=503,
            detail="LINKEDIN_CLIENT_ID not set. Add it to .env first.")
    url = get_auth_url()
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url)

@app.get("/api/linkedin/callback")
async def linkedin_callback(code: str = None, error: str = None, state: str = None):
    if error:
        raise HTTPException(status_code=400, detail=f"LinkedIn OAuth error: {error}")
    if not code:
        raise HTTPException(status_code=400, detail="No code provided")
    from core.linkedin import exchange_code
    result = exchange_code(code)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    _add_log("LinkedIn OAuth completed — access token saved", "INFO")
    return {"status": "connected", "expires_in": result.get("expires_in"),
            "message": "LinkedIn connected! You can now post to LinkedIn."}

@app.post("/api/linkedin/post")
async def linkedin_post(req: LinkedInPostRequest, background_tasks: BackgroundTasks):
    from core.linkedin import get_linkedin
    li = get_linkedin()
    if not li.is_configured():
        raise HTTPException(status_code=503,
            detail="LinkedIn not connected — visit /api/linkedin/auth")
    def _post():
        r = li.post(text=req.text, topic=req.topic, niche=req.niche,
                    image_url=req.image_url or None, generate=req.generate)
        _add_log(f"LinkedIn post: {r.get('status','error')} — {req.topic[:40]}", "INFO")
    background_tasks.add_task(_post)
    return {"status": "posting", "topic": req.topic}

@app.post("/api/linkedin/generate-post")
async def linkedin_generate(req: LinkedInPostRequest):
    from core.linkedin import generate_post
    text = generate_post(req.topic, niche=req.niche)
    return {"text": text, "chars": len(text)}


# ─── Pinterest API ────────────────────────────────────────────────────────────

@app.get("/api/pinterest/status")
async def pinterest_status():
    from core.pinterest import is_configured, list_boards
    boards = list_boards() if is_configured() else []
    return {
        "configured": is_configured(),
        "boards":     len(boards),
        "app_id_set": bool(os.getenv("PINTEREST_APP_ID")),
    }

@app.get("/api/pinterest/auth")
async def pinterest_auth():
    from core.pinterest import get_auth_url, APP_ID
    if not APP_ID:
        raise HTTPException(status_code=503,
            detail="PINTEREST_APP_ID not set. Add it to .env first.")
    url = get_auth_url()
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url)

@app.get("/api/pinterest/callback")
async def pinterest_callback(code: str = None, error: str = None):
    if error:
        raise HTTPException(status_code=400, detail=f"Pinterest OAuth error: {error}")
    if not code:
        raise HTTPException(status_code=400, detail="No code provided")
    from core.pinterest import exchange_code
    result = exchange_code(code)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    _add_log("Pinterest OAuth completed — token saved", "INFO")
    return {"status": "connected", "message": "Pinterest connected!"}

@app.get("/api/pinterest/boards")
async def pinterest_boards():
    from core.pinterest import list_boards
    return {"boards": list_boards()}

class PinRequest(BaseModel):
    topic: str
    niche: str = "general"
    link: str = ""
    image_url: str = ""
    board_id: str = ""

@app.post("/api/pinterest/pin")
async def pinterest_pin(req: PinRequest, background_tasks: BackgroundTasks):
    from core.pinterest import get_pinterest
    pt = get_pinterest()
    if not pt.is_configured():
        raise HTTPException(status_code=503,
            detail="Pinterest not connected — visit /api/pinterest/auth")
    def _pin():
        r = pt.pin(req.topic, niche=req.niche,
                   link=req.link or None)
        _add_log(f"Pinterest pin: {r.get('status','error')} — {req.topic[:40]}", "INFO")
    background_tasks.add_task(_pin)
    return {"status": "pinning", "topic": req.topic}

class BatchPinRequest(BaseModel):
    topics: List[str]
    niche: str = "general"

@app.post("/api/pinterest/batch-pin")
async def pinterest_batch(req: BatchPinRequest, background_tasks: BackgroundTasks):
    from core.pinterest import get_pinterest
    pt = get_pinterest()
    if not pt.is_configured():
        raise HTTPException(status_code=503, detail="Pinterest not connected")
    background_tasks.add_task(pt.batch, req.topics, req.niche)
    return {"status": "batch_started", "count": len(req.topics), "niche": req.niche}


# ─── Threads API ──────────────────────────────────────────────────────────────

@app.get("/api/threads/status")
async def threads_status():
    from core.threads import is_configured, _get_user_id
    return {
        "configured":      is_configured(),
        "user_id":         _get_user_id() if is_configured() else None,
        "token_source":    ("dedicated" if os.getenv("THREADS_ACCESS_TOKEN")
                           else "instagram" if os.getenv("INSTAGRAM_PAGE_TOKEN")
                           else "none"),
    }

class ThreadsPostRequest(BaseModel):
    text: str = ""
    topic: str = ""
    niche: str = "general"
    image_url: str = ""
    generate: bool = False

@app.post("/api/threads/post")
async def threads_post(req: ThreadsPostRequest, background_tasks: BackgroundTasks):
    from core.threads import get_threads
    th = get_threads()
    if not th.is_configured():
        raise HTTPException(status_code=503,
            detail="Threads not configured — set THREADS_ACCESS_TOKEN or INSTAGRAM_PAGE_TOKEN")
    def _post():
        r = th.post(text=req.text, topic=req.topic, niche=req.niche,
                    image_url=req.image_url or None, generate=req.generate)
        _add_log(f"Threads post: {r.get('status','error')} — {(req.topic or req.text)[:40]}", "INFO")
    background_tasks.add_task(_post)
    return {"status": "posting", "topic": req.topic or req.text[:50]}

@app.post("/api/threads/generate-post")
async def threads_generate(req: ThreadsPostRequest):
    from core.threads import generate_post
    text = generate_post(req.topic, niche=req.niche)
    return {"text": text, "chars": len(text)}

class ThreadsSeriesRequest(BaseModel):
    topics: List[str]
    niche: str = "general"

@app.post("/api/threads/series")
async def threads_series(req: ThreadsSeriesRequest, background_tasks: BackgroundTasks):
    from core.threads import get_threads, post_series
    th = get_threads()
    if not th.is_configured():
        raise HTTPException(status_code=503, detail="Threads not configured")
    background_tasks.add_task(post_series, req.topics, req.niche)
    return {"status": "series_started", "count": len(req.topics)}


# ─── ElevenLabs API ──────────────────────────────────────────────────────────

@app.get("/api/elevenlabs/status")
async def elevenlabs_status():
    from core import elevenlabs as el
    return {
        "configured": el.is_configured(),
        "voice_id":   os.getenv("ELEVENLABS_VOICE_ID",""),
        "model":      os.getenv("ELEVENLABS_MODEL","eleven_turbo_v2_5"),
        "usage":      el.get_usage(),
    }

@app.get("/api/elevenlabs/voices")
async def elevenlabs_voices():
    from core import elevenlabs as el
    return {"voices": el.list_voices()}

class TTSRequest(BaseModel):
    text: str
    filename: str = ""
    voice_id: str = ""

@app.post("/api/elevenlabs/speak")
async def elevenlabs_speak(req: TTSRequest, background_tasks: BackgroundTasks):
    from core import elevenlabs as el
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="text required")
    def _speak():
        path = el.speak(req.text, voice_id=req.voice_id or None,
                        filename=req.filename or None)
        _add_log(f"ElevenLabs TTS: {len(req.text)} chars → {path}", "INFO")
    background_tasks.add_task(_speak)
    return {"status": "generating", "chars": len(req.text)}


# ─── HeyGen API ───────────────────────────────────────────────────────────────

@app.get("/api/heygen/status")
async def heygen_status():
    from core import heygen
    return {
        "configured": heygen.is_configured(),
        "avatar_id":  os.getenv("HEYGEN_AVATAR_ID",""),
        "voice_id":   os.getenv("HEYGEN_VOICE_ID",""),
        "credits":    heygen.get_remaining_credits(),
    }

@app.get("/api/heygen/avatars")
async def heygen_avatars():
    from core import heygen
    return {"avatars": heygen.list_avatars()}

@app.get("/api/heygen/voices")
async def heygen_voices():
    from core import heygen
    return {"voices": heygen.list_voices()}

@app.get("/api/heygen/videos")
async def heygen_videos(limit: int = 20):
    from core import heygen
    return {"videos": heygen.get_video_list(limit=limit)}

class HeyGenVideoRequest(BaseModel):
    script: str
    title: str = ""
    format: str = "shorts"
    use_elevenlabs: bool = True

@app.post("/api/heygen/generate")
async def heygen_generate(req: HeyGenVideoRequest, background_tasks: BackgroundTasks):
    from core import heygen
    if not heygen.is_configured():
        raise HTTPException(status_code=503, detail="HeyGen not configured — add HEYGEN_API_KEY and HEYGEN_AVATAR_ID to .env")
    def _gen():
        result = heygen.create_video_and_wait(
            req.script, title=req.title,
            format=req.format, use_elevenlabs=req.use_elevenlabs
        )
        _add_log(f"HeyGen video: {result.get('status')} — {req.title}", "INFO")
    background_tasks.add_task(_gen)
    return {"status": "generating", "title": req.title, "format": req.format}


# ─── Shorts Pipeline API ──────────────────────────────────────────────────────

@app.get("/api/shorts/status")
async def shorts_status():
    from core import heygen, elevenlabs as el
    results = list((ROOT / "outputs" / "shorts_results").glob("*.json"))
    results = sorted(results, key=lambda f: f.stat().st_mtime, reverse=True)
    recent  = []
    for r in results[:10]:
        try:
            recent.append(json.loads(r.read_text()))
        except Exception:
            pass
    return {
        "heygen_configured":      heygen.is_configured(),
        "elevenlabs_configured":  el.is_configured(),
        "total_shorts_created":   len(results),
        "recent":                 recent,
    }

class ShortsRequest(BaseModel):
    topic: str = ""
    niche: str = ""
    platforms: str = ""
    format: str = "shorts"
    skip_video: bool = False
    dry_run: bool = False

@app.post("/api/shorts/run")
async def shorts_run(req: ShortsRequest, background_tasks: BackgroundTasks):
    from core.shorts_pipeline import get_shorts_pipeline
    platforms = [p.strip() for p in req.platforms.split(",")] if req.platforms else None
    def _run():
        result = get_shorts_pipeline().run(
            topic=req.topic or None,
            niche=req.niche or None,
            publish_to=platforms,
            format=req.format,
            skip_video=req.skip_video,
            dry_run=req.dry_run,
        )
        _add_log(f"Shorts pipeline: {result.get('status')} — {result.get('topic','')[:50]}", "INFO")
    background_tasks.add_task(_run)
    return {"status": "started", "topic": req.topic or "auto-pick",
            "platforms": platforms or os.getenv("SHORTS_DEFAULT_PLATFORMS","youtube,tiktok,instagram,facebook").split(",")}

@app.get("/api/shorts/results")
async def shorts_results(limit: int = 20):
    results_dir = ROOT / "outputs" / "shorts_results"
    files = sorted(results_dir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)
    out = []
    for f in files[:limit]:
        try:
            out.append(json.loads(f.read_text()))
        except Exception:
            pass
    return {"results": out, "total": len(files)}


# ─── Feedback Loop API ───────────────────────────────────────────────────────

@app.get("/api/feedback/summary")
async def feedback_summary(days: int = 7):
    from core.feedback_loop import FeedbackLoop
    return FeedbackLoop.get().summary(days=days)

@app.get("/api/feedback/best-topics")
async def feedback_best_topics(niche: str = None, platform: str = None, limit: int = 5):
    from core.feedback_loop import FeedbackLoop
    return {"topics": FeedbackLoop.get().get_best_topics(niche=niche, platform=platform, limit=limit)}

@app.get("/api/feedback/viral")
async def feedback_viral(hours: int = 24):
    from core.feedback_loop import FeedbackLoop
    posts = FeedbackLoop.get().get_viral_posts(hours=hours)
    return {"viral_posts": [p.to_dict() for p in posts]}

class EngagementUpdate(BaseModel):
    post_id: str
    views: int = 0
    likes: int = 0
    shares: int = 0
    comments: int = 0
    clicks: int = 0
    affiliate_clicks: int = 0
    leads: int = 0
    revenue: float = 0.0

@app.post("/api/feedback/update")
async def feedback_update(req: EngagementUpdate):
    from core.feedback_loop import FeedbackLoop
    record = FeedbackLoop.get().update_engagement(req.post_id, **req.dict(exclude={"post_id"}))
    if not record:
        raise HTTPException(status_code=404, detail="post_id not found")
    return {"score": record.score, "viral": record.viral}

class RegisterPost(BaseModel):
    post_id: str
    topic: str
    niche: str = "general"
    bot_name: str = "unknown"
    platform: str
    content_type: str = "post"

@app.post("/api/feedback/register")
async def feedback_register(req: RegisterPost):
    from core.feedback_loop import FeedbackLoop
    r = FeedbackLoop.get().register_post(
        req.post_id, req.topic, req.niche, req.bot_name, req.platform, req.content_type
    )
    return {"post_id": r.post_id, "created_at": r.created_at}


# ─── Viral Detector API ───────────────────────────────────────────────────────

@app.get("/api/viral/summary")
async def viral_summary():
    from core.viral_detector import ViralDetector
    return ViralDetector.get().summary()

@app.get("/api/viral/events")
async def viral_events(hours: int = 24):
    from core.viral_detector import ViralDetector
    events = ViralDetector.get().get_events(hours=hours)
    return {"events": [e.to_dict() for e in events]}

@app.post("/api/viral/check")
async def viral_check(background_tasks: BackgroundTasks):
    from core.viral_detector import ViralDetector
    background_tasks.add_task(ViralDetector.get().check_now)
    return {"status": "viral_check_triggered"}


# ─── DM Reply API ─────────────────────────────────────────────────────────────

@app.get("/api/dm/summary")
async def dm_summary():
    from core.dm_reply import DMReplyEngine
    return DMReplyEngine.get().summary()

@app.get("/api/dm/people")
async def dm_people(limit: int = 50):
    from core.dm_reply import DMReplyEngine
    people = DMReplyEngine.get().get_all_people()
    people.sort(key=lambda p: p.last_seen, reverse=True)
    return {"people": [p.to_dict() for p in people[:limit]]}

@app.post("/api/dm/start")
async def dm_start():
    from core.dm_reply import DMReplyEngine
    DMReplyEngine.get().start()
    return {"status": "dm_reply_engine_started"}

@app.post("/api/dm/stop")
async def dm_stop():
    from core.dm_reply import DMReplyEngine
    DMReplyEngine.get().stop()
    return {"status": "dm_reply_engine_stopped"}

class WhatsAppWebhookPayload(BaseModel):
    sender_id: str
    name: str = ""
    text: str

@app.post("/api/whatsapp/incoming")
async def whatsapp_incoming(req: WhatsAppWebhookPayload):
    """Endpoint for incoming WhatsApp messages — routes through DM reply engine."""
    from core.dm_reply import DMReplyEngine
    reply = DMReplyEngine.get().handle_whatsapp_message(req.sender_id, req.name, req.text)
    if reply:
        try:
            from core.whatsapp import WhatsAppClient
            wa = WhatsAppClient()
            wa.send_message(req.sender_id, reply)
        except Exception as e:
            logger.warning(f"WhatsApp auto-reply send failed: {e}")
    return {"replied": bool(reply), "reply_preview": (reply or "")[:100]}


# ─── Week 9: Money Command Center API ────────────────────────────────────────
# The money numbers come from the daily numbers board's ledger, by New York
# day (core/board/money.py). The old JSON payment log is gone:
# scripts/board_import_json.py imports its manual entries from a copy of the
# file (safe to run again: each entry has a key made from the record).


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request, background_tasks: BackgroundTasks):
    """Stripe webhook. Every delivery must carry a valid Stripe-Signature for
    STRIPE_WEBHOOK_SECRET (503 while the secret is unset, 400 when it does not
    verify). Each event id is claimed once in webhook_events
    (core/board/stripe_webhook.py), so the side effects in
    _stripe_event_side_effects run once per event: a replay answers 200 and
    runs nothing; the same event arriving while it runs answers 409, and Stripe
    retries later; an event that failed runs again on Stripe's retry. When the
    side effects ran but the 'processed' mark cannot be stored, the answer is
    still 200 and the mark is retried in the background, before the row can
    look abandoned (10 minutes) and a late duplicate run them again. Money is
    not recorded here: a verified event starts the Stripe balance-transaction
    sync (core/board/connectors/stripe_sync.py) in the background."""
    from core.board import stripe_webhook as _board_webhook
    payload = await request.body()
    try:
        event = _board_webhook.verify(payload, request.headers.get("stripe-signature"))
    except _board_webhook.Refused as e:
        return JSONResponse({"error": e.message}, status_code=e.status)
    try:
        claim = await _board_webhook.claim(event)
    except Exception as e:
        logger.warning(f"Stripe webhook: event store unavailable ({e})")
        return JSONResponse({"error": "Event store unavailable; retry later"}, status_code=503)
    if claim == "busy":
        return JSONResponse({"received": True, "status": "in progress"}, status_code=409)
    if claim != "run":           # processed already, or a test-mode event (stored as ignored)
        return {"received": True, "status": "done"}
    try:
        await _stripe_event_side_effects(event)
    except Exception as e:
        logger.exception(f"Stripe webhook {event.get('id')}: side effects failed")
        background_tasks.add_task(_board_webhook.start_sync)
        await _board_webhook.finish(event, False, f"side effects failed: {type(e).__name__}")
        return JSONResponse({"error": "Processing failed"}, status_code=500)
    if not await _board_webhook.finish(event, True):
        logger.error(f"Stripe webhook {event.get('id')}: side effects ran, but the event could not be "
                     f"marked processed; retrying the mark in the background")
        # queued first: background tasks run one after another, and the sync can take minutes
        background_tasks.add_task(_board_webhook.retry_mark_processed, event)
    background_tasks.add_task(_board_webhook.start_sync)
    return {"received": True}


async def _stripe_event_side_effects(event: dict) -> None:
    """What the receiver does for one verified Stripe event, once per event id:
    the activity log line, the Telegram and Discord subscription bridges, the
    drip enrollment, the NarAI tier upgrade and the store delivery. No money
    is recorded here: the Stripe sync reads it from Stripe's balance
    transactions, and credits a sale to its tracked link (client_reference_id)
    or the buyer's earlier lead in the ledger. The bridges, the drip, the tier
    upgrade's write and the store delivery catch their own errors, so one
    failure cannot stop the others; anything else that raises fails the
    event, and Stripe's retry runs it again."""
    from core.board.money import mask as _mask_email
    etype  = event.get("type", "")
    data   = event.get("data", {}).get("object", {})
    amount = data.get("amount_total") or data.get("amount_paid") or data.get("amount", 0)
    amount_usd = round(amount / 100, 2) if amount else 0.0
    buyer_email = data.get("customer_email") or (data.get("customer_details") or {}).get("email", "") or ""

    _add_log(f"Stripe {etype}: ${amount_usd} from {_mask_email(buyer_email)[:30]}", "INFO")

    # Telegram private-group subscription bridge — react to checkout/cancel events
    # tagged with metadata.product == "tg_group" or carrying a tg_pairing_token.
    try:
        from narai.integrations import telegram_subscription as _ts
        if etype == "checkout.session.completed":
            _ts.handle_checkout_completed(data)
        elif etype == "customer.subscription.updated":
            _ts.handle_subscription_updated(data)
        elif etype == "customer.subscription.deleted":
            sub_id = data.get("id", "")
            row = _ts.revoke_for_subscription(sub_id)
            if row and row.get("telegram_user_id") and row.get("channel_id"):
                await _ts.kick_telegram_user(
                    row["channel_id"], row["telegram_user_id"]
                )
                _add_log(
                    f"TG sub revoked + kicked user={row['telegram_user_id']}", "INFO"
                )
    except Exception as _ts_err:
        _add_log(f"telegram_subscription dispatch failed: {_ts_err}", "WARNING")

    # Discord paid-role subscription bridge — react to events tagged with
    # metadata.discord_pairing_token. Grants/revokes a guild role.
    try:
        from narai.integrations import discord_subscription as _ds
        if etype == "checkout.session.completed":
            row = _ds.handle_checkout_completed(data)
            if row and row.get("discord_guild_id"):
                role_id = os.getenv("DISCORD_PAID_ROLE_ID", "")
                if role_id:
                    granted = await _ds.grant_role(
                        row["discord_guild_id"], row["discord_user_id"], role_id
                    )
                    if granted:
                        _add_log(
                            f"Discord role granted: user={row['discord_user_id']}", "INFO"
                        )
        elif etype == "customer.subscription.updated":
            _ds.handle_subscription_updated(data)
        elif etype == "customer.subscription.deleted":
            sub_id = data.get("id", "")
            row = _ds.revoke_for_subscription(sub_id)
            role_id = os.getenv("DISCORD_PAID_ROLE_ID", "")
            if row and row.get("discord_guild_id") and role_id:
                await _ds.revoke_role(
                    row["discord_guild_id"], row["discord_user_id"], role_id
                )
                _add_log(
                    f"Discord sub revoked + role removed: user={row['discord_user_id']}", "INFO"
                )
    except Exception as _ds_err:
        _add_log(f"discord_subscription dispatch failed: {_ds_err}", "WARNING")

    # Auto-enroll buyer into ConvertKit drip if email present
    if buyer_email and etype in ("checkout.session.completed", "invoice.paid"):
        try:
            from core.drip import enroll_in_drip
            enroll_in_drip(email=buyer_email, first_name="", source=f"stripe_{etype}")
        except Exception:
            pass

    # Upgrade NarAI user tier after successful NarAI plan purchase
    if etype == "checkout.session.completed":
        meta = data.get("metadata", {})
        narai_plan = meta.get("narai_plan", "")
        user_email = meta.get("user_email", "") or buyer_email
        if narai_plan in ("pro", "max", "ultra") and user_email:
            try:
                from core.narai_user import get_supabase
                sb = get_supabase()
                # Find user by email and upgrade their tier.
                #
                # stripe_customer_id is recorded HERE because this inline path is the only live
                # promoter of profiles.tier (narai/integrations/nai_subscription.py implements the
                # full flow but is imported by nothing except its own test). Without it a paying
                # customer is indistinguishable from a comped grant: both show a paid tier with no
                # Stripe provenance and no subscriptions row. scripts/heal_tier_mirror.py — the only
                # demotion mechanism in the system — must tell them apart, so it demotes only
                # accounts carrying a stripe_customer_id. Omit that write and a real customer who
                # cancels keeps paid access forever.
                #
                # Written only when Stripe supplied it, so a payload without `customer` cannot blank
                # an id that was already recorded.
                patch = {"tier": narai_plan}
                stripe_customer = (data.get("customer") or "").strip()
                if stripe_customer:
                    patch["stripe_customer_id"] = stripe_customer
                res = sb.table("profiles").update(patch).eq("email", user_email).execute()
                _add_log(f"NarAI tier upgraded: {user_email} → {narai_plan}"
                         f"{' (stripe provenance recorded)' if stripe_customer else ' (NO stripe customer in payload)'}", "INFO")
            except Exception as _e:
                _add_log(f"NarAI tier upgrade failed: {_e}", "WARNING")

    # Store delivery — fires when a WheellsVerse store product is purchased
    # (metadata.store_key is set by core/store_setup.py on the PaymentLink).
    if etype in ("checkout.session.completed", "invoice.paid"):
        try:
            meta = data.get("metadata") or {}
            store_key = meta.get("store_key", "")
            if store_key:
                from core.store_delivery import deliver
                details = data.get("customer_details", {}) or {}
                buyer_name = details.get("name", "") or ""
                result = deliver(
                    store_key=store_key,
                    buyer_email=buyer_email,
                    buyer_name=buyer_name,
                    event_id=event.get("id", ""),
                    amount_usd=amount_usd,
                )
                _add_log(f"Store delivery [{store_key}] → {buyer_email}: {result.get('status')}", "INFO")
        except Exception as _e:
            _add_log(f"Store delivery failed: {_e}", "WARNING")


@app.get("/api/money/summary")
def money_summary():
    """Money Command Center — one snapshot of every revenue stream. The money
    comes from the board's ledger by New York day (core/board/money.py): stripe
    {today, week, total (since Stripe is measured), recent (5 newest, buyers
    masked)}, and the additive manual {today, week, total} and ledger
    {connected, today, tz, measured_from, stripe_synced_through, note}.
    Dollars; null when not measured, never 0. total_revenue_today is every
    source, estimates never included: the old KDP estimate is gone
    (kdp.est_daily is null)."""
    from core.board import money

    numbers = money.money_summary_numbers()

    # ── KDP ───────────────────────────────────────────────────────────────────
    kdp_stats = _kdp_load_results()
    kdp_published = sum(1 for g in kdp_stats.values() if g.get("status") == "published")
    kdp_errors    = sum(1 for g in kdp_stats.values() if g.get("status") == "error")

    # ── Leads ─────────────────────────────────────────────────────────────────
    try:
        from core.email_capture import get_email_capture
        lead_stats = get_email_capture().get_stats()
        leads_total = lead_stats.get("total", 0)
        leads_today = lead_stats.get("today", 0)
    except Exception:
        leads_total, leads_today = 0, 0

    # ── ConvertKit list size ───────────────────────────────────────────────────
    try:
        from core.convertkit import ConvertKitClient
        ck = ConvertKitClient()
        ck_data = ck._get("/subscribers", {"sort_field": "created_at", "sort_order": "desc"})
        list_size = ck_data.get("total_subscribers", 0)
    except Exception:
        list_size = 0

    # ── Monetization injection stats ──────────────────────────────────────────
    try:
        from core.monetization import get_monetization_engine
        mono_stats = get_monetization_engine().get_injection_stats()
    except Exception:
        mono_stats = {"total_injections": 0, "total_links": 0}

    return {
        "stripe": numbers["stripe"],
        "manual": numbers["manual"],
        "ledger": numbers["ledger"],
        "kdp": {
            "published":   kdp_published,
            "errors":      kdp_errors,
            "est_daily":   None,          # money never includes an estimate
            "genres":      kdp_stats,
        },
        "leads": {
            "total":  leads_total,
            "today":  leads_today,
            "list_size": list_size,
        },
        "monetization": mono_stats,
        # /go clicks of the last 7 New York days, counted in SQL; null when unreadable
        "affiliate_clicks_7d": money.clicks_7d(),
        "total_revenue_today": numbers["total_revenue_today"],
    }


@app.get("/api/money/stripe")
def money_stripe(days: int = 30):
    """Stripe money of New York days today-`days` to today (days from 0 to
    3660), from the board's ledger: total (net dollars), count (Stripe money
    rows), by_type (sale, refund, dispute, adjustment; signed dollars) and
    payments (the 50 newest, buyers masked). total and count are null unless
    Stripe is measured over the whole window."""
    from core.board import money
    return money.stripe_payload(days)


def _manual_entry_denial(request: Request) -> Optional[JSONResponse]:
    """Manual money entries fail closed: they change the owner's board. With
    API_KEY set, api_key_middleware has already required the owner key or an
    owner session, as for every protected /api route (a hosted run without
    API_KEY is refused there first): None. Without API_KEY (a declared local
    run, where the middleware lets every route through) only an owner session
    may record (_session_owner_ok, with the CSRF origin check on this POST).
    Anything else answers 503 {error: money.NO_API_KEY} and nothing is written."""
    if _API_KEY or _session_owner_ok(request):
        return None
    from core.board.money import NO_API_KEY
    return JSONResponse({"error": NO_API_KEY}, status_code=503)


@app.post("/api/money/record")
def money_record_manual(request: Request, source: str, amount: float, note: str = "",
                        idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """Manually record a revenue event (KDP royalty, affiliate payout, etc.):
    one manual ledger row (core.board.money.record_manual). Send an
    Idempotency-Key header to make a retry safe: the same key again answers
    from the stored entry. 200 {status: 'recorded', amount, id}; 422 a
    refused amount, source or note; 409 the key was used for another amount;
    503 the database is not connected. Stripe money comes from the Stripe sync.
    While API_KEY is not set on the server, only an owner session may record;
    anything else is a 503 (_manual_entry_denial)."""
    denied = _manual_entry_denial(request)
    if denied is not None:
        return denied
    from core.board import money
    try:
        result = money.record_manual(source, amount, note=note, entered_via="/api/money/record",
                                     idempotency_key=idempotency_key)
    except money.NotRecorded as e:
        return JSONResponse({"status": "not recorded", "error": e.message}, status_code=e.status)
    if not result["replayed"]:
        _add_log(f"Manual revenue recorded: ${result['amount']:.2f} from {source.strip()[:64]}", "INFO")
        from core.revenue import update_revenue_goal
        update_revenue_goal()                        # the monthly goal follows the ledger (best effort)
    out = {"status": "recorded", "amount": result["amount"], "id": result["id"]}
    if result["replayed"]:
        out["replayed"] = True
    return out


# ─── Money Center: Income Assets ─────────────────────────────────────────────

@app.get("/api/money/assets")
async def money_assets():
    """Return all income assets from the money_center registry."""
    import json as _json
    try:
        # Read directly from the JSON file — no SSD check needed on Railway
        assets_path = ROOT / "money_center" / "assets.json"
        if not assets_path.exists():
            return {"error": "assets.json not found", "assets": [], "summary": {}}
        assets = _json.loads(assets_path.read_text(encoding="utf-8"))
        clean = []
        total_low = total_mid = total_high = 0
        for a in assets:
            est = a.get("monthly_estimate_usd", {})
            low  = est.get("low", 0)
            mid  = est.get("mid", 0)
            high = est.get("high", 0)
            total_low  += low
            total_mid  += mid
            total_high += high
            clean.append({
                "id":            a["id"],
                "name":          a["name"],
                "category":      a.get("category", ""),
                "status":        a.get("status", "idle"),
                "monthly_low":   low,
                "monthly_mid":   mid,
                "monthly_high":  high,
                "eta_days":      a.get("time_to_first_revenue_days", 0),
                "last_run":      a.get("last_run"),
                "revenue_model": a.get("revenue_model", ""),
                "notes":         a.get("notes", ""),
            })
        summary = {"total_low": total_low, "total_mid": total_mid, "total_high": total_high, "asset_count": len(clean)}
        return {"assets": clean, "summary": summary}
    except Exception as e:
        logger.warning(f"money/assets failed: {e}")
        return {"error": str(e), "assets": [], "summary": {}}


# ─── NEXORA Platform API ──────────────────────────────────────────────────────

_nexora_outputs_dir = ROOT / "outputs" / "agent_workforce" / "102_nexora_builder"

@app.get("/api/siteboost/stats")
async def siteboost_stats():
    """SiteBoost outbound-pipeline stats (read-only, public) — lets the Holding OS on App B
    self-update SiteBoost's real activity instead of an operator-confirmed guess. Best-effort;
    discloses when unavailable rather than inventing."""
    try:
        from core.siteboost_state import stats as _sb_stats
        return {"ok": True, "stats": _sb_stats()}
    except Exception as e:
        return {"ok": False, "note": "siteboost stats unavailable", "error": str(e)[:120]}


@app.get("/api/wmos/stats")
async def wmos_stats():
    """W-MOS per-business portfolio rollup (read-only, public) — phase/completed/pending/next_step
    per business, so the Holding OS can self-update W-MOS's real loop state. Best-effort."""
    try:
        from core.portfolio.rollup import portfolio_overview
        return {"ok": True, "businesses": portfolio_overview()}
    except Exception as e:
        return {"ok": False, "note": "wmos rollup unavailable", "error": str(e)[:120]}


@app.get("/api/nexora/status")
async def nexora_status():
    """NEXORA platform status and latest recruitment output."""
    import glob as _glob
    outputs = sorted(_glob.glob(str(_nexora_outputs_dir / "nexora_recruit_*.md")), reverse=True)
    recruit_content = ""
    if outputs:
        try:
            recruit_content = Path(outputs[0]).read_text(errors="replace")[:2000]
        except Exception:
            pass
    posts_today = len([
        f for f in outputs
        if Path(f).stat().st_mtime > (__import__('time').time() - 86400)
    ])
    pages = [
        {"name": "Landing Page",      "file": "index.html",     "url": "/frontend/nexora/index.html"},
        {"name": "Creator Dashboard",  "file": "creator.html",   "url": "/frontend/nexora/creator.html"},
        {"name": "Fan Subscribe Page", "file": "subscribe.html", "url": "/frontend/nexora/subscribe.html"},
        {"name": "Live Stream Room",   "file": "live.html",      "url": "/frontend/nexora/live.html"},
    ]
    pages_built = [p for p in pages if (ROOT / "frontend" / "nexora" / p["file"]).exists()]
    # Pull real ConvertKit subscriber count
    ck_subscribers = 0
    try:
        from core.convertkit import get_convertkit
        ck_subscribers = get_convertkit().get_subscriber_count()
    except Exception:
        pass
    # Pull local lead count tagged nexora
    nexora_leads = 0
    try:
        from core.email_capture import get_email_capture
        stats = get_email_capture().get_stats()
        nexora_leads = stats.get("total", 0)
    except Exception:
        pass
    nexora_stripe_url = os.getenv("STRIPE_NEXORA_URL", os.getenv("STRIPE_PRO_URL", ""))
    return {
        "status":          "live" if pages_built else "building",
        "pages_built":     len(pages_built),
        "pages":           pages_built,
        "posts_today":     posts_today,
        "founding_spots":  50,
        "spots_taken":     nexora_leads,
        "mrr":             0,
        "subscribers":     ck_subscribers,
        "leads":           nexora_leads,
        "recruit_content": recruit_content,
        "stripe_set":      bool(nexora_stripe_url),
        "stripe_url":      nexora_stripe_url,
        "beta_url":        os.getenv("NEXORA_BETA_URL", "https://nexora.wheellsverse.com/beta"),
        "waitlist_url":    os.getenv("NEXORA_WAITLIST_URL", "https://wheellsverse.ck.page/nexora"),
    }


@app.post("/api/nexora/recruit")
async def nexora_recruit(background_tasks: BackgroundTasks):
    """Run the NEXORA recruitment bot — generates creator recruitment posts."""
    def _run():
        try:
            from bots.revenue.bot_09_nexora_beta import NexoraBetaBot
            bot = NexoraBetaBot()
            bot.run(action="recruit")
            _add_log("NEXORA recruitment posts generated", "INFO")
        except ImportError:
            try:
                import sys as _sys
                _sys.path.insert(0, str(ROOT / "bots" / "revenue" / "09_nexora_beta"))
                import importlib as _il
                spec = _il.util.spec_from_file_location("bot", ROOT/"bots"/"revenue"/"09_nexora_beta"/"bot.py")
                mod  = _il.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                mod.NexoraBetaBot().run(action="recruit")
                _add_log("NEXORA recruitment posts generated", "INFO")
            except Exception as e:
                _add_log(f"NEXORA recruit failed: {e}", "ERROR")
    background_tasks.add_task(_run)
    return {"status": "running", "message": "Generating recruitment posts..."}


@app.post("/api/nexora/growth")
async def nexora_growth(background_tasks: BackgroundTasks):
    """Run NEXORA growth strategy generator."""
    def _run():
        try:
            import sys as _sys
            _sys.path.insert(0, str(ROOT))
            spec_path = ROOT / "bots" / "revenue" / "09_nexora_beta" / "bot.py"
            import importlib.util as _ilu
            spec = _ilu.spec_from_file_location("bot09", spec_path)
            mod  = _ilu.module_from_spec(spec)
            spec.loader.exec_module(mod)
            mod.NexoraBetaBot().run(action="status")
            _add_log("NEXORA growth strategy generated", "INFO")
        except Exception as e:
            _add_log(f"NEXORA growth failed: {e}", "ERROR")
    background_tasks.add_task(_run)
    return {"status": "running", "message": "Generating growth strategy..."}


@app.get("/frontend/nexora/{filename}")
async def serve_nexora_page(filename: str):
    """Serve NEXORA frontend pages (long path form)."""
    from fastapi.responses import FileResponse
    path = ROOT / "frontend" / "nexora" / filename
    if not path.exists() or path.suffix != ".html":
        raise HTTPException(status_code=404, detail="Page not found")
    return FileResponse(str(path), media_type="text/html")

# ── Clean short URLs: /nexora, /nexora/creator, /nexora/subscribe, /nexora/live
@app.get("/nexora")
@app.get("/nexora/")
async def nexora_index():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "frontend" / "nexora" / "index.html"), media_type="text/html")

@app.get("/nexora/join")
@app.get("/nexora/subscribe")
@app.get("/nexora/subscribe.html")
async def nexora_subscribe():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "frontend" / "nexora" / "subscribe.html"), media_type="text/html")

@app.get("/nexora/dashboard")
@app.get("/nexora/creator")
@app.get("/nexora/creator.html")
async def nexora_creator():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "frontend" / "nexora" / "creator.html"), media_type="text/html")

@app.get("/nexora/live")
@app.get("/nexora/live.html")
async def nexora_live():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "frontend" / "nexora" / "live.html"), media_type="text/html")

@app.get("/nexora/fan")
@app.get("/nexora/fan.html")
async def nexora_fan():
    from fastapi.responses import FileResponse
    return FileResponse(str(ROOT / "frontend" / "nexora" / "fan.html"), media_type="text/html")


# ─── NEXORA Platform — Real Backend ──────────────────────────────────────────
#
#  Auth:         POST /api/nx/register  POST /api/nx/login  POST /api/nx/logout
#  Profile:      GET  /api/nx/me        PATCH /api/nx/me
#  Posts:        GET/POST /api/nx/posts  DELETE /api/nx/posts/{id}
#  Public:       GET /api/nx/creator/{handle}  GET /api/nx/creator/{handle}/posts
#  Subscribers:  GET /api/nx/subscribers  POST /api/nx/subscribe
#  Earnings:     GET /api/nx/earnings
#  Payouts:      GET/POST /api/nx/payouts
#  Messages:     GET/POST /api/nx/messages
#  Stats:        GET /api/nx/stats
#  Stripe hook:  POST /api/nx/stripe-webhook
# ─────────────────────────────────────────────────────────────────────────────

def _nx_public():
    """Public nexora paths — no auth required."""
    return {
        "/api/nx/register", "/api/nx/login",
        "/api/nx/creator",  # prefix checked below
    }

def _nx_get_creator(request: Request) -> Optional[Dict]:
    """Extract creator from Bearer token. Returns None if missing/invalid."""
    from core.nexora_auth import verify_token
    auth = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip() if auth.startswith("Bearer ") else ""
    return verify_token(token)

def _nx_require_creator(request: Request) -> Dict:
    creator = _nx_get_creator(request)
    if not creator:
        raise HTTPException(status_code=401, detail="Login required")
    return creator


# ── Auth ───────────────────────────────────────────────────────────────────────

class _NxRegisterReq(BaseModel):
    email:    str
    password: str
    name:     str

class _NxLoginReq(BaseModel):
    email:    str
    password: str

@app.post("/api/nx/register")
async def nx_register(req: _NxRegisterReq):
    from core.nexora_db   import init_db
    from core.nexora_auth import register_creator
    init_db()
    result = register_creator(req.email, req.password, req.name)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result

@app.post("/api/nx/login")
async def nx_login(req: _NxLoginReq):
    from core.nexora_db   import init_db
    from core.nexora_auth import login_creator
    init_db()
    result = login_creator(req.email, req.password)
    if "error" in result:
        raise HTTPException(status_code=401, detail=result["error"])
    return result

@app.post("/api/nx/logout")
async def nx_logout(request: Request):
    from core.nexora_auth import revoke_token
    auth  = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    if token:
        revoke_token(token)
    return {"status": "logged_out"}


# ── Creator profile ────────────────────────────────────────────────────────────

@app.get("/api/nx/me")
async def nx_me(request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import get_creator_stats
    stats = get_creator_stats(creator["id"])
    return {**creator, **stats}

class _NxProfileReq(BaseModel):
    name:          Optional[str] = None
    bio:           Optional[str] = None
    avatar:        Optional[str] = None
    price:         Optional[float] = None
    payout_method: Optional[str] = None
    stripe_link:   Optional[str] = None

@app.patch("/api/nx/me")
async def nx_update_profile(req: _NxProfileReq, request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import update_creator_profile, get_creator_by_id
    fields = {k: v for k, v in req.dict().items() if v is not None}
    update_creator_profile(creator["id"], fields)
    return get_creator_by_id(creator["id"])


# ── Posts ──────────────────────────────────────────────────────────────────────

class _NxPostReq(BaseModel):
    title:      str = ""
    body:       str = ""
    access:     str = "subscribers"
    media_urls: List[str] = []

@app.get("/api/nx/posts")
async def nx_list_my_posts(request: Request, limit: int = 50):
    creator = _nx_require_creator(request)
    from core.nexora_db import list_posts
    return {"posts": list_posts(creator["id"], limit=limit)}

@app.post("/api/nx/posts")
async def nx_create_post(req: _NxPostReq, request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import create_post
    post_id = create_post(creator["id"], req.title, req.body, req.access, req.media_urls)
    return {"id": post_id, "status": "created"}

@app.delete("/api/nx/posts/{post_id}")
async def nx_delete_post(post_id: int, request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import delete_post
    delete_post(post_id, creator["id"])
    return {"status": "deleted"}

# Public — fan view of creator + posts
@app.get("/api/nx/creator/{handle}")
async def nx_public_creator(handle: str):
    from core.nexora_db import get_creator_by_handle, get_active_subscriber_count, list_posts
    creator = get_creator_by_handle(handle)
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")
    subs = get_active_subscriber_count(creator["id"])
    free_posts = [p for p in list_posts(creator["id"], limit=20) if p["access"] == "free"]
    return {
        "name":        creator["name"],
        "handle":      creator["handle"],
        "bio":         creator["bio"],
        "avatar":      creator["avatar"],
        "price":       creator["price"],
        "subscribers": subs,
        "free_posts":  free_posts,
    }

@app.get("/api/nx/creator/{handle}/posts")
async def nx_public_posts(handle: str, request: Request):
    """Return posts for a fan — subscribers see all, others only free."""
    from core.nexora_db import (get_creator_by_handle, list_posts, get_conn)
    creator = get_creator_by_handle(handle)
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")
    posts = list_posts(creator["id"], limit=50)
    # Check if the requesting fan has an active subscription
    fan_email = request.query_params.get("fan_email", "")
    is_subscribed = False
    if fan_email:
        conn = get_conn()
        row = conn.execute(
            "SELECT 1 FROM nx_subscribers WHERE creator_id=? AND fan_email=? AND status='active'",
            (creator["id"], fan_email)
        ).fetchone()
        conn.close()
        is_subscribed = bool(row)
    # Filter locked posts
    visible = []
    for p in posts:
        if p["access"] == "free" or is_subscribed:
            visible.append(p)
        else:
            visible.append({**p, "body": "", "media_urls": [], "locked": True})
    return {"posts": visible, "is_subscribed": is_subscribed}


# ── Subscribers ────────────────────────────────────────────────────────────────

@app.get("/api/nx/subscribers")
async def nx_list_subscribers(request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import list_subscribers, get_active_subscriber_count
    subs = list_subscribers(creator["id"])
    return {
        "total":       len(subs),
        "active":      get_active_subscriber_count(creator["id"]),
        "subscribers": subs,
    }

class _NxSubscribeReq(BaseModel):
    creator_handle: str
    fan_email:      str
    fan_name:       str = ""
    price_paid:     float = 0
    stripe_cust:    str = ""

@app.post("/api/nx/subscribe")
async def nx_subscribe(req: _NxSubscribeReq):
    """Called after Stripe checkout completes to record a new fan subscriber."""
    from core.nexora_db import get_creator_by_handle, add_subscriber, record_transaction
    creator = get_creator_by_handle(req.creator_handle)
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")
    add_subscriber(creator["id"], req.fan_email, req.fan_name, req.price_paid, req.stripe_cust)
    if req.price_paid > 0:
        record_transaction(creator["id"], req.price_paid, "subscription", req.fan_email)
    # Also enroll in ConvertKit
    try:
        from core.convertkit import get_convertkit
        get_convertkit().add_subscriber(req.fan_email, req.fan_name, tags=["nexora_subscriber"])
    except Exception:
        pass
    return {"status": "subscribed", "creator": creator["name"]}


# ── Earnings ───────────────────────────────────────────────────────────────────

@app.get("/api/nx/earnings")
async def nx_earnings(request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import get_earnings
    return get_earnings(creator["id"])


# ── Payouts ────────────────────────────────────────────────────────────────────

class _NxPayoutReq(BaseModel):
    amount: float
    method: str = "bank"

@app.post("/api/nx/payouts")
async def nx_request_payout(req: _NxPayoutReq, request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import get_earnings, request_payout
    earnings = get_earnings(creator["id"])
    available = earnings["total"]
    if req.amount < 20:
        raise HTTPException(status_code=400, detail="Minimum payout is $20")
    if req.amount > available:
        raise HTTPException(status_code=400, detail=f"Only ${available:.2f} available")
    result = request_payout(creator["id"], req.amount, req.method)
    return result

@app.get("/api/nx/payouts")
async def nx_list_payouts(request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import list_payouts, get_pending_payout_amount
    return {
        "payouts":  list_payouts(creator["id"]),
        "pending":  get_pending_payout_amount(creator["id"]),
    }


# ── Messages ───────────────────────────────────────────────────────────────────

class _NxMessageReq(BaseModel):
    fan_email: str
    body:      str
    sender:    str = "creator"

@app.get("/api/nx/messages")
async def nx_list_messages(request: Request, fan_email: str = ""):
    creator = _nx_require_creator(request)
    from core.nexora_db import list_messages, mark_messages_read
    msgs = list_messages(creator["id"], fan_email)
    mark_messages_read(creator["id"])
    return {"messages": msgs}

@app.post("/api/nx/messages")
async def nx_send_message(req: _NxMessageReq, request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import send_message
    msg_id = send_message(creator["id"], req.fan_email, req.sender, req.body)
    return {"id": msg_id, "status": "sent"}


# ── Full stats for creator dashboard ──────────────────────────────────────────

@app.get("/api/nx/stats")
async def nx_stats(request: Request):
    creator = _nx_require_creator(request)
    from core.nexora_db import get_creator_stats
    return get_creator_stats(creator["id"])


# ── Stripe webhook — record subscriptions from real payments ──────────────────

@app.post("/api/nx/stripe-webhook")
async def nx_stripe_webhook(request: Request):
    """
    Handle Stripe checkout.session.completed events.
    Expects metadata: {creator_handle, fan_email, fan_name}
    """
    import json as _json
    body = await request.body()
    try:
        event = _json.loads(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event_type = event.get("type", "")
    if event_type in ("checkout.session.completed", "invoice.payment_succeeded"):
        obj      = event.get("data", {}).get("object", {})
        meta     = obj.get("metadata", {})
        handle   = meta.get("creator_handle", "")
        fan_email = (
            meta.get("fan_email")
            or obj.get("customer_email")
            or obj.get("customer_details", {}).get("email", "")
        )
        fan_name  = meta.get("fan_name", "")
        amount    = obj.get("amount_total", 0) / 100  # cents → dollars
        stripe_id = obj.get("id", "")

        if handle and fan_email:
            from core.nexora_db import (get_creator_by_handle, add_subscriber,
                                         record_transaction)
            creator = get_creator_by_handle(handle)
            if creator:
                add_subscriber(creator["id"], fan_email, fan_name, amount, stripe_id)
                record_transaction(creator["id"], amount, "subscription",
                                   fan_email, stripe_id)
                _add_log(f"NEXORA: new subscriber {fan_email} → @{handle} (${amount})", "INFO")

    return {"received": True}


# ── Fan auth endpoints ────────────────────────────────────────────────────────

class _NxFanRegisterReq(BaseModel):
    email:    str
    password: str

class _NxFanLoginReq(BaseModel):
    email:    str
    password: str

@app.post("/api/nx/fan/register")
async def nx_fan_register(req: _NxFanRegisterReq):
    from core.nexora_db   import init_db
    from core.nexora_auth import register_fan
    init_db()
    result = register_fan(req.email, req.password)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result

@app.post("/api/nx/fan/login")
async def nx_fan_login(req: _NxFanLoginReq):
    from core.nexora_db   import init_db
    from core.nexora_auth import login_fan
    init_db()
    result = login_fan(req.email, req.password)
    if "error" in result:
        raise HTTPException(status_code=401, detail=result["error"])
    return result

@app.post("/api/nx/fan/logout")
async def nx_fan_logout(request: Request):
    from core.nexora_db import revoke_fan_token
    auth  = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    if token:
        revoke_fan_token(token)
    return {"ok": True}

@app.get("/api/nx/fan/me")
async def nx_fan_me(request: Request):
    from core.nexora_db import verify_fan_token, get_fan_subscriptions, init_db
    init_db()
    auth  = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    fan_email = verify_fan_token(token)
    if not fan_email:
        raise HTTPException(status_code=401, detail="Not authenticated")
    subs = get_fan_subscriptions(fan_email)
    return {"fan_email": fan_email, "subscriptions": subs}

@app.get("/api/nx/fan/content/{handle}")
async def nx_fan_content(handle: str, request: Request):
    """Return unlocked posts for a subscribed fan."""
    from core.nexora_db import (verify_fan_token, get_creator_by_handle,
                                  get_fan_subscriptions, list_posts, init_db)
    init_db()
    auth  = request.headers.get("Authorization", "")
    token = auth.removeprefix("Bearer ").strip()
    fan_email = verify_fan_token(token) if token else None

    creator = get_creator_by_handle(handle)
    if not creator:
        raise HTTPException(status_code=404, detail="Creator not found")

    posts = list_posts(creator["id"])
    # Check if fan is subscribed
    is_subscribed = False
    if fan_email:
        subs = get_fan_subscriptions(fan_email)
        is_subscribed = any(s["creator_id"] == creator["id"] for s in subs)

    result = []
    for p in posts:
        if p["access"] == "free" or is_subscribed:
            result.append({**p, "locked": False})
        else:
            result.append({"id": p["id"], "title": p["title"], "access": p["access"],
                           "created_at": p["created_at"], "locked": True})
    return {"posts": result, "is_subscribed": is_subscribed, "fan_email": fan_email}


# ─── Week 8: Trending Intelligence API ───────────────────────────────────────

@app.get("/api/trending/summary")
async def trending_summary():
    from core.trending import TrendingEngine
    return TrendingEngine.get().summary()

@app.get("/api/trending/top")
async def trending_top(niche: str = "", limit: int = 10):
    from core.trending import get_top
    return {"trends": get_top(niche, limit), "niche": niche or "all"}

@app.get("/api/trending/best")
async def trending_best(platform: str = "", niche: str = ""):
    from core.trending import get_best_topic
    topic = get_best_topic(platform, niche)
    return topic or {"message": "No trending topics yet — run /api/trending/refresh first"}

@app.get("/api/trending/viral")
async def trending_viral():
    from core.trending import TrendingEngine
    opps = TrendingEngine.get().get_viral_opportunities()
    return {"count": len(opps), "opportunities": opps}

@app.post("/api/trending/refresh")
async def trending_refresh(background_tasks: BackgroundTasks):
    from core.trending import TrendingEngine
    background_tasks.add_task(TrendingEngine.get().refresh)
    return {"status": "refreshing"}


# ─── Week 8: Conversion Analytics API ────────────────────────────────────────

@app.get("/api/conversion/summary")
async def conversion_summary():
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().summary()

@app.get("/api/conversion/dashboard")
async def conversion_dashboard(days: int = 30):
    from core.conversion_analytics import get_dashboard
    return get_dashboard(days)

@app.get("/api/conversion/funnel")
async def conversion_funnel(days: int = 30, platform: str = "", niche: str = ""):
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().funnel(days, platform, niche)

@app.get("/api/conversion/attribution")
async def conversion_attribution(days: int = 30):
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().attribution(days)

@app.get("/api/conversion/cohorts")
async def conversion_cohorts(weeks: int = 8):
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().cohorts(weeks)

@app.get("/api/conversion/ltv")
async def conversion_ltv(days: int = 90):
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().ltv_by_source(days)

@app.get("/api/conversion/content-roi")
async def conversion_content_roi(days: int = 30):
    from core.conversion_analytics import ConversionAnalytics
    return ConversionAnalytics.get().content_roi(days)

class TrackEventRequest(BaseModel):
    event_type: str
    platform: str = ""
    niche: str = ""
    user_id: str = ""
    content_id: str = ""
    value: float = 0.0

@app.post("/api/conversion/track")
async def conversion_track(req: TrackEventRequest):
    from core.conversion_analytics import track
    return track(req.event_type, req.platform, req.niche,
                 req.user_id, req.content_id, req.value)

class ABTestCreateRequest(BaseModel):
    test_id: str
    name: str
    variants: List[str]

@app.post("/api/conversion/ab/create")
async def conversion_ab_create(req: ABTestCreateRequest):
    from core.conversion_analytics import ConversionAnalytics
    test = ConversionAnalytics.get().create_ab_test(req.test_id, req.name, req.variants)
    return test.to_dict()

class ABRecordRequest(BaseModel):
    test_id: str
    variant: str
    event: str
    value: float = 0.0

@app.post("/api/conversion/ab/record")
async def conversion_ab_record(req: ABRecordRequest):
    from core.conversion_analytics import ConversionAnalytics
    ConversionAnalytics.get().record_ab(req.test_id, req.variant, req.event, req.value)
    test = ConversionAnalytics.get().get_ab_test(req.test_id)
    return test or {"error": "test not found"}

@app.get("/api/conversion/ab/{test_id}")
async def conversion_ab_get(test_id: str):
    from core.conversion_analytics import ConversionAnalytics
    test = ConversionAnalytics.get().get_ab_test(test_id)
    if not test:
        raise HTTPException(status_code=404, detail="A/B test not found")
    return test

@app.get("/api/conversion/ab")
async def conversion_ab_list():
    from core.conversion_analytics import ConversionAnalytics
    return {"tests": ConversionAnalytics.get().get_all_ab_tests()}


# ─── Week 8: Autopilot API ────────────────────────────────────────────────────

@app.get("/api/autopilot/status")
async def autopilot_status():
    from core.autopilot import AutopilotEngine
    return AutopilotEngine.get().status()

@app.get("/api/autopilot/summary")
async def autopilot_summary():
    from core.autopilot import AutopilotEngine
    return AutopilotEngine.get().summary()

@app.get("/api/autopilot/log")
async def autopilot_log(limit: int = 50):
    from core.autopilot import AutopilotEngine
    return {"log": AutopilotEngine.get().get_log(limit)}

@app.post("/api/autopilot/enable")
async def autopilot_enable(mode: str = "full"):
    from core.autopilot import AutopilotEngine
    AutopilotEngine.get().enable(mode)
    _add_log(f"Autopilot ENABLED — mode: {mode}", "INFO")
    return {"status": "enabled", "mode": mode}

@app.post("/api/autopilot/disable")
async def autopilot_disable():
    from core.autopilot import AutopilotEngine
    AutopilotEngine.get().disable()
    _add_log("Autopilot DISABLED", "INFO")
    return {"status": "disabled"}

@app.post("/api/autopilot/run-now")
async def autopilot_run_now(background_tasks: BackgroundTasks):
    from core.autopilot import AutopilotEngine
    background_tasks.add_task(AutopilotEngine.get().run_hourly)
    _add_log("Autopilot manual hourly cycle triggered", "INFO")
    return {"status": "running"}

@app.post("/api/autopilot/run-daily")
async def autopilot_run_daily(background_tasks: BackgroundTasks):
    from core.autopilot import AutopilotEngine
    background_tasks.add_task(AutopilotEngine.get().run_daily)
    _add_log("Autopilot manual daily cycle triggered", "INFO")
    return {"status": "running"}

@app.post("/api/autopilot/mode")
async def autopilot_set_mode(mode: str):
    from core.autopilot import AutopilotEngine
    valid = ["full", "content_only", "monitor_only"]
    if mode not in valid:
        raise HTTPException(status_code=400, detail=f"Mode must be one of: {valid}")
    AutopilotEngine.get().set_mode(mode)
    return {"status": "updated", "mode": mode}


# ─── Week 7: Revenue Dashboard API ───────────────────────────────────────────

# RevenueEngine (core/revenue.py) reads the board's ledger by New York day. The
# handlers are plain def: the database reads run in the threadpool.

@app.get("/api/revenue/summary")
def revenue_summary():
    from core.revenue import get_summary
    return get_summary()

@app.get("/api/revenue/dashboard")
def revenue_dashboard():
    from core.revenue import get_dashboard
    return get_dashboard(refresh_live=True)

@app.post("/api/revenue/record")
def revenue_record(request: Request, source: str, label: str, amount: float,
                   idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")):
    """One manual ledger row, as POST /api/money/record: an Idempotency-Key
    header makes a retry safe (the same key again answers from the stored
    entry, with replayed: true); 422 a refused amount, text or key, 409 the
    key was used for another amount, 503 the database is not connected.
    While API_KEY is not set on the server, only an owner session may record;
    anything else is a 503 (_manual_entry_denial)."""
    denied = _manual_entry_denial(request)
    if denied is not None:
        return denied
    from core.board.money import NotRecorded
    from core.revenue import record_revenue
    try:
        result = record_revenue(amount, source, label, idempotency_key=idempotency_key)
    except NotRecorded as e:
        return JSONResponse({"status": "not recorded", "error": e.message}, status_code=e.status)
    out = {"status": "recorded", "source": source, "label": label, "amount": result["amount"],
           "id": result["id"]}
    if result["replayed"]:
        out["replayed"] = True
    return out

@app.get("/api/revenue/report")
def revenue_report():
    from core.revenue import RevenueEngine
    return {"report": RevenueEngine.get().daily_report()}

@app.post("/api/revenue/send-report")
def revenue_send_report():
    """Send the revenue report to Telegram now. The owner's daily message is
    the board's, at 07:00 New York time; this one goes out only when asked.
    {status: 'sent'} only when Telegram accepted it; 503 otherwise."""
    from core.revenue import RevenueEngine, telegram_configured
    if not telegram_configured():
        return JSONResponse({"status": "not sent", "error": "Telegram is not configured"}, status_code=503)
    if not RevenueEngine.get().send_daily_report():
        return JSONResponse({"status": "not sent", "error": "Telegram did not accept the message"},
                            status_code=503)
    return {"status": "sent"}


# ─── Week 7: Content Calendar API ─────────────────────────────────────────────

@app.get("/api/calendar/summary")
async def calendar_summary():
    from core.content_calendar import ContentCalendar
    return ContentCalendar.get().summary()

@app.get("/api/calendar/queue")
async def calendar_queue(platform: str = "", limit: int = 20):
    from core.content_calendar import ContentCalendar
    items = ContentCalendar.get().get_pending(platform)
    return {"total": len(items), "items": [i.to_dict() for i in items[:limit]]}

@app.get("/api/calendar/view")
async def calendar_view():
    from core.content_calendar import ContentCalendar
    cal = ContentCalendar.get()
    return {"calendar": cal._calendar}

class GenerateWeekRequest(BaseModel):
    platforms: List[str] = []
    start_date: str = ""

@app.post("/api/calendar/generate-week")
async def calendar_generate_week(req: GenerateWeekRequest, background_tasks: BackgroundTasks):
    from core.content_calendar import ContentCalendar
    def _run():
        result = ContentCalendar.get().generate_week(
            platforms=req.platforms or None,
            start_date=req.start_date,
        )
        _add_log(f"Calendar generated: {result['days']} days, {result['items_queued']} items", "INFO")
    background_tasks.add_task(_run)
    return {"status": "generating", "platforms": req.platforms or "default"}

class QueuePostRequest(BaseModel):
    platform: str
    topic: str
    content: str = ""
    scheduled_time: str = ""
    content_type: str = "post"

@app.post("/api/calendar/queue")
async def calendar_queue_post(req: QueuePostRequest):
    from core.content_calendar import ContentCalendar
    item = ContentCalendar.get().add(
        req.platform, req.topic, req.content,
        req.scheduled_time, req.content_type,
    )
    _add_log(f"Queued: {req.platform} — {req.topic[:40]}", "INFO")
    return item.to_dict()

@app.delete("/api/calendar/queue/{item_id}")
async def calendar_remove(item_id: str):
    from core.content_calendar import ContentCalendar
    removed = ContentCalendar.get().remove(item_id)
    return {"removed": removed, "id": item_id}

@app.post("/api/calendar/process-due")
async def calendar_process_due(background_tasks: BackgroundTasks):
    from core.content_calendar import ContentCalendar
    def _run():
        results = ContentCalendar.get().process_due()
        _add_log(f"Processed {len(results)} due queue items", "INFO")
    background_tasks.add_task(_run)
    return {"status": "processing"}


# ─── Week 7: Lead Capture API ─────────────────────────────────────────────────

@app.get("/api/leads/summary")
async def leads_summary():
    from core.lead_capture import LeadCaptureEngine
    return LeadCaptureEngine.get().summary()

@app.get("/api/leads/all")
async def leads_all(limit: int = 50):
    from core.lead_capture import LeadCaptureEngine
    leads = LeadCaptureEngine.get().get_all(limit)
    return {"total": len(leads), "leads": leads}

class LeadCaptureRequest(BaseModel):
    contact: str       # email or phone
    name: str = ""
    source: str = "landing_page"
    platform: str = ""
    user_id: str = ""
    niche: str = "general"

@app.post("/api/leads/capture")
async def leads_capture(req: LeadCaptureRequest, background_tasks: BackgroundTasks):
    from core.lead_capture import LeadCaptureEngine
    def _run():
        LeadCaptureEngine.get().capture(
            req.contact, req.name, req.source,
            req.platform, req.user_id, niche=req.niche,
        )
        _add_log(f"Lead captured: {req.contact} via {req.source}", "INFO")
    background_tasks.add_task(_run)
    return {"status": "capturing", "contact": req.contact}

@app.post("/api/leads/capture-sync")
async def leads_capture_sync(req: LeadCaptureRequest):
    from core.lead_capture import LeadCaptureEngine
    result = LeadCaptureEngine.get().capture(
        req.contact, req.name, req.source,
        req.platform, req.user_id, niche=req.niche,
    )
    _add_log(f"Lead captured: {req.contact} via {req.source}", "INFO")
    return result

class OptinCheckRequest(BaseModel):
    message: str
    platform: str = ""
    user_id: str = ""
    handle: str = ""

@app.post("/api/leads/check-optin")
async def leads_check_optin(req: OptinCheckRequest):
    from core.lead_capture import LeadCaptureEngine
    engine = LeadCaptureEngine.get()
    triggered = engine.detect_optin(req.message)
    result = {"triggered": triggered}
    if triggered and req.platform and req.user_id:
        result = engine.handle_optin_message(
            req.platform, req.user_id, req.message, req.handle
        )
    return result

@app.post("/api/leads/re-engage")
async def leads_re_engage(background_tasks: BackgroundTasks):
    from core.lead_capture import LeadCaptureEngine
    background_tasks.add_task(LeadCaptureEngine.get().re_engage_cold_leads)
    return {"status": "re-engaging"}


# ─── Week 6: Content Repurposer API ──────────────────────────────────────────

class RepurposeRequest(BaseModel):
    content: str = ""
    title: str = ""
    topic: str = ""
    niche: str = "general"
    formats: List[str] = []

@app.post("/api/repurpose/content")
async def repurpose_content_v2(req: RepurposeRequest, background_tasks: BackgroundTasks):
    from core.repurpose import repurpose, repurpose_topic
    if not req.content and not req.topic:
        raise HTTPException(status_code=400, detail="Provide 'content' or 'topic'")
    def _run():
        if req.content:
            result = repurpose(req.content, title=req.title,
                               formats=req.formats or None)
        else:
            result = repurpose_topic(req.topic, niche=req.niche,
                                     formats=req.formats or None)
        _add_log(f"Repurposed: {result.get('title','')[:50]} → {len(result.get('formats',{}))} formats", "INFO")
    background_tasks.add_task(_run)
    return {"status": "repurposing", "topic": req.topic or req.title,
            "formats_requested": req.formats or "all"}

@app.post("/api/repurpose/topic")
async def repurpose_from_topic(req: RepurposeRequest):
    """Synchronous version — returns all formats in one response."""
    from core.repurpose import repurpose_topic, repurpose
    if not req.topic and not req.content:
        raise HTTPException(status_code=400, detail="Provide 'topic' or 'content'")
    if req.content:
        result = repurpose(req.content, title=req.title, formats=req.formats or None)
    else:
        result = repurpose_topic(req.topic, niche=req.niche, formats=req.formats or None)
    _add_log(f"Repurposed sync: {result.get('title','')[:50]}", "INFO")
    return result

@app.get("/api/repurpose/formats")
async def repurpose_formats():
    from core.repurpose import FORMATS
    return {"formats": list(FORMATS.keys()), "count": len(FORMATS)}


# ─── Week 6: SEO Autopilot API ────────────────────────────────────────────────

@app.get("/api/seo/summary")
async def seo_summary():
    from core.seo import summary
    return summary()

class SEOScoreRequest(BaseModel):
    content: str
    keyword: str = ""

@app.post("/api/seo/score")
async def seo_score(req: SEOScoreRequest):
    from core.seo import score_content
    return score_content(req.content, req.keyword)

class SEOOptimizeRequest(BaseModel):
    content: str
    keyword: str
    title: str = ""

@app.post("/api/seo/optimize")
async def seo_optimize(req: SEOOptimizeRequest):
    from core.seo import optimize_content
    return optimize_content(req.content, req.keyword, req.title)

class SEOResearchRequest(BaseModel):
    topic: str
    niche: str = "general"
    count: int = 10

@app.post("/api/seo/research")
async def seo_research(req: SEOResearchRequest):
    from core.seo import research_keywords
    return research_keywords(req.topic, req.niche, req.count)

@app.get("/api/seo/quick-wins")
async def seo_quick_wins(niche: str = "general"):
    from core.seo import get_quick_wins
    wins = get_quick_wins(niche)
    return {"niche": niche, "quick_wins": wins, "count": len(wins)}

@app.get("/api/seo/gsc")
async def seo_gsc(days: int = 28):
    from core.seo import get_gsc_insights
    return get_gsc_insights(days)

class SEOGenerateRequest(BaseModel):
    keyword: str
    niche: str = "general"

@app.post("/api/seo/generate")
async def seo_generate(req: SEOGenerateRequest, background_tasks: BackgroundTasks):
    from core.seo import generate_seo_content
    def _run():
        result = generate_seo_content(req.keyword, req.niche)
        _add_log(f"SEO content generated: '{req.keyword}' — score {result.get('seo_score')}", "INFO")
    background_tasks.add_task(_run)
    return {"status": "generating", "keyword": req.keyword}

@app.post("/api/seo/rank")
async def seo_rank(keyword: str, position: float, impressions: int = 0, clicks: int = 0):
    from core.seo import update_ranking
    update_ranking(keyword, position, impressions, clicks)
    return {"status": "recorded", "keyword": keyword, "position": position}


# ─── Week 6: Performance Dashboard API ───────────────────────────────────────

@app.get("/api/performance/summary")
async def performance_summary_v2():
    from core.performance import get_summary
    return get_summary()

@app.get("/api/performance/dashboard")
async def performance_dashboard_v2():
    from core.performance import get_dashboard
    return get_dashboard()

@app.post("/api/performance/refresh-full")
async def performance_refresh_full(background_tasks: BackgroundTasks):
    from core.performance import refresh_performance, get_dashboard
    def _run():
        refresh_performance()
        get_dashboard()
    background_tasks.add_task(_run)
    return {"status": "refreshing"}

@app.get("/api/performance/topics")
async def performance_topics_v2():
    from core.performance import _load_json, PERF_FILE
    perf = _load_json(PERF_FILE, {})
    topics = sorted(perf.get("topics", {}).items(), key=lambda x: x[1], reverse=True)
    return {"topics": [{"topic": t, "score": round(s, 1)} for t, s in topics[:20]]}


# ─── Week 5: Personality Engine API ──────────────────────────────────────────

@app.get("/api/personality/summary")
async def personality_summary():
    from core.personality import PersonalityEngine
    return PersonalityEngine.get().summary()

@app.get("/api/personality/prompt")
async def personality_prompt(platform: str = "twitter", topic: str = ""):
    from core.personality import PersonalityEngine
    return {
        "platform": platform,
        "topic": topic,
        "prompt": PersonalityEngine.get().get_full_prompt(platform, topic),
    }

@app.get("/api/personality/platforms")
async def personality_platforms():
    from core.personality import PLATFORM_TONES
    return {"platforms": list(PLATFORM_TONES.keys()),
            "tones": {k: {"style": v["style"], "format": v["format"]}
                      for k, v in PLATFORM_TONES.items()}}

class PersonalityStateRequest(BaseModel):
    state: str

@app.post("/api/personality/state")
async def personality_set_state(req: PersonalityStateRequest):
    from core.personality import PersonalityEngine, EMOTIONAL_STATES
    if req.state not in EMOTIONAL_STATES:
        raise HTTPException(status_code=400,
            detail=f"Invalid state. Choose: {', '.join(EMOTIONAL_STATES.keys())}")
    PersonalityEngine.get().set_emotional_state(req.state)
    return {"status": "updated", "state": req.state}

class StyleOverrideRequest(BaseModel):
    platform: str
    instruction: str

@app.post("/api/personality/override")
async def personality_override(req: StyleOverrideRequest):
    from core.personality import PersonalityEngine
    PersonalityEngine.get().set_style_override(req.platform, req.instruction)
    return {"status": "saved", "platform": req.platform}

@app.post("/api/personality/performance")
async def personality_perf(platform: str, score: float):
    from core.personality import PersonalityEngine
    PersonalityEngine.get().update_platform_performance(platform, score)
    return {"status": "recorded", "platform": platform, "score": score}


# ─── Week 5: People Memory API ───────────────────────────────────────────────

@app.get("/api/people/summary")
async def people_summary():
    from core.people_memory import PeopleMemory
    return PeopleMemory.get().summary()

@app.get("/api/people/all")
async def people_all(platform: str = "", limit: int = 50):
    from core.people_memory import PeopleMemory
    people = PeopleMemory.get().get_all(platform)
    return {"total": len(people), "people": people[:limit]}

@app.get("/api/people/vip")
async def people_vip():
    from core.people_memory import PeopleMemory
    vips = PeopleMemory.get().get_vip_list()
    return {"total": len(vips), "vips": vips}

@app.get("/api/people/hot-leads")
async def people_hot():
    from core.people_memory import PeopleMemory
    leads = PeopleMemory.get().get_hot_leads()
    return {"total": len(leads), "leads": leads}

@app.get("/api/people/cold-leads")
async def people_cold():
    from core.people_memory import PeopleMemory
    leads = PeopleMemory.get().get_cold_leads()
    return {"total": len(leads), "leads": leads}

@app.get("/api/people/customers")
async def people_customers():
    from core.people_memory import PeopleMemory
    customers = PeopleMemory.get().get_customers()
    return {"total": len(customers), "customers": customers}

@app.get("/api/people/search")
async def people_search(q: str):
    from core.people_memory import PeopleMemory
    results = PeopleMemory.get().search(q)
    return {"query": q, "results": results}

@app.get("/api/people/person")
async def people_person(platform: str, user_id: str):
    from core.people_memory import PeopleMemory
    person = PeopleMemory.get().get_person(platform, user_id)
    if not person:
        raise HTTPException(status_code=404, detail="Person not found")
    return person

@app.get("/api/people/context")
async def people_context(platform: str, user_id: str):
    from core.people_memory import PeopleMemory
    return {
        "platform": platform,
        "user_id": user_id,
        "context": PeopleMemory.get().get_relationship_prompt(platform, user_id),
    }

class RememberRequest(BaseModel):
    platform: str
    user_id: str
    message: str
    direction: str = "inbound"
    intent: str = ""
    topic: str = ""
    handle: str = ""
    sentiment_delta: float = 0.0

@app.post("/api/people/remember")
async def people_remember(req: RememberRequest):
    from core.people_memory import PeopleMemory
    p = PeopleMemory.get().remember(
        req.platform, req.user_id, req.message,
        direction=req.direction, intent=req.intent,
        topic=req.topic, handle=req.handle,
        sentiment_delta=req.sentiment_delta,
    )
    return {"status": "remembered", "uid": p.uid, "stage": p.purchase_stage,
            "interactions": p.interaction_count}

class TagRequest(BaseModel):
    platform: str
    user_id: str
    tag: str

@app.post("/api/people/tag")
async def people_tag(req: TagRequest):
    from core.people_memory import PeopleMemory
    PeopleMemory.get().add_tag(req.platform, req.user_id, req.tag)
    return {"status": "tagged", "tag": req.tag}

class ConvertRequest(BaseModel):
    platform: str
    user_id: str

@app.post("/api/people/convert")
async def people_convert(req: ConvertRequest):
    from core.people_memory import PeopleMemory
    PeopleMemory.get().mark_converted(req.platform, req.user_id)
    return {"status": "marked_converted"}


# ─── Week 5: Goal Tracker API ─────────────────────────────────────────────────

@app.get("/api/goals/summary")
async def goals_summary():
    from core.goal_tracker import GoalTracker
    return GoalTracker.get().summary()

@app.get("/api/goals/report")
async def goals_report():
    from core.goal_tracker import GoalTracker
    return {"report": GoalTracker.get().daily_report()}

@app.get("/api/goals/priority")
async def goals_priority():
    from core.goal_tracker import GoalTracker
    g = GoalTracker.get().get_priority_goal()
    return g.to_dict() if g else {"message": "All goals achieved!"}

@app.get("/api/goals/lagging")
async def goals_lagging(threshold: float = 50.0):
    from core.goal_tracker import GoalTracker
    lagging = GoalTracker.get().get_lagging_goals(threshold)
    return {"threshold_pct": threshold, "lagging": [g.to_dict() for g in lagging]}

@app.get("/api/goals/prompt")
async def goals_prompt(platform: str = "", topic: str = ""):
    from core.goal_tracker import GoalTracker
    gt = GoalTracker.get()
    return {
        "goal_prompt": gt.get_goal_prompt(),
        "content_directive": gt.get_content_directive(platform, topic),
    }

class GoalUpdateRequest(BaseModel):
    goal_key: str
    value: float

@app.post("/api/goals/update")
async def goals_update(req: GoalUpdateRequest):
    from core.goal_tracker import GoalTracker
    GoalTracker.get().update(req.goal_key, req.value)
    g = GoalTracker.get()._goals.get(req.goal_key)
    return {"status": "updated", "goal": req.goal_key,
            "progress_pct": g.progress_pct if g else None}

class GoalIncrementRequest(BaseModel):
    goal_key: str
    amount: int = 1

@app.post("/api/goals/increment")
async def goals_increment(req: GoalIncrementRequest):
    from core.goal_tracker import GoalTracker
    GoalTracker.get().increment(req.goal_key, req.amount)
    g = GoalTracker.get()._goals.get(req.goal_key)
    return {"status": "incremented", "goal": req.goal_key,
            "new_value": g.current if g else None,
            "progress_pct": g.progress_pct if g else None}

class GoalTargetRequest(BaseModel):
    goal_key: str
    target: float

@app.post("/api/goals/set-target")
async def goals_set_target(req: GoalTargetRequest):
    from core.goal_tracker import GoalTracker
    GoalTracker.get().set_target(req.goal_key, req.target)
    return {"status": "updated", "goal": req.goal_key, "new_target": req.target}

@app.post("/api/goals/send-report")
async def goals_send_report():
    from core.goal_tracker import GoalTracker
    GoalTracker.get().send_daily_report()
    return {"status": "sent"}

@app.post("/api/goals/reset-monthly")
async def goals_reset_monthly():
    from core.goal_tracker import GoalTracker
    GoalTracker.get().reset_monthly_goals()
    return {"status": "monthly_goals_reset"}


# ══════════════════════════════════════════════════════════════════════════════
# ─── ETSY ────────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════

_ETSY_BASE          = "https://openapi.etsy.com/v3"
_ETSY_TOKEN_FILE    = Path(os.getenv("RAILWAY_VOLUME_PATH", "/var/data")) / "etsy_token.json"
_etsy_pkce_store: dict = {}

def _etsy_save_token(data: dict):
    try:
        _ETSY_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        _ETSY_TOKEN_FILE.write_text(json.dumps(data))
    except Exception as e:
        logger.warning(f"Failed to save Etsy token: {e}")

def _etsy_load_token() -> dict:
    try:
        if _ETSY_TOKEN_FILE.exists():
            return json.loads(_ETSY_TOKEN_FILE.read_text())
    except Exception as e:
        logger.warning(f"Failed to load Etsy token: {e}")
    return {}

def _etsy_access_token() -> str:
    """Return valid Etsy access token, refreshing if needed."""
    tok_data = _etsy_load_token()
    if not tok_data: return os.getenv("ETSY_ACCESS_TOKEN", "")
    # Check expiry
    if tok_data.get("expires_at", 0) < time.time() + 60:
        # Refresh
        rt = tok_data.get("refresh_token", "") or os.getenv("ETSY_REFRESH_TOKEN", "")
        kid = os.getenv("ETSY_KEYSTRING", "")
        if rt and kid:
            try:
                import requests as _rc
                r = _rc.post("https://api.etsy.com/v3/public/oauth/token", data={
                    "grant_type": "refresh_token",
                    "client_id":  kid,
                    "refresh_token": rt,
                }, timeout=15)
                if r.status_code == 200:
                    new_data = r.json()
                    new_data["expires_at"] = time.time() + new_data.get("expires_in", 3600)
                    new_data.setdefault("refresh_token", rt)
                    _etsy_save_token(new_data)
                    return new_data["access_token"]
            except Exception as e:
                logger.warning(f"Etsy token refresh failed: {e}")
    return tok_data.get("access_token", os.getenv("ETSY_ACCESS_TOKEN", ""))

def _etsy_headers() -> dict:
    tok = _etsy_access_token()
    kid = os.getenv("ETSY_KEYSTRING", "")
    return {"Authorization": f"Bearer {tok}", "x-api-key": kid}

_PUBLIC_PATHS.add("/api/etsy/oauth-callback")
_PUBLIC_PATHS.add("/api/etsy/oauth-url")

@app.get("/api/etsy/oauth-url")
async def etsy_oauth_url(request: Request):
    """
    Generate Etsy OAuth2 PKCE authorization URL.
    Always uses RAILWAY_PUBLIC_URL as redirect so the callback always hits
    the production server — no in-memory state required across machines.
    PKCE verifier is encoded inside the state parameter (stateless PKCE).
    """
    import urllib.parse, secrets, hashlib, base64 as _b64
    kid = os.getenv("ETSY_KEYSTRING", "")
    if not kid:
        return {"error": "ETSY_KEYSTRING not set in .env"}

    # Always use Railway URL so redirect works regardless of which server
    # the browser hits when generating the URL (local dev or Railway)
    railway_url = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    if not railway_url:
        host = request.headers.get("host", "localhost:8080")
        scheme = "https" if not host.startswith("localhost") and not host.startswith("127") else "http"
        railway_url = f"{scheme}://{host}"
    redirect_uri = railway_url + "/api/etsy/oauth-callback"

    # Stateless PKCE: embed verifier in state so no server-side store needed.
    # state = "{nonce}.{base64url(verifier)}"  — callback splits on first "."
    code_verifier  = secrets.token_urlsafe(64)
    nonce          = secrets.token_urlsafe(8)
    state          = nonce + "." + _b64.urlsafe_b64encode(code_verifier.encode()).rstrip(b"=").decode()
    code_challenge = _b64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()

    params = {
        "response_type":         "code",
        "client_id":             kid,
        "redirect_uri":          redirect_uri,
        "scope":                 "listings_r listings_w listings_d shops_r transactions_r",
        "state":                 state,
        "code_challenge":        code_challenge,
        "code_challenge_method": "S256",
    }
    url = "https://www.etsy.com/oauth/connect?" + urllib.parse.urlencode(params)
    return {"url": url, "redirect_uri": redirect_uri}


@app.get("/api/etsy/oauth-callback")
async def etsy_oauth_callback(request: Request, code: str = "", error: str = "", state: str = ""):
    import base64 as _b64
    if error:
        return HTMLResponse(f"""<html><body style='background:#0d0f14;color:#ff6060;font-family:monospace;
            display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>
            <div style='text-align:center;padding:40px;background:#13161d;border:1px solid #ff606044;border-radius:16px'>
            <div style='font-size:40px'>❌</div>
            <div style='font-size:16px;margin-top:12px'>Etsy error: {error}</div>
            <div style='font-size:11px;color:#8891a8;margin-top:8px'>Close this tab and try again from the dashboard.</div>
            </div></body></html>""")
    if not code:
        return HTMLResponse("<h2 style='color:red'>No code received from Etsy</h2>")
    if not state or "." not in state:
        return HTMLResponse("<h2 style='color:red'>Invalid state — please reconnect from the dashboard.</h2>")

    # Extract verifier from stateless PKCE state
    try:
        verifier_b64 = state.split(".", 1)[1]
        # Re-add padding
        pad = 4 - len(verifier_b64) % 4
        code_verifier = _b64.urlsafe_b64decode(verifier_b64 + "=" * (pad % 4)).decode()
    except Exception:
        return HTMLResponse("<h2 style='color:red'>Could not decode state — please reconnect.</h2>")

    railway_url  = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    if not railway_url:
        host   = request.headers.get("host", "")
        scheme = "https" if not host.startswith("localhost") and not host.startswith("127") else "http"
        railway_url = f"{scheme}://{host}"
    redirect_uri = railway_url + "/api/etsy/oauth-callback"

    try:
        import requests as _rc
        kid = os.getenv("ETSY_KEYSTRING", "")
        r = _rc.post("https://api.etsy.com/v3/public/oauth/token", data={
            "grant_type":    "authorization_code",
            "client_id":     kid,
            "redirect_uri":  redirect_uri,
            "code":          code,
            "code_verifier": code_verifier,
        }, timeout=15)
        if r.status_code != 200:
            return HTMLResponse(f"""<html><body style='background:#0d0f14;color:#ff6060;font-family:monospace;
                display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>
                <div style='text-align:center;padding:40px;background:#13161d;border:1px solid #ff606044;border-radius:16px'>
                <div style='font-size:40px'>❌</div>
                <div style='font-size:14px;margin-top:12px'>Token exchange failed ({r.status_code})</div>
                <div style='font-size:11px;color:#8891a8;margin-top:8px;max-width:400px'>{r.text[:300]}</div>
                <div style='font-size:11px;color:#8891a8;margin-top:8px'>Redirect URI used: {redirect_uri}</div>
                </div></body></html>""")
        data = r.json()
        data["expires_at"] = time.time() + data.get("expires_in", 3600)
        _etsy_save_token(data)
        _add_log("✅ Etsy OAuth connected successfully", "INFO")
        return HTMLResponse("""
        <html><body style='background:#0d0f14;color:#00ff88;font-family:monospace;
              display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>
        <div style='text-align:center;padding:40px;background:#13161d;border:1px solid #00ff8844;border-radius:16px'>
          <div style='font-size:40px;margin-bottom:16px'>✅</div>
          <div style='font-size:18px;font-weight:700;color:#f0a500;margin-bottom:8px'>Etsy Connected!</div>
          <div style='font-size:12px;color:#8891a8;margin-bottom:20px'>You can close this tab and return to the dashboard.</div>
          <script>if(window.opener){window.opener.postMessage('etsy_connected','*');setTimeout(()=>window.close(),1500);}else{setTimeout(()=>{window.location.href='/';},2000);}</script>
        </div></body></html>""")
    except Exception as e:
        return HTMLResponse(f"<h2 style='color:red'>Error: {e}</h2>")


@app.get("/api/etsy/status")
async def etsy_status():
    """Validate Etsy token, return shop info + listing summary."""
    tok = _etsy_access_token()
    if not tok:
        return {"connected": False, "error": "Not connected — click Connect Etsy to authorize"}
    try:
        import requests as _rc
        # Get current user
        ur = _rc.get(f"{_ETSY_BASE}/application/users/me", headers=_etsy_headers(), timeout=10)
        if ur.status_code == 401:
            return {"connected": False, "error": "Etsy token expired — reconnect"}
        if ur.status_code != 200:
            return {"connected": False, "error": f"Etsy error {ur.status_code}"}
        user = ur.json()
        user_id = user.get("user_id", "")

        # Get shop
        shop_id = os.getenv("ETSY_SHOP_ID", "")
        shop = {}
        listings = []
        revenue  = 0.0
        if shop_id:
            sr = _rc.get(f"{_ETSY_BASE}/application/shops/{shop_id}", headers=_etsy_headers(), timeout=10)
            if sr.status_code == 200: shop = sr.json()
            # Active listings
            lr = _rc.get(f"{_ETSY_BASE}/application/shops/{shop_id}/listings/active",
                         headers=_etsy_headers(), params={"limit": 50}, timeout=10)
            if lr.status_code == 200:
                listings = lr.json().get("results", [])
            # Receipts (sales)
            rr = _rc.get(f"{_ETSY_BASE}/application/shops/{shop_id}/receipts",
                         headers=_etsy_headers(), params={"limit": 25}, timeout=10)
            if rr.status_code == 200:
                receipts = rr.json().get("results", [])
                revenue = sum(
                    float(r.get("grandtotal", {}).get("amount", 0)) / 100
                    for r in receipts
                )
        else:
            # Auto-discover shop from user
            shops_r = _rc.get(f"{_ETSY_BASE}/application/users/{user_id}/shops",
                               headers=_etsy_headers(), timeout=10)
            if shops_r.status_code == 200:
                shops = shops_r.json().get("results", [])
                if shops:
                    shop    = shops[0]
                    shop_id = str(shop.get("shop_id", ""))

        return {
            "connected":       True,
            "user_id":         str(user_id),
            "shop_id":         shop_id,
            "shop_name":       shop.get("shop_name", ""),
            "shop_url":        f"https://www.etsy.com/shop/{shop.get('shop_name','')}",
            "listings_count":  len(listings),
            "total_revenue":   round(revenue, 2),
            "listings": [
                {
                    "id":          str(l.get("listing_id", "")),
                    "title":       l.get("title", ""),
                    "price":       float(l.get("price", {}).get("amount", 0)) / 100,
                    "currency":    l.get("price", {}).get("currency_code", "USD"),
                    "quantity":    l.get("quantity", 0),
                    "state":       l.get("state", ""),
                    "url":         l.get("url", ""),
                    "views":       l.get("views", 0),
                    "image":       ((l.get("images") or [{}])[0]).get("url_570xN", ""),
                }
                for l in listings
            ],
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}


@app.post("/api/etsy/listing")
async def etsy_create_listing(req: dict):
    """
    Create a new Etsy digital listing.
    Body: {title, description, price, quantity, tags (list), type ('download'|'made_to_order')}
    Note: After creating, you must upload the digital file via Etsy dashboard.
    """
    tok = _etsy_access_token()
    if not tok:
        return {"error": "Etsy not connected — authorize first"}
    shop_id = os.getenv("ETSY_SHOP_ID", "")
    if not shop_id:
        # Try to get it from status
        st = await etsy_status()
        shop_id = st.get("shop_id", "")
    if not shop_id:
        return {"error": "ETSY_SHOP_ID not set — add it to .env after connecting"}
    try:
        import requests as _rc
        price_cents = int(float(req.get("price", 0)) * 100)
        tags = req.get("tags", [])[:13]  # Etsy max 13 tags
        payload = {
            "title":             req.get("title", "WheellsVerse Digital Download"),
            "description":       req.get("description", ""),
            "price":             price_cents,
            "quantity":          req.get("quantity", 999),
            "who_made":          "i_did",
            "when_made":         "made_to_order",
            "taxonomy_id":       6206,  # Art & Collectibles > Digital Prints
            "type":              "download",
            "shipping_profile_id": None,
            "state":             "draft",
            "tags":              tags,
            "is_digital":        True,
            "file_data":         "",
        }
        r = _rc.post(
            f"{_ETSY_BASE}/application/shops/{shop_id}/listings",
            headers={**_etsy_headers(), "Content-Type": "application/json"},
            json=payload, timeout=15,
        )
        if r.status_code not in (200, 201):
            return {"error": f"Etsy {r.status_code}: {r.text[:300]}"}
        data = r.json()
        _add_log(f"Etsy listing created: {payload['title']}", "INFO")
        return {
            "id":    str(data.get("listing_id", "")),
            "title": data.get("title", ""),
            "url":   data.get("url", ""),
            "state": data.get("state", ""),
        }
    except Exception as e:
        return {"error": str(e)}


@app.delete("/api/etsy/listing/{listing_id}")
async def etsy_delete_listing(listing_id: str):
    """Delete an Etsy listing."""
    tok = _etsy_access_token()
    if not tok: return {"error": "Etsy not connected"}
    shop_id = os.getenv("ETSY_SHOP_ID", "")
    if not shop_id: return {"error": "ETSY_SHOP_ID not set"}
    try:
        import requests as _rc
        r = _rc.delete(f"{_ETSY_BASE}/application/shops/{shop_id}/listings/{listing_id}",
                       headers=_etsy_headers(), timeout=15)
        if r.status_code not in (200, 204):
            return {"error": f"Etsy {r.status_code}: {r.text[:200]}"}
        _add_log(f"Etsy listing deleted: {listing_id}", "INFO")
        return {"deleted": True}
    except Exception as e:
        return {"error": str(e)}


# ══════════════════════════════════════════════════════════════════════════════
# ─── GUMROAD ─────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════

_GUMROAD_BASE = "https://api.gumroad.com/v2"

def _gumroad_token() -> str:
    return os.getenv("GUMROAD_ACCESS_TOKEN", "")

def _gumroad_headers() -> dict:
    return {"Authorization": f"Bearer {_gumroad_token()}"}


@app.get("/api/gumroad/status")
async def gumroad_status():
    """Validate token, return user info + product + sales summary."""
    tok = _gumroad_token()
    if not tok:
        return {"connected": False, "error": "GUMROAD_ACCESS_TOKEN not set in .env"}
    try:
        import requests as _rc
        # Gumroad: GET /user returns current user
        ur = _rc.get(f"{_GUMROAD_BASE}/user", headers=_gumroad_headers(), timeout=10)
        if ur.status_code == 401:
            return {"connected": False, "error": "Invalid Gumroad token — check GUMROAD_ACCESS_TOKEN"}
        if ur.status_code != 200:
            return {"connected": False, "error": f"Gumroad error {ur.status_code}"}
        user = ur.json().get("user", {})

        # Products
        pr = _rc.get(f"{_GUMROAD_BASE}/products", headers=_gumroad_headers(), timeout=10)
        products = pr.json().get("products", []) if pr.status_code == 200 else []

        # Sales summary
        sr = _rc.get(f"{_GUMROAD_BASE}/sales", headers=_gumroad_headers(), timeout=10)
        sales_raw = sr.json().get("sales", []) if sr.status_code == 200 else []
        total_revenue = sum(float(s.get("price", 0)) / 100 for s in sales_raw)

        return {
            "connected":     True,
            "name":          user.get("name", ""),
            "email":         user.get("email", ""),
            "bio":           user.get("bio", ""),
            "profile_url":   user.get("profile_url", ""),
            "products_count": len(products),
            "sales_count":   len(sales_raw),
            "total_revenue": round(total_revenue, 2),
            "products": [
                {
                    "id":           p.get("id", ""),
                    "name":         p.get("name", ""),
                    "price":        p.get("price", 0),
                    "currency":     p.get("currency", "usd"),
                    "sales_count":  p.get("sales_count", 0),
                    "published":    p.get("published", False),
                    "url":          p.get("short_url", ""),
                    "description":  (p.get("description", "") or "")[:120],
                    "product_type": p.get("product_type", "digital"),
                    "cover_url":    (p.get("thumbnail_url") or ""),
                }
                for p in products
            ],
            "recent_sales": [
                {
                    "id":            s.get("id", ""),
                    "product_name":  s.get("product_name", ""),
                    "price":         round(float(s.get("price", 0)) / 100, 2),
                    "email":         s.get("email", ""),
                    "created_at":    s.get("created_at", ""),
                    "country":       s.get("country", ""),
                }
                for s in sales_raw[:20]
            ],
        }
    except Exception as e:
        return {"connected": False, "error": str(e)}


@app.post("/api/gumroad/product")
async def gumroad_create_product(req: dict):
    """
    Create a new Gumroad product.
    Body: {name, price_cents, description, url (optional file URL), category}
    """
    tok = _gumroad_token()
    if not tok:
        return {"error": "GUMROAD_ACCESS_TOKEN not set"}
    try:
        import requests as _rc
        payload = {
            "name":        req.get("name", "WheellsVerse Product"),
            "price":       int(req.get("price_cents", 0)),
            "description": req.get("description", ""),
            "published":   req.get("published", False),
        }
        if req.get("url"):
            payload["url"] = req["url"]
        r = _rc.post(f"{_GUMROAD_BASE}/products", headers=_gumroad_headers(), data=payload, timeout=15)
        if r.status_code not in (200, 201):
            return {"error": f"Gumroad {r.status_code}: {r.text[:200]}"}
        p = r.json().get("product", {})
        _add_log(f"Gumroad product created: {payload['name']}", "INFO")
        return {
            "id":        p.get("id", ""),
            "name":      p.get("name", ""),
            "short_url": p.get("short_url", ""),
            "price":     p.get("price", 0),
            "published": p.get("published", False),
        }
    except Exception as e:
        return {"error": str(e)}


@app.put("/api/gumroad/product/{product_id}")
async def gumroad_update_product(product_id: str, req: dict):
    """Update name, price, description, or published state."""
    tok = _gumroad_token()
    if not tok:
        return {"error": "GUMROAD_ACCESS_TOKEN not set"}
    try:
        import requests as _rc
        payload = {}
        if "name"        in req: payload["name"]        = req["name"]
        if "price_cents" in req: payload["price"]       = int(req["price_cents"])
        if "description" in req: payload["description"] = req["description"]
        if "published"   in req: payload["published"]   = req["published"]
        r = _rc.put(f"{_GUMROAD_BASE}/products/{product_id}", headers=_gumroad_headers(), data=payload, timeout=15)
        if r.status_code != 200:
            return {"error": f"Gumroad {r.status_code}: {r.text[:200]}"}
        p = r.json().get("product", {})
        _add_log(f"Gumroad product updated: {product_id}", "INFO")
        return {"id": p.get("id"), "name": p.get("name"), "published": p.get("published")}
    except Exception as e:
        return {"error": str(e)}


@app.delete("/api/gumroad/product/{product_id}")
async def gumroad_delete_product(product_id: str):
    """Permanently delete a Gumroad product."""
    tok = _gumroad_token()
    if not tok:
        return {"error": "GUMROAD_ACCESS_TOKEN not set"}
    try:
        import requests as _rc
        r = _rc.delete(f"{_GUMROAD_BASE}/products/{product_id}", headers=_gumroad_headers(), timeout=15)
        if r.status_code != 200:
            return {"error": f"Gumroad {r.status_code}: {r.text[:200]}"}
        _add_log(f"Gumroad product deleted: {product_id}", "INFO")
        return {"deleted": True}
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/gumroad/product/{product_id}/toggle")
async def gumroad_toggle_product(product_id: str, req: dict):
    """Enable or disable (publish/unpublish) a product. Body: {published: bool}"""
    tok = _gumroad_token()
    if not tok:
        return {"error": "GUMROAD_ACCESS_TOKEN not set"}
    try:
        import requests as _rc
        published = req.get("published", True)
        endpoint = "enable" if published else "disable"
        r = _rc.put(f"{_GUMROAD_BASE}/products/{product_id}/{endpoint}",
                    headers=_gumroad_headers(), timeout=15)
        if r.status_code != 200:
            return {"error": f"Gumroad {r.status_code}: {r.text[:200]}"}
        state = "enabled" if published else "disabled"
        _add_log(f"Gumroad product {state}: {product_id}", "INFO")
        return {"product_id": product_id, "published": published}
    except Exception as e:
        return {"error": str(e)}


# ══════════════════════════════════════════════════════════════════════════════
# ─── PAYHIP ──────────────────────────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════════════

_PAYHIP_BASE          = "https://payhip.com/api/v1"
_PAYHIP_DATA_DIR      = Path(os.getenv("RAILWAY_VOLUME_PATH", str(ROOT / "data")))
_PAYHIP_WEBHOOK_FILE  = _PAYHIP_DATA_DIR / "payhip_sales.json"
_PAYHIP_STATE_FILE    = _PAYHIP_DATA_DIR / "payhip_state.json"
_PUBLIC_PATHS.add("/api/payhip/webhook")
_PUBLIC_PATHS.add("/api/payhip/mark-registered")

def _payhip_token() -> str:
    return os.getenv("PAYHIP_API_KEY", "")

def _payhip_headers() -> dict:
    return {"Authorization": f"Bearer {_payhip_token()}", "Content-Type": "application/json"}

def _payhip_load_sales() -> list:
    try:
        if _PAYHIP_WEBHOOK_FILE.exists():
            return json.loads(_PAYHIP_WEBHOOK_FILE.read_text())
    except Exception:
        pass
    return []

def _payhip_save_sales(sales: list):
    try:
        _PAYHIP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        _PAYHIP_WEBHOOK_FILE.write_text(json.dumps(sales, indent=2))
    except Exception:
        pass

def _payhip_load_state() -> dict:
    try:
        if _PAYHIP_STATE_FILE.exists():
            return json.loads(_PAYHIP_STATE_FILE.read_text())
    except Exception:
        pass
    return {"verified": False, "registered": False, "last_event_at": None, "last_event_type": None, "event_count": 0}

def _payhip_save_state(state: dict):
    try:
        _PAYHIP_DATA_DIR.mkdir(parents=True, exist_ok=True)
        _PAYHIP_STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception:
        pass

def _payhip_fetch_railway_data() -> dict:
    """
    When running locally, try to fetch live data from Railway deployment.
    Returns empty dict if unavailable.
    """
    railway_url = os.getenv("RAILWAY_PUBLIC_URL", "")
    if not railway_url or "127.0.0.1" in railway_url or "localhost" in railway_url:
        return {}
    # Only fetch if we're running locally (not on Railway itself)
    is_railway = bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_SERVICE_NAME"))
    if is_railway:
        return {}
    try:
        import requests as _rc
        api_key = os.getenv("NARAI_API_KEY", os.getenv("API_KEY", ""))
        headers = {"X-API-Key": api_key} if api_key else {}
        r = _rc.get(f"{railway_url.rstrip('/')}/api/payhip/status", headers=headers, timeout=5)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {}


@app.post("/api/payhip/webhook")
async def payhip_webhook(request: Request):
    """
    Payhip webhook receiver — no API plan needed.
    Payhip POSTs here on every sale (and sends a test ping when first registered).
    Register this URL in Payhip: Account → Settings → Webhooks → Add Webhook
    URL: https://grateful-flexibility-production.up.railway.app/api/payhip/webhook

    AUTHENTICATION, AND ITS LIMIT. Payhip documents `signature = hash('sha256', $apiKey)` — the API
    key alone. That value is IDENTICAL on every request, so it is a shared secret carried in the
    body, not a signature over the payload. Checking it excludes an anonymous stranger, which is
    worth having: before this, an unsigned POST wrote a fabricated sale into the sales file, flipped
    the integration to "verified", and fired a Telegram notification.

    It cannot do more than that. Anyone who ever observes one delivery — a log line, a proxy, a
    support ticket, a screenshot — can replay it forever and forge every other field. Payhip's public
    API exposes coupons and license keys only, so there is no transaction endpoint to confirm a sale
    against server-to-server. Both facts are recorded on the stored record rather than smoothed over:
    a Payhip sale is written with confirmation="UNCONFIRMED", and the integration's verified flag is
    no longer settable by the callback that claims it.
    """
    try:
        body = await _webhook_body(request)
        # Payhip sends form-encoded or JSON
        try:
            data = json.loads(body)
        except Exception:
            from urllib.parse import parse_qs
            parsed = parse_qs(body.decode("utf-8", errors="replace"))
            data = {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}

        _webhook_gate(*_wa.verify_payhip_static(str(data.get("signature") or ""),
                                                os.getenv("PAYHIP_API_KEY")), provider="payhip")

        now_iso = datetime.now().isoformat()

        state = _payhip_load_state()
        # state["verified"] is NOT set here any more. It was set from the callback itself, so anyone
        # who could POST could make the dashboard report a verified integration. A claim cannot be
        # its own evidence. The flag now moves only through the explicit operator action.
        state["registered"] = True
        state["last_event_at"] = now_iso
        state["event_count"]   = state.get("event_count", 0) + 1

        # Detect ping / test events (no purchase key, no buyer email, type=test)
        event_type = data.get("event", data.get("type", ""))
        is_ping    = (
            event_type in ("ping", "test", "verification") or
            (not data.get("purchase_key") and not data.get("buyer_email") and not data.get("email"))
        )

        if is_ping:
            state["last_event_type"] = "ping"
            _payhip_save_state(state)
            _add_log("📡 Payhip webhook verified — test ping received", "INFO")
            return {"status": "ok", "type": "ping"}

        state["last_event_type"] = "sale"
        _payhip_save_state(state)

        # Normalise sale fields
        sale = {
            "id":           data.get("purchase_key") or data.get("id") or "",
            "product_name": data.get("product_title") or data.get("product_name") or data.get("title") or "Unknown Product",
            "amount":       float(data.get("price") or data.get("amount") or 0),
            "currency":     (data.get("currency") or "USD").upper(),
            "email":        data.get("buyer_email") or data.get("email") or "",
            "country":      data.get("buyer_country") or data.get("country") or "",
            "created_at":   data.get("purchase_date") or data.get("created_at") or now_iso,
            # Provenance travels with the record. Payhip's signature does not bind the payload and
            # offers no endpoint to confirm the transaction against, so this is a report of a sale,
            # not a confirmed one, and anything downstream that treats it as accounting must know.
            "confirmation": "UNCONFIRMED",
            "confirmation_reason": _wa.payhip_trust_level(),
            "raw":          data,
        }

        sales = _payhip_load_sales()
        if sale["id"] and any(s.get("id") == sale["id"] for s in sales):
            return {"status": "duplicate"}
        sales.insert(0, sale)
        _payhip_save_sales(sales[:500])

        _add_log(f"💳 Payhip sale: {sale['product_name']} — ${sale['amount']} from {sale['email']}", "INFO")

        try:
            from core.telegram import notify
            notify(
                f"💳 <b>New Payhip Sale!</b>\n"
                f"📦 Product: {sale['product_name']}\n"
                f"💵 Amount: ${sale['amount']} {sale['currency']}\n"
                f"📧 Buyer: {sale['email']} ({sale['country']})"
            )
        except Exception:
            pass

        return {"status": "ok", "type": "sale"}
    except HTTPException:
        # A refusal is a decision, not a failure. The blanket handler below caught HTTPException too
        # and turned every one into a 200 {"status": "error"} — which would have converted this
        # endpoint's 403 and its 503 into "accepted", the exact outcome the gate exists to prevent.
        raise
    except Exception as e:
        _add_log(f"Payhip webhook error: {e}", "ERROR")
        return {"status": "error", "detail": str(e)}


@app.post("/api/payhip/mark-registered")
async def payhip_mark_registered():
    """User manually confirms they've registered the webhook in Payhip."""
    state = _payhip_load_state()
    state["registered"] = True
    if not state.get("verified"):
        state["last_event_type"] = "manual"
    _payhip_save_state(state)
    return {"status": "ok", "registered": True}


@app.get("/api/payhip/status")
async def payhip_status():
    """
    Return Payhip status. Merges local webhook data with Railway live data when running locally.
    """
    tok          = _payhip_token()
    wh_state     = _payhip_load_state()
    webhook_sales = _payhip_load_sales()
    railway_url  = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    webhook_url  = (railway_url or "http://localhost:5050") + "/api/payhip/webhook"

    # If running locally and Railway is configured, pull live data from Railway
    railway_data = _payhip_fetch_railway_data()
    if railway_data:
        # Merge Railway sales into local (Railway is source of truth for webhook events)
        railway_sales = railway_data.get("recent_purchases", [])
        if railway_sales:
            webhook_sales = railway_sales
        railway_state = railway_data.get("webhook_state", {})
        if railway_state.get("verified"):
            wh_state["verified"]  = True
            wh_state["registered"] = True

    total_revenue = sum(float(s.get("amount", 0)) for s in webhook_sales)

    # Try the REST API — works on Plus plan
    if tok:
        try:
            import requests as _rc
            pr = _rc.get(f"{_PAYHIP_BASE}/product", headers=_payhip_headers(), timeout=8)
            if pr.status_code == 200:
                products_data = pr.json()
                products = products_data.get("data", products_data if isinstance(products_data, list) else [])
                purr = _rc.get(f"{_PAYHIP_BASE}/purchase", headers=_payhip_headers(), timeout=8)
                purchases = []
                if purr.status_code == 200:
                    pdata = purr.json()
                    purchases = pdata.get("data", pdata if isinstance(pdata, list) else [])
                    total_revenue = sum(float(p.get("amount", 0)) for p in purchases)
                return {
                    "connected":        True,
                    "api_active":       True,
                    "webhook_mode":     False,
                    "webhook_url":      webhook_url,
                    "webhook_state":    wh_state,
                    "products_count":   len(products),
                    "sales_count":      len(purchases),
                    "total_revenue":    round(total_revenue, 2),
                    "products":         [
                        {
                            "id":          p.get("link", p.get("id", "")),
                            "name":        p.get("title", p.get("name", "Untitled")),
                            "price":       p.get("price", 0),
                            "currency":    p.get("currency", "usd"),
                            "sales_count": p.get("total_sales", 0),
                            "published":   p.get("active", True),
                            "url":         f"https://payhip.com/b/{p.get('link','')}",
                            "description": (p.get("description", "") or "")[:120],
                            "cover_url":   (p.get("cover_image", "") or ""),
                        }
                        for p in products
                    ],
                    "recent_purchases": [
                        {
                            "id":           p.get("purchase_key", p.get("id", "")),
                            "product_name": p.get("product_title", p.get("product_name", "")),
                            "amount":       float(p.get("amount", 0)),
                            "email":        p.get("email", ""),
                            "created_at":   p.get("created_at", ""),
                            "country":      p.get("country", ""),
                        }
                        for p in purchases[:20]
                    ],
                }
        except Exception:
            pass

    # Webhook-only mode (free plan) — always "connected", uses webhook events for sales
    return {
        "connected":        True,
        "api_active":       False,
        "webhook_mode":     True,
        "webhook_url":      webhook_url,
        "webhook_state":    wh_state,
        "webhook_verified": wh_state.get("verified", False),
        "webhook_registered": wh_state.get("registered", False),
        "last_event_at":    wh_state.get("last_event_at"),
        "last_event_type":  wh_state.get("last_event_type"),
        "products_count":   0,
        "sales_count":      len(webhook_sales),
        "total_revenue":    round(total_revenue, 2),
        "products":         [],
        "recent_purchases": webhook_sales[:20],
        "note":             "Webhook mode active — sales tracked automatically. API products list requires Payhip Plus plan.",
        "railway_url":      railway_url,
    }


@app.post("/api/payhip/product")
async def payhip_create_product(req: dict):
    """
    Create a new Payhip digital product.
    Body: {name, price, description, type ('ebook'|'course'|'software'|'other')}
    Note: Payhip API allows product creation; file upload is done via dashboard.
    """
    tok = _payhip_token()
    if not tok:
        return {"error": "PAYHIP_API_KEY not set"}
    try:
        import requests as _rc
        payload = {
            "title":       req.get("name", "WheellsVerse Product"),
            "price":       float(req.get("price", 0)),
            "description": req.get("description", ""),
            "type":        req.get("type", "ebook"),
        }
        r = _rc.post(f"{_PAYHIP_BASE}/product", headers=_payhip_headers(),
                     json=payload, timeout=15)
        if r.status_code not in (200, 201):
            return {"error": f"Payhip {r.status_code}: {r.text[:200]}"}
        p = r.json()
        _add_log(f"Payhip product created: {payload['title']}", "INFO")
        return {
            "id":    p.get("link", p.get("id", "")),
            "name":  p.get("title", payload["title"]),
            "url":   f"https://payhip.com/b/{p.get('link','')}",
            "price": p.get("price", payload["price"]),
        }
    except Exception as e:
        return {"error": str(e)}


@app.delete("/api/payhip/product/{product_id}")
async def payhip_delete_product(product_id: str):
    """Archive/delete a Payhip product."""
    tok = _payhip_token()
    if not tok:
        return {"error": "PAYHIP_API_KEY not set"}
    try:
        import requests as _rc
        r = _rc.delete(f"{_PAYHIP_BASE}/product/{product_id}",
                       headers=_payhip_headers(), timeout=15)
        if r.status_code not in (200, 204):
            return {"error": f"Payhip {r.status_code}: {r.text[:200]}"}
        _add_log(f"Payhip product deleted: {product_id}", "INFO")
        return {"deleted": True}
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/payhip/prepare")
async def payhip_prepare_product(req: dict):
    """
    Generate a high-converting product description using Claude.
    Returns title, price, description ready to paste into Payhip.
    Body: {name, price, type, includes, description (optional)}
    """
    name     = req.get("name", "").strip()
    price    = req.get("price", 0)
    ptype    = req.get("type", "ebook")
    includes = req.get("includes", "")
    desc     = req.get("description", "").strip()

    if not name:
        return {"error": "Product name is required"}

    # If user already wrote a description, just return it
    if desc and len(desc) > 50:
        return {"title": name, "price": price, "description": desc}

    # Generate with Claude
    try:
        from core.claude_logged import create as claude_create
        prompt = (
            f"Write a high-converting Payhip product description for:\n"
            f"Product: {name}\n"
            f"Type: {ptype}\n"
            f"What's included: {includes or 'digital download'}\n"
            f"Price: ${price}\n\n"
            "Write a compelling product description (200-350 words) that:\n"
            "- Opens with the #1 pain point this product solves\n"
            "- Lists 5-7 specific things included (bullet points with ✓)\n"
            "- Explains who it's perfect for\n"
            "- Ends with a clear call to action\n"
            "- Mentions it's an instant digital download\n"
            "Keep it professional, warm, and benefit-focused. No hype or false claims.\n"
            "Return ONLY the description text, no extra commentary."
        )
        msg = claude_create(
            model="claude-haiku-4-5-20251001",
            max_tokens=600,
            messages=[{"role": "user", "content": prompt}],
            bot_name="api.payhip_description",
        )
        generated = msg.content[0].text.strip()
        _add_log(f"Payhip product description generated: {name}", "INFO")
        return {"title": name, "price": price, "description": generated}
    except Exception:
        # Fallback: return basic template
        fallback = (
            f"{name}\n\n"
            f"Get instant access to this {ptype} — {includes or 'digital download'}.\n\n"
            f"✓ Instant digital download\n"
            f"✓ Easy to use\n"
            f"✓ Professional quality\n\n"
            f"Perfect for creators, entrepreneurs, and anyone who wants to save time.\n\n"
            f"Download immediately after purchase. 100% digital."
        )
        return {"title": name, "price": price, "description": fallback}


# ══════════════════════════════════════════════════════════════════════════════
# ─── PRODUCT FACTORY — NarAI-Orchestrated Daily Publishing Pipeline ───────────
# ══════════════════════════════════════════════════════════════════════════════

_PF_STATE_FILE = Path(os.getenv("RAILWAY_VOLUME_PATH", str(ROOT / "data"))) / "product_factory_state.json"
_PF_LOG_FILE   = Path(os.getenv("RAILWAY_VOLUME_PATH", str(ROOT / "data"))) / "product_factory_log.json"
_pf_running    = False   # guard flag
_pf_thread     = None

_PF_PLATFORMS = {
    "gumroad": {"name": "Gumroad",  "icon": "🛒", "target": 4, "color": "#ffb347"},
    "payhip":  {"name": "Payhip",   "icon": "💳", "color": "#00c896", "target": 4},
    "etsy":    {"name": "Etsy",     "icon": "🛍️", "color": "#f98a6c", "target": 3},
    "kdp":     {"name": "Amazon KDP","icon": "📚", "color": "#ff9933", "target": 2},
}

_PF_NICHES = [
    # Digital templates
    "Canva social media templates for coaches", "Instagram story templates for real estate",
    "Notion productivity templates for students", "Resume templates for tech jobs",
    "Business plan templates for startups", "Budget tracker spreadsheet templates",
    # eBooks
    "How to make money with digital products", "Passive income with Canva templates",
    "AI tools for entrepreneurs beginner guide", "Social media marketing for small businesses",
    "Crypto investing for beginners", "Freelancing blueprint 2025",
    # Printables
    "Daily planner printables", "Habit tracker printables", "Goal setting worksheets",
    "Meal planning printables", "Wedding planning checklist printables",
    # Courses / Guides
    "ChatGPT prompt guide for content creators", "How to sell digital products on Etsy",
    "Canva beginner to pro course", "Build passive income with KDP",
    "YouTube channel growth guide", "TikTok affiliate marketing blueprint",
]

_PF_PRODUCT_TYPES = {
    "gumroad": ["ebook", "template_pack", "prompt_pack", "guide", "course_pdf"],
    "payhip":  ["ebook", "template", "printable", "guide", "course_pdf"],
    "etsy":    ["template", "printable", "planner", "worksheet", "canva_template"],
    "kdp":     ["ebook"],
}

def _pf_load_state() -> dict:
    try:
        if _PF_STATE_FILE.exists():
            return json.loads(_PF_STATE_FILE.read_text())
    except Exception:
        pass
    return {
        "running": False, "session_id": None, "started_at": None,
        "products_today": {}, "total_products": 0, "total_revenue": 0.0,
        "current_phase": "idle", "current_task": "", "sessions": [],
    }

def _pf_save_state(state: dict):
    try:
        _PF_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PF_STATE_FILE.write_text(json.dumps(state, indent=2, default=str))
    except Exception:
        pass

def _pf_load_log() -> list:
    try:
        if _PF_LOG_FILE.exists():
            return json.loads(_PF_LOG_FILE.read_text())
    except Exception:
        pass
    return []

def _pf_log(msg: str, level: str = "INFO", extra: dict = None):
    """Append a log entry to the factory log."""
    entry = {
        "ts":    datetime.now().isoformat(),
        "level": level,
        "msg":   msg,
        **(extra or {}),
    }
    try:
        log = _pf_load_log()
        log.insert(0, entry)
        log = log[:2000]
        _PF_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PF_LOG_FILE.write_text(json.dumps(log))
    except Exception:
        pass
    _add_log(f"[ProductFactory] {msg}", level)

def _pf_claude(prompt: str, system: str = "", max_tokens: int = 2000) -> str:
    """Call Claude for the factory pipeline — routed through claude_logged."""
    from core.claude_logged import create as claude_create
    r = claude_create(
        model="claude-haiku-4-5-20251001",
        max_tokens=max_tokens,
        system=system or "You are a world-class digital product creator and marketer.",
        messages=[{"role": "user", "content": prompt}],
        bot_name="api.product_factory",
    )
    return r.content[0].text.strip()


def _pf_research_niche(niche: str) -> dict:
    """Use NarAI / Claude to deep-analyze a niche and generate product ideas."""
    _pf_log(f"🔍 Researching niche: {niche}")
    prompt = (
        f"You are the world's best digital product researcher.\n"
        f"Analyze this niche deeply: '{niche}'\n\n"
        "Deliver a JSON object (no markdown, valid JSON only) with:\n"
        "{\n"
        '  "niche": "...",\n'
        '  "demand_score": 1-10,\n'
        '  "competition": "low|medium|high",\n'
        '  "best_platform": "gumroad|payhip|etsy|kdp",\n'
        '  "product_ideas": [\n'
        '    {"title": "...", "type": "ebook|template|printable|guide|course_pdf", '
        '"price": 9.99, "unique_angle": "...", "target_buyer": "...", "pain_point": "..."}\n'
        "  ],\n"
        '  "keywords": ["keyword1", "keyword2", "keyword3"],\n'
        '  "hook": "one sentence that sells this product immediately"\n'
        "}\n"
        "Return 3-4 product ideas. Pure JSON, no explanation."
    )
    try:
        raw = _pf_claude(prompt, max_tokens=1200)
        # Strip markdown fences if present
        import re as _re
        raw = _re.sub(r"^```[a-z]*\n?", "", raw.strip())
        raw = _re.sub(r"\n?```$", "", raw.strip())
        return json.loads(raw)
    except Exception as e:
        _pf_log(f"Niche research parse error: {e}", "WARNING")
        return {"niche": niche, "product_ideas": [], "demand_score": 5}


def _pf_create_product_content(idea: dict, platform: str) -> dict:
    """Generate full product content (description, body, title, tags) for a product idea."""
    title   = idea.get("title", "Digital Product")
    ptype   = idea.get("type", "ebook")
    price   = idea.get("price", 9.99)
    hook    = idea.get("hook", "")
    target  = idea.get("target_buyer", "entrepreneurs")
    pain    = idea.get("pain_point", "")

    _pf_log(f"✍️ Creating product content: {title} [{ptype}] for {platform}")

    # Generate full product body
    if ptype in ("ebook", "guide", "course_pdf"):
        body_prompt = (
            f"Write a complete, high-quality {ptype} on: '{title}'\n"
            f"Target buyer: {target}\n"
            f"Pain point solved: {pain}\n\n"
            "Structure:\n"
            "- Introduction (hook + promise)\n"
            "- 5-8 chapters with actionable content, each 400-600 words\n"
            "- Each chapter: concept + 3-5 actionable steps + quick win\n"
            "- Conclusion with next steps\n"
            "- Bonus resource list\n\n"
            "Write professional, valuable content. No fluff. Real insights.\n"
            "Format with ## headers for chapters."
        )
        body = _pf_claude(body_prompt, max_tokens=4000)
    else:
        # Templates/printables: generate detailed description + structure guide
        body_prompt = (
            f"Create a detailed product guide for: '{title}' ({ptype})\n"
            f"Target buyer: {target}\n\n"
            "Deliver:\n"
            "1. Product overview (what's included, exact files, formats)\n"
            "2. How to use guide (step-by-step)\n"
            "3. Customization instructions\n"
            "4. FAQ (5 common questions)\n"
            "5. Bonus tips for best results\n\n"
            "Write as if this is the README/instruction document included with the product."
        )
        body = _pf_claude(body_prompt, max_tokens=2000)

    # Generate platform-optimized listing
    listing_prompt = (
        f"Write a {platform} product listing for: '{title}'\n"
        f"Type: {ptype} | Price: ${price} | Target: {target}\n"
        f"Hook: {hook}\n\n"
        "Return JSON only:\n"
        "{\n"
        '  "title": "optimized title (max 140 chars)",\n'
        '  "description": "high-converting description (250-400 words)",\n'
        '  "tags": ["tag1","tag2","tag3","tag4","tag5"],\n'
        '  "price": ' + str(price) + '\n'
        "}"
    )
    try:
        listing_raw = _pf_claude(listing_prompt, max_tokens=800)
        import re as _re
        listing_raw = _re.sub(r"^```[a-z]*\n?", "", listing_raw.strip())
        listing_raw = _re.sub(r"\n?```$", "", listing_raw.strip())
        listing = json.loads(listing_raw)
    except Exception:
        listing = {
            "title":       title,
            "description": f"{title} — {ptype} for {target}. {hook}",
            "tags":        ["digital download", ptype, target.split()[0]],
            "price":       price,
        }

    return {
        "title":       listing.get("title", title),
        "description": listing.get("description", ""),
        "tags":        listing.get("tags", []),
        "price":       float(listing.get("price", price)),
        "body":        body,
        "type":        ptype,
        "platform":    platform,
        "niche":       idea.get("niche", ""),
    }


def _pf_publish_to_gumroad(product: dict) -> dict:
    """Publish a product to Gumroad via API."""
    tok = _gumroad_token()
    if not tok:
        return {"error": "Gumroad not connected"}
    try:
        import requests as _rc
        payload = {
            "name":        product["title"][:200],
            "price":       int(product["price"] * 100),
            "description": product["description"],
            "published":   True,
        }
        r = _rc.post(f"{_GUMROAD_BASE}/products", headers=_gumroad_headers(), data=payload, timeout=20)
        if r.status_code not in (200, 201):
            return {"error": f"Gumroad {r.status_code}: {r.text[:150]}"}
        p = r.json().get("product", {})
        return {"success": True, "id": p.get("id"), "url": p.get("short_url"), "platform": "gumroad"}
    except Exception as e:
        return {"error": str(e)}


def _pf_publish_to_payhip(product: dict) -> dict:
    """Payhip: no free-tier API — save product file locally for manual upload."""
    out_dir = ROOT / "outputs" / "products" / "payhip"
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = product["title"].lower().replace(" ", "_")[:40]
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    fpath = out_dir / f"{safe}_{ts}.md"
    content = (
        f"# {product['title']}\n\n"
        f"**Price:** ${product['price']}\n"
        f"**Type:** {product['type']}\n\n"
        f"## Description\n{product['description']}\n\n"
        f"## Content\n{product['body']}\n"
    )
    fpath.write_text(content, encoding="utf-8")
    return {
        "success": True, "platform": "payhip",
        "file": str(fpath.relative_to(ROOT)),
        "note": "Saved locally — upload at payhip.com/product/add",
        "url":  "https://payhip.com/product/add",
    }


def _pf_publish_to_etsy(product: dict) -> dict:
    """Publish a digital listing to Etsy."""
    tok = _etsy_access_token()
    shop_id = os.getenv("ETSY_SHOP_ID", "")
    if not tok or not shop_id:
        return {"error": "Etsy not connected or ETSY_SHOP_ID not set"}
    try:
        import requests as _rc
        tags = product.get("tags", [])[:13]
        payload = {
            "title":       product["title"][:140],
            "description": product["description"],
            "price":       int(product["price"] * 100),
            "quantity":    999,
            "who_made":    "i_did",
            "when_made":   "made_to_order",
            "taxonomy_id": 6206,
            "type":        "download",
            "state":       "draft",
            "tags":        tags,
            "is_digital":  True,
        }
        r = _rc.post(
            f"{_ETSY_BASE}/application/shops/{shop_id}/listings",
            headers={**_etsy_headers(), "Content-Type": "application/json"},
            json=payload, timeout=20,
        )
        if r.status_code not in (200, 201):
            return {"error": f"Etsy {r.status_code}: {r.text[:150]}"}
        data = r.json()
        return {
            "success": True, "platform": "etsy",
            "id": str(data.get("listing_id", "")),
            "url": data.get("url", ""),
        }
    except Exception as e:
        return {"error": str(e)}


def _pf_publish_to_kdp(product: dict) -> dict:
    """Write a KDP book using the book bot and package it."""
    try:
        genre_map = {
            "make money": "self_help", "passive income": "self_help",
            "crypto": "sci_fi", "marketing": "self_help", "productivity": "self_help",
            "template": "self_help", "freelancing": "self_help",
        }
        title_lower = product["title"].lower()
        genre = next((g for k, g in genre_map.items() if k in title_lower), "self_help")
        out_dir = ROOT / "outputs" / "books" / genre
        out_dir.mkdir(parents=True, exist_ok=True)
        safe = product["title"].lower().replace(" ", "_")[:40]
        ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
        fpath = out_dir / f"book_{safe}_{ts}.md"
        fpath.write_text(product["body"], encoding="utf-8")
        return {
            "success": True, "platform": "kdp",
            "file":    str(fpath.relative_to(ROOT)),
            "genre":   genre,
            "note":    "Book saved — run 🎨 Cover + 📦 Pack in KDP dashboard to finalize",
        }
    except Exception as e:
        return {"error": str(e)}


_PF_PUBLISHERS = {
    "gumroad": _pf_publish_to_gumroad,
    "payhip":  _pf_publish_to_payhip,
    "etsy":    _pf_publish_to_etsy,
    "kdp":     _pf_publish_to_kdp,
}


def _pf_run_session(session_id: str, target_per_platform: int, platforms: list,
                    niches_override: list = None):
    """
    Main factory loop — runs in a background thread.
    For each platform: research niches → pick best ideas → create content → publish.
    """
    global _pf_running
    import random, time as _time

    state = _pf_load_state()
    state.update({
        "running": True, "session_id": session_id,
        "started_at": datetime.now().isoformat(),
        "current_phase": "starting", "current_task": "Initializing NarAI product factory…",
        "products_today": {p: [] for p in platforms},
        "target_per_platform": target_per_platform,
    })
    _pf_save_state(state)
    _pf_log(f"🚀 Product Factory session {session_id} started | platforms: {platforms} | target: {target_per_platform}/platform")

    try:
        niches = niches_override or _PF_NICHES.copy()
        random.shuffle(niches)

        for platform in platforms:
            if not _pf_running:
                break

            target = target_per_platform
            published = 0
            _pf_log(f"🎯 Platform: {platform.upper()} | target: {target} products")
            state["current_phase"] = f"working_{platform}"
            state["current_task"]  = f"Starting {platform} product creation…"
            _pf_save_state(state)

            niche_pool = niches[:max(8, len(niches))]

            for niche in niche_pool:
                if not _pf_running or published >= target:
                    break

                # ── Phase 1: Research ──────────────────────────────────────
                state["current_task"] = f"🔍 [{platform}] Researching: {niche[:50]}"
                _pf_save_state(state)
                research = _pf_research_niche(niche)
                ideas    = research.get("product_ideas", [])
                if not ideas:
                    _pf_log(f"No ideas for niche '{niche}' — skipping", "WARNING")
                    continue

                # Pick idea best suited for this platform type
                allowed_types = _PF_PRODUCT_TYPES.get(platform, ["ebook"])
                best_idea = next(
                    (i for i in ideas if i.get("type") in allowed_types),
                    ideas[0]
                )
                best_idea["niche"] = niche
                if not best_idea.get("hook"):
                    best_idea["hook"] = research.get("hook", "")

                # ── Phase 2: Create ────────────────────────────────────────
                state["current_task"] = f"✍️ [{platform}] Creating: {best_idea.get('title','')[:50]}"
                _pf_save_state(state)
                try:
                    product = _pf_create_product_content(best_idea, platform)
                except Exception as e:
                    _pf_log(f"Content creation failed for '{best_idea.get('title')}': {e}", "ERROR")
                    continue

                # ── Phase 3: Publish ───────────────────────────────────────
                state["current_task"] = f"📤 [{platform}] Publishing: {product['title'][:50]}"
                _pf_save_state(state)
                publisher = _PF_PUBLISHERS.get(platform)
                if not publisher:
                    _pf_log(f"No publisher for {platform}", "WARNING")
                    continue

                result = publisher(product)
                ts_now = datetime.now().isoformat()

                if result.get("success"):
                    published += 1
                    entry = {
                        "title":    product["title"],
                        "type":     product["type"],
                        "price":    product["price"],
                        "niche":    niche,
                        "platform": platform,
                        "url":      result.get("url", ""),
                        "file":     result.get("file", ""),
                        "note":     result.get("note", ""),
                        "ts":       ts_now,
                    }
                    state["products_today"].setdefault(platform, []).append(entry)
                    state["total_products"] = state.get("total_products", 0) + 1
                    _pf_save_state(state)
                    _pf_log(
                        f"✅ [{platform}] Published #{published}: '{product['title']}' "
                        f"${product['price']} | {result.get('url', result.get('file', ''))}",
                        extra={"platform": platform, "product": entry}
                    )
                    try:
                        from core.telegram import notify
                        notify(
                            f"🏭 Product Factory\n"
                            f"✅ {platform.upper()}: {product['title']}\n"
                            f"💰 ${product['price']} | {product['type']}\n"
                            f"📦 {published}/{target} today"
                        )
                    except Exception:
                        pass
                else:
                    _pf_log(
                        f"❌ [{platform}] Publish failed: {result.get('error', 'unknown')}",
                        "ERROR"
                    )

                # Rate limit — be respectful to APIs
                _time.sleep(3)

            _pf_log(f"🏁 [{platform}] Done: {published}/{target} published")

        # ── Session complete ───────────────────────────────────────────────
        total = sum(len(v) for v in state["products_today"].values())
        state.update({
            "running":       False,
            "current_phase": "idle",
            "current_task":  f"Session complete — {total} products published",
        })
        state.setdefault("sessions", []).insert(0, {
            "id":         session_id,
            "ts":         datetime.now().isoformat(),
            "total":      total,
            "platforms":  platforms,
            "products":   state["products_today"],
        })
        state["sessions"] = state["sessions"][:30]
        _pf_save_state(state)
        _pf_log(f"🎉 Session {session_id} complete — {total} total products published today")
        try:
            from core.telegram import notify
            notify(f"🏭 Product Factory complete!\n✅ {total} products published today\n"
                   f"Platforms: {', '.join(platforms)}")
        except Exception:
            pass

    except Exception as e:
        _pf_log(f"💥 Factory session crashed: {e}", "ERROR")
        state = _pf_load_state()
        state.update({"running": False, "current_phase": "error",
                       "current_task": f"Error: {e}"})
        _pf_save_state(state)
    finally:
        _pf_running = False


@app.get("/api/factory/status")
async def factory_status():
    """Return current Product Factory state + today's products."""
    state = _pf_load_state()
    products_today = state.get("products_today", {})

    # Flatten all products into a single list for the dashboard
    products_created = []
    for plat, items in products_today.items():
        for item in (items if isinstance(items, list) else []):
            products_created.append({**item, "platform": plat})

    # Per-platform published counts
    platform_counts = {p: len(products_today.get(p, [])) for p in _PF_PLATFORMS}

    # Sessions list
    sessions = state.get("sessions", [])

    return {
        **state,
        "platform_counts":    platform_counts,
        "products_created":   products_created,
        "target_per_platform": state.get("target_per_platform", 4),
        "sessions":           sessions,
        "platforms_available": {
            p: {
                "name":      cfg["name"],
                "icon":      cfg["icon"],
                "color":     cfg["color"],
                "target":    cfg["target"],
                "published": platform_counts[p],
                "connected": bool(
                    (p == "gumroad" and _gumroad_token()) or
                    (p == "payhip"  and True) or  # webhook mode always ok
                    (p == "etsy"    and _etsy_access_token()) or
                    (p == "kdp"     and os.getenv("KDP_EMAIL"))
                ),
            }
            for p, cfg in _PF_PLATFORMS.items()
        }
    }


@app.post("/api/factory/start")
async def factory_start(req: dict, background_tasks: BackgroundTasks):
    """
    Start the Product Factory pipeline.
    Body: {platforms: ['gumroad','payhip','etsy','kdp'], target_per_platform: 4, niches: []}
    """
    global _pf_running, _pf_thread
    if _pf_running:
        return {"error": "Factory is already running — stop it first"}

    platforms = req.get("platforms", list(_PF_PLATFORMS.keys()))
    target    = max(1, min(10, int(req.get("target_per_platform", 4))))
    niches    = req.get("niches") or None
    session_id = f"session_{int(time.time())}"

    _pf_running = True

    import threading as _pf_th
    t = _pf_th.Thread(
        target=_pf_run_session,
        args=(session_id, target, platforms, niches),
        daemon=True, name="product-factory"
    )
    t.start()
    _pf_thread = t

    _pf_log(f"▶ Factory started — session {session_id}")
    return {"status": "started", "session_id": session_id, "platforms": platforms, "target": target}


@app.post("/api/factory/stop")
async def factory_stop():
    """Gracefully stop the running factory session."""
    global _pf_running
    if not _pf_running:
        return {"status": "not_running"}
    _pf_running = False
    state = _pf_load_state()
    state.update({"running": False, "current_phase": "stopped",
                  "current_task": "Stopped by user"})
    _pf_save_state(state)
    _pf_log("⏹ Factory stopped by user")
    return {"status": "stopping"}


@app.get("/api/factory/log")
async def factory_log(limit: int = 100):
    """Return the factory log as formatted string lines, newest first."""
    raw = _pf_load_log()[:limit]
    lines = [
        f"[{entry.get('ts','')[:19]}] [{entry.get('level','INFO')}] {entry.get('msg','')}"
        for entry in raw
    ]
    return {"lines": lines, "count": len(lines)}


@app.get("/api/factory/alltime")
async def factory_alltime():
    """Return all-time aggregate product factory stats across all sessions."""
    state = _pf_load_state()
    sessions = state.get("sessions", [])
    total_products = sum(s.get("products_count", 0) for s in sessions)
    total_sessions = len(sessions)

    # Count by platform across all sessions
    by_platform: dict = {}
    for s in sessions:
        for p, n in (s.get("by_platform") or {}).items():
            by_platform[p] = by_platform.get(p, 0) + n

    # Revenue estimate (average $15 per digital product)
    avg_price = 15
    est_revenue = total_products * avg_price

    # Best platform
    best_platform = max(by_platform, key=lambda p: by_platform[p]) if by_platform else None

    # Today's count
    products_today = state.get("products_today", {})
    today_total = sum(len(v) for v in products_today.values() if isinstance(v, list))

    return {
        "total_products": total_products,
        "total_sessions": total_sessions,
        "today_total": today_total,
        "by_platform": by_platform,
        "est_revenue": est_revenue,
        "best_platform": best_platform,
        "last_session": sessions[0].get("started_at") if sessions else None,
    }


@app.delete("/api/factory/reset")
async def factory_reset():
    """Clear today's products and reset stats."""
    global _pf_running  # noqa: F824
    if _pf_running:
        return {"error": "Stop the factory first"}
    state = _pf_load_state()
    state.update({
        "products_today": {}, "current_phase": "idle", "current_task": "",
    })
    _pf_save_state(state)
    try:
        _PF_LOG_FILE.write_text("[]")
    except Exception:
        pass
    return {"status": "reset"}


# ══════════════════════════════════════════════════════════════════════════════
# NARAI AUTOPILOT API
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/narai-autopilot/status")
async def narai_autopilot_status():
    """Current status of NarAI's autonomous creation session."""
    from core.narai_autopilot import get_ap_status
    return get_ap_status()


@app.post("/api/narai-autopilot/start")
async def narai_autopilot_start():
    """
    Manually trigger NarAI's autopilot session.
    (Normally runs automatically at 01:30 daily.)
    """
    from core.narai_autopilot import start_autopilot_background, get_ap_status
    status = get_ap_status()
    if status.get("running"):
        return {"error": "Autopilot is already running"}
    session_id = start_autopilot_background()
    return {"status": "started", "session_id": session_id}


@app.post("/api/narai-autopilot/reels")
async def narai_autopilot_reels(slot: str = "all"):
    """
    Manually trigger the daily reels session.
    slot: 'morning' | 'afternoon' | 'evening' | 'all'
    """
    from core.narai_autopilot import start_reels_background
    sid = start_reels_background(slot)
    if sid == "already_running":
        return {"error": "Reels session already running"}
    return {"status": "started", "session_id": sid, "slot": slot}


@app.post("/api/narai-autopilot/stop")
async def narai_autopilot_stop():
    """Gracefully stop the running autopilot session."""
    from core.narai_autopilot import stop_autopilot, get_ap_status
    if not get_ap_status().get("running"):
        return {"status": "not_running"}
    stop_autopilot()
    return {"status": "stopping"}


@app.get("/api/narai-autopilot/log")
async def narai_autopilot_log(limit: int = 200):
    """Return autopilot activity log."""
    from core.narai_autopilot import get_ap_logs
    lines = get_ap_logs(limit)
    return {"lines": lines, "count": len(lines)}


@app.get("/api/narai-autopilot/queue")
async def narai_autopilot_queue():
    """Return the manual publish queue (content waiting to be posted)."""
    from core.narai_autopilot import get_publish_queue
    return {"queue": get_publish_queue(100)}


@app.post("/api/narai-autopilot/queue/{idx}/mark_done")
async def narai_autopilot_queue_mark_done(idx: int):
    """Mark a queue item as manually published."""
    try:
        from pathlib import Path as _P
        import json as _j
        qf = _P("data/autopilot_publish_queue.json")
        queue = _j.loads(qf.read_text()) if qf.exists() else []
        if 0 <= idx < len(queue):
            queue[idx]["status"] = "manually_published"
            queue[idx]["published_at"] = datetime.now().isoformat()
            qf.write_text(_j.dumps(queue, indent=2, default=str))
            return {"status": "updated"}
        return {"error": "Index out of range"}
    except Exception as e:
        return {"error": str(e)}


# ══════════════════════════════════════════════════════════════════════════════
# VIDEO ENGINE API
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/video/engines")
async def video_engines():
    """Return which video engines are configured and available."""
    from core.video_engine import get_available_engines
    engines = get_available_engines()
    return {
        "engines": engines,
        "runway_key_set":  bool(os.getenv("RUNWAYML_API_KEY", "")),
        "pika_key_set":    bool(os.getenv("PIKA_API_KEY", "")),
        "heygen_key_set":  bool(os.getenv("HEYGEN_API_KEY", "")),
    }


@app.post("/api/video/generate")
async def video_generate(req: Request):
    """Manually trigger video generation."""
    body = await req.json()
    prompt  = body.get("prompt", "")
    style   = body.get("style", "anime")
    platform = body.get("platform", "tiktok")
    script  = body.get("script", "")
    if not prompt:
        return {"error": "prompt required"}
    from core.video_engine import generate_video
    result = generate_video(prompt=prompt, style=style, platform=platform, script=script)
    return result


@app.get("/api/video/list")
async def video_list():
    """List generated videos."""
    from pathlib import Path as _P
    video_dir = _P("outputs/videos")
    if not video_dir.exists():
        return {"videos": []}
    files = sorted(video_dir.glob("*.mp4"), key=lambda f: f.stat().st_mtime, reverse=True)
    return {"videos": [{"name": f.name, "size_mb": round(f.stat().st_size / 1_000_000, 2),
                        "created": datetime.fromtimestamp(f.stat().st_mtime).isoformat()}
                       for f in files[:50]]}


# ── NarAI Memory Manager API ─────────────────────────────────────────────────

@app.get("/api/narai/memory/stats")
async def narai_memory_stats():
    """Return NarAI memory usage across all tiers."""
    from core.narai_memory_manager import stats
    return stats()


@app.get("/api/narai/memory/search")
async def narai_memory_search(q: str, tiers: str = "", limit: int = 20):
    """Search NarAI's memory."""
    from core.narai_memory_manager import search
    tier_list = [t.strip() for t in tiers.split(",") if t.strip()] or None
    return {"results": search(q, tiers=tier_list, limit=limit)}


@app.get("/api/narai/memory/context")
async def narai_memory_context(platform: str = "general", task: str = "create content"):
    """Get NarAI's pre-creation context brief."""
    from core.narai_memory_manager import get_context
    return {"context": get_context(platform, task)}


@app.post("/api/narai/memory/save")
async def narai_memory_save(req: dict):
    """Save a memory entry. Body: {tier, key, content, tags, importance}"""
    from core.narai_memory_manager import save
    tier       = req.get("tier", "personal")
    key        = req.get("key", f"manual_{int(time.time())}")
    content    = req.get("content", "")
    tags       = req.get("tags", [])
    importance = req.get("importance", 7)
    if not content:
        return {"error": "content required"}
    entry = save(tier=tier, key=key, content=content, tags=tags, importance=importance)
    return {"saved": True, "key": entry["key"], "tier": tier}


@app.post("/api/narai/memory/consolidate")
async def narai_memory_consolidate():
    """Remove duplicate memories and consolidate."""
    from core.narai_memory_manager import consolidate
    return consolidate()


# ══════════════════════════════════════════════════════════════════════════════
# MARKET INTELLIGENCE API
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/market/status")
async def market_status():
    """Current status of the Market Intelligence engine."""
    from core.market_intelligence import get_status
    return get_status()


@app.post("/api/market/scan")
async def market_scan_start(req: dict = {}):
    """
    Start a market intelligence scan in the background.
    Body: {platforms: ["facebook","instagram",...]}  (empty = all platforms)
    Bot groups: "social", "marketplace", "amazon", "all"
    """
    from core.market_intelligence import start_scan_background, BOT_GROUPS, ALL_BOTS, get_status as _mi_get_status
    if _mi_get_status().get("running"):
        return {"error": "A scan is already running — stop it first"}

    platforms = req.get("platforms", [])
    group = req.get("group", "")
    if group and group in BOT_GROUPS:
        platforms = BOT_GROUPS[group]
    if not platforms:
        platforms = list(ALL_BOTS.keys())

    session_id = start_scan_background(platforms)
    return {"status": "started", "session_id": session_id, "platforms": platforms}


@app.post("/api/market/stop")
async def market_scan_stop():
    """Gracefully stop the running market scan."""
    from core.market_intelligence import stop_scan, get_status as _mi_get_status2
    if not _mi_get_status2().get("running"):
        return {"status": "not_running"}
    stop_scan()
    return {"status": "stopping"}


@app.get("/api/market/data")
async def market_data_all():
    """Return all collected market intelligence data."""
    from core.market_intelligence import _mi_load
    return _mi_load()


@app.get("/api/market/data/{platform}")
async def market_data_platform(platform: str):
    """Return market intelligence for a specific platform."""
    from core.market_intelligence import get_platform_data
    data = get_platform_data(platform)
    if not data:
        return {"error": f"No data for platform '{platform}' — run a scan first"}
    return data


@app.get("/api/market/briefing")
async def market_briefing():
    """Return NarAI's full strategic market briefing."""
    from core.market_intelligence import get_narai_briefing
    return {"briefing": get_narai_briefing()}


@app.get("/api/market/log")
async def market_log(limit: int = 200):
    """Return market intelligence activity log."""
    from core.market_intelligence import get_logs
    lines = get_logs(limit)
    return {"lines": lines, "count": len(lines)}


# ── Quality Control API ───────────────────────────────────────────────────────

@app.post("/api/qc/review")
async def qc_review(req: dict):
    """
    Submit content for quality control review.
    Body: {content, content_type, platform, title}
    """
    content      = req.get("content", "")
    content_type = req.get("content_type", "post")
    platform     = req.get("platform", "general")
    title        = req.get("title", "Untitled")
    if not content:
        return {"error": "content is required"}

    from core.market_intelligence import QualityControlBot
    bot = QualityControlBot()
    result = bot.review(content=content, content_type=content_type,
                        platform=platform, title=title)
    return result


@app.get("/api/qc/results")
async def qc_results(limit: int = 50):
    """Return recent QC results."""
    from core.market_intelligence import _qc_load
    return {"results": _qc_load()[:limit]}


@app.get("/api/qc/results/{qc_id}")
async def qc_result_detail(qc_id: str):
    """Return a specific QC result by ID."""
    from core.market_intelligence import _qc_load
    results = _qc_load()
    for r in results:
        if r.get("id") == qc_id:
            return r
    return {"error": "QC result not found"}


@app.get("/api/qc/stats")
async def qc_stats():
    """Return aggregate QC statistics for the dashboard."""
    from core.market_intelligence import _qc_load
    from datetime import datetime, timezone
    results = _qc_load()
    if not results:
        return {
            "total": 0, "approved": 0, "rejected": 0,
            "approval_rate": 0, "avg_score": 0,
            "today_count": 0, "last_reviewed_at": None,
            "by_platform": {}, "by_content_type": {},
            "score_distribution": {"90_100": 0, "75_89": 0, "50_74": 0, "0_49": 0},
        }

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    approved = sum(1 for r in results if r.get("approved"))
    rejected = len(results) - approved
    scores = [r.get("score", 0) for r in results]
    avg_score = round(sum(scores) / len(scores)) if scores else 0
    today_count = sum(1 for r in results if (r.get("reviewed_at") or "").startswith(today))

    by_platform: dict = {}
    by_type: dict = {}
    dist = {"90_100": 0, "75_89": 0, "50_74": 0, "0_49": 0}
    for r in results:
        p = r.get("platform", "unknown")
        by_platform[p] = by_platform.get(p, 0) + 1
        t = r.get("content_type", "unknown")
        by_type[t] = by_type.get(t, 0) + 1
        s = r.get("score", 0)
        if s >= 90:   dist["90_100"] += 1
        elif s >= 75: dist["75_89"] += 1
        elif s >= 50: dist["50_74"] += 1
        else:         dist["0_49"] += 1

    # Top platforms sorted
    by_platform = dict(sorted(by_platform.items(), key=lambda x: -x[1])[:8])

    return {
        "total": len(results),
        "approved": approved,
        "rejected": rejected,
        "approval_rate": round(approved / len(results) * 100) if results else 0,
        "avg_score": avg_score,
        "today_count": today_count,
        "last_reviewed_at": results[0].get("reviewed_at") if results else None,
        "by_platform": by_platform,
        "by_content_type": by_type,
        "score_distribution": dist,
    }


# ─── Launch helper ────────────────────────────────────────────────────────────

def launch(port: int = 5050, preload: bool = True):
    """Launch the FastAPI server with uvicorn.
    All heavy initialization runs in a background thread so uvicorn starts
    immediately and can respond to health checks while engines load.
    """
    import uvicorn
    import threading as _launch_th
    import time as _launch_time

    def _background_init():

        """Heavy engine startup — runs in background so uvicorn starts immediately."""
        _launch_time.sleep(8)  # give uvicorn time to start and pass Railway health check

        if not preload:
            return

        _add_log("WheellsVerse API background init starting...", "INFO")
        try:
            _get_orch()
            _get_pipeline()
            n = len(_get_orch().list_bots())
            _add_log(f"System ready — {n} bots loaded", "INFO")
        except Exception as e:
            _add_log(f"Orchestrator init failed: {e}", "WARNING")

        # Auto-register decision engine on scheduler (every 15 min)
        try:
            sched = _get_scheduler()
            de_interval = int(os.getenv("DECISION_ENGINE_INTERVAL", "15"))
            sched.register_decision_engine(interval_minutes=de_interval)
            _add_log(f"Decision engine scheduled every {de_interval}min", "INFO")
        except Exception as e:
            _add_log(f"Decision engine scheduler registration failed: {e}", "WARNING")

        # Start Budget Manager
        try:
            from core.budget_manager import BudgetManager
            BudgetManager.get().start()
            daily = os.getenv("DAILY_AD_BUDGET","10")
            _add_log(f"Budget Manager started — ${daily}/day ad budget", "INFO")
        except Exception as e:
            _add_log(f"Budget Manager failed to start: {e}", "WARNING")

        # Start Affiliate Optimizer
        try:
            from core.affiliate_optimizer import AffiliateOptimizer
            AffiliateOptimizer.get().start()
            _add_log("Affiliate Optimizer started — A/B testing all niches", "INFO")
        except Exception as e:
            _add_log(f"Affiliate Optimizer failed to start: {e}", "WARNING")

        # Start Feedback Loop engagement poller
        try:
            from core.feedback_loop import EngagementPoller
            ep = EngagementPoller()
            ep.start()
            _add_log("Feedback Loop engagement poller started", "INFO")
        except Exception as e:
            _add_log(f"Feedback Loop poller failed to start: {e}", "WARNING")

        # Start Viral Detector
        try:
            from core.viral_detector import ViralDetector
            ViralDetector.get().start()
            _add_log("Viral Detector started — monitoring every 10min", "INFO")
        except Exception as e:
            _add_log(f"Viral Detector failed to start: {e}", "WARNING")

        # Start DM Reply Engine
        try:
            from core.dm_reply import DMReplyEngine
            DMReplyEngine.get().start()
            _add_log("DM Reply Engine started — replying to all platforms", "INFO")
        except Exception as e:
            _add_log(f"DM Reply Engine failed to start: {e}", "WARNING")

        # Register Telegram webhook for instant two-way NarAI chat
        try:
            import requests as _tgreq
            _tg_token    = os.getenv("TELEGRAM_BOT_TOKEN", "")
            _tg_base_url = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
            if _tg_token and _tg_base_url:
                _tgreq.post(f"https://api.telegram.org/bot{_tg_token}/deleteWebhook",
                            json={"drop_pending_updates": True}, timeout=10)
                webhook_url = f"{_tg_base_url}/api/telegram/webhook"
                r = _tgreq.post(
                    f"https://api.telegram.org/bot{_tg_token}/setWebhook",
                    json={"url": webhook_url, "allowed_updates": ["message", "channel_post", "edited_message"]},
                    timeout=10,
                )
                _add_log(f"Telegram webhook registered: {webhook_url} — {r.json().get('description','')}", "INFO")
        except Exception as e:
            _add_log(f"Telegram webhook registration failed: {e}", "WARNING")

        # Schedule daily Shorts pipeline
        try:
            import schedule as _sched2
            import threading as _th2
            from core.shorts_pipeline import get_shorts_pipeline

            shorts_time  = os.getenv("SHORTS_DAILY_TIME", "09:00")
            shorts_count = int(os.getenv("SHORTS_DAILY_COUNT", "2"))
            platforms    = os.getenv("SHORTS_DEFAULT_PLATFORMS",
                                     "youtube,tiktok,instagram,facebook").split(",")

            def _run_daily_shorts():
                _add_log(f"Daily Shorts pipeline starting ({shorts_count} videos)", "INFO")
                pipe = get_shorts_pipeline()
                for i in range(shorts_count):
                    try:
                        result = pipe.run(publish_to=platforms)
                        _add_log(
                            f"Short {i+1}/{shorts_count}: {result.get('status')} — "
                            f"{result.get('topic','')[:50]}", "INFO"
                        )
                    except Exception as e:
                        _add_log(f"Short {i+1} failed: {e}", "ERROR")

            _sched2.every().day.at(shorts_time).do(_run_daily_shorts)

            def _sched2_loop():
                while True:
                    _sched2.run_pending()
                    import time as _t; _t.sleep(30)

            _th2.Thread(target=_sched2_loop, daemon=True,
                        name="shorts-scheduler").start()
            _add_log(f"Shorts pipeline scheduled: {shorts_count} videos/day at {shorts_time}", "INFO")
        except Exception as e:
            _add_log(f"Shorts scheduler failed to start: {e}", "WARNING")

        # Schedule daily auto-publish
        try:
            import schedule as _sched
            import threading as _threading
            from scripts.daily_publish import run_daily_publish

            publish_time = os.getenv("DAILY_PUBLISH_TIME", "08:00")
            _sched.every().day.at(publish_time).do(
                lambda: (_add_log("Daily publish started", "INFO"),
                         run_daily_publish(),
                         _add_log("Daily publish complete", "INFO"))
            )

            def _sched_loop():
                while True:
                    _sched.run_pending()
                    import time as _t; _t.sleep(30)

            t = _threading.Thread(target=_sched_loop, daemon=True, name="daily-publisher")
            t.start()
            _add_log(f"Daily publish scheduled at {publish_time} every day", "INFO")
        except Exception as e:
            _add_log(f"Daily publish scheduler failed: {e}", "WARNING")

        # Schedule weekly newsletter (every Monday at 08:00)
        try:
            import schedule as _sched3
            import threading as _th3
            from core.email_funnel import send_weekly_newsletter

            def _weekly_newsletter():
                _add_log("Weekly newsletter starting", "INFO")
                r = send_weekly_newsletter()
                _add_log(f"Weekly newsletter: {r.get('status','?')} — {r.get('subject','')[:50]}", "INFO")

            _sched3.every().monday.at("08:00").do(_weekly_newsletter)

            def _sched3_loop():
                while True:
                    _sched3.run_pending()
                    import time as _t; _t.sleep(60)

            _th3.Thread(target=_sched3_loop, daemon=True,
                        name="newsletter-scheduler").start()
            _add_log("Weekly newsletter scheduled every Monday 08:00", "INFO")
        except Exception as e:
            _add_log(f"Newsletter scheduler failed: {e}", "WARNING")

        # ── Week 5 daily goal report scheduler ─────────────────────────────────
        try:
            import schedule as _sched5
            import threading as _th5
            from core.goal_tracker import GoalTracker

            def _daily_goal_report():
                GoalTracker.get().send_daily_report()
                _add_log("Daily goal report sent", "INFO")

            _sched5.every().day.at("07:00").do(_daily_goal_report)

            def _sched5_loop():
                while True:
                    _sched5.run_pending()
                    import time as _t; _t.sleep(60)

            _th5.Thread(target=_sched5_loop, daemon=True, name="goal-report-scheduler").start()
            _add_log("Daily goal report scheduled at 07:00", "INFO")
        except Exception as e:
            _add_log(f"Goal report scheduler failed: {e}", "WARNING")

        # ── Auto-start Week 5 engines ───────────────────────────────────────────
        try:
            from core.goal_tracker import GoalTracker  # noqa: F811
            GoalTracker.get().start()
            _add_log("GoalTracker started — daily goal reports at 07:00", "INFO")
        except Exception as e:
            _add_log(f"GoalTracker start failed: {e}", "WARNING")

        # ── Week 9: Money Command Center ────────────────────────────────────
        try:
            from pathlib import Path as _P9
            (_P9(__file__).parent.parent / "data").mkdir(exist_ok=True)
            _add_log("Week 9: Money Command Center ready — /api/money/summary reads the board's ledger", "INFO")
        except Exception as e:
            _add_log(f"Week 9 init failed: {e}", "WARNING")

        # ── Week 8: Auto-start engines ──────────────────────────────────────
        try:
            from core.trending import TrendingEngine
            TrendingEngine.get().start()
            _add_log("TrendingEngine started — refreshing every 2 hours", "INFO")
        except Exception as e:
            _add_log(f"TrendingEngine start failed: {e}", "WARNING")

        try:
            from core.autopilot import AutopilotEngine
            AutopilotEngine.get().start()
            _add_log("AutopilotEngine loop started (enable via /api/autopilot/enable)", "INFO")
        except Exception as e:
            _add_log(f"AutopilotEngine start failed: {e}", "WARNING")

        # ── Week 7: Content Calendar auto-start ────────────────────────────────
        try:
            from core.content_calendar import ContentCalendar
            cal = ContentCalendar.get()
            cal.start()
            if not cal._calendar:
                import threading as _calth
                _calth.Thread(target=cal.generate_week, daemon=True).start()
            _add_log("ContentCalendar started", "INFO")
        except Exception as e:
            _add_log(f"ContentCalendar start failed: {e}", "WARNING")

        # The daily revenue message is the board's, at 07:00 New York time
        # (start_board_scheduler). POST /api/revenue/send-report sends the old
        # report on request; nothing schedules it.

        # ── Week 6: Performance dashboard refresh every 4 hours ─────────────────
        try:
            import schedule as _sched6
            import threading as _th6
            from core.performance import get_dashboard

            def _perf_refresh():
                get_dashboard()
                _add_log("Performance dashboard refreshed", "INFO")

            _sched6.every(4).hours.do(_perf_refresh)

            def _sched6_loop():
                while True:
                    _sched6.run_pending()
                    import time as _t; _t.sleep(60)

            _th6.Thread(target=_sched6_loop, daemon=True, name="perf-refresh").start()
            _add_log("Performance dashboard refresh scheduled every 4 hours", "INFO")
        except Exception as e:
            _add_log(f"Performance refresh scheduler failed: {e}", "WARNING")

        # ── NEXORA DB init ────────────────────────────────────────────────────────

        try:
            from core.nexora_db import init_db as _nx_init
            _nx_init()
            _add_log("NEXORA database initialised", "INFO")
        except Exception as e:
            _add_log(f"NEXORA DB init failed: {e}", "WARNING")

        _add_log("Background init complete — all engines running", "INFO")

    # Start background init thread BEFORE uvicorn (uvicorn.run blocks)
    _launch_th.Thread(target=_background_init, daemon=True, name="bg-init").start()

    uvicorn.run(
        "core.api:app",
        host="0.0.0.0",
        port=port,
        log_level="warning",
        reload=False,
    )


# ═════════════════════════════════════════════════════════════════════════════
# SHOPIFY INTEGRATION
# ─────────────────────────────────────────────────────────────────────────────
# OAuth:    GET  /api/shopify/oauth-url?shop=mystore.myshopify.com
#           GET  /api/shopify/callback?code=...&shop=...&hmac=...
# Status:   GET  /api/shopify/status
# Products: GET  /api/shopify/products
#           POST /api/shopify/products
# Orders:   GET  /api/shopify/orders
# Webhooks: POST /api/shopify/webhook
# Publish:  POST /api/shopify/publish-narai-product
# ═════════════════════════════════════════════════════════════════════════════

_PUBLIC_PATHS.add("/api/shopify/oauth-url")
_PUBLIC_PATHS.add("/api/shopify/callback")
_PUBLIC_PATHS.add("/api/shopify/webhook")


@app.get("/api/shopify/oauth-url")
async def shopify_oauth_url(shop: str = Query(..., description="mystore.myshopify.com")):
    """
    Step 1 of OAuth. Returns the Shopify authorization URL.
    Redirect the user's browser to the returned URL.
    """
    from core.shopify_client import get_oauth_url
    url = get_oauth_url(shop)
    return {"oauth_url": url, "shop": shop}


@app.get("/api/shopify/callback")
async def shopify_oauth_callback(
    code:  str = Query(...),
    shop:  str = Query(...),
    hmac:  str = Query(""),
    state: str = Query(""),
):
    """
    Step 2 of OAuth. Shopify redirects here after the user approves.
    Exchanges the code for a permanent access token and registers webhooks.
    """
    from core.shopify_client import exchange_code_for_token, register_webhooks
    import os

    result = exchange_code_for_token(shop, code)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error", "OAuth failed"))

    # Register all webhooks automatically after connecting
    base_url = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    webhooks = register_webhooks(base_url)
    registered = sum(1 for w in webhooks if w["registered"])

    logger.info(f"Shopify connected: {shop} — {registered}/{len(webhooks)} webhooks registered")

    return HTMLResponse(f"""
    <html><body style="font-family:sans-serif;text-align:center;padding:60px;background:#0d0d1a;color:#fff">
    <h1 style="color:#00e5b0">✅ Shopify Connected!</h1>
    <p><strong>{shop}</strong> is now linked to WheellsVerse.</p>
    <p style="color:#888">{registered}/{len(webhooks)} webhooks registered</p>
    <p><a href="/" style="color:#00e5b0">← Back to Dashboard</a></p>
    </body></html>
    """)


@app.get("/api/shopify/status")
async def shopify_status():
    """Return Shopify connection + store summary."""
    from core.shopify_client import get_status
    return get_status()


@app.get("/api/shopify/products")
async def shopify_list_products(limit: int = Query(50), status: str = Query("active")):
    """List all products in the Shopify store."""
    from core.shopify_client import list_products
    products = list_products(limit=limit, status=status)
    return {"products": products, "count": len(products)}


@app.post("/api/shopify/products")
async def shopify_create_product(request: Request):
    """
    Manually create a Shopify product.
    Body: {title, description, price, tags[], product_type}
    """
    from core.shopify_client import create_product
    body = await request.json()
    result = create_product(
        title=body.get("title", ""),
        description=body.get("description", ""),
        price=float(body.get("price", 0)),
        product_type=body.get("product_type", "Digital"),
        tags=body.get("tags", []),
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@app.put("/api/shopify/products/{product_id}")
async def shopify_update_product(product_id: int, request: Request):
    """Update an existing Shopify product. Body: {title, description, price, status, tags}"""
    from core.shopify_client import _api
    body = await request.json()
    update = {}
    if "title" in body:
        update["title"] = body["title"]
    if "description" in body:
        update["body_html"] = body["description"]
    if "price" in body:
        update["variants"] = [{"price": str(float(body["price"]))}]
    if "status" in body:
        update["status"] = body["status"]
    if "tags" in body:
        update["tags"] = body["tags"]
    resp = _api("PUT", f"products/{product_id}.json", {"product": update})
    product = resp.get("product", {})
    if not product.get("id"):
        raise HTTPException(status_code=400, detail=resp.get("errors", "Update failed"))
    return {"success": True, "product_id": product.get("id"), "title": product.get("title")}


@app.delete("/api/shopify/products/{product_id}")
async def shopify_delete_product(product_id: int):
    """Delete a Shopify product by ID."""
    from core.shopify_client import _api
    _api("DELETE", f"products/{product_id}.json")
    return {"success": True, "deleted_id": product_id}


@app.get("/api/shopify/customers")
async def shopify_list_customers(limit: int = Query(50)):
    """List Shopify customers."""
    from core.shopify_client import _api
    resp = _api("GET", f"customers.json?limit={limit}")
    customers = resp.get("customers", [])
    return {
        "customers": [
            {
                "id": c.get("id"),
                "email": c.get("email"),
                "first_name": c.get("first_name"),
                "last_name": c.get("last_name"),
                "orders_count": c.get("orders_count", 0),
                "total_spent": c.get("total_spent", "0.00"),
                "created_at": c.get("created_at"),
                "tags": c.get("tags", ""),
            }
            for c in customers
        ],
        "count": len(customers),
    }


@app.get("/api/shopify/webhooks/status")
async def shopify_webhooks_status():
    """List all registered webhooks."""
    from core.shopify_client import _api
    resp = _api("GET", "webhooks.json")
    webhooks = resp.get("webhooks", [])
    return {
        "webhooks": [
            {
                "id": w.get("id"),
                "topic": w.get("topic"),
                "address": w.get("address"),
                "created_at": w.get("created_at"),
            }
            for w in webhooks
        ],
        "count": len(webhooks),
    }


@app.get("/api/shopify/orders")
async def shopify_list_orders(limit: int = Query(50), status: str = Query("any")):
    """List orders and revenue summary."""
    from core.shopify_client import list_orders, get_orders_summary
    summary = get_orders_summary()
    orders  = list_orders(limit=limit, status=status)
    return {"summary": summary, "orders": orders}


@app.post("/api/shopify/webhook")
async def shopify_webhook(request: Request, background_tasks: BackgroundTasks):
    """
    Receive Shopify webhook events.
    Topics handled: orders/create, orders/paid, products/create, app/uninstalled.
    """
    from core.shopify_client import _add_log

    payload   = await request.body()
    hmac_hdr  = request.headers.get("X-Shopify-Hmac-Sha256", "")
    topic     = request.headers.get("X-Shopify-Topic", "")
    shop_hdr  = request.headers.get("X-Shopify-Shop-Domain", "")

    # Verify HMAC
    if hmac_hdr:
        from core.shopify_client import verify_webhook_hmac
        if not verify_webhook_hmac(payload, hmac_hdr):
            logger.warning(f"Shopify webhook HMAC mismatch — topic={topic}")
            raise HTTPException(status_code=401, detail="Invalid HMAC")

    try:
        data = json.loads(payload)
    except Exception:
        data = {}

    logger.info(f"Shopify webhook: {topic} from {shop_hdr}")
    _add_log(f"Webhook received: {topic} from {shop_hdr}")

    def _handle():
        try:
            if topic == "orders/paid":
                order_id   = data.get("id")
                total      = data.get("total_price")
                customer   = data.get("customer", {})
                email      = customer.get("email", "")
                first_name = customer.get("first_name", "")
                _add_log(f"💰 Order paid: #{order_id} ${total} — {email}")

                # ── ConvertKit: tag buyer (upgrade #19) ──────────────────────
                if email:
                    try:
                        from core.convertkit import add_subscriber
                        line_items = data.get("line_items", [])
                        product_names = [li.get("title","") for li in line_items]
                        tags = ["customer", "buyer"] + [f"bought:{n[:40]}" for n in product_names if n]
                        add_subscriber(email, first_name=first_name, tags=tags, fields={
                            "order_id": str(order_id),
                            "order_total": str(total),
                        })
                        _add_log(f"📧 ConvertKit: subscribed buyer {email}")
                    except Exception as ck_err:
                        _add_log(f"ConvertKit capture error: {ck_err}", "WARNING")

                # ── Digital fulfillment: email any digital products as PDFs ──
                try:
                    from core.store_delivery import deliver_shopify_order
                    result = deliver_shopify_order(data)
                    if result.get("delivered"):
                        for d in result["delivered"]:
                            _add_log(f"📩 Sent '{d['label']}' to {d['email']} ({len(d['files'])} file{'s' if len(d['files'])>1 else ''})")
                    if result.get("skipped"):
                        for s in result["skipped"]:
                            _add_log(f"  ⊙ skipped '{s['title']}': {s['reason']}", "INFO")
                except Exception as df_err:
                    _add_log(f"Digital delivery error: {df_err}", "ERROR")

                # ── Auto-restock: trigger new product publish in background ──
                # Debounced: skip if last restock was <5min ago to prevent quota burn during viral spikes.
                try:
                    from core.narai_shopify_engine import run_autopilot_session
                    restock_stamp = ROOT / "data" / "last_autorestock.ts"
                    now_ts = time.time()
                    last_ts = restock_stamp.stat().st_mtime if restock_stamp.exists() else 0
                    if now_ts - last_ts < 300:
                        _add_log(f"♻️ Auto-restock skipped (cooldown, {int(now_ts - last_ts)}s since last)")
                    else:
                        restock_stamp.parent.mkdir(parents=True, exist_ok=True)
                        restock_stamp.touch()
                        run_autopilot_session(num_digital=1, num_pod=0, num_services=0, num_subscriptions=0)
                        _add_log("♻️ Auto-restock: queued 1 new product after sale")
                except Exception as rs_err:
                    _add_log(f"Auto-restock error: {rs_err}", "WARNING")

            elif topic == "orders/create":
                order_id = data.get("id")
                _add_log(f"🛒 New order created: #{order_id}")

            elif topic == "products/create":
                product_id = data.get("id")
                title      = data.get("title", "")
                _add_log(f"📦 Product created: '{title}' (ID {product_id})")

            elif topic == "app/uninstalled":
                # Clear token on uninstall
                from core.shopify_client import TOKEN_FILE
                if TOKEN_FILE.exists():
                    TOKEN_FILE.unlink()
                _add_log("⚠️ Shopify app uninstalled — token cleared", "WARNING")

            elif topic == "customers/data_request":
                # GDPR: shop owner requested data export for a customer.
                # We don't store customer PII beyond order line-items already in Shopify;
                # log + 200 satisfies Shopify's compliance contract.
                customer_id = (data.get("customer") or {}).get("id")
                _add_log(f"GDPR data_request received for customer {customer_id}", "INFO")

            elif topic == "customers/redact":
                # GDPR: erase customer PII (auto-fires 10 days after deletion request).
                customer_id = (data.get("customer") or {}).get("id")
                _add_log(f"GDPR customers/redact received for customer {customer_id}", "INFO")

            elif topic == "shop/redact":
                # GDPR: erase shop data (auto-fires 48h after app uninstall).
                shop_id = data.get("shop_id")
                _add_log(f"GDPR shop/redact received for shop {shop_id}", "INFO")

        except Exception as e:
            _add_log(f"Webhook handler error ({topic}): {e}", "ERROR")

    background_tasks.add_task(_handle)
    return {"status": "ok"}


@app.post("/api/shopify/publish-narai-product")
async def shopify_publish_narai_product(request: Request):
    """
    Publish a NarAI product package to Shopify.
    Body: the full product package JSON from build_complete_product_package()
          or pass {"package_path": "/path/to/package.json"} to load from disk.
    """
    from core.shopify_client import publish_narai_product, is_connected

    if not is_connected():
        raise HTTPException(
            status_code=400,
            detail="Shopify not connected. Visit /api/shopify/oauth-url?shop=yourstore.myshopify.com to connect.",
        )

    body = await request.json()

    # Load from disk if package_path provided
    if "package_path" in body and not body.get("title"):
        pkg_path = Path(body["package_path"])
        if not pkg_path.exists():
            raise HTTPException(status_code=404, detail=f"Package not found: {pkg_path}")
        body = json.loads(pkg_path.read_text())

    result = publish_narai_product(body)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@app.post("/api/shopify/discount")
async def shopify_create_discount(request: Request):
    """
    Create a discount code.
    Body: {title, code, percent_off?, amount_off?, usage_limit?, ends_at?}
    """
    from core.shopify_client import create_discount_code
    body = await request.json()
    result = create_discount_code(
        title=body.get("title", "Discount"),
        code=body.get("code", ""),
        percent_off=float(body.get("percent_off", 0)),
        amount_off=float(body.get("amount_off", 0)),
        usage_limit=int(body.get("usage_limit", 100)),
        ends_at=body.get("ends_at", ""),
    )
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("error"))
    return result


@app.post("/api/shopify/register-webhooks")
async def shopify_register_webhooks():
    """Re-register all Shopify webhooks (call after changing server URL)."""
    from core.shopify_client import register_webhooks, is_connected
    if not is_connected():
        raise HTTPException(status_code=400, detail="Shopify not connected")
    import os
    base_url = os.getenv("RAILWAY_PUBLIC_URL", "").rstrip("/")
    results  = register_webhooks(base_url)
    return {"webhooks": results, "registered": sum(1 for w in results if w["registered"])}


# ══════════════════════════════════════════════════════════════════════════════
# SHOPIFY AUTOPILOT ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

_PUBLIC_PATHS.add("/api/shopify-autopilot/status")
_PUBLIC_PATHS.add("/api/shopify-autopilot/log")

# /api/sa/* — short aliases used by the dashboard
for _p in ["/api/sa/status", "/api/sa/store", "/api/sa/products", "/api/sa/funnel",
           "/api/sa/performance", "/api/sa/log",
           ]:
    _PUBLIC_PATHS.add(_p)


@app.get("/api/shopify-autopilot/status")
async def shopify_autopilot_status():
    """Current Shopify autopilot state — phase, progress, stats."""
    from core.narai_shopify_autopilot import get_shopify_autopilot_status
    return get_shopify_autopilot_status()


@app.post("/api/shopify-autopilot/start")
async def shopify_autopilot_start(request: Request):
    """
    Start a Shopify autopilot session in the background.
    Optional body: {media_mode: bool, intelligence_mode: bool}
    """
    from core.narai_shopify_autopilot import start_shopify_autopilot_background
    try:
        body = await request.json()
    except Exception:
        body = {}
    media_mode       = bool(body.get("media_mode", False))
    intelligence_mode = bool(body.get("intelligence_mode", False))
    return start_shopify_autopilot_background(
        media_mode=media_mode,
        intelligence_mode=intelligence_mode,
    )


@app.post("/api/shopify-autopilot/stop")
async def shopify_autopilot_stop():
    """Signal the Shopify autopilot to stop after the current phase."""
    from core.narai_shopify_autopilot import stop_shopify_autopilot
    return stop_shopify_autopilot()


@app.get("/api/shopify-autopilot/log")
async def shopify_autopilot_log(limit: int = 100):
    """Recent Shopify autopilot log entries (newest first)."""
    from core.narai_shopify_autopilot import get_shopify_autopilot_logs
    return {"logs": get_shopify_autopilot_logs(limit=limit)}


@app.get("/api/shopify-autopilot/products")
async def shopify_autopilot_products():
    """Products created in the current/last Shopify autopilot session."""
    from core.narai_shopify_autopilot import _sa_load
    state = _sa_load()
    return {
        "products":    state.get("today_products", []),
        "total":       len(state.get("today_products", [])),
        "session_id":  state.get("session_id"),
    }


@app.get("/api/shopify-autopilot/funnel")
async def shopify_autopilot_funnel():
    """The active 5-step monetization funnel built by the autopilot."""
    from core.funnel_builder import get_active_funnel
    funnel = get_active_funnel()
    if not funnel:
        return {"funnel": None, "message": "No funnel built yet — run a session first"}
    return {"funnel": funnel}


@app.get("/api/shopify-autopilot/performance")
async def shopify_autopilot_performance():
    """Performance insights and learning from recent sessions."""
    from pathlib import Path
    import json
    learning_file = Path(__file__).parent.parent / "data" / "shopify_learning.json"
    if not learning_file.exists():
        return {"insights": [], "message": "No performance data yet"}
    try:
        insights = json.loads(learning_file.read_text())
        return {"insights": insights[:10]}
    except Exception:
        return {"insights": [], "error": "Failed to read learning file"}


@app.post("/api/shopify-autopilot/trend-scan")
async def shopify_autopilot_trend_scan():
    """Trigger an immediate viral trend scan and return opportunities."""
    from core.viral_trend_engine import run_trend_scan
    opportunities = run_trend_scan(refresh=True)
    return {
        "opportunities": opportunities,
        "count":         len(opportunities),
    }


# ── /api/sa/* short aliases (used by Shopify Autopilot dashboard tab) ─────────

@app.get("/api/sa/status")
async def sa_status():
    from core.narai_shopify_autopilot import get_shopify_autopilot_status
    return get_shopify_autopilot_status()

@app.get("/api/sa/store")
async def sa_store():
    from core.shopify_client import get_status, list_products
    from core.narai_shopify_autopilot import _sa_load
    status = get_status()
    state  = _sa_load()
    products = list_products(limit=50)
    return {
        "connected":           status.get("connected", False),
        "shop":                status.get("shop", ""),
        "total_products":      status.get("products_count", len(products)),
        "total_revenue_today": status.get("total_revenue", 0),
        "total_orders":        status.get("total_orders", 0),
        "products":            [
            {
                "id":           p.get("id"),
                "title":        p.get("title"),
                "price":        float(p["variants"][0]["price"]) if p.get("variants") else 0,
                "product_type": p.get("product_type", ""),
                "status":       p.get("status"),
                "image":        (p.get("image") or {}).get("src", ""),
            }
            for p in products
        ],
        "session_id":   state.get("session_id"),
        "session_phase": state.get("phase", "idle"),
    }

@app.post("/api/sa/start")
async def sa_start(request: Request):
    from core.narai_shopify_autopilot import start_shopify_autopilot_background
    try:
        body = await request.json()
    except Exception:
        body = {}
    return start_shopify_autopilot_background(
        media_mode=bool(body.get("media_mode", False)),
        intelligence_mode=bool(body.get("intelligence_mode", False)),
    )

@app.post("/api/sa/stop")
async def sa_stop():
    from core.narai_shopify_autopilot import stop_shopify_autopilot
    return stop_shopify_autopilot()

@app.get("/api/sa/products")
async def sa_products():
    from core.narai_shopify_autopilot import _sa_load
    state = _sa_load()
    return {"products": state.get("today_products", []), "total": len(state.get("today_products", []))}

@app.get("/api/sa/funnel")
async def sa_funnel():
    try:
        from core.funnel_builder import get_active_funnel
        funnel = get_active_funnel()
        return {"funnel": funnel} if funnel else {"funnel": None, "message": "No funnel yet"}
    except Exception:
        return {"funnel": None, "message": "Funnel builder not available"}

@app.get("/api/sa/trend-scan")
async def sa_trend_scan_get():
    """Cache read. Performs NO work: no scrape, no LLM call, no write.

    It used to call run_trend_scan(refresh=False), which returns the cache only when the cache is
    truthy and otherwise falls through to the full scrape, the LLM classification and a write of
    data/viral_trends.json. So on a cold cache this "read" spent money and mutated state — and
    SameSite=Lax deliberately sends the session cookie on top-level GET navigation, which means a
    link was enough to trigger it. Being owner-only does not fix a side-effecting GET; only removing
    the side effect does.

    The timeout and the worker thread went with it. Both existed to survive work this endpoint no
    longer does, and a timeout on a file read would only have converted a plain failure into a
    fabricated empty success.

    Refreshing is POST /api/sa/trend-scan, which is owner-authenticated and carries the CSRF guard.
    """
    from core.viral_trend_engine import cached_opportunities
    status, opps, saved_at = cached_opportunities()
    return {"status": status, "opportunities": opps, "count": len(opps),
            "saved_at": saved_at,
            "refresh_with": "POST /api/sa/trend-scan"}


@app.post("/api/sa/trend-scan")
async def sa_trend_scan_post():
    """Force-refresh trend scan. Real work happens here (scraping +
    classification + ranking) — can legitimately take 20-25s. Still
    capped at 30s and run off-thread so we never block the event loop.

    TODO(phase-b): convert to BackgroundTasks pattern with a job_id
    return like /api/shopify/agents/dispatch. Polled via GET /jobs/{id}.
    The synchronous request shape here is a holdover from before async
    handling existed in this codebase."""
    import asyncio
    from core.viral_trend_engine import run_trend_scan
    try:
        opps = await asyncio.wait_for(
            asyncio.to_thread(run_trend_scan, refresh=True),
            timeout=30.0,
        )
    except asyncio.TimeoutError:
        return {"opportunities": [], "count": 0,
                "error": "refresh timeout (>30s) — backend scrape exceeded budget"}
    return {"opportunities": opps, "count": len(opps)}

@app.get("/api/sa/performance")
async def sa_performance():
    from pathlib import Path as _Path
    lf = _Path(__file__).parent.parent / "data" / "shopify_learning.json"
    try:
        import json as _json
        insights = _json.loads(lf.read_text()) if lf.exists() else []
        return {"insights": insights[:10]}
    except Exception:
        return {"insights": []}

@app.get("/api/sa/log")
async def sa_log(limit: int = 80):
    from core.narai_shopify_autopilot import get_shopify_autopilot_logs
    return {"logs": get_shopify_autopilot_logs(limit=limit)}

@app.post("/api/sa/setup-boutique")
async def sa_setup_boutique():
    """Set up Shopify boutique collections and pages."""
    from core.narai_shopify_engine import create_boutique_collections, create_boutique_page
    try:
        cols  = create_boutique_collections()
        page  = create_boutique_page()
        return {"success": True, "collections": len(cols), "page": bool(page)}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ══════════════════════════════════════════════════════════════════════════════
# NARAI POD ENGINE ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

for _p in ["/api/pod/status", 
           "/api/pod/memory", "/api/pod/log"]:
    _PUBLIC_PATHS.add(_p)


@app.get("/api/pod/status")
async def pod_status():
    """Current NarAI POD session status."""
    from core.narai_pod_engine import get_pod_session_status
    return get_pod_session_status()


@app.post("/api/pod/start")
async def pod_start(request: Request, background_tasks: BackgroundTasks):
    """Start a NarAI POD creation session in the background."""
    from core.narai_pod_engine import get_pod_session_status, run_pod_session
    if get_pod_session_status().get("running"):
        return {"started": False, "reason": "Session already running"}
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    target = int(body.get("target", 10))
    product_types = body.get("product_types") or None
    background_tasks.add_task(run_pod_session, target=target, product_types=product_types)
    return {"started": True, "target": target}


@app.post("/api/pod/stop")
async def pod_stop():
    """Signal the POD session to stop after the current product."""
    from core.narai_pod_engine import _session_state
    _session_state["products_target"] = _session_state.get("products_created", 0)
    return {"stopping": True}


@app.get("/api/pod/memory")
async def pod_memory():
    """Return NarAI product memory stats."""
    from core.narai_pod_engine import get_pod_memory_stats
    return get_pod_memory_stats()


@app.get("/api/pod/log")
async def pod_log(limit: int = 50):
    """Return recent POD session log entries."""
    from core.narai_pod_engine import _session_state
    return {"log": _session_state.get("log", [])[-limit:]}


# ── Media Engine endpoints ────────────────────────────────────────────────────

@app.post("/api/shopify/media/generate/{product_id}")
async def shopify_generate_media(product_id: int, request: Request, background_tasks: BackgroundTasks):
    """
    Trigger media generation (cover images + 3D mockup + video) for an existing
    Shopify product and upload everything automatically.
    Body (optional): {title, tagline, _product_type_key, _niche}
    """
    try:
        body = await request.json()
    except Exception:
        body = {}

    def _do_media():
        try:
            from core.media_engine import generate_and_upload
            result = generate_and_upload(product_id, body)
            logger.info(f"Media generated for product {product_id}: {result}")
        except Exception as e:
            logger.error(f"Media generation error for {product_id}: {e}")

    background_tasks.add_task(_do_media)
    return {
        "status": "generating",
        "product_id": product_id,
        "message": "Media generation started in background — check product in Shopify admin in 2–5 minutes",
    }


@app.post("/api/shopify/media/generate-batch")
async def shopify_generate_media_batch(request: Request, background_tasks: BackgroundTasks):
    """
    Generate media for multiple products at once.
    Body: {products: [{product_id, title, tagline, _product_type_key}, ...]}
    """
    body = await request.json()
    products = body.get("products", [])

    def _do_batch():
        from core.media_engine import generate_and_upload
        import time as _time
        for p in products:
            pid = p.get("product_id")
            if not pid:
                continue
            try:
                generate_and_upload(int(pid), p)
                logger.info(f"Batch media done for product {pid}")
            except Exception as e:
                logger.error(f"Batch media error for {pid}: {e}")
            _time.sleep(2)

    background_tasks.add_task(_do_batch)
    return {"status": "batch_generating", "product_count": len(products)}


# ── Store Intelligence endpoints ──────────────────────────────────────────────

@app.post("/api/shopify/intelligence/analyze")
async def shopify_intelligence_analyze():
    """
    Run a full store analysis: revenue per category, niche gaps, dead stock, top products.
    Caches result to data/store_intelligence.json.
    """
    from core.store_intelligence import analyze_store
    result = analyze_store()
    if "error" in result:
        raise HTTPException(status_code=500, detail=result["error"])
    return result


@app.get("/api/shopify/intelligence/opportunities")
async def shopify_intelligence_opportunities():
    """Cache read. Performs NO work: no live Shopify pull, no write.

    Same defect as GET /api/sa/trend-scan and the same fix. `if not analysis: analysis =
    analyze_store()` made a documented "return from the last cached analysis" pull live store data
    and rewrite data/store_intelligence.json whenever the cache happened to be cold. A GET must not
    decide to do the expensive thing because the cheap thing was unavailable — it must say so.

    Refreshing is POST /api/shopify/intelligence/analyze, which is owner-authenticated.
    """
    from core.store_intelligence import get_cached_analysis, score_opportunities
    analysis = get_cached_analysis()
    if not analysis:
        return {"status": "UNAVAILABLE", "opportunities": [], "count": 0,
                "analyzed_at": None, "store_summary": {},
                "refresh_with": "POST /api/shopify/intelligence/analyze"}
    opportunities = score_opportunities(analysis)
    return {
        "status": "OK",
        "opportunities": opportunities,
        "count": len(opportunities),
        "analyzed_at": analysis.get("analyzed_at"),
        "store_summary": {
            "total_products": analysis.get("total_products"),

            "total_revenue":  analysis.get("total_revenue"),
            "total_orders":   analysis.get("total_orders"),
            "gaps_count":     len(analysis.get("category_gaps", [])),
        },
    }


@app.post("/api/shopify/intelligence/autopilot")
async def shopify_intelligence_autopilot(request: Request, background_tasks: BackgroundTasks):
    """
    Run the full intelligence autopilot:
    Analyze store → Score opportunities → Publish best products → (optional) Generate media.
    Body: {n_products: int, media_mode: bool}
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    n_products = int(body.get("n_products", 5))
    media_mode = bool(body.get("media_mode", False))

    def _do_intel():
        from core.store_intelligence import run_intelligence_autopilot
        run_intelligence_autopilot(n_products=n_products, media_mode=media_mode)

    background_tasks.add_task(_do_intel)
    return {
        "status": "started",
        "n_products": n_products,
        "media_mode": media_mode,
        "message": "Intelligence autopilot running in background — check logs for progress",
    }


@app.get("/api/shopify/intelligence/status")
async def shopify_intelligence_status():
    """Return the last cached store intelligence analysis."""
    from core.store_intelligence import get_cached_analysis
    analysis = get_cached_analysis()
    if not analysis:
        return {"available": False, "message": "No analysis yet — run /api/shopify/intelligence/analyze first"}
    return {"available": True, **analysis}


# ══════════════════════════════════════════════════════════════════════════════
# SHOPIFY AGENT WORKFORCE ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.post("/api/shopify/agents/start")
async def shopify_agents_start(request: Request, background_tasks: BackgroundTasks):
    """Start the full AI Agent Workforce (all 10 agents)."""
    from core.shopify_agent_workforce import start_workforce, start_upgrade_scheduler
    try:
        body = await request.json()
    except Exception:
        body = {}
    upgrade_interval = float(body.get("upgrade_interval_hours", 6.0))

    result = start_workforce()

    def _sched():
        start_upgrade_scheduler(interval_hours=upgrade_interval)
    if result.get("started"):
        background_tasks.add_task(_sched)

    return result


@app.post("/api/shopify/agents/stop")
async def shopify_agents_stop():
    """Stop the AI Agent Workforce."""
    from core.shopify_agent_workforce import stop_workforce
    return stop_workforce()


@app.get("/api/shopify/agents/status")
async def shopify_agents_status():
    """Get current status of all agents, queue size, and recent task log."""
    from core.shopify_agent_workforce import workforce_status
    return workforce_status()


@app.post("/api/shopify/agents/dispatch")
async def shopify_agents_dispatch(request: Request):
    """
    Manually dispatch a task to a specific agent.
    Body: {agent_type, action, payload?, priority?}
    Agents: ThemeAgent, BoutiqueAgent, SEOAgent, CopywriterAgent, PricingAgent,
            ProductResearchAgent, FunnelAgent, ReviewAgent, MonitorAgent, UpgradeAgent
    """
    body = await request.json()
    from core.shopify_agent_workforce import dispatch_task, PRIORITY_MEDIUM
    task_id = dispatch_task(
        agent_type=body.get("agent_type", "UpgradeAgent"),
        action=body.get("action", "run_upgrade_cycle"),
        payload=body.get("payload", {}),
        priority=int(body.get("priority", PRIORITY_MEDIUM)),
    )
    return {"task_id": task_id, "queued": True}


@app.post("/api/shopify/agents/upgrade-now")
async def shopify_agents_upgrade_now():
    """Trigger an immediate full upgrade cycle across all agents."""
    from core.shopify_agent_workforce import dispatch_task, PRIORITY_HIGH
    task_id = dispatch_task("UpgradeAgent", "run_upgrade_cycle", {}, PRIORITY_HIGH)
    return {"task_id": task_id, "message": "Full upgrade cycle queued for immediate execution"}


@app.get("/api/shopify/agents/logs")
async def shopify_agents_logs(limit: int = 50):
    """Get recent agent activity logs."""
    from core.shopify_agent_workforce import _load_json, AGENT_LOG_FILE, TASK_LOG_FILE
    return {
        "agent_logs": _load_json(AGENT_LOG_FILE, [])[:limit],
        "task_logs":  _load_json(TASK_LOG_FILE, [])[:min(limit, 20)],
    }


# ══════════════════════════════════════════════════════════════════════════════
# NARAI SCHEDULE ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

# INCIDENT 2026-09-08 — this file used to carry:
#
#     _PUBLIC_PATHS.add("/api/narai/schedules")
#
# the SECOND of two independent exemptions that made the scheduler anonymous (the other was a
# missing trailing slash in api_key_middleware's _PUBLIC_PREFIXES). Removing either one alone would
# have looked like a fix while the subtree stayed open, which is why both are named here and there.
# The scheduler now falls under the ordinary /api owner check: owner API key, or an owner session.


def _refuse_verifier_on_consequential_action(request: Request) -> None:
    """Defence in depth for the two consequential scheduler routes.

    api_key_middleware already admits only an owner, and a release verifier is not part of the /api
    policy on App A — so this refuses nothing today. It exists so that if /api is ever extended to
    accept a verifier (the role's whole purpose is reading protected surfaces), enabling a schedule
    and running a job do not silently come with it. A verifier holds SCOPE_READ and SCOPE_VERIFY and
    none of MUTATING_SCOPES; changing a cadence or dispatching a job is neither."""
    if _release_verifier_ok(request):
        raise HTTPException(
            status_code=403,
            detail="release verifier is read-only: it may not change or trigger a schedule")


@app.get("/api/narai/schedules")
async def narai_get_schedules():
    """List all NarAI scheduled tasks with status, next run, last run."""
    from core.narai_scheduler import get_schedules, get_schedule_stats, state_status
    # Order matters. state_status() reports the provenance of the LAST load, so the load must happen
    # first — evaluated inside the dict literal it described the PREVIOUS request's read.
    schedules = get_schedules()
    stats = get_schedule_stats()
    return {
        "state":     state_status(),
        "schedules": schedules,
        "stats":     stats,
    }


@app.patch("/api/narai/schedules/{schedule_id}")
async def narai_update_schedule(schedule_id: str, request: Request,
                                _v: None = Depends(_refuse_verifier_on_consequential_action)):
    """
    Enable/disable a schedule or change its run time.
    Body: {enabled?: bool, time?: "HH:MM"}
    """
    from core.narai_scheduler import update_schedule
    body    = await request.json()
    enabled = body.get("enabled")
    t       = body.get("time")
    result  = update_schedule(schedule_id, enabled=enabled, time=t)
    if not result:
        raise HTTPException(status_code=404, detail=f"Schedule not found: {schedule_id}")
    return result


@app.post("/api/narai/schedules/{schedule_id}/trigger")
async def narai_trigger_schedule(schedule_id: str, request: Request,
                                 _v: None = Depends(_refuse_verifier_on_consequential_action)):
    """Manually trigger a schedule right now (runs in background)."""
    from core.narai_scheduler import trigger_schedule
    result = trigger_schedule(schedule_id)
    if not result.get("success"):
        raise HTTPException(status_code=400, detail=result.get("message"))
    return result


@app.get("/api/narai/schedules/stats")
async def narai_schedule_stats():
    """Quick summary stats for the schedule dashboard."""
    from core.narai_scheduler import get_schedule_stats
    return get_schedule_stats()


# ══════════════════════════════════════════════════════════════════════════════
# NARAI CORE ENGINE ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/api/narai/status")
async def narai_core_status():
    """Return NarAI system state: revenue, audience, assets, last goal, cycle count."""
    try:
        from core.narai_memory_manager import load_state
        from core.settings import settings
        state = load_state()
        return {
            "status":   "online",
            "state":    state,
            "settings": settings.summary(),
        }
    except Exception as e:
        logger.error(f"narai_core_status error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/run")
async def narai_core_run(background_tasks: BackgroundTasks):
    """
    Run one full NarAI autonomous cycle in the background.
    Cycle: State → Goal → Plan → Execute → Evaluate → Learn
    """
    try:
        from core.narai_core import get_narai_core
        core = get_narai_core()

        def _run():
            try:
                result = core.run_cycle()
                logger.info(f"NarAI Core cycle complete: {result.get('metrics')}")
            except Exception as exc:
                logger.error(f"NarAI Core cycle error: {exc}")

        background_tasks.add_task(_run)
        return {"started": True, "message": "NarAI Core cycle started in background"}
    except Exception as e:
        logger.error(f"narai_core_run error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/narai/revenue")
async def narai_revenue_run(background_tasks: BackgroundTasks):
    """
    Run one full revenue loop in the background.
    Loop: Shopify session → POD top-up → Stripe snapshot → memory update
    """
    try:
        from core.revenue_loop import get_revenue_loop
        loop = get_revenue_loop()

        def _run():
            try:
                result = loop.run()
                logger.info(
                    f"Revenue loop complete: "
                    f"shopify={result['shopify'].get('status')} "
                    f"pod={result['pod'].get('status')} "
                    f"errors={result['errors_count']}"
                )
            except Exception as exc:
                logger.error(f"Revenue loop error: {exc}")

        background_tasks.add_task(_run)
        return {"started": True, "message": "Revenue loop started in background"}
    except Exception as e:
        logger.error(f"narai_revenue_run error: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ══════════════════════════════════════════════════════════════════════════════
# EMAIL SUBSCRIBE ENDPOINT
# ══════════════════════════════════════════════════════════════════════════════

class SubscribeRequest(BaseModel):
    email: str
    first_name: str = ""
    tags: list = []

_PUBLIC_PATHS.add("/api/subscribe")

@app.post("/api/subscribe")
async def email_subscribe(req: SubscribeRequest):
    """
    Add an email subscriber via ConvertKit.
    Called from the blog HTML email capture form.
    """
    import re as _re
    if not req.email or not _re.match(r"[^@]+@[^@]+\.[^@]+", req.email):
        raise HTTPException(status_code=400, detail="Invalid email address")
    try:
        from core.convertkit import ConvertKitClient
        ck = ConvertKitClient()
        result = ck.subscribe(email=req.email, first_name=req.first_name, tags=req.tags)
        logger.info(f"New subscriber: {req.email}")
        return {"subscribed": True, "email": req.email, "result": result}
    except Exception as e:
        logger.warning(f"ConvertKit subscribe failed for {req.email}: {e}")
        # Don't expose internal errors — return success to user regardless
        return {"subscribed": True, "email": req.email}


# ── NarAI v2 — routes + auth under /api/v2/narai ──────────────────────────────
# Two-layer load: auth/health are pure-Python (always work); chat/memory/RAG need
# chromadb and degrade gracefully if it isn't installed in the current venv.
# ─── Router mount manifest ────────────────────────────────────────────────────────────────────
# Every optional router below is wrapped in try/except, so a missing dependency does not raise — it
# logs a warning and the routes silently never exist. Survivable for a feature; NOT survivable for a
# security audit. A venv without chromadb/litellm/cachetools/aiosqlite made ~120 production routes
# invisible, including 33 mutating /api/v2/narai routes and the /api/v2/narai/voice/ws WebSocket, and
# every audit in the 2026-09 security sequence ran against that smaller surface and reported success.
#
# So each attempt's outcome is RECORDED, not only logged. The security gate and the readiness probe
# both read this: a router marked required that did not mount is a failure, not a warning.
#
# Declared HERE, unconditionally, rather than inside `if _v2_auth_loaded:` — if the auth router
# itself fails to import, the manifest must still exist and say so, or the gate that reads it would
# raise AttributeError and be mistaken for a broken gate rather than a broken build.
ROUTER_MANIFEST: dict = {}

# Routers whose ABSENCE must fail a security gate. Each carries authenticated mutating routes, so a
# build without them serves a different, smaller application than the one that was audited.
REQUIRED_V2_ROUTERS = frozenset({
    "auth", "content", "sales", "research", "ops", "creative", "kdp", "voice", "briefing",
    "telegram_subscription", "insider_admin",
})


def _record_router(name: str, required: bool, mounted: bool, reason: str = "") -> None:
    ROUTER_MANIFEST[name] = {"required": required, "mounted": mounted, "reason": reason}


def _ws_store_persistent() -> bool:
    """False (the safe answer) if the v2 package did not import — never claim persistence we cannot
    demonstrate."""
    try:
        from narai.api.ws_auth import store_is_persistent
        return store_is_persistent()
    except Exception:
        return False


def router_manifest_status() -> tuple:
    """(ok, missing_required, detail). The one verdict the gate and readiness probe both use."""
    missing = sorted(n for n, r in ROUTER_MANIFEST.items()
                     if r.get("required") and not r.get("mounted"))
    unrecorded = sorted(REQUIRED_V2_ROUTERS - set(ROUTER_MANIFEST))
    # An unrecorded required router is as bad as a failed one: it means the mount loop never even
    # reached it, which is exactly what happens when an earlier import aborts the block.
    problems = missing + [f"{n} (never attempted)" for n in unrecorded]
    return (not problems), problems, dict(ROUTER_MANIFEST)


_v2_auth_loaded = False
try:
    from pydantic import BaseModel as _V2BaseModel
    from narai.api.auth import create_token as _v2_create_token, sign_in_with_supabase as _v2_sign_in

    class _V2LoginRequest(_V2BaseModel):
        email: str
        password: str

    @app.post("/api/v2/narai/auth/login")
    def _v2_login(req: _V2LoginRequest) -> dict:
        """Email/password login. Delegates verification to Supabase auth, then
        mints a NarAI-signed JWT carrying the user's UUID as `sub`. Mirrors
        the canonical login route in narai/api/main.py:104 — single source of
        truth for v2 auth shape."""
        user_id = _v2_sign_in(req.email, req.password)
        if not user_id:
            raise HTTPException(status_code=401, detail="Invalid email or password")
        return {"token": _v2_create_token(user_id)}

    @app.get("/api/v2/narai/health")
    def _v2_health() -> dict:
        return {"status": "ok", "v2_chat": _v2_auth_loaded and "_v2_chat_rt" in globals()}

    _v2_auth_loaded = True
    _record_router("auth", required=True, mounted=True)
    logger.info("NarAI v2 auth/health loaded at /api/v2/narai")
except Exception as _e:
    logger.warning(f"NarAI v2 auth not loaded: {_e}")
    _record_router("auth", required=True, mounted=False,
                   reason=f"{type(_e).__name__}: {_e}")

if _v2_auth_loaded:
    try:
        from narai.api.routes.chat import rt as _v2_chat_rt
        from narai.api.routes.memory import rag_rt as _v2_rag_rt, rt as _v2_memory_rt
        from narai.api.routes.skills_route import rt as _v2_skills_rt
        from narai.core.db import init_db as _v2_init_db
        from infra.brain.resilience import breaker_status as _v2_breaker_status

        app.include_router(_v2_chat_rt, prefix="/api/v2/narai")
        app.include_router(_v2_memory_rt, prefix="/api/v2/narai")
        app.include_router(_v2_rag_rt, prefix="/api/v2/narai")
        app.include_router(_v2_skills_rt, prefix="/api/v2/narai")

        # init_db is async; register it on FastAPI's lifespan so it runs inside
        # the event loop. Calling asyncio.run() here fails when uvicorn imports
        # core.api from within an already-running loop.
        # Migrated from deprecated @app.on_event to deferred-handler list that
        # the lifespan context manager iterates in documented order; _v2_init_db
        # MUST run before any scheduler that depends on initialised state.
        _register_startup(_v2_init_db)
        logger.info("NarAI v2 chat/memory/rag/skills loaded at /api/v2/narai")
    except Exception as _e:
        logger.warning(f"NarAI v2 chat/memory/rag not loaded (chromadb missing?): {_e}")

    # NarAI v2 Voice: WebSocket /voice/ws + voice client page /voice
    try:
        from narai.api.routes.voice import rt as _v2_voice_rt
        app.include_router(_v2_voice_rt, prefix="/api/v2/narai")
        logger.info("NarAI v2 voice loaded at /api/v2/narai/voice + /api/v2/narai/voice/ws")
    except Exception as _e:
        logger.warning(f"NarAI v2 voice not loaded: {_e}")

    # NarAI v2 Trading (Phase 1): forecast / sentiment / backtest / paper broker
    try:
        from narai.api.routes.trading import rt as _v2_trading_rt
        app.include_router(_v2_trading_rt, prefix="/api/v2/narai")
        logger.info("NarAI v2 trading loaded at /api/v2/narai/trading")
    except Exception as _e:
        logger.warning(f"NarAI v2 trading not loaded: {_e}")

    # Routers whose ABSENCE must fail a security gate rather than pass quietly. These carry
    # authenticated mutating routes; a build that ships without them is serving a different, smaller
    # application than the one that was audited.
    # ─── Router mount manifest ────────────────────────────────────────────────────────────────
    # Every optional router below is wrapped in try/except, so a missing dependency does not raise —
    # it logs a warning and the routes silently never exist. That is survivable for a feature, and
    # NOT survivable for a security audit: a venv without chromadb/litellm/cachetools/aiosqlite made
    # ~120 production routes invisible, including 33 mutating /api/v2/narai routes and the
    # /api/v2/narai/voice/ws WebSocket. Every audit in the 2026-09 security sequence ran against
    # that smaller surface and reported success.
    #
    # So the outcome of each attempt is RECORDED rather than only logged. ROUTER_MANIFEST is what
    # the security gate and the readiness probe both read: a router marked required that did not
    # mount is a failure, not a warning. `_router_manifest_status()` turns it into a verdict.
    # NarAI v2 Domains 2-7 + voice + briefing: content, sales, research, ops,
    # creative, kdp, voice, briefing. Each registered independently so a
    # missing optional dep (e.g. edge-tts) only breaks that domain's call
    # path, not the stack.
    for _domain_name, _module_path in [
        ("content",              "narai.api.routes.content"),
        ("sales",                "narai.api.routes.sales"),
        ("research",             "narai.api.routes.research"),
        ("ops",                  "narai.api.routes.ops"),
        ("creative",             "narai.api.routes.creative"),
        ("kdp",                  "narai.api.routes.kdp"),
        ("voice",                "narai.api.routes.voice"),
        ("briefing",             "narai.api.routes.briefing"),
        ("telegram_subscription", "narai.api.routes.telegram_subscription"),
        ("insider_admin",         "narai.api.routes.insider_admin"),
    ]:
        try:
            import importlib as _il
            _mod = _il.import_module(_module_path)
            app.include_router(_mod.rt, prefix="/api/v2/narai")
            logger.info(f"NarAI v2 {_domain_name} loaded at /api/v2/narai/{_domain_name}")
            _record_router(_domain_name, required=_domain_name in REQUIRED_V2_ROUTERS,
                           mounted=True)
        except Exception as _e:
            logger.warning(f"NarAI v2 {_domain_name} not loaded: {_e}")
            # The reason is kept because "not mounted" alone cannot be triaged: a missing optional
            # dependency, a syntax error and a renamed module all look identical from the route table.
            _record_router(_domain_name, required=_domain_name in REQUIRED_V2_ROUTERS,
                           mounted=False, reason=f"{type(_e).__name__}: {_e}")

    # Daily briefing scheduler — APScheduler cron registered on FastAPI
    # startup so it lives in the same event loop. Skips itself if Telegram
    # isn't configured (no point computing if no delivery channel).
    try:
        from narai.integrations.scheduler import start_briefing_scheduler
        _register_startup(start_briefing_scheduler)
        logger.info("NarAI v2 briefing scheduler hook registered")
    except Exception as _e:
        logger.warning(f"NarAI v2 briefing scheduler not registered: {_e}")

    try:
        from narai.integrations.scheduler_promo import start_promo_scheduler
        _register_startup(start_promo_scheduler)
        logger.info("Insider promo scheduler hook registered")
    except Exception as _e:
        logger.warning(f"Insider promo scheduler not registered: {_e}")

    # Anthropic spend ranking — reads data/token_usage.json and aggregates.
    # Public read because it surfaces only token counts + bot names, no secrets.
    @app.get("/api/v2/narai/spend")
    async def narai_spend_endpoint(day: str = "", limit: int = 25):
        """Return per-bot Anthropic spend, optionally filtered to a day (YYYY-MM-DD)."""
        from collections import defaultdict
        from pathlib import Path as _Path
        import json as _json

        log_path = _Path(__file__).resolve().parent.parent / "data" / "token_usage.json"
        if not log_path.exists():
            return {"records": 0, "filter_day": day, "total_cost_usd": 0.0,
                    "by_bot": [], "by_model": [], "by_day": []}

        try:
            records = _json.loads(log_path.read_text())
        except Exception as _e:
            return {"error": f"could not read log: {_e}"}

        # Anthropic-only; per-1M-token pricing
        PRICING = {
            "haiku":  {"in": 1.00,  "out": 5.00},
            "sonnet": {"in": 3.00,  "out": 15.00},
            "opus":   {"in": 15.00, "out": 75.00},
        }
        def _cost(r):
            m = (r.get("model") or "").lower()
            tier = "opus" if "opus" in m else "sonnet" if "sonnet" in m else "haiku"
            p = PRICING[tier]
            return (r.get("prompt_tokens", 0) / 1_000_000) * p["in"] + \
                   (r.get("completion_tokens", 0) / 1_000_000) * p["out"]

        ant = [r for r in records if r.get("provider") == "anthropic"]
        if day:
            ant = [r for r in ant if (r.get("ts") or "").startswith(day)]

        by_bot = defaultdict(lambda: {"calls": 0, "in_tok": 0, "out_tok": 0, "cost_usd": 0.0})
        by_model = defaultdict(lambda: {"calls": 0, "cost_usd": 0.0})
        by_day = defaultdict(lambda: {"calls": 0, "cost_usd": 0.0})
        total_cost = 0.0

        for r in ant:
            c = _cost(r)
            total_cost += c
            b = r.get("bot_name") or "?"
            m = r.get("model") or "?"
            d = (r.get("ts") or "")[:10]
            by_bot[b]["calls"] += 1
            by_bot[b]["in_tok"] += r.get("prompt_tokens", 0)
            by_bot[b]["out_tok"] += r.get("completion_tokens", 0)
            by_bot[b]["cost_usd"] = round(by_bot[b]["cost_usd"] + c, 6)
            by_model[m]["calls"] += 1
            by_model[m]["cost_usd"] = round(by_model[m]["cost_usd"] + c, 6)
            by_day[d]["calls"] += 1
            by_day[d]["cost_usd"] = round(by_day[d]["cost_usd"] + c, 6)

        return {
            "records": len(ant),
            "filter_day": day or "all",
            "total_cost_usd": round(total_cost, 4),
            "by_bot": sorted(
                [{"bot": b, **s} for b, s in by_bot.items()],
                key=lambda r: -r["cost_usd"],
            )[:limit],
            "by_model": sorted(
                [{"model": m, **s} for m, s in by_model.items()],
                key=lambda r: -r["cost_usd"],
            ),
            "by_day": sorted(
                [{"day": d, **s} for d, s in by_day.items()],
                key=lambda r: r["day"],
            ),
        }

    # Discord status diagnostic — surfaces why the bot may be offline.
    # Reads core.discord_bot's module-level globals; safe regardless of state.
    # `?start=1` — manually fire start_bot() in a fresh task. The exception
    #             (if any) is captured + returned in the response so we don't
    #             have to fish in Railway's tiny log buffer.
    @app.get("/api/v2/narai/discord/status")
    async def discord_status_endpoint(start: int = 0):
        from core import discord_bot as _db
        manual_start_result = None
        if start == 1:
            import asyncio as _aio
            try:
                # Fire and forget — but capture immediate exceptions.
                t = _aio.create_task(_db.start_bot(), name="discord-manual-start")
                # Give the task a moment to fail-fast (import errors, etc.)
                await _aio.sleep(0.5)
                if t.done():
                    exc = t.exception()
                    manual_start_result = f"early-exit: {exc!r}" if exc else "early-exit: clean"
                else:
                    manual_start_result = "task running"
            except Exception as _start_err:
                manual_start_result = f"spawn failed: {_start_err!r}"

        client = getattr(_db, "_client", None)
        out = {
            "started_flag": getattr(_db, "_started", False),
            "client_exists": client is not None,
            "is_ready": False,
            "user": None,
            "guild_count": 0,
            "latency_ms": None,
            "voice_clients": len(getattr(_db, "_voice_clients", {})),
            "token_present": bool(os.getenv("DISCORD_BOT_TOKEN")),
            "guild_id_set": bool(os.getenv("DISCORD_GUILD_ID")),
            "manual_start_result": manual_start_result,
        }
        if client is not None:
            try:
                out["is_ready"] = client.is_ready()
            except Exception:
                pass
            try:
                u = client.user
                out["user"] = f"{u}" if u else None
            except Exception:
                pass
            try:
                out["guild_count"] = len(client.guilds)
            except Exception:
                pass
            try:
                lat = client.latency
                out["latency_ms"] = round(lat * 1000, 2) if lat else None
            except Exception:
                pass
        return out

    # Discord bot — runs as a background asyncio task in the FastAPI loop.
    # Skips itself if DISCORD_BOT_TOKEN is unset, so dev/staging just no-op.
    # Keep a strong reference to the task so it doesn't get GC'd mid-flight.
    try:
        from core.discord_bot import start_bot as _discord_start
        import asyncio as _asyncio_disc
        _DISCORD_TASKS: set = set()
        async def _spawn_discord() -> None:
            try:
                t = _asyncio_disc.create_task(_discord_start(), name="discord-bot")
            except Exception as _spawn_e:
                logger.warning(f"Discord bot create_task failed: {_spawn_e}")
                return
            _DISCORD_TASKS.add(t)
            def _done(task: "_asyncio_disc.Task") -> None:
                _DISCORD_TASKS.discard(task)
                exc = task.exception()
                if exc is not None:
                    logger.warning(f"Discord bot task exited with: {exc!r}")
                else:
                    logger.info("Discord bot task exited cleanly")
            t.add_done_callback(_done)
            logger.info("Discord bot task launched")
        _register_startup(_spawn_discord)
        logger.info("Discord bot startup hook registered")
    except Exception as _e:
        logger.warning(f"Discord bot startup not registered: {_e}")


# ── NarAI Marketing Autopilot ─────────────────────────────────────────────────
try:
    from narai.marketing.api import router as _marketing_router
    app.include_router(_marketing_router)
    logger.info("Marketing autopilot router loaded at /marketing")
except Exception as _e:
    logger.warning(f"Marketing autopilot not loaded: {_e}")


# ── NarAI Multi-tenant Shopify ────────────────────────────────────────────────
try:
    from narai.api.routes.shopify_oauth import router as _smt_oauth_rt
    from narai.api.routes.shopify_webhooks import router as _smt_webhooks_rt
    from narai.api.routes.shopify_billing import (
        api_router as _smt_billing_api_rt,
        webhook_router as _smt_billing_webhook_rt,
    )
    from narai.api.routes.shopify_admin import router as _smt_admin_rt

    app.include_router(_smt_oauth_rt)                            # /shopify/install  /shopify/callback
    app.include_router(_smt_webhooks_rt)                         # /shopify/webhooks/*
    app.include_router(_smt_billing_webhook_rt)                  # /shopify/billing/webhook
    app.include_router(_smt_billing_api_rt, prefix="/api/narai") # /api/narai/shopify/billing/*
    app.include_router(_smt_admin_rt)                            # /api/narai/shopify/merchants

    # SiteBoost admin API — control panel for the local-prospect outbound product
    try:
        from narai.api.routes.siteboost_admin import router as _siteboost_admin_rt
        app.include_router(_siteboost_admin_rt)                  # /api/narai/siteboost/*
    except Exception as _sb_exc:
        logging.getLogger("api").warning(f"siteboost_admin router skipped: {_sb_exc}")
    logger.info("NarAI multi-tenant Shopify routes loaded")
except Exception as _e:
    logger.warning(f"NarAI multi-tenant Shopify not loaded: {_e}")


# Portfolio HQ admin API — W-MOS Master Supervisor operator surface (independent mount,
# decoupled from the Shopify/SiteBoost try so a Shopify import error can't drop it).
try:
    from narai.api.routes.portfolio_admin import router as _portfolio_admin_rt
    app.include_router(_portfolio_admin_rt)                      # /api/narai/portfolio/*
except Exception as _pf_exc:
    logging.getLogger("api").warning(f"portfolio_admin router skipped: {_pf_exc}")


# Portfolio Build Cockpit API — per-business operator surface
try:
    from narai.api.routes.portfolio_cockpit_admin import router as _portfolio_cockpit_rt
    app.include_router(_portfolio_cockpit_rt)                    # /api/narai/portfolio/biz/*
except Exception as _pc_exc:
    logging.getLogger("api").warning(f"portfolio_cockpit router skipped: {_pc_exc}")


# ── Toodle / Second Brain Inbox ────────────────────────────────────────────────
try:
    from core.inbox.routes import rt as _inbox_rt
    app.include_router(_inbox_rt, prefix="/api/inbox")
    logger.info("Second Brain Inbox loaded at /api/inbox")
except Exception as _e:
    logger.warning(f"Second Brain Inbox not loaded: {_e}")


@app.get("/second-brain-inbox", response_class=HTMLResponse)
async def serve_sbi():
    """Serve the Second Brain Inbox app."""
    path = ROOT / "second_brain_inbox" / "frontend" / "index.html"
    if not path.exists():
        return HTMLResponse("<h1>Second Brain Inbox not found</h1>", status_code=404)
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/admin/second-brain-inbox", response_class=HTMLResponse)
async def serve_sbi_admin():
    """Serve the Second Brain Inbox admin command center."""
    path = ROOT / "second_brain_inbox" / "frontend" / "admin.html"
    if not path.exists():
        return HTMLResponse("<h1>Admin not found</h1>", status_code=404)
    return HTMLResponse(path.read_text(encoding="utf-8"))


@app.get("/admin/toodle", response_class=HTMLResponse)
async def serve_toodle_admin():
    """Toodle admin = Second Brain Inbox admin (same surface, shorter brand URL)."""
    return await serve_sbi_admin()


@app.get("/user/second-brain-inbox", response_class=HTMLResponse)
async def serve_sbi_user():
    """Serve the Second Brain Inbox user version."""
    path = ROOT / "second_brain_inbox" / "frontend" / "user.html"
    if not path.exists():
        return HTMLResponse("<h1>User version not found</h1>", status_code=404)
    return HTMLResponse(path.read_text(encoding="utf-8"))


# ── Bug Hunter API ───────────────────────────────────────────────────��────────

@app.get("/api/bug-hunter/status")
async def bug_hunter_status():
    """Return the latest bug-hunter scan summary."""
    from pathlib import Path as _Path
    import json as _json
    report_dir = ROOT / "logs" / "bug_hunter"
    latest = report_dir / "latest.md"
    if not latest.exists():
        return {"status": "no_scan", "message": "Run a scan first: python -m bots.core.bug_hunter scan"}
    real = latest.resolve()
    # Return metadata from most recent JSON report
    json_report = real.with_suffix(".json")
    if json_report.exists():
        try:
            data = _json.loads(json_report.read_text())
            return {
                "status": "ok",
                "run_id": data.get("run_id"),
                "timestamp": data.get("timestamp"),
                "summary": data.get("summary", {}),
                "report_md": str(real.name),
            }
        except Exception as e:
            logger.warning(f"Bug hunter report parse failed: {e}")
    return {"status": "ok", "report": str(real)}


@app.post("/api/bug-hunter/scan")
async def bug_hunter_scan(background_tasks: BackgroundTasks):
    """Trigger a full bug-hunter scan in the background."""
    def _scan():
        try:
            from bots.core.bug_hunter.scheduler import _do_scan
            _do_scan()
        except Exception as e:
            logger.error(f"Bug hunter scan failed: {e}")

    background_tasks.add_task(_scan)
    return {"status": "started", "message": "Bug hunter scan started in background"}


# ── Public landing-page endpoints (no auth, IP rate-limited) ─────────────────

_PUBLIC_CHAT_HITS: dict[str, list[float]] = {}
_PUBLIC_CHAT_LIMIT = 5
_PUBLIC_CHAT_WINDOW = 60.0


class _PublicChatBody(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)


@app.post("/api/public/chat")
async def public_chat(req: Request, body: _PublicChatBody):
    ip = req.client.host or "unknown"
    now = time.time()
    hits = [t for t in _PUBLIC_CHAT_HITS.get(ip, []) if now - t < _PUBLIC_CHAT_WINDOW]
    if len(hits) >= _PUBLIC_CHAT_LIMIT:
        raise HTTPException(429, "Rate limit — try again in a minute.")
    hits.append(now)
    _PUBLIC_CHAT_HITS[ip] = hits

    from infra.brain.interface import BrainClient
    from narai.core.identity import build_system_prompt as _build_identity
    result = await BrainClient(user_id="public", mode="narai").chat(
        body.message,
        tier="fast",
        system=_build_identity(),
        use_memory=False,
        use_rag=False,
    )
    return {"reply": result["content"]}


@app.get("/api/public/crypto")
async def public_crypto():
    from core.integrations import get_integrations
    return get_integrations().get_crypto_prices()


# ─── Mount domain routers ─────────────────────────────────────────────────────
#
# Many backend domains (code, builder, botctl, creative, github, kb, voice,
# plus analytics/market/log/scheduler/stripe/notify) are implemented as
# APIRouter instances in core/*_router.py but were never registered with the
# FastAPI app. The frontend has been 404'ing against these the entire time.
#
# Mounted at end-of-file so any direct @app.{method} declared earlier wins on
# conflict (FastAPI uses first-registered semantics). Each include_router is
# guarded so a single broken router doesn't take down app startup — the error
# is logged and the rest still mount.

_ROUTER_MODULES = [
    "code_router",        # /api/code         — AI code gen + run + save
    "builder_router",     # /api/builder      — visual bot builder
    "bot_router",         # /api/botctl       — bot control (start/stop/log)
    "creative_router",    # /api/creative     — lyrics, novel, social pack, etc.
    "github_router",      # /api/github       — repos, issues, prs, actions
    "knowledge_router",   # /api/kb           — RAG knowledge base
    "voice_router",       # /api/voice        — ElevenLabs / OpenAI TTS
    "analytics_router",   # /api/analytics    — overview / bots / usage / timeline
    "market_router",      # /api/market       — summary / stocks / crypto
    "log_router",         # /api/logs         — search / sources / stats
    "scheduler_router",   # /api/scheduler    — jobs CRUD + run-now
    "stripe_router",      # /api/stripe       — plans / checkout / portal
    "notify_router",      # /api/notify       — adds POST /api/notify (create) to the existing direct routes
]

for _modname in _ROUTER_MODULES:
    try:
        _mod = __import__(f"core.{_modname}", fromlist=["router"])
        app.include_router(_mod.router)
        _add_log(f"Router mounted: {_modname}", "INFO")
    except Exception as _e:
        _add_log(f"Router mount FAILED: {_modname} ({_e})", "WARN")
