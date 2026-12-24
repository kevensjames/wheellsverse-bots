"""The Mac worker must notice when kai-prod refuses its signing secret.

On 2026-09-08 SESSION_SIGNING_SECRET was rotated on Railway but not in the worker's Keychain. Every
heartbeat and claim answered 403 from then on, and the runner logged nothing.
"""
import importlib.util
import json
import os
import sys
import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from core.operator_session import SCOPE_KAI_ULTRA, verify_session  # noqa: E402

CURRENT, OLD = "secret-after-rotation", "secret-before-rotation"


@pytest.fixture()
def server():
    """A stand-in for kai-prod that applies the real owner check with the CURRENT secret."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("wv_session")
            p = verify_session(cookie.value if cookie else None, secret=CURRENT)
            status = 200 if p is not None and p.has(SCOPE_KAI_ULTRA) else 403
            seen.append((self.path, status))
            body = json.dumps({"ok": True, "job": None}).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


@pytest.fixture()
def runner(server, monkeypatch):
    monkeypatch.setenv("BASE_URL", server[0])
    monkeypatch.setenv("SESSION_SIGNING_SECRET", OLD)
    monkeypatch.delenv("WORKER_RUNNER_ONESHOT", raising=False)
    spec = importlib.util.spec_from_file_location(
        "holding_worker_run", os.path.join(ROOT, "ops/holding-worker-runner/run.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "_load", lambda *a: object())
    monkeypatch.setattr(m.signal, "signal", lambda *a: None)
    return m


def _stop_after(m, monkeypatch, sweeps, on_wait=None):
    """Replace the wait between sweeps: record each delay, stop after `sweeps`."""
    waits = []

    def wait(seconds=None):
        waits.append(seconds)
        if on_wait:
            on_wait(len(waits))
        if len(waits) >= sweeps:
            m._STOP.set()
        return m._STOP.is_set()

    monkeypatch.setattr(m._STOP, "wait", wait)
    return waits


def test_refused_secret_is_reported_and_backs_off(runner, server, monkeypatch, capsys):
    waits = _stop_after(runner, monkeypatch, 8)
    assert runner.main() == 0
    out = capsys.readouterr().out
    assert "update-secret" in out                       # says how to fix it
    assert OLD not in out and CURRENT not in out        # never prints the secret
    assert waits == sorted(waits) and waits[-1] == runner.AUTH_BACKOFF_MAX
    assert all(path.endswith("/workers/heartbeat") for path, _ in server[1])   # no pointless claims


def test_updated_secret_is_picked_up_without_a_restart(runner, server, monkeypatch, capsys):
    def rotate(n):
        if n == 2:
            monkeypatch.setenv("SESSION_SIGNING_SECRET", CURRENT)

    waits = _stop_after(runner, monkeypatch, 4, rotate)
    assert runner.main() == 0
    assert server[1][-1] == ("/admin/holding/worker-jobs/claim", 200)
    assert waits[-1] == runner.POLL                     # back to the normal cadence
    assert "accepted again" in capsys.readouterr().out
