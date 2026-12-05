# SimpleFIN sync

Status: agreed in conversation 2026-12-05; this document awaits the owner's approval.

## Why

The owner wants to stop exporting CSVs by hand and see current data every time
they open Metis. SimpleFIN Bridge (a paid, user-run aggregator) gives an app
read access to the user's bank and card accounts through a token the user
creates for that app.

## Goals

- **simplefin** is a third import method in the add-account flow, beside csv
  (and the greyed plaid card).
- An account linked to simplefin gets new transactions on its own: Metis
  syncs in the background when it is opened, if the last sync is stale, and a
  **sync** button syncs on demand.
- An account can take transactions from both methods. CSV import stays
  available on every account, so older history (beyond what SimpleFIN offers)
  can still be loaded from exports.
- Transactions already imported by the other method are recognised and not
  added twice.

## Non-goals

- Balances from SimpleFIN (logged as a follow-up issue).
- A "mark as duplicate" or merge tool. The owner will look at how matching
  behaves on real data first, then decide.
- Pending transactions.
- A server-side schedule that syncs when nobody has Metis open.
- Fetching more than 90 days of history from SimpleFIN.

## Anti-goals

- **Any credential or real financial data in the repository.** The access URL
  lives only in `finance.duckdb`. It never appears in code, fixtures, logs,
  error messages, flash messages, or rendered HTML. Tests use a fake
  SimpleFIN with invented data ("Example Bank", round amounts).
- Opening Metis being slowed down by a sync, or broken by a SimpleFIN outage.
- Deleting or overwriting a transaction the user already has (its category,
  splits and notes) because a SimpleFIN copy of it arrived.
- Exceeding SimpleFIN's request budget, which can get the token disabled.

## SimpleFIN facts this design rests on

From the SimpleFIN developer guide and protocol 2.0
(<https://beta-bridge.simplefin.org/info/developers>,
<https://www.simplefin.org/protocol.html>):

- The **setup token** the user creates is base64 of a claim URL. An app claims
  it once with `POST` (empty body) and receives the **access URL** in the
  response body, an HTTPS URL with Basic Auth credentials embedded. The token is
  then spent. A `403` on claim means the token was already used or never
  existed; the guide asks apps to tell the user it may be compromised so they
  can disable it.
- `GET {access_url}/accounts?version=2` with `start-date` / `end-date` (Unix
  epoch seconds; end is exclusive), optional `account=` (repeatable),
  `balances-only=1`, `pending=1` (off by default).
- Response: `errlist` (objects with `code`, `msg` meant for users),
  `connections` (each with `conn_id`, `name` = institution), `accounts` (each
  with `id`, `name`, `conn_id`, `currency`, `balance`, `transactions`).
- Transaction: `id` (unique within its account), `posted` (epoch), `amount`
  (decimal **string**, positive = money into the account), `description`,
  optional `transacted_at`, `pending`, `extra`. Protocol 2 has **no payee
  field**; protocol 1 had `payee`.
- Responses: `200`; `402` payment required; `403` access revoked or wrong
  credentials.
- Limits: about **24 requests a day** per access token ("quotas are replenished
  throughout the day"); warnings appear in `errlist`, and persistent excess
  disables the token. A request's date range is at most **90 days**. Data is
  refreshed about **daily**. The guide suggests overlapping windows by about 5
  days, HTTPS only, verified TLS, and always showing `errlist` messages
  (sanitized) to the user.

## Approaches considered

- **A. Sync during the page request.** Simplest, but a slow or down Bridge makes
  Metis slow or broken to open.
- **B. Background sync started when Metis is opened (chosen by the owner).** The
  page renders immediately; a stale connection starts a background job; the page
  shows "syncing…" and refreshes its sections when the job ends. The sync button
  starts the same job.
- **C. Server schedule.** Data already fresh on open, but always running, spends
  requests on unused days, and fails where nobody sees it. More than was asked.

## Decided by the owner

1. simplefin is an import method card in the add-account flow.
2. Accounts are **not** exclusive to one method: CSV imports keep working on a
   simplefin account, with reconciliation between the methods.
3. Reconciliation matches on amount, date, and merchant/payee or description.
   No duplicate-marking tool yet.
4. Background sync on open (approach B), started from every page via the
   shared header, at most once every 24 hours automatically, with a header sync
   icon (spin, brief checkmark, persistent x, hover for last sync, click to sync).
5. Pending transactions are skipped. Balances wait for a follow-up.
6. No financial data or tokens in the repo, only in the database.

## Design

### Connection

- One SimpleFIN connection per Metis user: the access URL, when it was claimed,
  the last sync attempt and its outcome, and the last error shown to the user.
- **Settings** gets a **simplefin** section: status (connected / needs a new
  token / not connected), last sync time and outcome, a setup-token field to
  connect or replace, and **disconnect**. Disconnecting deletes the access URL
  and unlinks accounts; transactions stay.
- The setup token is pasted where it is first needed (add-account flow, or
  Settings). Metis decodes it, claims it, stores the access URL, and discards
  the token. A token that does not decode to an HTTPS URL is refused before any
  request is made.

### Linking an account

- Each Metis account may link to one SimpleFIN account (by SimpleFIN account
  id); a SimpleFIN account links to at most one Metis account per user.
- **Add account, step 2 = simplefin:** if not connected, a setup-token field
  appears in that step. Step 3 then shows a choice card per SimpleFIN account
  not already linked: account name, institution name (from its connection).
  The list comes from one `balances-only=1` request. Submitting creates the
  account, links it, and starts a sync.
- **Edit account** gets a simplefin account picker (same cards, plus "none") so
  an existing CSV account can be linked without losing anything. Unlinking
  keeps the transactions.
- The csv template choice stays independent: a linked account can still have a
  default template, and its **import** button stays.

### Sync

- A sync is one `GET /accounts?version=2` for all of the user's linked
  accounts (`account=` repeated), no `pending=1`.
- **Window:** start = the earliest, across linked accounts, of (latest
  simplefin transaction date on that account − 5 days); an account with no
  simplefin transactions yet asks for the full 90 days. Start is never more
  than 90 days before now. End = now.
- **When (decided by the owner):** every page starts the sync from the shared
  header. At most **one automatic sync every 24 hours** (matching SimpleFIN's
  daily refresh). Clicking the header's sync icon syncs on demand; a manual sync
  is refused within **15 minutes** of the last attempt (builder's call, to stay
  inside the 24-a-day budget), and the icon's hover text says when it can run.
- **Running:** in a background thread inside the app process, one at a time per
  user (a per-user lock; a second request while one runs just joins it).
- **The header sync icon (decided by the owner),** shown only to a user with a
  simplefin connection, in the shared header so every page has it:
  - spins while a sync runs;
  - turns into a checkmark briefly when a sync succeeds, then back to the icon;
  - turns into a persistent **x** when the last sync failed, until a sync
    succeeds;
  - hover shows the last sync's date and time (and, on failure, the error);
  - click starts a manual sync.
  Without script the icon is an ordinary form post.
- **After a sync that added rows** (builder's call): sections on the current
  page that already refresh in the background (`[data-section]`, via
  `static/partial.js`) re-fetch themselves; other pages show the new rows on the
  next load.
- **Outcome message** like the CSV one: `<account>: 12 new, 4 matched existing,
  30 already imported`, per account with changes, plus any `errlist` messages.
- **Errors:** `403` marks the connection "needs a new token" and stops automatic
  syncs until a new token is claimed. `402` says the SimpleFIN subscription
  needs attention. Network failures and timeouts are recorded and retried at
  the next stale check. `errlist` `msg` text is shown escaped and length-capped.
  Any exception text is scrubbed of the access URL and its credentials before
  it is stored, logged, or shown.
- HTTP uses the Python standard library (`urllib`), HTTPS only, default TLS
  verification, a timeout. No new dependency.

### Turning a SimpleFIN transaction into a Metis transaction

- Reuse the CSV path's rules rather than a second copy: the same
  flow/transfer logic as `parse_row` (card payment detection, checking
  transfers to cards via payment patterns, refund vs income), then
  `import_rows` so match rules, transfer rules, category rules and one-time
  settling run exactly as they do for CSV.
- **Amount:** the decimal string, positive = money in, rounded to cents.
- **Date:** the date of `posted`.
- **Description:** `description`, whitespace collapsed like CSV rows.
- **Merchant:** a `payee` if one is present (protocol 1 field, or in `extra`),
  otherwise `derive_merchant(description)`, the same derivation CSV rows without
  a merchant column use, so existing merchant rules keep applying.
- **Identity:** each simplefin transaction is keyed by its SimpleFIN account id
  and transaction id, so re-syncing overlapping windows adds nothing even if the
  bank rewords the description.
- Each transaction records which method brought it in (csv or simplefin), so
  reconciliation knows what "the other method" is.

### Reconciliation between methods

When rows are stored (CSV import or sync), an incoming row is **matched
existing** — skipped, the existing row untouched — when the same account holds
a row from the other method with:

- the same signed amount, to the cent;
- a date within **3 days** (builder's call: posting vs transaction dates differ);
- matching text: after normalising (upper case, digits and punctuation removed,
  whitespace collapsed), the two merchants are equal, or one row's merchant is
  contained in the other's description (merchant at least 4 characters).

Each existing row absorbs at most one incoming row (two identical charges stay
two). When several candidates fit, the closest date wins. Same-method duplicate
handling stays as it is today. Matched rows are counted separately in the
outcome message so the owner can judge matching on real data.

**A match is remembered** (builder's call, from the builder check): when a
simplefin transaction matches a csv row, its SimpleFIN transaction id is stored
on that csv row. So:

- a later sync recognises it by id and counts it "already imported", not
  "matched existing" again, so the matched count reports only new matches;
- a pairing is fixed once and never re-decided when the sync window moves;
- a csv row carrying a SimpleFIN id counts as a simplefin transaction for the
  sync window's start.

When a csv row arrives that matches an existing simplefin row, the pairing is
recorded the same way on the simplefin row's side (the csv row is not stored).
An exact copy across methods (same date, amount and description) counts as
"matched existing" too, not "already imported", so the count covers every
cross-method match.

## Constraints

- Public repo: synthetic tests only; `test_no_real_data` / `test_leak_check`
  keep passing. Fake SimpleFIN responses are invented.
- Backups of `finance.duckdb` now contain the access URL; the deploy README says
  so in one line.
- Lower case UI text; one name per thing: **simplefin**, **sync**.
- Neumorphism design rules; shared parts (`choice_card`, the import pop-up)
  reused, not copied.
- Schema changes go through `migrations.py`, existing rows default to csv.
- Existing CSV imports, fingerprints and review decisions keep working.

## Left to the builder

- Table and column names, and whether the method marker is a new column.
- How the header asks for a background sync and learns it finished (endpoint
  shape, polling interval), and the icon's artwork within the design rules.
- Where an account's link and last-sync time appear on Accounts and its edit page.
- Exact text normalisation, within the rule above.
- Server timezone handling for `posted` (the 3-day window absorbs a day's skew).
