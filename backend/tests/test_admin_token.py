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


# ── auth-6 / web-4: only a dedicated, strong ADMIN_TOKEN opens admin routes ──
#
# settings.admin_token used to fall back to JWT_SECRET_KEY, and any non-empty
# value was accepted: the public .env.example placeholder or a 5-character
# token would have opened every bots admin route.

ENV_EXAMPLE_PLACEHOLDER = "change_me_to_a_long_random_string"  # backend/.env.example
LEGACY = "legacy-jwt-secret-key-for-tests-0123456789ab"  # 44 chars, synthetic


def test_jwt_secret_key_is_not_an_admin_token(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "")
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", LEGACY)
    assert settings.admin_token == ""
    assert _status(LEGACY) == 403


def test_admin_token_is_used_and_jwt_secret_key_ignored(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", GOOD)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", LEGACY)
    assert settings.admin_token == GOOD
    assert _status(GOOD) == 200
    assert _status(LEGACY) == 403


@pytest.mark.parametrize(
    "weak",
    [
        ENV_EXAMPLE_PLACEHOLDER,  # 33 chars: long enough, but public
        ENV_EXAMPLE_PLACEHOLDER.upper(),
        " " + ENV_EXAMPLE_PLACEHOLDER + " ",
        "s" * 31,
        "short",
        " ",
    ],
)
def test_weak_or_placeholder_admin_token_opens_nothing(monkeypatch, weak):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", weak)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")
    assert _status(weak) == 403


def test_32_characters_is_the_minimum(monkeypatch):
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "k" * 32)
    assert _status("k" * 32) == 200
    assert _status("k" * 31) == 403


def test_refused_configuration_is_logged_once_without_the_value(monkeypatch, caplog):
    import app.dependencies.admin as admin_dep

    monkeypatch.setattr(admin_dep, "_warned", set(), raising=False)
    monkeypatch.setattr(settings, "ADMIN_TOKEN", ENV_EXAMPLE_PLACEHOLDER)
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")
    with caplog.at_level("WARNING", logger="app.dependencies.admin"):
        for _ in range(3):
            assert _status(ENV_EXAMPLE_PLACEHOLDER) == 403
    msgs = [r.getMessage() for r in caplog.records if r.name == "app.dependencies.admin"]
    assert len(msgs) == 1, msgs
    assert "ADMIN_TOKEN" in msgs[0]
    assert ENV_EXAMPLE_PLACEHOLDER not in msgs[0].lower()


def test_env_example_placeholder_is_refused_on_a_real_sol_route(client, monkeypatch, tmp_path):
    from app.services.sol import storage as st

    monkeypatch.setattr(st, "SOL_DB_PATH", tmp_path / "sol.db")
    st.init_db()
    hdr = {"X-Admin-Token": ENV_EXAMPLE_PLACEHOLDER}

    # Operator copied .env.example and never set ADMIN_TOKEN.
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "")
    monkeypatch.setattr(settings, "JWT_SECRET_KEY", ENV_EXAMPLE_PLACEHOLDER)
    r = client.get("/admin/sol/stats", headers=hdr)
    assert r.status_code == 403, r.text

    # Or set ADMIN_TOKEN to the placeholder itself.
    monkeypatch.setattr(settings, "ADMIN_TOKEN", ENV_EXAMPLE_PLACEHOLDER)
    r = client.get("/admin/sol/stats", headers=hdr)
    assert r.status_code == 403, r.text

    # A real token still works on the same route.
    monkeypatch.setattr(settings, "ADMIN_TOKEN", GOOD)
    r = client.get("/admin/sol/stats", headers={"X-Admin-Token": GOOD})
    assert r.status_code == 200, r.text
    assert client.get("/admin/sol/stats", headers=hdr).status_code == 403
