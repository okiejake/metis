"""One-time data steps.

Each step is a named function that takes a connection. A step runs once per
database, inside a transaction, and is then recorded in applied_migrations, so
a step that fails leaves the database exactly as it was and runs again on the
next start. DuckDB rolls back schema changes along with data.

A step must do all of its work through the connection it is given. Another
connection would not see the transaction's changes.

DuckDB cannot rename a table or a column while an index depends on the table,
and cannot rename a sequence, so a table that changes its name or a column's
name is copied into a new table, which keeps every id, and the old one is
dropped. The new table's sequence starts after the highest id.

The old names (recurring_items, manual_transactions, review_actions,
merchant_decisions) live on here and in legacy_schema.py, for upgrading only.
"""

import calendar
import json
from datetime import date
from typing import Callable, List, Optional, Sequence, Tuple

import duckdb

Step = Tuple[str, Callable[[duckdb.DuckDBPyConnection], None]]


def _ensure_record(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS applied_migrations "
        "(name TEXT PRIMARY KEY, applied_at TIMESTAMP NOT NULL DEFAULT NOW())"
    )


def applied(conn: duckdb.DuckDBPyConnection) -> set:
    _ensure_record(conn)
    return {row[0] for row in conn.execute("SELECT name FROM applied_migrations").fetchall()}


def run(conn: duckdb.DuckDBPyConnection, steps: Sequence[Step]) -> List[str]:
    """Run each step that has not run on this database yet, in order. Returns
    the names of the steps it ran. Stops at the first step that raises."""
    done = applied(conn)
    ran: List[str] = []
    for name, step in steps:
        if name in done:
            continue
        conn.execute("BEGIN TRANSACTION")
        try:
            step(conn)
            conn.execute("INSERT INTO applied_migrations (name) VALUES (?)", [name])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        ran.append(name)
    return ran


def record(conn: duckdb.DuckDBPyConnection, steps: Sequence[Step]) -> None:
    """Mark steps as done without running them: a database created by this
    version is already in the shape they produce."""
    done = applied(conn)
    for name, _step in steps:
        if name not in done:
            conn.execute("INSERT INTO applied_migrations (name) VALUES (?)", [name])


# --- Helpers ------------------------------------------------------------------


def _exists(conn: duckdb.DuckDBPyConnection, table: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = ?", [table]).fetchone())


def _columns(conn: duckdb.DuckDBPyConnection, table: str) -> List[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info('{table}')").fetchall()]


def _replace(conn: duckdb.DuckDBPyConnection, old: str, new: str, create_sql: str,
             insert_sql: str, rows: Optional[List[tuple]] = None) -> None:
    """Copy `old` into a new table `new` made by `create_sql`, keeping ids, then
    drop `old` and its sequence. With `rows`, insert_sql runs once per row;
    otherwise it is an INSERT ... SELECT. When old and new share a name the copy
    goes through a holding table."""
    source = old
    if old == new:
        source = f"{old}_holding"
        conn.execute(f"CREATE TABLE {source} AS SELECT * FROM {old}")
        conn.execute(f"DROP TABLE {old}")
        conn.execute(f"DROP SEQUENCE IF EXISTS {old}_id_seq")
    highest = conn.execute(f"SELECT COALESCE(MAX(id), 0) FROM {source}").fetchone()[0]
    conn.execute(f"CREATE SEQUENCE {new}_id_seq START {int(highest) + 1}")
    conn.execute(create_sql)
    if rows is None:
        conn.execute(insert_sql.format(source=source))
    else:
        for row in rows:
            conn.execute(insert_sql, list(row))
    conn.execute(f"DROP TABLE {source}")
    if source == old:
        conn.execute(f"DROP SEQUENCE IF EXISTS {old}_id_seq")


# --- v0.4.0 to v0.5.0 ---------------------------------------------------------


def _clamped(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def _month_step(year: int, month: int, months: int) -> Tuple[int, int]:
    index = year * 12 + month - 1 + months
    return index // 12, index % 12 + 1


def _v0_4_0_monthly(start: date, step: int, day: int, through: date) -> List[date]:
    found, year, month = [], start.year, start.month
    while date(year, month, 1) <= through:
        candidate = _clamped(year, month, day)
        if start <= candidate <= through:
            found.append(candidate)
        year, month = _month_step(year, month, step)
    return found


def _v0_5_0_monthly(first: date, step: int, through: date) -> List[date]:
    return _v0_4_0_monthly(first, step, first.day, through)


def first_due_date_from_v0_4_0(start: date, frequency: str, interval: Optional[int], day: Optional[int]) -> date:
    """The first due date that makes a v0.4.0 item fall due on exactly the dates
    it did, now that the day comes from the first due date (#69).

    An item whose day matched its start date keeps it. Otherwise the date moves
    to the item's first old due date. When that month is too short to hold the
    day, it moves back, a period at a time, to the nearest month that holds it,
    so the day survives; this can add due dates before the old start, never
    after it. Weekly, bi-weekly and semi-monthly items never used the day."""
    if frequency not in ("monthly", "yearly", "every_x_months"):
        return start
    wanted = int(day) if day else start.day
    step = {"monthly": 1, "yearly": 12}.get(frequency) or int(interval or 1)
    through = date(start.year + 12, start.month, 1)
    old = _v0_4_0_monthly(start, step, wanted, through)
    if not old:
        return start
    first_old = old[0]
    # A day no month on the schedule can hold (the 31st, yearly in February)
    # behaves as the longest day those months have.
    for target in range(wanted, 27, -1):
        year, month = first_old.year, first_old.month
        for _ in range(49):
            if calendar.monthrange(year, month)[1] >= target:
                candidate = date(year, month, target)
                if [when for when in _v0_5_0_monthly(candidate, step, through) if when >= start] == old:
                    return candidate
            year, month = _month_step(year, month, -step)
    return first_old


def _inbox_actions(conn: duckdb.DuckDBPyConnection) -> None:
    """review_actions becomes inbox_actions. A bill added from a suggestion was
    recorded as a 'recurring' action; it is now a 'bill' action."""
    if not _exists(conn, "review_actions"):
        return
    _replace(conn, "review_actions", "inbox_actions", """
        CREATE TABLE inbox_actions (
            id BIGINT PRIMARY KEY DEFAULT nextval('inbox_actions_id_seq'),
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """, "INSERT INTO inbox_actions (id, user_id, kind, payload, created_at) "
         "SELECT id, user_id, kind, payload, created_at FROM {source}")
    for action_id, payload in conn.execute(
            "SELECT id, payload FROM inbox_actions WHERE kind = 'recurring'").fetchall():
        data = json.loads(payload)
        data["bill_id"] = data.pop("item_id", None)
        conn.execute("UPDATE inbox_actions SET kind = 'bill', payload = ? WHERE id = ?", [json.dumps(data), action_id])


BILLS_TABLE = """
    CREATE TABLE bills (
        id BIGINT PRIMARY KEY DEFAULT nextval('bills_id_seq'),
        name TEXT NOT NULL,
        kind TEXT NOT NULL,
        amount DOUBLE NOT NULL,
        first_due_date DATE NOT NULL,
        end_date DATE,
        frequency_type TEXT NOT NULL,
        interval_months INTEGER,
        semimonthly_day1 INTEGER,
        semimonthly_day2 INTEGER,
        category_id BIGINT,
        account_id BIGINT,
        user_id BIGINT NOT NULL,
        active BOOLEAN NOT NULL DEFAULT TRUE,
        balance DOUBLE,
        balance_as_of DATE,
        interest_rate DOUBLE,
        biller_url TEXT,
        charge_frequency TEXT,
        charge_first_date DATE,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    )
"""


def _bills(conn: duckdb.DuckDBPyConnection) -> None:
    """recurring_items becomes bills. start_date becomes first_due_date, moved
    so the schedule is unchanged, and day_of_month goes. The columns bills in
    depth uses arrive now, empty."""
    if not _exists(conn, "recurring_items"):
        return
    rows = []
    for row in conn.execute(
            "SELECT id, name, kind, amount, start_date, end_date, frequency_type, interval_months, "
            "semimonthly_day1, semimonthly_day2, day_of_month, category_id, account_id, user_id, active, created_at "
            "FROM recurring_items ORDER BY id").fetchall():
        (bill_id, name, kind, amount, start, end, frequency, interval, day1, day2, day,
         category_id, account_id, user_id, active, created_at) = row
        first = first_due_date_from_v0_4_0(start, frequency, interval, day)
        rows.append((bill_id, name, kind, amount, first, end, frequency, interval, day1, day2,
                     category_id, account_id, user_id, active, created_at))
    _replace(conn, "recurring_items", "bills", BILLS_TABLE,
             "INSERT INTO bills (id, name, kind, amount, first_due_date, end_date, frequency_type, interval_months, "
             "semimonthly_day1, semimonthly_day2, category_id, account_id, user_id, active, created_at) "
             "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def _bill_overrides(conn: duckdb.DuckDBPyConnection) -> None:
    """amount_overrides.recurring_item_id becomes bill_id."""
    if "recurring_item_id" not in _columns(conn, "amount_overrides"):
        return
    _replace(conn, "amount_overrides", "amount_overrides", """
        CREATE TABLE amount_overrides (
            id BIGINT PRIMARY KEY DEFAULT nextval('amount_overrides_id_seq'),
            bill_id BIGINT NOT NULL,
            effective_date DATE NOT NULL,
            amount DOUBLE NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """, "INSERT INTO amount_overrides (id, bill_id, effective_date, amount, created_at) "
         "SELECT id, recurring_item_id, effective_date, amount, created_at FROM {source}")


def _one_time_items(conn: duckdb.DuckDBPyConnection) -> None:
    """manual_transactions becomes one_time_items; tx_date becomes expected_date."""
    if not _exists(conn, "manual_transactions"):
        return
    _replace(conn, "manual_transactions", "one_time_items", """
        CREATE TABLE one_time_items (
            id BIGINT PRIMARY KEY DEFAULT nextval('one_time_items_id_seq'),
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            amount DOUBLE NOT NULL,
            expected_date DATE NOT NULL,
            category_id BIGINT,
            account_id BIGINT,
            user_id BIGINT NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT NOW()
        )
    """, "INSERT INTO one_time_items (id, name, kind, amount, expected_date, category_id, account_id, user_id, "
         "created_at) SELECT id, name, kind, amount, tx_date, category_id, account_id, user_id, created_at FROM {source}")


def _bill_source_type(conn: duckdb.DuckDBPyConnection) -> None:
    """Links and auto-match rules name a bill 'bill', not 'recurring'."""
    for table in ("expected_reconciliations", "expected_match_rules"):
        conn.execute(f"UPDATE {table} SET source_type = 'bill' WHERE source_type = 'recurring'")


CATEGORIES_TABLE = """
    CREATE TABLE categories (
        id BIGINT PRIMARY KEY DEFAULT nextval('categories_id_seq'),
        name TEXT NOT NULL,
        color TEXT NOT NULL DEFAULT '#64748b',
        user_id BIGINT NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        parent_id BIGINT
    )
"""


def _category_parents(conn: duckdb.DuckDBPyConnection) -> None:
    """A category may sit under one parent (#100); every existing category stays
    top-level. A category's budget is now its expected transactions (#104), so
    the hand-set budget goes, with the recorded actions that set one and the
    inbox's budget dismissals."""
    if "budget_amount" in _columns(conn, "categories"):
        _replace(conn, "categories", "categories", CATEGORIES_TABLE,
                 "INSERT INTO categories (id, name, color, user_id, created_at) "
                 "SELECT id, name, COALESCE(color, '#64748b'), user_id, created_at FROM {source}")
    if _exists(conn, "inbox_actions"):
        conn.execute("DELETE FROM inbox_actions WHERE kind = 'budget'")
    if _exists(conn, "dismissed_suggestions"):
        conn.execute("DELETE FROM dismissed_suggestions WHERE suggestion_key LIKE 'budget:%'")


TRANSFER_RULES_TABLE = """
    CREATE TABLE transfer_rules (
        id BIGINT PRIMARY KEY DEFAULT nextval('transfer_rules_id_seq'),
        user_id BIGINT NOT NULL,
        merchant_key TEXT NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        UNIQUE (user_id, merchant_key)
    )
"""


def _action_payloads(conn: duckdb.DuckDBPyConnection, kind: str):
    return [(action_id, json.loads(payload)) for action_id, payload in conn.execute(
        "SELECT id, payload FROM inbox_actions WHERE kind = ? ORDER BY id", [kind]).fetchall()]


def _merged_rules(conn: duckdb.DuckDBPyConnection) -> None:
    """The inbox's per-merchant category decisions become merchant rules in
    category_rules, each owning the rows it set. Transfer decisions become
    transfer_rules, keeping their ids. Recorded actions follow, so Undo still
    works. Rows still carry the old decision_id column here; transaction_marks
    renames it."""
    columns = _columns(conn, "category_rules")
    for name, kind in (("match_on", "TEXT DEFAULT 'description'"), ("date_from", "DATE"), ("date_to", "DATE")):
        if name not in columns:
            conn.execute(f"ALTER TABLE category_rules ADD COLUMN {name} {kind}")
    conn.execute("UPDATE category_rules SET match_on = 'description' WHERE match_on IS NULL")
    if not _exists(conn, "merchant_decisions"):
        return

    rule_for: dict = {}
    for decision_id, user_id, key, category_id, created_at in conn.execute(
            "SELECT id, user_id, merchant_key, category_id, created_at FROM merchant_decisions "
            "WHERE kind = 'category' ORDER BY id").fetchall():
        rule_id = conn.execute(
            "INSERT INTO category_rules (user_id, category_id, pattern, match_on, created_at) "
            "VALUES (?, ?, ?, 'merchant', ?) RETURNING id", [user_id, category_id, key, created_at]).fetchone()[0]
        rule_for[int(decision_id)] = int(rule_id)
        conn.execute("UPDATE imported_transactions SET category_via = 'rule', decision_id = ? "
                     "WHERE user_id = ? AND decision_id = ?", [rule_id, user_id, decision_id])
    # A row a decision once set and nothing owns now is a hand pick.
    conn.execute("UPDATE imported_transactions SET category_via = NULL WHERE category_via = 'merchant'")

    highest = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM merchant_decisions WHERE kind = 'transfer'").fetchone()[0]
    conn.execute(f"CREATE SEQUENCE transfer_rules_id_seq START {int(highest) + 1}")
    conn.execute(TRANSFER_RULES_TABLE)
    conn.execute("INSERT INTO transfer_rules (id, user_id, merchant_key, created_at) "
                 "SELECT id, user_id, merchant_key, created_at FROM merchant_decisions WHERE kind = 'transfer'")

    for action_id, data in _action_payloads(conn, "decision"):
        if data.get("kind") == "transfer":
            kind, payload = "transfer", {"transfer_rule_id": data.get("decision_id")}
        else:
            kind = "rule"
            payload = {"rule_id": rule_for.get(int(data.get("decision_id") or 0)),
                       "created_category_id": data.get("created_category_id")}
        conn.execute("UPDATE inbox_actions SET kind = ?, payload = ? WHERE id = ?",
                     [kind, json.dumps(payload), action_id])
    for action_id, data in _action_payloads(conn, "charge"):
        decision_id = data.pop("decision_id", None)
        data["category_rule_id"] = rule_for.get(int(decision_id)) if decision_id else None
        data["transfer_rule_id"] = data.pop("transfer_decision_id", None)
        if data.get("category_via") == "merchant":
            data["category_via"] = "rule"
        conn.execute("UPDATE inbox_actions SET payload = ? WHERE id = ?", [json.dumps(data), action_id])

    conn.execute("DROP TABLE merchant_decisions")
    conn.execute("DROP SEQUENCE IF EXISTS merchant_decisions_id_seq")


IMPORTED_TRANSACTIONS_TABLE = """
    CREATE TABLE imported_transactions (
        id BIGINT PRIMARY KEY DEFAULT nextval('imported_transactions_id_seq'),
        user_id BIGINT NOT NULL,
        account TEXT NOT NULL,
        tx_date DATE NOT NULL,
        description TEXT NOT NULL,
        merchant TEXT NOT NULL DEFAULT '',
        amount DOUBLE NOT NULL,
        flow TEXT NOT NULL,
        is_transfer BOOLEAN NOT NULL DEFAULT FALSE,
        raw_type TEXT NOT NULL DEFAULT '',
        category_id BIGINT,
        source_file TEXT NOT NULL DEFAULT '',
        fingerprint TEXT NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        account_id BIGINT,
        category_via TEXT,
        category_rule_id BIGINT,
        transfer_rule_id BIGINT,
        unexpected BOOLEAN NOT NULL DEFAULT FALSE,
        note TEXT,
        import_method TEXT NOT NULL DEFAULT 'csv',
        simplefin_id TEXT,
        paired_fingerprint TEXT,
        clearing_date DATE
    )
"""


def _transaction_marks(conn: duckdb.DuckDBPyConnection) -> None:
    """A transaction can be marked unexpected and carry a note (#105, #106).
    decision_id becomes category_rule_id and transfer_decision_id becomes
    transfer_rule_id."""
    if "decision_id" not in _columns(conn, "imported_transactions"):
        return
    _replace(conn, "imported_transactions", "imported_transactions", IMPORTED_TRANSACTIONS_TABLE,
             "INSERT INTO imported_transactions (id, user_id, account, tx_date, description, merchant, amount, flow, "
             "is_transfer, raw_type, category_id, source_file, fingerprint, created_at, account_id, category_via, "
             "category_rule_id, transfer_rule_id) "
             "SELECT id, user_id, account, tx_date, description, merchant, amount, flow, is_transfer, raw_type, "
             "category_id, source_file, fingerprint, created_at, account_id, category_via, decision_id, "
             "transfer_decision_id FROM {source}")


# --- v0.5.0 to v0.5.1 ---------------------------------------------------------

# paid_from_account_id is the checking account that pays a card's statements.
# Empty means the user's default checking account, the one with the lowest id.
ACCOUNTS_TABLE = """
    CREATE TABLE accounts (
        id BIGINT PRIMARY KEY DEFAULT nextval('accounts_id_seq'),
        user_id BIGINT NOT NULL,
        name TEXT NOT NULL,
        account_type TEXT NOT NULL,
        statement_day INTEGER,
        due_day INTEGER,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        payment_pattern TEXT,
        default_template_id BIGINT,
        paid_from_account_id BIGINT,
        simplefin_account_id TEXT
    )
"""


def _paid_from(conn: duckdb.DuckDBPyConnection) -> None:
    """Cards gain the account that pays them (v0.5.1). A user with exactly one
    checking account has every card pointed at it; otherwise it stays empty.
    The table is copied, because DuckDB can't alter one an index depends on."""
    if "paid_from_account_id" in _columns(conn, "accounts"):
        return
    _replace(conn, "accounts", "accounts", ACCOUNTS_TABLE,
             "INSERT INTO accounts (id, user_id, name, account_type, statement_day, due_day, created_at, "
             "payment_pattern, default_template_id, paid_from_account_id) "
             "SELECT a.id, a.user_id, a.name, a.account_type, a.statement_day, a.due_day, a.created_at, "
             "a.payment_pattern, a.default_template_id, "
             "CASE WHEN a.account_type = 'credit_card' AND (SELECT COUNT(*) FROM {source} c "
             "WHERE c.user_id = a.user_id AND c.account_type = 'checking') = 1 "
             "THEN (SELECT MIN(c.id) FROM {source} c WHERE c.user_id = a.user_id AND c.account_type = 'checking') "
             "END FROM {source} a")


# A split line can carry its own bill (#123). The rest of the transaction, what
# no line takes, keeps the transaction's own category and bill.
TRANSACTION_SPLITS_TABLE = """
    CREATE TABLE transaction_splits (
        id BIGINT PRIMARY KEY DEFAULT nextval('transaction_splits_id_seq'),
        user_id BIGINT NOT NULL,
        imported_transaction_id BIGINT NOT NULL,
        category_id BIGINT NOT NULL,
        amount DOUBLE NOT NULL,
        note TEXT,
        created_at TIMESTAMP NOT NULL DEFAULT NOW(),
        bill_id BIGINT
    )
"""


def _split_bills(conn: duckdb.DuckDBPyConnection) -> None:
    """Split lines gain a bill (v0.5.1). Every existing line starts with none."""
    if "bill_id" in _columns(conn, "transaction_splits"):
        return
    _replace(conn, "transaction_splits", "transaction_splits", TRANSACTION_SPLITS_TABLE,
             "INSERT INTO transaction_splits (id, user_id, imported_transaction_id, category_id, amount, note, "
             "created_at) SELECT id, user_id, imported_transaction_id, category_id, amount, note, created_at "
             "FROM {source}")


# --- simplefin sync -----------------------------------------------------------

# simplefin_account_id links an account to one at the bank, through simplefin;
# empty means not linked.
def _simplefin_accounts(conn: duckdb.DuckDBPyConnection) -> None:
    """Accounts can be linked to a simplefin account. Every existing account
    starts unlinked."""
    if "simplefin_account_id" in _columns(conn, "accounts"):
        return
    _replace(conn, "accounts", "accounts", ACCOUNTS_TABLE,
             "INSERT INTO accounts (id, user_id, name, account_type, statement_day, due_day, created_at, "
             "payment_pattern, default_template_id, paid_from_account_id) "
             "SELECT id, user_id, name, account_type, statement_day, due_day, created_at, "
             "payment_pattern, default_template_id, paid_from_account_id FROM {source}")


def _simplefin_transactions(conn: duckdb.DuckDBPyConnection) -> None:
    """A transaction records how it arrived: import_method is 'csv' or
    'simplefin'. Every existing transaction is csv, with no simplefin pairing."""
    if "import_method" in _columns(conn, "imported_transactions"):
        return
    _replace(conn, "imported_transactions", "imported_transactions", IMPORTED_TRANSACTIONS_TABLE,
             "INSERT INTO imported_transactions (id, user_id, account, tx_date, description, merchant, amount, "
             "flow, is_transfer, raw_type, category_id, source_file, fingerprint, created_at, account_id, "
             "category_via, category_rule_id, transfer_rule_id, unexpected, note) "
             "SELECT id, user_id, account, tx_date, description, merchant, amount, flow, is_transfer, raw_type, "
             "category_id, source_file, fingerprint, created_at, account_id, category_via, category_rule_id, "
             "transfer_rule_id, unexpected, note FROM {source}")


# One simplefin connection per user. access_url holds credentials and is never
# shown or logged. state is 'ok', 'failed' or 'revoked'. last_outcome is the
# last sync's lines (new, matched, simplefin's own messages), one per line.
SIMPLEFIN_CONNECTIONS_TABLE = """
    CREATE TABLE simplefin_connections (
        user_id BIGINT PRIMARY KEY,
        access_url TEXT NOT NULL,
        claimed_at TIMESTAMP NOT NULL DEFAULT NOW(),
        last_attempt_at TIMESTAMP,
        last_success_at TIMESTAMP,
        last_auto_at TIMESTAMP,
        state TEXT NOT NULL DEFAULT 'ok',
        last_error TEXT,
        last_outcome TEXT
    )
"""


def _simplefin_outcome(conn: duckdb.DuckDBPyConnection) -> None:
    """A connection keeps its last sync's outcome. A database without a
    connection table yet gets the column when the table is created."""
    if not _exists(conn, "simplefin_connections") or "last_outcome" in _columns(conn, "simplefin_connections"):
        return
    conn.execute("ALTER TABLE simplefin_connections ADD COLUMN last_outcome TEXT")


def _clearing_dates(conn: duckdb.DuckDBPyConnection) -> None:
    """A transaction keeps the day its account cleared it beside the day it was
    made, and a template can name the column that holds it. A simplefin row was
    dated by the day simplefin says it posted, which is that clearing day."""
    if "clearing_date" not in _columns(conn, "imported_transactions"):
        conn.execute("ALTER TABLE imported_transactions ADD COLUMN clearing_date DATE")
        conn.execute("UPDATE imported_transactions SET clearing_date = tx_date WHERE import_method = 'simplefin'")
    if _exists(conn, "import_templates") and "clearing_date_field" not in _columns(conn, "import_templates"):
        conn.execute("ALTER TABLE import_templates ADD COLUMN clearing_date_field TEXT")


# The steps that bring a v0.4.0 database to this version's shape, in order.
STEPS: List[Step] = [
    ("inbox_actions", _inbox_actions),
    ("bills", _bills),
    ("bill_overrides", _bill_overrides),
    ("one_time_items", _one_time_items),
    ("bill_source_type", _bill_source_type),
    ("category_parents", _category_parents),
    ("merged_rules", _merged_rules),
    ("transaction_marks", _transaction_marks),
    ("paid_from", _paid_from),
    ("split_bills", _split_bills),
    ("simplefin_accounts", _simplefin_accounts),
    ("simplefin_transactions", _simplefin_transactions),
    ("simplefin_outcome", _simplefin_outcome),
    ("clearing_dates", _clearing_dates),
]
