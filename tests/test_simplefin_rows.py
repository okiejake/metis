"""SimpleFIN transactions become the same rows a CSV import produces.

All data here is synthetic.
"""

from datetime import datetime

import simplefin_sync as sync

CHECKING = {"id": 1, "name": "Example Checking", "account_type": "checking"}
CARD = {"id": 2, "name": "Example Card", "account_type": "credit_card"}
POSTED = int(datetime(2026, 3, 10, 12, 0).timestamp())


def txn(**fields):
    return {"id": "T1", "posted": POSTED, "amount": "-1.00", "description": "ACME", "pending": False, **fields}


def one(fields, card=False, patterns=()):
    account = CARD if card else CHECKING
    rows = sync.to_rows(account, {"id": "A1", "transactions": [txn(**fields)]}, patterns)
    assert len(rows) == 1
    return rows[0]


def test_money_out_on_checking_is_an_expense():
    row = one({"amount": "-12.50", "description": "ACME COFFEE 123"})
    assert (row["amount"], row["flow"]) == (-12.5, "expense")


def test_money_in_on_a_card_is_a_refund_unless_payment():
    assert one({"amount": "40.00", "description": "ACME STORE RETURN"}, card=True)["flow"] == "refund"
    assert one({"amount": "300.00", "description": "PAYMENT THANK YOU"}, card=True)["is_transfer"] is True


def test_checking_payment_to_a_card_is_a_transfer():
    row = one({"amount": "-200.00", "description": "EXAMPLE CARD PMT 99"}, patterns=["EXAMPLE CARD PMT"])
    assert (row["flow"], row["is_transfer"]) == ("transfer", True)


def test_payee_wins_else_derived():
    assert one({"description": "ACME COFFEE 1", "payee": "Acme Coffee"})["merchant"] == "Acme Coffee"
    assert one({"description": "ACME COFFEE 1", "extra": {"payee": "Acme  Bakery"}})["merchant"] == "Acme Bakery"
    assert one({"amount": "100.00", "description": "ACH EXAMPLE PAYROLL TYPE: PAY"})["merchant"] == "EXAMPLE PAYROLL"


def test_row_shape_matches_csv_plus_simplefin_keys():
    row = one({"amount": "5.00", "description": "ACME  PAY"})
    assert row["tx_date"].isoformat() == "2026-03-10"
    assert row["description"] == "ACME PAY"
    assert row["raw_type"] == ""
    assert (row["account"], row["account_id"]) == ("Example Checking", 1)
    assert (row["import_method"], row["simplefin_id"]) == ("simplefin", "T1")


def test_pending_and_unposted_are_skipped():
    pending = txn(id="P", pending=True)
    unposted = txn(id="U", posted=0)
    assert sync.to_rows(CHECKING, {"id": "A1", "transactions": [pending, unposted]}, []) == []


def test_identity_is_stable():
    a = one({"description": "ACME ONE"})
    b = one({"description": "ACME TWO"})
    assert a["fingerprint"] == b["fingerprint"]
    other = sync.to_rows(CHECKING, {"id": "A2", "transactions": [txn()]}, [])[0]
    assert other["fingerprint"] != a["fingerprint"]
