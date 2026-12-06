"""Mark duplicate (#141): a transaction stored twice is cleared for good.

All data here is synthetic.
"""

from datetime import date, datetime

import pytest

import duplicates
import inbox
import simplefin_sync as sync
from conftest import add_bill, add_imported, reconcile


@pytest.fixture
def checking(accounts):
    return {"id": accounts["Example Checking"], "name": "Example Checking", "account_type": "checking"}


def add(db, user_id, account, when, description, amount):
    return add_imported(db, user_id, account["id"], account["name"], when, description, amount)


def sfin_rows(account, when, description, amount, txn_id):
    txn = {"id": txn_id, "posted": int(datetime(when.year, when.month, when.day, 12).timestamp()),
           "amount": f"{amount:.2f}", "description": description, "pending": False}
    return sync.to_rows(account, {"id": "A1", "transactions": [txn]})


def ids(db, user_id):
    return [row[0] for row in db.fetch_all(
        "SELECT id FROM imported_transactions WHERE user_id = ? ORDER BY id", [user_id])]


def total(db, user_id):
    return round(db.fetch_one("SELECT COALESCE(SUM(amount), 0) FROM imported_transactions WHERE user_id = ?",
                              [user_id])[0], 2)


def test_candidates_are_same_account_and_amount_within_a_week(db, user_id, checking, accounts):
    tx = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE", -5.00)
    near = add(db, user_id, checking, date(2026, 3, 16), "ACME COFFEE SHOP", -5.00)
    add(db, user_id, checking, date(2026, 3, 18), "ACME COFFEE LATE", -5.00)       # 8 days away
    add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE OTHER", -5.01)      # a cent off
    card = {"id": accounts["Example Card"], "name": "Example Card"}
    add(db, user_id, card, date(2026, 3, 10), "ACME COFFEE CARD", -5.00)           # another account
    assert [c["id"] for c in duplicates.candidates(user_id, tx)] == [near]


def test_marking_drops_the_copy_and_moves_exactly_its_amount(db, user_id, checking):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE", -5.00)
    drop = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE 2", -5.00)
    add(db, user_id, checking, date(2026, 3, 11), "EXAMPLE GROCER", -40.00)
    before = total(db, user_id)
    duplicates.mark(user_id, drop, keep)
    assert drop not in ids(db, user_id) and keep in ids(db, user_id)
    assert total(db, user_id) == round(before + 5.00, 2)


def test_only_a_copy_with_the_same_account_and_amount_can_be_marked(db, user_id, checking, accounts):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE", -5.00)
    other_amount = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE 2", -6.00)
    card = {"id": accounts["Example Card"], "name": "Example Card"}
    other_account = add(db, user_id, card, date(2026, 3, 10), "ACME COFFEE 3", -5.00)
    for drop in (other_amount, other_account, keep):
        with pytest.raises(ValueError):
            duplicates.mark(user_id, drop, keep)
    assert len(ids(db, user_id)) == 3


def test_category_note_match_and_splits_move_to_a_bare_kept_row(db, user_id, checking):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME UTILITIES", -50.00)
    drop = add(db, user_id, checking, date(2026, 3, 10), "ACME UTILITIES 2", -50.00)
    category = db.fetch_one("SELECT id FROM categories WHERE user_id = ? LIMIT 1", [user_id])
    category_id = category[0] if category else db.fetch_one(
        "INSERT INTO categories (user_id, name) VALUES (?, 'utilities') RETURNING id", [user_id])[0]
    bill = add_bill(db, user_id, "Acme Utilities", 50.00, date(2026, 3, 10), account_id=checking["id"])
    db.execute("UPDATE imported_transactions SET category_id = ?, note = 'meter' "
               "WHERE id = ?", [category_id, drop])
    reconcile(db, user_id, "bill", bill, drop)
    db.execute("INSERT INTO transaction_splits (user_id, imported_transaction_id, category_id, amount) "
               "VALUES (?, ?, ?, 20)", [user_id, drop, category_id])
    duplicates.mark(user_id, drop, keep)
    kept = db.fetch_one("SELECT category_id, note FROM imported_transactions WHERE id = ?", [keep])
    assert kept == (category_id, "meter")
    assert db.fetch_one("SELECT imported_transaction_id FROM expected_reconciliations WHERE user_id = ?",
                        [user_id])[0] == keep
    assert db.fetch_one("SELECT imported_transaction_id FROM transaction_splits WHERE user_id = ?",
                        [user_id])[0] == keep


def test_the_kept_rows_own_settings_win(db, user_id, checking):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE", -5.00)
    drop = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE 2", -5.00)
    db.execute("UPDATE imported_transactions SET note = 'kept' WHERE id = ?", [keep])
    db.execute("UPDATE imported_transactions SET note = 'dropped' WHERE id = ?", [drop])
    duplicates.mark(user_id, drop, keep)
    assert db.fetch_one("SELECT note FROM imported_transactions WHERE id = ?", [keep])[0] == "kept"


def test_undo_puts_everything_back(db, user_id, checking):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME UTILITIES", -50.00)
    drop = add(db, user_id, checking, date(2026, 3, 10), "ACME UTILITIES 2", -50.00)
    bill = add_bill(db, user_id, "Acme Utilities", 50.00, date(2026, 3, 10), account_id=checking["id"])
    db.execute("UPDATE imported_transactions SET note = 'meter' WHERE id = ?", [drop])
    reconcile(db, user_id, "bill", bill, drop)
    snapshot = db.fetch_all("SELECT * FROM imported_transactions WHERE user_id = ? ORDER BY id", [user_id])
    action = duplicates.mark(user_id, drop, keep)
    assert inbox.undo(user_id, action) == "Undone"
    assert db.fetch_all("SELECT * FROM imported_transactions WHERE user_id = ? ORDER BY id", [user_id]) == snapshot
    assert db.fetch_one("SELECT imported_transaction_id FROM expected_reconciliations WHERE user_id = ?",
                        [user_id])[0] == drop
    assert db.fetch_one("SELECT COUNT(*) FROM duplicates WHERE user_id = ?", [user_id])[0] == 0


def test_a_dropped_simplefin_copy_does_not_come_back_on_the_next_sync(db, user_id, checking):
    keep = add(db, user_id, checking, date(2026, 3, 10), "ACME COFFEE", -5.00)
    rows = lambda: sfin_rows(checking, date(2026, 3, 10), "EXAMPLE FEED NAME", -5.00, "T1")  # noqa: E731
    assert db.upsert_imported_transactions(user_id, rows(), "simplefin")["inserted"] == 1
    drop = [i for i in ids(db, user_id) if i != keep][0]
    duplicates.mark(user_id, drop, keep)
    again = db.upsert_imported_transactions(user_id, rows(), "simplefin")
    assert (again["inserted"], again["paired"]) == (0, 0)
    assert ids(db, user_id) == [keep]


def test_a_dropped_csv_copy_does_not_come_back_on_a_reimport(db, user_id, checking):
    csv_row = {"account": checking["name"], "account_id": checking["id"], "tx_date": date(2026, 3, 10),
               "description": "ACME COFFEE", "merchant": "ACME COFFEE", "amount": -5.00, "flow": "expense",
               "is_transfer": False, "raw_type": ""}
    rows = lambda: [dict(csv_row), dict(csv_row)]  # noqa: E731  two identical lines in one export
    assert db.upsert_imported_transactions(user_id, rows(), "export.csv")["inserted"] == 2
    keep, drop = ids(db, user_id)
    duplicates.mark(user_id, drop, keep)
    again = db.upsert_imported_transactions(user_id, rows(), "export.csv")
    assert again["inserted"] == 0
    assert ids(db, user_id) == [keep]
