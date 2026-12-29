"""every server quirk, combined with everything that can go wrong on the way.

Each cell runs a real download against a local server and checks that

* a download that says it is done has the right content,
* one that fails keeps the bytes it had,
* the next run on a healthy server finishes and fetches only the rest.

``UDL_MATRIX_REPORT=<file>`` writes the outcome of every cell as JSON.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from types import SimpleNamespace

import pytest

from udl.download import http, segmented
from udl.download.http import download_file, download_item, download_options

# --- the servers ---

servers = {
    "normal": {},
    "no Range": {"ranges": False},
    "refuses HEAD": {"head": False},
    "HEAD size too small": {"head_size": 0.5},
    "HEAD size too big": {"head_size": 3},
    "HEAD size 0": {"head_size": 0},
    "no length": {"length": False},
    "no length, no Range": {"length": False, "head_size": 1, "ranges": False, "version": ""},
    "gzip": {"gzip": True, "ranges": False, "version": ""},
    "206 without total": {"content_range": "star"},
    "206 without total, no version": {"content_range": "star", "version": ""},
    "206 without Content-Range": {"content_range": None},
    "ETag differs by node": {"version": "EL", "node": "E"},
    "ETag differs, no date": {"version": "E", "node": "E"},
    "date differs by node": {"version": "L", "node": "L"},
    "W/ on HEAD only": {"version": "E", "weak_head": True},
    "no version": {"version": ""},
}
# neither the size nor the version of the file can be seen while it is downloaded
tells_nothing = "206 without total, no version"
cannot_resume = {"no Range", "no length, no Range", "gzip"}

# --- what goes wrong ---

page = b"<html>please log in</html>"
error = b'{"error":"link expired"}'
json_type = {"Content-Type": "application/json"}
answers = {
    "403": (403, {}, b"no"),
    "404": (404, {}, b"no"),
    "416": (416, {}, b""),
    "429": (429, {}, b"slow down"),
    "500": (500, {}, b"oops"),
    "503": (503, {}, b"busy"),
    "HTML": (200, {"Content-Type": "text/html"}, page),
    "JSON": (200, json_type, error),
    "JSON with ETag": (200, {**json_type, "ETag": 'W/"18-abc"'}, error),
    "disconnect": None,
}
troubles = ["none", *answers, "pause", "new version"]
pages = ("HTML", "JSON", "JSON with ETag")
gives_up_at_once = {"403", "404"}

# start: from the first request; midway: once half was sent; resume: after a pause,
# until the run ends; blip: after a pause, for two requests
moments = ["start", "midway", "resume", "blip"]


def makes_sense(trouble, moment):
    if trouble == "none":
        return moment in ("start", "resume")
    if trouble == "pause":
        return moment == "midway"
    if trouble == "new version":
        return moment in ("midway", "resume")
    return True


class remote:
    """one file on one server."""

    def __init__(self, data, *, ranges=True, head=True, head_size=None, length=True, gzip=False,
                 content_range="full", version="EL", node="", weak_head=False):  # fmt: skip
        self.data, self.ranges, self.head, self.head_size = data, ranges, head, head_size
        self.length, self.gzip, self.content_range = length, gzip, content_range
        self.version, self.node, self.weak_head = version, node, weak_head
        self.release, self.requests, self.saved = 1, 0, 0
        self.lock = threading.Lock()
        self.trouble, self.trouble_left = None, 0
        # until the client has half of the file, no answer is sent completely
        self.at_half, self.cut = None, threading.Event()

    def labels(self, *, head):
        node = self.requests % 2
        found = {}
        if "E" in self.version:
            tag = f'"v{self.release}{node if "E" in self.node else ""}"'
            found["ETag"] = f"W/{tag}" if head and self.weak_head else tag
        if "L" in self.version:
            second = self.release * 2 + (node if "L" in self.node else 0)
            found["Last-Modified"] = f"Mon, 01 Jan 2024 00:00:{second:02} GMT"
        return found

    def stated_size(self):
        if self.head_size is not None:
            return int(len(self.data) * self.head_size)
        return len(self.data) if self.length else None

    def take_trouble(self):
        with self.lock:
            self.requests += 1
            if self.trouble is None or self.trouble_left <= 0:
                return None
            self.trouble_left -= 1
            return self.trouble

    def client_saved(self, count):
        """called for every piece that the client is about to write."""
        with self.lock:
            self.saved += count
            if self.at_half and self.saved >= len(self.data) // 2:
                self.at_half()
                self.at_half = None
                self.cut.set()


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *_args):
        pass

    def do_HEAD(self):
        self.reply(head=True)

    def do_GET(self):
        self.reply(head=False)

    def reply(self, *, head):
        self.close_connection = True
        cell = self.server.cells[self.path.split("/")[1]]
        trouble = cell.take_trouble()
        if trouble == "disconnect":
            return
        if trouble is not None:
            status, headers, body = answers[trouble]
            self.start(status, {**headers, "Content-Length": len(body)})
            if not head:
                self.wfile.write(body)
            return
        if head and not cell.head:
            self.start(405, {"Content-Length": 0})
            return
        headers = {"Content-Type": "application/octet-stream", **cell.labels(head=head)}
        if cell.ranges or cell.head_size is not None:
            headers["Accept-Ranges"] = "bytes"
        if head:
            size = cell.stated_size()
            self.start(200, headers if size is None else {**headers, "Content-Length": size})
            return
        data, total, status = cell.data, len(cell.data), 200
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if wanted and cell.ranges:
            begin, end = int(wanted[1]), min(int(wanted[2] or total), total - 1)
            if begin >= total:
                self.start(416, {"Content-Length": 0})
                return
            data, status = data[begin : end + 1], 206
            if cell.content_range:
                shown = total if cell.content_range == "full" else "*"
                headers["Content-Range"] = f"bytes {begin}-{end}/{shown}"
        if cell.gzip:
            data = gzip.compress(data, 1)
            headers["Content-Encoding"] = "gzip"
        chunked = status == 200 and not cell.length
        headers |= {"Transfer-Encoding": "chunked"} if chunked else {"Content-Length": len(data)}
        self.start(status, headers)
        step, armed = max(64, total // 32), cell.at_half is not None
        for at in range(0, len(data), step):
            piece = data[at : at + step]
            if armed and (at + step >= len(data) or cell.cut.is_set()):
                cell.cut.wait(5)
                return
            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece) if chunked else piece)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def start(self, status, headers):
        self.send_response(status)
        for name, value in {**headers, "Connection": "close"}.items():
            self.send_header(name, str(value))
        self.end_headers()


class quiet_server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, *_args):
        pass  # clients that hang up are part of the test


# --- one cell ---


class counter:
    """in the place of a speed limiter: sees every byte that is saved."""

    def __init__(self, cell):
        self.saved, self.lock, self.cell = 0, threading.Lock(), cell

    def acquire(self, count):
        with self.lock:
            self.saved += count
        self.cell.client_saved(count)


def progress(dest):
    """bytes that the next run can continue from."""
    part = dest.with_name(dest.name + ".part")
    segments = dest.with_name(part.name + ".udl-seg.json")
    if not part.is_file():
        return 0
    if segments.is_file():
        found = json.loads(segments.read_text())["segments"]
        return sum(min(s["current"], s["end"] + 1) - s["start"] for s in found)
    return part.stat().st_size


def run(base, cell, dest, connections):
    """returns the error text, or None when done, and the number of saved bytes."""
    cancel, count = threading.Event(), counter(cell)
    cell.cancel = cancel
    resolved = {"expected_size": cell.stated_size() if cell.head else len(cell.data)}
    if cell.trouble in pages and cell.moment == "resume" and not cell.gzip:
        # the link was looked up again, with the same answer. (Compressed downloads
        # keep nothing to compare with; there an error looks like a new file.)
        resolved = {"expected_size": len(answers[cell.trouble][2])}
    opts = download_options(
        output_dir=dest.parent, retries=5, segmented=True, connections=connections,
        per_host_connections=connections, cancel=cancel, chunk_size=64,
        aria2_enabled=False, timeout=10,
    )  # fmt: skip
    opts._job_limiter = count
    item = download_item(
        url=f"{base}/{dest.parent.name}/f.bin", dest=dest, file_id="f", name=dest.name,
        accept_ranges=cell.ranges or None, **resolved,
    )  # fmt: skip
    try:
        download_file(item, opts, job_id="j")
    except InterruptedError:
        return "paused", count.saved
    except Exception as exc:  # noqa: BLE001
        return str(exc) or repr(exc), count.saved
    return None, count.saved


def play(base, cells, folder, key):
    """returns the outcome of the troubled run and a list of broken promises."""
    server, trouble, moment, connections, size = key
    cell = remote(os.urandom(size), **servers[server])
    cell.moment = moment
    folder.mkdir()
    cells[folder.name] = cell
    dest, wrong = folder / "f.bin", []
    resumes = server not in cannot_resume

    def begin_trouble():
        if trouble == "pause":
            cell.cancel.set()
        elif trouble == "new version":
            # without version info only another size can show it
            longer = 0 if cell.version else size // 10
            cell.data, cell.release = os.urandom(size + longer), 2
        elif trouble != "none":
            cell.trouble = trouble
            cell.trouble_left = 2 if moment == "blip" else 10**9

    def checked_run(name, *, must_finish, only_the_rest):
        before = progress(dest)
        failure, saved = run(base, cell, dest, connections)
        if failure is None:
            if cannot_tell:
                return None
            if dest.read_bytes() != cell.data:
                wrong.append(f"{name}: says done but the content is wrong")
            # splitting a segment may fetch the chunk that is on its way twice
            twice = 64 * connections if connections > 1 and size > 1_000 else 0
            if only_the_rest and saved > size - before + twice:
                wrong.append(f"{name}: saved {saved} bytes, {size - before} were missing")
        else:
            if dest.exists():
                wrong.append(f"{name}: failed but left a file")
            if must_finish:
                wrong.append(f"{name}: {failure}")
            if only_the_rest and progress(dest) < before:
                wrong.append(f"{name}: progress went from {before} to {progress(dest)}")
        return failure

    if moment in ("resume", "blip"):
        cell.at_half = lambda: cell.cancel.set()
        run(base, cell, dest, connections)
        cell.cut.clear()
        if resumes and not progress(dest):
            wrong.append("pause: nothing was kept")
    if moment == "midway":
        cell.at_half = begin_trouble
    else:
        begin_trouble()
    cell.saved = 0

    replaced = trouble == "new version"
    # an error page is saved when nothing is known about the file and its name says
    # nothing either; a replaced file is mixed when the server gives no hint at all
    cannot_tell = (
        moment == "start" and trouble in pages and server in ("HEAD size 0", "no length")
    ) or (server == tells_nothing and replaced and moment == "midway" and connections == 8)
    failure = checked_run(
        "troubled run",
        must_finish=trouble == "none" or (moment == "blip" and trouble not in gives_up_at_once),
        only_the_rest=resumes and not replaced,
    )
    if moment == "midway" and failure and resumes and not replaced and not progress(dest):
        wrong.append("troubled run: nothing was kept")
    if failure:
        cell.trouble, cell.at_half = None, None
        # a new size without version info could also be an error text
        unclear = replaced and not cell.version and (not resumes or server == tells_nothing)
        last = checked_run(
            "next run", must_finish=not unclear, only_the_rest=resumes and not replaced
        )
        if last and "remove f.bin.part" not in last:
            wrong.append(f"next run: no advice in {last!r}")
    del cells[folder.name]
    if failure is None:
        return "cannot tell" if cannot_tell else "done", wrong
    return "failed, kept" if resumes else "failed", wrong


# --- the table ---


@pytest.fixture(scope="module")
def base_url():
    srv = quiet_server(("127.0.0.1", 0), handler)
    srv.cells = {}
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", srv.cells
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def no_waiting(monkeypatch):
    """no backoff, small segments, and no limits shared between the cells."""
    tuner = SimpleNamespace(
        configure=lambda *_a, **_k: None,
        suggest=lambda *_a, ceiling, **_k: ceiling,
        record_pressure=lambda *_a: 8,
        record_success=lambda *_a: 8,
    )
    clock = SimpleNamespace(
        sleep=lambda _s: time.sleep(0.002), perf_counter=time.perf_counter, time=time.time
    )
    for module in (http, segmented):
        monkeypatch.setattr(module, "retry_delay", lambda *_a, **_k: 0)
        monkeypatch.setattr(module, "global_tuner", lambda: tuner)
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(segmented, "min_segment_bytes", 256)


report: dict[str, str] = {}


@pytest.mark.parametrize("server", servers)
def test_no_combination_loses_or_mixes_data(server, base_url, no_waiting, tmp_path):
    keys = [
        (server, trouble, moment, connections, size)
        for trouble, moment, connections, size in product(
            troubles, moments, (1, 8), (1_000, 16_000)
        )
        if makes_sense(trouble, moment)
    ]
    base, cells = base_url
    number = list(servers).index(server)
    with ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(
                lambda job: play(base, cells, tmp_path / f"{number}-{job[0]}", job[1]),
                enumerate(keys),
            )
        )
    broken = [
        f"{key[1:]}: {problem}"
        for key, (_, wrong) in zip(keys, results, strict=True)
        for problem in wrong
    ]
    if target := os.environ.get("UDL_MATRIX_REPORT"):
        for key, (outcome, wrong) in zip(keys, results, strict=True):
            report[json.dumps(key)] = "; ".join([outcome, *wrong])
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=0)
    kinds = Counter(b.partition(": ")[2][:60] for b in broken)
    assert not broken, "\n".join([f"{len(broken)} of {len(keys)}", str(kinds), *broken[:40]])
