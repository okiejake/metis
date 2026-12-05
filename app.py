from urllib.parse import quote_plus

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from base_path import BasePathMiddleware, configured_base_path
from routes.accounts import router as accounts_router
from routes.categories import router as categories_router
from routes.core import router as core_router
from routes.budget import router as budget_router
from routes.expected import router as expected_router
from routes.transactions import router as transactions_router
from routes.imports import router as imports_router
from routes.overview import router as overview_router
from routes.auth import router as auth_router
from routes.bills import router as bills_router
from routes.one_time import router as one_time_router
from routes.inbox import router as inbox_router
from routes.simplefin import router as simplefin_router
from routes.splits import router as splits_router
from routes.statements import router as statements_router
from routes.window import router as window_router
from services import (
    SESSION_COOKIE,
    any_user_has_password,
    format_currency,
    close_database,
    init_db,
    load_session_user,
    purge_expired_sessions,
)
from web import templates

app = FastAPI(title="Metis Finance Tracker")
app.mount("/static", StaticFiles(directory="static"), name="static")
templates.env.filters["currency"] = format_currency
templates.env.globals["base_path"] = configured_base_path


@app.on_event("startup")
def startup_event() -> None:
    init_db()
    purge_expired_sessions()


@app.on_event("shutdown")
def shutdown_event() -> None:
    close_database()


# Paths reachable without a session. Everything else — all 50-odd routes — is
# gated by the middleware below, so a new route is private by default rather than
# private only if someone remembers to decorate it.
PUBLIC_PATH_PREFIXES = ("/static/",)
PUBLIC_PATHS = {"/login", "/logout", "/setup", "/favicon.ico"}


@app.middleware("http")
async def require_session(request: Request, call_next):
    """Resolve the signed-in user, or send them to sign in.

    Identity comes only from the session cookie. On a database that predates
    auth no password exists yet, so everything routes to /setup until one is
    created — the app is never briefly open while you get around to it."""
    path = request.url.path
    if path.startswith(PUBLIC_PATH_PREFIXES) or path in PUBLIC_PATHS:
        return await call_next(request)

    if not any_user_has_password():
        return RedirectResponse(url="/setup", status_code=303)

    user = load_session_user(request.cookies.get(SESSION_COOKIE, ""))
    if not user:
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(url=f"/login?next={quote_plus(target)}", status_code=303)

    request.state.current_user = user
    request.state.current_user_slug = user["slug"]
    return await call_next(request)


# Added last so it runs first: every other part of the app, including the
# session check above, sees plain paths.
app.add_middleware(BasePathMiddleware)


app.include_router(auth_router)
app.include_router(core_router)
app.include_router(categories_router)
app.include_router(bills_router)
app.include_router(one_time_router)
app.include_router(overview_router)
app.include_router(imports_router)
app.include_router(budget_router)
app.include_router(expected_router)
app.include_router(transactions_router)
app.include_router(accounts_router)
app.include_router(splits_router)
app.include_router(statements_router)
app.include_router(inbox_router)
app.include_router(window_router)
app.include_router(simplefin_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
