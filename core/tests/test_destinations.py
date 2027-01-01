"""every file of every running job gets a safe path of its own."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from udl import cli, session
from udl.config import udl_config
from udl.download.partial import part_info, save_part_info
from udl.download.segmented import save_state, segment, segment_state, state_path_for
from udl.extractors.base import extract_result, extracted_file, extractor
from udl.metadata import item_metadata
from udl.naming import sanitize_component
from udl.repair import apply_repair_actions, scan_repair
from udl.session import finalize_download, plan_file_destinations, prepare_download
from udl.store.claims import live_claims
from udl.store.db import connect
from udl.store.history import delete_history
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


def test_names_windows_or_the_disk_cannot_store_are_changed():
    names = ["NUL.tar.gz", "prn.a.b", "COM¹.txt", "LPT³", "CONIN$", "conout$.txt", "a\ud83d.txt"]
    assert [sanitize_component(n) for n in names] == [
        "_NUL.tar.gz", "_prn.a.b", "_COM¹.txt", "_LPT³", "_CONIN$", "_conout$.txt", "a_.txt",
    ]  # fmt: skip
    assert sanitize_component("console.tar.gz") == "console.tar.gz"
    assert sanitize_component("a😀.txt") == "a😀.txt"


# --- two files of one job ---


@pytest.mark.parametrize("names", [["Show?/in.txt", "Show_"], ["Show_", "Show?/in.txt"]])
@pytest.mark.parametrize("mode", ["skip", "overwrite"])
def test_a_file_named_like_a_folder_gets_another_name(fake_site, names, mode):
    fake_site.result = lambda: album(*names)
    code, events = fake_site.run("--on-duplicate", mode)
    assert (code, events[-1]["ok"]) == (0, 2)
    found = {p.relative_to(fake_site.out).as_posix() for p in fake_site.out.rglob("*.*")}
    assert found | {"Show_ (1)"} == {"Show_/in.txt", "Show_ (1)"}
    assert (fake_site.out / "Show_ (1)").is_file()


def test_half_an_emoji_does_not_stop_the_job(fake_site):
    fake_site.result = lambda: album("a\ud83d.txt", "b.txt")
    assert fake_site.run()[0] == 0
    assert sorted(p.name for p in fake_site.out.iterdir()) == ["a_.txt", "b.txt"]


def test_many_equal_names_are_planned_quickly(tmp_path, monkeypatch):
    calls = []
    real = os.path.realpath
    monkeypatch.setattr("os.path.realpath", lambda p, **kw: calls.append(p) or real(p, **kw))
    exists = []
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p, **kw: exists.append(p) or real_exists(p, **kw))
    names = [f"{n}/x.jpg" for n in range(300)]
    paths = plan(album(*names), tmp_path, name_template="{name}.{ext}")
    assert paths == ["x.jpg", *(f"x ({n}).jpg" for n in range(1, 300))]
    assert len(calls) < 1000 and len(exists) < 2000


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0)])
def test_overwrite_does_not_pile_up_numbered_copies(fake_site, order):
    def pages():
        result = album("c0/1.jpg", "c1/1.jpg", "c2/1.jpg")
        for i, f in enumerate(result.files):
            f.meta["data"] = f"page {i}".encode()
        result.files = [result.files[i] for i in current]
        return result

    current = (0, 1, 2)
    fake_site.result = pages
    rules = {"extension_rules": [{"extension": "jpg", "target_folder": "Img"}]}
    for job in ("a", "a", "b"):
        if job == "b":
            current = order
        assert fake_site.run("--on-duplicate", "overwrite", job=job, cfg=rules)[0] == 0
        files = {p.name: p.read_text() for p in (fake_site.out / "Img").iterdir()}
        assert files == {"1.jpg": "page 0", "1 (1).jpg": "page 1", "1 (2).jpg": "page 2"}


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


def test_processes_that_find_a_damaged_table_agree_on_one_owner(tmp_path):
    code = (
        "import sys, time; from udl.store.claims import live_claims\n"
        "c = live_claims(); print('ready', flush=True); sys.stdin.readline()\n"
        "print(c.take('x'), c._broken, flush=True); sys.stdin.readline(); c.close()"
    )
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}
    folder = live_claims()._folder
    folder.mkdir(parents=True)
    for _ in range(4):
        (folder / "claims.sqlite3").write_bytes(b"not a database" * 400)
        procs = [subprocess.Popen([sys.executable, "-c", code], **pipes) for _ in range(4)]
        assert [p.stdout.readline().strip() for p in procs] == ["ready"] * 4
        for p in procs:
            p.stdin.write("\n")
            p.stdin.flush()
        answers = sorted(p.stdout.readline().strip() for p in procs)
        for p in procs:
            p.communicate("\n")
        assert answers == ["False False"] * 3 + ["True False"]


def test_a_partly_destroyed_table_still_has_one_owner_per_name():
    code = (
        "import sys; from udl.store.claims import live_claims\n"
        "c = live_claims(); print('ready', flush=True); sys.stdin.readline()\n"
        "print(c.take('x'), c._broken, flush=True); sys.stdin.readline(); c.close()"
    )
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "text": True}
    with live_claims() as claims:
        for n in range(300):
            assert claims.take(f"n{n}")
        table = claims._folder / "claims.sqlite3"
        size = table.stat().st_size
    good_page = table.read_bytes()[:4096]
    for _ in range(4):
        table.write_bytes(good_page + b"\xa5" * (size - 4096))
        procs = [subprocess.Popen([sys.executable, "-c", code], **pipes) for _ in range(10)]
        assert [p.stdout.readline().strip() for p in procs] == ["ready"] * 10
        for p in procs:
            p.stdin.write("\n")
            p.stdin.flush()
        answers = sorted(p.stdout.readline().strip() for p in procs)
        for p in procs:
            p.communicate("\n")
        assert answers == ["False False"] * 9 + ["True False"]


def test_a_busy_table_is_not_tried_again(monkeypatch, capsys):
    calls = []

    def busy(self, key):
        calls.append(key)
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    monkeypatch.setattr(live_claims, "_take", busy)
    with live_claims() as claims:
        assert claims.take("x")
    assert len(calls) == 1 and "cannot lock" in capsys.readouterr().err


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


@pytest.mark.parametrize("damage", [b"\0" * 4096, b"not a database" * 400, "cut"])
def test_damaged_claims_file_is_replaced(tmp_path, damage, capsys):
    with live_claims() as claims:
        for n in range(200):
            assert claims.take(f"n{n}")
    table = claims._folder / "claims.sqlite3"
    table.write_bytes(table.read_bytes()[:5000] if damage == "cut" else damage)
    with live_claims() as first, live_claims() as second:
        assert first.take("x")
        assert not second.take("x")
    assert list(claims._folder.glob("*.lock")) == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("history", [[], ["--no-history"]])
def test_downloads_work_without_a_place_for_claims(fake_site, tmp_path, monkeypatch, history):
    blocked = tmp_path / "blocked"
    blocked.write_text("a file, so no folder can be made here")
    monkeypatch.setenv("UDL_DATA_DIR", str(blocked))
    fake_site.result = lambda: album("a.bin", "a.bin")
    code, _ = fake_site.run(*history)
    assert code == 0
    assert sorted(p.name for p in fake_site.out.iterdir()) == ["a (1).bin", "a.bin"]
    assert fake_site.err.count("warning: cannot lock") == 1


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
    connect(tmp_path / "q.sqlite3").close()  # not about creating the tables twice at once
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
    state = SimpleNamespace(result=None, fail=set(), crash=None, planted={}, stop={}, gets=0,
                            unnamed=0, before={})  # fmt: skip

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
                if i in state.before:
                    state.before.pop(i)()
                if i in state.stop:
                    raise state.stop[i]
                dest.parent.mkdir(parents=True, exist_ok=True)
                state.gets += 1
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
            return ok, failed + state.unnamed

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
        printed = capsys.readouterr()
        state.err = printed.err
        return code, [json.loads(line) for line in printed.out.splitlines()]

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


def test_no_nfo_beside_the_file_of_someone_else(fake_site):
    fake_site.result = lambda: album("a.mp4", "b.mp4")
    fake_site.fail, fake_site.planted = {0}, {0: b"someone else's"}
    assert fake_site.run("--write-nfo")[0] == 1
    assert sorted(p.name for p in fake_site.out.iterdir()) == ["a.mp4", "b.mp4", "b.nfo"]


def test_files_downloaded_before_get_no_new_nfo(fake_site):
    fake_site.result = lambda: album("a.mp4")
    assert fake_site.run()[0] == 0
    fake_site.result = lambda: album("a.mp4", "b.mp4")
    assert fake_site.run("--write-nfo", job="k")[0] == 0
    assert sorted(p.name for p in fake_site.out.iterdir()) == ["a.mp4", "b.mp4", "b.nfo"]


def test_a_job_resumed_while_it_stops_stays_queued(fake_site, tmp_path):
    """paused during a long scan, then queued again before the scan ends."""
    fake_site.result = lambda: album("a.bin")
    script = tmp_path / "resume.py"
    script.write_text(
        "import sqlite3, time\n"
        f"db = sqlite3.connect({str(tmp_path / 't.sqlite3')!r}, timeout=10)\n"
        "db.execute(\"update queue_jobs set status='paused'\"); db.commit()\n"
        "time.sleep(2)\n"
        "db.execute(\"update queue_jobs set status='queued'\"); db.commit()\n"
    )
    command = f'"{sys.executable}" "{script}" {{path}}'
    code, events = fake_site.run("--post-cmd", command)
    assert (code, events[-1]["ev"], events[-1]["status"]) == (130, "cancel", "queued")
    assert load_queue_job(fake_site.db(), "j").status == "queued"
    assert fake_site.run()[0] == 0


def test_a_failed_file_skipped_by_a_rule_is_not_downloaded(fake_site):
    fake_site.result = lambda: album("v.bin")
    fake_site.fail = {0}
    assert fake_site.run()[0] == 1
    skip = {"id": "r", "match": {"extensions": ["bin"]}, "action": {"type": "skip"}}
    fake_site.fail = set()
    assert fake_site.run(cfg={"rules": [skip]})[0] == 0
    row = fake_site.db().execute("select status, path from history_files").fetchone()
    assert tuple(row) == ("skipped", None)
    assert fake_site.run(job="k")[0] == 0
    assert (fake_site.out / "v.bin").is_file()
    # a file that was downloaded keeps its path
    assert fake_site.run(job="k", cfg={"rules": [skip]})[0] == 0
    row = fake_site.db().execute("select path from history_files where job_id = 'k'").fetchone()
    assert row[0] == str(fake_site.out / "v.bin")


to_img = {"extension_rules": [{"extension": "jpg", "target_folder": "Img"}]}


@pytest.mark.parametrize("fail", [set(), {0, 1}])
def test_overwrite_only_replaces_the_name_it_was_asked_for(fake_site, fail):
    img = fake_site.out / "Img"
    img.mkdir(parents=True)
    (img / "1.jpg").write_text("old")
    (img / "1 (1).jpg").write_text("mine")
    fake_site.result = lambda: album("a/1.jpg", "b/1.jpg")
    fake_site.fail = fail
    fake_site.run("--on-duplicate", "overwrite", cfg=to_img)
    files = {p.name: p.read_text() for p in img.iterdir()}
    if fail:
        assert files == {"1.jpg": "old", "1 (1).jpg": "mine"}
    else:
        assert files == {"1.jpg": "x", "1 (1).jpg": "mine", "1 (2).jpg": "x"}


def test_overwrite_keeps_what_replaced_an_earlier_download(fake_site):
    fake_site.result = lambda: album("a/1.jpg", "b/1.jpg")
    args = ("--on-duplicate", "overwrite")
    fake_site.run(*args, cfg=to_img)
    (fake_site.out / "Img/1 (1).jpg").write_text("mine now")
    for job in ("j", "k"):
        fake_site.run(*args, job=job, cfg=to_img)
        assert (fake_site.out / "Img/1 (1).jpg").read_text() == "mine now"


def test_the_file_to_overwrite_survives_a_killed_job(fake_site, tmp_path):
    fake_site.out.mkdir()
    old = fake_site.out / "a.bin"
    old.write_text("old")
    fake_site.result = lambda: album("a.bin")
    conn = connect(tmp_path / "t.sqlite3")
    prepare_download(  # nothing after this: killed
        conn, job_id="j", url="u", output_dir=fake_site.out, result=album("a.bin"),
        on_duplicate="overwrite", config=udl_config(),
    )  # fmt: skip
    assert [p.read_text() for p in fake_site.out.iterdir()] == ["old"]
    fake_site.fail = {0}
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 1
    assert {p.name: p.read_text() for p in fake_site.out.iterdir()} == {"a.bin": "old"}


def test_an_nfo_of_the_user_is_kept(fake_site):
    fake_site.out.mkdir()
    (fake_site.out / "a.nfo").write_text("mine")
    fake_site.result = lambda: album("a.mp4", "b.mp4")
    for _ in range(2):  # its own one may be written again
        assert fake_site.run("--write-nfo", "--on-duplicate", "overwrite")[0] == 0
    assert (fake_site.out / "a.nfo").read_text() == "mine"
    assert (fake_site.out / "b.nfo").is_file()


def names_in(folder):
    return {p.name: p.read_text() for p in folder.iterdir()}


@pytest.mark.parametrize("options", [["--sha256", "0" * 64], ["--exec-cmd", "exit 3"]])
def test_retries_after_a_failed_check_add_no_copies(fake_site, options):
    fake_site.out.mkdir()
    (fake_site.out / "a.bin").write_text("mine")
    fake_site.result = lambda: album("a.bin")
    for _ in range(3):
        assert fake_site.run("--on-duplicate", "overwrite", *options)[0] == 1
        assert names_in(fake_site.out) == {"a.bin": "x", "a (1).bin": "mine"}
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "a (1).bin": "mine"}


def old_and_new(fake_site):
    """an album in overwrite mode; the user has an a.bin, b.bin is new."""
    fake_site.out.mkdir()
    (fake_site.out / "a.bin").write_text("mine")
    fake_site.result = lambda: album("a.bin", "b.bin")


def stop_early(fake_site, monkeypatch, how):
    """a run that ends after a.bin is complete, before it is checked."""
    args = ["--on-duplicate", "overwrite"]
    with monkeypatch.context() as patch:
        if how == "pause":  # noticed when the checks begin

            def verify(*_args, cancel, **_kwargs):
                cancel.set()
                return {}, 0

            patch.setattr(cli, "post_download_verify", verify)
        elif how == "another file fails":
            fake_site.crash = "boom"
        else:
            args += ["--checksum", "sha256:zz"]
        assert fake_site.run(*args)[0] != 0
        fake_site.crash = None
    with fake_site.db() as conn:  # what "resume" does
        conn.execute("update queue_jobs set status = 'queued'")
    # nothing is hidden, and nothing is lost
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x", "a (1).bin": "mine"}


stops = pytest.mark.parametrize("how", ["pause", "another file fails", "invalid checksum"])


@stops
@pytest.mark.parametrize("times", [1, 2])
def test_the_old_file_waits_for_the_checks_of_the_next_run(fake_site, monkeypatch, how, times):
    old_and_new(fake_site)
    for _ in range(times):
        stop_early(fake_site, monkeypatch, how)
    assert fake_site.run("--on-duplicate", "overwrite", "--sha256", "0" * 64)[0] == 1
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x", "a (1).bin": "mine"}
    # that was the decision: a later success does not take it back
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x", "a (1).bin": "mine"}


@stops
def test_no_copy_stays_when_the_next_run_succeeds(fake_site, monkeypatch, how):
    old_and_new(fake_site)
    for _ in range(2):
        stop_early(fake_site, monkeypatch, how)
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x"}
    options = fake_site.db().execute("select options_json from queue_jobs").fetchone()[0]
    assert json.loads(options)["replaced"] == []


def test_the_old_file_comes_back_when_the_new_one_is_gone(fake_site, monkeypatch):
    old_and_new(fake_site)
    stop_early(fake_site, monkeypatch, "pause")
    (fake_site.out / "a.bin").unlink()
    fake_site.fail = {0}
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 1
    assert names_in(fake_site.out) == {"a.bin": "mine", "b.bin": "x"}


def test_a_checked_download_survives_a_worse_one(fake_site):
    """the server sends something else when the job is tried again."""
    data = {"data": b"good"}

    def result():
        files = album("a.bin", "b.bin")
        files.files[0].meta.update(data)
        return files

    fake_site.result = result
    fake_site.fail = {1}
    args = ["--on-duplicate", "overwrite", "--sha256", hashlib.sha256(b"good").hexdigest()]
    assert fake_site.run(*args)[0] == 1
    assert names_in(fake_site.out) == {"a.bin": "good"}
    data["data"] = b"worse"
    for _ in range(2):
        assert fake_site.run(*args)[0] == 1
        assert names_in(fake_site.out) == {"a.bin": "worse", "a (1).bin": "good"}


def test_a_file_the_user_named_udl_old_is_kept(fake_site, tmp_path):
    fake_site.out.mkdir()
    (fake_site.out / "a.bin.udl-old").write_text("mine")
    fake_site.result = lambda: album("a.bin")
    for job in ("j", "j", "k"):
        assert fake_site.run("--on-duplicate", "overwrite", job=job)[0] == 0
        assert names_in(fake_site.out) == {"a.bin": "x", "a.bin.udl-old": "mine"}


def killed_while_planning(fake_site, tmp_path, job):
    conn = connect(tmp_path / "t.sqlite3")
    prepare_download(
        conn, job_id=job, url="u", output_dir=fake_site.out, result=album("a.bin"),
        on_duplicate="overwrite", config=udl_config(),
    )  # fmt: skip


def test_another_job_leaves_the_old_file_of_a_killed_one(fake_site, tmp_path):
    fake_site.out.mkdir()
    (fake_site.out / "a.bin").write_text("mine")
    fake_site.result = lambda: album("a.bin")
    killed_while_planning(fake_site, tmp_path, "killed")
    assert fake_site.run("--on-duplicate", "overwrite", job="other")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "a.bin.udl-old": "mine"}
    # the killed job gives it back; the place is taken now
    fake_site.fail = {0}
    assert fake_site.run("--on-duplicate", "overwrite", job="killed")[0] == 1
    assert names_in(fake_site.out) == {"a.bin": "x", "a (1).bin": "mine"}


def test_a_killed_job_deletes_the_old_files_it_moved(fake_site, tmp_path, monkeypatch):
    """killed after two of three files, again and again."""
    fake_site.out.mkdir()
    for name in "abc":
        (fake_site.out / f"{name}.bin").write_text("old")
    fake_site.result = lambda: album("a.bin", "b.bin", "c.bin")
    with monkeypatch.context() as patch:

        def killed(*_args, **_kwargs):
            raise SystemExit("killed")

        patch.setattr(cli, "finalize_download", killed)
        for _ in range(3):
            with pytest.raises(SystemExit):
                fake_site.run("--on-duplicate", "overwrite")
            assert sum(text == "old" for text in names_in(fake_site.out).values()) == 3
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x", "c.bin": "x"}


def test_a_locked_file_puts_the_others_back(fake_site, monkeypatch):
    fake_site.out.mkdir()
    for name in ("a.bin", "b.bin"):
        (fake_site.out / name).write_text("mine")
    fake_site.result = lambda: album("a.bin", "b.bin")
    real = Path.rename

    def rename(path, target):
        if path.name == "b.bin":
            raise PermissionError(13, "locked")
        return real(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", rename)
        with pytest.raises(PermissionError):
            fake_site.run("--on-duplicate", "overwrite")
    assert names_in(fake_site.out) == {"a.bin": "mine", "b.bin": "mine"}
    assert fake_site.run("--on-duplicate", "overwrite")[0] == 0
    assert names_in(fake_site.out) == {"a.bin": "x", "b.bin": "x"}


def test_a_full_disk_puts_the_old_files_back(fake_site, monkeypatch):
    fake_site.out.mkdir()
    for name in ("a.bin", "b.bin"):
        (fake_site.out / name).write_text("mine")
    fake_site.result = lambda: album("a.bin", "b.bin")
    fake_site.fail = {0, 1}

    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr("udl.session.record_file_done", full)
    with pytest.raises(sqlite3.OperationalError):
        fake_site.run("--on-duplicate", "overwrite")
    assert names_in(fake_site.out) == {"a.bin": "mine", "b.bin": "mine"}


# --- archives of a job that is tried again ---


def zipped(text="in"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as zf:
        zf.writestr("in.txt", text)
    return data.getvalue()


def archives(*names, data=None):
    result = album(*names)
    for f in result.files:
        f.meta["data"] = zipped(f.name) if data is None else data
    return result


def tree(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


def resume(fake_site):
    with fake_site.db() as conn:
        conn.execute("update queue_jobs set status = 'queued'")


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
@pytest.mark.parametrize("how", ["command fails", "pause"])
@pytest.mark.parametrize("extra", [[], ["--extract-to", "same_folder"], ["--extract-delete-zip"]])
def test_a_retry_does_not_unpack_again(fake_site, monkeypatch, how, extra, mode):
    if mode == "overwrite" and how == "pause" and "--extract-delete-zip" in extra:
        pytest.skip("overwrite mode downloads finished files again")
    fake_site.result = lambda: archives("a.zip", "b.zip")
    args = ["--auto-extract", *extra, "--pp-order", "extract,av", "--on-duplicate", mode]
    verify = cli.post_download_verify

    def stopped(*args, cancel, **kwargs):
        found = verify(*args, cancel=None, **kwargs)
        cancel.set()
        return found

    for _ in range(3):
        if how == "command fails":
            assert fake_site.run(*args, "--post-cmd", "exit 3")[0] == 1
        else:
            with monkeypatch.context() as patch:
                patch.setattr(cli, "post_download_verify", stopped)
                code = fake_site.run(*args)[0]
            resume(fake_site)
            if "--extract-delete-zip" in extra:
                break  # nothing is left to do
            assert code == 130
        assert (fake_site.out / "a.zip").exists()
    assert fake_site.run(*args)[0] == 0
    texts = [p for p in tree(fake_site.out) if p.endswith(".txt")]
    same = "same_folder" in extra
    assert texts == (["in (1).txt", "in.txt"] if same else ["a/in.txt", "b/in.txt"])
    zips = [p for p in tree(fake_site.out) if p.endswith(".zip")]
    assert zips == ([] if "--extract-delete-zip" in extra else ["a.zip", "b.zip"])
    # known as downloaded, and nothing is missing
    assert fake_site.gets == 2
    if mode == "skip":
        assert fake_site.run(*args, job="k")[0] == 0 and fake_site.gets == 2
    assert scan_repair(fake_site.db(), include_orphans=False).issues == []


@pytest.mark.parametrize("mode", ["skip", "overwrite"])
@pytest.mark.parametrize("extension", ["txt", "jpg"])
def test_a_retry_with_a_rule_and_a_template_adds_no_copies(fake_site, extension, mode):
    fake_site.result = lambda: archives("a.zip")
    # without an id, like rules that were written by hand
    cfg = {"rules": [{"extension": extension, "target_folder": "Pics"}]}
    args = ["--auto-extract", "--move-template", "S/{title}.{ext}", "--on-duplicate", mode]
    for _ in range(3):
        assert fake_site.run(*args, "--exec-cmd", "exit 3", cfg=cfg)[0] == 1
    assert len([p for p in tree(fake_site.out) if p.endswith(".txt")]) == 1
    assert fake_site.gets == 1


def test_a_failed_file_does_not_unpack_the_other_archives_again(fake_site):
    fake_site.result = lambda: archives("a.zip", "b.zip")
    args = ["--auto-extract", "--on-duplicate", "overwrite"]
    fake_site.fail = {1}
    for times in (1, 2, 3):
        assert fake_site.run(*args)[0] == 1
        assert fake_site.gets == 1 + times
    fake_site.fail = set()
    assert fake_site.run(*args)[0] == 0
    assert [p for p in tree(fake_site.out) if p.endswith(".txt")] == ["a/in.txt", "b/in.txt"]
    # a finished job that is started again gets everything anew
    gets = fake_site.gets
    assert fake_site.run(*args)[0] == 0 and fake_site.gets == gets + 2


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("why", ["download", "command"])
def test_a_retry_in_overwrite_mode_sees_a_new_version_of_an_archive(fake_site, why, shared):
    """the listed sizes are rounded, and so differ from those of the files."""
    text = "v1"

    def result():
        found = archives("a.zip", "b.zip")
        for f, listed in zip(found.files, (len(text) * 1000, 5000), strict=True):
            f.size = listed
        found.files[0].meta["data"] = zipped(text)
        if shared:
            found.files[1].metadata = found.files[0].metadata
        return found

    fake_site.result = result
    args = ["--auto-extract", "--on-duplicate", "overwrite"]
    if why == "download":
        fake_site.fail = {1}
        again = 1  # b.zip
    else:
        args += ["--exec-cmd", "exit 3"]
        again = 0
    assert fake_site.run(*args)[0] == 1
    for _ in range(3):
        gets = fake_site.gets
        assert fake_site.run(*args)[0] == 1
        assert fake_site.gets == gets + again
    unpacked = {"a/in.txt"} if why == "download" else {"a/in.txt", "b/in.txt"}
    assert {p for p in tree(fake_site.out) if p.endswith(".txt")} == unpacked

    text = "version two"
    gets = fake_site.gets
    assert fake_site.run(*args)[0] == 1
    assert fake_site.gets == gets + again + 1
    assert "version two" in {p.read_text() for p in fake_site.out.glob("a*/in.txt")}
    # and that one is kept
    assert fake_site.run(*args)[0] == 1
    assert fake_site.gets == gets + 2 * again + 1


def moved_to(folder):
    return {"extension_rules": [{"extension": "txt", "target_folder": folder}]}


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
@pytest.mark.parametrize(
    ("first", "then", "place"),
    [
        (([], None), (["--extract-to", "same_folder"], None), "in.txt"),
        (([], None), (["--move-template", "S/{title}.{ext}"], None), "S/"),
        (([], moved_to("A")), ([], moved_to("B")), "B/in.txt"),
    ],
)
@pytest.mark.parametrize("extra", [[], ["--extract-delete-zip"]])
def test_new_settings_unpack_to_the_new_place(
    fake_site, monkeypatch, mode, first, then, place, extra
):
    fake_site.result = lambda: archives("a.zip")
    args = ["--auto-extract", "--on-duplicate", mode]
    verify = cli.post_download_verify

    def stopped(*args, cancel, **kwargs):
        found = verify(*args, cancel=None, **kwargs)
        cancel.set()
        return found

    with monkeypatch.context() as patch:
        patch.setattr(cli, "post_download_verify", stopped)
        assert fake_site.run(*args, *first[0], cfg=first[1])[0] == 130
    resume(fake_site)
    assert fake_site.run(*args, *extra, *then[0], cfg=then[1])[0] == 0
    assert any(p.startswith(place) and p.endswith(".txt") for p in tree(fake_site.out))


def test_an_archive_with_a_wrong_checksum_is_downloaded_again(fake_site):
    fake_site.result = lambda: archives("a.zip")
    args = ["--auto-extract", "--on-duplicate", "overwrite", "--pp-order", "extract,checksum"]
    for times in (1, 2):
        assert fake_site.run(*args, "--checksum", "sha256:" + "0" * 64)[0] == 1
        assert fake_site.gets == times


def test_what_was_unpacked_is_not_used_for_a_new_archive(fake_site):
    fake_site.result = lambda: archives("a.zip", data=zipped("old!"))
    args = ["--auto-extract", "--exec-cmd", "exit 3"]
    assert fake_site.run(*args)[0] == 1
    (fake_site.out / "a.zip").unlink()
    fake_site.result = lambda: archives("a.zip", data=zipped("new!"))  # the same size
    assert fake_site.run(*args)[0] == 1
    assert (fake_site.out / "a/in.txt").read_text() == "old!"
    assert (fake_site.out / "a (1)/in.txt").read_text() == "new!"


def test_unpacks_again_when_a_file_is_gone(fake_site):
    fake_site.result = lambda: archives("a.zip")
    assert fake_site.run("--auto-extract", "--exec-cmd", "exit 3")[0] == 1
    (fake_site.out / "a/in.txt").unlink()
    assert fake_site.run("--auto-extract")[0] == 0
    assert (fake_site.out / "a/in.txt").exists()


# --- files that a command takes away ---


@pytest.mark.parametrize("extra", [[], ["--move-template", "S/{title}.{ext}"]])
def test_a_file_moved_by_a_command_is_not_missing(fake_site, tmp_path, extra):
    fake_site.result = lambda: album("a.bin", "b.bin")
    code = "import os,sys; os.remove(sys.argv[1])"
    command = f'"{sys.executable}" -c "{code}" {{path}}'
    assert fake_site.run("--exec-cmd", command, *extra)[0] == 0
    assert tree(fake_site.out) == []
    conn = fake_site.db()
    assert [tuple(r) for r in conn.execute("select status, path from history_files")] == [
        ("done", None)
    ] * 2
    assert scan_repair(conn, include_orphans=False).issues == []
    gets = fake_site.gets
    assert fake_site.run(job="k")[0] == 0 and fake_site.gets == gets


@pytest.mark.parametrize("bad", ["download", "command"])
def test_a_failed_file_does_not_repeat_those_a_command_took(fake_site, bad):
    fake_site.result = lambda: album("a.bin", "b.bin", "c.bin")
    code = "import os,sys; p=sys.argv[1]; sys.exit(3) if 'c.' in p else os.remove(p)"
    command = f'"{sys.executable}" -c "{code}" {{path}}'
    fake_site.fail = {2} if bad == "download" else set()
    for times in (1, 2, 3):
        assert fake_site.run("--exec-cmd", command)[0] == 1
        # skip mode keeps the file whose command failed
        assert fake_site.gets == (2 + times if bad == "download" else 3)
    issues = scan_repair(fake_site.db(), include_orphans=False).issues
    assert not {"a.bin", "b.bin"} & {Path(i.path).name for i in issues if i.path}


@pytest.mark.parametrize("comes_back", [False, True])
@pytest.mark.parametrize("last_fails", [False, True])
def test_files_on_a_disk_that_was_unplugged_are_not_done(
    fake_site, tmp_path, comes_back, last_fails
):
    fake_site.result = lambda: album("0.bin", "1.bin", "2.bin")
    command, scanned = hook(tmp_path)

    def unplug():
        fake_site.out.rename(tmp_path / "unplugged")
        if comes_back:
            fake_site.out.mkdir()

    fake_site.before = {2: unplug}
    fake_site.fail = {2} if last_fails else set()
    fake_site.run("--post-cmd", command)
    assert not {"0.bin", "1.bin"} & set(scanned())
    fake_site.fail, fake_site.stop = set(), {}
    before = fake_site.gets
    assert fake_site.run("--post-cmd", command)[0] == 0
    assert fake_site.gets - before >= 2
    assert sorted(set(scanned())) == ["0.bin", "1.bin", "2.bin"]
    assert names_in(fake_site.out) == dict.fromkeys(["0.bin", "1.bin", "2.bin"], "x")


def test_files_that_go_with_their_folder_while_a_command_runs_are_not_done(fake_site, tmp_path):
    fake_site.result = lambda: album("0.bin", "1.bin")
    code = f"import os; os.rename({str(fake_site.out)!r}, {str(tmp_path / 'gone')!r})"
    script = tmp_path / "unplug.py"
    script.write_text(code)
    fake_site.run("--exec-cmd", f'"{sys.executable}" "{script}"')
    assert fake_site.run()[0] == 0
    assert fake_site.gets == 4 and set(names_in(fake_site.out)) == {"0.bin", "1.bin"}


def test_a_failure_without_a_name_marks_nothing_as_done(fake_site):
    fake_site.result = lambda: album("a.bin", "b.bin")
    command = f'"{sys.executable}" -c "import os,sys; os.remove(sys.argv[1])" {{path}}'
    fake_site.unnamed = 1
    assert fake_site.run("--exec-cmd", command)[0] == 1
    fake_site.unnamed = 0
    assert fake_site.run()[0] == 0
    assert fake_site.gets == 4


def test_a_finished_file_that_is_there_keeps_its_path(fake_site):
    fake_site.result = lambda: album("a.bin")
    fake_site.run()
    conn = fake_site.db()
    session._forget_removed_file(conn, "j", 0)
    assert conn.execute("select path from history_files").fetchone()[0]


# --- the old file of one item and the planned name of another ---


@pytest.mark.parametrize("error", [InterruptedError("cancelled"), RuntimeError("boom")])
def test_an_old_file_is_not_recorded_as_a_download(fake_site, error):
    fake_site.out.mkdir()
    (fake_site.out / "a.bin").write_text("mine")
    result = album("a.bin", "a.bin")
    fake_site.result = lambda: result
    fake_site.stop = {1: error}
    assert fake_site.run("--on-duplicate", "overwrite")[0] != 0
    assert names_in(fake_site.out) == {"a.bin": "x", "a (1).bin": "mine"}
    conn = fake_site.db()
    paths = conn.execute("select path from history_files where status = 'downloaded'")
    assert [Path(r[0]).name for r in paths] == ["a.bin"]
    delete_history(conn, ["j"], delete_files=True)
    assert names_in(fake_site.out) == {"a (1).bin": "mine"}


# --- what a stopped job left at the same name ---


def leave_part(path, total):
    part = path.with_name(path.name + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"other")
    save_part_info(part, part_info(total=total))
    return part


@pytest.mark.parametrize(
    ("total", "job_continues", "kept"),
    [(1000, False, False), (150, False, True), (1000, True, True)],
)
def test_only_a_part_that_blocks_the_download_is_dropped(
    fake_site, total, job_continues, kept
):
    result = album("a.bin")
    result.files[0].size = 100
    fake_site.result = lambda: result
    if job_continues:
        fake_site.fail = {0}
        fake_site.run()
        fake_site.fail = set()
    part = leave_part(fake_site.out / "a.bin", total)
    assert fake_site.run()[0] == 0
    assert part.exists() is kept


def test_a_known_file_leaves_the_part_of_another_job(fake_site):
    result = album("a.bin")
    result.files[0].size = 100
    fake_site.result = lambda: result
    assert fake_site.run()[0] == 0
    part = leave_part(fake_site.out / "a.bin", 1000)
    assert fake_site.run(job="k")[0] == 0
    assert part.exists()


# --- unfinished aria2 downloads of older versions ---


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
@pytest.mark.parametrize("status", ["downloaded", "error"])
def test_an_unfinished_aria2_file_is_downloaded_again(fake_site, mode, status):
    fake_site.result = lambda: album("a.bin")
    fake_site.run()
    file = fake_site.out / "a.bin"
    control = fake_site.out / "a.bin.aria2"
    file.write_bytes(b"\0")
    with fake_site.db() as conn:
        conn.execute("update history_files set status = ?", (status,))
        conn.execute("update history_jobs set status = 'cancelled'")
        conn.execute("update queue_jobs set status = 'queued'")
    control.write_text("state")
    # somebody else's
    others = [fake_site.out / "z.bin", fake_site.out / "z.bin.aria2"]
    for path in others:
        path.write_text("other")
    assert fake_site.run("--on-duplicate", mode)[0] == 0
    assert file.read_text() == "x"
    assert not control.exists() and all(path.exists() for path in others)


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
@pytest.mark.parametrize("bad", ["download", "size"])
def test_a_file_somebody_else_downloads_with_aria2_is_kept(fake_site, mode, bad):
    fake_site.result = lambda: album("a.bin")
    if bad == "download":  # no size is known then
        fake_site.fail = {0}
    fake_site.run()
    with fake_site.db() as conn:
        conn.execute("update history_files set status = 'error'")
        assert (conn.execute("select size from history_files").fetchone()[0] is None) == (
            bad == "download"
        )
    file, control = fake_site.out / "a.bin", fake_site.out / "a.bin.aria2"
    fake_site.out.mkdir(exist_ok=True)
    file.write_text("somebody else's")
    control.write_text("state")
    resume(fake_site)
    fake_site.fail = {0}
    fake_site.run("--on-duplicate", mode)
    assert "somebody else's" in names_in(fake_site.out).values() and control.exists()


# --- broken archives ---


def repair_archive(fake_site, issue):
    fixed = apply_repair_actions(fake_site.db(), action="requeue", issues=[issue])
    return fixed["ok"][0]["queue"]["id"]


def broken_archives(fake_site):
    scan = scan_repair(fake_site.db(), include_orphans=False)
    return [i.to_dict() for i in scan.issues if i.kind == "extract_failed"]


@pytest.mark.parametrize("extra", [[], ["--extract-delete-zip"]])
def test_a_requeued_archive_is_not_listed_any_more(fake_site, extra):
    args = ["--auto-extract", *extra]
    fake_site.result = lambda: archives("a.zip", data=b"PK\x03\x04 broken")
    assert fake_site.run(*args)[0] == 1
    (issue,) = broken_archives(fake_site)
    fake_site.result = lambda: archives("a.zip")
    assert fake_site.run(*args, job=repair_archive(fake_site, issue))[0] == 0
    assert broken_archives(fake_site) == []


def test_another_deleted_archive_does_not_hide_a_broken_one(fake_site):
    """files without an id share the URL of their folder."""

    def result(broken):
        files = archives("a.zip", "b.zip")
        files.files[0].meta["data"] = b"PK\x03\x04 broken"
        for f in files.files:
            f.metadata.item_id = None
            f.metadata.canonical_url = "http://x/f"
        files.files = files.files if broken else files.files[1:]
        return files

    fake_site.result = lambda: result(True)
    args = ["--auto-extract", "--extract-delete-zip"]
    assert fake_site.run(*args)[0] == 1
    (issue,) = broken_archives(fake_site)
    job = repair_archive(fake_site, issue)
    fake_site.result = lambda: result(False)
    fake_site.run(*args, "--on-duplicate", "rename", job=job)
    assert len(broken_archives(fake_site)) == 1


# --- direct links with the real download engine ---


@pytest.fixture
def links(tmp_path, monkeypatch, capsys):
    """`udl get` for links of a local server; "/get/x" leads to "/files/x".

    "/once/x" does so for one request, "/next/x" leads to another file each time.
    """
    state = SimpleNamespace(files={}, ranges=[], type="application/octet-stream", used=0)

    class handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.reply()

        def do_GET(self):
            self.reply()

        def reply(self):
            _, folder, name = self.path.split("/")
            if folder in ("get", "once", "next"):
                state.used += 1
                if folder == "once" and state.used > 1:
                    self.send_error(403)
                    return
                if folder == "next":
                    name = f"{state.used}.bin"
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{srv.server_port}/files/{name}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = state.files[name]
            total, wanted = len(data), self.headers.get("Range")
            begin = 0
            if wanted:
                first, _, last = wanted.removeprefix("bytes=").partition("-")
                begin = int(first)
                if begin >= total:
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = data[begin : int(last or total) + 1]
            self.send_response(206 if wanted else 200)
            self.send_header("Content-Type", state.type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", '"v1"')
            self.send_header("Content-Length", str(len(data)))
            if wanted:
                self.send_header("Content-Range", f"bytes {begin}-{begin + len(data) - 1}/{total}")
            self.end_headers()
            if self.command == "GET":
                if data and wanted != "bytes=0-0":
                    state.ranges.append(begin)
                self.wfile.write(data)

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("UDL_GALLERY_DL_ENABLED", "0")
    monkeypatch.setenv("UDL_YTDLP_ENABLED", "0")
    config = tmp_path / "cfg.json"

    def run(path, *args, job="j", cfg=None):
        config.write_text(json.dumps(cfg or {}))
        code = cli.main(
            ["--db", str(tmp_path / "t.sqlite3"), "get",
             f"http://127.0.0.1:{srv.server_port}/{path}", "-o", str(tmp_path / "out"),
             "--config", str(config), "--json", "--job-id", job, "--retries", "2", *args]
        )  # fmt: skip
        return code, capsys.readouterr().out

    state.run, state.out, state.port = run, tmp_path / "out", srv.server_port
    state.db = lambda: connect(tmp_path / "t.sqlite3")
    yield state
    srv.shutdown()
    srv.server_close()


def leave_large_part(dest, how, data, *, etag='"other"'):
    """10,000 bytes of another file, as each engine leaves them."""
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(exist_ok=True)
    half = len(data) // 2
    if how == "segments":
        part.write_bytes(data[:half] + b"\0" * (len(data) - half))
        state = segment_state(
            total=len(data), labels=[etag], next_id=2,
            segments=[segment(0, 0, half - 1, half), segment(1, half, len(data) - 1, half)],
        )  # fmt: skip
        save_state(state_path_for(part), state)
        return
    part.write_bytes(data[:half])
    save_part_info(part, part_info(len(data) if how == "one connection" else None, [etag]))


@pytest.mark.parametrize("how", ["segments", "one connection", "size unknown"])
@pytest.mark.parametrize("kind", ["application/octet-stream", "text/plain", "text/html"])
@pytest.mark.parametrize("name", ["a.bin", "a.txt", "a"])
@pytest.mark.parametrize("size", [5, 15_000])
def test_a_small_file_is_not_blocked_by_a_large_part(links, how, kind, name, size):
    if kind == "text/html" and size > 5:
        pytest.skip("may be a login page; the message says which .part to remove")
    links.files[name], links.type = b"s" * size, kind
    leave_large_part(links.out / name, how, b"o" * 20_000)
    code, printed = links.run(f"files/{name}")
    assert code == 0, printed
    assert names_in(links.out) == {name: "s" * size}


@pytest.mark.parametrize("how", ["segments", "one connection"])
def test_a_job_that_goes_on_keeps_its_progress(links, how):
    data = links.files["a.bin"] = os.urandom(20_000)
    leave_large_part(links.out / "a.bin", how, data, etag='"v1"')
    with links.db() as conn:
        conn.execute("insert into history_jobs(id, site, status) values('j', 'direct', 'error')")
    assert links.run("files/a.bin")[0] == 0
    assert (links.out / "a.bin").read_bytes() == data
    assert min(links.ranges) == 10_000


def test_links_that_older_versions_stored_are_known(links):
    """they had the address after a redirect, also as the place to download from."""
    links.files["a.bin"] = b"data"
    host = f"http://localhost:{links.port}/files/a.bin"
    item = "direct-" + hashlib.sha256(host.encode()).hexdigest()[:16]
    links.out.mkdir()
    (links.out / "a.bin").write_bytes(b"data")
    with links.db() as conn:
        conn.execute(
            "insert into history_jobs(id, site, item_id, canonical_url, source_url, status, ok)"
            " values('old', 'direct', ?, ?, ?, 'done', 1)",
            (item, host, f"http://127.0.0.1:{links.port}/get/a.bin"),
        )
        conn.execute(
            "insert into history_files(job_id, file_id, site, item_id, canonical_url, name,"
            " path, size, status) values('old', 'old:0', 'direct', ?, ?, 'a.bin', ?, 4, 'done')",
            (item, host, str(links.out / "a.bin")),
        )
    for mode in ("skip", "rename"):
        assert links.run("get/a.bin", "--on-duplicate", mode, job=mode)[0] == 0
        if mode == "skip":
            assert links.ranges == []
    assert links.run("files/a.bin", job="k")[0] == 0


@pytest.mark.parametrize("extra", [[], ["--no-segmented"]])
def test_a_link_to_another_file_each_time_gives_name_and_content_of_one(links, extra):
    links.files = {f"{n}.bin": f"file {n}".encode() for n in range(1, 40)}
    for job in ("a", "b"):
        assert links.run("next/x", *extra, job=job)[0] == 0
    found = names_in(links.out)
    assert len(found) == 2
    assert all(text == f"file {name.removesuffix('.bin')}" for name, text in found.items())


@pytest.mark.parametrize("extra", [[], ["--no-segmented"]])
def test_a_link_that_works_once_can_be_downloaded(links, extra):
    links.files["a.bin"] = b"data"
    assert links.run("once/a.bin", *extra)[0] == 0
    assert names_in(links.out) == {"a.bin": "data"}


def test_a_rule_for_the_host_after_a_redirect_still_matches(links):
    links.files["a.bin"] = b"data"
    rule = {"host": "localhost", "match_target": "download", "target_folder": "CDN"}
    assert links.run("get/a.bin", cfg={"site_rules": [rule]})[0] == 0
    assert tree(links.out) == ["CDN/a.bin"]
