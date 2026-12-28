"""Subscription sync with a fake browser: no network, no account, own database."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import requests
from test_iwara_login import answer, jwt

from udl.extractors import iwara, iwara_auth
from udl.extractors.iwara_browse import browse_page, iwara_browser
from udl.store import db as store_db
from udl.store.db import connect
from udl.store.iwara_subs import (
    _sync_lock,
    add_subscription,
    iwara_sync_busy,
    list_new_items,
    list_subscriptions,
    sync_all_subscriptions,
)
from udl.store.queue import list_queue, queue_job, save_queue_job


def video(vid):
    return {
        "video_id": vid,
        "title": vid,
        "canonical_url": f"https://www.iwara.tv/video/{vid}",
    }


class fake_browser:
    """author name -> pages; a page is a list of ids, an error text or an exception."""

    extractor = SimpleNamespace(login_failure=None, token=None)

    def __init__(self, **authors):
        self.authors = authors
        self.asked = []

    def logged_in(self):
        return False

    def author(self, key, *, page=0, sort="date"):
        self.asked.append((key, page))
        pages = self.authors[key]
        entry = pages[page]
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, str):
            return browse_page(error=entry)
        return browse_page(items=[video(v) for v in entry], has_more=page + 1 < len(pages))


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "q.sqlite3")


@pytest.fixture
def conn(db):
    connection = connect(db)
    yield connection
    connection.close()


def sync(conn, **authors):
    return sync_all_subscriptions(conn, fake_browser(**authors), output_dir="/out")


def queued(conn):
    rows = conn.execute("select metadata_json from queue_jobs").fetchall()
    return sorted(json.loads(row[0])["item_id"] for row in rows)


def last_seen(conn):
    return list_subscriptions(conn)[0].last_seen_video_id


def test_sync_again_adds_only_new_videos(conn):
    add_subscription(conn, kind="author", key="a")
    assert sync(conn, a=[["v2", "v1"]])["enqueued_total"] == 2
    assert sync(conn, a=[["v2", "v1"]])["enqueued_total"] == 0
    assert sync(conn, a=[["v3", "v2", "v1"]])["enqueued_total"] == 1
    assert queued(conn) == ["v1", "v2", "v3"]


def test_downloaded_and_queued_videos_are_not_added_again(conn):
    save_queue_job(
        conn,
        queue_job("1", "https://www.iwara.tv/video/waiting/x", "/out", "queued"),
    )
    conn.execute(
        "insert into history_jobs (id, site, item_id, status) values ('h', 'iwara', 'had', 'done')"
    )
    add_subscription(conn, kind="author", key="a")
    add_subscription(conn, kind="author", key="b")
    # both list "shared"
    result = sync(conn, a=[["shared", "waiting", "had"]], b=[["shared"]])
    assert result["enqueued_total"] == 1
    assert len(list_queue(conn)) == 2


def test_a_video_repeated_on_the_next_page_is_added_once(conn):
    add_subscription(conn, kind="author", key="a")
    assert sync(conn, a=[["v3", "v2"], ["v2", "v1"]])["new_total"] == 3
    assert queued(conn) == ["v1", "v2", "v3"]


@pytest.mark.parametrize("failure", ["HTTP 403", RuntimeError("HTTP 403")])
def test_one_failing_author_does_not_stop_the_others(conn, failure):
    for key in ("a", "bad", "c"):
        add_subscription(conn, kind="author", key=key)
    result = sync(conn, a=[["v1"]], bad=[failure], c=[["v2"]])
    assert {r["key"]: r["error"] for r in result["results"]} == {
        "a": None,
        "bad": "HTTP 403",
        "c": None,
    }
    assert result["enqueued_total"] == 2
    assert queued(conn) == ["v1", "v2"]
    assert len(list_new_items(conn)) == 2


def test_pages_missed_by_an_error_are_fetched_next_time(conn):
    add_subscription(conn, kind="author", key="a")
    sync(conn, a=[["v1"]])
    sync(conn, a=[["v5", "v4"], "timeout"])
    assert queued(conn) == ["v1", "v4", "v5"]
    assert last_seen(conn) == "v1"

    sync(conn, a=[["v5", "v4"], ["v3", "v2"], ["v1"]])
    assert queued(conn) == ["v1", "v2", "v3", "v4", "v5"]
    assert last_seen(conn) == "v5"


def test_only_one_sync_runs_at_a_time(conn, db):
    add_subscription(conn, kind="author", key="a")
    other = connect(db)
    try:
        with _sync_lock(other), pytest.raises(iwara_sync_busy):
            sync(conn, a=[["v1"]])
    finally:
        other.close()
    assert queued(conn) == []
    # released again, also after a failure
    assert sync(conn, a=[["v1"]])["enqueued_total"] == 1


def test_cli_reports_a_running_sync(conn, db, tmp_path):
    # no subscriptions: nothing is requested from the site
    args = [sys.executable, "-m", "udl.cli", "iwara", "sync", "--json", "-o", str(tmp_path / "o")]
    env = {**os.environ, "UDL_DB": db, "UDL_DATA_DIR": str(tmp_path)}
    with _sync_lock(conn):
        done = subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout) == (1, "")
    assert "iwara sync already running" in done.stderr
    assert subprocess.run(args, env=env, capture_output=True, timeout=60).returncode == 0


# ── long gaps ────────────────────────────────────────────────────────────────


def ids(first, last):
    """newest first, as the site lists them; real ids are of one length, too."""
    return [f"v{n:04}" for n in range(first, last - 1, -1)]


def pages(videos, size=32):
    return [videos[i : i + size] for i in range(0, len(videos), size)] or [[]]


def run(conn, videos):
    """one sync of author ``a``; the result and the number of pages read."""
    browser = fake_browser(a=pages(videos))
    result = sync_all_subscriptions(conn, browser, output_dir="/out")
    return result["results"][0], len(browser.asked)


def test_a_first_sync_reads_five_pages_only(conn):
    add_subscription(conn, kind="author", key="a")
    result, read = run(conn, ids(1000, 1))
    assert (result["enqueued"], read, result["incomplete"]) == (160, 5, False)
    # the older ones stay out later, too
    result, read = run(conn, ids(1001, 1))
    assert (result["enqueued"], read) == (1, 1)


def test_more_than_five_pages_of_new_videos_are_all_added(conn):
    add_subscription(conn, kind="author", key="a")
    run(conn, ids(10, 1))
    result, read = run(conn, ids(210, 1))
    assert (result["enqueued"], read, result["incomplete"]) == (200, 7, False)


def test_a_very_long_gap_is_closed_over_several_syncs(conn):
    add_subscription(conn, kind="author", key="a")
    run(conn, ids(10, 1))
    result, read = run(conn, ids(1510, 1))
    assert (result["enqueued"], read, result["incomplete"]) == (640, 20, True)
    assert result["error"] is None
    assert last_seen(conn) == "v0010"

    # videos posted meanwhile do not hide the rest
    result, _ = run(conn, ids(1520, 1))
    assert result["incomplete"]
    result, _ = run(conn, ids(1520, 1))
    assert not result["incomplete"]
    assert len(queued(conn)) == len(set(queued(conn))) == 1520
    assert last_seen(conn) == "v1520"
    assert run(conn, ids(1520, 1))[1] == 1


def test_a_removed_last_video_does_not_cause_endless_reading(conn):
    add_subscription(conn, kind="author", key="a")
    run(conn, ids(1000, 1))
    assert last_seen(conn) == "v1000"
    # v1000 to v990 are gone; v989 marks the place as well
    result, read = run(conn, ids(1003, 1001) + ids(989, 1))
    assert (result["enqueued"], read) == (3, 1)
    assert last_seen(conn) == "v1003"


def test_reading_ends_when_every_known_video_is_gone(conn):
    add_subscription(conn, kind="author", key="a")
    run(conn, ids(10, 1))
    result, read = run(conn, ids(100, 11))
    assert (result["enqueued"], read, result["incomplete"]) == (90, 3, False)

    class repeating(fake_browser):
        """ignores the page number."""

        def author(self, key, *, page=0, sort="date"):
            self.asked.append(page)
            assert page < 5
            return browse_page(items=[video(v) for v in ids(200, 169)], has_more=True)

    browser = repeating()
    sync_all_subscriptions(conn, browser, output_dir="/out")
    assert browser.asked == [0, 1]


def test_an_empty_answer_does_not_finish_an_interrupted_sync(conn):
    add_subscription(conn, kind="author", key="a")
    sync(conn, a=[["v1"]])
    sync(conn, a=[["v5", "v4"], "timeout"])
    sync(conn, a=[[]])
    sync(conn, a=[["v5", "v4"], ["v3", "v2"], ["v1"]])
    assert queued(conn) == ["v1", "v2", "v3", "v4", "v5"]


# ── login ────────────────────────────────────────────────────────────────────


class fake_site:
    """Iwara with public and private videos; tokens in ``revoked`` no longer work."""

    def __init__(self):
        self.videos = {}  # author -> [(id, private)], newest first
        self.calls = []
        self.replies = {}  # last part of the URL -> what to answer instead
        self.budget = None  # requests until Iwara answers 429

    def post(self, author, *names, private=False):
        for name in names:
            self.videos.setdefault(author, []).insert(0, (name, private))

    def count(self, name):
        return self.calls.count(name)

    def request(self, method, url, headers=None, params=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        self.calls.append(name)
        if self.budget is not None:
            self.budget -= 1
            if self.budget < 0:
                return answer(429, {"message": "too many"})
        reply = self.replies.get(name)
        if isinstance(reply, Exception):
            raise reply
        if reply:
            return answer(*reply)
        if name == "token":
            return answer(200, {"accessToken": jwt("access")})
        if "/profile/" in url:
            return answer(200, {"user": {"id": name}})
        listed = [
            {"id": vid, "title": vid}
            for vid, private in self.videos.get(params["user"], [])
            if not private or (headers or {}).get("Authorization")
        ]
        start = params["page"] * params["limit"]
        chunk = listed[start : start + params["limit"]]
        return answer(200, {"results": chunk, "count": len(listed)})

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
def site(monkeypatch, secrets):
    fake = fake_site()
    monkeypatch.setattr(iwara, "_make_session", lambda **_: fake)
    monkeypatch.setattr(iwara_auth, "_make_session", lambda **_: fake)
    return fake


def log_in(secrets, *, access_expires=3600):
    secrets["iwara.user_token"] = jwt("user", 86400)
    secrets["iwara.access_token"] = jwt("access", access_expires)


def sync_site(conn):
    """a sync as the app runs it: a new process each time."""
    return sync_all_subscriptions(conn, iwara_browser(), output_dir="/out")


def errors(result):
    """the codes at the start of the messages."""
    return [str(r["error"]).split(":")[0] for r in result["results"]]


EXPIRED = "iwara_login_expired"


def test_nothing_is_missed_while_the_login_is_gone(conn, site, secrets):
    add_subscription(conn, kind="author", key="a")
    site.post("a", "old")
    log_in(secrets)
    assert errors(sync_site(conn)) == ["None"]

    # Iwara revokes the login
    log_in(secrets, access_expires=-1)
    site.replies["token"] = (403, {"message": "errors.forbidden"})
    site.post("a", "private1", private=True)
    site.post("a", "public1")
    assert errors(sync_site(conn)) == [EXPIRED]
    assert secrets == {}
    assert queued(conn) == ["old"]

    # nobody notices: the reason stays, public videos still come
    for n in (2, 3):
        site.post("a", f"private{n}", private=True)
        site.post("a", f"public{n}")
        assert errors(sync_site(conn)) == [EXPIRED]
        assert last_seen(conn) == "old"
    assert queued(conn) == ["old", "public1", "public2", "public3"]

    del site.replies["token"]
    log_in(secrets)
    assert errors(sync_site(conn)) == ["None"]
    everything = ["old", *(f"private{n}" for n in (1, 2, 3)), *(f"public{n}" for n in (1, 2, 3))]
    assert queued(conn) == everything
    assert last_seen(conn) == "public3"
    sync_site(conn)
    assert queued(conn) == everything


def test_logging_out_and_in_again_misses_nothing(conn, site, secrets):
    add_subscription(conn, kind="author", key="a")
    site.post("a", "old")
    log_in(secrets)
    sync_site(conn)
    iwara_auth.logout()
    site.post("a", "private", private=True)
    # more than the pages that a first sync with a login looks at again
    site.post("a", *(f"p{n:03}" for n in range(200)))
    assert errors(sync_site(conn)) == [EXPIRED]
    assert errors(sync_site(conn)) == [EXPIRED]
    assert len(queued(conn)) == 201

    log_in(secrets)
    assert errors(sync_site(conn)) == ["None"]
    assert "private" in queued(conn)
    assert len(queued(conn)) == len(set(queued(conn))) == 202


def test_a_guest_syncs_without_complaints(conn, site, secrets):
    add_subscription(conn, kind="author", key="a")
    site.post("a", "private0", private=True)
    site.post("a", "v0")
    for n in range(1, 4):
        assert errors(sync_site(conn)) == ["None"]
        assert last_seen(conn) == f"v{n - 1}"
        site.post("a", f"private{n}", private=True)
        site.post("a", f"v{n}")
    assert queued(conn) == ["v0", "v1", "v2"]

    # the first login brings what a guest could not see
    log_in(secrets)
    assert errors(sync_site(conn)) == ["None"]
    assert len(queued(conn)) == len(set(queued(conn))) == 8


def test_a_first_login_does_not_queue_the_whole_history(conn, site, secrets):
    add_subscription(conn, kind="author", key="a")
    site.post("a", *ids(1000, 1)[::-1])
    sync_site(conn)
    assert len(queued(conn)) == 160
    log_in(secrets)
    for pages_read in (5, 1):
        # five pages once, for what the guest could not see
        site.calls.clear()
        assert errors(sync_site(conn)) == ["None"]
        assert site.count("videos") == pages_read
    assert len(queued(conn)) == 160


def test_a_logout_during_a_sync_does_not_count_as_a_login_sync(conn, site, secrets):
    add_subscription(conn, kind="author", key="a")
    site.post("a", "old")
    log_in(secrets)
    sync_site(conn)
    site.post("a", "private", private=True)
    site.post("a", *(f"p{n:03}" for n in range(40)))

    class logs_out(iwara_browser):
        def author(self, key, *, page=0, sort="date"):
            if page == 1:
                iwara_auth.logout()
            return super().author(key, page=page, sort=sort)

    result = sync_all_subscriptions(conn, logs_out(), output_dir="/out")
    assert errors(result) == [EXPIRED]
    assert "private" not in queued(conn)
    log_in(secrets)
    sync_site(conn)
    assert "private" in queued(conn)
    assert len(queued(conn)) == len(set(queued(conn))) == 42


@pytest.mark.parametrize("logged_in_before", [True, False])
def test_an_older_database_is_upgraded_without_missing_videos(
    db, monkeypatch, site, secrets, logged_in_before
):
    with monkeypatch.context() as patch:
        patch.setattr(store_db, "migrations", store_db.migrations[:5])
        old = connect(db)
    # as v0.9 left it: "missed" was already passed over by a guest sync
    old.execute(
        "insert into iwara_subscriptions (id, kind, key, last_seen_video_id)"
        " values (1, 'author', 'a', 'v2')"
    )
    old.executemany(
        "insert into iwara_subscription_items (source_id, video_id, enqueued) values (1, ?, 1)",
        [("v1",), ("v2",)],
    )
    old.commit()
    old.close()
    site.post("a", "v1")
    site.post("a", "missed", private=True)
    site.post("a", "v2")

    conn = connect(db)
    try:
        if logged_in_before:
            # the login was revoked before the upgrade
            log_in(secrets, access_expires=-1)
            site.replies["token"] = (401, {"message": "errors.invalidToken"})
            assert errors(sync_site(conn)) == [EXPIRED]
            del site.replies["token"]
        site.post("a", "private", private=True)
        site.post("a", "v3")
        assert errors(sync_site(conn)) == [EXPIRED if logged_in_before else "None"]
        assert queued(conn) == ["v3"]

        log_in(secrets)
        assert errors(sync_site(conn)) == ["None"]
        assert queued(conn) == ["missed", "private", "v3"]
    finally:
        conn.close()


def test_an_upgraded_guest_goes_on_from_the_last_video(db, monkeypatch, site):
    with monkeypatch.context() as patch:
        patch.setattr(store_db, "migrations", store_db.migrations[:5])
        old = connect(db)
    old.execute(
        "insert into iwara_subscriptions (id, kind, key, last_seen_video_id)"
        " values (1, 'author', 'a', 'v1000')"
    )
    old.execute(
        "insert into iwara_subscription_items (source_id, video_id) values (1, 'v1000')"
    )
    old.commit()
    old.close()
    site.post("a", *ids(1001, 1)[::-1])
    conn = connect(db)
    assert errors(sync_site(conn)) == ["None"]
    assert queued(conn) == ["v1001"]
    conn.close()


def test_an_interrupted_upgrade_can_be_repeated(db):
    connect(db).close()
    raw = sqlite3.connect(db)
    raw.execute("delete from schema_migrations where version = 6")
    raw.commit()
    raw.close()
    conn = connect(db)
    assert conn.execute("select max(version) from schema_migrations").fetchone()[0] == 6
    conn.close()


# ── one obstacle for all subscriptions ───────────────────────────────────────

BLOCK = "<html><head><title>Attention Required! | Cloudflare</title>"


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        ((429, {"message": "too many"}), "iwara_rate_limited"),
        ((403, BLOCK), "cloudflare_blocked"),
        ((400, {"message": "errors.other"}), "iwara_login_refused"),
        ((503, "busy"), "iwara_unreachable"),
    ],
)
def test_a_login_that_cannot_be_renewed_is_tried_once(conn, site, secrets, reply, code):
    for n in range(20):
        add_subscription(conn, kind="author", key=f"a{n}")
        site.post(f"a{n}", f"v{n:02}")
    # the user token has run out, so the saved password is used
    secrets["iwara.user_token"] = jwt("user", -1)
    secrets["iwara.email"] = "me@example.com"
    secrets["iwara.password"] = "pw"
    saved = dict(secrets)
    site.replies["login"] = reply
    assert errors(sync_site(conn)) == [code] * 20
    assert site.calls == ["login"]
    assert secrets == saved
    assert queued(conn) == []

    # it works again: nothing was lost
    del site.replies["login"]
    log_in(secrets)
    assert errors(sync_site(conn)) == ["None"] * 20
    assert len(queued(conn)) == 20


def test_a_login_rejected_during_the_sync_stops_it(conn, site, secrets):
    for key in ("c", "b", "a"):
        add_subscription(conn, kind="author", key=key)
    log_in(secrets)
    site.replies["videos"] = (401, {"message": "errors.unauthorized"})
    site.replies["token"] = (503, "busy")
    assert errors(sync_site(conn)) == ["iwara_unreachable"] * 3
    assert site.count("token") == 1
    assert site.count("videos") == 1


@pytest.mark.parametrize(
    ("reply", "code", "tried"),
    [
        ((403, BLOCK), "cloudflare_blocked", 2),
        ((429, {"message": "too many"}), "iwara_rate_limited", 1),
        (requests.ConnectionError("no route"), "iwara_unreachable", 2),
    ],
)
def test_a_blocked_network_stops_the_sync(conn, site, secrets, reply, code, tried):
    for key in ("a", "b", "c"):
        add_subscription(conn, kind="author", key=key)
    log_in(secrets)
    site.replies["videos"] = reply
    for key in ("a", "b", "c"):
        site.post(key, f"v-{key}")
    result = sync_site(conn)
    assert errors(result) == [code] * 3
    assert site.count("videos") == tried
    assert [bool(r.get("skipped")) for r in result["results"]] == [n >= tried for n in range(3)]
    # only what was tried counts as checked
    assert len(checked(conn)) == tried
    assert queued(conn) == []

    del site.replies["videos"]
    assert errors(sync_site(conn)) == ["None"] * 3
    assert queued(conn) == ["v-a", "v-b", "v-c"]


@pytest.mark.parametrize("code", ["iwara_login_changed", "iwara_busy", "iwara_unreachable"])
def test_a_login_changed_by_another_process_stops_the_sync(
    conn, site, secrets, monkeypatch, code
):
    for key in ("a", "b", "c"):
        add_subscription(conn, kind="author", key=key)
        site.post(key, f"old-{key}")
    log_in(secrets)
    sync_site(conn)
    site.calls.clear()
    asked = []

    def fail(**kwargs):
        asked.append(1)
        raise iwara_auth.iwara_auth_error(code, "x")

    with monkeypatch.context() as patch:
        patch.setattr(iwara_auth, "ensure_access_token", fail)
        site.post("c", "new")
        assert errors(sync_site(conn)) == [code] * 3
    assert (len(asked), site.calls) == (1, [])
    sync_site(conn)
    assert "new" in queued(conn)


def test_a_problem_of_one_author_stops_nobody_else(conn, site, secrets):
    for key in ("a", "hidden", "gone", "broken", "z"):
        add_subscription(conn, kind="author", key=key)
        site.post(key, f"v-{key}")
    log_in(secrets)
    site.replies["hidden"] = (403, {"message": "errors.privateProfile"})
    site.replies["gone"] = (404, {"message": "errors.notFound"})
    site.replies["broken"] = (500, "oops")
    sync_site(conn)
    assert queued(conn) == ["v-a", "v-z"]


# ── everyone gets a turn ─────────────────────────────────────────────────────


def checked(conn):
    return {s.key for s in list_subscriptions(conn) if s.last_checked_at}


def sync_order(result):
    return [r["key"] for r in result["results"]]


def later_sync(conn):
    time.sleep(0.002)  # times are kept in milliseconds
    return sync_site(conn)


NO_ROUTE = requests.ConnectionError("timed out")


@pytest.mark.parametrize(
    "broken",
    [
        {"a1": NO_ROUTE},
        {"a1": (403, BLOCK)},
        {"a1": NO_ROUTE, "a4": (403, BLOCK)},
        # next to each other, so they stop the first sync
        {"a1": NO_ROUTE, "a2": (403, BLOCK)},
        {f"a{n}": NO_ROUTE for n in range(5)},
    ],
)
def test_authors_that_always_fail_do_not_keep_the_others_waiting(conn, site, broken):
    keys = [f"a{n}" for n in range(8)]
    for key in keys:
        add_subscription(conn, kind="author", key=key)
        site.post(key, f"{key}-0")
    site.replies.update(broken)
    healthy = [key for key in keys if key not in broken]
    for n in range(1, 8):
        later_sync(conn)
        for key in keys:
            site.post(key, f"{key}-{n}")
    if len(broken) == 1:
        # it stops nobody, and is tried once per sync
        assert queued(conn) == sorted(f"{key}-{n}" for key in healthy for n in range(7))
        assert site.count("a1") == 7
    for _ in range(4):
        later_sync(conn)
    assert queued(conn) == sorted(f"{key}-{n}" for key in healthy for n in range(8))

    site.replies.clear()
    later_sync(conn)
    assert queued(conn) == sorted(f"{key}-{n}" for key in keys for n in range(8))


# one author takes two requests, so 12 are enough for six and the seventh fails: of
# 7 or 14 authors always the same ones, if the interrupted one went to the end
@pytest.mark.parametrize("budget", [2, 3, 12, 13])
@pytest.mark.parametrize("count", [6, 7, 12, 14, 30])
def test_a_limit_in_the_middle_of_every_sync_reaches_everyone(conn, site, budget, count):
    keys = [f"a{n:02}" for n in range(count)]
    for key in keys:
        add_subscription(conn, kind="author", key=key)
        site.post(key, f"{key}-0")
    for n in range(1, 4):
        site.budget = budget
        later_sync(conn)
        for key in keys:
            site.post(key, f"{key}-{n}")
    for _ in range(2 * count):
        site.budget = budget
        later_sync(conn)
    assert queued(conn) == sorted(f"{key}-{n}" for key in keys for n in range(4))


def test_an_author_that_is_always_limited_does_not_keep_the_others_waiting(conn, site):
    keys = [f"a{n}" for n in range(6)]
    for key in keys:
        add_subscription(conn, kind="author", key=key)
        site.post(key, f"v-{key}")
    site.replies["a2"] = (429, {"message": "too many"})
    for _ in range(3):
        later_sync(conn)
    assert queued(conn) == [f"v-{key}" for key in keys if key != "a2"]


def test_an_outage_costs_two_requests(conn, site):
    for n in range(20):
        add_subscription(conn, kind="author", key=f"a{n:02}")
        site.replies[f"a{n:02}"] = NO_ROUTE
    result = sync_site(conn)
    assert errors(result) == ["iwara_unreachable"] * 20
    assert site.calls == ["a00", "a01"]
    assert [r["key"] for r in result["results"] if not r.get("skipped")] == ["a00", "a01"]
    assert checked(conn) == {"a00", "a01"}
    later_sync(conn)
    assert site.calls == ["a00", "a01", "a02", "a03"]


def test_failures_with_an_answer_in_between_do_not_stop_the_sync(conn):
    for key in ("a", "b", "c", "d", "e"):
        add_subscription(conn, kind="author", key=key)
    lost = "iwara_unreachable: could not reach Iwara (Timeout)"
    result = sync(conn, a=[lost], b=["HTTP 404"], c=[lost], d=[["v"]], e=[lost])
    assert not any(r.get("skipped") for r in result["results"])
    assert queued(conn) == ["v"]


def test_the_longest_unchecked_subscription_comes_first(conn):
    everyone = {key: [[f"v-{key}"]] for key in ("a", "b", "c", "new")}
    for key in ("a", "b", "c"):
        add_subscription(conn, kind="author", key=key)
    shown = [s.key for s in list_subscriptions(conn)]
    assert shown == ["c", "b", "a"]
    # a failure counts as a check, however it is reported
    assert sync_order(sync(conn, **{**everyone, "a": [RuntimeError("x")]})) == ["a", "b", "c"]
    stamps = {
        "a": "2026-01-02 00:00:00",
        "b": "2026-01-01 00:00:00.500",
        "c": "2999-01-01 00:00:00",
    }
    assert checked(conn) == {"a", "b", "c"}
    for key, stamp in stamps.items():
        conn.execute(
            "update iwara_subscriptions set last_checked_at = ? where key = ?", (stamp, key)
        )
    add_subscription(conn, kind="author", key="new")
    # c: checked before the clock was put back
    assert sync_order(sync(conn, **everyone)) == ["c", "new", "b", "a"]
