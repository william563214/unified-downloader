"""what the built-in engine does with partial files, odd servers and retries."""

from __future__ import annotations

import gzip
import io
import json
import os
import random
import re
import threading
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from udl.download import http, segmented
from udl.download.http import download_file, download_item, download_options
from udl.download.partial import labels_of, part_info, save_part_info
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
                if value is not None:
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
        if start > min(end, len(data) - 1):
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
    monkeypatch.setattr(segmented, "clock_step", 0)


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
            labels=labels_of(etag, None),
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
        ((9, '"a"', "1 GMT"), (9, 'W/"a"', "2 GMT"), True),  # nodes differ in the date
        ((9, '"a"', "1 GMT"), (9, '"b"', "1 GMT"), False),  # copied with its old date
        ((9, '"a"', "1 GMT"), (9, None, "1 GMT"), True),
        ((9, '"a"', "1 GMT"), (9, '"b"', "2 GMT"), False),
        ((9, '"a"', None), (9, '"b"', None), False),
        ((9, None, "1 GMT"), (9, None, "2 GMT"), False),
        ((9, '"a"', None), (9, None, None), False),
        ((9, None, None), (9, None, None), True),
        ((9, '"a"', "1 GMT"), (8, '"a"', "1 GMT"), False),
        ((None, '"a"', None), (9, '"a"', None), True),
        ((None, None, None), (9, '"a"', None), False),
    ],
)
def test_same_version_rule(saved, answer, same):
    first, second = (part_info(total, labels_of(*labels)) for total, *labels in (saved, answer))
    assert first.matches(second) is same


@pytest.mark.parametrize(
    ("answers", "kept"),
    [
        ("AAA", "A"),
        ("ABA", "AB"),  # two nodes
        ("ABBB", "A"),  # replaced on the way: the next run must find out
        ("ABCABC", "ABC"),
        ("A" + "".join(map(chr, range(200, 300))), None),
    ],
)
def test_which_labels_are_written_down(answers, kept):
    info = part_info(9, ["A"])
    for label in answers:
        info.remember(part_info(9, [label]))
    if kept is None:
        assert len(info.labels) == 32
    else:
        assert "".join(info.labels) == kept


def test_new_etag_is_written_down_although_the_date_is_known():
    info = part_info(9, ['"a"', "1 GMT"])
    for tag in ('"a"', '"b"', '"a"'):
        info.remember(part_info(9, [tag, "1 GMT"]))
    assert info.labels == ['"a"', "1 GMT", '"b"']


def test_late_answer_from_before_a_replacement_changes_nothing(server, tmp_path):
    """the old version answers a request that was sent before the new one was seen."""
    dest = tmp_path / "f.bin"
    part = saved_segments(server, dest, done=1000, etag='"a"')
    old, half = server.data, size // 2
    state = segmented.load_state(segmented.state_path_for(part))
    state.segments = [
        segmented.segment(id=0, start=0, end=half - 1, current=1000),
        segmented.segment(id=1, start=half, end=size - 1, current=half),
    ]
    segmented.save_state(segmented.state_path_for(part), state)
    first_asked, new_seen = threading.Event(), threading.Event()

    def piece(data, tag, begin, end):
        headers = {
            "ETag": tag, "Content-Range": f"bytes {begin}-{end}/{size}",
            "Content-Length": end - begin + 1,
        }  # fmt: skip
        return 206, headers, data[begin : begin + 100_000]

    class reordering(handler):
        def reply(self, *, send_body):
            wanted = self.headers.get("Range") or ""
            if not send_body:
                super().reply(send_body=False)
            elif wanted.startswith("bytes=1000-") and not first_asked.is_set():
                first_asked.set()
                new_seen.wait(5)
                self.send(*piece(old, '"a"', 1000, half - 1))
            elif wanted.startswith(f"bytes={half}-") and not new_seen.is_set():
                first_asked.wait(5)
                self.send(*piece(new, '"b"', half, size - 1))
            else:
                self.send(503, {"Content-Length": 0}, b"")

        def send(self, status, headers, body):
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, str(value))
            self.end_headers()
            self.wfile.write(body)

    new = os.urandom(size)
    server.etag = '"a"'
    server.RequestHandlerClass = reordering
    remember = part_info.remember

    def note(info, other, *args):
        remember(info, other, *args)
        if other.labels == ['"b"']:
            new_seen.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(part_info, "remember", note)
        with pytest.raises(RuntimeError, match="503"):
            fetch(server, dest, connections=2)
    assert new_seen.is_set()
    assert segmented.load_state(segmented.state_path_for(part)).labels == ['"a"']

    server.RequestHandlerClass = handler
    server.data, server.etag = new, '"b"'
    fetch(server, dest, connections=2)
    assert dest.read_bytes() == new


def test_labels_without_use_stay_dropped():
    info = part_info(9, [])
    for label in "ABAB":
        info.remember(part_info(9, [label]))
    assert info.labels == []


@pytest.mark.parametrize("connections", [1, 4])
def test_state_files_of_older_versions_are_read(server, tmp_path, connections):
    dest = tmp_path / "f.bin"
    server.etag = 'W/"a"'
    old = {"total": size, "etag": '"a"', "last_modified": None}
    if connections == 1:
        drop_midway(server, dest)
        state = tmp_path / "f.bin.part.udl-part.json"
    else:
        saved_segments(server, dest, done=1_000_000)
        state = tmp_path / "f.bin.part.udl-seg.json"
        old = {**json.loads(state.read_text()), **old}
        del old["labels"]
    state.write_text(json.dumps(old))
    fetch(server, dest, connections=connections)
    assert dest.read_bytes() == server.data
    assert len(server.ranges) == 1 and server.ranges[0].startswith(("bytes=458752-", "bytes=1000"))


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


@pytest.mark.parametrize("connections", [1, 4])
@pytest.mark.parametrize("cached", [False, True])
def test_file_replaced_right_after_the_upload_is_not_mixed(server, tmp_path, connections, cached):
    # started within seconds of the upload, or a cache repeats the Date of then
    dest = tmp_path / "f.bin"
    now = time.time() - (3 * 86400 if cached else 0)
    server.headers = {"Last-Modified": formatdate(now - 2, usegmt=True)}
    if cached:
        server.headers["Date"] = formatdate(now, usegmt=True)
    cancel = threading.Event()
    if connections == 1:
        drop_midway(server, dest)
    else:
        server.drop_after = 100_000
        with pytest.raises(RuntimeError):
            fetch(server, dest, connections=4, retries=1, cancel=cancel)
        server.drop_after = None
    assert progress(dest)
    server.data = os.urandom(size)
    server.headers["Last-Modified"] = formatdate(now + 1, usegmt=True)
    fetch(server, dest, connections=connections)
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize("nodes", [2, 8, 20])
def test_file_replaced_behind_many_nodes_is_noticed(server, check, nodes):
    server.on_get = lambda: setattr(server, "etag", f'"new{random.randrange(nodes)}"')
    assert check()[0] is True


@pytest.fixture
def check(server):
    """asks the server about a file that was saved with the ETag "old"."""

    def make(total=size):
        saved, notes = part_info(total, ['"old"']), []
        session = requests.Session()
        url = f"http://127.0.0.1:{server.server_port}/f.bin"

        def ask(known):
            return segmented.ask_remote(session, url, "f.bin", known, headers=None, timeout=5)

        answer = segmented.is_replaced(ask, saved, part_info(), cancel=None, on_wait=notes.append)
        return answer, saved, notes

    return make


busy_answer = (429, {"Retry-After": "0"}, b"slow down")


def test_question_about_the_version_goes_on_after_refusals(server, check):
    server.etag = '"new"'

    def refuse_every_third():
        if len(server.ranges) % 3 == 0:
            server.answers.append(busy_answer)

    server.on_get = refuse_every_third
    replaced, _, notes = check()
    assert replaced is True
    assert len(server.ranges) == 17 + 8
    assert notes == ["HTTP 429: the host asked to wait 0 seconds before retrying"] * 8


def test_question_ends_when_the_saved_label_comes_back(server, check):
    server.on_get = lambda: setattr(server, "etag", '"new"' if len(server.ranges) < 5 else '"old"')
    replaced, saved, _ = check()
    assert replaced is False
    assert len(server.ranges) == 5
    assert saved.labels == ['"old"', '"new"']


@pytest.mark.parametrize(("status", "requests_sent"), [(403, 1), (404, 1), (503, 8)])
def test_question_without_an_answer_fails(server, check, status, requests_sent):
    server.status = status
    with pytest.raises(segmented.cannot_tell, match=str(status)):
        check()
    assert len(server.ranges) == requests_sent


def test_error_texts_do_not_answer_the_question(server, check):
    text = {"Content-Type": "text/plain", "ETag": '"e"'}
    server.answers = [(200, text, b"link expired")] * 50
    with pytest.raises(segmented.cannot_tell):
        check()


@pytest.mark.parametrize("longer", [0, 1000])
def test_labels_that_never_repeat_mean_nothing(server, check, longer):
    server.data += bytes(longer)
    server.on_get = lambda: setattr(server, "etag", f'"{len(server.ranges)}"')
    replaced, saved, _ = check()
    assert replaced is bool(longer)
    assert saved.labels == (['"old"'] if longer else [])
    assert len(server.ranges) == (16 if longer else 32)


@pytest.mark.parametrize("connections", [1, 4])
def test_file_that_became_smaller_starts_over(server, tmp_path, connections):
    # the only request that is left gets 416
    dest = tmp_path / "f.bin"
    if connections == 1:
        drop_midway(server, dest, at=22 * 65_536)
    else:
        saved_segments(server, dest, done=22 * 65_536)
    small = os.urandom(size * 9 // 10)
    server.on_get = lambda: setattr(server, "data", small)  # HEAD still had the old size
    fetch(server, dest, connections=connections, expected_size=size)
    assert dest.read_bytes() == small
    assert server.ranges[1] == "bytes=0-0", "asked at once"


@pytest.mark.parametrize("name", ["f.docx", "f.csv", "f.bin"])
@pytest.mark.parametrize("connections", [1, 4])
@pytest.mark.parametrize("kind", ["text/html", "application/json"])
def test_page_is_refused_when_head_says_size_zero(server, tmp_path, name, connections, kind):
    dest = tmp_path / name
    head = (200, {"Accept-Ranges": "bytes"}, b"")
    server.answers = [head] * (connections > 1)
    server.answers += [(200, {"Content-Type": kind}, b"<html>please log in</html>")] * 9
    with pytest.raises(RuntimeError, match="unexpected HTML or JSON"):
        fetch(server, dest, connections=connections, expected_size=0)
    assert not dest.exists()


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


@pytest.mark.parametrize("connections", [1, 4])
@pytest.mark.parametrize("changes", [1, 100])
def test_size_that_changes_during_the_download(server, tmp_path, changes, connections):
    dest = tmp_path / "f.mp4"
    lock, seen = threading.Lock(), []
    server.drop_after = 300_000

    def replace():
        with lock:
            seen.append(1)
            if len(seen) % 6 == 0 and len(seen) <= 6 * changes:
                server.data = os.urandom(size + len(seen))

    server.on_get = replace
    if changes == 1:
        fetch(server, dest, connections=connections, retries=20)
        assert dest.read_bytes() == server.data
        assert files(tmp_path) == ["f.mp4"]
    else:
        with pytest.raises(RuntimeError, match="size"):
            fetch(server, dest, connections=connections, retries=20)
        assert not dest.exists()
        assert len(seen) < 60


def test_file_that_keeps_growing_is_finished_by_one_connection(server, tmp_path):
    first, dest = server.data, tmp_path / "f.bin"

    def grow():
        # the first piece still has the size that HEAD gave, the others do not
        if not (server.ranges[-1] or "bytes=0-").startswith("bytes=0-"):
            time.sleep(0.1)
            server.data += b"x" * 1000

    server.on_get = grow
    fetch(server, dest, connections=4)
    got = dest.read_bytes()
    assert len(got) >= size
    assert got == (first + b"x" * len(got))[: len(got)]
    assert server.ranges[-1] is None, "went on with one connection"
    assert files(tmp_path) == ["f.bin"]


def test_short_answers_continue_as_long_as_they_bring_something(server, tmp_path):
    dest = tmp_path / "f.bin"
    server.etag = '"a"'
    drop_midway(server, dest)

    def limit():
        begin = int(server.ranges[-1].removeprefix("bytes=").rstrip("-"))
        body = server.data[begin : begin + 65_536]
        said = f"bytes {begin}-{begin + len(body) - 1}/{size}"
        server.answers.append((206, {"ETag": '"a"', "Content-Range": said}, body))

    server.on_get = limit
    fetch(server, dest)
    assert dest.read_bytes() == server.data
    assert len(server.ranges) == 16


def without_total(server, etag=None):
    """a Range answer says neither the size nor, without ``etag``, the version."""

    def answer():
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", server.ranges[-1] or "")
        if wanted is None or int(wanted[1]) >= len(server.data):
            return
        begin, end = int(wanted[1]), int(wanted[2] or len(server.data) - 1)
        said = {"Content-Range": f"bytes {begin}-{end}/*", **server.headers}
        if etag:
            said["ETag"] = etag()
        server.answers.append((206, said, server.data[begin : end + 1]))

    server.on_get = answer


def test_source_without_size_and_labels_continues_after_a_drop(server, tmp_path):
    without_total(server)
    server.sends_length = False
    # only a missing last chunk shows the lost connection
    body = b"%x\r\n%s\r\n" % (500_000, server.data[:500_000])

    class chunked(handler):
        protocol_version = "HTTP/1.1"

    server.RequestHandlerClass = chunked
    headers = {"Transfer-Encoding": "chunked", "Connection": "close", "Content-Length": None}
    server.headers = {"Connection": "close"}
    server.answers = [(200, headers, body)]
    dest = tmp_path / "f.bin"
    fetch(server, dest)
    assert dest.read_bytes() == server.data
    assert server.ranges == [None, "bytes=500000-"]


@pytest.mark.parametrize("kind", ["text/html", "application/json"])
def test_error_page_without_a_length_is_not_continued(server, tmp_path, kind):
    """the next answer is right, but the page is not the start of the file."""

    class chunked(handler):
        protocol_version = "HTTP/1.1"

    server.RequestHandlerClass = chunked
    server.headers = {"Connection": "close"}
    page = {"Content-Type": kind, "Transfer-Encoding": "chunked", "Connection": "close"}
    page["Content-Length"] = None
    server.answers = [(200, page, b"5\r\nlogin\r\n0\r\n\r\n")]
    dest = tmp_path / "f.bin"
    fetch(server, dest, expected_size=size)
    assert dest.read_bytes() == server.data


def test_saved_size_counts_when_the_answer_gives_none(server, tmp_path):
    """replaced by a smaller file while every answer has another ETag."""
    dest = tmp_path / "f.bin"
    server.etag = '"a"'
    drop_midway(server, dest)
    server.data, server.etag = os.urandom(size - 100_000), None
    without_total(server, etag=lambda: f'"{os.urandom(4).hex()}"')
    fetch(server, dest, expected_size=len(server.data))
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize("name", ["f.bin", "report.docx"])
def test_pieces_sent_as_html_without_a_total_are_the_file(server, tmp_path, name):
    server.headers = {"Content-Type": "text/html"}
    without_total(server)
    dest = tmp_path / name
    fetch(server, dest, connections=4, expected_size=size, accept_ranges=True)
    assert dest.read_bytes() == server.data
    assert None not in server.ranges


def test_new_size_from_head_counts_when_nothing_else_tells(server, tmp_path):
    dest = tmp_path / "f.bin"
    saved_segments(server, dest, done=size // 2)
    server.data = os.urandom(size + 1000)
    server.headers = {"Content-Type": "text/html"}
    without_total(server)
    fetch(server, dest, connections=4, expected_size=len(server.data), accept_ranges=True)
    assert dest.read_bytes() == server.data


@pytest.mark.parametrize(
    ("headers", "head_size", "refused"),
    [
        ({}, 0, True),  # chunked or compressed
        ({}, None, False),
        ({"Content-Range": "bytes 0-9/*"}, 0, False),
        ({"Content-Range": "bytes 0-9/*"}, 50, False),
    ],
)
def test_html_without_a_size(headers, head_size, refused):
    found = segmented.is_page_instead_of_file(
        {"Content-Type": "text/html", **headers},
        "report.docx", part_info(), expected_size=head_size, saved=None,
    )  # fmt: skip
    assert found is refused


@pytest.mark.parametrize("engine", ["segments", "one connection"])
def test_redirect_to_many_hosts_keeps_the_progress(server, tmp_path, engine):
    """every request to the link leads to another host, with a link that works 12 times."""
    links, used = iter(range(10**6)), {}

    class redirecting(handler):
        def reply(self, *, send_body):
            found = re.fullmatch(r"/host(\d)/(\d+)/f\.bin", self.path)
            if found is None:
                serial = next(links)
                self.send_response(302)
                self.send_header("Location", f"/host{serial % 4}/{serial}/f.bin")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            used[self.path] = used.get(self.path, 0) + 1
            if used[self.path] > 12:
                self.send_error(403)
                return
            # the labels of this host; the other threads may answer for another
            wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            begin, end = 0, size - 1
            if wanted:
                begin, end = int(wanted[1]), int(wanted[2] or end)
            self.send_response(206 if wanted else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", f'"host{found[1]}"')
            self.send_header("Content-Length", str(end - begin + 1))
            if wanted:
                self.send_header("Content-Range", f"bytes {begin}-{end}/{size}")
            self.end_headers()
            if send_body:
                server.ranges.append(self.headers.get("Range"))
                self.wfile.write(server.data[begin : end + 1])

    server.RequestHandlerClass = redirecting
    url = f"http://127.0.0.1:{server.server_port}/get/f.bin"
    site = direct_extractor()
    for host in range(4):
        # started on one host, continued on whichever comes next
        folder = tmp_path / str(host)
        folder.mkdir()
        dest = folder / "f.bin"
        etag = f'"host{(host + 1) % 4}"'
        if engine == "segments":
            saved_segments(server, dest, done=size // 2, etag=etag)
        else:
            part = tmp_path / str(host) / "f.bin.part"
            part.write_bytes(server.data[: size // 2])
            save_part_info(part, part_info(size, [etag]))
        server.ranges.clear()
        item = site.resolve(url)
        assert item.files[0].name == "f.bin"
        # what the history compares is the address at the end, as before
        assert "/host" in item.metadata.canonical_url
        assert site.download(item, folder)[0] == 1
        assert dest.read_bytes() == server.data
        pieces = [r for r in server.ranges if r != "bytes=0-0"]
        assert min(int(r[6:].split("-")[0]) for r in pieces) == size // 2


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


def limit_answers(server, *, content_type, total="*", etag=None):
    """at most a twentieth of the file in one 206; a whole 200 is lost after a third."""

    class limiting(handler):
        def reply(self, *, send_body):
            wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            begin, end = 0, size
            if wanted:
                begin = int(wanted[1])
                end = min(size, begin + size // 20)
            self.send_response(206 if wanted else 200)
            self.send_header("Content-Length", str(end - begin))
            if content_type:
                self.send_header("Content-Type", content_type)
            if etag:
                self.send_header("ETag", etag)
            if wanted:
                self.send_header("Content-Range", f"bytes {begin}-{end - 1}/{total}")
            self.end_headers()
            if send_body:
                server.ranges.append(self.headers.get("Range"))
                assert len(server.ranges) < 100, "does not stop"
                self.wfile.write(server.data[begin : end if wanted else size // 3])

    server.RequestHandlerClass = limiting


@pytest.mark.parametrize("content_type", ["text/plain", None])
@pytest.mark.parametrize("retries", [3, 4])
def test_short_answers_that_look_like_an_error_text_do_not_repeat_forever(
    server, tmp_path, content_type, retries
):
    limit_answers(server, content_type=content_type)
    cancel = threading.Event()
    stop = threading.Timer(20, cancel.set)
    stop.start()
    try:
        # which one depends on the answer that came last
        reason = "Connection broken: .* bytes read|size mismatch: got .* expected"
        with pytest.raises(RuntimeError, match=rf"failed to download f\.bin: .*({reason})"):
            fetch(server, tmp_path / "f.bin", cancel=cancel, retries=retries)
    finally:
        stop.cancel()
    assert len(server.ranges) == retries
    assert not (tmp_path / "f.bin").exists()


@pytest.mark.parametrize(
    "answer",
    [
        {"content_type": "text/plain", "total": size},
        {"content_type": "text/plain", "etag": '"a"'},
        {"content_type": "application/octet-stream"},
    ],
)
def test_short_answers_finish_in_one_run(server, tmp_path, answer):
    limit_answers(server, **answer)
    dest = tmp_path / "f.bin"
    assert fetch(server, dest) == dest
    assert dest.read_bytes() == server.data
    assert server.ranges.count(None) == 1  # nothing was fetched again
