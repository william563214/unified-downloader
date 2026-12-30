"""the app sends the selected repair issues through stdin."""

from __future__ import annotations

import io
import json
import sys

import pytest

from udl.cli import main
from udl.store.db import connect
from udl.store.duplicates import find_duplicate


def send(monkeypatch, data: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))


def test_only_the_file_records_sent_through_stdin_are_removed(monkeypatch, capsys):
    conn = connect()
    conn.execute("insert into history_jobs (id, site, status) values ('j', 'direct', 'done')")
    conn.executemany(
        "insert into history_files (id, job_id, file_id, site, status)"
        " values (?, 'j', ?, 'direct', 'done')",
        [(n, str(n)) for n in range(1, 101)],
    )
    conn.commit()
    issues = [
        {"kind": "missing_file", "job_id": "j", "file_row_id": n, "title": "影片" * 100}
        for n in range(1, 100)
    ]
    send(monkeypatch, json.dumps(issues, ensure_ascii=False).encode() + b"\n")

    assert main(["repair", "fix", "remove-stale", "--json", "--issues", "-"]) == 0

    assert len(json.loads(capsys.readouterr().out)["ok"]) == 99
    left = [row["id"] for row in conn.execute("select id from history_files")]
    conn.close()
    assert left == [100]


@pytest.mark.parametrize("data", [b"", b"{\n", b"\xff\n", b"{}\n"])
def test_bad_issues_on_stdin_are_refused(monkeypatch, capsys, data):
    send(monkeypatch, data)
    assert main(["repair", "fix", "requeue", "--json", "--issues", "-"]) == 1
    assert "--issues" in json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("files", [["a"], ["a", "b"]])
def test_a_file_removed_from_the_records_can_be_downloaded_again(monkeypatch, files):
    conn = connect()
    url = "https://x.test/a"
    conn.execute(
        "insert into history_jobs (id, site, item_id, canonical_url, source_url, status)"
        " values ('j', 'iwara', 'a', ?, ?, 'done')",
        (url, url),
    )
    for file in files:
        conn.execute(
            "insert into history_files (job_id, file_id, site, item_id, canonical_url, status)"
            " values ('j', ?, 'iwara', ?, ?, 'done')",
            (file, file, f"https://x.test/{file}"),
        )
    conn.commit()
    row = conn.execute("select id from history_files where file_id = 'a'").fetchone()["id"]
    assert find_duplicate(conn, site="iwara", item_id="a", canonical_url=url)
    issue = {"kind": "missing_file", "job_id": "j", "file_row_id": row}
    send(monkeypatch, json.dumps([issue]).encode() + b"\n")

    assert main(["repair", "fix", "remove-stale", "--json", "--issues", "-"]) == 0

    assert find_duplicate(conn, site="iwara", item_id="a", canonical_url=url) is None
    # files that are still there stay known; an empty job disappears
    left = [r["file_id"] for r in conn.execute("select file_id from history_files")]
    jobs = [r["status"] for r in conn.execute("select status from history_jobs")]
    assert (left, jobs) == ((["b"], ["error"]) if "b" in files else ([], []))
    if "b" in files:
        assert find_duplicate(conn, site="iwara", item_id="b")
    conn.close()


@pytest.mark.parametrize("ticked", [["j:1"], ["j:1", "j:1:cover"], ["j:1:cover", "j:1"]])
def test_a_removed_video_takes_its_nfo_and_cover_records_along(monkeypatch, capsys, ticked):
    conn = connect()
    conn.execute(
        "insert into history_jobs (id, site, item_id, status) values ('j', 'iwara', 'v1', 'done')"
    )
    for file in ("j:1", "j:1:cover", "j:1:nfo", "j:10", "j:10:cover"):
        conn.execute(
            "insert into history_files (job_id, file_id, site, item_id, status)"
            " values ('j', ?, 'iwara', ?, 'done')",
            (file, "v" + file.split(":")[1]),
        )
    conn.commit()
    rows = {r["file_id"]: r["id"] for r in conn.execute("select id, file_id from history_files")}
    issues = [{"kind": "missing_file", "job_id": "j", "file_row_id": rows[f]} for f in ticked]
    send(monkeypatch, json.dumps(issues).encode() + b"\n")

    assert main(["repair", "fix", "remove-stale", "--json", "--issues", "-"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert (len(result["ok"]), result["errors"]) == (len(ticked), [])
    assert find_duplicate(conn, site="iwara", item_id="v1") is None
    assert find_duplicate(conn, site="iwara", item_id="v10")
    left = {r["file_id"] for r in conn.execute("select file_id from history_files")}
    conn.close()
    assert left == {"j:10", "j:10:cover"}


def test_removing_the_record_of_an_nfo_keeps_the_job_done(monkeypatch):
    conn = connect()
    conn.execute("insert into history_jobs (id, site, status) values ('j', 'iwara', 'done')")
    conn.executemany(
        "insert into history_files (job_id, file_id, site, status, role)"
        " values ('j', ?, 'iwara', 'done', ?)",
        [("j:0", None), ("j:0:nfo", "nfo")],
    )
    conn.commit()
    row = conn.execute("select id from history_files where role = 'nfo'").fetchone()["id"]
    issue = {"kind": "missing_file", "job_id": "j", "file_row_id": row}
    send(monkeypatch, json.dumps([issue]).encode() + b"\n")
    assert main(["repair", "fix", "remove-stale", "--json", "--issues", "-"]) == 0
    assert [r["file_id"] for r in conn.execute("select file_id from history_files")] == ["j:0"]
    assert conn.execute("select status from history_jobs").fetchone()["status"] == "done"
    conn.close()


def test_removing_an_unknown_record_is_still_an_error(monkeypatch, capsys):
    send(monkeypatch, b'[{"kind": "missing_file", "job_id": "j", "file_row_id": 7}]\n')
    assert main(["repair", "fix", "remove-stale", "--json", "--issues", "-"]) == 1
    assert json.loads(capsys.readouterr().out)["errors"] == [
        {"file_row_id": 7, "error": "not found"}
    ]
