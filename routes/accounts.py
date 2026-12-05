from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

import import_templates as it
import simplefin
import simplefin_sync as sync

from services import (
    suggest_payment_pattern,
    account_cycle_status,
    card_balance_summary,
    card_cycle_configured,
    first_checking_actual_date,
    forecast_card_payments,
    latest_checking_actual_date,
    get_connection,
    get_setting_float,
    load_account_by_id,
    load_accounts,
    load_unmapped_import_labels,
    paying_account,
    parse_day,
    parse_form_bool,
    redirect_with_message,
    set_setting_float,
)
from web import CurrentUser, render

router = APIRouter()

VALID_ACCOUNT_TYPES = {"checking", "credit_card"}


def _parse_account_form(account_type: str, statement_day: str, due_day: str, statement_eom: str, due_eom: str):
    if account_type not in VALID_ACCOUNT_TYPES:
        raise ValueError("Account type must be checking or credit card")
    if account_type == "credit_card":
        # 0 is the "last day of month" sentinel.
        parsed_statement = 0 if parse_form_bool(statement_eom) else parse_day(statement_day, fallback=1)
        parsed_due = 0 if parse_form_bool(due_eom) else parse_day(due_day, fallback=1)
        return parsed_statement, parsed_due
    return None, None


def _load_account_usage(user_id: int):
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT account_id, COUNT(*) FROM (
                SELECT account_id FROM bills WHERE user_id = ? AND account_id IS NOT NULL
                UNION ALL
                SELECT account_id FROM one_time_items WHERE user_id = ? AND account_id IS NOT NULL
            ) GROUP BY account_id
            """,
            [user_id, user_id],
        ).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


def _projected_card_payments(user_id: int, horizon_days: int = 150):
    today = date.today()
    cutover = latest_checking_actual_date(user_id)
    rows = forecast_card_payments(user_id, today, today + timedelta(days=horizon_days), cutover)
    upcoming: dict = {}
    for row in rows:
        aid = int(row["account_id"])
        if aid not in upcoming or row["date"] < upcoming[aid]["date"]:
            upcoming[aid] = {"date": row["date"], "amount": abs(float(row["delta"]))}
    return upcoming


@router.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, user: CurrentUser, msg: str = "", err: int = 0):
    accounts = load_accounts(user["id"])
    usage = _load_account_usage(user["id"])
    projected = _projected_card_payments(user["id"])
    today = date.today()
    for account in accounts:
        account["assigned_count"] = usage.get(int(account["id"]), 0)
        if card_cycle_configured(account):
            account["cycle"] = account_cycle_status(account, today)
            account["projected"] = projected.get(int(account["id"]))
            account["balance"] = card_balance_summary(user["id"], account)

    return render(
        request,
        "accounts.html",
        msg,
        err,
        accounts=accounts,
        starting_balance=get_setting_float(user["id"], "starting_balance", 0.0),
        first_actual=first_checking_actual_date(user["id"]),
        today_iso=today.isoformat(),
        templates=it.load_templates(user["id"]),
        simplefin_connection=sync.load_connection(user["id"]),
        unplaced=load_unmapped_import_labels(user["id"]),
    )


@router.post("/accounts/opening-balance")
def update_opening_balance(request: Request, user: CurrentUser, value: str = Form(...)):
    try:
        amount = float(value)
    except ValueError:
        return redirect_with_message("/accounts", "Opening balance must be a number", is_error=True)

    set_setting_float(user["id"], "starting_balance", amount)
    return redirect_with_message("/accounts", "Checking opening balance updated")


def _create_account(user_id: int, name: str, account_type: str, statement_day: str, due_day: str,
                    statement_eom: str, due_eom: str) -> int:
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ValueError("Account name is required")
    parsed_statement, parsed_due = _parse_account_form(account_type, statement_day, due_day, statement_eom, due_eom)
    with get_connection() as conn:
        if conn.execute("SELECT 1 FROM accounts WHERE user_id = ? AND LOWER(name) = LOWER(?)",
                        [user_id, cleaned_name]).fetchone():
            raise ValueError("An account with this name already exists")
        row = conn.execute(
            "INSERT INTO accounts (user_id, name, account_type, statement_day, due_day, payment_pattern) "
            "VALUES (?, ?, ?, ?, ?, '') RETURNING id",
            [user_id, cleaned_name, account_type, parsed_statement, parsed_due],
        ).fetchone()
    return int(row[0])


def _parse_paid_from(user_id: int, account_type: str, value: str) -> Optional[int]:
    """The checking account a card is paid from. Only cards keep one, and it
    must be one of the user's checking accounts. Empty means the default."""
    if account_type != "credit_card" or not value.strip():
        return None
    payer = load_account_by_id(user_id, int(value)) if value.strip().isdigit() else None
    if not payer or payer["account_type"] != "checking":
        raise ValueError("Choose a checking account to pay this card from")
    return int(payer["id"])


def _simplefin_choices(user_id: int, ask_path: str, asked: bool, account_id: Optional[int] = None) -> dict:
    """What the simplefin picker shows: the connection, the accounts to link
    to, and the bridge's message if it could not be asked. Simplefin is asked
    only when the page was opened to choose an account (ask_path), and never
    while the connection needs a new token."""
    connection = sync.load_connection(user_id)
    asked = asked and bool(connection) and connection["state"] != "revoked"
    options, error = [], ""
    if asked:
        try:
            options = sync.available_accounts(user_id, account_id)
        except simplefin.SimplefinError as exc:
            error = simplefin.scrub(str(exc))
    return {"connection": connection, "asked": asked, "ask_path": ask_path, "options": options, "error": error}


def _start_sync_message(user_id: int, message: str) -> str:
    """Start a sync after an account is linked; say when it can run if it must wait."""
    if sync.start_sync(user_id, manual=True) == "wait":
        wait = sync.next_sync_text(user_id)
        if wait:
            return f"{message}. {wait}"
    return message


@router.get("/accounts/new", response_class=HTMLResponse)
def new_account_page(request: Request, user: CurrentUser, msg: str = "", err: int = 0, method: str = "csv",
                     name: str = "", account_type: str = "checking"):
    return render(request, "account_new.html", msg, err, templates=it.load_templates(user["id"]),
                  method=method, name=name, account_type=account_type,
                  simplefin=_simplefin_choices(user["id"], "/accounts/new?method=simplefin", method == "simplefin"))


@router.post("/accounts/new")
def add_account(
    request: Request, user: CurrentUser,
    name: str = Form(""),
    account_type: str = Form("checking"),
    statement_day: str = Form(""),
    due_day: str = Form(""),
    statement_eom: str = Form(""),
    due_eom: str = Form(""),
    method: str = Form("csv"),
    template: str = Form("new"),
    simplefin_account: str = Form(""),
):
    if method not in ("csv", "simplefin"):
        return redirect_with_message("/accounts/new", "plaid is coming soon. choose csv.", is_error=True)
    chosen = None
    try:
        if method == "simplefin":
            if not simplefin_account:
                raise ValueError("choose a simplefin account")
        else:
            chosen = None if template == "new" else it.load_template(user["id"], template)
            if template != "new" and not chosen:
                raise ValueError("Choose a template")
        account_id = _create_account(user["id"], name, account_type, statement_day, due_day, statement_eom, due_eom)
        if method == "simplefin":
            try:
                sync.link(user["id"], account_id, simplefin_account)
            except ValueError:
                with get_connection() as conn:
                    conn.execute("DELETE FROM accounts WHERE id = ? AND user_id = ?", [account_id, user["id"]])
                raise
    except ValueError as exc:
        return redirect_with_message(f"/accounts/new?method={method}", str(exc), is_error=True)
    if method == "simplefin":
        return redirect_with_message("/accounts", _start_sync_message(user["id"], f"{name.strip()} added"))
    if chosen is None:
        return RedirectResponse(f"/templates/new?account_id={account_id}", status_code=303)
    it.set_default_template(user["id"], account_id, int(chosen["id"]))
    return redirect_with_message("/accounts", f"{name.strip()} added")


@router.get("/accounts/{account_id}/edit", response_class=HTMLResponse)
def edit_account_page(request: Request, user: CurrentUser, account_id: int, msg: str = "", err: int = 0,
                      link: str = ""):
    account = load_account_by_id(user["id"], account_id)
    if not account:
        return redirect_with_message("/accounts", "Account not found", is_error=True)
    paying = paying_account(user["id"], account)
    return render(
        request,
        "account_edit.html",
        msg,
        err,
        account=account,
        checking_accounts=[a for a in load_accounts(user["id"]) if a["account_type"] == "checking"],
        paying_id=paying["id"] if paying else None,
        suggested_pattern=suggest_payment_pattern(account["name"]),
        templates=it.load_templates(user["id"]),
        simplefin=_simplefin_choices(user["id"], f"/accounts/{account_id}/edit?link=simplefin", link == "simplefin",
                                     account_id),
    )


@router.post("/accounts/{account_id}/edit")
def edit_account(
    request: Request, user: CurrentUser,
    account_id: int,
    name: str = Form(...),
    account_type: str = Form(...),
    statement_day: str = Form(""),
    due_day: str = Form(""),
    payment_pattern: str = Form(""),
    statement_eom: str = Form(""),
    due_eom: str = Form(""),
    default_template_id: Optional[str] = Form(None),
    paid_from: str = Form(""),
    simplefin_account: Optional[str] = Form(None),
):
    account = load_account_by_id(user["id"], account_id)
    if not account:
        return redirect_with_message("/accounts", "Account not found", is_error=True)

    newly_linked = False
    try:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Account name is required")
        parsed_statement, parsed_due = _parse_account_form(
            account_type, statement_day, due_day, statement_eom, due_eom
        )
        # Only cards fund payments from another account, so only cards carry one.
        cleaned_pattern = payment_pattern.strip().upper() if account_type == "credit_card" else ""
        paid_from_id = _parse_paid_from(user["id"], account_type, paid_from)

        with get_connection() as conn:
            existing = conn.execute(
                "SELECT id FROM accounts WHERE user_id = ? AND LOWER(name) = LOWER(?) AND id <> ? LIMIT 1",
                [user["id"], cleaned_name, account_id],
            ).fetchone()
            if existing:
                raise ValueError("An account with this name already exists")
            conn.execute(
                "UPDATE accounts SET name = ?, account_type = ?, statement_day = ?, due_day = ?, payment_pattern = ?, "
                "paid_from_account_id = ? WHERE id = ? AND user_id = ?",
                [cleaned_name, account_type, parsed_statement, parsed_due, cleaned_pattern, paid_from_id, account_id,
                 user["id"]],
            )
            # Cascade the rename to imported rows anchored to this account so their
            # display label follows the account (rows match by stable account_id).
            conn.execute(
                "UPDATE imported_transactions SET account = ? WHERE user_id = ? AND account_id = ?",
                [cleaned_name, user["id"], account_id],
            )
        if default_template_id is not None:
            it.set_default_template(user["id"], account_id,
                                    int(default_template_id) if default_template_id.strip().isdigit() else None)
        if simplefin_account is not None:
            chosen = None if simplefin_account in ("none", "") else simplefin_account
            sync.link(user["id"], account_id, chosen)
            newly_linked = chosen is not None and chosen != account["simplefin_account_id"]
    except ValueError as exc:
        return redirect_with_message(f"/accounts/{account_id}/edit", str(exc), is_error=True)

    if newly_linked:
        return redirect_with_message("/accounts", _start_sync_message(user["id"], "Account updated"))
    return redirect_with_message("/accounts", "Account updated")


@router.post("/accounts/{account_id}/delete")
def delete_account(request: Request, user: CurrentUser, account_id: int):
    if not load_account_by_id(user["id"], account_id):
        return redirect_with_message("/accounts", "Account not found", is_error=True)

    with get_connection() as conn:
        conn.execute(
            "UPDATE bills SET account_id = NULL WHERE account_id = ? AND user_id = ?",
            [account_id, user["id"]],
        )
        conn.execute(
            "UPDATE one_time_items SET account_id = NULL WHERE account_id = ? AND user_id = ?",
            [account_id, user["id"]],
        )
        conn.execute(
            "DELETE FROM card_statements WHERE account_id = ? AND user_id = ?",
            [account_id, user["id"]],
        )
        conn.execute("DELETE FROM accounts WHERE id = ? AND user_id = ?", [account_id, user["id"]])

    return redirect_with_message("/accounts", "Account deleted")
