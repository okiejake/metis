"""SimpleFIN sync: the connection, account links, and turning SimpleFIN
transactions into Metis import rows. The access URL is read only to make a
request; it is never returned, logged or put in a message."""

import hashlib
import logging
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence

import services as db
import simplefin
from import_templates import classify, derive_merchant, import_message, import_rows
from services import _import_squash
from simplefin import SimplefinError

OVERLAP = timedelta(days=5)
MAX_HISTORY = timedelta(days=89)  # strictly inside simplefin's 90-day limit
AUTO_EVERY = timedelta(hours=24)
MANUAL_GAP = timedelta(minutes=15)
DAILY_REQUESTS = 20  # every request with the access URL, in any rolling 24 hours
REQUEST_WINDOW = timedelta(hours=24)
ACCOUNTS_CACHE_SECONDS = 10 * 60
ACCOUNTS_FAILURE_SECONDS = 2 * 60
TITLE_MAX = 300
SYNC_FAILED = "sync failed. it will try again later."

log = logging.getLogger(__name__)


def fingerprint(sfin_account_id: str, txn_id: str) -> str:
    return hashlib.sha256(f"simplefin|{sfin_account_id}|{txn_id}".encode()).hexdigest()


def to_rows(account: Mapping[str, Any], sfin_account: Mapping[str, Any],
            transfer_patterns: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """One row per posted transaction, shaped like import_templates.parse_row's.
    The day simplefin says it posted is its clearing date; the day it was made
    is simplefin's transacted_at, or the posted day when it gives none."""
    on_card = account.get("account_type") == "credit_card"
    rows = []
    for txn in sfin_account.get("transactions") or []:
        posted = int(txn.get("posted") or 0)
        if txn.get("pending") or posted == 0:
            continue
        transacted = int(txn.get("transacted_at") or 0) or posted
        value = Decimal(str(txn["amount"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        description = _import_squash(txn.get("description"))
        payee = _import_squash(txn.get("payee") or (txn.get("extra") or {}).get("payee"))
        amount, flow, is_transfer = classify(description, "", value > 0, float(abs(value)), account,
                                             transfer_patterns)
        rows.append({
            "account": account["name"],
            "account_id": int(account["id"]),
            "tx_date": datetime.fromtimestamp(transacted).date(),
            "clearing_date": datetime.fromtimestamp(posted).date(),
            "description": description,
            "merchant": payee or derive_merchant(description, on_card),
            "amount": amount,
            "flow": flow,
            "is_transfer": is_transfer,
            "raw_type": "",
            "import_method": "simplefin",
            "simplefin_id": str(txn["id"]),
            "fingerprint": fingerprint(str(sfin_account["id"]), str(txn["id"])),
        })
    return rows


# --- connection -----------------------------------------------------------------

_CONNECTION_COLUMNS = ("user_id, claimed_at, last_attempt_at, last_success_at, last_auto_at, state, last_error, "
                       "last_outcome")


def connect(user_id: int, setup_token: str, now: Optional[datetime] = None) -> None:
    """Claim the setup token and store the access URL, replacing any connection."""
    access_url = simplefin.claim(setup_token)
    with db.get_connection() as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            conn.execute("DELETE FROM simplefin_connections WHERE user_id = ?", [user_id])
            conn.execute("INSERT INTO simplefin_connections (user_id, access_url, claimed_at, state) "
                         "VALUES (?, ?, ?, 'ok')", [user_id, access_url, now or datetime.now()])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    _accounts_cache.pop(user_id, None)


def disconnect(user_id: int) -> None:
    """Forget the access URL and unlink every account. Transactions stay."""
    with db.get_connection() as conn:
        conn.execute("DELETE FROM simplefin_connections WHERE user_id = ?", [user_id])
        conn.execute("UPDATE accounts SET simplefin_account_id = NULL WHERE user_id = ?", [user_id])
    _accounts_cache.pop(user_id, None)


def load_connection(user_id: int) -> Optional[Dict[str, Any]]:
    rows = db.query_all(f"SELECT {_CONNECTION_COLUMNS} FROM simplefin_connections WHERE user_id = ?", [user_id])
    return rows[0] if rows else None


def _access_url(user_id: int) -> Optional[str]:
    row = db.fetch_one("SELECT access_url FROM simplefin_connections WHERE user_id = ?", [user_id])
    return row[0] if row else None


def _record_failure(user_id: int, err: SimplefinError) -> None:
    state = "revoked" if err.kind == "revoked" else "failed"
    db.execute("UPDATE simplefin_connections SET state = ?, last_error = ? WHERE user_id = ?",
               [state, str(err), user_id])


def _record_outcome(user_id: int, messages: List[str], access_url: Optional[str]) -> None:
    lines = [simplefin.scrub(line, access_url) for line in messages]
    db.execute("UPDATE simplefin_connections SET last_outcome = ? WHERE user_id = ?",
               ["\n".join(lines) or None, user_id])


def _log_unexpected(user_id: int, access_url: Optional[str]) -> None:
    """Log the current exception's traceback, each line scrubbed of the access URL."""
    lines = traceback.format_exc().splitlines()
    log.error("simplefin sync for user %s failed unexpectedly:\n%s", user_id,
              "\n".join(simplefin.scrub(line, access_url) for line in lines))


def _record_unexpected(user_id: int, access_url: Optional[str]) -> None:
    _log_unexpected(user_id, access_url)
    try:
        db.execute("UPDATE simplefin_connections SET state = 'failed', last_error = ? WHERE user_id = ?",
                   [SYNC_FAILED, user_id])
    except Exception:
        _log_unexpected(user_id, access_url)


# --- request budget ---------------------------------------------------------------

_budget_lock = threading.Lock()


def _budget_free_at(user_id: int, now: datetime) -> Optional[datetime]:
    """None while a request is within the daily budget; otherwise when the
    oldest request of the last 24 hours falls out of it."""
    times = [row[0] for row in db.fetch_all(
        "SELECT requested_at FROM simplefin_requests WHERE user_id = ? AND requested_at > ? ORDER BY requested_at",
        [user_id, now - REQUEST_WINDOW])]
    if len(times) < DAILY_REQUESTS:
        return None
    return times[len(times) - DAILY_REQUESTS] + REQUEST_WINDOW


def _spend(user_id: int, now: datetime) -> None:
    """Count one request against the daily budget, or raise SimplefinError("limit")."""
    with _budget_lock:
        if _budget_free_at(user_id, now) is not None:
            raise SimplefinError("limit")
        db.execute("DELETE FROM simplefin_requests WHERE user_id = ? AND requested_at <= ?",
                   [user_id, now - REQUEST_WINDOW])
        db.execute("INSERT INTO simplefin_requests (user_id, requested_at) VALUES (?, ?)", [user_id, now])


# --- linking --------------------------------------------------------------------

_clock = time.monotonic
_accounts_cache: Dict[int, tuple] = {}


def available_accounts(user_id: int, account_id: Optional[int] = None,
                       now: Optional[datetime] = None) -> List[Dict[str, str]]:
    """SimpleFIN accounts not linked to another Metis account (account_id's own
    link stays listed). One balances-only request, reused for ten minutes; a
    failure is reused for two."""
    cached = _accounts_cache.get(user_id)
    age = _clock() - cached[0] if cached else None
    if cached and isinstance(cached[1], SimplefinError) and age < ACCOUNTS_FAILURE_SECONDS:
        raise cached[1]
    if cached and not isinstance(cached[1], SimplefinError) and age < ACCOUNTS_CACHE_SECONDS:
        listed = cached[1]
    else:
        access_url = _access_url(user_id)
        if not access_url:
            return []
        _spend(user_id, now or datetime.now())
        try:
            listed = _parse_accounts(simplefin.fetch_accounts(access_url, None, None, balances_only=True))
        except SimplefinError as err:
            if err.kind == "revoked":
                _record_failure(user_id, err)
            _accounts_cache[user_id] = (_clock(), err)
            raise
        _accounts_cache[user_id] = (_clock(), listed)
    taken = {row[0] for row in db.fetch_all(
        "SELECT simplefin_account_id FROM accounts WHERE user_id = ? AND simplefin_account_id IS NOT NULL "
        "AND id IS DISTINCT FROM ?", [user_id, account_id])}
    return [dict(a) for a in listed if a["id"] not in taken]


def _parse_accounts(data: Mapping[str, Any]) -> List[Dict[str, str]]:
    try:
        institutions = {c.get("conn_id"): c.get("name") or "" for c in data.get("connections") or []}
        return [{"id": str(a["id"]), "name": str(a.get("name") or ""),
                 "institution": str(institutions.get(a.get("conn_id"), ""))}
                for a in data.get("accounts") or [] if a.get("id")]
    except (KeyError, TypeError, ValueError, AttributeError):
        # its text may carry anything, so none of it is kept
        raise SimplefinError("bad_response") from None


def link(user_id: int, account_id: int, simplefin_account_id: Optional[str]) -> None:
    simplefin_account_id = simplefin_account_id or None
    if simplefin_account_id and db.fetch_one(
            "SELECT 1 FROM accounts WHERE user_id = ? AND simplefin_account_id = ? AND id <> ?",
            [user_id, simplefin_account_id, account_id]):
        raise ValueError("that simplefin account is already linked")
    db.execute("UPDATE accounts SET simplefin_account_id = ? WHERE id = ? AND user_id = ?",
               [simplefin_account_id, account_id, user_id])


def _linked_accounts(user_id: int) -> List[Dict[str, Any]]:
    return db.query_all("SELECT id, name, account_type, simplefin_account_id FROM accounts "
                        "WHERE user_id = ? AND simplefin_account_id IS NOT NULL ORDER BY id", [user_id])


# --- sync -----------------------------------------------------------------------

def sync_window(user_id: int, now: datetime) -> datetime:
    """Five days before the oldest of each linked account's latest simplefin
    transaction; MAX_HISTORY for an account with none, and never further back."""
    floor = now - MAX_HISTORY
    rows = db.fetch_all(
        "SELECT (SELECT MAX(t.tx_date) FROM imported_transactions t "
        "        WHERE t.account_id = a.id AND t.simplefin_id IS NOT NULL) "
        "FROM accounts a WHERE a.user_id = ? AND a.simplefin_account_id IS NOT NULL", [user_id])
    if not rows or any(latest is None for (latest,) in rows):
        return floor
    start = min(datetime.combine(latest, datetime.min.time()) for (latest,) in rows) - OVERLAP
    return max(start, floor)


@dataclass
class SyncOutcome:
    ok: bool
    added: int = 0
    messages: List[str] = field(default_factory=list)


def sync_user(user_id: int, now: Optional[datetime] = None) -> SyncOutcome:
    """One request for every linked account, stored like a CSV import. Records
    the attempt and its outcome on the connection; never raises SimplefinError.
    Only a real request is recorded: with nothing linked, or the daily budget
    spent, nothing is asked and nothing changes."""
    now = now or datetime.now()
    access_url = None
    outcome = SyncOutcome(ok=True)
    try:
        access_url = _access_url(user_id)
        if not access_url:
            return SyncOutcome(ok=False)
        linked = _linked_accounts(user_id)
        if not linked:
            return outcome
        start = sync_window(user_id, now)
        try:
            _spend(user_id, now)
        except SimplefinError:
            return SyncOutcome(ok=False)
        db.execute("UPDATE simplefin_connections SET last_attempt_at = ? WHERE user_id = ?", [now, user_id])
        data = simplefin.fetch_accounts(access_url, start, now,
                                        account_ids=[a["simplefin_account_id"] for a in linked])
        _store(user_id, linked, data, access_url, outcome)
        db.execute("UPDATE simplefin_connections SET state = 'ok', last_error = NULL, last_success_at = ? "
                   "WHERE user_id = ?", [now, user_id])
        _record_outcome(user_id, outcome.messages, access_url)
        return outcome
    except SimplefinError as err:
        _record_failure(user_id, err)
    except Exception:  # not simplefin's fault: keep a scrubbed trace for the server log
        _record_unexpected(user_id, access_url)
    try:
        _record_outcome(user_id, outcome.messages, access_url)
    except Exception:
        _log_unexpected(user_id, access_url)
    return SyncOutcome(ok=False, added=outcome.added)


def _parse(user_id: int, linked: List[Dict[str, Any]], data: Mapping[str, Any], access_url: str):
    """Rows per linked account, the missing-account lines and the errlist lines.
    Raises SimplefinError("bad_response") on a malformed reply, before anything is stored."""
    patterns = db.card_payment_patterns(user_id)
    try:
        by_id = {str(a.get("id")): a for a in data.get("accounts") or []}
        found, missing = [], []
        for account in linked:
            sfin_account = by_id.get(account["simplefin_account_id"])
            if sfin_account is None:
                missing.append(f"{account['name']}: not in simplefin's reply")
            else:
                found.append((account, to_rows(account, sfin_account, patterns)))
        notes = []
        for err in data.get("errlist") or []:
            text = err.get("msg") if isinstance(err, Mapping) else err
            if text:
                notes.append(simplefin.scrub(text, access_url))
    except (KeyError, TypeError, ValueError, AttributeError, InvalidOperation):
        # its text may carry anything, so none of it is kept
        raise SimplefinError("bad_response") from None
    return found, missing + notes


def _store(user_id: int, linked: List[Dict[str, Any]], data: Mapping[str, Any], access_url: str,
           outcome: SyncOutcome) -> None:
    found, notes = _parse(user_id, linked, data, access_url)
    for account, rows in found:
        if not rows:
            continue
        result = import_rows(user_id, rows, "simplefin")
        outcome.added += result["inserted"]
        if result["inserted"] or result.get("paired"):
            outcome.messages.append(import_message(account["name"], result))
    outcome.messages += notes


# --- background runner ------------------------------------------------------------

_guard = threading.Lock()
_locks: Dict[int, threading.Lock] = {}
_threads: Dict[int, threading.Thread] = {}
_last_added: Dict[int, int] = {}


def _lock_for(user_id: int) -> threading.Lock:
    with _guard:
        return _locks.setdefault(user_id, threading.Lock())


def start_sync(user_id: int, manual: bool, now: Optional[datetime] = None) -> str:
    """Start a background sync if the request budget allows. A request while
    one runs joins it rather than starting another. With nothing linked there
    is nothing to ask, and no attempt is recorded."""
    now = now or datetime.now()
    connection = load_connection(user_id)
    if connection is None:
        return "none"
    if connection["state"] == "revoked":
        return "revoked"
    lock = _lock_for(user_id)
    if not lock.acquire(blocking=False):
        return "running"
    started = False
    try:
        connection = load_connection(user_id)  # re-read under the lock: a run may have just finished
        if connection is None:
            return "none"
        if connection["state"] == "revoked":
            return "revoked"
        if not _linked_accounts(user_id):
            return "unlinked"
        if _budget_free_at(user_id, now) is not None:
            return "wait"
        if manual:
            last = connection["last_attempt_at"]
            if last is not None and now - last < MANUAL_GAP:
                return "wait"
        else:
            last = connection["last_auto_at"]
            if last is not None and now - last < AUTO_EVERY:
                return "fresh"
            db.execute("UPDATE simplefin_connections SET last_auto_at = ? WHERE user_id = ?", [now, user_id])
        thread = threading.Thread(target=_run, args=(user_id, now, lock), daemon=True,
                                  name=f"simplefin-sync-{user_id}")
        _threads[user_id] = thread
        thread.start()
        started = True
        return "started"
    finally:
        if not started:
            lock.release()


def _run(user_id: int, now: datetime, lock: threading.Lock) -> None:
    try:
        _last_added[user_id] = sync_user(user_id, now).added
    except Exception:  # sync_user records its own failures; this is a last guard for the thread
        _log_unexpected(user_id, None)
    finally:
        lock.release()


def present(status: Dict[str, Any]) -> Dict[str, Any]:
    """The status with what the header shows: its hover text and icon. The
    last outcome follows the last sync time, shortened to keep the text short."""
    success = status["last_success_at"]
    head = f"last sync {success.replace('T', ' ')[:16]}" if success else "not synced yet"
    broken = status["state"] in ("failed", "revoked")
    tail = ""
    if broken and status["last_error"]:
        tail += f" · {status['last_error']}"
    if status["next_manual_at"]:
        tail += f" · sync again at {status['next_manual_at'][11:16]}"
    outcome = " · ".join((status.get("last_outcome") or "").splitlines())
    room = TITLE_MAX - len(head) - len(tail) - len(" · ")
    if outcome and room > 0:
        head += " · " + (outcome if len(outcome) <= room else outcome[:room - 1] + "…")
    return {**status, "title": (head + tail)[:TITLE_MAX], "icon": "x" if broken else "refresh-cw"}


def status(user_id: int, now: Optional[datetime] = None) -> Dict[str, Any]:
    """What the header shows. next_manual_at is set while a manual sync would wait."""
    now = now or datetime.now()
    connection = load_connection(user_id)
    if connection is None:
        return present({"state": "none", "last_success_at": None, "last_error": None, "last_outcome": None,
                        "next_manual_at": None, "added": 0})
    attempt = connection["last_attempt_at"]
    waits = [attempt + MANUAL_GAP] if attempt is not None and attempt + MANUAL_GAP > now else []
    waits += [at for at in [_budget_free_at(user_id, now)] if at is not None]
    next_manual = max(waits) if waits else None
    success = connection["last_success_at"]
    return present({
        "state": "running" if _lock_for(user_id).locked() else connection["state"],
        "last_success_at": success.isoformat() if success else None,
        "last_error": connection["last_error"],
        "last_outcome": connection["last_outcome"],
        "next_manual_at": next_manual.isoformat() if next_manual else None,
        "added": _last_added.get(user_id, 0),
    })


def next_sync_text(user_id: int) -> str:
    """'sync can run again at HH:MM' while a manual sync would wait, else ''."""
    at = status(user_id)["next_manual_at"]
    return f"sync can run again at {datetime.fromisoformat(at):%H:%M}" if at else ""


def _join_all(timeout: float = 5) -> None:
    """Wait for background syncs to finish (tests)."""
    for thread in list(_threads.values()):
        thread.join(timeout)


def _reset() -> None:
    """Forget in-memory state (tests)."""
    _join_all()
    with _guard:
        _locks.clear()
    _threads.clear()
    _last_added.clear()
    _accounts_cache.clear()
