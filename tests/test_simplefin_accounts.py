"""Adding and linking accounts through simplefin. The network is a fake
standing in for simplefin._request. All data here is synthetic."""

import re
from datetime import datetime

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

    page = client.get(f"/accounts/{account_id}/edit?link=simplefin").text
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


# --- requests only when asked ---------------------------------------------------------

def test_add_account_asks_simplefin_only_for_the_simplefin_method(client, db, user_id, fake):
    connected(db, user_id)
    page = client.get("/accounts/new").text
    assert fake.calls == []
    assert "/accounts/new?method=simplefin" in page

    client.get("/accounts/new?method=simplefin")
    assert len(fake.calls) == 1


def test_add_account_keeps_what_was_typed_when_switching_to_simplefin(client, db, user_id, fake):
    connected(db, user_id)
    page = client.get("/accounts/new?method=simplefin&name=Example+Savings&account_type=credit_card").text
    assert 'value="Example Savings"' in page
    assert re.search(r'<input[^>]*value="credit_card"[^>]*checked', page)


def test_edit_asks_simplefin_only_when_linking(client, db, user_id, fake, accounts):
    connected(db, user_id)
    account_id = accounts["Example Checking"]
    page = client.get(f"/accounts/{account_id}/edit").text
    assert fake.calls == []
    assert 'name="simplefin_account"' not in page
    assert f"/accounts/{account_id}/edit?link=simplefin" in page

    client.get(f"/accounts/{account_id}/edit?link=simplefin")
    assert len(fake.calls) == 1


def test_a_revoked_connection_is_never_asked(client, db, user_id, fake, accounts):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET state = 'revoked' WHERE user_id = ?", [user_id])
    page = client.get(f"/accounts/{accounts['Example Checking']}/edit?link=simplefin").text
    client.get("/accounts/new?method=simplefin")
    assert fake.calls == []
    assert "needs a new token" in page


def test_a_malformed_account_list_shows_a_message(client, db, user_id, fake):
    connected(db, user_id)
    fake.accounts_reply = (200, b'{"accounts": ["not an account"]}')
    response = client.get("/accounts/new?method=simplefin")
    assert response.status_code == 200
    assert "simplefin sent something unexpected" in response.text


def test_the_token_field_is_hidden_as_typed(client):
    page = client.get("/accounts/new?method=simplefin").text
    assert re.search(r'<input type="password" name="setup_token"', page)


# --- syncing after a link ---------------------------------------------------------------

def test_linking_on_the_edit_page_starts_a_sync(client, db, user_id, fake, accounts, monkeypatch):
    connected(db, user_id)
    started = []
    monkeypatch.setattr(sync, "start_sync", lambda uid, manual: started.append((uid, manual)) or "started")
    account_id = accounts["Example Checking"]
    form = {"name": "Example Checking", "account_type": "checking"}

    client.post(f"/accounts/{account_id}/edit", data=form)
    assert started == []
    client.post(f"/accounts/{account_id}/edit", data={**form, "simplefin_account": "S1"})
    assert started == [(user_id, True)]
    client.post(f"/accounts/{account_id}/edit", data={**form, "simplefin_account": "S1"})
    client.post(f"/accounts/{account_id}/edit", data={**form, "simplefin_account": "none"})
    assert started == [(user_id, True)]


def test_adding_inside_the_wait_says_when_sync_can_run(client, db, user_id, fake):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET last_attempt_at = ? WHERE user_id = ?", [datetime.now(), user_id])
    response = client.post("/accounts/new", data={
        "name": "Example Checking", "account_type": "checking", "method": "simplefin",
        "simplefin_account": "S1"}, follow_redirects=False)

    location = response.headers["location"]
    assert "msg=Example+Checking+added.+sync+can+run+again+at+" in location
    assert linked_id(db, user_id, "Example Checking") == "S1"
