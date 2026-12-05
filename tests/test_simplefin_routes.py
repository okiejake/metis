"""SimpleFIN routes and the settings section. The network is a fake standing
in for simplefin._request. All data here is synthetic."""

from datetime import datetime

import pytest
from fastapi.testclient import TestClient

import app as app_module
import simplefin
import simplefin_sync as sync
from services import SESSION_COOKIE
from tests.test_simplefin_sync import Fake, token

JSON = {"Accept": "application/json"}


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(simplefin, "_request", f)
    return f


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


def connect(client):
    return client.post("/simplefin/connect", data={"setup_token": token()}, follow_redirects=False)


def test_connect_then_settings_shows_connected_without_the_url(client, fake):
    response = connect(client)
    assert response.status_code == 303 and "section=simplefin" in response.headers["location"]

    page = client.get(response.headers["location"]).text
    assert "simplefin connected" in page and "example.test" not in page
    assert "replace token" in page and "disconnect" in page


def test_a_bad_token_shows_its_message(client, fake):
    fake.claim_reply = (403, b"")
    page = client.get(connect(client).headers["location"]).text

    assert "this token was already used" in page
    assert "example.test" not in page
    assert "not connected" in page


def test_status_json_never_contains_the_url(client, fake):
    connect(client)
    body = client.get("/simplefin/status").text

    assert "example.test" not in body and "pass" not in body
    assert client.get("/simplefin/status").json()["state"] == "ok"


def test_sync_json_reports_wait_inside_fifteen_minutes(client, fake):
    connect(client)
    first = client.post("/simplefin/sync", headers=JSON)
    assert first.json()["result"] == "started"
    sync._join_all()

    second = client.post("/simplefin/sync", headers=JSON).json()
    assert second["result"] == "wait" and second["next_manual_at"]


def test_an_automatic_sync_is_asked_for_with_auto(client, fake):
    connect(client)
    assert client.post("/simplefin/sync", data={"auto": "1"}, headers=JSON).json()["result"] == "started"
    sync._join_all()
    assert client.post("/simplefin/sync", data={"auto": "1"}, headers=JSON).json()["result"] == "fresh"


def test_sync_without_script_redirects_with_a_message(client, fake):
    connect(client)
    response = client.post("/simplefin/sync", data={"next": "/settings?section=simplefin"}, follow_redirects=False)
    assert response.status_code == 303
    assert "msg=sync+started" in response.headers["location"]
    sync._join_all()

    again = client.post("/simplefin/sync", data={"next": "/settings?section=simplefin"}, follow_redirects=False)
    assert "msg=sync+can+run+again+at+" in again.headers["location"]


def test_sync_next_cannot_leave_the_site(client, fake):
    connect(client)
    response = client.post("/simplefin/sync", data={"next": "https://evil.example.test/"}, follow_redirects=False)
    assert "evil.example.test" not in response.headers["location"]


def test_disconnect_forgets_the_connection(client, fake):
    connect(client)
    response = client.post("/simplefin/disconnect", follow_redirects=False)
    assert "msg=simplefin+disconnected" in response.headers["location"]
    assert "not connected" in client.get("/settings?section=simplefin").text


def test_routes_require_sign_in(db, user_id):
    db.set_user_password(user_id, "synthetic-password-for-tests")
    with TestClient(app_module.app) as anon:
        for method, path in (("post", "/simplefin/sync"), ("post", "/simplefin/connect"),
                             ("post", "/simplefin/disconnect"), ("get", "/simplefin/status")):
            response = getattr(anon, method)(path, follow_redirects=False)
            assert response.status_code in (303, 307) and "/login" in response.headers["location"], path
