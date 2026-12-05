"""SimpleFIN Bridge protocol client. Standalone: no database, stdlib only."""

import base64
import binascii
import http.client
import json
import re
import ssl
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit, urlunsplit, unquote

TIMEOUT_SECONDS = 30
ALLOWED_HOST_SUFFIX = "simplefin.org"
# cloudflare in front of simplefin answers python's default user agent with a 403
USER_AGENT = "metis"

_MESSAGES = {
    "bad_token": "that doesn't look like a simplefin setup token",
    "claim_used": "this token was already used. disable it in simplefin bridge and create a new one.",
    "revoked": "simplefin refused access. connect again with a new setup token.",
    "payment": "simplefin says your subscription needs attention",
    "network": "couldn't reach simplefin. it will try again later.",
    "bad_response": "simplefin sent something unexpected",
    "limit": "simplefin's daily limit is reached. try again later.",
}

_USERINFO = re.compile(r"https?://[^\s/@]*@")


class SimplefinError(Exception):
    def __init__(self, kind: str):
        super().__init__(_MESSAGES[kind])
        self.kind = kind


def scrub(text: str, access_url: str | None = None) -> str:
    text = str(text)
    if access_url:
        parts = urlsplit(access_url)
        text = text.replace(access_url, "")
        for secret in (parts.password, parts.username):
            if secret:
                text = text.replace(secret, "").replace(quote(secret, safe=""), "")
    text = _USERINFO.sub("https://", text)
    return text[:200]


def _checked(url: str):
    """Split url; return (parts, host:port) only for https on simplefin.org or a subdomain, else None."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not (host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)):
        return None
    return parts, host + (f":{port}" if port else "")


def decode_setup_token(token: str) -> str:
    raw = re.sub(r"\s+", "", token or "")
    raw += "=" * (-len(raw) % 4)
    try:
        url = base64.b64decode(raw, validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        raise SimplefinError("bad_token") from None
    if _checked(url) is None:
        raise SimplefinError("bad_token")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would resend the Authorization header."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(method: str, url: str, headers: dict, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method=method, headers=headers, data=b"" if method == "POST" else None)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()), _NoRedirect()
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def _send(method: str, url: str, headers: dict) -> tuple[int, bytes]:
    try:
        return _request(method, url, {**headers, "User-Agent": USER_AGENT}, TIMEOUT_SECONDS)
    except (OSError, ValueError, http.client.HTTPException):  # URLError, timeouts, TLS, dropped connections
        raise SimplefinError("network") from None


def claim(token: str) -> str:
    checked = _checked(decode_setup_token(token))
    if checked is None:
        raise SimplefinError("bad_token")
    parts, host = checked
    url = urlunsplit(("https", host, parts.path, parts.query, ""))
    status, body = _send("POST", url, {"Content-Length": "0"})
    if status == 403:
        raise SimplefinError("claim_used")
    if status != 200:
        raise SimplefinError("bad_response")
    access = body.decode("utf-8", "replace").strip()
    checked = _checked(access)
    if checked is None or not checked[0].username:
        raise SimplefinError("bad_response")
    return access


def fetch_accounts(
    access_url: str,
    start: datetime | None,
    end: datetime | None,
    account_ids: Sequence[str] = (),
    balances_only: bool = False,
) -> dict:
    checked = _checked(access_url)
    if checked is None:
        raise SimplefinError("bad_response")
    parts, host = checked
    query = [("version", "2")]
    if start is not None:
        query.append(("start-date", str(int(start.timestamp()))))
    if end is not None:
        query.append(("end-date", str(int(end.timestamp()))))
    query += [("account", a) for a in account_ids]
    if balances_only:
        query.append(("balances-only", "1"))
    url = urlunsplit(("https", host, parts.path.rstrip("/") + "/accounts", urlencode(query), ""))
    creds = f"{unquote(parts.username or '')}:{unquote(parts.password or '')}"
    headers = {"Authorization": "Basic " + base64.b64encode(creds.encode()).decode()}
    status, body = _send("GET", url, headers)
    if status == 402:
        raise SimplefinError("payment")
    if status == 403:
        raise SimplefinError("revoked")
    if status != 200:
        raise SimplefinError("bad_response")
    try:
        data = json.loads(body)
    except ValueError:
        raise SimplefinError("bad_response") from None
    if not isinstance(data, dict):
        raise SimplefinError("bad_response")
    return data
