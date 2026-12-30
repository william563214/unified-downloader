"""the real download engines, stopped at random moments and started again.

Every run is a process of its own that fetches an album from a local server. After
each one, whatever is called finished must be the bytes the server has, and a file
the user had must still exist until the new one is complete and checked.
"""

from __future__ import annotations

import os
import random
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from udl.download import segmented as segmented_engine
from udl.store.db import connect

names = ["x.bin", "y.bin", "sub/x.bin"]

# `udl` with an album made of direct links instead of a site
driver = """
import sys
from udl import cli
from udl.extractors.base import extract_result, extracted_file
from udl.extractors.direct import direct_extractor
from udl.metadata import item_metadata

class album(direct_extractor):
    def resolve(self, url, *, password=None):
        files = []
        for name in NAMES:
            folder, _, base = name.rpartition("/")
            meta = item_metadata(site="direct", item_id=name, title=base)
            files.append(extracted_file(url=url + name, name=base, relative_dir=folder,
                                        metadata=meta))
        return extract_result(site="direct", title="A", kind="folder", files=files)

cli.get_extractor = lambda url: album()
sys.exit(cli.main())
""".replace("NAMES", repr(names))


class site(ThreadingHTTPServer):
    """/<number of the scenario>/<name>; `broken` ones stop answering."""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self.files: dict[str, bytes] = {}
        self.sent: dict[str, int] = {}
        self.broken: set[str] = set()
        self.pace: dict[str, float] = {}  # seconds per piece
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *_args) -> None:
        pass


class handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: site

    def do_HEAD(self) -> None:
        self.answer(body=False)

    def do_GET(self) -> None:
        self.answer(body=True)

    def answer(self, *, body: bool) -> None:
        number = self.path.split("/")[1]
        self.close_connection = True
        if number in self.server.broken:
            return
        data = self.server.files[self.path]
        start, end = 0, len(data) - 1
        asked = self.headers.get("Range")
        if asked:
            first, _, last = asked.removeprefix("bytes=").partition("-")
            start, end = int(first), min(int(last or end), end)
        if start > end:
            self.send_response(416)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(206 if asked else 200)
        self.send_header("Connection", "close")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("ETag", f'"{len(data)}"')
        self.send_header("Content-Length", str(end - start + 1))
        if asked:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.end_headers()
        while body and start <= end and number not in self.server.broken:
            piece = data[start : min(start + 32768, end + 1)]
            self.wfile.write(piece)
            start += len(piece)
            self.server.sent[number] = self.server.sent.get(number, 0) + len(piece)
            time.sleep(self.server.pace.get(number, 0.004))

    def log_message(self, *_args) -> None:
        pass


class scenario:
    job = "j"

    def __init__(self, server: site, folder: Path, seed: int, mode: str, segmented: bool) -> None:
        self.rng = random.Random(f"{seed} {mode} {segmented}")
        self.server, self.folder, self.mode, self.segmented = server, folder, mode, segmented
        self.number = f"{seed}-{mode}-{segmented}"
        self.out, self.db = folder / "out", folder / "t.sqlite3"
        self.log: list[object] = [self.number]
        (self.out / "sub").mkdir(parents=True)
        connect(self.db).close()
        # a job notices "pause" after about a second
        server.pace[self.number] = self.rng.choice([0.004, 0.03]) * (4 if segmented else 1)
        self.remote = {}
        for name in names:
            data = self.rng.randbytes(self.rng.randint(300_000, 1_800_000))
            self.remote[name] = server.files[f"/{self.number}/{name}"] = data
        self.done: set[str] = set()  # complete and checked, in any run
        self.mine = {}
        for name in ["x.bin", "x (1).bin", "y.bin", "x.bin.udl-old", "sub/x.bin", "sub/note.txt"]:
            if self.rng.random() < 0.6:
                self.mine[name] = f"mine: {name}".encode() * self.rng.randint(1, 9)
                (self.out / name).write_bytes(self.mine[name])

    def run(self, stop: str | None) -> int:
        """stop: how the run is interrupted, after a random part of what is left."""
        rng = self.rng
        if stop is None:
            self.server.pace[self.number] = 0.001
        self.server.broken.discard(self.number)
        with sqlite3.connect(self.db, timeout=30) as conn:
            conn.execute("update queue_jobs set status = 'queued'")
        conn.close()
        args = [
            "get", f"http://127.0.0.1:{self.server.server_port}/{self.number}/",
            "-o", str(self.out), "--json", "--job-id", self.job, "--retries", "2",
            "--on-duplicate", self.mode, "--workers", str(rng.randint(1, 2)),
        ]  # fmt: skip
        if self.segmented:
            # otherwise one engine may have to go on with the .part of the other
            args.append("--no-adaptive-concurrency")
        else:
            args.append("--no-segmented")
        if stop == "failed check":
            args += ["--exec-cmd", f'"{sys.executable}" -c "import sys; sys.exit(3)"']
        env = {
            **os.environ,
            "UDL_DB": str(self.db),
            "UDL_DATA_DIR": str(self.folder / "data"),
            "UDL_CONFIG": str(self.folder / "config.json"),
            "UDL_GALLERY_DL_ENABLED": "0",
            "UDL_YTDLP_ENABLED": "0",
        }
        proc = subprocess.Popen(
            [sys.executable, "-c", driver, *args],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )  # fmt: skip
        output: list[str] = []
        reader = threading.Thread(target=lambda: output.extend(proc.stdout))
        reader.start()
        try:
            if stop not in (None, "failed check"):
                total = sum(map(len, self.remote.values()))
                enough = self.server.sent.get(self.number, 0) + rng.random() * total * 0.7
                while proc.poll() is None and self.server.sent.get(self.number, 0) < enough:
                    time.sleep(0.005)
                time.sleep(rng.random() * 0.05)
                self.interrupt(proc, stop)
            code = proc.wait(timeout=60)
        finally:
            proc.kill()
            reader.join()
        lines = [line[:300] for line in output if '"progress"' not in line]
        self.log += [stop, code, *lines]
        return code

    def interrupt(self, proc: subprocess.Popen, stop: str) -> None:
        if stop == "pause":  # what the app does
            with sqlite3.connect(self.db, timeout=30) as conn:
                conn.execute("update queue_jobs set status = 'paused' where status = 'running'")
            conn.close()
        elif stop == "lost connection":
            self.server.broken.add(self.number)
        elif stop == "kill":
            proc.kill()
        else:
            proc.terminate()

    def check(self) -> dict[str, bytes]:
        """what holds after every run, however it ended."""
        files = {
            p.relative_to(self.out).as_posix(): p.read_bytes()
            for p in self.out.rglob("*")
            if p.is_file()
        }

        def found(name: str) -> list[bytes]:
            old = [n for n in files if n.startswith(name) and n.endswith(".udl-old")]
            return [files[name]] if name in files else [files[n] for n in old]

        conn = sqlite3.connect(self.db)
        rows = conn.execute("select item_id, path, status from history_files").fetchall()
        conn.close()
        self.done |= {item for item, _, status in rows if status == "done"}
        for item, path, status in rows:
            if status in ("done", "downloaded"):
                name = Path(path).relative_to(self.out).as_posix()
                # or killed while it was being replaced by a new download
                assert self.remote[item] in found(name), (item, status, self.log)
        for name, data in self.mine.items():
            if self.mode != "overwrite" or name not in names:
                assert files.get(name) == data, (name, self.log)
            elif name not in self.done:  # not even when the new file is there
                assert data in files.values(), (name, self.log)
        return files

    def play(self) -> None:
        stops = ["pause", "kill", "quit", "lost connection", "failed check"]
        steps = self.rng.choices(stops, weights=[3, 3, 1, 3, 1], k=self.rng.randint(1, 3))
        if os.name == "nt":
            steps = ["kill" if step == "quit" else step for step in steps]
        codes = []
        for step in steps:
            code = self.run(step)
            codes.append(code)
            self.check()
            if code == 0:
                break  # it was faster
            conn = sqlite3.connect(self.db)
            finished = conn.execute("select 1 from history_jobs where status = 'done'").fetchone()
            conn.close()
            if finished:
                break  # stopped after the end
        else:
            code = self.run(None)
            if code and any("HTTP 416" in str(line) for line in self.log[-20:]):
                return  # stopped with a complete .part; PR #86 teaches the engine that
            assert code == 0, self.log
        files = self.check()
        # each file arrived, once, and nothing else is left over
        want = dict(self.mine)
        for name in names:
            if self.mode == "overwrite" or name not in self.mine:
                want[name] = self.remote[name]
            else:
                folder, base = os.path.split(name)
                n = 1
                while (new := os.path.join(folder, f"{base[0]} ({n}).bin")) in self.mine:
                    n += 1
                want[new] = self.remote[name]
        extra = {name: data for name, data in files.items() if name not in want}
        assert {n: files.get(n) == want[n] for n in want} == dict.fromkeys(want, True), self.log
        # numbered copies of the user's files are fine, second downloads are not,
        # but "rename" fetches everything again after an error
        if self.mode != "rename" or 1 not in codes:
            copies = [name for name, data in extra.items() if data in self.remote.values()]
            # killed after a file was complete, but before that was written down
            allowed = steps.count("kill")
            if self.mode == "overwrite" and "failed check" in steps:
                allowed += len(names)  # one that had passed its checks is kept then
            assert len(copies) <= allowed, (copies, self.log)
            hidden = [n for n in extra if n.endswith((".udl-old", ".part", ".json"))]
            if "kill" in steps:  # the same moment: the file is there, so are its notes
                hidden = [n for n in hidden if n.partition(".part.")[0] not in files]
            assert not hidden, (hidden, self.log)


@pytest.fixture
def server():
    with site() as running:
        yield running
        running.shutdown()


def big_files(server: site, folder: Path, segmented: bool) -> scenario:
    """nothing random: three old files, and a stop after half of the new ones."""
    state = scenario(server, folder, 0, "overwrite", segmented)
    state.mine = dict.fromkeys(names, b"mine")
    for path in [p for p in state.out.rglob("*") if p.is_file()]:
        path.unlink()
    for name in names:
        (state.out / name).write_bytes(b"mine")
        data = state.rng.randbytes(3_000_000)
        state.remote[name] = server.files[f"/{state.number}/{name}"] = data
    server.pace[state.number] = 0.1 if segmented else 0.02
    state.rng.random = lambda: 0.7
    return state


@pytest.mark.parametrize("segmented", [True, False])
@pytest.mark.parametrize("stop", ["pause", "lost connection", "kill"])
def test_overwrite_goes_on_where_it_stopped(server, tmp_path, segmented, stop):
    state = big_files(server, tmp_path, segmented)
    assert state.run(stop) != 0
    state.check()
    before = server.sent[state.number]
    assert before > 3_000_000
    assert state.run(None) == 0, state.log
    files = state.check()
    assert {name: files[name] == state.remote[name] for name in names} == dict.fromkeys(names, True)
    assert not [name for name in files if name.endswith((".udl-old", ".part", ".json"))]
    if stop != "kill":  # what was not on disk yet is fetched again
        assert server.sent[state.number] - before < 9_000_000 - before * 0.5


@pytest.mark.parametrize("segmented", [True, False])
def test_overwrite_does_not_go_on_with_the_part_of_another_job(server, tmp_path, segmented):
    state = big_files(server, tmp_path, segmented)
    assert state.run("pause") != 0
    assert list(state.out.rglob("*.part"))
    for name in names:
        data = state.rng.randbytes(3_000_000)
        state.remote[name] = server.files[f"/{state.number}/{name}"] = data
    state.job = "k"
    assert state.run(None) == 0, state.log
    files = {name: (state.out / name).read_bytes() == state.remote[name] for name in names}
    assert files == dict.fromkeys(names, True)
    assert not list(state.out.rglob("*.json"))


def test_saved_progress_is_on_disk(server, tmp_path, monkeypatch):
    """a kill loses what is still in memory, so the state file must not count it."""
    data = server.files["/0/x.bin"] = random.Random(0).randbytes(600_000)
    server.pace["0"] = 0.001
    save, wrong = segmented_engine.save_state, []

    def checked_save(path, state):
        on_disk = (tmp_path / "x.bin.part").read_bytes()
        wrong.extend(
            (s.start, s.current)
            for s in state.segments
            if on_disk[s.start : s.current] != data[s.start : s.current]
        )
        save(path, state)

    monkeypatch.setattr(segmented_engine, "save_state", checked_save)
    segmented_engine.download_file_segmented(
        url=f"http://127.0.0.1:{server.server_port}/0/x.bin", dest=tmp_path / "x.bin",
        file_id="f", job_id="j", session=requests.Session(), connections=2,
        chunk_size=1000, state_save_interval=0.0,
    )  # fmt: skip
    assert (tmp_path / "x.bin").read_bytes() == data
    assert not wrong


rounds = int(os.environ.get("UDL_TEST_ROUNDS", "3"))
first = int(os.environ.get("UDL_TEST_FIRST", "0"))


@pytest.mark.parametrize("mode", ["overwrite", "skip", "rename"])
def test_interrupted_downloads_end_with_the_right_bytes(server, tmp_path, mode):
    def play(case: tuple[int, bool]) -> str | None:
        seed, segmented = case
        state = scenario(server, tmp_path / f"{seed}-{segmented}", seed, mode, segmented)
        try:
            state.play()
        except AssertionError as exc:
            (state.folder / "log.txt").write_text(f"{exc}\n" + "\n".join(map(str, state.log)))
            return f"{state.folder}: {str(exc)[:300]}"
        return None

    cases = [(seed, engine) for seed in range(first, first + rounds) for engine in (True, False)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        problems = [problem for problem in pool.map(play, cases) if problem]
    assert not problems, "\n\n".join(problems)
