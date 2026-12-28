"""Subscription sync with a fake browser: no network, no account, own database."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from udl.extractors.iwara_browse import browse_page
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

    def __init__(self, **authors):
        self.authors = authors

    def author(self, key, *, page=0, sort="date"):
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
    return sorted(job.metadata["item_id"] for job in list_queue(conn))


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
