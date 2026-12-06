"""A transaction brought in by csv and again by simplefin is paired, not added twice.

All data here is synthetic.
"""

from datetime import date, datetime

import pytest

import import_templates as it
import simplefin_sync as sync
from reconcile import normalize, pair_rows, texts_match
from conftest import add_imported

EXPORT = "export.csv"


@pytest.fixture
def checking(accounts):
    return {"id": accounts["Example Checking"], "name": "Example Checking", "account_type": "checking"}


def sfin_rows(account, *txns):
    """simplefin rows for (date, description, amount, txn id) tuples."""
    transactions = [
        {"id": txn_id, "posted": int(datetime(when.year, when.month, when.day, 12).timestamp()),
         "amount": f"{amount:.2f}", "description": description, "payee": description, "pending": False}
        for when, description, amount, txn_id in txns
    ]
    return sync.to_rows(account, {"id": "A1", "transactions": transactions})


def csv_row(account, when, description, amount):
    return {"account": account["name"], "account_id": account["id"], "tx_date": when,
            "description": description, "merchant": description, "amount": amount,
            "flow": "expense" if amount < 0 else "income", "is_transfer": False, "raw_type": ""}


def simplefin_id_of(db, row_id):
    return db.fetch_one("SELECT simplefin_id FROM imported_transactions WHERE id = ?", [row_id])[0]


def count_rows(db, user_id):
    return db.fetch_one("SELECT COUNT(*) FROM imported_transactions WHERE user_id = ?", [user_id])[0]


def add_csv(db, user_id, account, when, description, amount):
    return add_imported(db, user_id, account["id"], account["name"], when, description, amount)


def test_normalize():
    assert normalize("Acme Coffee #0042, Springfield") == "ACME COFFEE SPRINGFIELD"


def test_merchant_inside_description_matches():
    assert texts_match({"merchant": "ACME COFFEE", "description": "x"},
                       {"merchant": "SQ", "description": "SQ *ACME COFFEE 42"})


def test_short_merchant_does_not_match_by_containment():
    assert not texts_match({"merchant": "SQ", "description": "x"},
                           {"merchant": "ACME", "description": "SQ *ACME COFFEE 42"})


def test_equal_merchants_match_and_empty_ones_do_not():
    assert texts_match({"merchant": "Acme Coffee 1", "description": "a"},
                       {"merchant": "ACME COFFEE", "description": "b"})
    assert not texts_match({"merchant": "#1", "description": "a"}, {"merchant": "", "description": "b"})


def test_description_inside_the_other_matches_when_merchants_differ():
    # a bank prefixes its export and keeps punctuation that the feed drops;
    # each source names the merchant its own way
    feed = {"merchant": "P2P Transfer", "description": "examplepay transfer appjordan springfield il"}
    export = {"merchant": "Jordan Lee", "description": "withdrawal debit card examplepay transfer app*jordan springfield il"}
    assert texts_match(feed, export) and texts_match(export, feed)


def test_equal_descriptions_match_when_merchants_differ():
    assert texts_match({"merchant": "Example Financial", "description": "deposit ach 1001 co: example bank"},
                       {"merchant": "Savings top-up", "description": "deposit ach 1001 co: example bank"})


def test_short_description_does_not_match_by_containment():
    assert not texts_match({"merchant": "", "description": "ATM 42"},
                           {"merchant": "", "description": "ATM WITHDRAWAL ACME PLAZA"})


def test_pair_rows_uses_each_existing_row_once():
    existing = [{"id": 7, "tx_date": date(2026, 3, 2), "amount": -5.0, "merchant": "ACME", "description": "ACME"}]
    incoming = [{"tx_date": date(2026, 3, 2), "amount": -5.0, "merchant": "ACME", "description": "ACME"}] * 2
    assert pair_rows(incoming, existing) == {0: 7}


def test_a_simplefin_copy_of_a_csv_row_is_paired_not_added(db, user_id, checking):
    csv_id = add_csv(db, user_id, checking, date(2026, 3, 2), "ACME COFFEE 0042", -5.00)
    result = db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 4), "ACME COFFEE", -5.00, "T1")), "simplefin")
    assert (result["inserted"], result["paired"], result["skipped"]) == (0, 1, 0)
    assert simplefin_id_of(db, csv_id) == "T1"
    assert count_rows(db, user_id) == 1


def test_a_simplefin_copy_is_paired_by_description_when_merchants_differ(db, user_id, checking):
    csv_id = add_csv(db, user_id, checking, date(2026, 3, 2),
                     "withdrawal debit card examplepay transfer app*jordan springfield il", -20.00)
    db.execute("UPDATE imported_transactions SET merchant = 'Jordan Lee' WHERE id = ?", [csv_id])
    rows = sfin_rows(checking, (date(2026, 3, 2), "examplepay transfer appjordan springfield il", -20.00, "T1"))
    rows[0]["merchant"] = "P2P Transfer"
    result = db.upsert_imported_transactions(user_id, rows, "simplefin")
    assert (result["inserted"], result["paired"]) == (0, 1)
    assert simplefin_id_of(db, csv_id) == "T1"


def test_resync_counts_already_imported_not_matched(db, user_id, checking):
    add_csv(db, user_id, checking, date(2026, 3, 2), "ACME COFFEE 0042", -5.00)
    rows = lambda: sfin_rows(checking, (date(2026, 3, 4), "ACME COFFEE", -5.00, "T1"))  # noqa: E731
    db.upsert_imported_transactions(user_id, rows(), "simplefin")
    again = db.upsert_imported_transactions(user_id, rows(), "simplefin")
    assert (again["inserted"], again["paired"], again["skipped"]) == (0, 0, 1)


def test_four_days_apart_or_a_cent_off_is_new(db, user_id, checking):
    add_csv(db, user_id, checking, date(2026, 3, 2), "ACME COFFEE", -5.00)
    result = db.upsert_imported_transactions(user_id, sfin_rows(
        checking,
        (date(2026, 3, 6), "ACME COFFEE", -5.00, "T1"),
        (date(2026, 3, 2), "ACME COFFEE", -5.01, "T2"),
    ), "simplefin")
    assert (result["inserted"], result["paired"]) == (2, 0)


def test_two_identical_charges_one_held_by_csv(db, user_id, checking):
    csv_id = add_csv(db, user_id, checking, date(2026, 3, 2), "ACME COFFEE", -5.00)
    result = db.upsert_imported_transactions(user_id, sfin_rows(
        checking,
        (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1"),
        (date(2026, 3, 2), "ACME COFFEE", -5.00, "T2"),
    ), "simplefin")
    assert (result["inserted"], result["paired"], result["skipped"]) == (1, 1, 0)
    assert simplefin_id_of(db, csv_id) == "T1"
    inserted = db.fetch_all(
        "SELECT import_method, simplefin_id FROM imported_transactions WHERE user_id = ? AND id <> ?",
        [user_id, csv_id])
    assert inserted == [("simplefin", "T2")]


def test_closest_date_wins(db, user_id, checking):
    add_csv(db, user_id, checking, date(2026, 3, 1), "ACME COFFEE", -5.00)
    near = add_csv(db, user_id, checking, date(2026, 3, 3), "ACME COFFEE", -5.00)
    result = db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 3), "ACME COFFEE", -5.00, "T1")), "simplefin")
    assert result["paired"] == 1
    assert simplefin_id_of(db, near) == "T1"


def test_csv_reimport_after_pairing_is_already_imported(db, user_id, checking):
    db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 4), "ACME COFFEE", -5.00, "T1")), "simplefin")
    first = db.upsert_imported_transactions(
        user_id, [csv_row(checking, date(2026, 3, 2), "ACME COFFEE 0042", -5.00)], EXPORT)
    assert (first["inserted"], first["paired"], first["skipped"]) == (0, 1, 0)
    again = db.upsert_imported_transactions(
        user_id, [csv_row(checking, date(2026, 3, 2), "ACME COFFEE 0042", -5.00)], EXPORT)
    assert (again["inserted"], again["paired"], again["skipped"]) == (0, 0, 1)
    assert count_rows(db, user_id) == 1


def test_exact_cross_method_copy_counts_as_matched(db, user_id, checking):
    add_csv(db, user_id, checking, date(2026, 3, 2), "ACME COFFEE", -5.00)
    result = db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1")), "simplefin")
    assert (result["inserted"], result["paired"], result["skipped"]) == (0, 1, 0)


def test_same_method_duplicates_unchanged(db, user_id, checking):
    rows = lambda: [csv_row(checking, date(2026, 3, 2), "ACME COFFEE", -5.00)] * 2  # noqa: E731
    first = db.upsert_imported_transactions(user_id, [dict(r) for r in rows()], EXPORT)
    again = db.upsert_imported_transactions(user_id, [dict(r) for r in rows()], EXPORT)
    assert (first["inserted"], again["inserted"], again["skipped"], again["paired"]) == (2, 0, 2, 0)


def test_simplefin_rows_keep_their_own_fingerprint(db, user_id, checking):
    rows = sfin_rows(checking, (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1"))
    db.upsert_imported_transactions(user_id, rows, "simplefin")
    stored = db.fetch_one("SELECT fingerprint, import_method FROM imported_transactions WHERE user_id = ?",
                          [user_id])
    assert stored == (sync.fingerprint("A1", "T1"), "simplefin")


def test_message():
    assert it.import_message("Example Checking", {"inserted": 12, "paired": 4, "skipped": 30}) == \
        "Example Checking: 12 new, 4 matched existing, 30 already imported"
    assert it.import_message("Example Checking", {"inserted": 1, "paired": 0, "skipped": 0}) == \
        "Example Checking: 1 new, 0 already imported"


def test_new_identical_simplefin_charge_on_resync_is_added(db, user_id, checking):
    db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1")), "simplefin")
    result = db.upsert_imported_transactions(user_id, sfin_rows(
        checking,
        (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1"),
        (date(2026, 3, 2), "ACME COFFEE", -5.00, "T3"),
    ), "simplefin")
    assert (result["inserted"], result["paired"], result["skipped"]) == (1, 0, 1)
    assert count_rows(db, user_id) == 2


def test_csv_reimport_under_reworded_label_after_pairing_is_already_imported(db, user_id, checking):
    db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1")), "simplefin")
    db.upsert_imported_transactions(
        user_id, [csv_row(checking, date(2026, 3, 2), "ACME COFFEE", -5.00)], EXPORT)
    relabelled = {**csv_row(checking, date(2026, 3, 2), "ACME COFFEE", -5.00), "account": "Checking Export"}
    result = db.upsert_imported_transactions(user_id, [relabelled], "other.csv")
    assert (result["inserted"], result["paired"], result["skipped"]) == (0, 0, 1)
    assert count_rows(db, user_id) == 1


def test_reworded_csv_absorbs_only_as_many_rows_as_are_paired(db, user_id, checking):
    db.upsert_imported_transactions(
        user_id, sfin_rows(checking, (date(2026, 3, 2), "ACME COFFEE", -5.00, "T1")), "simplefin")
    db.upsert_imported_transactions(
        user_id, [csv_row(checking, date(2026, 3, 2), "ACME COFFEE", -5.00)], EXPORT)
    row = {**csv_row(checking, date(2026, 3, 2), "ACME COFFEE", -5.00), "account": "Checking Export"}
    result = db.upsert_imported_transactions(user_id, [dict(row), dict(row)], "other.csv")
    assert (result["inserted"], result["skipped"]) == (1, 1)
