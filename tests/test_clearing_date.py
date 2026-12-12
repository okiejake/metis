"""A transaction has two days: the day it was made (tx_date) and the day its
account cleared it (clearing_date). Budgets and spending go by the first;
statements and cash flow go by the second, and a row with no clearing date
cleared the day it was made.

All data here is synthetic.
"""

from datetime import date, datetime

import duckdb
import pytest

import import_templates as it
import migrations
import simplefin_sync as sync

EXPORT = "export.csv"
# The Example Card closes on the 5th: a charge made Aug 4 that clears Aug 7
# belongs to the statement closing Sep 5, not the one closing Aug 5.
MADE, CLEARED = "08/04/2026", "08/07/2026"

FIELDS = {"name": "Example export", "date_field": "Transaction Date", "description_field": "Description",
          "amount_layout": "signed", "amount_field": "Amount", "amount_sign": "inverted"}
WITH_CLEARING = it.build_template({**FIELDS, "clearing_date_field": "Clearing Date"})
WITHOUT_CLEARING = it.build_template(FIELDS)


def raw(made=MADE, cleared=CLEARED, amount="20.00", description="ACME STORE"):
    return {"Transaction Date": made, "Clearing Date": cleared, "Description": description, "Amount": amount}


def import_rows(db, user_id, card_id, template, *raw_rows):
    card = db.load_account_by_id(user_id, card_id)
    return db.upsert_imported_transactions(user_id, [it.parse_row(r, template, card) for r in raw_rows], EXPORT)


@pytest.fixture
def card_id(accounts):
    return accounts["Example Card"]


def stored(db, user_id):
    return db.fetch_all("SELECT tx_date, clearing_date FROM imported_transactions WHERE user_id = ? ORDER BY id",
                        [user_id])


def statement_charges(db, user_id, card_id):
    card = db.load_account_by_id(user_id, card_id)
    return {s["close_date"]: s["charges"]
            for s in db.build_card_statements(user_id, card, date(2026, 9, 30), None, today=date(2026, 9, 20))}


# --- importing ------------------------------------------------------------------

def test_a_template_reads_both_days():
    card = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
    row = it.parse_row(raw(), WITH_CLEARING, card)
    assert (row["tx_date"], row["clearing_date"]) == (date(2026, 8, 4), date(2026, 8, 7))


def test_a_pending_row_has_no_clearing_date():
    card = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
    assert it.parse_row(raw(cleared=""), WITH_CLEARING, card)["clearing_date"] is None


def test_a_template_without_the_column_leaves_it_empty():
    card = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
    assert it.parse_row(raw(), WITHOUT_CLEARING, card)["clearing_date"] is None


def test_a_missing_clearing_column_is_named():
    with pytest.raises(it.CsvImportError, match="Clearing Date"):
        it.parse_rows(["Transaction Date", "Description", "Amount"], [], WITH_CLEARING, {"id": 2, "name": "x"})


def test_the_template_keeps_the_column(db, user_id):
    saved = it.load_template(user_id, it.save_template(user_id, WITH_CLEARING))
    assert saved["clearing_date_field"] == "Clearing Date"


def test_both_days_are_stored(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITH_CLEARING, raw())
    assert stored(db, user_id) == [(date(2026, 8, 4), date(2026, 8, 7))]


def test_reimporting_with_the_column_dates_rows_imported_without_it(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITHOUT_CLEARING, raw(), raw(MADE, "08/06/2026", "5.00", "ACME WIDGETS"))
    result = import_rows(db, user_id, card_id, WITH_CLEARING, raw(), raw(MADE, "08/06/2026", "5.00", "ACME WIDGETS"))

    assert result["inserted"] == 0
    assert stored(db, user_id) == [(date(2026, 8, 4), date(2026, 8, 7)), (date(2026, 8, 4), date(2026, 8, 6))]


def test_reimporting_never_changes_a_clearing_date_already_held(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITH_CLEARING, raw())
    import_rows(db, user_id, card_id, WITH_CLEARING, raw(cleared="08/09/2026"))
    assert stored(db, user_id) == [(date(2026, 8, 4), date(2026, 8, 7))]


def test_a_csv_row_dates_its_simplefin_copy(db, user_id, card_id):
    """A simplefin row that gave no clearing day takes the csv's when they pair."""
    card = db.load_account_by_id(user_id, card_id)
    made = int(datetime(2026, 8, 4, 12).timestamp())
    db.upsert_imported_transactions(user_id, sync.to_rows(card, {"id": "A1", "transactions": [
        {"id": "T1", "posted": made, "amount": "-20.00", "description": "ACME STORE", "pending": False}]}), "simplefin")
    db.execute("UPDATE imported_transactions SET clearing_date = NULL WHERE user_id = ?", [user_id])

    result = import_rows(db, user_id, card_id, WITH_CLEARING, raw())

    assert result["paired"] == 1
    assert stored(db, user_id) == [(date(2026, 8, 4), date(2026, 8, 7))]


# --- simplefin ------------------------------------------------------------------

def test_simplefin_posted_is_the_clearing_date_and_transacted_the_day_made():
    card = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
    txn = {"id": "T1", "amount": "-20.00", "description": "ACME STORE", "pending": False,
           "transacted_at": int(datetime(2026, 8, 4, 12).timestamp()),
           "posted": int(datetime(2026, 8, 7, 12).timestamp())}
    row = sync.to_rows(card, {"id": "A1", "transactions": [txn]})[0]
    assert (row["tx_date"], row["clearing_date"]) == (date(2026, 8, 4), date(2026, 8, 7))


def test_simplefin_without_transacted_uses_posted_for_both():
    card = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
    txn = {"id": "T1", "amount": "-20.00", "description": "ACME STORE", "pending": False,
           "posted": int(datetime(2026, 8, 7, 12).timestamp())}
    row = sync.to_rows(card, {"id": "A1", "transactions": [txn]})[0]
    assert row["tx_date"] == row["clearing_date"] == date(2026, 8, 7)


# --- statements and cash flow ---------------------------------------------------

def test_a_statement_files_a_charge_by_the_day_it_cleared(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITH_CLEARING,
                raw("08/01/2026", "08/01/2026", "1.00", "ACME WIDGETS"), raw())
    charges = statement_charges(db, user_id, card_id)
    assert charges[date(2026, 8, 5)] == 1.00
    assert charges[date(2026, 9, 5)] == 20.00


def test_a_statement_still_lists_the_day_it_was_made(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITH_CLEARING, raw())
    card = db.load_account_by_id(user_id, card_id)
    rows = db._card_rows(user_id, card)
    assert [(r["tx_date"], r["cleared_on"]) for r in rows] == [(date(2026, 8, 4), date(2026, 8, 7))]
    assert db._statement_item(rows[0])["date"] == date(2026, 8, 4)


def test_a_row_without_a_clearing_date_is_filed_by_the_day_it_was_made(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITHOUT_CLEARING, raw())
    assert statement_charges(db, user_id, card_id)[date(2026, 8, 5)] == 20.00


def test_cash_flow_goes_by_the_clearing_date_and_transactions_by_the_day_made(db, user_id, card_id):
    import_rows(db, user_id, card_id, WITH_CLEARING, raw())
    card = db.load_account_by_id(user_id, card_id)

    cash_flow = [r for r in db.collect_account_transactions(user_id, card, date(2026, 8, 1), date(2026, 8, 31),
                                                            today=date(2026, 9, 20)) if r["type"] == "actual"]
    transactions = db.load_actual_transactions(user_id, card, date(2026, 8, 1), date(2026, 8, 31))

    assert [r["date"] for r in cash_flow] == [date(2026, 8, 7)]
    assert [r["date"] for r in transactions] == [date(2026, 8, 4)]
    assert db.account_cutover(user_id, card) == date(2026, 8, 7)
    assert db.account_balance_before(user_id, card, date(2026, 8, 7)) == 0
    assert db.account_balance_before(user_id, card, date(2026, 8, 8)) == -20.00


# --- upgrading ------------------------------------------------------------------

def test_the_step_adds_both_columns_and_dates_simplefin_rows_by_their_posted_day():
    """On a table in the shape before this step, with its unique index."""
    conn = duckdb.connect()
    conn.execute("CREATE TABLE imported_transactions (id BIGINT PRIMARY KEY, user_id BIGINT, tx_date DATE, "
                 "fingerprint TEXT, import_method TEXT NOT NULL DEFAULT 'csv')")
    conn.execute("CREATE UNIQUE INDEX idx_fp ON imported_transactions(user_id, fingerprint)")
    conn.execute("CREATE TABLE import_templates (id BIGINT PRIMARY KEY, user_id BIGINT, date_field TEXT)")
    conn.execute("CREATE INDEX idx_tpl ON import_templates(user_id)")
    conn.execute("INSERT INTO imported_transactions VALUES (1, 1, '2026-08-07', 'a', 'simplefin'), "
                 "(2, 1, '2026-08-04', 'b', 'csv')")

    migrations._clearing_dates(conn)

    assert conn.execute("SELECT id, clearing_date FROM imported_transactions ORDER BY id").fetchall() == [
        (1, date(2026, 8, 7)), (2, None)]
    assert "clearing_date_field" in [r[1] for r in conn.execute("PRAGMA table_info('import_templates')").fetchall()]
