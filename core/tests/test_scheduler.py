"""schedule windows, and the queue rows the app reads with the status."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from udl.cli import main
from udl.scheduler import evaluate_scheduler, resolve_profile_speed_bps
from udl.store.db import connect
from udl.store.queue import add_queue_jobs, list_queue, update_queue_status
from udl.store.schedule import (
    get_named_queue,
    named_queue,
    save_named_queue,
    speed_profile,
    speed_window,
)


def at(day: int, hour: int) -> datetime:
    """day 0 = Monday."""
    return datetime(2026, 1, 5 + day, hour)


@pytest.mark.parametrize(
    ("days", "now", "active", "reason"),
    [
        ("weekdays", at(0, 2), False, "outside_days"),  # Sunday's night
        ("weekdays", at(0, 23), True, None),
        ("weekdays", at(4, 23), True, None),
        ("weekdays", at(5, 2), True, None),  # Friday's night
        ("weekdays", at(5, 6), False, "outside_days"),
        ("weekdays", at(5, 23), False, "outside_days"),
        ("weekdays", at(2, 12), False, "outside_window"),
        ([6], at(6, 2), False, "outside_days"),
        ([6], at(6, 23), True, None),
        ([6], at(0, 2), True, None),  # Sunday's night, across the week end
    ],
)
def test_overnight_window_belongs_to_the_day_it_starts(days, now, active, reason):
    conn = connect()
    save_named_queue(
        conn, named_queue(name="night", day_spec=days, start_time="22:00", end_time="06:00")
    )
    status = evaluate_scheduler(conn, now=now)
    conn.close()
    night = next(q for q in status.queues if q.name == "night")
    assert (night.active, night.reason) == (active, reason)


def test_overnight_speed_window_belongs_to_the_day_it_starts():
    profile = speed_profile(
        name="p",
        default_speed_limit="2M",
        windows=[speed_window([4], "22:00", "06:00", "500K")],
    )
    times = (at(4, 2), at(4, 23), at(5, 2), at(5, 23))
    speeds = [resolve_profile_speed_bps(profile, now) for now in times]
    assert speeds == [2_000_000, 500_000, 500_000, 2_000_000]


def test_status_lists_unfinished_jobs_before_newer_finished_ones(capsys):
    conn = connect()
    ids = [f"j{n}" for n in range(1500)]
    add_queue_jobs(conn, [{"id": i, "url": "http://x/", "output_dir": "/o"} for i in ids])
    seen: set[str] = set()
    for _ in range(2):
        assert main(["queue", "schedule", "status", "--jobs", "--json"]) == 0
        rows = json.loads(capsys.readouterr().out)["jobs"]
        fresh = [r["id"] for r in rows if r["status"] == "queued"]
        seen.update(fresh)
        conn.executemany(
            "update queue_jobs set status = 'done', updated_at = '2999-01-01' where id = ?",
            [(i,) for i in fresh],
        )
        conn.commit()
    assert seen == set(ids)

    # the newest finished rows are still there, to show changes made elsewhere
    assert main(["queue", "schedule", "status", "--jobs", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["jobs"]

    # `queue list` keeps showing the latest change first
    update_queue_status(conn, "j7", "queued")
    conn.execute("update queue_jobs set updated_at = '2000-01-01' where id = 'j7'")
    assert list_queue(conn, limit=1)[0].status == "done"
    conn.close()


def test_status_shows_a_job_cancelled_elsewhere_behind_many_waiting_ones(capsys):
    conn = connect()
    rows = [{"id": f"j{n}", "url": "http://x/", "output_dir": "/o"} for n in range(1200)]
    add_queue_jobs(conn, rows)
    conn.execute("update queue_jobs set updated_at = '2000-01-01'")
    update_queue_status(conn, "j7", "cancelled")
    conn.close()

    assert main(["queue", "schedule", "status", "--jobs", "--json"]) == 0

    jobs = json.loads(capsys.readouterr().out)["jobs"]
    assert next(j["status"] for j in jobs if j["id"] == "j7") == "cancelled"
    assert len({j["id"] for j in jobs}) == len(jobs) > 1000


def test_setting_only_the_limit_keeps_the_rest_of_the_queue(capsys):
    conn = connect()
    save_named_queue(
        conn, named_queue(name="default", start_time="22:00", after_completion="notify")
    )
    args = ["queue", "schedule", "set", "default", "--max-concurrent", "5", "--json"]
    assert main(args) == 0
    queue = get_named_queue(conn, "default")
    conn.close()
    assert queue.max_concurrent == 5
    assert (queue.start_time, queue.after_completion) == ("22:00", "notify")
