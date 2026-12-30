"""a stopped job must pick up exactly the work it has not done yet."""

from __future__ import annotations

import http.server
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest

from udl.config import udl_config
from udl.extractors.base import extract_result, extracted_file
from udl.metadata import item_metadata
from udl.session import finalize_download, prepare_download
from udl.store.db import connect
from udl.store.queue import load_queue_job, update_queue_status

folder_url = "https://mega.nz/folder/AAAA"


def folder(site="mega"):
    return extract_result(
        site=site,
        title="F",
        kind="folder",
        metadata=item_metadata(site=site, item_id="AAAA", canonical_url=folder_url),
        files=[
            extracted_file(
                url=folder_url,
                name=f"{i}.bin",
                size=10 + i,
                metadata=item_metadata(
                    site=site, item_id=f"h{i}", canonical_url=folder_url
                ),
            )
            for i in range(4)
        ],
    )


def prepare(conn, out, job_id="j1", site="mega", **kwargs):
    skip, _, all_skipped, fetched = prepare_download(
        conn,
        job_id=job_id,
        url=folder_url,
        output_dir=out,
        result=folder(site),
        config=udl_config(),
        **kwargs,
    )
    return skip, fetched, all_skipped


@pytest.mark.parametrize("site", ["mega", "gallerydl"])
@pytest.mark.parametrize("mode", ["skip", "overwrite", "rename"])
def test_paused_folder_downloads_the_missing_files(tmp_path, site, mode):
    conn = connect(tmp_path / "q.sqlite3")
    out = tmp_path / "out"
    out.mkdir()
    prepare(conn, out, site=site, on_duplicate=mode)
    (out / "0.bin").write_bytes(b"x" * 10)
    update_queue_status(conn, "j1", "paused")
    finalize_download(
        conn, job_id="j1", result=folder(site), output_dir=out,
        ok=0, failed=0, cancelled=True,
    )
    update_queue_status(conn, "j1", "queued")

    assert prepare(conn, out, site=site, on_duplicate=mode) == (set(), {0}, False)
    assert (out / "0.bin").exists()


def test_partly_failed_folder_retries_only_the_failed_files(tmp_path):
    conn = connect(tmp_path / "q.sqlite3")
    out = tmp_path / "out"
    out.mkdir()
    prepare(conn, out)
    (out / "0.bin").write_bytes(b"x" * 10)
    finalize_download(
        conn, job_id="j1", result=folder(), output_dir=out, ok=1, failed=3
    )
    # same job, and the same folder added again as a new job
    assert prepare(conn, out)[0] == {0}
    assert prepare(conn, out, job_id="j2")[0] == {0}


def test_interrupted_job_keeps_a_known_failure(tmp_path):
    conn = connect(tmp_path / "q.sqlite3")
    out = tmp_path / "out"
    out.mkdir()
    prepare(conn, out)
    (out / "0.bin").write_bytes(b"x" * 10)
    finalize_download(
        conn, job_id="j1", result=folder(), output_dir=out, ok=4, failed=0,
        cancelled=True, file_failures={0: {"message": "checksum mismatch"}},
    )  # fmt: skip
    rows = conn.execute("select name, status from history_files").fetchall()
    assert [tuple(r) for r in rows] == [("0.bin", "error")]


stream = os.urandom(2_000_000)
# how the stream server differs from a plain one: "etag", "no size"
quirks = {}


@pytest.fixture
def stream_server():
    ranges = []

    class handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            start = 0
            if rng := self.headers.get("Range"):
                start = int(rng.removeprefix("bytes=").split("-")[0])
            ranges.append((self.path, start))
            self.send_response(206 if rng else 200)
            if "etag" in quirks:
                self.send_header("ETag", quirks["etag"])
            if "no size" not in quirks:
                self.send_header("Content-Length", str(len(stream) - start))
            if rng and "no size" not in quirks:
                end = len(stream) - 1
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(stream)}")
            self.end_headers()
            try:
                for i in range(start, len(stream), 50_000):
                    self.wfile.write(stream[i : i + 50_000])
                    time.sleep(0.02)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", ranges
    srv.shutdown()


@pytest.mark.parametrize(
    ("audio_only", "first_run", "second_run", "continues"),
    [
        (False, {}, {}, True),  # only the size is known
        (True, {}, {}, True),
        (False, {"etag": '"a"'}, {"etag": '"a"'}, True),
        (False, {"etag": '"a"'}, {"etag": '"b"'}, False),  # another version
        (False, {"no size": True}, {"no size": True}, False),  # nothing to compare
    ],
)
def test_paused_bilibili_download_continues(
    tmp_path, monkeypatch, stream_server, audio_only, first_run, second_run, continues
):
    from udl.extractors.bilibili import extractor as bili

    base, ranges = stream_server
    monkeypatch.setitem(globals(), "quirks", first_run)
    dash = {
        "video": [{"id": 80, "codecid": 7, "baseUrl": f"{base}/v"}],
        "audio": [{"id": 30280, "baseUrl": f"{base}/a"}],
    }
    api = SimpleNamespace(playurl_video=lambda **_: {"dash": dash})
    monkeypatch.setattr(bili.bilibili_extractor, "_cli", lambda self: api)
    monkeypatch.setattr(bili.bilibili_extractor, "_write_extras", lambda *a, **k: None)
    monkeypatch.setattr(bili, "find_ffmpeg", lambda *_: "ffmpeg")
    monkeypatch.setattr(
        bili, "merge_dash", lambda v, a, d, **_: d.write_bytes(v.read_bytes())
    )
    monkeypatch.setattr(
        bili, "remux_audio", lambda a, d, **_: d.write_bytes(a.read_bytes())
    )
    ext = bili.bilibili_extractor()
    ext.options.audio_only = audio_only
    ext.options.write_chapters = False
    result = extract_result(
        site="bilibili",
        title="V",
        files=[extracted_file(url="u", name="v.mp4", meta={"bvid": "BV1", "cid": 1})],
    )
    first, path = (
        ("audio_1_30280.m4s", "/a") if audio_only else ("video_1_q80_7.m4s", "/v")
    )
    part = bili.work_dir(tmp_path / "v.mp4", "j1:0") / f"{first}.part"

    cancel = threading.Event()

    def stop_midway():
        while not (part.is_file() and part.stat().st_size > 200_000):
            time.sleep(0.01)
        cancel.set()

    threading.Thread(target=stop_midway, daemon=True).start()
    with pytest.raises(InterruptedError):
        ext.download(result, tmp_path, cancel=cancel, job_id="j1")
    kept = part.stat().st_size
    assert 200_000 < kept < len(stream)

    monkeypatch.setitem(globals(), "quirks", second_run)
    ranges.clear()
    assert ext.download(result, tmp_path, job_id="j1") == (1, 0)
    last = [start for requested, start in ranges if requested == path][-1]
    assert last == (kept if continues else 0)
    done = tmp_path / ("v.m4a" if audio_only else "v.mp4")
    assert done.read_bytes() == stream
    assert not part.parent.exists()


def test_cancelled_bilibili_job_drops_partial_streams(tmp_path):
    from udl.cli import _drop_partial_streams
    from udl.extractors.bilibili.extractor import work_dir

    result = extract_result(
        site="bilibili",
        title="V",
        files=[extracted_file(url="u", name="v.mp4", relative_dir="up")],
    )
    mine = work_dir(tmp_path / "up" / "v.mp4", "j1:0")
    other = work_dir(tmp_path / "up" / "v.mp4", "j2:0")
    for folder_ in (mine, other):
        folder_.mkdir(parents=True)
    _drop_partial_streams(result, tmp_path, "j1", {})
    assert not mine.exists() and other.exists()


def zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("inside.txt", "hello")
    return buf.getvalue()


@pytest.fixture
def zip_server():
    data = zip_bytes()
    gets = []

    class handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Type", "application/zip")
            self.end_headers()

        def do_GET(self):
            gets.append(self.path)
            self.do_HEAD()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/a.zip", gets
    srv.shutdown()


@pytest.mark.parametrize("stop_by", ["pause", "app quit", "bad checksum"])
def test_stopped_post_processing_runs_after_resume(tmp_path, zip_server, stop_by):
    if stop_by == "app quit" and sys.platform == "win32":
        pytest.skip("POSIX signals")
    url, gets = zip_server
    bad_checksum = stop_by == "bad checksum"
    env = {
        **os.environ,
        "UDL_DB": str(tmp_path / "q.sqlite3"),
        "UDL_CONFIG": str(tmp_path / "config.json"),
        "UDL_GALLERY_DL_ENABLED": "0",
        "UDL_YTDLP_ENABLED": "0",
    }
    out = tmp_path / "out"
    started = tmp_path / "started"
    cmd = [
        sys.executable, "-m", "udl.cli", "get", url, "-o", str(out), "--json",
        "--job-id", "j1", "--auto-extract",
        "--pp-order", "checksum,av,extract,nfo,cover,move,exec",
    ]  # fmt: skip
    if bad_checksum:
        cmd += ["--sha256", "0" * 64]
    # the hook skips files that failed; a second good file is not needed here
    hook = f"import pathlib,time;pathlib.Path({str(started)!r}).touch();time.sleep(3)"
    conn = connect(env["UDL_DB"])

    def files():
        rows = conn.execute("select name, status from history_files where role is null")
        return [tuple(r) for r in rows]

    if bad_checksum:
        first = subprocess.run(cmd, env=env, capture_output=True, text=True)
        assert first.returncode == 1, first.stderr
        assert files() == [("a.zip", "error")]
    else:
        proc = subprocess.Popen(
            [*cmd, "--post-cmd", f'"{sys.executable}" -c "{hook}"'],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )  # fmt: skip
        deadline = time.time() + 20
        while not started.exists():
            assert time.time() < deadline and proc.poll() is None, proc.communicate()
            time.sleep(0.05)
        if stop_by == "pause":
            update_queue_status(conn, "j1", "paused")
        else:
            # the app signals the whole group, so the hook dies as well
            os.killpg(proc.pid, signal.SIGTERM)
        proc.communicate(timeout=20)
        expected = "paused" if stop_by == "pause" else "queued"
        assert load_queue_job(conn, "j1").status == expected
        assert files() == [("a.zip", "downloaded")]

    update_queue_status(conn, "j1", "queued")
    before = len(gets)
    again = subprocess.run(cmd, env=env, capture_output=True, text=True)

    assert len(gets) == before, "must not download again"
    found = [p.name for p in out.rglob("inside.txt")]
    if bad_checksum:
        assert again.returncode == 1
        assert (files(), found) == ([("a.zip", "error")], [])
    else:
        assert again.returncode == 0, again.stderr
        assert (files(), found) == ([("a.zip", "done")], ["inside.txt"])
        assert load_queue_job(conn, "j1").status == "done"


@pytest.fixture
def slow_range_server():
    data = os.urandom(24_000_000)  # segments well above the 1 MiB chunk
    sent, starts = [], []

    class handler(http.server.BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.reply(body=False)

        def do_GET(self):
            self.reply(body=True)

        def reply(self, body):
            start, end = 0, len(data) - 1
            if wanted := self.headers.get("Range"):
                start, end = (int(x) for x in wanted.removeprefix("bytes=").split("-"))
            self.send_response(206 if wanted else 200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Length", str(end - start + 1))
            if wanted:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            if body:
                starts.append(start)
            for pos in range(start, end + 1, 100_000) if body else ():
                chunk = data[pos : min(pos + 100_000, end + 1)]
                try:
                    self.wfile.write(chunk)
                except OSError:
                    return
                sent.append(len(chunk))
                time.sleep(0.05)

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/big.bin", data, sent, starts
    srv.shutdown()


def test_multi_connection_download_finishes_after_a_pause(tmp_path, slow_range_server):
    url, data, sent, starts = slow_range_server
    env = {
        **os.environ,
        "UDL_DB": str(tmp_path / "q.sqlite3"),
        "UDL_CONFIG": str(tmp_path / "config.json"),
        "UDL_GALLERY_DL_ENABLED": "0",
        "UDL_YTDLP_ENABLED": "0",
    }
    out = tmp_path / "out"
    cmd = [
        sys.executable, "-m", "udl.cli", "get", url, "-o", str(out), "--json",
        "--job-id", "j1", "--connections", "4",
    ]  # fmt: skip
    conn = connect(env["UDL_DB"])

    proc = subprocess.Popen(
        cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    deadline = time.time() + 20
    while sum(sent) < len(data) // 4:
        assert time.time() < deadline and proc.poll() is None
        time.sleep(0.02)
    update_queue_status(conn, "j1", "paused")
    assert proc.wait(timeout=20) == 130
    assert not (out / "big.bin").exists()

    state = json.loads((out / "big.bin.part.udl-seg.json").read_text())
    unfinished = {s["current"] for s in state["segments"] if s["current"] <= s["end"]}
    assert any(s["current"] > s["start"] for s in state["segments"])
    starts.clear()
    update_queue_status(conn, "j1", "queued")
    again = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    assert again.returncode == 0, again.stderr
    assert (out / "big.bin").read_bytes() == data
    assert [p.name for p in out.iterdir()] == ["big.bin"]
    assert unfinished <= set(starts), "must continue where each connection stopped"
    assert min(starts) == min(unfinished)
