from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse

import simplefin
import simplefin_sync as sync
from services import redirect_with_message
from web import CurrentUser

router = APIRouter()

SETTINGS = "/settings?section=simplefin"


@router.post("/simplefin/connect")
def connect(user: CurrentUser, setup_token: str = Form(""), next: str = Form(SETTINGS)):
    try:
        sync.connect(int(user["id"]), setup_token)
    except simplefin.SimplefinError as exc:
        return redirect_with_message(next, simplefin.scrub(str(exc)), is_error=True)
    return redirect_with_message(next, "simplefin connected")


@router.post("/simplefin/disconnect")
def disconnect(user: CurrentUser, next: str = Form(SETTINGS)):
    sync.disconnect(int(user["id"]))
    return redirect_with_message(next, "simplefin disconnected")


@router.post("/simplefin/sync")
def run_sync(request: Request, user: CurrentUser, auto: str = Form(""), next: str = Form(SETTINGS)):
    user_id = int(user["id"])
    result = sync.start_sync(user_id, manual=auto != "1")
    current = sync.status(user_id)
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"result": result, **current})
    if result == "started" or result == "running":
        return redirect_with_message(next, "sync started")
    if result == "wait" and current["next_manual_at"]:
        at = datetime.fromisoformat(current["next_manual_at"]).strftime("%H:%M")
        return redirect_with_message(next, f"sync can run again at {at}", is_error=True)
    if result == "revoked":
        return redirect_with_message(next, "needs a new token", is_error=True)
    if result == "none":
        return redirect_with_message(next, "not connected", is_error=True)
    return redirect_with_message(next, "already up to date")


@router.get("/simplefin/status")
def get_status(user: CurrentUser):
    return JSONResponse(sync.status(int(user["id"])))
