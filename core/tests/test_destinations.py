"""every file of every running job gets a safe path of its own."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from udl import cli
from udl.config import udl_config
from udl.extractors.base import extract_result, extracted_file, extractor
from udl.metadata import item_metadata
from udl.session import finalize_download, plan_file_destinations, prepare_download
from udl.store.claims import live_claims
from udl.store.db import connect
from udl.store.queue import load_queue_job


def album(*names, site="gofile"):
    """names may have folders: "a/b.txt"."""
    files = []
    for i, name in enumerate(names):
        folder, _, base = name.rpartition("/")
        files.append(
            extracted_file(
                url=f"http://127.0.0.1:9/{i}",
                name=base,
                relative_dir=folder,
                metadata=item_metadata(site=site, item_id=f"i{i}"),
            )
        )
    return extract_result(site=site, title="A", kind="folder", files=files)


def plan(result, out, claims=None, **cfg):
    skip, overrides, _ = plan_file_destinations(
        result, out, config=udl_config(**cfg), claims=claims
    )
    assert not skip
    return [
        overrides.get(i, out / f.relative_dir / f.name).relative_to(out).as_posix()
        for i, f in enumerate(result.files)
    ]


# --- names from the site ---


def test_remote_names_stay_inside_the_output_folder(tmp_path):
    result = album("x.txt", "../../x.txt", "Show: S1?/Ep 1: What?.mp4", "a/../b/c.txt")
    result.files[0].name = "../../x.txt"
    result.files[1].name = "/abs/x.txt"
    plan(result, tmp_path)
    # downloaders join these two themselves
    assert [(f.relative_dir, f.name) for f in result.files] == [
        ("", "_.._x.txt"),
        ("unnamed", "_abs_x.txt"),
        ("Show_ S1_", "Ep 1_ What_.mp4"),
        ("a/b", "c.txt"),
    ]


def test_ordinary_names_need_no_override(tmp_path):
    _, overrides, _ = plan_file_destinations(
        album("a.txt", "d/b.txt"), tmp_path, config=udl_config()
    )
    assert overrides == {}


# --- two files of one job ---


@pytest.mark.parametrize("conflict", ["rename", "overwrite"])
def test_equal_names_in_one_job_are_numbered(tmp_path, conflict):
    result = album("photo.jpg", "Photo.JPG", "d/photo.jpg")
    assert plan(result, tmp_path, name_conflict=conflict) == [
        "photo.jpg",
        "Photo (1).JPG",
        "d/photo.jpg",
    ]
    result = album("1/01.mp4", "2/01.mp4", "3/01.mp4")
    assert plan(result, tmp_path, name_conflict=conflict, name_template="{name}.{ext}") == [
        "01.mp4",
        "01 (1).mp4",
        "01 (2).mp4",
    ]


def test_equal_names_fail_when_the_user_wants_an_error(tmp_path):
    with pytest.raises(FileExistsError):
        plan(album("a.txt", "a.txt"), tmp_path, name_conflict="error")


@pytest.mark.parametrize("conflict", ["rename", "overwrite"])
@pytest.mark.parametrize("lost", [0, 1])
def test_retry_does_not_take_the_path_of_a_sibling(tmp_path, conflict, lost):
    conn = connect(tmp_path / "q.sqlite3")
    cfg = udl_config(name_conflict=conflict)

    def prepare():
        result = album("a.txt", "a.txt")
        out = prepare_download(
            conn, job_id="j", url="u", output_dir=tmp_path, result=result, config=cfg
        )
        return result, out

    result, (_, overrides, _, _) = prepare()
    paths = [overrides.get(i, tmp_path / "a.txt") for i in range(2)]
    paths[1 - lost].write_text("good")
    finalize_download(
        conn, job_id="j", result=result, output_dir=tmp_path, ok=1, failed=1,
        file_dest_overrides=overrides, failed_indexes={lost},
    )  # fmt: skip

    _, (skip, overrides, _, fetched) = prepare()
    assert (skip, fetched) == ({1 - lost}, set())
    assert overrides.get(lost, tmp_path / "a.txt") == paths[lost]


# --- two jobs ---


def test_name_held_by_another_running_job_is_not_used(tmp_path):
    out = tmp_path / "out"
    first, second = live_claims(), live_claims()
    assert plan(album("v.mp4"), out, first) == ["v.mp4"]
    assert plan(album("V.mp4"), out, second, name_conflict="overwrite") == ["V (1).mp4"]
    first.close()
    with live_claims() as third:
        assert plan(album("v.mp4"), out, third) == ["v.mp4"]
    second.close()


def test_claims_of_a_killed_process_are_free(tmp_path):
    code = (
        "import time; from udl.store.claims import live_claims\n"
        "c = live_claims(); print(c.take('x'), flush=True); time.sleep(60)"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "True"
    with live_claims() as claims:
        assert not claims.take("x")
        proc.kill()
        proc.communicate()
        assert claims.take("x")
    assert [p.name for p in claims._folder.glob("*.lock")] == []


@pytest.fixture
def slow_server():
    """/a/v.bin and /b/v.bin: same name, different bytes."""

    class handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "2000000")
            self.end_headers()

        def do_GET(self):
            self.do_HEAD()
            try:
                for _ in range(20):
                    self.wfile.write(self.path[1].encode() * 100_000)
                    time.sleep(0.05)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def start_get(tmp_path, url, job_id):
    env = {
        **os.environ,
        "UDL_DB": str(tmp_path / "q.sqlite3"),
        "UDL_CONFIG": str(tmp_path / "config.json"),
        "UDL_GALLERY_DL_ENABLED": "0",
        "UDL_YTDLP_ENABLED": "0",
    }
    return subprocess.Popen(
        [
            sys.executable, "-m", "udl.cli", "get", url, "-o", str(tmp_path / "out"),
            "--json", "--job-id", job_id,
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip


def wait_for_part(tmp_path, proc):
    deadline = time.monotonic() + 20
    while not list((tmp_path / "out").glob("*.part")):
        assert time.monotonic() < deadline and proc.poll() is None
        time.sleep(0.02)


def test_parallel_jobs_with_one_name_keep_both_files(tmp_path, slow_server):
    procs = [
        start_get(tmp_path, f"{slow_server}/a/v.bin", "a"),
        start_get(tmp_path, f"{slow_server}/b/v.bin", "b"),
    ]
    outputs = [p.communicate(timeout=60) for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outputs
    files = list((tmp_path / "out").iterdir())
    assert sorted(p.name for p in files) == ["v (1).bin", "v.bin"]
    assert {p.read_bytes() for p in files} == {b"a" * 2_000_000, b"b" * 2_000_000}


def test_a_running_job_is_not_started_twice(tmp_path, slow_server, monkeypatch, capsys):
    first = start_get(tmp_path, f"{slow_server}/a/v.bin", "same")
    wait_for_part(tmp_path, first)
    monkeypatch.setattr(cli, "job_wait_seconds", 0.1)
    code = cli.main(
        ["--db", str(tmp_path / "q.sqlite3"), "get", f"{slow_server}/a/v.bin",
         "-o", str(tmp_path / "out"), "--json", "--job-id", "same"]
    )  # fmt: skip
    seen = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    conn = connect(tmp_path / "q.sqlite3")
    assert (code, [e["ev"] for e in seen]) == (130, ["cancel"])
    assert first.poll() is None
    assert load_queue_job(conn, "same").status == "running"

    out, err = first.communicate(timeout=60)
    assert first.returncode == 0, err
    assert load_queue_job(conn, "same").status == "done"
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["v.bin"]


# --- through `udl get` ---


@pytest.fixture
def fake_site(monkeypatch, tmp_path, capsys):
    """`udl get` with an extractor that writes the bytes it is told to."""
    state = SimpleNamespace(result=None, fail=set(), crash=None, planted={})

    class fake(extractor):
        site = "gofile"

        def __init__(self):
            pass

        def resolve(self, url, *, password=None):
            return state.result()

        def download(self, result, output_dir, *, emit=None, job_id=None,
                     file_dest_overrides=None, skip_indexes=None, **_):  # fmt: skip
            ok = failed = 0
            for i, f in enumerate(result.files):
                dest = file_dest_overrides.get(i, output_dir / f.relative_dir / f.name)
                if i in (skip_indexes or ()):
                    ok += 1
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if i in state.fail:
                    if i in state.planted:
                        dest.write_bytes(state.planted[i])
                    failed += 1
                    emit.error(job=job_id, file=f"{job_id}:{i}", message="boom")
                    continue
                dest.write_bytes(f.meta.get("data", b"x"))
                ok += 1
                emit.done(job=job_id, file=f"{job_id}:{i}", path=str(dest))
            if state.crash:
                raise RuntimeError(state.crash)
            return ok, failed

    monkeypatch.setattr(cli, "get_extractor", lambda _url: fake())
    monkeypatch.setattr(
        cli, "resolve", lambda _url: SimpleNamespace(supported=True, site="gofile")
    )
    config = tmp_path / "cfg.json"
    out = tmp_path / "out"

    def run(*args, job="j", cfg=None):
        config.write_text(json.dumps(cfg or {}))
        code = cli.main(
            ["--db", str(tmp_path / "t.sqlite3"), "get", "http://x/f", "-o", str(out),
             "--config", str(config), "--json", "--job-id", job, *args]
        )  # fmt: skip
        return code, [json.loads(line) for line in capsys.readouterr().out.splitlines()]

    state.run, state.out = run, out
    state.db = lambda: connect(tmp_path / "t.sqlite3")
    return state


def test_hostile_folder_is_written_inside_the_output_folder(fake_site, tmp_path):
    fake_site.result = lambda: album("../../../up/x.bat", "a.txt")
    assert fake_site.run()[0] == 0
    assert (fake_site.out / "up/x.bat").is_file()
    outside = [p for p in tmp_path.rglob("x.bat") if fake_site.out not in p.parents]
    assert outside == []


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
def test_a_new_name_alone_is_not_reported_as_a_duplicate(fake_site, mode):
    fake_site.result = lambda: album("a: b.jpg")
    rules = {"extension_rules": [{"extension": "jpg", "target_folder": "Pics"}]}
    code, events = fake_site.run("--on-duplicate", mode, cfg=rules)
    assert code == 0 and (fake_site.out / "Pics/a_ b.jpg").is_file()
    assert "duplicate" not in {e["ev"] for e in events}


def hook(tmp_path):
    log = tmp_path / "scanned.txt"
    script = tmp_path / "scan.py"
    script.write_text(
        "import sys, pathlib\n"
        f"with open({str(log)!r}, 'a') as f: f.write(pathlib.Path(sys.argv[1]).name + '\\n')\n"
    )
    command = f'"{sys.executable}" "{script}" {{path}}'
    return command, lambda: log.read_text().split() if log.exists() else []


def test_one_failed_file_does_not_stop_the_scan_of_the_others(fake_site, tmp_path):
    fake_site.result = lambda: album("0.bin", "1.bin", "2.bin")
    command, scanned = hook(tmp_path)
    fake_site.fail = {2}
    assert fake_site.run("--post-cmd", command)[0] == 1
    assert scanned() == ["0.bin", "1.bin"]
    fake_site.fail = set()
    assert fake_site.run("--post-cmd", command)[0] == 0
    assert scanned() == ["0.bin", "1.bin", "2.bin"]


def test_files_of_a_crashed_download_are_processed_by_the_retry(fake_site, tmp_path):
    fake_site.result = lambda: album("0.bin", "1.bin")
    command, scanned = hook(tmp_path)
    fake_site.crash = "tool died"
    assert fake_site.run("--post-cmd", command)[0] == 1
    assert scanned() == []
    fake_site.crash = None
    assert fake_site.run("--post-cmd", command)[0] == 0
    assert scanned() == ["0.bin", "1.bin"]


def test_failed_download_does_not_adopt_a_file_that_is_there(fake_site, tmp_path):
    fake_site.result = lambda: album("a.bin")
    command, scanned = hook(tmp_path)
    fake_site.fail, fake_site.planted = {0}, {0: b"someone else's"}
    assert fake_site.run("--post-cmd", command)[0] == 1
    assert scanned() == []
    fake_site.fail = set()
    assert fake_site.run("--post-cmd", command)[0] == 0
    assert scanned() == ["a", "(1).bin"]
    assert (fake_site.out / "a.bin").read_bytes() == b"someone else's"
