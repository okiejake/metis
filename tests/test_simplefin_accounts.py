"""Adding and linking accounts through simplefin. The network is a fake
standing in for simplefin._request. All data here is synthetic."""

import re

import pytest
from fastapi.testclient import TestClient

import app as app_module
import simplefin
import simplefin_sync as sync
from services import SESSION_COOKIE
from tests.test_simplefin_sync import Fake, connected, sfin_account

BANK = [{"conn_id": "C1", "name": "Example Bank"}]


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    f.accounts([sfin_account("S1", "Everyday Checking")], BANK)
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


def linked_id(db, user_id, name):
    return db.query_all("SELECT simplefin_account_id FROM accounts WHERE user_id = ? AND name = ?",
                        [user_id, name])[0]["simplefin_account_id"]


def test_the_flow_offers_simplefin(client):
    page = client.get("/accounts/new").text

    assert re.search(r'<input[^>]*value="simplefin"(?![^>]*disabled)', page)
    assert re.search(r'<input[^>]*value="plaid"[^>]*disabled', page)


def test_not_connected_asks_for_a_token(client):
    page = client.get("/accounts/new?method=simplefin").text

    assert 'name="setup_token"' in page
    assert "next" in page and "/accounts/new?method=simplefin" in page


def test_connected_lists_accounts_by_institution(client, db, user_id, fake):
    connected(db, user_id)
    page = client.get("/accounts/new?method=simplefin").text

    assert "Example Bank" in page and "Everyday Checking" in page
    assert 'name="setup_token"' not in page


def test_a_failing_bridge_shows_its_message(client, db, user_id, fake):
    connected(db, user_id)
    fake.error = simplefin.SimplefinError("network")
    page = client.get("/accounts/new?method=simplefin").text

    assert "reach simplefin" in page


def test_adding_links_and_starts_a_sync(client, db, user_id, fake, monkeypatch):
    connected(db, user_id)
    started = []
    monkeypatch.setattr(sync, "start_sync", lambda uid, manual: started.append((uid, manual)) or "started")

    response = client.post("/accounts/new", data={
        "name": "Example Checking", "account_type": "checking", "method": "simplefin",
        "simplefin_account": "S1"}, follow_redirects=False)

    assert response.headers["location"].startswith("/accounts") and "err=1" not in response.headers["location"]
    assert linked_id(db, user_id, "Example Checking") == "S1"
    assert started == [(user_id, True)]


def test_adding_without_a_choice_is_refused(client, db, user_id, fake):
    connected(db, user_id)
    response = client.post("/accounts/new", data={
        "name": "Example Checking", "account_type": "checking", "method": "simplefin"}, follow_redirects=False)

    assert "err=1" in response.headers["location"] and "choose" in response.headers["location"]
    assert db.load_accounts(user_id) == []


def test_edit_links_and_unlinks_keeping_transactions(client, db, user_id, fake, accounts):
    connected(db, user_id)
    account_id = db.load_accounts(user_id)[0]["id"]
    name = db.load_accounts(user_id)[0]["name"]
    form = {"name": name, "account_type": db.load_accounts(user_id)[0]["account_type"]}

    page = client.get(f"/accounts/{account_id}/edit").text
    assert "Everyday Checking" in page and 'name="simplefin_account"' in page

    client.post(f"/accounts/{account_id}/edit", data={**form, "simplefin_account": "S1"})
    assert linked_id(db, user_id, name) == "S1"

    client.post(f"/accounts/{account_id}/edit", data={**form, "simplefin_account": "none"})
    assert linked_id(db, user_id, name) is None


def test_edit_without_a_connection_points_to_settings(client, user_id, accounts, db):
    account_id = db.load_accounts(user_id)[0]["id"]
    page = client.get(f"/accounts/{account_id}/edit").text

    assert "connect simplefin" in page and "section=simplefin" in page


def test_csv_import_still_offered_on_a_linked_account(client, db, user_id, fake, accounts):
    connected(db, user_id)
    account_id = db.load_accounts(user_id)[0]["id"]
    sync.link(user_id, account_id, "S1")
    page = client.get("/accounts").text

    assert f'data-import-account="{account_id}"' in page and "simplefin" in page
