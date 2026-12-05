import base64
import http.client
import urllib.request
from datetime import datetime
from types import SimpleNamespace
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

import pytest

import simplefin
from simplefin import SimplefinError, claim, decode_setup_token, fetch_accounts, scrub

ACCESS = "https://user:pass@" "bridge.simplefin.org/simplefin"


def b64(text):
    return base64.b64encode(text.encode()).decode()


class Fake:
    def __init__(self):
        self.calls = []
        self._reply = (200, b"")
        self._raise = None

    def reply(self, status, body):
        self._reply = (status, body)

    def raise_(self, exc):
        self._raise = exc

    def __call__(self, method, url, headers, timeout):
        self.calls.append(SimpleNamespace(method=method, url=url, headers=headers, timeout=timeout))
        if self._raise:
            raise self._raise
        return self._reply


@pytest.fixture
def fake(monkeypatch):
    f = Fake()
    monkeypatch.setattr(simplefin, "_request", f)
    return f


def test_decode_rejects_non_https_and_garbage():
    with pytest.raises(SimplefinError) as e:
        decode_setup_token(b64("http://bridge.simplefin.org/claim"))
    assert e.value.kind == "bad_token"
    with pytest.raises(SimplefinError):
        decode_setup_token("not base64 at all!!")


def test_decode_tolerates_whitespace_and_missing_padding():
    url = "https://bridge.simplefin.org/claim/abcd"
    token = b64(url).rstrip("=")
    assert decode_setup_token(f"  {token[:10]}\n{token[10:]} ") == url


def test_claim_posts_and_returns_the_access_url(fake):
    fake.reply(200, b"https://user:pass@" b"bridge.simplefin.org/simplefin")
    assert claim(b64("https://bridge.simplefin.org/claim/abc")) == ACCESS
    assert fake.calls[0].method == "POST"
    assert fake.calls[0].headers["Content-Length"] == "0"
    assert fake.calls[0].timeout == simplefin.TIMEOUT_SECONDS


@pytest.mark.parametrize("call", [
    lambda: claim(b64("https://bridge.simplefin.org/claim/abc")),
    lambda: fetch_accounts(ACCESS, None, None),
])
def test_every_request_names_metis_as_its_user_agent(fake, call):
    # cloudflare in front of simplefin refuses python's default user agent with a 403
    fake.reply(200, b"https://user:pass@" b"bridge.simplefin.org/simplefin")
    try:
        call()
    except SimplefinError:
        pass
    assert fake.calls[0].headers["User-Agent"] == simplefin.USER_AGENT
    assert "python" not in simplefin.USER_AGENT.lower()


def test_claim_without_credentials_is_a_bad_response(fake):
    fake.reply(200, b"https://bridge.simplefin.org/simplefin")
    with pytest.raises(SimplefinError) as e:
        claim(b64("https://bridge.simplefin.org/claim/abc"))
    assert e.value.kind == "bad_response"


def test_a_used_token_says_so(fake):
    fake.reply(403, b"")
    with pytest.raises(SimplefinError) as e:
        claim(b64("https://bridge.simplefin.org/claim/abc"))
    assert e.value.kind == "claim_used" and "already used" in str(e.value)


def test_fetch_sends_basic_auth_not_userinfo(fake):
    fake.reply(200, b'{"errlist":[],"connections":[],"accounts":[]}')
    out = fetch_accounts(ACCESS, datetime(2026, 1, 1), datetime(2026, 2, 1), ["A1", "A2"])
    assert out == {"errlist": [], "connections": [], "accounts": []}
    call = fake.calls[0]
    assert "user:pass@" not in call.url and call.headers["Authorization"].startswith("Basic ")
    assert urlparse(call.url).path == "/simplefin/accounts"
    q = parse_qs(urlparse(call.url).query)
    assert q["version"] == ["2"] and q["account"] == ["A1", "A2"] and "pending" not in q
    assert q["start-date"] == [str(int(datetime(2026, 1, 1).timestamp()))]
    assert q["end-date"] == [str(int(datetime(2026, 2, 1).timestamp()))]
    assert "balances-only" not in q


def test_fetch_balances_only(fake):
    fake.reply(200, b"{}")
    fetch_accounts(ACCESS, None, None, balances_only=True)
    q = parse_qs(urlparse(fake.calls[0].url).query)
    assert q["balances-only"] == ["1"] and "start-date" not in q


@pytest.mark.parametrize("status, kind", [(402, "payment"), (403, "revoked")])
def test_fetch_status_kinds(fake, status, kind):
    fake.reply(status, b"")
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == kind


def test_fetch_non_json_is_a_bad_response(fake):
    fake.reply(200, b"<html>")
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "bad_response"


def test_network_errors_never_carry_the_url(fake):
    fake.raise_(URLError("failed for https://user:pass@" "bridge.simplefin.org"))
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "network" and "pass" not in str(e.value) and "bridge.simplefin.org" not in str(e.value)


def test_scrub_removes_url_and_credentials_and_caps():
    assert "pass" not in scrub(f"oops {ACCESS} and https://a:b@x.test", ACCESS)
    assert len(scrub("x" * 500)) == 200


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_a_redirect_is_a_bad_response(fake, status):
    fake.reply(status, b"")
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "bad_response"
    with pytest.raises(SimplefinError) as e:
        claim(b64("https://bridge.simplefin.org/claim/abc"))
    assert e.value.kind == "bad_response"


def test_the_opener_refuses_redirects():
    handler = simplefin._NoRedirect()
    req = urllib.request.Request("https://bridge.simplefin.org/x", headers={"Authorization": "Basic eA=="})
    assert handler.redirect_request(req, None, 302, "Found", {}, "http://other.example.test/") is None


def test_a_server_error_is_a_bad_response(fake):
    fake.reply(500, b"")
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "bad_response"


def test_an_unparseable_token_url_is_a_bad_token():
    with pytest.raises(SimplefinError) as e:
        decode_setup_token(b64("https://[x"))
    assert e.value.kind == "bad_token"


def test_an_unparseable_claim_response_is_a_bad_response(fake):
    fake.reply(200, b"https://[x")
    with pytest.raises(SimplefinError) as e:
        claim(b64("https://bridge.simplefin.org/claim/abc"))
    assert e.value.kind == "bad_response"


def test_dropped_connections_are_network_errors(fake):
    fake.raise_(http.client.RemoteDisconnected("gone"))
    with pytest.raises(SimplefinError) as e:
        fetch_accounts(ACCESS, None, None)
    assert e.value.kind == "network"


@pytest.mark.parametrize("url", [
    "https://claim.example.test/claim/abc",
    "https://192." "168.1.10/claim/abc",
    "https://simplefin.org.evil.test/claim/abc",
    "https://evilsimplefin.org/claim/abc",
    "https://user@" "bridge.simplefin.org@" "evil.test/claim/abc",
])
def test_a_token_pointing_off_simplefin_is_bad_and_makes_no_request(fake, url):
    with pytest.raises(SimplefinError) as e:
        claim(b64(url))
    assert e.value.kind == "bad_token" and fake.calls == []


def test_the_bare_simplefin_domain_is_allowed():
    assert decode_setup_token(b64("https://simplefin.org/claim/abc")) == "https://simplefin.org/claim/abc"


def test_a_claim_response_off_simplefin_is_a_bad_response(fake):
    fake.reply(200, b"https://user:pass@bridge.example.test/simplefin")
    with pytest.raises(SimplefinError) as e:
        claim(b64("https://bridge.simplefin.org/claim/abc"))
    assert e.value.kind == "bad_response"


def test_fetch_refuses_a_stored_access_url_off_simplefin(fake):
    with pytest.raises(SimplefinError) as e:
        fetch_accounts("https://user:pass@bridge.example.test/simplefin", None, None)
    assert e.value.kind == "bad_response" and fake.calls == []
