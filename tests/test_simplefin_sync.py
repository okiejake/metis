"""SimpleFIN connection, linking and sync. The network is a fake standing in
for simplefin._request; time is passed in. All data here is synthetic."""

import base64
import json
import threading
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

import pytest

import import_templates
from conftest import add_imported
import simplefin
import simplefin_sync as sync
from simplefin import SimplefinError

ACCESS = "https://user:pass@" "bridge.simplefin.org/simplefin"
NOW = datetime(2026, 3, 20, 12, 0)


class Fake:
    """Answers POST (claim) and GET (accounts); records every call."""

    def __init__(self):
        self.calls = []
        self.claim_reply = (200, ACCESS.encode())
        self.accounts_reply = (200, b'{"errlist": [], "connections": [], "accounts": []}')
        self.error = None
        self.gate = None
        self.entered = threading.Event()

    def accounts(self, accounts=(), connections=(), errlist=()):
        body = {"errlist": list(errlist), "connections": list(connections), "accounts": list(accounts)}
        self.accounts_reply = (200, json.dumps(body).encode())

    def __call__(self, method, url, headers, timeout):
        self.calls.append(SimpleNamespace(method=method, url=url, query=parse_qs(urlparse(url).query)))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)
        if self.error:
            raise self.error
        return self.claim_reply if method == "POST" else self.accounts_reply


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


def token():
    return base64.b64encode(b"https://bridge.simplefin.org/claim/abc").decode()


def connected(db, user_id):
    db.execute("INSERT INTO simplefin_connections (user_id, access_url) VALUES (?, ?)", [user_id, ACCESS])


def posted(day):
    return int(datetime.combine(day, datetime.min.time()).replace(hour=12).timestamp())


def sfin_account(id_, name="Everyday", conn="C1", txns=()):
    return {"id": id_, "name": name, "conn_id": conn, "currency": "USD", "balance": "100.00",
            "transactions": list(txns)}


def txn(id_, amount="-10.00", description="ACME COFFEE", day=date(2026, 3, 18)):
    return {"id": id_, "posted": posted(day), "amount": amount, "description": description}


def stored(db, account_id):
    return db.fetch_all("SELECT simplefin_id, tx_date FROM imported_transactions WHERE account_id = ? "
                        "ORDER BY simplefin_id", [account_id])


# --- connection --------------------------------------------------------------

def test_connect_stores_the_url_but_never_returns_it(db, user_id, fake):
    sync.connect(user_id, token())
    loaded = sync.load_connection(user_id)
    assert loaded["state"] == "ok" and loaded["last_error"] is None
    assert "access_url" not in loaded
    assert ACCESS not in repr(loaded) and "pass" not in repr(loaded)
    assert db.fetch_one("SELECT access_url FROM simplefin_connections WHERE user_id = ?", [user_id])[0] == ACCESS


def test_connect_replaces_a_revoked_connection(db, user_id, fake):
    connected(db, user_id)
    db.execute("UPDATE simplefin_connections SET state = 'revoked', last_error = 'x' WHERE user_id = ?", [user_id])
    sync.connect(user_id, token())
    loaded = sync.load_connection(user_id)
    assert (loaded["state"], loaded["last_error"]) == ("ok", None)


def test_a_used_token_stores_nothing(db, user_id, fake):
    fake.claim_reply = (403, b"")
    with pytest.raises(SimplefinError) as err:
        sync.connect(user_id, token())
    assert err.value.kind == "claim_used"
    assert str(err.value) == "this token was already used. disable it in simplefin bridge and create a new one."
    assert sync.load_connection(user_id) is None


def test_disconnect_keeps_transactions_and_unlinks(db, user_id, accounts, fake):
    connected(db, user_id)
    checking = accounts["Example Checking"]
    sync.link(user_id, checking, "SA1")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])
    assert sync.sync_user(user_id, NOW).ok
    sync.disconnect(user_id)
    assert sync.load_connection(user_id) is None
    assert db.fetch_one("SELECT simplefin_account_id FROM accounts WHERE id = ?", [checking])[0] is None
    assert len(stored(db, checking)) == 1
    assert sync.start_sync(user_id, manual=True, now=NOW) == "none"
    assert sync.status(user_id)["state"] == "none"


# --- linking -----------------------------------------------------------------

def test_available_accounts_name_the_institution_and_hide_linked(db, user_id, accounts, fake):
    connected(db, user_id)
    fake.accounts([sfin_account("SA1", "Everyday"), sfin_account("SA2", "Rewards", conn="C2")],
                  connections=[{"conn_id": "C1", "name": "Example Bank"}, {"conn_id": "C2", "name": "Sample Card Co"}])
    sync.link(user_id, accounts["Example Card"], "SA2")
    assert sync.available_accounts(user_id) == [{"id": "SA1", "name": "Everyday", "institution": "Example Bank"}]
    assert fake.calls[-1].query["balances-only"] == ["1"]
    # the account's own link still shows when editing it
    ids = [a["id"] for a in sync.available_accounts(user_id, account_id=accounts["Example Card"])]
    assert ids == ["SA1", "SA2"]
    # page reloads within ten minutes reuse the list
    assert len(fake.calls) == 1


def test_available_accounts_refetch_after_ten_minutes(db, user_id, fake, monkeypatch):
    connected(db, user_id)
    clock = [1000.0]
    monkeypatch.setattr(sync, "_clock", lambda: clock[0])
    sync.available_accounts(user_id)
    clock[0] += 9 * 60
    sync.available_accounts(user_id)
    assert len(fake.calls) == 1
    clock[0] += 2 * 60
    sync.available_accounts(user_id)
    assert len(fake.calls) == 2


def test_link_refuses_a_second_account(db, user_id, accounts):
    sync.link(user_id, accounts["Example Checking"], "SA1")
    with pytest.raises(ValueError, match="that simplefin account is already linked"):
        sync.link(user_id, accounts["Example Card"], "SA1")
    sync.link(user_id, accounts["Example Checking"], "SA1")  # relinking the same account is fine
    sync.link(user_id, accounts["Example Checking"], None)
    sync.link(user_id, accounts["Example Card"], "SA1")


# --- window ------------------------------------------------------------------

def test_window_overlaps_five_days_and_caps_at_eighty_nine(db, user_id, accounts, fake):
    connected(db, user_id)
    checking = accounts["Example Checking"]
    sync.link(user_id, checking, "SA1")
    assert sync.sync_window(user_id, NOW) == NOW - timedelta(days=89)

    fake.accounts([sfin_account("SA1", txns=[txn("T1", day=date(2026, 3, 10))])])
    sync.sync_user(user_id, NOW)
    assert sync.sync_window(user_id, NOW) == datetime(2026, 3, 5)

    db.execute("UPDATE imported_transactions SET tx_date = ? WHERE account_id = ?", [date(2025, 1, 1), checking])
    assert sync.sync_window(user_id, NOW) == NOW - timedelta(days=89)


def test_window_takes_the_earliest_and_an_unsynced_account_asks_for_eighty_nine(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1", txns=[txn("T1", day=date(2026, 3, 10))])])
    sync.sync_user(user_id, NOW)
    sync.link(user_id, accounts["Example Card"], "SA2")
    assert sync.sync_window(user_id, NOW) == NOW - timedelta(days=89)


# --- sync --------------------------------------------------------------------

def test_sync_imports_and_reports(db, user_id, accounts, fake):
    connected(db, user_id)
    checking = accounts["Example Checking"]
    sync.link(user_id, checking, "SA1")
    sync.link(user_id, accounts["Example Card"], "SA2")
    fake.accounts([sfin_account("SA1", txns=[txn("T1"), txn("T2", amount="-20.00")]), sfin_account("SA2")])
    outcome = sync.sync_user(user_id, NOW)
    assert outcome.ok and outcome.added == 2
    assert outcome.messages == [import_templates.import_message(
        "Example Checking", {"inserted": 2, "skipped": 0, "paired": 0, "categorized": 0})]
    assert len(fake.calls) == 1
    query = fake.calls[0].query
    assert sorted(query["account"]) == ["SA1", "SA2"] and query["version"] == ["2"]
    assert "pending" not in query
    assert query["start-date"] == [str(int((NOW - timedelta(days=89)).timestamp()))]
    assert query["end-date"] == [str(int(NOW.timestamp()))]
    assert [r[0] for r in stored(db, checking)] == ["T1", "T2"]
    loaded = sync.load_connection(user_id)
    assert (loaded["state"], loaded["last_attempt_at"], loaded["last_success_at"]) == ("ok", NOW, NOW)

    again = sync.sync_user(user_id, NOW + timedelta(hours=1))
    assert again.ok and again.added == 0 and again.messages == []


def test_errlist_messages_are_shown_scrubbed(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    long_msg = "<b>reauth</b> at https://u:p@x.test and " + "x" * 300 + " user:pass@" "bridge.simplefin.org"
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])], errlist=[{"code": "con.auth", "msg": long_msg}])
    outcome = sync.sync_user(user_id, NOW)
    assert outcome.ok and outcome.added == 1
    shown = outcome.messages[-1]
    assert shown.startswith("<b>reauth</b> at https://")
    assert "u:p" not in shown and "pass" not in shown
    assert len(shown) <= 200


def test_missing_linked_account_is_named(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    sync.link(user_id, accounts["Example Card"], "SA2")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])
    outcome = sync.sync_user(user_id, NOW)
    assert outcome.ok and outcome.added == 1
    assert outcome.messages[1:] == ["Example Card: not in simplefin's reply"]


def test_revoked_marks_the_connection_and_stops_auto(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts_reply = (403, b"")
    outcome = sync.sync_user(user_id, NOW)
    assert not outcome.ok
    st = sync.status(user_id)
    assert st["state"] == "revoked" and st["last_error"] == str(SimplefinError("revoked"))
    assert sync.start_sync(user_id, manual=False, now=NOW + timedelta(days=2)) == "revoked"
    assert sync.start_sync(user_id, manual=True, now=NOW + timedelta(days=2)) == "revoked"
    assert len(fake.calls) == 1


def test_network_failure_is_recorded_and_retried_next_time(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.error = URLError("down at " + ACCESS)
    outcome = sync.sync_user(user_id, NOW)
    assert not outcome.ok and outcome.added == 0
    loaded = sync.load_connection(user_id)
    assert loaded["state"] == "failed" and loaded["last_error"] == str(SimplefinError("network"))
    assert loaded["last_attempt_at"] == NOW and loaded["last_success_at"] is None

    fake.error = None
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])
    assert sync.sync_user(user_id, NOW + timedelta(hours=1)).ok
    loaded = sync.load_connection(user_id)
    assert (loaded["state"], loaded["last_error"]) == ("ok", None)


def test_a_malformed_reply_is_a_scrubbed_failure(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1", txns=[{"posted": posted(date(2026, 3, 18)), "amount": "-1.00"}])])
    outcome = sync.sync_user(user_id, NOW)
    assert not outcome.ok
    loaded = sync.load_connection(user_id)
    assert loaded["state"] == "failed" and loaded["last_error"] == str(SimplefinError("bad_response"))


def test_auto_runs_once_a_day(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    assert sync.start_sync(user_id, manual=False, now=NOW) == "started"
    sync._join_all()
    assert sync.load_connection(user_id)["last_auto_at"] == NOW
    assert sync.start_sync(user_id, manual=False, now=NOW + timedelta(hours=23)) == "fresh"
    assert sync.start_sync(user_id, manual=False, now=NOW + timedelta(hours=25)) == "started"
    sync._join_all()
    assert len(fake.calls) == 2


def test_manual_waits_fifteen_minutes(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    assert sync.start_sync(user_id, manual=True, now=NOW) == "started"
    sync._join_all()
    later = NOW + timedelta(minutes=14)
    assert sync.start_sync(user_id, manual=True, now=later) == "wait"
    assert sync.status(user_id, now=later)["next_manual_at"] == (NOW + timedelta(minutes=15)).isoformat()
    assert sync.start_sync(user_id, manual=True, now=NOW + timedelta(minutes=16)) == "started"
    sync._join_all()
    assert sync.status(user_id, now=NOW + timedelta(minutes=17))["next_manual_at"] is not None
    assert sync.status(user_id, now=NOW + timedelta(hours=1))["next_manual_at"] is None
    assert len(fake.calls) == 2


def test_two_requests_at_once_make_one_call(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])
    fake.gate = threading.Event()
    assert sync.start_sync(user_id, manual=False, now=NOW) == "started"
    assert fake.entered.wait(5)
    assert sync.start_sync(user_id, manual=False, now=NOW) == "running"
    assert sync.start_sync(user_id, manual=True, now=NOW) == "running"
    assert sync.status(user_id)["state"] == "running"
    fake.gate.set()
    sync._join_all()
    assert len(fake.calls) == 1
    st = sync.status(user_id, now=NOW)
    assert st["state"] == "ok" and st["added"] == 1 and st["last_success_at"] == NOW.isoformat()


def test_status_before_any_sync(db, user_id, fake):
    assert sync.status(user_id) == {"state": "none", "last_success_at": None, "last_error": None,
                                    "last_outcome": None, "next_manual_at": None, "added": 0,
                                    "title": "not synced yet", "icon": "refresh-cw"}
    connected(db, user_id)
    assert sync.status(user_id)["state"] == "ok"


# --- failures that are not simplefin's -----------------------------------------

def test_an_unexpected_error_is_logged_without_the_access_url(db, user_id, accounts, fake, monkeypatch, caplog):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])

    def broken(*args):
        raise RuntimeError("database fell over near " + ACCESS)

    monkeypatch.setattr(sync, "import_rows", broken)
    with caplog.at_level("ERROR", logger="simplefin_sync"):
        outcome = sync.sync_user(user_id, NOW)
    assert not outcome.ok
    logged = caplog.text
    assert "RuntimeError" in logged and "Traceback" in logged
    assert ACCESS not in logged and "pass" not in logged
    loaded = sync.load_connection(user_id)
    assert loaded["state"] == "failed" and loaded["last_error"] == sync.SYNC_FAILED
    assert loaded["last_error"] != str(SimplefinError("bad_response"))


def test_an_error_before_the_request_is_recorded_not_raised(db, user_id, accounts, fake, monkeypatch, caplog):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")

    def broken(*args):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(sync, "sync_window", broken)
    with caplog.at_level("ERROR", logger="simplefin_sync"):
        assert sync.start_sync(user_id, manual=True, now=NOW) == "started"
        sync._join_all()
    assert "RuntimeError" in caplog.text
    assert sync.status(user_id, now=NOW)["state"] == "failed"
    assert fake.calls == []


def test_a_connection_revoked_while_waiting_for_the_lock_does_not_sync(db, user_id, accounts, fake, monkeypatch):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    real_load = sync.load_connection
    reads = []

    def load(uid):
        reads.append(uid)
        if len(reads) == 2:  # the re-read under the lock: a run just finished and was refused
            db.execute("UPDATE simplefin_connections SET state = 'revoked' WHERE user_id = ?", [uid])
        return real_load(uid)

    monkeypatch.setattr(sync, "load_connection", load)
    assert sync.start_sync(user_id, manual=True, now=NOW) == "revoked"
    assert not sync._lock_for(user_id).locked()
    assert fake.calls == []


def test_connect_replaces_atomically(db, user_id, fake, monkeypatch):
    connected(db, user_id)
    fake.claim_reply = (200, b"https://other:secret@" b"bridge.simplefin.org/simplefin")
    real = db.get_connection

    class FailingInsert:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql.lstrip().startswith("INSERT"):
                raise RuntimeError("disk full")
            return self.conn.execute(sql, *args)

    from contextlib import contextmanager

    @contextmanager
    def failing():
        with real() as conn:
            yield FailingInsert(conn)

    monkeypatch.setattr(db, "get_connection", failing)
    with pytest.raises(RuntimeError):
        sync.connect(user_id, token())
    monkeypatch.setattr(db, "get_connection", real)
    assert db.fetch_one("SELECT access_url FROM simplefin_connections WHERE user_id = ?", [user_id])[0] == ACCESS


def test_a_bug_while_storing_is_not_blamed_on_simplefin(db, user_id, accounts, fake, monkeypatch, caplog):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])

    def broken(*args):
        raise KeyError("inserted")

    monkeypatch.setattr(sync, "import_rows", broken)
    with caplog.at_level("ERROR", logger="simplefin_sync"):
        assert not sync.sync_user(user_id, NOW).ok
    assert "KeyError" in caplog.text
    assert sync.load_connection(user_id)["last_error"] == sync.SYNC_FAILED


def test_a_malformed_reply_stores_nothing(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    sync.link(user_id, accounts["Example Card"], "SA2")
    fake.accounts([sfin_account("SA1", txns=[txn("T1")]), sfin_account("SA2", txns=["not a transaction"])])
    assert not sync.sync_user(user_id, NOW).ok
    assert stored(db, accounts["Example Checking"]) == []
    assert sync.load_connection(user_id)["last_error"] == str(SimplefinError("bad_response"))


# --- the first linked account ----------------------------------------------------

def test_nothing_linked_asks_and_records_nothing(db, user_id, accounts, fake):
    connected(db, user_id)
    assert sync.start_sync(user_id, manual=False, now=NOW) == "unlinked"
    assert sync.start_sync(user_id, manual=True, now=NOW) == "unlinked"
    assert sync.sync_user(user_id, NOW).ok
    sync._join_all()
    loaded = sync.load_connection(user_id)
    assert (loaded["last_auto_at"], loaded["last_attempt_at"], loaded["last_success_at"]) == (None, None, None)
    assert fake.calls == []


def test_the_first_linked_account_syncs_right_away(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.start_sync(user_id, manual=False, now=NOW)
    sync._join_all()
    sync.link(user_id, accounts["Example Checking"], "SA1")
    assert sync.start_sync(user_id, manual=True, now=NOW + timedelta(minutes=1)) == "started"
    sync._join_all()
    assert len(fake.calls) == 1


# --- the last outcome --------------------------------------------------------------

def test_the_last_outcome_is_kept_scrubbed_and_shown_in_the_title(db, user_id, accounts, fake):
    connected(db, user_id)
    checking = accounts["Example Checking"]
    sync.link(user_id, checking, "SA1")
    add_imported(db, user_id, checking, "Example Checking", date(2026, 3, 17), "ACME COFFEE 0042", -10.0)
    fake.accounts([sfin_account("SA1", txns=[txn("T1"), txn("T2", amount="-20.00", description="SAMPLE BOOKS")])],
                  errlist=[{"msg": "reauth needed at " + ACCESS}])
    assert sync.sync_user(user_id, NOW).ok
    loaded = sync.load_connection(user_id)
    lines = loaded["last_outcome"].split("\n")
    assert lines[0] == "Example Checking: 1 new, 1 matched existing, 0 already imported"
    assert lines[1].startswith("reauth needed at") and "pass" not in lines[1] and "bridge.simplefin.org" not in lines[1]
    assert "access_url" not in loaded
    title = sync.status(user_id, now=NOW + timedelta(hours=1))["title"]
    assert title.startswith(f"last sync {NOW:%Y-%m-%d %H:%M} · Example Checking: 1 new, 1 matched existing")
    assert "pass" not in title

    fake.accounts([sfin_account("SA1", txns=[txn("T1")])])
    assert sync.sync_user(user_id, NOW + timedelta(hours=1)).ok
    assert sync.load_connection(user_id)["last_outcome"] is None


def test_a_long_outcome_keeps_the_title_short(db, user_id, accounts, fake):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    fake.accounts([sfin_account("SA1")], errlist=[{"msg": "y" * 190}] * 5)
    sync.sync_user(user_id, NOW)
    title = sync.status(user_id, now=NOW + timedelta(minutes=1))["title"]
    assert len(title) <= 300 and title.endswith(f"sync again at {NOW + timedelta(minutes=15):%H:%M}")


# --- account list failures -----------------------------------------------------------

def test_a_malformed_account_list_is_a_bad_response(db, user_id, fake):
    connected(db, user_id)
    fake.accounts_reply = (200, b'{"accounts": ["not an account"], "connections": [7]}')
    with pytest.raises(SimplefinError) as err:
        sync.available_accounts(user_id)
    assert err.value.kind == "bad_response"


def test_a_failed_account_list_is_not_asked_again_for_two_minutes(db, user_id, fake, monkeypatch):
    connected(db, user_id)
    clock = [1000.0]
    monkeypatch.setattr(sync, "_clock", lambda: clock[0])
    fake.error = URLError("down")
    with pytest.raises(SimplefinError):
        sync.available_accounts(user_id)
    clock[0] += 100
    with pytest.raises(SimplefinError):
        sync.available_accounts(user_id)
    assert len(fake.calls) == 1
    clock[0] += 30
    fake.error = None
    assert sync.available_accounts(user_id) == []
    assert len(fake.calls) == 2


# --- daily request budget ----------------------------------------------------------------

def test_twenty_requests_a_day_at_most(db, user_id, accounts, fake, monkeypatch):
    connected(db, user_id)
    sync.link(user_id, accounts["Example Checking"], "SA1")
    sync.available_accounts(user_id, now=NOW)
    for minute in range(1, 20):
        sync.sync_user(user_id, NOW + timedelta(minutes=minute))
    assert len(fake.calls) == 20

    later = NOW + timedelta(hours=3)
    assert sync.start_sync(user_id, manual=True, now=later) == "wait"
    assert sync.start_sync(user_id, manual=False, now=later) == "wait"
    assert sync.status(user_id, now=later)["next_manual_at"] == (NOW + timedelta(hours=24)).isoformat()
    sync._accounts_cache.clear()
    with pytest.raises(SimplefinError) as err:
        sync.available_accounts(user_id, now=later)
    assert str(err.value) == "simplefin's daily limit is reached. try again later."
    assert not sync.sync_user(user_id, later).ok
    assert len(fake.calls) == 20
    assert sync.load_connection(user_id)["state"] == "ok"

    assert sync.start_sync(user_id, manual=True, now=NOW + timedelta(hours=24, seconds=1)) == "started"
    sync._join_all()
    assert len(fake.calls) == 21
