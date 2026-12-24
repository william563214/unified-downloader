"""queue rows must stay in step with real `udl get` processes."""

from __future__ import annotations

import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse

import pytest

from udl.store.db import connect
from udl.store.queue import (
    add_queue_jobs,
    claim_queue_job,
    load_queue_job,
    update_queue_status,
)

chunk = b"x" * 20_000
total = len(chunk) * 5000


class slow_handler(http.server.BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", str(total))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()

    def do_GET(self):
        self.do_HEAD()
        try:
            for _ in range(5000):
                self.wfile.write(chunk)
                time.sleep(0.01)
        except OSError:
            pass

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), slow_handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


@pytest.fixture
def env(tmp_path):
    return {
        **os.environ,
        "UDL_DB": str(tmp_path / "q.sqlite3"),
        "UDL_CONFIG": str(tmp_path / "config.json"),
        "UDL_GALLERY_DL_ENABLED": "0",
        "UDL_YTDLP_ENABLED": "0",
    }


@pytest.fixture
def conn(env):
    db = connect(env["UDL_DB"])
    yield db
    db.close()


def udl(*args):
    return [sys.executable, "-m", "udl.cli", *args]


def start_get(url, env, tmp_path, job_id="j1"):
    return subprocess.Popen(
        udl("get", url, "-o", str(tmp_path / "out"), "--json", "--job-id", job_id),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for_part(tmp_path, proc):
    deadline = time.time() + 20
    while time.time() < deadline:
        assert proc.poll() is None, proc.communicate()
        if any(p.is_file() and p.stat().st_size for p in (tmp_path / "out").rglob("*")):
            return
        time.sleep(0.1)
    pytest.fail("download never started")


def events(out):
    return [json.loads(line) for line in out.splitlines() if line.startswith("{")]


def test_non_ascii_names_survive_a_windows_code_page(env, tmp_path):
    name = "測試 みかん🍊 한국어.bin"

    class small_handler(slow_handler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()

        def do_GET(self):
            self.do_HEAD()
            self.wfile.write(b"data")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), small_handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    out_dir = tmp_path / "下載"
    url = f"http://127.0.0.1:{srv.server_port}/{urllib.parse.quote(name)}"
    # what a pipe defaults to on Traditional Chinese Windows
    proc = subprocess.run(
        udl("get", url, "-o", str(out_dir), "--json"),
        env={**env, "PYTHONIOENCODING": "cp950"},
        capture_output=True,
        timeout=30,
    )
    srv.shutdown()

    assert proc.returncode == 0, proc.stderr
    paths = [e.get("path") for e in events(proc.stdout.decode("utf-8"))]
    assert str(out_dir / name) in paths
    assert (out_dir / name).read_bytes() == b"data"


def test_download_stops_and_requeues_when_the_app_is_gone(server, env, conn, tmp_path):
    proc = start_get(f"{server}/a.bin", env, tmp_path)
    wait_for_part(tmp_path, proc)

    proc.stdout.close()
    proc.stderr.close()

    proc.wait(timeout=15)
    assert load_queue_job(conn, "j1").status == "queued"


@pytest.mark.parametrize("status", ["paused", "cancelled"])
def test_status_change_stops_running_download(status, server, env, conn, tmp_path):
    proc = start_get(f"{server}/a.bin", env, tmp_path)
    wait_for_part(tmp_path, proc)
    assert load_queue_job(conn, "j1").status == "running"

    update_queue_status(conn, "j1", status)
    out, _ = proc.communicate(timeout=15)

    assert proc.returncode == 130
    assert load_queue_job(conn, "j1").status == status
    seen = events(out)
    assert seen[-1]["ev"] == "cancel" and seen[-1]["status"] == status
    assert not any(e["ev"] == "done" for e in seen)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_requeues_but_sigint_cancels(server, env, conn, tmp_path):
    for sig, expected in ((signal.SIGTERM, "queued"), (signal.SIGINT, "cancelled")):
        job_id = f"sig-{sig}"
        proc = start_get(f"{server}/{job_id}.bin", env, tmp_path / job_id, job_id)
        wait_for_part(tmp_path / job_id, proc)
        proc.send_signal(sig)
        proc.communicate(timeout=15)
        assert load_queue_job(conn, job_id).status == expected


def test_stopped_job_does_not_start(server, env, conn, tmp_path):
    add_queue_jobs(conn, [{"id": "j1", "url": f"{server}/a.bin", "output_dir": "x"}])
    update_queue_status(conn, "j1", "cancelled")
    proc = start_get(f"{server}/a.bin", env, tmp_path)
    proc.communicate(timeout=15)
    assert proc.returncode == 130
    assert load_queue_job(conn, "j1").status == "cancelled"


def test_failed_resolve_leaves_error(env, conn, tmp_path):
    proc = start_get("http://127.0.0.1:9/a.bin", env, tmp_path)
    proc.communicate(timeout=60)
    assert proc.returncode == 1
    assert load_queue_job(conn, "j1").status == "error"


def test_download_keeps_enqueued_options_and_queue(server, env, conn, tmp_path):
    row = {
        "id": "j1",
        "url": f"{server}/a.bin",
        "output_dir": str(tmp_path / "out"),
        "queue_name": "night",
        "request": {"codec": "av1", "audioOnly": True, "extractPassword": "secret"},
    }
    added = subprocess.run(
        udl("queue", "add", "--json"),
        env=env,
        input=json.dumps([row]) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(added.stdout) == {"added": 1}
    proc = start_get(row["url"], env, tmp_path)
    wait_for_part(tmp_path, proc)
    proc.kill()
    proc.communicate()

    job = load_queue_job(conn, "j1")
    assert job.queue_name == "night"
    assert job.options["request"] == {"codec": "av1", "audioOnly": True}
    assert "secret" not in json.dumps(job.to_dict())


def test_late_add_does_not_reset_status(conn):
    assert claim_queue_job(conn, "j1", url="u", output_dir="o") is None
    add_queue_jobs(conn, [{"id": "j1", "url": "u", "output_dir": "o", "request": {"codec": "avc"}}])
    job = load_queue_job(conn, "j1")
    assert job.status == "running"
    assert job.options["request"]["codec"] == "avc"


def test_requeue_clears_old_error(conn):
    add_queue_jobs(conn, [{"id": "j1", "url": "u", "output_dir": "o"}])
    update_queue_status(conn, "j1", "error", error_message="boom")
    update_queue_status(conn, "j1", "queued")
    job = load_queue_job(conn, "j1")
    assert job.error_message is None and job.finished_at is None


def test_only_writes_change_the_queue_files(env, tmp_path):
    """the GUI skips starting the core while size and time of these files stay the same"""
    db = tmp_path / "q.sqlite3"

    def stamp():
        stats = [f.stat() for f in (db, tmp_path / "q.sqlite3-wal") if f.exists()]
        return [(s.st_size, s.st_mtime_ns) for s in stats]

    def ask():
        cmd = udl("queue", "schedule", "status", "--json", "--jobs")
        subprocess.run(cmd, env=env, check=True, capture_output=True)
        return stamp()

    idle = ask()
    assert ask() == idle

    # a running download or the MCP server keeps the database open
    other = connect(env["UDL_DB"])
    add_queue_jobs(other, [{"id": "j1", "url": "u", "output_dir": "o"}])
    added = stamp()
    assert added != idle
    assert ask() == added

    update_queue_status(other, "j1", "paused")
    assert stamp() != added
    other.close()
