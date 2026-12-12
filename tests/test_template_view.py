"""Viewing a saved template: its name on the accounts page opens a page that
shows how it reads a file, which columns, the date format, how amounts are
shown, and which accounts use it.

All data here is synthetic.
"""

import pytest
from fastapi.testclient import TestClient

import app as app_module
import import_templates as it
from services import SESSION_COOKIE

SIGNED = {"name": "Acme export", "date_field": "Posting Date", "description_field": "Details",
          "amount_layout": "signed", "amount_field": "Amount", "amount_sign": "inverted",
          "date_format": "%m/%d/%Y", "clearing_date_field": "Cleared On"}
SPLIT = {"name": "Example Bank export", "date_field": "Date", "description_field": "Memo",
         "amount_layout": "split", "amount_in_field": "Credit", "amount_out_field": "Debit"}


@pytest.fixture
def client(db, user_id):
    db.set_user_password(user_id, "synthetic-password-for-tests")
    with TestClient(app_module.app) as test_client:
        test_client.cookies.set(SESSION_COOKIE, db.create_session(user_id))
        yield test_client


def test_the_accounts_page_links_each_template_to_its_page(client, user_id):
    template_id = it.save_template(user_id, it.build_template(SIGNED))

    page = client.get("/accounts").text

    assert f'href="/templates/{template_id}"' in page


def test_the_template_page_shows_its_settings(client, user_id, accounts):
    template_id = it.save_template(user_id, it.build_template(SIGNED))
    it.set_default_template(user_id, accounts["Example Card"], template_id)

    page = client.get(f"/templates/{template_id}").text.lower()

    assert "acme export" in page
    for column in ("posting date", "details", "amount", "cleared on"):
        assert column in page
    assert "11/13/2026" in page, "the date format is shown by example"
    assert "one column" in page
    assert "flip signs" in page
    assert "example card" in page, "the accounts using it are listed"


def test_a_split_template_shows_its_in_and_out_columns(client, user_id):
    template_id = it.save_template(user_id, it.build_template(SPLIT))

    page = client.get(f"/templates/{template_id}").text.lower()

    assert "in and out columns" in page
    assert "credit" in page and "debit" in page
    assert "flip signs" not in page


def test_another_user_s_template_is_not_shown(client, db, user_id):
    with db.get_connection() as conn:
        other = conn.execute("INSERT INTO users (slug, display_name, email) VALUES "
                             "('other', 'Other', 'other@example.com') RETURNING id").fetchone()[0]
    theirs = it.save_template(other, it.build_template(SIGNED))

    response = client.get(f"/templates/{theirs}", follow_redirects=False)

    assert response.status_code == 303
    assert "err=1" in response.headers["location"]
