# SimpleFIN Sync Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Accounts can link to SimpleFIN and get new transactions by a background sync started from the shared header, reconciled against CSV imports so nothing is added twice.

**Architecture:** A small protocol client (`simplefin.py`) talks to the Bridge with `urllib`. A sync module (`simplefin_sync.py`) stores the connection, links accounts, turns SimpleFIN transactions into the same row dicts CSV parsing produces, and runs one background sync at a time per user. Rows go through the existing `import_rows` → `upsert_imported_transactions`, which gains cross-method matching (`reconcile.py`). A header icon (`static/sync.js`) starts and shows syncs on every page.

**Tech Stack:** Python 3.12, FastAPI, Jinja2, DuckDB, stdlib `urllib`/`threading`, vanilla JS, pytest, node checks for JS.

**Spec:** `docs/superpowers/specs/2026-12-05-simplefin-sync-design.md`

## Global Constraints

- No real financial data, institution names, tokens or access URLs anywhere in the repo, tests, commits or PR text. Test data is invented ("Example Bank", "Acme Coffee", round amounts). The access URL lives only in the database.
- The access URL (and its credentials) never appears in logs, exception messages stored or shown, flash messages, JSON responses or rendered HTML. Everything user-facing goes through `simplefin.scrub()`.
- No new dependencies. HTTPS only, default TLS verification, a timeout (`TIMEOUT_SECONDS = 30`).
- `GET /accounts` always with `version=2`, never `pending=1`.
- Sync window: overlap **5 days**, never more than **90 days** back.
- Automatic sync at most once every **24 hours**; manual sync refused within **15 minutes** of the last attempt.
- Matching: same signed amount to the cent; dates within **3 days**; normalized merchants equal, or one row's normalized merchant (at least **4** characters) contained in the other's normalized description. Closest date wins; each existing row pairs at most once.
- Lower case UI text. One name per thing: **simplefin**, **sync**. Neumorphism rules (`docs/design/neumorphism.md`). Reuse `parts.choice_card`.
- Schema changes go through `migrations.py`; existing transactions default to `import_method = 'csv'`.
- `tests/test_no_real_data.py`, `tests/test_leak_check.py`, `tests/test_lowercase.py`, `tests/test_one_name.py` keep passing.
- Branch `feat/simplefin-sync`; commits end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.

## Review Focus

1. **A revoked or already-claimed token** — the user sees a plain message (claim 403: "this token was already used. disable it in simplefin bridge and create a new one."; accounts 403: connection shows "needs a new token"), no stack trace, no URL. Test in Task 2 and Task 5.
2. **Two identical charges on one day, one already imported by CSV** — exactly one is paired, the other inserted. Test in Task 4.
3. **SimpleFIN returns `errlist` warnings alongside data** — data still imports, messages are shown escaped and capped at 200 characters. Test in Task 5.
4. **Two tabs open at once** both asking for an automatic sync — one request to SimpleFIN, both see the same status. Test in Task 5.
5. **A linked SimpleFIN account missing from the response** (closed or failing at the bank) — other accounts still sync; the outcome notes the missing one by its Metis name. Test in Task 5.

---

## File Structure

| File | Responsibility |
|------|----------------|
| `simplefin.py` (new) | Protocol only: decode/claim setup token, fetch accounts, error kinds, `scrub`. No database. |
| `reconcile.py` (new) | Pure matching: text normalization, `texts_match`, `pair_rows`. No database. |
| `simplefin_sync.py` (new) | Connection storage, account links, SimpleFIN → row dicts, sync window, `sync_user`, background runner and status. |
| `routes/simplefin.py` (new) | HTTP: connect, disconnect, sync, status, account list for linking. |
| `static/sync.js` (new) | Header sync icon behaviour. |
| `migrations.py` | New columns on `accounts` and `imported_transactions`; `SIMPLEFIN_CONNECTIONS_TABLE`. |
| `services.py` | `_create_schema` creates the new table; `upsert_imported_transactions` gains cross-method pairing. |
| `import_templates.py` | Flow classification extracted from `parse_row` into `classify`, shared with SimpleFIN rows; `import_message` gains the paired count. |
| `routes/accounts.py`, `templates/account_new.html`, `templates/account_edit.html` | simplefin method and linking. |
| `templates/settings.html`, `routes/core.py` | simplefin settings section. |
| `templates/base.html`, `web.py` | Header icon and its context. |
| `deploy/README.md` | One line on backups holding the access URL. |

---

### Task 1: Schema

**Files:**
- Modify: `migrations.py` (ACCOUNTS_TABLE, IMPORTED_TRANSACTIONS_TABLE, new SIMPLEFIN_CONNECTIONS_TABLE, two new steps appended to `STEPS`)
- Modify: `services.py` (`_create_schema` list near line 580–660; an index)
- Test: `tests/test_simplefin_schema.py`

**Interfaces:**
- Produces:
  - `accounts.simplefin_account_id TEXT` (NULL = not linked)
  - `imported_transactions.import_method TEXT NOT NULL DEFAULT 'csv'` (`'csv'` | `'simplefin'`)
  - `imported_transactions.simplefin_id TEXT` — on a simplefin row its own SimpleFIN transaction id; on a csv row the id of the SimpleFIN transaction it was paired with; else NULL
  - `imported_transactions.paired_fingerprint TEXT` — on a simplefin row, the fingerprint of the csv row that paired with it (so re-importing that CSV is "already imported")
  - table `simplefin_connections (user_id BIGINT PRIMARY KEY, access_url TEXT NOT NULL, claimed_at TIMESTAMP NOT NULL DEFAULT NOW(), last_attempt_at TIMESTAMP, last_success_at TIMESTAMP, last_auto_at TIMESTAMP, state TEXT NOT NULL DEFAULT 'ok', last_error TEXT)` — `state` is `'ok'` | `'failed'` | `'revoked'`
  - index `idx_imported_simplefin ON imported_transactions(user_id, account_id, simplefin_id)`
  - migration step names `"simplefin_accounts"`, `"simplefin_transactions"`

- [ ] **Step 1: Write the failing tests**

```python
def test_a_new_database_has_the_simplefin_shape(db):
    with db.get_connection() as conn:
        assert "simplefin_account_id" in cols(conn, "accounts")
        assert {"import_method", "simplefin_id", "paired_fingerprint"} <= cols(conn, "imported_transactions")
        assert "access_url" in cols(conn, "simplefin_connections")

def test_existing_transactions_become_csv(db, user_id, accounts):
    add_imported(db, user_id, accounts["Example Checking"], "Example Checking", date(2026, 1, 2), "ACME COFFEE", -5.0)
    [(method,)] = db.fetch_all("SELECT import_method FROM imported_transactions")
    assert method == "csv"

def test_an_old_database_gains_the_columns_and_keeps_ids(tmp_path, monkeypatch):
    # build a database with the pre-change ACCOUNTS_TABLE / IMPORTED_TRANSACTIONS_TABLE shape,
    # one account and one transaction, run init_db(), and assert the same ids, the new columns,
    # and import_method == 'csv' — follow the pattern already in tests/test_migrations.py.
```

- [ ] **Step 2: Run:** `pytest tests/test_simplefin_schema.py -v` — Expected: FAIL (missing columns).

- [ ] **Step 3: Implement.** Add the columns to the end of `ACCOUNTS_TABLE` and `IMPORTED_TRANSACTIONS_TABLE`; write `_simplefin_accounts` and `_simplefin_transactions` with the `_replace` copy pattern used by `_paid_from` (guard on the column already existing; copy every old column, new ones default). Add `SIMPLEFIN_CONNECTIONS_TABLE` and the index to `_create_schema`. Append both steps to `STEPS`.

- [ ] **Step 4: Run:** `pytest tests/test_simplefin_schema.py tests/test_migrations.py -v` — Expected: PASS.

- [ ] **Step 5: Commit** `feat: simplefin schema`

---

### Task 2: Protocol client

**Files:**
- Create: `simplefin.py`
- Test: `tests/test_simplefin_client.py`

**Interfaces:**
- Produces:
  - `class SimplefinError(Exception)` with `.kind: str` in `{"bad_token", "claim_used", "revoked", "payment", "network", "bad_response"}` and a user-facing lower case `str()` that never contains a URL.
  - `decode_setup_token(token: str) -> str` — base64 (whitespace stripped, padding tolerated) to a claim URL; raises `SimplefinError("bad_token")` unless it decodes to an `https://` URL.
  - `claim(token: str) -> str` — POST, empty body, `Content-Length: 0`; returns the access URL (must be `https://` with userinfo, else `bad_response`). 403 → `claim_used`.
  - `fetch_accounts(access_url: str, start: datetime | None, end: datetime | None, account_ids: Sequence[str] = (), balances_only: bool = False) -> dict` — GET `{access_url}/accounts` with credentials moved from the URL into a Basic `Authorization` header; query `version=2`, `start-date`/`end-date` as epoch ints, `account` repeated, `balances-only=1`. 402 → `payment`; 403 → `revoked`; URLError/timeout → `network`; non-JSON → `bad_response`.
  - `scrub(text: str, access_url: str | None = None) -> str` — removes the access URL, its credentials, and any `https://user:pass@` userinfo pattern; caps at 200 characters.
  - `_request(method: str, url: str, headers: dict, timeout: float) -> tuple[int, bytes]` — the single network seam; tests monkeypatch it.
  - `TIMEOUT_SECONDS = 30`
- Error messages (exact copy):
  - bad_token: `"that doesn't look like a simplefin setup token"`
  - claim_used: `"this token was already used. disable it in simplefin bridge and create a new one."`
  - revoked: `"simplefin refused access. connect again with a new setup token."`
  - payment: `"simplefin says your subscription needs attention"`
  - network: `"couldn't reach simplefin. it will try again later."`
  - bad_response: `"simplefin sent something unexpected"`

- [ ] **Step 1: Write the failing tests** (fake `_request` records calls; all URLs are `https://user:pass@bridge.example.test/...`)

```python
def test_decode_rejects_non_https_and_garbage():
    with pytest.raises(SimplefinError) as e: decode_setup_token(b64("http://x.example.test/claim"))
    assert e.value.kind == "bad_token"
    with pytest.raises(SimplefinError): decode_setup_token("not base64 at all!!")

def test_claim_posts_and_returns_the_access_url(fake):
    fake.reply(200, b"https://user:pass@bridge.example.test/simplefin")
    assert claim(b64("https://bridge.example.test/claim/abc")) == "https://user:pass@bridge.example.test/simplefin"
    assert fake.calls[0].method == "POST"

def test_a_used_token_says_so(fake):
    fake.reply(403, b"")
    with pytest.raises(SimplefinError) as e: claim(b64("https://bridge.example.test/claim/abc"))
    assert e.value.kind == "claim_used" and "already used" in str(e.value)

def test_fetch_sends_basic_auth_not_userinfo(fake):
    fake.reply(200, b'{"errlist":[],"connections":[],"accounts":[]}')
    fetch_accounts(ACCESS, datetime(2026, 1, 1), datetime(2026, 2, 1), ["A1", "A2"])
    call = fake.calls[0]
    assert "user:pass@" not in call.url and call.headers["Authorization"].startswith("Basic ")
    q = parse_qs(urlparse(call.url).query)
    assert q["version"] == ["2"] and q["account"] == ["A1", "A2"] and "pending" not in q
    assert q["start-date"] == [str(int(datetime(2026, 1, 1).timestamp()))]

@pytest.mark.parametrize("status, kind", [(402, "payment"), (403, "revoked")])
def test_fetch_status_kinds(fake, status, kind): ...

def test_network_errors_never_carry_the_url(fake):
    fake.raise_(URLError("failed for https://user:pass@bridge.example.test"))
    with pytest.raises(SimplefinError) as e: fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "network" and "pass" not in str(e.value) and "example.test" not in str(e.value)

def test_scrub_removes_url_and_credentials_and_caps():
    assert "pass" not in scrub(f"oops {ACCESS} and https://a:b@x.test", ACCESS)
    assert len(scrub("x" * 500)) == 200
```

- [ ] **Step 2: Run:** `pytest tests/test_simplefin_client.py -v` — Expected: FAIL (no module).
- [ ] **Step 3: Implement `simplefin.py`** with the interfaces above; `_request` uses `urllib.request.Request` + `urlopen(..., timeout=timeout, context=ssl.create_default_context())`, returning `(status, body)` for HTTP errors too.
- [ ] **Step 4: Run:** `pytest tests/test_simplefin_client.py -v` — Expected: PASS.
- [ ] **Step 5: Commit** `feat: simplefin protocol client`

---

### Task 3: Shared classification and SimpleFIN rows

**Files:**
- Modify: `import_templates.py` (`parse_row`, lines ~242–275)
- Create: functions in `simplefin_sync.py` (row conversion only in this task)
- Test: `tests/test_simplefin_rows.py`

**Interfaces:**
- Produces:
  - `import_templates.classify(description: str, raw_type: str, is_credit: bool, size: float, account: Mapping, transfer_patterns: Sequence[str]) -> tuple[float, str, bool]` — `(signed amount, flow, is_transfer)`, the body lifted from `parse_row` unchanged; `parse_row` calls it.
  - `simplefin_sync.to_rows(account: Mapping, sfin_account: Mapping, transfer_patterns: Sequence[str]) -> list[dict]` — one row per non-pending transaction, keys exactly those `parse_row` returns plus `import_method="simplefin"`, `simplefin_id=<txn id>`, `fingerprint=sha1("simplefin|<sfin account id>|<txn id>")`.
    - amount: `Decimal(txn["amount"])`, positive = money in, rounded to cents → `is_credit = amount > 0`, `size = abs`.
    - `tx_date`: local date of `posted`.
    - description: `_import_squash(txn["description"])`.
    - merchant: `txn.get("payee")` or `(txn.get("extra") or {}).get("payee")`, squashed; else `derive_merchant(description, on_card)`.
    - `raw_type = ""`.
    - skipped: `pending` true, or `posted == 0`.

- [ ] **Step 1: Write the failing tests**

```python
def test_parse_row_is_unchanged(...):  # existing tests/test_import_templates.py must still pass — run it
def test_money_out_on_checking_is_an_expense(): row = one({"amount": "-12.50", "description": "ACME COFFEE 123"}); assert (row["amount"], row["flow"]) == (-12.5, "expense")
def test_money_in_on_a_card_is_a_refund_unless_payment():
    assert one({"amount": "40.00", "description": "ACME STORE RETURN"}, card=True)["flow"] == "refund"
    assert one({"amount": "300.00", "description": "PAYMENT THANK YOU"}, card=True)["is_transfer"] is True
def test_checking_payment_to_a_card_is_a_transfer(): uses transfer_patterns=["EXAMPLE CARD PMT"]
def test_payee_wins_else_derived(): assert one({..., "payee": "Acme Coffee"})["merchant"] == "Acme Coffee"; assert one({"description": "ACH EXAMPLE PAYROLL TYPE: PAY"})["merchant"] == "EXAMPLE PAYROLL"
def test_pending_and_unposted_are_skipped(): assert to_rows(acct, {"id": "A1", "transactions": [pending, unposted]}, []) == []
def test_identity_is_stable(): same txn twice → same fingerprint; different description, same id → same fingerprint
```

- [ ] **Step 2: Run:** `pytest tests/test_simplefin_rows.py tests/test_import_templates.py -v` — Expected: new tests FAIL.
- [ ] **Step 3: Implement** `classify` (extract) and `to_rows`.
- [ ] **Step 4: Run** the same command — Expected: PASS.
- [ ] **Step 5: Commit** `feat: simplefin transactions become metis rows`

---

### Task 4: Cross-method reconciliation

**Files:**
- Create: `reconcile.py`
- Modify: `services.py` `upsert_imported_transactions` (line ~3403), `_account_content_counts` (same-method only); `import_templates.import_message`
- Test: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: Task 1 columns; rows from Task 3 or `parse_rows` (csv rows have no `import_method`; treat missing as `"csv"`).
- Produces:
  - `reconcile.normalize(text: str) -> str` — upper case, digits and punctuation removed, whitespace collapsed.
  - `reconcile.texts_match(a: Mapping, b: Mapping) -> bool` — rule from Global Constraints over keys `merchant`, `description`.
  - `reconcile.pair_rows(incoming: Sequence[Mapping], existing: Sequence[Mapping]) -> dict[int, int]` — index in `incoming` → `id` of an `existing` row; amount equal to the cent, `abs(date diff) <= 3`, `texts_match`; incoming processed in order, closest date first among candidates, ties by lower id; each existing id used once.
  - `upsert_imported_transactions(...)` result gains `"paired": int`.
  - Behaviour in upsert, per row, in this order:
    1. simplefin row whose `simplefin_id` is already on any row of that account (own or paired) → skipped.
    2. csv row whose fingerprint is stored as a `fingerprint` or `paired_fingerprint` → skipped.
    3. same-method content duplicate (today's counted check, now limited to rows of the same `import_method`) → skipped.
    4. paired with an other-method row of the same account (rows dated within the batch's range ±3 days, not already paired: csv rows with `simplefin_id IS NULL`, simplefin rows with `paired_fingerprint IS NULL`) → not inserted; on a simplefin incoming row set the csv row's `simplefin_id`; on a csv incoming row set the simplefin row's `paired_fingerprint`; count `paired`.
    5. otherwise insert, writing `import_method`, `simplefin_id`.
  - `import_message` text: `"<account>: <inserted> new, <paired> matched existing, <skipped> already imported"`, the matched clause only when non-zero, then the existing categorized clause.

- [ ] **Step 1: Write the failing tests** (synthetic; `add_imported` for csv rows, `upsert` with built simplefin rows)

```python
def test_normalize(): assert normalize("Acme Coffee #0042, Springfield") == "ACME COFFEE SPRINGFIELD"
def test_merchant_inside_description_matches(): assert texts_match({"merchant": "ACME COFFEE", "description": "x"}, {"merchant": "SQ", "description": "SQ *ACME COFFEE 42"})
def test_short_merchant_does_not_match_by_containment(): merchant "SQ" (2 chars) vs description containing "SQ" → False
def test_a_simplefin_copy_of_a_csv_row_is_paired_not_added(db, user_id, accounts):
    csv_id = add_imported(... date(2026, 3, 2), "ACME COFFEE 0042", -5.00)
    result = db.upsert_imported_transactions(user_id, [sfin_row(date(2026, 3, 4), "ACME COFFEE", -5.00, "T1")], "simplefin")
    assert (result["inserted"], result["paired"]) == (0, 1)
    assert simplefin_id_of(csv_id) == "T1"
def test_resync_counts_already_imported_not_matched(): same call twice → second gives paired 0, skipped 1
def test_four_days_apart_or_a_cent_off_is_new(): both inserted
def test_two_identical_charges_one_held_by_csv(): csv holds one -5.00 ACME COFFEE on 3/2; simplefin sends T1, T2 same → inserted 1, paired 1
def test_closest_date_wins(): csv rows on 3/1 and 3/3, simplefin on 3/3 → paired with the 3/3 row
def test_csv_reimport_after_pairing_is_already_imported(): csv row arrives matching a simplefin row → paired 1; same file again → skipped 1, paired 0
def test_exact_cross_method_copy_counts_as_matched(): same date/amount/description → paired 1, skipped 0
def test_same_method_duplicates_unchanged(): existing tests/test_import_label_independence.py and tests/test_account_import.py pass
def test_message(): import_message("Example Checking", {"inserted": 12, "paired": 4, "skipped": 30}) == "Example Checking: 12 new, 4 matched existing, 30 already imported"
```

- [ ] **Step 2: Run:** `pytest tests/test_reconcile.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `reconcile.py` and the upsert changes; `import_rows` passes `paired` through untouched.
- [ ] **Step 4: Run:** `pytest tests/test_reconcile.py tests/test_account_import.py tests/test_import_label_independence.py tests/test_card_payment_reimport.py -v` — Expected: PASS.
- [ ] **Step 5: Commit** `feat: pair transactions across import methods`

---

### Task 5: Connection, linking and sync

**Files:**
- Modify: `simplefin_sync.py`
- Test: `tests/test_simplefin_sync.py`

**Interfaces:**
- Consumes: `simplefin.claim/fetch_accounts/scrub/SimplefinError` (Task 2), `to_rows` (Task 3), `import_templates.import_rows` and `import_message` (Task 4).
- Produces:
  - `connect(user_id: int, setup_token: str) -> None` — claim and store (replacing any existing connection; state `'ok'`, `last_error` NULL).
  - `disconnect(user_id: int) -> None` — delete the connection; set every account's `simplefin_account_id` NULL. Transactions untouched.
  - `load_connection(user_id: int) -> dict | None` — every column **except** `access_url`.
  - `available_accounts(user_id: int) -> list[dict]` — one `balances_only=True` fetch; each `{"id", "name", "institution"}` (institution = the matching connection's `name`), excluding ids linked to another Metis account of this user. Cached in memory per user for 10 minutes so the flow's page reloads don't spend requests.
  - `link(user_id: int, account_id: int, simplefin_account_id: str | None) -> None` — ValueError("that simplefin account is already linked") if another account has it.
  - `sync_window(user_id: int, now: datetime) -> datetime` — start per Global Constraints; the latest date per linked account is `MAX(tx_date)` over rows with `simplefin_id IS NOT NULL` (covers paired csv rows); an account with none → `now - 90 days`.
  - `sync_user(user_id: int, now: datetime | None = None) -> SyncOutcome` — fetch all linked accounts in one request, `to_rows` + `import_rows` per account, record `last_attempt_at` always, `last_success_at`/state `'ok'` on success, state `'failed'` + `last_error` on failure, `'revoked'` on `revoked`. Never raises `SimplefinError`.
  - `@dataclass SyncOutcome: ok: bool; added: int; messages: list[str]` — messages are `import_message` lines for accounts with changes, `"<metis account>: not in simplefin's reply"` for missing linked accounts, then each `errlist` `msg` through `scrub`.
  - `start_sync(user_id: int, manual: bool, now: datetime | None = None) -> str` — returns `"started"`, `"running"` (already running; joins), `"fresh"` (auto within 24 h of `last_auto_at`), `"wait"` (manual within 15 min of `last_attempt_at`), `"revoked"`, or `"none"` (no connection). Auto sets `last_auto_at` when it starts. Runs `sync_user` in a daemon `threading.Thread`; a per-user `threading.Lock` held for the run.
  - `status(user_id: int) -> dict` — `{"state": "none"|"running"|"ok"|"failed"|"revoked", "last_success_at": iso|None, "last_error": str|None, "next_manual_at": iso|None, "added": int}` (`added` from the last finished run in this process, else 0).

- [ ] **Step 1: Write the failing tests** (monkeypatch `simplefin._request`; fixed `now`; run threads by calling `sync_user` directly or joining)

```python
def test_connect_stores_the_url_but_never_returns_it(...): connect(...); assert "access_url" not in load_connection(user_id)
def test_a_used_token_stores_nothing(...): 403 on claim → SimplefinError claim_used; load_connection is None
def test_available_accounts_name_the_institution_and_hide_linked(...)
def test_link_refuses_a_second_account(...)
def test_window_overlaps_five_days_and_caps_at_ninety(...): latest simplefin row 2026-03-10, now 2026-03-20 → 2026-03-05; no rows → now-90d; latest 2025-01-01 → now-90d
def test_sync_imports_and_reports(...): two transactions → outcome.added == 2, messages[0] == "Example Checking: 2 new, 0 ..." (match import_message)
def test_errlist_messages_are_shown_scrubbed(...): errlist [{"code":"con.auth","msg":"<b>reauth</b> at https://u:p@x.test"}] → message has no "u:p", data still imported
def test_missing_linked_account_is_named(...)
def test_revoked_marks_the_connection_and_stops_auto(...): 403 → status state "revoked"; start_sync(manual=False) == "revoked"
def test_network_failure_is_recorded_and_retried_next_time(...): state "failed", last_error == network copy
def test_auto_runs_once_a_day(...): start_sync(auto) "started"; again 23 h later "fresh"; 25 h later "started"
def test_manual_waits_fifteen_minutes(...): "wait" at 14 min, "started" at 16 min; status next_manual_at set
def test_two_requests_at_once_make_one_call(...): block the fake on an Event, start twice → second "running", fake saw 1 call
def test_disconnect_keeps_transactions_and_unlinks(...)
```

- [ ] **Step 2: Run:** `pytest tests/test_simplefin_sync.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** per the interfaces.
- [ ] **Step 4: Run:** `pytest tests/test_simplefin_sync.py -v` — Expected: PASS.
- [ ] **Step 5: Commit** `feat: simplefin connection and sync`

---

### Task 6: Routes and the settings section

**Files:**
- Create: `routes/simplefin.py`; register in `app.py` beside the other routers
- Modify: `routes/core.py` (`settings_page` passes `simplefin=load_connection(...)`), `templates/settings.html` (nav link `simplefin`, section `?section=simplefin`)
- Test: `tests/test_simplefin_routes.py`

**Interfaces:**
- Consumes: Task 5 functions.
- Produces:
  - `POST /simplefin/connect` form `setup_token`, `next` (safe redirect, default `/settings?section=simplefin`) → redirect with `"simplefin connected"` or the error's message as an error.
  - `POST /simplefin/disconnect` → redirect `"simplefin disconnected"`.
  - `POST /simplefin/sync` form `auto` (`"1"` = automatic) → JSON `{"result": <start_sync value>, **status}` when `Accept: application/json`; otherwise redirect back to `next` with a message (`"sync started"`, `"sync can run again at HH:MM"`).
  - `GET /simplefin/status` → JSON `status(user_id)`.
  - Settings section shows: state (`connected` / `needs a new token` / `not connected`), last sync `YYYY-MM-DD HH:MM`, last error, setup-token field (`connect` or `replace token`), `disconnect` button.

- [ ] **Step 1: Write the failing tests** (TestClient with the session cookie as in `tests/test_add_account_flow.py`; patch `simplefin._request`)

```python
def test_connect_then_settings_shows_connected_without_the_url(client): post token → page has "connected", no "example.test"
def test_a_bad_token_shows_its_message(client)
def test_status_json_never_contains_the_url(client)
def test_sync_json_reports_wait_inside_fifteen_minutes(client)
def test_sync_without_script_redirects_with_a_message(client)
def test_routes_require_sign_in(): anonymous POST /simplefin/sync → redirect to login (match other routes' behaviour)
```

- [ ] **Step 2–4:** run `pytest tests/test_simplefin_routes.py -v` (FAIL), implement, run again (PASS); then `pytest tests/test_lowercase.py tests/test_one_name.py tests/test_safe_redirect.py -v` (PASS).
- [ ] **Step 5: Commit** `feat: simplefin settings and routes`

---

### Task 7: Add-account flow and account linking

**Files:**
- Modify: `routes/accounts.py` (`new_account_page`, `add_account`, `edit_account_page`, edit post), `templates/account_new.html`, `templates/account_edit.html`, `templates/accounts.html` (a linked account shows `simplefin` and its last sync date)
- Test: `tests/test_simplefin_accounts.py`

**Interfaces:**
- Consumes: `load_connection`, `available_accounts`, `link`, `start_sync`, `connect`.
- Produces:
  - Method card `parts.choice_card('method', 'simplefin', 'simplefin', 'sync from your bank')` beside csv; plaid stays greyed.
  - Choosing simplefin while not connected: step 3 shows a `setup_token` field (posting to `/simplefin/connect` with `next=/accounts/new?method=simplefin`); once connected, step 3 shows one `choice_card('simplefin_account', id, name, institution)` per available account. The csv template step shows only when method is csv (existing script pattern; without script both render and the server reads the one matching `method`).
  - `POST /accounts/new` with `method=simplefin` and `simplefin_account=<id>` → create account, `link`, `start_sync(manual=True)`, redirect `/accounts` with `"<name> added"`. Missing choice → error `"choose a simplefin account"`.
  - Edit page: a `simplefin account` section with the same cards plus `none`; saving calls `link`. If not connected, a link to `/settings?section=simplefin` reading `connect simplefin`.

- [ ] **Step 1: Write the failing tests**

```python
def test_the_flow_offers_simplefin(client): page has value="simplefin" not disabled; plaid still disabled
def test_not_connected_asks_for_a_token(client): /accounts/new?method=simplefin has name="setup_token"
def test_connected_lists_accounts_by_institution(client): fake balances-only reply with "Example Bank"/"Everyday Checking" → both in page
def test_adding_links_and_starts_a_sync(client, monkeypatch): start_sync recorded with manual=True; account's simplefin_account_id set
def test_edit_links_and_unlinks_keeping_transactions(client)
def test_csv_import_still_offered_on_a_linked_account(client): accounts page still has the import button for it
```

- [ ] **Step 2–4:** run `pytest tests/test_simplefin_accounts.py tests/test_add_account_flow.py -v` (new FAIL), implement, run again (PASS).
- [ ] **Step 5: Commit** `feat: link accounts to simplefin`

---

### Task 8: Header sync icon

**Files:**
- Create: `static/sync.js`, `tests/js/sync_check.cjs`
- Modify: `web.py` `render` (adds `simplefin_header` = `status(user_id)` when a connection exists, else None), `templates/base.html` (button in `.header-actions` before the amount toggle; script tag), `static/styles.css` (spin keyframes, honouring `prefers-reduced-motion`)
- Test: `tests/test_simplefin_header.py`

**Interfaces:**
- Consumes: `POST /simplefin/sync`, `GET /simplefin/status` (Task 6).
- Produces:
  - Markup: `<form method="post" action="{{ base_path() }}/simplefin/sync" class="sync-form" data-sync data-status-url=".../simplefin/status"><input type="hidden" name="next" value="{{ page_address(request) }}"><button type="submit" class="icon-button" id="sync-button" aria-label="sync" title="<hover text>"><i data-lucide="refresh-cw" class="menu-icon"></i></button></form>` — rendered only when `simplefin_header` is set.
  - Hover text (server-rendered and kept current by script): `"last sync YYYY-MM-DD HH:MM"`; when failed or revoked, plus `" · <last_error>"`; when waiting, plus `" · sync again at HH:MM"`; never synced: `"not synced yet"`.
  - States via `data-sync-state` on the button: `running` → lucide `refresh-cw` with class `is-spinning`; `ok` after a run → `check` for **2 seconds** then back to `refresh-cw`; `failed`/`revoked` → `x`, persistent until a later status is `ok`.
  - On load: POST with `auto=1` and `Accept: application/json`; while `running`, poll status every **3 seconds**. Click: same POST without `auto`, with `preventDefault` (no script → ordinary post).
  - When a run finishes with `added > 0`: dispatch `document.dispatchEvent(new CustomEvent('metis:synced'))`; `static/partial.js` listens and re-fetches every `[data-section]` on the page via its existing replace path.

- [ ] **Step 1: Write the failing tests**

```python
def test_header_has_no_icon_without_a_connection(client)
def test_header_icon_shows_last_sync_on_every_page(client): connected → /dashboard and /accounts both contain id="sync-button" and "last sync"
def test_failed_header_shows_x_state_and_error(client): state failed → data-sync-state="failed", title contains the network copy
def test_script_parses_and_cycles(): node --check static/sync.js; node tests/js/sync_check.cjs  (fake fetch: running → ok shows check then refresh-cw after 2 s with fake timers; failed stays x; added>0 dispatches metis:synced)
```

- [ ] **Step 2–4:** run `pytest tests/test_simplefin_header.py tests/test_header_drawer.py tests/test_header_layering.py tests/test_neu_style.py -v` (new FAIL), implement, run again (PASS).
- [ ] **Step 5: Commit** `feat: header sync icon`

---

### Task 9: Docs and full check

**Files:**
- Modify: `deploy/README.md` (one line: database backups now hold the simplefin access URL; protect them like the database), `README.md` features list (one line: simplefin sync)
- Test: whole suite

- [ ] **Step 1:** Add the two lines.
- [ ] **Step 2: Run:** `pytest -q` — Expected: all pass, including `test_no_real_data` and `test_leak_check`.
- [ ] **Step 3: Run the app** (`uvicorn app:app`) against a scratch database (`FINANCE_DB_PATH` in the scratchpad), confirm: header icon absent until connected; a bad token shows its message; add-account shows the simplefin card. (No real token is used by the builder; the owner tests with a real one.)
- [ ] **Step 4: Commit** `docs: simplefin sync`
- [ ] **Step 5:** At PR time, with the owner's OK, open a follow-up issue "simplefin balances" (non-goal of this spec).
