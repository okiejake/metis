"""Mark duplicate (#141): clear a transaction stored twice, for good.

The copy the user drops is deleted, and its identities (its csv fingerprints,
its simplefin transaction id) are kept in `duplicates`, so neither a sync nor
a csv re-import adds it again (services.duplicate_identities). Its category,
note, bill match and splits move to the kept row when that row has none of
its own. The `duplicates` row also holds everything needed to undo the mark.
"""

import json
from datetime import timedelta
from typing import Any, Dict, List

import services as db
from inbox import record_action

DUPLICATE_WINDOW_DAYS = 7


def _cents(amount: Any) -> int:
    return round(float(amount) * 100)


def candidates(user_id: int, tx_id: int) -> List[Dict[str, Any]]:
    """Rows that could be the original of `tx_id`: the same account and amount
    to the cent, dated within a week, closest date first."""
    tx = db.fetch_one("SELECT account_id, tx_date, amount FROM imported_transactions WHERE id = ? AND user_id = ?",
                      [tx_id, user_id])
    if not tx or tx[0] is None:
        return []
    account_id, when, amount = tx
    window = timedelta(days=DUPLICATE_WINDOW_DAYS)
    rows = db.query_all(
        "SELECT id, tx_date, description, amount FROM imported_transactions "
        "WHERE user_id = ? AND account_id = ? AND id <> ? AND tx_date >= ? AND tx_date <= ? "
        "AND ROUND(amount * 100) = ?",
        [user_id, account_id, tx_id, when - window, when + window, _cents(amount)])
    return sorted(rows, key=lambda row: (abs((row["tx_date"] - when).days), row["id"]))


def _rows(conn: Any, sql: str, params: List[Any]) -> List[Dict[str, Any]]:
    cursor = conn.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _insert(conn: Any, table: str, row: Dict[str, Any]) -> None:
    columns = list(row)
    conn.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
                 [row[column] for column in columns])


def mark(user_id: int, drop_id: int, keep_id: int) -> int:
    """Drop `drop_id` as a copy of `keep_id`. Returns the undo action's id."""
    with db.get_connection() as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            duplicate_id = _mark(conn, user_id, drop_id, keep_id)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    return record_action(user_id, "duplicate", {"duplicate_id": duplicate_id})


def _mark(conn: Any, user_id: int, drop_id: int, keep_id: int) -> int:
    found = {row["id"]: row for row in _rows(
        conn, "SELECT * FROM imported_transactions WHERE user_id = ? AND id IN (?, ?)", [user_id, drop_id, keep_id])}
    drop, keep = found.get(drop_id), found.get(keep_id)
    if drop_id == keep_id or drop is None or keep is None:
        raise ValueError("Transaction not found")
    if drop["account_id"] is None or drop["account_id"] != keep["account_id"] \
            or _cents(drop["amount"]) != _cents(keep["amount"]):
        raise ValueError("a duplicate has the same account and amount")

    moved: Dict[str, Any] = {}
    if keep["category_id"] is None and drop["category_id"] is not None:
        conn.execute("UPDATE imported_transactions SET category_id = ?, category_via = ?, category_rule_id = ? "
                     "WHERE id = ?", [drop["category_id"], drop["category_via"], drop["category_rule_id"], keep_id])
        moved["category"] = [keep["category_id"], keep["category_via"], keep["category_rule_id"]]
    if not keep["note"] and drop["note"]:
        conn.execute("UPDATE imported_transactions SET note = ? WHERE id = ?", [drop["note"], keep_id])
        moved["note"] = keep["note"]

    removed: Dict[str, List[Dict[str, Any]]] = {}
    for table in ("expected_reconciliations", "transaction_splits"):
        held = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ? AND imported_transaction_id = ?",
                            [user_id, keep_id]).fetchone()[0]
        own = _rows(conn, f"SELECT * FROM {table} WHERE user_id = ? AND imported_transaction_id = ?",
                    [user_id, drop_id])
        if own and not held:
            conn.execute(f"UPDATE {table} SET imported_transaction_id = ? "
                         f"WHERE user_id = ? AND imported_transaction_id = ?", [keep_id, user_id, drop_id])
            moved[table] = [row["id"] for row in own]
        elif own:
            conn.execute(f"DELETE FROM {table} WHERE user_id = ? AND imported_transaction_id = ?",
                         [user_id, drop_id])
            removed[table] = own

    duplicate_id = conn.execute(
        "INSERT INTO duplicates (user_id, account_id, kept_id, fingerprint, paired_fingerprint, simplefin_id, "
        "dropped, moved) VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        [user_id, drop["account_id"], keep_id, drop["fingerprint"], drop["paired_fingerprint"],
         drop["simplefin_id"], json.dumps({"row": drop, **removed}, default=str), json.dumps(moved)],
    ).fetchone()[0]
    conn.execute("DELETE FROM imported_transactions WHERE user_id = ? AND id = ?", [user_id, drop_id])
    return int(duplicate_id)


def unmark(user_id: int, duplicate_id: int) -> None:
    """Undo a mark: the dropped row returns with its id, and whatever moved to
    the kept row goes back."""
    with db.get_connection() as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            _unmark(conn, user_id, duplicate_id)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


def _unmark(conn: Any, user_id: int, duplicate_id: int) -> None:
    found = conn.execute("SELECT kept_id, dropped, moved FROM duplicates WHERE id = ? AND user_id = ?",
                         [duplicate_id, user_id]).fetchone()
    if not found:
        return
    keep_id, dropped, moved = int(found[0]), json.loads(found[1]), json.loads(found[2])
    row = dropped["row"]
    _insert(conn, "imported_transactions", row)
    if "category" in moved:
        conn.execute("UPDATE imported_transactions SET category_id = ?, category_via = ?, category_rule_id = ? "
                     "WHERE id = ?", [*moved["category"], keep_id])
    if "note" in moved:
        conn.execute("UPDATE imported_transactions SET note = ? WHERE id = ?", [moved["note"], keep_id])
    for table in ("expected_reconciliations", "transaction_splits"):
        for moved_id in moved.get(table, []):
            conn.execute(f"UPDATE {table} SET imported_transaction_id = ? WHERE user_id = ? AND id = ?",
                         [row["id"], user_id, moved_id])
        for removed in dropped.get(table, []):
            _insert(conn, table, removed)
    conn.execute("DELETE FROM duplicates WHERE id = ? AND user_id = ?", [duplicate_id, user_id])
