"""The header's sync icon. All data here is synthetic."""

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as app_module
import simplefin
import simplefin_sync as sync
from services import SESSION_COOKIE
from tests.test_simplefin_sync import Fake, connected

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")


@pytest.fixture(autouse=True)
def fresh_state():
    sync._reset()
    yield
    sync._join_all()
    sync._reset()


@pytest.fixture
def client(db, user_id):
    db.set_user_password(user_id, "synthetic-password-for-tests")
    with TestClient(app_module.app) as test_client:
        test_client.cookies.set(SESSION_COOKIE, db.create_session(user_id))
        yield test_client


def test_header_has_no_icon_without_a_connection(client):
    assert 'id="sync-button"' not in client.get("/dashboard").text


def test_header_icon_shows_last_sync_on_every_page(client, db, user_id):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET state = 'ok', last_success_at = ? WHERE user_id = ?",
               ["2026-12-01 09:30:00", user_id])
    for path in ("/dashboard", "/accounts"):
        page = client.get(path).text
        assert 'id="sync-button"' in page
        assert "last sync 2026-12-01 09:30" in page
        assert "/simplefin/sync" in page and "/simplefin/status" in page


def test_a_never_synced_connection_says_so(client, db, user_id):
    connected(db, user_id)
    assert 'title="not synced yet"' in client.get("/dashboard").text


def test_failed_header_shows_x_state_and_error(client, db, user_id):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET state = 'failed', last_error = ? WHERE user_id = ?",
               [simplefin._MESSAGES["network"], user_id])
    page = client.get("/dashboard").text
    assert 'data-sync-state="failed"' in page
    assert "reach simplefin. it will try again later." in page


def test_json_carries_the_same_title_and_icon_as_the_render(client, db, user_id):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET state = 'failed', last_error = ?, last_success_at = ? WHERE user_id = ?",
               [simplefin._MESSAGES["network"], "2026-12-01 09:30:00", user_id])
    body = client.get("/simplefin/status").json()
    assert body["icon"] == "x"
    assert body["title"] == "last sync 2026-12-01 09:30 · " + simplefin._MESSAGES["network"]
    page = client.get("/dashboard").text
    assert 'data-lucide="x"' in page and "reach simplefin. it will try again later." in page


def test_a_rate_limited_click_is_a_200_with_no_x(client, db, user_id, accounts, monkeypatch):
    monkeypatch.setattr(simplefin, "_request", Fake())
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    json = {"Accept": "application/json"}
    client.post("/simplefin/sync", headers=json)
    sync._join_all()
    second = client.post("/simplefin/sync", headers=json)
    assert second.status_code == 200
    body = second.json()
    assert body["result"] == "wait" and body["icon"] == "refresh-cw" and "sync again at" in body["title"]


@pytest.mark.skipif(not NODE, reason="node is not installed")
def test_script_parses_and_cycles():
    parse = subprocess.run([NODE, "--check", str(ROOT / "static" / "sync.js")], capture_output=True, text=True)
    assert parse.returncode == 0, parse.stderr
    result = subprocess.run([NODE, str(ROOT / "tests" / "js" / "sync_check.cjs")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr or result.stdout
