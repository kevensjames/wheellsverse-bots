"""require_admin_token: the shared X-Admin-Token check in front of every
bots admin route (/admin/*, /admin/sol/*, ...).

Synthetic tokens only. Each test sets the expected token on the settings
object itself, so nothing here depends on the process environment or .env.
"""
import hmac

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.config import settings
from app.dependencies.admin import require_admin_token

GOOD = "synthetic-admin-token-for-tests-0123456789abcdef"  # 48 chars


@pytest.fixture
def expected(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", GOOD)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")
    return GOOD


@pytest.fixture
def mini_client():
    """A one-route app guarded by the real dependency (no DB, no other routes)."""
    mini = FastAPI()

    @mini.get("/guarded", dependencies=[Depends(require_admin_token)])
    def guarded():
        return {"ok": True}

    with TestClient(mini, raise_server_exceptions=False) as c:
        yield c


def _status(token):
    try:
        require_admin_token(x_admin_token=token)
    except HTTPException as e:
        return e.status_code
    return 200


# ── web-4: the token is compared in constant time ─────────────────────


def test_token_is_compared_with_compare_digest(expected, monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((type(a), type(b)))
        return real(a, b)

    monkeypatch.setattr(hmac, "compare_digest", spy)
    assert _status(GOOD) == 200
    assert _status("x" * len(GOOD)) == 403
    assert _status(GOOD[:-1]) == 403
    assert len(calls) == 3, "require_admin_token must compare with hmac.compare_digest"
    # bytes on both sides: compare_digest raises TypeError on non-ASCII str
    assert all(c == (bytes, bytes) for c in calls), calls


def test_right_token_passes_and_near_misses_fail(expected):
    assert _status(GOOD) == 200
    for bad in (None, "", GOOD[:-1], GOOD + "x", " " + GOOD, GOOD.upper(), "nope"):
        assert _status(bad) == 403, repr(bad)


def test_non_ascii_header_is_a_clean_403(expected, mini_client):
    # Starlette decodes header bytes as latin-1, so this arrives as a non-ASCII
    # str. A str-based compare_digest would raise TypeError (a 500).
    assert _status("é" * 48) == 403
    r = mini_client.get("/guarded", headers={"X-Admin-Token": b"\xe9" * 48})
    assert r.status_code == 403, r.text
    r = mini_client.get("/guarded", headers={"X-Admin-Token": "é".encode("utf-8") * 24})
    assert r.status_code == 403, r.text


def test_guarded_route_over_http(expected, mini_client):
    assert mini_client.get("/guarded").status_code == 403
    assert mini_client.get("/guarded", headers={"X-Admin-Token": "nope"}).status_code == 403
    r = mini_client.get("/guarded", headers={"X-Admin-Token": GOOD})
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_unset_token_refuses_everything(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "")
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")
    for tok in (None, "", "anything", GOOD):
        assert _status(tok) == 403, repr(tok)
