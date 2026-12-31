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
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest

from udl.download import http, segmented
from udl.download.http import download_file, download_item, download_options
from udl.extractors.direct import direct_extractor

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
    "date of now": {"version": "L", "node": "now"},
    "date of now, no Date": {"version": "L", "node": "now", "date": None},
    "date of now, wrong time zone": {"version": "L", "node": "now + 8 h"},
    "ETag of now": {"version": "E", "node": "second"},
    "new ETag every time": {"version": "E", "node": "random"},
    "206 without total, new ETag": {"content_range": "star", "version": "E", "node": "random"},
    "206 without Content-Range, new ETag": {
        "content_range": None, "version": "E", "node": "random",
    },
    "short 206 without total, new ETag": {
        "content_range": "star", "version": "E", "node": "random", "at_most": 3,
    },
    "short answers": {"at_most": 12},
    "HTML type, no total": {"content_range": "star", "version": "", "kind": "text/html"},
    "HTML type, no total, four nodes": {
        "content_range": "star", "version": "E", "node": "E", "nodes": 4, "kind": "text/html",
    },
    "no size, no version": {"length": False, "content_range": "star", "version": ""},
    "new ETag, same date": {"node": "same date"},
    "redirect to four hosts": {"version": "E", "node": "E", "nodes": 4, "redirects": True},
    "keeps growing": {"version": "", "grows": True},
    "just uploaded": {"version": "L", "node": "uploaded"},
    "just uploaded, old Date": {"version": "L", "node": "uploaded", "date": "uploaded"},
    "limit with 503": {"limit": "503"},
    "limit with 429": {"limit": "429"},
    "limit, two nodes": {"limit": "503", "version": "E", "node": "E"},
    "limit, four nodes": {"limit": "503", "version": "E", "node": "E", "nodes": 4},
}
# neither the size nor the version of the file can be seen while it is downloaded
tells_nothing = {"206 without total, no version", "HTML type, no total", "no size, no version"}
# other servers with the same answers to an error are enough
few_answers = ("416", "503", "JSON with ETag")
only_other_labels = {
    "date of now", "date of now, no Date", "date of now, wrong time zone", "ETag of now",
    "206 without total, new ETag", "206 without Content-Range, new ETag",
    "short 206 without total, new ETag", "just uploaded", "just uploaded, old Date",
    "limit, four nodes", "short answers", "HTML type, no total",
    "HTML type, no total, four nodes", "no size, no version", "new ETag, same date",
    "redirect to four hosts",
}  # fmt: skip
cannot_resume = {
    "no Range", "no length, no Range", "gzip", "no size, no version", "keeps growing",
}  # fmt: skip

# --- what goes wrong ---

page = b"<html>please log in</html>"
error = b'{"error":"link expired"}'
json_type = {"Content-Type": "application/json"}
answers = {
    "403": (403, {}, b"no"),
    "404": (404, {}, b"no"),
    "416": (416, {}, b""),
    "429": (429, {"Retry-After": "5"}, b"slow down"),
    "500": (500, {}, b"oops"),
    "503": (503, {}, b"busy"),
    "HTML": (200, {"Content-Type": "text/html"}, page),
    "JSON": (200, json_type, error),
    "JSON with ETag": (200, {**json_type, "ETag": 'W/"18-abc"'}, error),
    "text with ETag": (200, {"Content-Type": "text/plain", "ETag": '"18-abc"'}, b"link expired"),
    "no type, with ETag": (200, {"ETag": '"18-abc"'}, b"link expired"),
    "HTML, chunked": (200, {"Content-Type": "text/html", "Transfer-Encoding": "chunked"}, page),
    "HTML, gzip": (200, {"Content-Type": "text/html", "Content-Encoding": "gzip"}, page),
    "JSON, chunked": (200, {**json_type, "Transfer-Encoding": "chunked"}, error),
    "JSON, gzip": (200, {**json_type, "Content-Encoding": "gzip"}, error),
    "disconnect": None,
    "earlier part": None,  # a Range request gets bytes from another place
    "later part": None,
}
other_parts = ("earlier part", "later part")
troubles = [
    "none", *answers, "pause", "new version", "new version, pause", "smaller version", "drops",
]  # fmt: skip
without_length = ("HTML, chunked", "HTML, gzip", "JSON, chunked", "JSON, gzip")
pages = (
    "HTML", "JSON", "JSON with ETag", "text with ETag", "no type, with ETag", *without_length,
)  # fmt: skip
gives_up_at_once = {"403", "404"}

# drops: every connection is lost after a third of what was asked for, more or less
# start: from the first request; midway: once half was sent; resume: after a pause,
# until the run ends; blip: after a pause, for two requests
moments = ["start", "midway", "resume", "blip"]


def makes_sense(server, trouble, moment):
    if server == "keeps growing":
        return trouble == "none"
    if trouble in without_length and server not in ("normal", "HEAD size 0", "no length"):
        return False
    if trouble == "smaller version":
        # one connection sees the new size only at the end
        return moment == "resume" and servers[server].get("content_range", 0) in (0, "star")
    if server in only_other_labels and trouble in answers and trouble not in few_answers:
        return False
    if trouble == "new version, pause":
        # only a server with one lasting label shows it afterwards
        quirks = servers[server]
        lasting = quirks.get("version") != "" and quirks.get("node", "uploaded") == "uploaded"
        return moment == "midway" and lasting and server not in cannot_resume
    if trouble == "none":
        return moment in ("start", "resume")
    if trouble == "pause":
        return moment == "midway"
    if trouble == "new version":
        return moment in ("midway", "resume")
    if trouble == "drops":
        return moment in ("start", "resume")
    return True


class fake_clock:
    """the time of both sides; waiting only moves it on."""

    def __init__(self):
        self.ahead, self.lock = 0.0, threading.Lock()

    def time(self):
        return time.time() + self.ahead

    def wait(self, seconds, cancel=None):
        with self.lock:
            self.ahead += seconds
        if cancel is not None and cancel.is_set():
            raise InterruptedError("cancelled")


clock = fake_clock()


class remote:
    """one file on one server."""

    def __init__(self, data, *, ranges=True, head=True, head_size=None, length=True, gzip=False,
                 content_range="full", version="EL", node="", weak_head=False,
                 limit=None, nodes=2, date="now", at_most=None,
                 kind="application/octet-stream", redirects=False, grows=False):  # fmt: skip
        self.data, self.ranges, self.head, self.head_size = data, ranges, head, head_size
        self.length, self.gzip, self.content_range = length, gzip, content_range
        self.version, self.node, self.weak_head = version, node, weak_head
        # at_most: a third of the file, for example, in one answer
        self.nodes, self.date, self.at_most, self.born = nodes, date, at_most, clock.time()
        self.kind, self.redirects, self.grows = kind, redirects, grows
        self.release, self.requests, self.saved, self.saved_at_head = 1, 0, 0, 0
        # after five answers one is refused; the wait after it gives two more
        self.limit, self.left = limit, 5
        self.drop_after, self.hosts_used = None, 0
        self.lock = threading.Lock()
        self.trouble, self.trouble_left = None, 0
        # until the client has half of the file, no answer is sent completely
        self.at_half, self.cut, self.half = None, threading.Event(), len(data) // 2

    def labels(self, *, head, host=None):
        node = self.requests % self.nodes if host is None else host
        found = {}
        if "E" in self.version:
            tag = f'"v{self.release}{node if self.node == "E" else ""}"'
            if self.node == "random":
                tag = f'"{os.urandom(8).hex()}"'
            elif self.node == "second":
                tag = f'"{int(clock.time())}"'
            found["ETag"] = f"W/{tag}" if head and self.weak_head else tag
        if "L" in self.version:
            release = 1 if self.node == "same date" else self.release
            second = release * 2 + (node if self.node == "L" else 0)
            found["Last-Modified"] = f"Mon, 01 Jan 2024 00:00:{second:02} GMT"
            if self.node.startswith("now"):
                zone = 8 * 3600 if self.node == "now + 8 h" else 0
                found["Last-Modified"] = formatdate(clock.time() + zone, usegmt=True)
            elif self.node == "uploaded":
                found["Last-Modified"] = formatdate(self.born + self.release, usegmt=True)
        return found

    def stated_size(self):
        if self.head_size is not None:
            return int(len(self.data) * self.head_size)
        return len(self.data) if self.length else None

    def take_trouble(self):
        with self.lock:
            self.requests += 1
            if self.trouble is None or self.trouble_left <= 0:
                if self.limit is None:
                    return None
                self.left -= 1
                if self.left >= 0:
                    return None
                self.left = 2
                return self.limit
            self.trouble_left -= 1
            return self.trouble

    def grow(self, head, wanted):
        """only the first piece still has the size that HEAD gave."""
        if head:
            self.saved_at_head = self.saved
        elif not wanted.startswith("bytes=0-"):
            until = time.monotonic() + 0.3
            while wanted and self.saved == self.saved_at_head and time.monotonic() < until:
                time.sleep(0.001)
            with self.lock:
                self.data += os.urandom(20)

    def client_saved(self, count):
        """called for every piece that the client is about to write."""
        with self.lock:
            self.saved += count
            if self.at_half and self.saved >= self.half:
                call, self.at_half = self.at_half, None
                call()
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
        host = re.search(r"/host(\d+)/", self.path)
        if cell.redirects and not host:
            with cell.lock:
                cell.hosts_used += 1
                name = f"host{cell.hosts_used % cell.nodes}"
            place = self.path.replace("/f.bin", f"/{name}/f.bin")
            self.start(302, {"Content-Length": 0, "Location": place})
            return
        trouble = cell.take_trouble()
        if cell.grows:
            cell.grow(head, self.headers.get("Range") or "")
        if trouble == "disconnect":
            return
        if trouble in other_parts:
            if self.headers.get("Range") in (None, "bytes=0-0"):
                trouble = None
        elif trouble is not None:
            status, headers, body = answers[trouble]
            if "Content-Encoding" in headers:
                body = gzip.compress(body)  # its length is that of the compressed bytes
            if "Transfer-Encoding" in headers:
                body = b"%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
            else:
                headers = {**headers, "Content-Length": len(body)}
            self.start(status, headers)
            if not head:
                self.wfile.write(body)
            return
        if head and not cell.head:
            self.start(405, {"Content-Length": 0})
            return
        labels = cell.labels(head=head, host=int(host[1]) if host else None)
        headers = {"Content-Type": cell.kind, **labels}
        if cell.ranges or cell.head_size is not None:
            headers["Accept-Ranges"] = "bytes"
        if head:
            size = cell.stated_size()
            self.start(200, headers if size is None else {**headers, "Content-Length": size})
            return
        data, status, capped = cell.data, 200, False
        total = len(data)
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if wanted and cell.ranges:
            begin, end = int(wanted[1]), min(int(wanted[2] or total), total - 1)
            if cell.at_most and end > begin + total // cell.at_most:
                end, capped = begin + total // cell.at_most, True
            if begin >= total:
                self.start(416, {"Content-Length": 0})
                return
            if trouble in other_parts:
                earlier = trouble == "earlier part" and begin >= 100
                begin = begin - 100 if earlier else min(begin + 100, end)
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
        step = max(64, total // 32)
        armed = cell.at_half is not None and not cell.cut.is_set() and not capped
        for at in range(0, len(data), step):
            piece = data[at : at + step]
            if cell.drop_after and at >= cell.drop_after:
                return
            if armed and (at + step >= len(data) or cell.cut.is_set()):
                cell.cut.wait(5)
                return
            self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece) if chunked else piece)
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def start(self, status, headers):
        cell = self.server.cells.get(self.path.split("/")[1])
        self.send_response_only(status)
        if cell and cell.date:
            sent = clock.time() if cell.date == "now" else cell.born
            self.send_header("Date", formatdate(sent, usegmt=True))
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
    url = f"{base}/{dest.parent.name}/f.bin"
    asked_url = None
    if cell.redirects:
        found = direct_extractor().resolve(url).files[0]
        url, asked_url = found.url, found.meta["asked_url"]
    item = download_item(
        url=url, dest=dest, file_id="f", name=dest.name,
        accept_ranges=cell.ranges or None, asked_url=asked_url, **resolved,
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
    if not cell.length or cell.head_size is not None:
        parts = 1  # the size is not known first
    else:
        # segments have at least 256 bytes, see patch
        parts = max(1, min(connections, size // 256))
    resumes = server not in cannot_resume

    def begin_trouble():
        if trouble == "pause":
            cell.cancel.set()
        elif trouble == "new version":
            # without useful version info only another size can show it
            labelled = cell.version and cell.node in ("", "E", "L", "uploaded", "same date")
            # and during a download the labels are not looked at
            longer = 0 if labelled and moment == "resume" else size // 10
            cell.data, cell.release = os.urandom(size + longer), 2
        elif trouble == "smaller version":
            cell.data, cell.release = os.urandom(size * 5 // 6), 2
        elif trouble == "new version, pause":
            # the first half stays; the run stops after more of the new version
            cell.data, cell.release = os.urandom(size), 2
            cell.saved = 0
            cell.at_half, cell.half = cell.cancel.set, size // 5
        elif trouble == "drops":
            cell.drop_after = size // (3 * parts)
        elif trouble != "none":
            cell.trouble = trouble
            cell.trouble_left = 2 if moment == "blip" else 10**9

    def checked_run(name, *, must_finish, only_the_rest):
        before = progress(dest)
        failure, saved = run(base, cell, dest, connections)
        if failure is None:
            if cannot_tell:
                return None
            # what was appended after the last request does not belong to the answer
            whole = cell.data[: dest.stat().st_size] if cell.grows else cell.data
            if dest.read_bytes() != whole or (cell.grows and len(whole) < size):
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

    replaced = trouble.startswith("new version") or trouble == "smaller version"
    # an error page is saved when nothing is known about the file and its name says
    # nothing either; a replaced file is mixed when the answers do not give the size
    no_size = ("no length", "no size, no version")
    texts = pages if server in no_size else ("text with ETag", "no type, with ETag")
    cannot_tell = (
        moment == "start" and trouble in texts and server in ("HEAD size 0", *no_size)
    ) or (replaced and moment == "midway" and (cell.content_range != "full" or not cell.length))
    # one connection may start over when it gets bytes from another place
    starts_over = trouble in other_parts and parts == 1
    must_finish = trouble == "none" or (moment == "blip" and trouble not in gives_up_at_once)
    if trouble == "drops":
        must_finish = resumes or server == "no size, no version"
    if trouble == "new version" and moment == "resume":
        must_finish = bool(cell.version)
    failure = checked_run(
        "troubled run",
        must_finish=must_finish and not cell.limit,
        only_the_rest=resumes and not replaced and not starts_over,
    )
    if moment == "midway" and failure and resumes and not replaced and not progress(dest):
        wrong.append("troubled run: nothing was kept")
    if failure:
        cell.trouble, cell.at_half, cell.drop_after = None, None, None
        # a new size without version info could also be an error text
        unclear = replaced and not cell.version and (not resumes or server in tells_nothing)
        # and with type text/html another size could be a login page
        unclear = unclear or (replaced and cell.kind == "text/html")
        for tries_left in reversed(range(4 if cell.limit else 1)):
            last = checked_run(
                "next run",
                must_finish=not unclear and not tries_left,
                only_the_rest=resumes and not replaced,
            )
            if last is None:
                break
        if last and "remove f.bin.part" not in last:
            wrong.append(f"next run: no advice in {last!r}")
    del cells[folder.name]
    if failure and must_finish and cell.limit:
        return "needs another run", wrong
    if failure is None:
        return "cannot tell" if cannot_tell else "done", wrong
    return "failed, kept" if resumes else "failed", wrong


def play_fairly(base, cells, folder, key):
    """a limit may hit the same segment too often, but not in every run."""
    outcome, wrong = play(base, cells, folder, key)
    if outcome == "needs another run":
        again = [play(base, cells, folder.with_name(f"{folder.name}-{i}"), key) for i in range(4)]
        failed = 1 + sum(o == outcome for o, _ in again)
        wrong += [problem for _, found in again for problem in found]
        if failed > 4:
            wrong.append(f"troubled run: {failed} of 5 did not finish")
    return outcome, wrong


# --- the table ---


def patch():
    """no backoff, small segments, and no limits shared between the cells."""
    tuner = SimpleNamespace(
        configure=lambda *_a, **_k: None,
        suggest=lambda *_a, ceiling, **_k: ceiling,
        record_pressure=lambda *_a: 8,
        record_success=lambda *_a: 8,
    )
    quick = SimpleNamespace(sleep=lambda _s: time.sleep(0.002), perf_counter=time.perf_counter)
    for module in (http, segmented):
        module.retry_delay = lambda *_a, **_k: 0
        module.global_tuner = lambda: tuner
        module.time = quick
        module.wait_retry = clock.wait
    segmented.min_segment_bytes = 256


def play_all(server):
    """every cell of one server; runs in a process of its own."""
    patch()
    srv = quiet_server(("127.0.0.1", 0), handler)
    srv.cells = {}
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    keys = [
        (server, trouble, moment, connections, size)
        for trouble, moment, connections, size in product(
            troubles, moments, (1, 8), (1_000, 16_000)
        )
        if makes_sense(server, trouble, moment)
    ]
    with TemporaryDirectory() as folder, ThreadPoolExecutor(8) as pool:
        results = list(
            pool.map(
                lambda job: play_fairly(base, srv.cells, Path(folder, str(job[0])), job[1]),
                enumerate(keys),
            )
        )
    srv.shutdown()
    srv.server_close()
    return list(zip(keys, results, strict=True))


@pytest.fixture(scope="module")
def tables(request):
    cells = [i for i in request.session.items if i.module is request.module]
    names = [i.callspec.params["server"] for i in cells]
    # spawn: the test process has threads. The patches stay in these processes.
    workers = min(4, os.cpu_count() or 1)
    with ProcessPoolExecutor(workers, mp_context=get_context("spawn")) as pool:
        yield {name: pool.submit(play_all, name) for name in names}


report: dict[str, str] = {}


@pytest.mark.parametrize("server", servers)
def test_no_combination_loses_or_mixes_data(server, tables):
    table = tables[server].result(timeout=300)
    broken = [f"{key[1:]}: {problem}" for key, (_, wrong) in table for problem in wrong]
    if target := os.environ.get("UDL_MATRIX_REPORT"):
        for key, (outcome, wrong) in table:
            report[json.dumps(key)] = "; ".join([outcome, *wrong])
        with open(target, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=0)
    kinds = Counter(b.partition(": ")[2][:60] for b in broken)
    assert not broken, "\n".join([f"{len(broken)} of {len(table)}", str(kinds), *broken[:40]])
