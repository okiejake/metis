"""The schema simplefin sync needs: a link on accounts, how each transaction
arrived, and where the connection is kept. Existing data is csv.

All data here is synthetic.
"""

from datetime import date

import duckdb

import migrations
from conftest import add_imported


def cols(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}


def test_a_new_database_has_the_simplefin_shape(db):
    with db.get_connection() as conn:
        assert "simplefin_account_id" in cols(conn, "accounts")
        assert {"import_method", "simplefin_id", "paired_fingerprint"} <= cols(conn, "imported_transactions")
        assert "access_url" in cols(conn, "simplefin_connections")
    names = {row[0] for row in db.fetch_all("SELECT index_name FROM duckdb_indexes()")}
    assert "idx_imported_simplefin" in names


def test_existing_transactions_become_csv(db, user_id, accounts):
    add_imported(db, user_id, accounts["Example Checking"], "Example Checking", date(2026, 1, 2), "ACME COFFEE", -5.0)
    [(method,)] = db.fetch_all("SELECT import_method FROM imported_transactions")
    assert method == "csv"


def old_shape(create_sql, table, *new_columns):
    """The table's create statement as it was before simplefin: the current one
    without the new columns."""
    lines = [line for line in create_sql.splitlines() if line.split()[:1] not in [[c] for c in new_columns]]
    lines[-2] = lines[-2].rstrip(",")  # the last column keeps no comma
    return "\n".join(lines)


def copy_into(table, *new_columns):
    """An INSERT ... SELECT of every column but the new ones."""
    with duckdb.connect(":memory:") as probe:
        probe.execute("CREATE SEQUENCE accounts_id_seq")
        probe.execute("CREATE SEQUENCE imported_transactions_id_seq")
        probe.execute(migrations.ACCOUNTS_TABLE)
        probe.execute(migrations.IMPORTED_TRANSACTIONS_TABLE)
        names = [row[1] for row in probe.execute(f"PRAGMA table_info('{table}')").fetchall()]
    kept = ", ".join(name for name in names if name not in new_columns)
    return f"INSERT INTO {table} ({kept}) SELECT {kept} FROM {{source}}"


def test_an_old_database_gains_the_columns_and_keeps_ids(v040):
    simplefin_steps = {"simplefin_accounts", "simplefin_transactions"}
    before_steps = [step for step in migrations.STEPS if step[0] not in simplefin_steps]
    assert len(before_steps) == len(migrations.STEPS) - 2
    with v040.get_connection() as conn:
        migrations.run(conn, before_steps)
        # The earlier steps build tables from today's constants; put these two back as they were.
        migrations._replace(
            conn, "accounts", "accounts",
            old_shape(migrations.ACCOUNTS_TABLE, "accounts", "simplefin_account_id"),
            copy_into("accounts", "simplefin_account_id"))
        migrations._replace(
            conn, "imported_transactions", "imported_transactions",
            old_shape(migrations.IMPORTED_TRANSACTIONS_TABLE, "imported_transactions",
                      "import_method", "simplefin_id", "paired_fingerprint"),
            copy_into("imported_transactions", "import_method", "simplefin_id", "paired_fingerprint"))
        assert "simplefin_account_id" not in cols(conn, "accounts")
        accounts = conn.execute("SELECT id, name FROM accounts ORDER BY id").fetchall()
        transactions = conn.execute(
            "SELECT id, description, amount, fingerprint FROM imported_transactions ORDER BY id").fetchall()
    assert accounts and transactions

    v040.init_db()

    with v040.get_connection() as conn:
        assert "simplefin_account_id" in cols(conn, "accounts")
        assert {"import_method", "simplefin_id", "paired_fingerprint"} <= cols(conn, "imported_transactions")
        assert {"access_url", "last_outcome"} <= cols(conn, "simplefin_connections")
        assert conn.execute("SELECT id, name FROM accounts ORDER BY id").fetchall() == accounts
        assert conn.execute(
            "SELECT id, description, amount, fingerprint FROM imported_transactions ORDER BY id"
        ).fetchall() == transactions
        assert conn.execute("SELECT DISTINCT import_method FROM imported_transactions").fetchall() == [("csv",)]
        assert conn.execute("SELECT DISTINCT simplefin_account_id FROM accounts").fetchall() == [(None,)]
    assert simplefin_steps <= {row[0] for row in v040.fetch_all("SELECT name FROM applied_migrations")}


def test_a_connection_table_without_the_outcome_gains_it(db, user_id):
    with db.get_connection() as conn:
        conn.execute("DROP TABLE simplefin_connections")
        conn.execute(old_shape(migrations.SIMPLEFIN_CONNECTIONS_TABLE, "simplefin_connections", "last_outcome"))
        conn.execute("INSERT INTO simplefin_connections (user_id, access_url) "
                     "VALUES (?, 'https://u:p@" "bridge.simplefin.org')", [user_id])
        conn.execute("DELETE FROM applied_migrations WHERE name = 'simplefin_outcome'")
        assert "last_outcome" not in cols(conn, "simplefin_connections")

    db.init_db()

    with db.get_connection() as conn:
        assert "last_outcome" in cols(conn, "simplefin_connections")
        assert conn.execute("SELECT user_id, last_outcome FROM simplefin_connections").fetchall() == [(user_id, None)]
