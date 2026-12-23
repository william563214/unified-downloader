"""multi-connection downloads finish, resume, and restart when the file changed."""

from __future__ import annotations

import json
import multiprocessing
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from udl.download.segmented import download_file_segmented, state_path_for

size = 2_000_000


@pytest.fixture
def server():
    class handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_HEAD(self):
            self.reply(send_body=False)

        def do_GET(self):
            self.reply(send_body=True)

        def reply(self, *, send_body):
            srv = self.server
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            start, end = (int(match[1]), int(match[2])) if match else (0, size - 1)
            body = srv.data[start : end + 1]
            self.send_response(206 if match else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", srv.etag)
            self.send_header("Content-Length", str(len(body)))
            if match:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if not send_body:
                return
            srv.starts.append(start)
            if srv.drop_once and start == 0:
                srv.drop_once = False
                body = body[: len(body) // 2]  # connection closes early
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.data, srv.etag, srv.starts, srv.drop_once = os.urandom(size), '"v1"', [], False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def run_download(url, dest, cancelled):
    cancel = threading.Event()
    if cancelled:
        cancel.set()
    try:
        download_file_segmented(
            url=url,
            dest=dest,
            file_id="f",
            job_id="j",
            session=requests.Session(),
            connections=4,
            chunk_size=65536,
            cancel=cancel,
        )
    except InterruptedError:
        sys.exit(3)


def download(server, dest, *, cancelled=False):
    """run in a child process: stuck worker threads would keep pytest from exiting."""
    url = f"http://127.0.0.1:{server.server_port}/f.bin"
    child = multiprocessing.get_context("spawn").Process(
        target=run_download, args=(url, dest, cancelled)
    )
    child.start()
    child.join(20)
    if child.is_alive():
        child.kill()
        pytest.fail("download never finished")
    return child.exitcode


@pytest.mark.parametrize("drop_once", [False, True])
def test_completes_and_cleans_up(server, tmp_path, drop_once):
    server.drop_once = drop_once
    dest = tmp_path / "f.bin"
    assert download(server, dest) == 0
    assert dest.read_bytes() == server.data
    assert len(server.starts) >= 4
    assert [p.name for p in tmp_path.iterdir()] == ["f.bin"]


def interrupted(server, dest):
    """leave the state of a run that finished half of every segment."""
    part = dest.with_name("f.bin.part")
    quarter = size // 4
    segments, content = [], bytearray(size)
    for i in range(4):
        start = i * quarter
        current = start + quarter // 2
        content[start:current] = server.data[start:current]
        segments.append({"id": i, "start": start, "end": start + quarter - 1, "current": current})
    part.write_bytes(content)
    state_path_for(part).write_text(
        json.dumps(
            {
                "version": 1,
                "url": "",
                "total": size,
                "etag": server.etag,
                "last_modified": None,
                "segments": segments,
                "next_id": 4,
            }
        )
    )
    return [s["current"] for s in segments]


def test_resumes_where_it_stopped(server, tmp_path):
    dest = tmp_path / "f.bin"
    offsets = interrupted(server, dest)
    assert download(server, dest) == 0
    assert dest.read_bytes() == server.data
    assert sorted(server.starts)[:1] == offsets[:1]


def test_restarts_when_the_remote_file_changed(server, tmp_path):
    dest = tmp_path / "f.bin"
    interrupted(server, dest)
    server.data, server.etag = os.urandom(size), '"v2"'
    assert download(server, dest) == 0
    assert dest.read_bytes() == server.data


def test_cancel_stops_and_keeps_progress(server, tmp_path):
    dest = tmp_path / "f.bin"
    assert download(server, dest, cancelled=True) == 3
    assert not dest.exists()
    assert state_path_for(tmp_path / "f.bin.part").exists()
