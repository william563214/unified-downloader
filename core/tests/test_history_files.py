"""what history says about a file must match what is on disk."""

from __future__ import annotations

import functools
import json
import os
import threading
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from udl import cli
from udl.config import udl_config
from udl.extractors.base import extract_result, extracted_file
from udl.metadata import item_metadata
from udl.repair import apply_repair_actions, scan_repair
from udl.rules import parse_rules
from udl.session import finalize_download, prepare_download
from udl.store.db import connect
from udl.store.history import delete_history, update_file_sha256

folder_url = "https://example.invalid/folder"


@pytest.fixture
def conn(tmp_path):
    return connect(tmp_path / "t.sqlite3")


def run_job(conn, out, job_id, names, *, site="mega", rules=None, **cfg):
    """one job whose missing files all arrive; returns the skipped indexes."""
    result = extract_result(
        site=site,
        title="F",
        kind="folder",
        metadata=item_metadata(site=site, item_id="FOLDER", canonical_url=folder_url),
        files=[
            extracted_file(
                url=folder_url,
                name=name,
                size=10,
                metadata=item_metadata(site=site, item_id=f"h-{name}", canonical_url=folder_url),
            )
            for name in names
        ],
    )
    skip, overrides, all_skipped, _ = prepare_download(
        conn, job_id=job_id, url=folder_url, output_dir=out, result=result,
        config=udl_config(rules=parse_rules(rules or []), **cfg),
    )  # fmt: skip
    for i, f in enumerate(result.files):
        if i not in skip:
            dest = overrides.get(i, out / f.name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(os.urandom(10))
    finalize_download(
        conn, job_id=job_id, result=result, output_dir=out, ok=len(names), failed=0,
        skip_indexes=skip, file_dest_overrides=overrides,
    )  # fmt: skip
    assert all_skipped == (len(skip) == len(names))
    return skip


# --- duplicates ---


@pytest.mark.parametrize("site", ["mega", "gallerydl", "gofile"])
def test_new_files_of_a_known_folder_are_downloaded(conn, tmp_path, site):
    out = tmp_path / "out"
    assert run_job(conn, out, "j1", ["0.bin", "1.bin"], site=site) == set()
    assert run_job(conn, out, "j2", ["0.bin", "1.bin", "2.bin"], site=site) == {0, 1}
    assert (out / "2.bin").is_file()


@pytest.mark.parametrize("names", [["a.zip"], ["a.zip", "b.mp4"]])
def test_files_skipped_by_a_rule_come_back_without_it(conn, tmp_path, names):
    out = tmp_path / "out"
    rule = {"id": "r", "match": {"extensions": ["zip"]}, "action": {"type": "skip"}}
    assert run_job(conn, out, "j1", names, rules=[rule]) == {0}
    assert [i.kind for i in scan_repair(conn).issues] == []
    assert run_job(conn, out, "j2", names) == set(range(1, len(names)))
    assert (out / "a.zip").is_file()


# --- repair ---


@pytest.mark.parametrize("damage", ["missing", "truncated", "content"])
def test_requeue_downloads_a_damaged_file_again(conn, tmp_path, damage):
    out = tmp_path / "out"
    names = ["good.bin", "bad.bin"]
    run_job(conn, out, "j1", names)
    assert run_job(conn, out, "j2", names) == {0, 1}  # an extra "skipped" entry
    bad = out / "bad.bin"
    if damage == "missing":
        bad.unlink()
    else:
        bad.write_bytes(b"x" * (3 if damage == "truncated" else 10))
    issues = [i.to_dict() for i in scan_repair(conn, verify_hash=True).issues]
    assert issues and all(i["path"] == str(bad) for i in issues)

    fixed = apply_repair_actions(conn, action="requeue", issues=issues[:1])
    job_id = fixed["ok"][0]["queue"]["id"]
    assert run_job(conn, out, job_id, names) == {0}
    copies = sorted(p.name for p in out.glob("bad*"))
    assert copies == (["bad.bin"] if damage == "missing" else ["bad (1).bin", "bad.bin"])


def test_requeue_for_a_leftover_partial_keeps_good_files(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "j1", ["a.bin"])
    (out / "a.bin.part").write_bytes(b"x")
    issues = [i.to_dict() for i in scan_repair(conn, include_orphans=False).issues]
    assert [i["kind"] for i in issues] == ["partial"]
    apply_repair_actions(conn, action="requeue", issues=issues)
    assert run_job(conn, out, "j2", ["a.bin"]) == {0}


# --- delete entries with their files ---


def test_deleting_a_skipped_entry_keeps_the_file(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "first", ["a.bin"])
    run_job(conn, out, "second", ["a.bin"])
    result = delete_history(conn, ["second"], delete_files=True)
    assert (result["removed_files"], result["kept_files"]) == ([], [str(out / "a.bin")])
    assert (out / "a.bin").is_file()


@pytest.mark.parametrize("order", [["first", "second"], ["second", "first"]])
def test_deleting_both_entries_removes_the_file(conn, tmp_path, order):
    out = tmp_path / "out"
    run_job(conn, out, "first", ["a.bin"])
    run_job(conn, out, "second", ["a.bin"])
    result = delete_history(conn, order, delete_files=True)
    assert result == {
        "removed_entries": 2,
        "removed_files": [str(out / "a.bin")],
        "missing_files": [],
        "kept_files": [],
    }
    assert not (out / "a.bin").exists()


def test_deleting_a_retried_job_removes_its_own_file(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "j", ["a.bin"])
    assert run_job(conn, out, "j", ["a.bin"]) == {0}
    assert delete_history(conn, ["j"], delete_files=True)["removed_files"]
    assert not (out / "a.bin").exists()


def test_a_file_found_on_disk_is_never_deleted(conn, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.bin").write_bytes(b"mine")
    assert run_job(conn, out, "j", ["a.bin"], name_conflict="overwrite") == {0}
    delete_history(conn, ["j"], delete_files=True)
    assert (out / "a.bin").is_file()


# --- archives deleted after extraction ---


@pytest.fixture
def zip_job(tmp_path, capsys):
    root = tmp_path / "www"
    root.mkdir()
    with zipfile.ZipFile(root / "p.zip", "w") as zf:
        zf.writestr("in.txt", "hello")

    class handler(SimpleHTTPRequestHandler):
        gets = 0

        def do_GET(self):
            handler.gets += 1
            super().do_GET()

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(handler, directory=str(root))
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def run(job_id, *args):
        code = cli.main(
            ["--db", str(tmp_path / "t.sqlite3"), "get",
             f"http://127.0.0.1:{srv.server_port}/p.zip", "-o", str(tmp_path / "out"),
             "--json", "--no-gallerydl", "--no-ytdlp", "--job-id", job_id,
             "--auto-extract", "--extract-delete-zip", *args]
        )  # fmt: skip
        capsys.readouterr()
        return code, handler.gets

    yield run
    srv.shutdown()
    srv.server_close()


def rows(conn):
    return [
        tuple(r) for r in conn.execute("select job_id, status, path from history_files order by id")
    ]


def test_deleted_archive_is_recorded_as_downloaded(conn, tmp_path, zip_job):
    code, gets = zip_job("j1")
    assert code == 0 and not (tmp_path / "out/p.zip").exists()
    assert rows(conn) == [("j1", "done", None)]
    meta = json.loads(conn.execute("select metadata_json from history_files").fetchone()[0])
    assert meta["extra"]["extract"]["deleted_archive"] is True

    # the same link again, as the same job and as new ones
    for job_id in ("j1", "j2", "j3"):
        assert zip_job(job_id) == (0, gets)
    assert rows(conn) == [(j, "done", None) for j in ("j1", "j2", "j3")]
    assert [i.kind for i in scan_repair(conn, include_orphans=False).issues] == []

    # still known when only a later entry is left; nothing else is deleted
    result = delete_history(conn, ["j1", "j2"], delete_files=True)
    assert (result["removed_files"], result["missing_files"]) == ([], [])
    assert zip_job("j4") == (0, gets)
    assert len(list((tmp_path / "out").rglob("in.txt"))) == 1


def test_success_after_a_failure_clears_the_old_path(conn, tmp_path, zip_job):
    code, _ = zip_job("j1", "--sha256", "0" * 64)
    assert code == 1
    assert rows(conn) == [("j1", "error", str(tmp_path / "out/p.zip"))]
    assert zip_job("j1")[0] == 0
    assert rows(conn) == [("j1", "done", None)]


def test_background_hash_is_still_stored(conn, tmp_path):
    run_job(conn, tmp_path / "out", "j", ["a.bin"])
    update_file_sha256(conn, job_id="j", file_id="j:0", sha256="abc")
    assert conn.execute("select sha256 from history_files").fetchone()[0] == "abc"
    assert Path(rows(conn)[0][2]).name == "a.bin"
