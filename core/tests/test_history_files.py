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
from udl.extractors.external.mega import mega_extractor
from udl.metadata import item_metadata
from udl.repair import apply_repair_actions, scan_repair
from udl.rules import parse_rules
from udl.session import finalize_download, prepare_download
from udl.store.db import connect
from udl.store.duplicates import find_duplicate
from udl.store.history import (
    delete_history,
    record_file_done,
    record_job_finished,
    record_job_started,
    update_file_sha256,
)

folder_url = "https://example.invalid/folder"


@pytest.fixture
def conn(tmp_path):
    return connect(tmp_path / "t.sqlite3")


def run_job(conn, out, job_id, names, *, site="mega", rules=None, mode="skip", **cfg):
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
        on_duplicate=mode, config=udl_config(rules=parse_rules(rules or []), **cfg),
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
    # what the app sends
    apply_repair_actions(
        conn, action="requeue", issues=issues, job_ids=["j1"],
        file_row_ids=[i["file_row_id"] for i in issues],
    )  # fmt: skip
    assert run_job(conn, out, "j2", ["a.bin"]) == {0}


def scan(conn):
    return [i.to_dict() for i in scan_repair(conn, include_orphans=False).issues]


def test_requeue_happens_once_and_leaves_good_copies_alone(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "j1", ["f.bin"])
    (out / "f.bin").write_bytes(b"cut")
    fixed = apply_repair_actions(conn, action="requeue", issues=scan(conn))
    job_id = fixed["ok"][0]["queue"]["id"]
    assert run_job(conn, out, job_id, ["f.bin"]) == set()
    assert scan(conn) == []

    # asked for again: the good copy is named, nothing is queued or marked
    before = conn.execute("select count(*) from queue_jobs").fetchone()[0]
    again = apply_repair_actions(conn, action="requeue", job_ids=["j1"])
    copy = str(out / "f (1).bin")
    assert (again["ok"], again["errors"]) == ([], [])
    assert [(s["job_id"], s["paths"]) for s in again["skipped"]] == [("j1", [copy])]
    assert conn.execute("select count(*) from queue_jobs").fetchone()[0] == before
    status = conn.execute("select status from history_jobs where id = ?", (job_id,)).fetchone()
    assert status[0] == "done"
    assert ((job_id, "done", copy)) in rows(conn)


def test_requeue_of_a_job_with_one_copied_and_one_lost_file(conn, tmp_path):
    out, other = tmp_path / "out", tmp_path / "other"
    run_job(conn, out, "j1", ["a.bin", "b.bin"])
    run_job(conn, other, "j2", ["a.bin"], mode="overwrite")
    (out / "a.bin").unlink()
    (out / "b.bin").unlink()
    fixed = apply_repair_actions(conn, action="requeue", issues=scan(conn))
    job_id = fixed["ok"][0]["queue"]["id"]
    assert run_job(conn, out, job_id, ["a.bin", "b.bin"]) == {0}
    assert ("j2", "done", str(other / "a.bin")) in rows(conn)
    assert scan(conn) == []


def test_requeue_is_not_offered_for_an_nfo(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "j1", ["v.mp4"])
    record_file_done(
        conn, job_id="j1", site="mega", file_id="j1:0:nfo", name="v.nfo", role="nfo",
        path=out / "v.nfo", item_id="h-v.mp4",
    )  # fmt: skip
    (issue,) = scan(conn)
    assert issue["suggested_actions"] == ["relink", "remove_stale"]
    # the app sends the job ids as well
    result = apply_repair_actions(conn, action="requeue", issues=[issue], job_ids=["j1"])
    assert (result["ok"], len(result["skipped"])) == ([], 1)
    # a damaged video is still fetched again although its NFO is fine
    (out / "v.nfo").write_text("x")
    (out / "v.mp4").unlink()
    result = apply_repair_actions(conn, action="requeue", job_ids=["j1"])
    assert run_job(conn, out, result["ok"][0]["queue"]["id"], ["v.mp4"]) == set()


@pytest.mark.parametrize("other", [("T.m4a", 5), ("T.mp4", 5)])
def test_another_version_of_an_item_is_not_a_copy(conn, tmp_path, other):
    def add(job_id, name, size, mode="skip"):
        meta = item_metadata(site="x", item_id="v1")
        result = extract_result(
            site="x", title="T", files=[extracted_file(url="u", name=name, metadata=meta)]
        )
        skip, overrides, _, _ = prepare_download(
            conn, job_id=job_id, url="u", output_dir=tmp_path, result=result,
            on_duplicate=mode, config=udl_config(),
        )  # fmt: skip
        dest = overrides.get(0, tmp_path / name)
        if not skip:
            dest.write_bytes(b"x" * size)
        finalize_download(
            conn, job_id=job_id, result=result, output_dir=tmp_path, ok=1, failed=0,
            skip_indexes=skip, file_dest_overrides=overrides,
        )  # fmt: skip
        return skip

    add("a", "T.mp4", 9)
    add("b", other[0], other[1], mode="rename")
    (tmp_path / "T.mp4").unlink()
    fixed = apply_repair_actions(conn, action="requeue", issues=scan(conn))
    # the site may have another size by now; the entry is settled all the same
    assert add(fixed["ok"][0]["queue"]["id"], "T.mp4", 8) == set()
    assert (tmp_path / "T.mp4").is_file()
    assert scan(conn) == []


def test_link_is_fetched_again_once_the_named_copy_is_gone_too(conn, tmp_path):
    def job(job_id):
        meta = item_metadata(site="x", item_id="v1")
        record_job_started(
            conn, job_id=job_id, site="x", source_url="u", output_dir=tmp_path, metadata=meta
        )
        path = tmp_path / f"{job_id}.bin"
        path.write_text("x")
        record_file_done(
            conn, job_id=job_id, site="x", file_id=f"{job_id}:0", name="f.bin", path=path,
            item_id="v1",
        )  # fmt: skip
        record_job_finished(conn, job_id=job_id, status="done", ok=1, failed=0)
        return path

    job("a").unlink()
    job("b")
    assert apply_repair_actions(conn, action="requeue", job_ids=["a"])["skipped"]
    delete_history(conn, ["b"], delete_files=True)
    assert find_duplicate(conn, site="x", item_id="v1") is None


def test_items_an_older_version_skipped_with_a_folder_as_path(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "a", ["0.bin"])
    run_job(conn, tmp_path / "elsewhere", "b", ["0.bin"])
    record_file_done(
        conn, job_id="b", site="mega", file_id="b:1", name="1.bin", path=out,
        status="skipped", item_id="h-1.bin", size=10,
    )  # fmt: skip
    assert run_job(conn, out, "c", ["0.bin", "1.bin"]) == {0}


# --- the external MEGA tool leaves no file row ---


def test_links_into_one_mega_folder_are_different_items(conn, tmp_path, monkeypatch):
    monkeypatch.setattr("udl.extractors.external.mega.find_mega_tool", lambda *_: None)
    base = "https://mega.nz/folder/Fold1234#abcdefghijklmnopqrstuv"
    links = [base, f"{base}/file/AAAA1111", f"{base}/file/BBBB2222", f"{base}/folder/CCCC3333"]
    old = "https://mega.nz/#F!Fold1234!abcdefghijklmnopqrstuv"
    links += [f"{old}!DDDD4444", f"{old}?EEEE5555"]
    # what an older version stored for a link into the folder
    meta = item_metadata(site="mega", item_id="Fold1234", canonical_url=f"{base}/file/OLD")
    record_job_started(
        conn, job_id="old", site="mega", source_url=f"{base}/file/OLD", output_dir=tmp_path,
        metadata=meta,
    )  # fmt: skip
    record_job_finished(conn, job_id="old", status="done", ok=1, failed=0)

    def add(url, job_id):
        result = mega_extractor().resolve(url)
        skip, overrides, known, _ = prepare_download(
            conn, job_id=job_id, url=url, output_dir=tmp_path, result=result,
            config=udl_config(),
        )  # fmt: skip
        finalize_download(
            conn, job_id=job_id, result=result, output_dir=tmp_path, ok=1, failed=0,
            skip_indexes=skip, file_dest_overrides=overrides,
        )  # fmt: skip
        return known

    for turn, known in enumerate([False, True, True]):
        assert [add(u, f"{turn}-{i}") for i, u in enumerate(links)] == [known] * len(links)
    assert add(f"{base}/file/OLD", "again") is True

    # an older version skipped this link without a download, and called that done
    wrong = f"{base}/file/WRONG"
    record_job_started(
        conn, job_id="wrong", site="mega", source_url=wrong, output_dir=tmp_path,
        metadata=item_metadata(site="mega", item_id="Fold1234", canonical_url=wrong),
    )  # fmt: skip
    record_file_done(
        conn, job_id="wrong", site="mega", file_id="wrong:0", name="f", path=tmp_path,
        status="skipped", item_id="Fold1234", canonical_url=wrong,
    )  # fmt: skip
    record_job_finished(conn, job_id="wrong", status="done", ok=1, failed=0)
    assert [add(wrong, "w1"), add(wrong, "w2")] == [False, True]


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_link_of_the_external_mega_tool_is_known(conn, tmp_path, kind):
    def add(job_id):
        meta = item_metadata(site="mega", item_id="H", canonical_url="https://mega.nz/x#k")
        f = extracted_file(
            url="u", name=f"MEGA {kind} H", meta={"kind": kind}, metadata=meta
        )
        result = extract_result(site="mega", title="M", kind=kind, metadata=meta, files=[f])
        skip, overrides, all_skipped, _ = prepare_download(
            conn, job_id=job_id, url="https://mega.nz/x#k", output_dir=tmp_path,
            result=result, config=udl_config(),
        )  # fmt: skip
        finalize_download(
            conn, job_id=job_id, result=result, output_dir=tmp_path, ok=1, failed=0,
            skip_indexes=skip, file_dest_overrides=overrides,
        )  # fmt: skip
        return all_skipped

    assert [add(j) for j in ("a", "b", "c")] == [False, True, True]
    assert scan(conn) == []
    assert delete_history(conn, ["b"], delete_files=True)["kept_files"] == []


def test_mega_zip_deleted_by_an_older_version_is_known(conn, tmp_path):
    meta = item_metadata(site="mega", item_id="H", canonical_url="u")
    record_job_started(
        conn, job_id="old", site="mega", source_url="u", output_dir=tmp_path, metadata=meta
    )
    record_job_finished(conn, job_id="old", status="done", ok=1, failed=0)
    hit = find_duplicate(conn, site="mega", item_id="H", canonical_url="u", size=10)
    assert hit is not None and hit.path is None
    # another file of a folder with that link is not covered
    assert find_duplicate(conn, site="mega", item_id="I", canonical_url="u", size=10) is None


# --- delete entries with their files ---


def test_failed_entry_does_not_own_the_file_at_its_path(conn, tmp_path):
    path = tmp_path / "m.mp4"
    for job_id, status in (("a", "error"), ("b", "done")):
        record_job_started(
            conn, job_id=job_id, site="x", source_url="u", output_dir=tmp_path, metadata=None
        )
        if status == "done":
            path.write_text("video")
        record_file_done(
            conn, job_id=job_id, site="x", file_id=f"{job_id}:0", name="m.mp4", path=path,
            status=status,
        )  # fmt: skip
    result = delete_history(conn, ["a"], delete_files=True)
    assert (result["removed_files"], result["kept_files"]) == ([], [str(path)])
    assert path.is_file()


def test_deleting_a_failed_entry_keeps_a_file_put_there_later(conn, tmp_path):
    path = tmp_path / "v.bin"
    record_job_started(
        conn, job_id="a", site="x", source_url="u", output_dir=tmp_path, metadata=None
    )
    record_file_done(
        conn, job_id="a", site="x", file_id="a:0", name="v.bin", path=path, status="error"
    )
    path.write_text("mine")
    result = delete_history(conn, ["a"], delete_files=True)
    assert (result["removed_files"], result["kept_files"]) == ([], [str(path)])
    assert path.read_text() == "mine"


@pytest.mark.parametrize("spelling", ["case", "unicode", "link"])
def test_a_file_named_in_two_spellings_has_one_owner(conn, tmp_path, spelling):
    out = tmp_path / "out"
    out.mkdir()
    first, second = out / "V.bin", out / "v.bin"
    if spelling == "unicode":
        first, second = out / "\u304c.bin", out / "\u304b\u3099.bin"
    if spelling == "link":
        (tmp_path / "link").symlink_to(out)
        first, second = tmp_path / "link/v.bin", out / "v.bin"
    second.write_text("b")
    if not first.exists():
        pytest.skip("this disk tells the two names apart")
    for job_id, path in (("a", first), ("b", second)):
        record_job_started(
            conn, job_id=job_id, site="x", source_url="u", output_dir=out, metadata=None
        )
        record_file_done(
            conn, job_id=job_id, site="x", file_id=f"{job_id}:0", name=path.name, path=path
        )
    assert delete_history(conn, ["a"], delete_files=True)["kept_files"] == [str(first)]
    assert second.read_text() == "b"


def test_a_file_that_replaced_the_download_is_kept(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "j", ["a.bin"])
    (out / "a.bin").write_text("mine")
    result = delete_history(conn, ["j"], delete_files=True)
    assert (result["removed_files"], result["kept_files"]) == ([], [str(out / "a.bin")])
    assert (out / "a.bin").read_text() == "mine"


def test_failed_entry_does_not_keep_the_file_of_another(conn, tmp_path):
    test_failed_entry_does_not_own_the_file_at_its_path(conn, tmp_path)
    record_job_started(
        conn, job_id="a", site="x", source_url="u", output_dir=tmp_path, metadata=None
    )
    conn.execute(
        "insert into history_files (job_id, file_id, site, path, status)"
        " values ('a', 'a:0', 'x', ?, 'error')",
        (str(tmp_path / "m.mp4"),),
    )
    result = delete_history(conn, ["b"], delete_files=True)
    assert result["removed_files"] == [str(tmp_path / "m.mp4")]


def test_first_entry_removes_the_file_a_later_one_only_names(conn, tmp_path):
    out = tmp_path / "out"
    run_job(conn, out, "first", ["a.bin"])
    run_job(conn, out, "second", ["a.bin"])
    assert delete_history(conn, ["first"], delete_files=True)["removed_files"]
    assert not (out / "a.bin").exists()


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
