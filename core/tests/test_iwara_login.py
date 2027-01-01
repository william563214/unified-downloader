"""Iwara connection and login, against simulated answers only."""

import base64
import io
import json
import multiprocessing
import socket
import sys
import threading
import time

import pytest
import requests

from udl.cli import main
from udl.extractors import iwara, iwara_auth
from udl.extractors.iwara_browse import iwara_browser
from udl.network import configure_network, network_settings
from udl.network.curl_session import curl_session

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
    assert isinstance(session, curl_session)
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


@pytest.mark.parametrize("status", [401, 403])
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
    newer = {"iwara.user_token": jwt("newer"), "iwara.access_token": jwt("newer-access")}
    while_renewing(serve(token=REVOKED[0]), secrets, newer)
    assert iwara_auth.ensure_access_token() == newer["iwara.access_token"]
    assert secrets == newer


# ── the login changes while it is being renewed ──────────────────────────────


def while_renewing(session, secrets, change):
    """replace the stored login by ``change`` when Iwara has been asked."""
    answer_of = session.request

    def request(method, url, **kwargs):
        reply = answer_of(method, url, **kwargs)
        secrets.clear()
        secrets.update(change)
        return reply

    session.request = request


RENEWALS = [
    {},  # with the user token
    {"user_expires": -5, "password": "pw"},  # with the saved password
]


@pytest.mark.parametrize("how", RENEWALS)
def test_logging_out_meanwhile_is_not_undone(serve, secrets, how):
    routes = {
        "login": answer(200, {"token": jwt("again")}),
        "token": answer(200, {"accessToken": jwt("fresh")}),
    }
    signed_in(secrets, access_expires=-5, **how)
    while_renewing(serve(**routes), secrets, {})
    with pytest.raises(iwara.iwara_access_error) as caught:
        iwara.iwara_extractor()._get_video_info("abc")  # not as a guest either
    assert caught.value.code == "iwara_login_changed"
    assert secrets == {}

    signed_in(secrets, access_expires=-5, **how)
    while_renewing(serve(**routes), secrets, {})
    assert iwara_auth.whoami().logged_in is False
    assert secrets == {}


@pytest.mark.parametrize("how", RENEWALS)
def test_another_account_meanwhile_is_not_overwritten(serve, secrets, how):
    signed_in(secrets, access_expires=-5, **how)
    other = {"iwara.user_token": jwt("other"), "iwara.access_token": jwt("other-access")}
    while_renewing(
        serve(
            login=answer(200, {"token": jwt("again")}),
            token=answer(200, {"accessToken": jwt("fresh")}),
        ),
        secrets,
        other,
    )
    assert iwara_auth.ensure_access_token() == other["iwara.access_token"]
    assert secrets == other


def test_logout_waits_until_a_renewal_has_compared_and_written(serve, secrets, monkeypatch):
    signed_in(secrets, access_expires=-5)
    serve(token=answer(200, {"accessToken": jwt("fresh")}))
    logout = threading.Thread(target=iwara_auth.logout)
    write = iwara_auth.set_secret

    def slow_write(key, value):
        if not logout.ident:
            logout.start()  # after the comparison, before the first write
            logout.join(0.3)
        write(key, value)

    monkeypatch.setattr(iwara_auth, "set_secret", slow_write)
    iwara_auth.ensure_access_token()
    logout.join(5)
    assert secrets == {}


def test_logins_and_logout_take_the_lock_but_not_while_asking_iwara(serve, secrets):
    from udl.secrets import secrets_lock

    session = serve(
        login=answer(200, {"token": jwt("t")}),
        token=answer(200, {"accessToken": jwt("a")}),
        user=answer(200, {"username": "me"}),
    )
    answer_of = session.request

    def request(*args, **kwargs):
        with secrets_lock("iwara-login", timeout=0):  # free while waiting for the network
            return answer_of(*args, **kwargs)

    session.request = request
    actions = [
        lambda: iwara_auth.login("me", "pw"),
        lambda: iwara_auth.login_with_token(jwt("browser")),
        iwara_auth.logout,
    ]
    for action in actions:
        action()

    kept = signed_in(secrets, access_expires=-5)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(iwara_auth, "secrets_lock", lambda name: secrets_lock(name, timeout=0))
        with secrets_lock("iwara-login"):
            for action in [*actions, iwara_auth.ensure_access_token]:
                session.request = answer_of
                with pytest.raises(iwara.iwara_access_error) as caught:
                    action()
                assert caught.value.code == "iwara_busy"
    assert secrets == kept


def _hold_lock(folder, ready):
    from udl import secrets

    secrets._app_data_dir = lambda: folder
    with secrets.secrets_lock("iwara-login"):
        ready.set()
        time.sleep(60)


def test_a_killed_process_does_not_keep_the_lock(private_store):
    from udl.secrets import secrets_lock

    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    holder = context.Process(target=_hold_lock, args=(private_store.parent, ready))
    holder.start()
    try:
        assert ready.wait(20)
        with pytest.raises(TimeoutError), secrets_lock("iwara-login", timeout=0):
            pass
        holder.kill()
        holder.join(5)
        with secrets_lock("iwara-login", timeout=1):
            pass
    finally:
        holder.kill()


# ── no connection, and "come back later" ─────────────────────────────────────


@pytest.fixture(params=["curl_cffi", "requests"])
def real_session(request, monkeypatch, secrets):
    """the real client, against this computer only."""
    if request.param == "requests":
        monkeypatch.setattr(iwara, "_curl_session", lambda: None)
    ext = iwara.iwara_extractor()
    assert isinstance(ext._session, curl_session) == (request.param == "curl_cffi")
    yield ext
    ext._session.close()


@pytest.fixture
def local_server():
    """serves one connection after another with the given function."""
    sockets = []

    def start(handle):
        server = socket.create_server(("127.0.0.1", 0))
        sockets.append(server)

        def run():
            while True:
                try:
                    client, _ = server.accept()
                except OSError:
                    return
                with client:
                    try:
                        client.recv(65536)
                        handle(client)
                    except OSError:
                        pass

        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1]

    yield start
    for server in sockets:
        server.close()


@pytest.mark.parametrize("problem", ["dns", "refused", "proxy", "tls", "timeout"])
def test_a_failed_connection_has_one_code_and_no_client_text(
    real_session, local_server, monkeypatch, problem
):
    monkeypatch.setattr(iwara, "iwara_timeout", (1, 1))
    url = "https://127.0.0.1:1/x"
    if problem == "dns":
        url = "https://no-such-host.invalid/x"
    elif problem == "proxy":
        real_session._session.proxies = {"all": "http://user:hunter2@127.0.0.1:1"}
    elif problem == "tls":
        url = f"https://127.0.0.1:{local_server(lambda c: c.sendall(b'not tls' * 9))}/x"
    elif problem == "timeout":
        url = f"http://127.0.0.1:{local_server(lambda c: time.sleep(3))}/x"
    with pytest.raises(iwara.iwara_access_error) as caught:
        real_session._get_json(url)
    text = str(caught.value)
    assert caught.value.code == "iwara_unreachable"
    assert text.startswith("iwara_unreachable: could not reach Iwara (")
    assert "curl" not in text.lower() and "hunter2" not in text


def test_a_slow_answer_is_waited_for_and_a_stalled_one_is_not(local_server, monkeypatch, secrets):
    monkeypatch.setattr(iwara, "iwara_stall_seconds", 1)
    monkeypatch.setattr(iwara, "iwara_timeout", (1, 20))
    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 8\r\n\r\n"

    def slowly(client):
        client.sendall(head)
        for byte in b'{"a": 1}':
            client.sendall(bytes([byte]))
            time.sleep(0.3)

    ext = iwara.iwara_extractor()
    assert ext._get_json(f"http://127.0.0.1:{local_server(slowly)}/x") == {"a": 1}
    start = time.monotonic()
    with pytest.raises(iwara.iwara_unavailable_error):
        ext._get_json(f"http://127.0.0.1:{local_server(lambda c: time.sleep(12))}/x")
    assert time.monotonic() - start < 8


UNAVAILABLE = [
    (requests.ConnectionError("down"), "iwara_unreachable"),
    (requests.ReadTimeout("slow"), "iwara_unreachable"),
    (answer(503, CHALLENGE, cf_mitigated="challenge"), "cloudflare_challenge"),
    (answer(429, "error code: 1015", Server="cloudflare"), "iwara_rate_limited"),
]
GONE = [
    answer(404, {"message": "errors.notFound"}),
    answer(403, {"message": "errors.privateVideo"}),
    answer(200, {"id": "two", "private": True}),
]


def listing(**routes):
    return {
        "list": answer(200, {"title": "L", "results": [{"id": "one"}, {"id": "two"}]}),
        "someone": answer(200, {"user": {"id": "u1"}}),
        "videos": answer(200, {"results": [{"id": "one"}, {"id": "two"}]}),
        "one": answer(200, {"id": "one", "fileUrl": "https://files.iwara.tv/file/f1?expires=1"}),
        "two": answer(200, {"id": "two", "fileUrl": "https://files.iwara.tv/file/f2?expires=1"}),
        "f1": answer(200, [{"name": "Source", "src": {"download": "//cdn/1.mp4"}}]),
        "f2": answer(200, [{"name": "Source", "src": {"download": "//cdn/2.mp4"}}]),
        **routes,
    }


@pytest.mark.parametrize("page", ["playlist/list", "profile/someone"])
@pytest.mark.parametrize("step", ["two", "f2"])
@pytest.mark.parametrize(("reply", "code"), UNAVAILABLE)
def test_a_list_fails_rather_than_drop_a_video(serve, page, step, reply, code):
    serve(**listing(**{step: reply}))
    with pytest.raises(iwara.iwara_access_error) as caught:
        iwara.iwara_extractor().resolve(f"https://www.iwara.tv/{page}")
    assert caught.value.code == code


@pytest.mark.parametrize("reply", GONE)
def test_a_list_leaves_out_what_is_gone_or_private(serve, reply):
    down = requests.ConnectionError("down")
    # also when the second host, asked after a refusal, cannot be reached
    for answers in (reply, [reply, down]):
        serve(**listing(two=answers))
        result = iwara.iwara_extractor().resolve("https://www.iwara.tv/playlist/list")
        assert [f.meta["video_id"] for f in result.files] == ["one"]


BROKEN = answer(500, {"message": "errors.internal"})


@pytest.fixture
def pauses(monkeypatch):
    taken = []
    monkeypatch.setattr(iwara.time, "sleep", taken.append)
    return taken


def videos(states):
    """a playlist of v0, v1, …: "+" works, "-" is gone, "a" / "f" answers 5xx."""
    stubs = [{"id": f"v{n}", "title": f"Video {n}"} for n in range(len(states))]
    routes = {"list": answer(200, {"title": "L", "results": stubs})}
    for n, state in enumerate(states):
        info = {"id": f"v{n}", "fileUrl": f"https://files.iwara.tv/file/s{n}?expires=1"}
        sources = [{"name": "Source", "src": {"download": f"//cdn/{n}.mp4"}}]
        routes[f"v{n}"] = {"a": BROKEN, "-": GONE[0]}.get(state, answer(200, info))
        routes[f"s{n}"] = BROKEN if state == "f" else answer(200, sources)
    return routes


def resolve_list(page="playlist/list"):
    result = iwara.iwara_extractor().resolve(f"https://www.iwara.tv/{page}")
    return [f.meta["video_id"] for f in result.files], result.metadata.extra["skipped"]


@pytest.mark.parametrize("page", ["playlist/list", "profile/someone"])
@pytest.mark.parametrize("step", ["two", "f2"])
def test_one_broken_video_is_left_out_and_named(serve, pauses, page, step):
    session = serve(**listing(**{step: BROKEN}))
    assert resolve_list(page) == (["one"], [{"id": "two", "title": "two", "reason": "HTTP 500"}])
    asked = [name for name, _ in session.calls]
    assert asked.count(step) == 2 * 3  # two hosts or signatures, tried three times
    assert asked.count("one") == 2  # once more, to see that Iwara still works
    assert pauses == [2.0, 2.0]


@pytest.mark.parametrize(
    ("states", "left_out"),
    [("a++", [0]), ("+a+f+", [1, 3]), ("++f", [2]), ("+a+a+a+", [1, 3, 5]), ("+-a+", [2])],
)
def test_separate_broken_videos_are_left_out(serve, pauses, states, left_out):
    serve(**videos(states))
    kept, skipped = resolve_list()
    assert kept == [f"v{n}" for n, state in enumerate(states) if state == "+"]
    assert [video["title"] for video in skipped] == [f"Video {n}" for n in left_out]


@pytest.mark.parametrize("states", ["+aa+", "+af+", "+a-a+", "+a+a+a+a+", "a", "-a"])
def test_a_common_cause_fails_the_list(serve, pauses, states):
    session = serve(**videos(states + "+" * 20 if "+" in states else states))
    with pytest.raises(iwara.iwara_server_error, match="iwara_unreachable"):
        resolve_list()
    if "+" in states:  # given up at once: no retries, nothing asked after it
        assert pauses == []
        assert f"v{len(states)}" not in [name for name, _ in session.calls]


@pytest.mark.parametrize("step", ["v1", "s1"])
def test_a_video_that_recovers_keeps_its_place(serve, pauses, step):
    routes = videos("+++")
    # both hosts or signatures fail twice, then it works
    serve(**{**routes, step: [BROKEN] * 4 + [routes[step]]})
    assert resolve_list() == (["v0", "v1", "v2"], [])


def test_a_video_that_turns_out_to_be_gone_is_not_called_broken(serve, pauses):
    serve(**{**videos("+a+"), "v1": [BROKEN, BROKEN, GONE[0]]})
    assert resolve_list() == (["v0", "v2"], [])


def test_iwara_failing_from_the_last_video_on_fails_the_list(serve, pauses):
    routes = videos("++a")
    serve(**{**routes, "v1": [routes["v1"], BROKEN]})
    with pytest.raises(iwara.iwara_server_error):
        resolve_list()


@pytest.mark.parametrize("step", ["v1", "s1"])
@pytest.mark.parametrize(("reply", "code"), UNAVAILABLE)
def test_a_5xx_does_not_hide_a_common_cause(serve, pauses, step, reply, code):
    # from the other host or signature, in either order, and from a later try
    for replies in ([BROKEN, reply, BROKEN], [reply, BROKEN], [BROKEN, BROKEN, reply]):
        serve(**{**videos("+++"), step: replies})
        with pytest.raises(iwara.iwara_access_error) as caught:
            resolve_list()
        assert caught.value.code == code
        assert not isinstance(caught.value, iwara.iwara_server_error)


@pytest.mark.parametrize("as_json", [True, False])
def test_the_job_says_which_video_was_left_out(
    serve, pauses, monkeypatch, tmp_path, capsys, as_json
):
    serve(**videos("+a+"))
    monkeypatch.setattr(iwara.iwara_extractor, "download", lambda *_a, **_k: (2, 0))
    db = str(tmp_path / "t.sqlite3")
    argv = ["--db", db, "get", "https://www.iwara.tv/playlist/list", "-o", str(tmp_path / "out")]
    assert main([*argv, *(["--json"] if as_json else [])]) == 0
    captured = capsys.readouterr()
    skipped = [{"id": "v1", "title": "Video 1", "reason": "HTTP 500"}]
    if as_json:
        events = [json.loads(line) for line in captured.out.splitlines()]
        job = next(event for event in events if event["ev"] == "job")
        assert job["files"] == 2
        assert job["metadata"]["extra"]["skipped"] == skipped
    else:
        assert "skipped: Video 1 (v1): HTTP 500" in captured.err
    assert main(["--db", db, "history", "list", "--json"]) == 0
    assert '"Video 1"' in capsys.readouterr().out


def test_the_second_host_can_answer_but_not_declare_a_video_gone(serve):
    down = requests.ConnectionError("down")
    found = listing()["two"]
    serve(**listing(two=[down, found]))
    ext = iwara.iwara_extractor()
    assert len(ext.resolve("https://www.iwara.tv/playlist/list").files) == 2
    serve(**listing(two=[down, GONE[0]]))
    with pytest.raises(iwara.iwara_access_error, match="iwara_unreachable"):
        iwara.iwara_extractor().resolve("https://www.iwara.tv/playlist/list")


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
