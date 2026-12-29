"""the app sends the selected repair issues through stdin."""

from __future__ import annotations

import io
import json
import sys

import pytest

from udl.cli import main
from udl.store.db import connect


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
