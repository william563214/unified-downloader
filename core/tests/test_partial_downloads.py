"""what the built-in engine does with partial files, odd servers and retries."""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from udl.download import http, segmented
from udl.download.http import download_file, download_item, download_options
from udl.download.partial import part_info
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
        if srv.answers:
            status, headers, body = srv.answers.pop(0)
            self.send_response(status)
            for name, value in {"Content-Length": len(body), **headers}.items():
                self.send_header(name, str(value))
            self.end_headers()
            if send_body:
                self.wfile.write(body)
            return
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
    srv.answers = []  # sent once each, before anything else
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


def saved_segments(server, dest, *, done, etag=None):
    """state of a run where the first ``done`` bytes were already fetched."""
    part = dest.with_name(dest.name + ".part")
    part.write_bytes(server.data[:done] + bytes(size - done))
    segmented.save_state(
        segmented.state_path_for(part),
        segmented.segment_state(
            total=size,
            etag=etag,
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
    assert result["removed"] == [str(tmp_path / f"f.bin{s}") for s in (".part", ".aria2part")]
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
    drop_midway(server, dest, at=14 * 65_536)
    server.data = os.urandom(800_000)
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
    [
        ("f.mp4", 1, False), ("f.mp4", 1, True), ("f.zip", 4, True), ("v.m4s", 1, False),
        ("f.pdf", 1, True), ("f.iso", 4, True), ("f.m2ts", 1, False),
    ],  # fmt: skip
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


@pytest.mark.parametrize("connections", [1, 4])
def test_file_sent_as_html_attachment_is_accepted(server, tmp_path, connections):
    server.headers = {
        "Content-Type": "text/html",
        "Content-Disposition": 'attachment; filename="f.zip"',
    }
    dest = tmp_path / "f.zip"
    fetch(server, dest, connections=connections)
    assert dest.read_bytes() == server.data


# --- answers that are not the file ---

login = (200, {"Content-Type": "text/html"}, b"<html>please log in</html>")
json_error = (200, {"Content-Type": "application/json"}, b'{"error":"link expired"}')


def progress(dest):
    return {p.name: p.read_bytes() for p in dest.parent.iterdir()}


@pytest.mark.parametrize(
    "answer",
    [(503, {}, b"busy"), (429, {}, b"slow"), (500, {}, b"x"), (403, {}, b"no"), login, json_error],
    ids=["503", "429", "500", "403", "html", "json"],
)
@pytest.mark.parametrize("etag", [None, '"v1"'])
def test_saved_segments_survive_a_failing_server(server, tmp_path, answer, etag):
    dest = tmp_path / "f.mp4"
    server.etag = etag
    saved_segments(server, dest, done=1_000_000, etag=etag)
    before = progress(dest)
    server.answers = [answer] * 50
    with pytest.raises(RuntimeError):
        fetch(server, dest, connections=4)
    assert progress(dest) == before
    server.answers = []
    server.ranges.clear()
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert server.ranges == [f"bytes=1000000-{size - 1}"]
    assert files(tmp_path) == ["f.mp4"]


def test_saved_segments_continue_once_the_server_recovers(server, tmp_path):
    dest = tmp_path / "f.mp4"
    saved_segments(server, dest, done=1_000_000)
    server.answers = [(503, {}, b"busy")] * 2  # HEAD and GET of one probe
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert server.ranges[1:] == [f"bytes=1000000-{size - 1}"]


@pytest.mark.parametrize("answer", [(429, {}, b"slow down"), json_error], ids=["429", "json"])
def test_new_download_ignores_a_failing_probe(server, tmp_path, answer):
    dest = tmp_path / "f.mp4"
    server.answers = [answer] * 3  # the probe and the first attempt after it
    fetch(server, dest, connections=4, expected_size=size, accept_ranges=True)
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize("answer", [json_error, (200, {}, b"")], ids=["json", "empty"])
@pytest.mark.parametrize("again", [False, True])
def test_part_survives_a_200_that_is_not_the_file(server, tmp_path, answer, again):
    dest = tmp_path / "f.mp4"
    drop_midway(server, dest)
    before = progress(dest)
    server.answers = [answer] * (1 if again else 20)
    if not again:
        with pytest.raises(RuntimeError, match="remove f.mp4.part"):
            fetch(server, dest)
        assert progress(dest) == before
        server.answers = []
    fetch(server, dest)
    assert dest.read_bytes() == server.data
    assert server.ranges[-1] == "bytes=458752-"


def test_small_error_text_is_not_a_finished_file(server, tmp_path):
    server.answers = [json_error] * 20
    with pytest.raises(RuntimeError, match="JSON"):
        fetch(server, tmp_path / "f.mp4", expected_size=size)
    assert files(tmp_path) == []


def test_rounded_size_from_the_site_is_accepted(server, tmp_path):
    dest = tmp_path / "f.mp4"
    fetch(server, dest, connections=4, expected_size=size + 40_000)
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize("connections", [1, 4])
def test_part_with_an_etag_needs_one_in_the_answer(server, tmp_path, connections):
    dest = tmp_path / "f.mp4"
    server.etag = '"v1"'
    if connections == 1:
        drop_midway(server, dest)
    else:
        saved_segments(server, dest, done=1_000_000, etag=server.etag)
    server.data, server.etag = os.urandom(size), None
    fetch(server, dest, connections=connections)
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize(
    ("saved", "answer", "same"),
    [
        ((9, '"a"', "d1"), (9, 'W/"a"', "d2"), True),  # nodes differ in the date
        ((9, '"a"', "d1"), (9, '"b"', "d1"), True),  # or in the ETag
        ((9, '"a"', "d1"), (9, '"b"', "d2"), False),
        ((9, '"a"', None), (9, '"b"', None), False),
        ((9, None, "d1"), (9, None, "d2"), False),
        ((9, '"a"', None), (9, None, None), False),
        ((9, None, None), (9, None, None), True),
        ((9, '"a"', "d1"), (8, '"a"', "d1"), False),
        ((None, '"a"', None), (9, '"a"', None), True),
        ((None, None, None), (9, '"a"', None), False),
    ],
)
def test_same_version_rule(saved, answer, same):
    assert part_info(*saved).matches(part_info(*answer)) is same


@pytest.mark.parametrize("connections", [1, 4])
def test_error_with_an_etag_is_not_a_new_version(server, tmp_path, connections):
    dest = tmp_path / "f.bin"
    if connections == 1:
        drop_midway(server, dest)
    else:
        saved_segments(server, dest, done=1_000_000)
    before = progress(dest)
    text = {"Content-Type": "text/plain", "ETag": '"e"', "Accept-Ranges": "bytes"}
    server.answers = [(200, text, b"link expired")] * 50
    with pytest.raises(RuntimeError, match="remove f.bin.part"):
        fetch(server, dest, connections=connections)
    assert progress(dest) == before


def test_head_with_a_type_of_its_own_does_not_stop_a_resume(server, tmp_path):
    dest = tmp_path / "f.mp4"
    saved_segments(server, dest, done=1_000_000)
    html_head = {"Content-Type": "text/html", "Accept-Ranges": "bytes", "Content-Length": size}
    server.answers = [(200, html_head, b"")]
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert server.ranges == ["bytes=0-0", f"bytes=1000000-{size - 1}"]


@pytest.mark.parametrize(
    ("age", "date", "stated"),
    [(0, True, False), (4, True, False), (60, True, True), (0, False, True)],
)
def test_the_time_of_the_answer_is_not_a_version(age, date, stated):
    now = time.time()
    headers = {"Last-Modified": formatdate(now - age, usegmt=True)}
    if date:
        headers["Date"] = formatdate(now, usegmt=True)
    assert bool(segmented.stated_last_modified(headers)) is stated


def test_resolving_ignores_the_time_of_the_answer(server):
    server.headers = {"Last-Modified": formatdate(usegmt=True)}
    result = direct_extractor().resolve(f"http://127.0.0.1:{server.server_port}/f.csv")
    assert result.files[0].meta["last_modified"] is None


@pytest.fixture
def check(server):
    """asks the server about a file that was saved with the ETag "old"."""
    notes = []

    def make(total=size):
        found = segmented.version_check(
            requests.Session(), f"http://127.0.0.1:{server.server_port}/f.bin", "f.bin",
            part_info(total, '"old"'), headers=None, timeout=5, cancel=None,
            on_wait=notes.append,
        )  # fmt: skip
        found.notes = notes
        return found

    return make


busy_answer = (429, {"Retry-After": "0"}, b"slow down")


def test_version_check_goes_on_after_refusals(server, check):
    server.etag = '"new"'

    def refuse_every_third():
        if len(server.ranges) % 3 == 0:
            server.answers.append(busy_answer)

    server.on_get = refuse_every_third
    asked = check()
    assert asked.is_replaced() is True
    assert len(server.ranges) == 16 + 7
    assert asked.notes == ["HTTP 429: the host asked to wait 0 seconds before retrying"] * 7


def test_version_check_keeps_its_count_when_it_gives_up(server, check):
    server.etag = '"new"'
    server.on_get = lambda: len(server.ranges) == 10 and server.answers.extend([busy_answer] * 9)
    asked = check()
    assert asked.is_replaced() is None
    server.ranges.clear()
    server.on_get = None
    assert asked.is_replaced() is True
    assert len(server.ranges) == 16 - 9


@pytest.mark.parametrize("status", [403, 404])
def test_version_check_stops_when_denied(server, check, status):
    server.answers = [(status, {}, b"no")] * 5
    asked = check()
    assert asked.is_replaced() is None
    assert (asked.denied, len(server.answers)) == (status, 4)


def test_version_check_does_not_count_error_texts(server, check):
    text = {"Content-Type": "text/plain", "ETag": '"e"'}
    server.answers = [(200, text, b"link expired")] * 50
    assert check().is_replaced() is None


@pytest.mark.parametrize("longer", [0, 1000])
def test_labels_that_never_repeat_mean_nothing(server, check, longer):
    server.data += bytes(longer)

    def new_etag():
        server.etag = f'"{len(server.ranges)}"'

    server.on_get = new_etag
    asked = check()
    assert asked.is_replaced() is bool(longer)
    assert asked.saved.has_version is bool(longer)


# --- multi-connection answers ---


text_error = (200, {"Content-Type": "text/plain", "ETag": '"e"'}, b"too many connections")


@pytest.mark.parametrize("answer", [json_error, text_error], ids=["json", "text"])
def test_error_text_is_not_written_into_a_segment(server, tmp_path, answer):
    dest = tmp_path / "f.mp4"
    armed = [True]

    def first_get():
        if armed:
            armed.clear()
            server.answers.append(answer)
        else:
            time.sleep(0.2)  # the error comes before any part of the file

    server.on_get = first_get
    fetch(server, dest, connections=4)
    assert dest.read_bytes() == server.data
    assert None not in server.ranges, "went on with several connections"


@pytest.mark.parametrize("changes", [1, 100])
def test_file_replaced_during_the_download_is_not_mixed(server, tmp_path, changes):
    dest = tmp_path / "f.mp4"
    server.etag = '"v0"'
    lock, seen = threading.Lock(), []

    def replace_at_third():
        with lock:
            seen.append(1)
            if len(seen) % 3 == 0 and len(seen) <= 3 * changes and len(seen) < 12:
                server.data, server.etag = os.urandom(size), f'"v{len(seen)}"'

    server.on_get = replace_at_third
    fetch(server, dest, connections=4, retries=6)
    assert dest.read_bytes() == server.data
    assert files(tmp_path) == ["f.mp4"]


@pytest.mark.parametrize("connections", [1, 4])
@pytest.mark.parametrize("name", ["f.tar.gz", "f.tgz"])
def test_gz_file_labelled_as_compressed_is_stored_as_is(server, tmp_path, name, connections):
    dest = tmp_path / name
    server.data = gzip.compress(os.urandom(size))
    server.headers = {"Content-Encoding": "gzip"}
    fetch(server, dest, connections=connections, expected_size=len(server.data))
    assert dest.read_bytes() == server.data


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


def test_repair_finds_and_removes_aria2_leftovers(tmp_path):
    from udl.repair import scan_repair

    leftovers = ["v.mp4.aria2part", "v.mp4.aria2part.aria2"]
    for name in leftovers:
        (tmp_path / name).write_bytes(b"x")
    found = scan_repair(connect(tmp_path / "db" / "q.sqlite3"), output_dirs=[tmp_path]).issues
    partial = [i for i in found if i.kind == "partial"]
    assert [i.path for i in partial] == [str(tmp_path / leftovers[0])]
    assert cleanup_partial_files([partial[0].path])["errors"] == []
    assert files(tmp_path) == ["db"]


@pytest.mark.parametrize(
    ("chosen", "kept"),
    [
        ("v.mp4.aria2part", ["v.mp4.part", "v.mp4.part.udl-seg.json"]),
        ("v.mp4.part", ["v.mp4.aria2part", "v.mp4.aria2part.aria2"]),
    ],
)
def test_cleanup_leaves_the_other_engines_file(tmp_path, chosen, kept):
    for name in (
        "v.mp4.aria2part", "v.mp4.aria2part.aria2", "v.mp4.part",
        "v.mp4.part.udl-seg.json", "v.mp4.udl.segments.json",
    ):  # fmt: skip
        (tmp_path / name).touch()
    if chosen.endswith(".aria2part"):
        kept = [*kept, "v.mp4.udl.segments.json"]
    result = cleanup_partial_files([tmp_path / chosen])
    assert result["removed"] == [str(tmp_path / chosen)]
    assert files(tmp_path) == sorted(kept)
