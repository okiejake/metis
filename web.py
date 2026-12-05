from datetime import date
from typing import Annotated, Any, Dict, Optional
from urllib.parse import quote_plus

from fastapi import Depends, Request
from fastapi.templating import Jinja2Templates

from inbox import inbox_waiting_count
import simplefin_sync
from date_range import format_range, resolve_rule, rule_to_saved
from services import parse_iso_date
from services import get_current_user, load_range_rule, load_saved_ranges, range_first_year, template_context

templates = Jinja2Templates(directory="templates")

# Injectable current user: resolves from request cookie/query and caches on request.state.
CurrentUser = Annotated[Dict[str, Any], Depends(get_current_user)]


def render(request: Request, template_name: str, message: str = "", err: int = 0, **context: Any):
    """Render a template with the shared base context (current user, users, message/error)."""
    signed_in = getattr(request.state, "current_user", None)
    if signed_in and "inbox_waiting" not in context:
        context["inbox_waiting"] = inbox_waiting_count(int(signed_in["id"]))
    if signed_in:
        context.update(range_context(int(signed_in["id"]), context))
        context["simplefin_header"] = simplefin_header(int(signed_in["id"]))
    return templates.TemplateResponse(request, template_name, template_context(request, message, err, **context))


def simplefin_header(user_id: int) -> Optional[Dict[str, Any]]:
    """The sync icon's status plus its hover text, or None without a connection."""
    if simplefin_sync.load_connection(user_id) is None:
        return None
    status = simplefin_sync.status(user_id)
    text = f"last sync {status['last_success_at'].replace('T', ' ')[:16]}" if status["last_success_at"] else "not synced yet"
    if status["state"] in ("failed", "revoked") and status["last_error"]:
        text += f" · {status['last_error']}"
    if status["next_manual_at"]:
        text += f" · sync again at {status['next_manual_at'][11:16]}"
    return {**status, "title": text}


def render_part(request: Request, template_name: str, message: str = "", err: int = 0, **context: Any):
    """Render one section on its own, for a background action to replace (see
    static/partial.js): no page around it, no header."""
    return templates.TemplateResponse(request, template_name, template_context(request, message, err, **context))


def page_address(request: Request) -> str:
    """This page's address without the single-use message, Undo and prompt in its
    query, for a form's next and Undo's way back."""
    kept = [(key, value) for key, value in request.query_params.multi_items()
            if key not in ("msg", "err", "undo", "rule_tx", "rule_kind")]
    query = "&".join(f"{quote_plus(key)}={quote_plus(value)}" for key, value in kept)
    return request.url.path + (f"?{query}" if query else "")


templates.env.globals["page_address"] = page_address


def range_context(user_id: int, context: Dict[str, Any]) -> Dict[str, Any]:
    """What the header's date range picker needs on every page: the saved rule,
    and the range in effect. A route that shows its own range (a ?start=&end=
    link) passes start and end, and those win."""
    today = date.today()
    rule = load_range_rule(user_id)
    saved_start, saved_end = resolve_rule(rule, today)
    range_start, range_end = saved_start, saved_end
    try:
        range_start = parse_iso_date(context["start"]) if context.get("start") else saved_start
        range_end = parse_iso_date(context["end"]) if context.get("end") else saved_end
    except ValueError:
        range_start, range_end = saved_start, saved_end  # a malformed link date
    range_start, range_end = range_start.isoformat(), range_end.isoformat()
    return {
        "range_rule": rule_to_saved(rule),
        "range_start": range_start,
        "range_end": range_end,
        "range_label": format_range(parse_iso_date(range_start), parse_iso_date(range_end)),
        "range_today": today.isoformat(),
        "range_first_year": range_first_year(user_id, today),
        "range_saved": load_saved_ranges(user_id),
    }
