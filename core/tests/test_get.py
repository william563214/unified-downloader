"""`udl get` from start to finish against a local server."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sqlite3
import struct
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from udl import cli


class quiet_handler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    (root / "clip.mp4").write_bytes(os.urandom(50_000))
    with zipfile.ZipFile(root / "pack.zip", "w") as zf:
        zf.writestr("初音.txt", "hello")
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(quiet_handler, directory=str(root))
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def get(tmp_path, capsys):
    config = tmp_path / "cfg.json"
    by_type = {"extension_rules": [{"extension": "mp4", "target_folder": "Video"}]}

    def run(url, *args, rules=by_type):
        config.write_text(json.dumps(rules))
        out = tmp_path / "out"
        argv = ["--db", str(tmp_path / "t.sqlite3"), "get", url, "-o", str(out), "--json"]
        code = cli.main([*argv, "--config", str(config), "--no-gallerydl", "--no-ytdlp", *args])
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
        return code, events, files

    return run


def test_file_is_saved_and_classified(site, get, tmp_path):
    root, base = site
    code, _events, files = get(f"{base}/clip.mp4")
    assert (code, files) == (0, ["Video/clip.mp4"])
    assert (tmp_path / "out/Video/clip.mp4").read_bytes() == (root / "clip.mp4").read_bytes()


def test_zip_is_verified_and_extracted(site, get):
    root, base = site
    digest = hashlib.sha256((root / "pack.zip").read_bytes()).hexdigest()
    code, events, files = get(f"{base}/pack.zip", "--sha256", digest, "--auto-extract")
    assert (code, files) == (0, ["pack.zip", "pack/初音.txt"])
    assert "extracted" in {e["ev"] for e in events}


def test_checksum_mismatch_fails_and_is_not_extracted(site, get):
    _root, base = site
    code, _events, files = get(f"{base}/pack.zip", "--sha256", "a" * 64, "--auto-extract")
    assert code != 0
    assert files == ["pack.zip"]


def test_second_download_is_skipped(site, get):
    _root, base = site
    assert get(f"{base}/clip.mp4")[0] == 0
    code, _events, files = get(f"{base}/clip.mp4", "--on-duplicate", "skip")
    assert (code, files) == (0, ["Video/clip.mp4"])


def test_new_copy_is_numbered_once(site, get):
    _root, base = site
    get(f"{base}/clip.mp4")
    code, _events, files = get(f"{base}/clip.mp4", "--on-duplicate", "rename")
    assert (code, files) == (0, ["Video/clip (1).mp4", "Video/clip.mp4"])


def test_rule_template_is_applied_once(site, get):
    _root, base = site
    rule = {
        "match": {"extensions": ["mp4"]},
        "action": {"type": "folder_and_template", "folder": "V", "template": "new-{name}.{ext}"},
    }
    for expected in (["V/new-clip.mp4"], ["V/new-clip (1).mp4", "V/new-clip.mp4"]):
        code, _events, files = get(
            f"{base}/clip.mp4", "--on-duplicate", "rename", rules={"rules": [rule]}
        )
        assert (code, files) == (0, expected)


def test_move_template_runs_after_the_download(site, get):
    _root, base = site
    code, _events, files = get(f"{base}/clip.mp4", rules={"move_template": "Moved/{name}.{ext}"})
    assert (code, files) == (0, ["Moved/clip.mp4"])


def test_zip_deleted_after_extraction_does_not_fail_the_job(site, get):
    _root, base = site
    code, events, files = get(
        f"{base}/pack.zip",
        "--auto-extract",
        "--extract-delete-zip",
        "--exec-cmd",
        "no-such-program {path}",
        rules={"move_template": "{title}.{ext}"},
    )
    assert (code, len(files)) == (0, 1)
    assert "error" not in {e["ev"] for e in events}


def test_checksum_after_extraction_and_deletion_still_counts(site, get):
    root, base = site
    args = ["--auto-extract", "--extract-delete-zip", "--pp-order", "extract,checksum,av"]
    code, _events, files = get(f"{base}/pack.zip", "--sha256", "0" * 64, *args)
    assert code != 0
    assert "pack.zip" in files
    digest = hashlib.sha256((root / "pack.zip").read_bytes()).hexdigest()
    code, _events, files = get(f"{base}/pack.zip", "--sha256", digest, *args)
    # the kept archive is still there, the second download is not
    assert (code, files) == (0, ["pack (1)/初音.txt", "pack.zip", "pack/初音.txt"])


def test_a_damaged_archive_ends_with_a_reason(site, get, tmp_path):
    root, base = site
    data = (root / "pack.zip").read_bytes()
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 2)
    (root / "download").write_bytes(data[:-22] + locator + data[-22:])
    code, events, files = get(f"{base}/download", "--auto-extract")
    assert (code, files) == (1, ["download"])
    assert "error" in {e["ev"] for e in events}
    conn = sqlite3.connect(tmp_path / "t.sqlite3")
    assert conn.execute("select status, error_message from queue_jobs").fetchall() == [
        ("error", "not a valid zip archive")
    ]
    assert conn.execute("select status from history_jobs").fetchall() == [("error",)]
    assert conn.execute("select name, status from history_files").fetchall() == [
        ("download", "error")
    ]
    conn.close()


def test_db_option_leaves_the_default_store_alone(site, get, private_store):
    _root, base = site
    assert get(f"{base}/clip.mp4")[0] == 0
    assert not private_store.exists()


@pytest.mark.parametrize("connections", ["1", "4"])
def test_slow_transfer_is_saved_as_it_arrives(get, tmp_path, connections):
    data = os.urandom(8_000_000)
    seen, go_on = threading.Event(), threading.Event()

    class stalling_handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            start, end = (int(match[1]), int(match[2])) if match else (0, len(data) - 1)
            self.send_response(206 if match else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end + 1 - start))
            if match:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(data[start : start + 200_000])
                go_on.wait(20)
                self.wfile.write(data[start + 200_000 : end + 1])

    def watch():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not seen.is_set():
            for part in (tmp_path / "out").glob("*.part"):
                if part.read_bytes()[:65536] == data[:65536]:
                    seen.set()
            time.sleep(0.05)
        go_on.set()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), stalling_handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=watch, daemon=True).start()
    try:
        code, _events, files = get(
            f"http://127.0.0.1:{srv.server_port}/a.bin", "--connections", connections
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert (code, files) == (0, ["a.bin"])
    assert (tmp_path / "out/a.bin").read_bytes() == data
    assert seen.is_set()
