"""what the built-in engine does with partial files, odd servers and retries."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from udl.download import http, segmented
from udl.download.http import download_file, download_item, download_options
from udl.events import emitter
from udl.extractors.direct import direct_extractor
from udl.network import reset_global_tuner, retry_delay
from udl.repair import cleanup_partial_files
from udl.store.db import connect
from udl.store.duplicates import resolve_duplicate

size = 1_500_000


class handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_HEAD(self):
        self.reply(send_body=False)

    def do_GET(self):
        self.reply(send_body=True)

    def reply(self, *, send_body):
        srv = self.server
        wanted = self.headers.get("Range")
        if send_body:
            srv.ranges.append(wanted)
            if srv.on_get:
                srv.on_get()
        if send_body and srv.status:
            self.send_response(srv.status)
            for name, value in srv.headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        data = srv.data
        compressed = srv.compress == "always" or (
            srv.compress == "on request"
            and "gzip" in (self.headers.get("Accept-Encoding") or "")
        )
        if compressed:
            data = gzip.compress(data)
        start, end = 0, len(data) - 1
        match = re.fullmatch(r"bytes=(\d+)-(\d*)", wanted or "")
        partial = match is not None and srv.supports_range
        if partial:
            start, end = int(match[1]), int(match[2] or end)
        if start > end:
            self.send_response(416)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if partial else 200)
        if srv.advertises_range:
            self.send_header("Accept-Ranges", "bytes")
        if srv.etag:
            self.send_header("ETag", srv.etag)
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        for name, value in srv.headers.items():
            self.send_header(name, value)
        if srv.sends_length:
            self.send_header("Content-Length", str(end - start + 1))
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.end_headers()
        if send_body:
            self.wfile.write(data[start : end + 1][: srv.drop_after])


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.data, srv.etag, srv.ranges = os.urandom(size), None, []
    srv.status, srv.headers, srv.compress = None, {}, None
    srv.supports_range = srv.advertises_range = srv.sends_length = True
    srv.drop_after = srv.on_get = None
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def fresh_limits():
    reset_global_tuner()
    yield
    reset_global_tuner()


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    def delay(attempt, *, retry_after=None):
        return retry_delay(attempt, retry_after=retry_after) if retry_after else 0

    for module in (http, segmented):
        monkeypatch.setattr(module, "retry_delay", delay)


def fetch(server, dest, *, connections=1, retries=3, emit=None, **item):
    url = f"http://127.0.0.1:{server.server_port}/{dest.name}"
    opts = download_options(
        output_dir=dest.parent,
        retries=retries,
        segmented=connections > 1 or item.pop("resume_segments", False),
        connections=connections,
        per_host_connections=connections,
        cancel=item.pop("cancel", None),
    )
    entry = download_item(url=url, dest=dest, file_id="f", name=dest.name, **item)
    return download_file(entry, opts, job_id="j", emit=emit)


def drop_midway(server, dest, at=7 * 65_536):
    """the connection is lost after ``at`` bytes and the job gives up."""
    server.drop_after = at
    with pytest.raises(RuntimeError):
        fetch(server, dest, retries=1)
    server.drop_after = None
    server.ranges.clear()
    assert dest.with_name(dest.name + ".part").stat().st_size == at


def files(folder):
    return sorted(p.name for p in folder.iterdir())


# --- multi-connection state ---


def saved_segments(server, dest, *, done):
    """state of a run where the first ``done`` bytes were already fetched."""
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(server.data[:done] + bytes(size - done))
    segmented.save_state(
        segmented.state_path_for(part),
        segmented.segment_state(
            total=size,
            segments=[segmented.segment(id=0, start=0, end=size - 1, current=done)],
            next_id=1,
        ),
    )
    return part


@pytest.mark.parametrize("damage", ["missing", "short"])
def test_saved_segments_without_their_bytes_start_over(server, tmp_path, damage):
    dest = tmp_path / "f.bin"
    part = saved_segments(server, dest, done=1_000_000)
    if damage == "missing":
        part.unlink()
    else:
        part.write_bytes(b"x" * 10)
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert files(tmp_path) == ["f.bin"]


def test_saved_segments_finish_when_the_host_limit_dropped_to_one(server, tmp_path):
    dest = tmp_path / "f.bin"
    saved_segments(server, dest, done=1_000_000)
    fetch(server, dest, connections=1, resume_segments=True)
    assert dest.read_bytes() == server.data
    assert server.ranges == [f"bytes=1000000-{size - 1}"]


def test_cleanup_and_overwrite_remove_the_state_files_too(tmp_path):
    dest = tmp_path / "f.bin"
    leftovers = [
        "f.bin.part", "f.bin.part.udl-seg.json", "f.bin.part.udl-part.json",
        "f.bin.udl.segments.json", "f.bin.aria2part", "f.bin.aria2part.aria2",
    ]  # fmt: skip

    def leave():
        for name in ("other.bin.part", "other.bin.part.udl-seg.json", *leftovers):
            (tmp_path / name).touch()

    leave()
    result = cleanup_partial_files([dest])
    assert result["removed"] == [str(tmp_path / "f.bin.part")]
    assert files(tmp_path) == ["other.bin.part", "other.bin.part.udl-seg.json"]

    leave()
    dest.write_bytes(b"old")
    action = resolve_duplicate(
        connect(tmp_path / "db" / "q.sqlite3"), site="direct", dest=dest, mode="overwrite"
    )
    assert action.action == "overwrite"
    assert files(tmp_path) == ["db", "other.bin.part", "other.bin.part.udl-seg.json"]


# --- single-connection resume ---


def test_dropped_download_continues(server, tmp_path):
    dest = tmp_path / "f.mp4"
    drop_midway(server, dest)
    fetch(server, dest)
    assert dest.read_bytes() == server.data
    assert server.ranges == ["bytes=458752-"]
    assert files(tmp_path) == ["f.mp4"]


@pytest.mark.parametrize("change", ["size", "etag", "no state file"])
def test_part_of_another_file_is_never_continued(server, tmp_path, change):
    dest = tmp_path / "f.mp4"
    server.etag = '"v1"'
    drop_midway(server, dest)
    server.data = os.urandom(size + 1000 if change == "size" else size)
    if change == "size":
        server.etag = None
    elif change == "etag":
        server.etag = '"v2"'
    else:  # left by an older version
        (tmp_path / "f.mp4.part.udl-part.json").unlink()
    fetch(server, dest, retries=1, etag=server.etag)
    assert dest.read_bytes() == server.data
    assert files(tmp_path) == ["f.mp4"]


def test_part_larger_than_the_remote_file_starts_over(server, tmp_path):
    dest = tmp_path / "f.mp4"
    drop_midway(server, dest)
    server.data = os.urandom(1000)
    fetch(server, dest, retries=1)
    assert dest.read_bytes() == server.data


def test_server_without_ranges_starts_over(server, tmp_path):
    dest = tmp_path / "f.mp4"
    server.supports_range = server.advertises_range = False
    drop_midway(server, dest)
    fetch(server, dest, retries=1)
    assert dest.read_bytes() == server.data


def test_server_that_ignores_ranges_falls_back(server, tmp_path):
    dest = tmp_path / "f.bin"
    server.supports_range = False
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert files(tmp_path) == ["f.bin"]


@pytest.mark.parametrize("connections", [1, 4])
def test_file_that_appeared_meanwhile_is_not_replaced(server, tmp_path, connections):
    dest = tmp_path / "f.bin"
    server.on_get = lambda: dest.write_bytes(b"someone else's")
    with pytest.raises(FileExistsError):
        fetch(server, dest, connections=connections)
    assert dest.read_bytes() == b"someone else's"


# --- compressed answers ---


@pytest.mark.parametrize("connections", [1, 4])
@pytest.mark.parametrize("compress", ["always", "on request"])
def test_compressed_answers_give_the_whole_file(
    server, tmp_path, monkeypatch, compress, connections
):
    from udl.network import active_network, configure_network, network_settings

    before = active_network()
    configure_network(network_settings(connections=connections))
    try:
        server.compress = compress
        server.data = b"".join(b"line %d of the subtitle\n" % i for i in range(60_000))
        ext = direct_extractor()
        result = ext.resolve(f"http://127.0.0.1:{server.server_port}/f.csv")
        assert result.files[0].size in (None, len(server.data))
        assert ext.download(result, tmp_path, retries=2) == (1, 0)
    finally:
        configure_network(before)
    assert (tmp_path / "f.csv").read_bytes() == server.data


def test_dropped_compressed_download_starts_over(server, tmp_path):
    server.compress = "always"
    server.data = os.urandom(size)
    server.drop_after = 500_000
    dest = tmp_path / "f.csv"
    with pytest.raises(RuntimeError):
        fetch(server, dest, retries=1)
    server.drop_after = None
    fetch(server, dest, retries=1)
    assert dest.read_bytes() == server.data


# --- HTML instead of a file ---


@pytest.mark.parametrize(
    ("name", "connections", "has_length"),
    [("f.mp4", 1, False), ("f.mp4", 1, True), ("f.zip", 4, True), ("v.m4s", 1, False)],
)
def test_html_page_is_not_saved_as_media(
    server, tmp_path, name, connections, has_length
):
    server.data = b"<html>link expired</html>" * 40_000
    server.headers = {"Content-Type": "text/html; charset=utf-8"}
    server.sends_length = has_length
    with pytest.raises(RuntimeError, match="HTML"):
        fetch(server, tmp_path / name, connections=connections, retries=2)
    assert not (tmp_path / name).exists()


@pytest.mark.parametrize("name", ["page", "about.html"])
@pytest.mark.parametrize("connections", [1, 4])
def test_a_real_page_can_be_downloaded(server, tmp_path, name, connections):
    server.data = b"<html>hello</html>" * 40_000
    server.headers = {"Content-Type": "text/html"}
    dest = tmp_path / name
    fetch(server, dest, connections=connections, expected_size=len(server.data))
    assert dest.read_bytes() == server.data


def test_html_with_another_size_than_expected_is_refused(server, tmp_path):
    server.data = b"<html>please log in</html>"
    server.headers = {"Content-Type": "text/html"}
    with pytest.raises(RuntimeError, match="HTML"):
        fetch(server, tmp_path / "f.bin", expected_size=5_000_000)


# --- Retry-After ---


def busy(server, seconds):
    server.status, server.headers = 429, {"Retry-After": str(seconds)}


@pytest.mark.parametrize("connections", [1, 4])
def test_long_retry_after_fails_at_once(server, tmp_path, connections):
    busy(server, 3600)
    began = time.monotonic()
    done = []

    def run():
        with pytest.raises(RuntimeError, match="3600 seconds"):
            fetch(server, tmp_path / "f.bin", connections=connections)
        done.append(True)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert done and time.monotonic() - began < 10


@pytest.mark.parametrize("connections", [1, 4])
def test_waiting_is_announced_and_stops_on_cancel(server, tmp_path, connections):
    busy(server, 60)
    cancel, out, stopped = threading.Event(), io.StringIO(), []

    def run():
        with pytest.raises(InterruptedError):
            fetch(
                server, tmp_path / "f.bin", connections=connections,
                cancel=cancel, emit=emitter(out),
            )  # fmt: skip
        stopped.append(True)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while "60 seconds" not in out.getvalue() and time.monotonic() < deadline:
        time.sleep(0.02)
    cancel.set()
    worker.join(5)
    assert stopped, "still waiting after cancel"
    events = [json.loads(line) for line in out.getvalue().splitlines()]
    assert any("60 seconds" in e.get("message", "") for e in events)
