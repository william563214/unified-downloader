"""Iwara connection and login, against simulated answers only."""

import base64
import io
import json
import sys
import time

import pytest
import requests

from udl.cli import main
from udl.extractors import iwara, iwara_auth
from udl.extractors.iwara_browse import iwara_browser
from udl.network import configure_network, network_settings

CHALLENGE = "<!DOCTYPE html><html><head><title>Just a moment...</title>"
BLOCK = "<!DOCTYPE html><html><head><title>Attention Required! | Cloudflare</title>"
FORBIDDEN = {"message": "errors.forbidden"}


def answer(status, body, **headers):
    resp = requests.Response()
    resp.status_code = status
    html = isinstance(body, str)
    resp._content = (body if html else json.dumps(body)).encode()
    resp._content_consumed = True
    resp.headers.update({"Content-Type": "text/html" if html else "application/json"})
    resp.headers.update({k.replace("_", "-"): v for k, v in headers.items()})
    return resp


def jwt(name, expires_in=3600, **claims):
    claims["exp"] = int(time.time()) + expires_in
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{name}.{body}.SECRETSIGNATURE"


class fake_session:
    """answers by the end of the URL and records what was asked."""

    def __init__(self, **routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, headers=None, **kwargs):
        name = url.split("?")[0].rsplit("/", 1)[-1]
        self.calls.append((name, (headers or {}).get("Authorization")))
        reply = self.routes[name]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def close(self):
        pass


@pytest.fixture
def secrets(monkeypatch):
    """never the user's keychain."""
    store = {}
    monkeypatch.setattr(iwara_auth, "get_secret", store.get)
    monkeypatch.setattr(iwara_auth, "set_secret", store.__setitem__)
    monkeypatch.setattr(iwara_auth, "delete_secret", lambda key: store.pop(key, None) is not None)
    return store


@pytest.fixture
def serve(monkeypatch, secrets):
    def start(**routes):
        session = fake_session(**routes)
        monkeypatch.setattr(iwara, "_make_session", lambda **_: session)
        monkeypatch.setattr(iwara_auth, "_make_session", lambda **_: session)
        return session

    return start


def signed_in(secrets, *, access_expires=3600, user_expires=86400, password=None):
    secrets["iwara.user_token"] = jwt("user", user_expires)
    secrets["iwara.access_token"] = jwt("access", access_expires, user={"username": "me"})
    if password:
        secrets["iwara.email"] = "me@example.com"
        secrets["iwara.password"] = password
    return dict(secrets)


# ── connection ───────────────────────────────────────────────────────────────


def test_api_session_connects_like_a_browser():
    session = iwara._make_session(use_cloudflare_bypass=False)
    assert type(session).__module__.startswith("curl_cffi")
    assert session.impersonate == "chrome"
    # the one matching the handshake is added by curl_cffi
    assert "User-Agent" not in session.headers
    assert session.headers["X-Site"] == "www.iwara.tv"


@pytest.mark.parametrize("error", [ImportError("missing"), OSError("cannot load library")])
def test_without_curl_cffi_requests_is_used(monkeypatch, error):
    class broken:
        def find_spec(self, name, path=None, target=None):
            if name.startswith("curl_cffi"):
                raise error

    for name in [n for n in sys.modules if n.split(".")[0] == "curl_cffi"]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [broken(), *sys.meta_path])
    session = iwara._make_session(use_cloudflare_bypass=False)
    assert isinstance(session, requests.Session)
    assert "Chrome" in session.headers["User-Agent"]
    assert session.headers["X-Site"] == "www.iwara.tv"


@pytest.mark.parametrize(
    ("settings", "proxy"),
    [
        ({}, ""),
        ({"proxy_mode": "system"}, "http://env:1"),
        ({"proxy_mode": "custom", "proxy_url": "socks5://mine:2"}, "socks5://mine:2"),
    ],
)
def test_api_session_follows_the_proxy_setting(monkeypatch, settings, proxy):
    monkeypatch.setenv("https_proxy", "http://env:1")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setattr("udl.network.settings.get_secret", lambda key: None)
    configure_network(network_settings(**settings))
    try:
        session = iwara._make_session(use_cloudflare_bypass=False)
    finally:
        configure_network(network_settings())
    # "" is what stops curl from reading the environment itself
    assert session.proxies == {"all": proxy}


# ── the three kinds of 403 ───────────────────────────────────────────────────

REFUSALS = [
    (answer(403, CHALLENGE, Server="cloudflare"), "cloudflare_challenge"),
    (answer(403, "<title>請稍候</title>", cf_mitigated="challenge"), "cloudflare_challenge"),
    (answer(403, BLOCK, Server="cloudflare"), "cloudflare_blocked"),
    (answer(403, "error code: 1020", Server="cloudflare"), "cloudflare_blocked"),
    (answer(403, {"cloudflare_error": True, "error_code": 1020}), "cloudflare_blocked"),
    (answer(403, {"message": "errors.privateVideo"}, Server="cloudflare"), "iwara_forbidden"),
]


@pytest.mark.parametrize(("reply", "code"), REFUSALS)
def test_403_is_told_apart(serve, reply, code):
    serve(abc=reply)
    with pytest.raises(RuntimeError) as caught:
        iwara.iwara_extractor().resolve("https://www.iwara.tv/video/abc")
    assert caught.value.code == code
    assert str(caught.value).startswith(f"{code}: ")


@pytest.mark.parametrize("status", [403, 502])
def test_a_page_from_something_else_is_neither(serve, status):
    serve(abc=answer(status, "<h1>Access denied</h1>", Server="squid"))
    with pytest.raises(RuntimeError) as caught:
        iwara.iwara_extractor().resolve("https://www.iwara.tv/video/abc")
    assert str(caught.value) == f"Iwara API did not return JSON (HTTP {status})"


def test_cloudflare_does_not_drop_a_video_from_a_playlist(serve):
    good = {"id": "one", "title": "One", "fileUrl": "https://files.iwara.tv/file/f1?expires=1"}
    sources = [{"name": "Source", "src": {"download": "//cdn/one.mp4"}}]
    routes = {
        "list": answer(200, {"title": "L", "results": [{"id": "one"}, {"id": "two"}]}),
        "one": answer(200, good),
        "f1": answer(200, sources),
    }
    url = "https://www.iwara.tv/playlist/list"

    serve(**routes, two=answer(403, {"message": "errors.privateVideo"}))
    assert len(iwara.iwara_extractor().resolve(url).files) == 1  # a private one is left out

    serve(**routes, two=answer(403, CHALLENGE))
    with pytest.raises(iwara.iwara_access_error, match="cloudflare_challenge"):
        iwara.iwara_extractor().resolve(url)


def test_cloudflare_is_not_taken_for_a_changed_signature(serve):
    session = serve(f1=answer(403, BLOCK))
    with pytest.raises(iwara.iwara_access_error, match="cloudflare_blocked"):
        iwara.iwara_extractor()._fetch_file_sources("https://files.iwara.tv/file/f1?expires=1")
    assert len(session.calls) == 1


# ── signing in with a browser's token ────────────────────────────────────────


@pytest.mark.parametrize("wrap", ["{}", ' "{}"\n', "Bearer {}"])
def test_token_login(serve, secrets, wrap):
    signed_in(secrets, password="of another account")
    token, access = jwt("browser"), jwt("fresh")
    session = serve(
        token=answer(200, {"accessToken": access}),
        user=answer(200, {"user": {"id": "u1", "username": "browser_me", "name": "Me"}}),
    )
    account = iwara_auth.login_with_token(wrap.format(token))
    assert (account.logged_in, account.username, account.warning) == (True, "browser_me", None)
    assert session.calls == [("token", f"Bearer {token}"), ("user", f"Bearer {access}")]
    # the saved password would sign in to the other account later
    assert secrets == {"iwara.user_token": token, "iwara.access_token": access}


@pytest.mark.parametrize(
    ("text", "reply", "code"),
    [
        ("me@example.com", None, "iwara_token_invalid"),
        ("", None, "iwara_token_invalid"),
        (jwt("old", -5), None, "iwara_token_expired"),
        (jwt("t"), answer(403, FORBIDDEN), "iwara_token_invalid"),
        (jwt("t"), answer(401, {"message": "errors.invalidToken"}), "iwara_token_invalid"),
        (jwt("t"), answer(500, {}), "iwara_unreachable"),
        (jwt("t"), answer(403, CHALLENGE), "cloudflare_challenge"),
        (jwt("t"), requests.ConnectTimeout("x"), "iwara_unreachable"),
    ],
)
def test_failed_token_login_says_why_and_keeps_the_old_login(serve, secrets, text, reply, code):
    before = signed_in(secrets, password="pw")
    session = serve(token=reply)
    with pytest.raises(iwara.iwara_access_error) as caught:
        iwara_auth.login_with_token(text)
    assert caught.value.code == code
    assert secrets == before
    assert bool(session.calls) == (reply is not None)


def test_token_reaches_the_core_through_stdin_and_is_never_printed(
    serve, secrets, monkeypatch, capfd
):
    token = jwt("browser")
    for reply in (answer(200, {"accessToken": jwt("fresh")}), answer(403, FORBIDDEN),
                  answer(403, BLOCK), requests.ConnectionError(f"Bearer {token}")):
        serve(token=reply, user=answer(500, {"echo": token}))
        monkeypatch.setattr(sys, "stdin", io.StringIO(token + "\n"))
        code = main(["iwara", "login", "--token-stdin", "--json"])
        out, err = capfd.readouterr()
        assert json.loads(out)["ok"] is (code == 0)
        assert "SECRETSIGNATURE" not in out + err


# ── a login that ends, and one that only cannot be checked ───────────────────

REVOKED = [answer(403, FORBIDDEN), answer(401, {"message": "errors.invalidToken"})]
TEMPORARY = [
    requests.ConnectionError("down"),
    requests.ReadTimeout("slow"),
    answer(500, {"message": "errors.internal"}),
    answer(503, "<h1>Service Unavailable</h1>"),
    answer(429, {"message": "too many requests"}),
    answer(403, CHALLENGE),
    answer(403, BLOCK),
    answer(403, "<h1>Forbidden</h1>", Server="squid"),
    answer(401, "<h1>Log in to the hotel network</h1>"),
]


@pytest.mark.parametrize("reply", REVOKED)
@pytest.mark.parametrize("password", [None, "pw"])
def test_a_revoked_login_is_cleared(serve, secrets, reply, password):
    signed_in(secrets, access_expires=-5, password=password)
    session = serve(token=reply, abc=answer(200, {"id": "abc"}))
    ext = iwara.iwara_extractor()
    for _ in range(2):  # the rest of this job does not go on as a guest
        with pytest.raises(iwara_auth.iwara_login_expired) as caught:
            ext._get_video_info("abc")
    assert caught.value.code == "iwara_login_expired"
    assert secrets == {}
    assert [name for name, _ in session.calls] == ["token"]
    assert iwara_auth.whoami().logged_in is False
    assert iwara.iwara_extractor()._get_video_info("abc") == {"id": "abc"}  # as a guest


def test_an_access_token_the_api_rejects_leads_to_the_same(serve, secrets):
    signed_in(secrets)
    serve(token=REVOKED[0], user=answer(401, {}), abc=answer(401, {}))
    with pytest.raises(iwara_auth.iwara_login_expired):
        iwara.iwara_extractor()._get_video_info("abc")
    assert secrets == {}
    signed_in(secrets)
    with pytest.raises(iwara_auth.iwara_login_expired):
        iwara_auth.whoami()
    assert secrets == {}


def test_a_rejected_access_token_is_renewed_once(serve, secrets):
    signed_in(secrets)
    fresh = jwt("fresh")
    session = serve(
        token=answer(200, {"accessToken": fresh}),
        abc=[answer(401, {}), answer(200, {"id": "abc"})],
    )
    assert iwara.iwara_extractor()._get_video_info("abc") == {"id": "abc"}
    assert session.calls[-1] == ("abc", f"Bearer {fresh}")


@pytest.mark.parametrize("reply", TEMPORARY)
def test_a_temporary_failure_does_not_sign_out(serve, secrets, reply):
    before = signed_in(secrets, access_expires=-5, password="pw")
    serve(token=reply, login=reply, user=reply)
    with pytest.raises(iwara.iwara_access_error) as caught:
        iwara.iwara_extractor()._get_video_info("abc")
    assert caught.value.code != "iwara_login_expired"
    account = iwara_auth.whoami()
    assert (account.logged_in, account.email) == (True, "me@example.com")
    assert account.warning
    assert secrets == before


def test_an_account_that_cannot_be_checked_is_named_by_its_token(serve, secrets):
    signed_in(secrets)
    serve(user=answer(403, CHALLENGE))
    account = iwara_auth.whoami()
    assert (account.logged_in, account.username) == (True, "me")
    assert account.warning.startswith("cloudflare_challenge: ")


def test_a_login_that_ran_out_is_renewed_with_the_saved_password(serve, secrets):
    signed_in(secrets, access_expires=-5, user_expires=-5, password="pw")
    user_token, access = jwt("user2"), jwt("access2")
    serve(
        login=answer(200, {"token": user_token}),
        token=answer(200, {"accessToken": access}),
        user=answer(200, {"username": "me"}),
    )
    assert iwara_auth.ensure_access_token() == access
    assert secrets["iwara.password"] == "pw"

    # without a password, or with one that was changed, it is over
    for password in (None, "changed"):
        secrets.clear()
        signed_in(secrets, access_expires=-5, user_expires=-5, password=password)
        serve(login=answer(400, {"message": "errors.invalidLogin"}))
        with pytest.raises(iwara_auth.iwara_login_expired):
            iwara_auth.ensure_access_token()
        assert secrets == {}


def test_a_new_login_from_another_window_survives(serve, secrets):
    signed_in(secrets, access_expires=-5)
    session = serve()

    def revoked_meanwhile(*args, **kwargs):
        secrets["iwara.user_token"] = "newer"
        return REVOKED[0]

    session.request = revoked_meanwhile
    with pytest.raises(iwara_auth.iwara_login_expired):
        iwara_auth.ensure_access_token()
    assert secrets["iwara.user_token"] == "newer"


# ── secrets stay out of output ───────────────────────────────────────────────


def test_errors_and_results_do_not_carry_the_token(serve, secrets):
    signed_in(secrets, access_expires=-5, password="pw")
    for reply in REVOKED + TEMPORARY + [requests.ConnectionError(secrets["iwara.user_token"])]:
        signed_in(secrets, access_expires=-5, password="pw")
        serve(token=reply)
        page = iwara_browser().home()
        assert page.error
        assert "SECRETSIGNATURE" not in json.dumps(page.to_dict())

    signed_in(secrets)
    serve(
        abc=answer(200, {"id": "abc", "fileUrl": "https://files.iwara.tv/file/f1?expires=1"}),
        f1=answer(200, [{"name": "Source", "src": {"view": "//cdn/a.mp4"}}]),
    )
    preview = iwara_browser().preview_stream("abc")
    assert preview["ok"]
    assert "SECRETSIGNATURE" not in json.dumps(preview)
