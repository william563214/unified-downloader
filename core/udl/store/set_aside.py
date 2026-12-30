"""old files that a job in overwrite mode has moved out of the way.

The old file is only deleted once the new one is complete. Until then it is called
`<name>.udl-old`, and the job's options say which file that is and where it came
from: after a kill, the next run of the same job knows what to put back or delete.
When a run ends before the new file is checked, the old one gets a numbered name and
stays on that list, so that the next run can decide.
A file that is not on that list belongs to somebody else, whatever its name.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from udl.store.claims import live_claims, normalized, path_key

option_key = "replaced"
old_suffix = ".udl-old"


@dataclass
class old_file:
    path: Path  # its real place
    old: Path  # where it waits
    size: int
    own: bool  # an earlier download of the same job, not a file of the user

    @property
    def is_waiting(self) -> bool:
        return self.old.is_file() and self.old.stat().st_size == self.size

    def to_dict(self) -> dict[str, Any]:
        paths = {"path": str(self.path), "old": str(self.old)}
        return {**paths, "size": self.size, "own": self.own}


def claim_name(path: Path) -> str:
    """what a job claims before it writes to `path`."""
    return f"file|{path_key(path.parent)}/{normalized(path.name)}"


def _load(conn: sqlite3.Connection, job_id: str) -> list[old_file]:
    row = conn.execute(
        "select json_extract(options_json, ?) from queue_jobs where id = ?",
        (f"$.{option_key}", job_id),
    ).fetchone()
    entries = json.loads(row[0]) if row and row[0] else []
    return [
        old_file(Path(e["path"]), Path(e["old"]), int(e["size"]), bool(e["own"]))
        for e in entries
    ]


def _save(conn: sqlite3.Connection, job_id: str, entries: list[old_file]) -> None:
    conn.execute(
        "update queue_jobs set options_json ="
        " json_set(coalesce(options_json, '{}'), ?, json(?)) where id = ?",
        (f"$.{option_key}", json.dumps([e.to_dict() for e in entries]), job_id),
    )
    conn.commit()


class set_aside_files:
    """the old files of one run of a job; `close` ends it."""

    def __init__(
        self, conn: sqlite3.Connection, job_id: str, claims: live_claims | None
    ) -> None:
        self._conn, self._job_id, self._claims = conn, job_id, claims
        self._planned: dict[str, old_file] = {}
        self._moved: dict[int, list[old_file]] = {}
        self._undecided: list[old_file] = []

    def recover(self, own_paths: dict[str, int]) -> None:
        """undo what a killed or stopped run of this job left.

        `own_paths`: complete files this job has downloaded (by path_key), with
        their index. The old version of those waits until their checks are done.
        """
        entries = [e for e in _load(self._conn, self._job_id) if e.is_waiting]
        for entry in entries:
            idx = own_paths.get(path_key(entry.path)) if entry.path.is_file() else None
            if idx is not None and idx >= 0:
                self._hide(entry, entries)
                self._moved.setdefault(idx, []).append(entry)
            else:
                self._put_back(entry)
        if entries:
            held = [e for e in entries if e.is_waiting and e.old.name.endswith(old_suffix)]
            _save(self._conn, self._job_id, held)

    def _hide(self, entry: old_file, entries: list[old_file]) -> None:
        """from the numbered name of a stopped run back to `.udl-old`."""
        if entry.old.name.endswith(old_suffix):
            return
        hidden = replace(entry, old=self._free_name(entry.path, set()))
        # both names: a kill may come before or after the rename
        _save(self._conn, self._job_id, [*entries, hidden])
        with suppress(OSError):  # in use: it can wait under the numbered name
            entry.old.rename(hidden.old)
            entry.old = hidden.old

    @staticmethod
    def _free_name(path: Path, taken: set[str]) -> Path:
        n = 0
        while True:
            old = path.with_name(f"{path.name}{f' ({n})' if n else ''}{old_suffix}")
            if not old.exists() and path_key(old) not in taken:
                return old
            n += 1

    def plan(self, paths: Iterable[Path], own_paths: dict[str, int]) -> None:
        """write down, before anything moves, which files may be moved where."""
        added = False
        taken = {path_key(e.old) for e in self._planned.values()}
        for path in paths:
            key = path_key(path)
            if key in self._planned or not path.is_file():
                continue
            old = self._free_name(path, taken)
            taken.add(path_key(old))
            self._planned[key] = old_file(path, old, path.stat().st_size, key in own_paths)
            added = True
        if added:
            _save(self._conn, self._job_id, [*self._waiting(), *self._planned.values()])

    def move(self, idx: int, path: Path) -> None:
        """file `idx` takes the place of the one at `path`."""
        if not path.is_file():
            return
        if path_key(path) not in self._planned:  # it appeared just now
            self.plan([path], {})
        entry = self._planned.pop(path_key(path))
        path.rename(entry.old)
        self._moved.setdefault(idx, []).append(entry)

    def undo(self) -> None:
        """nothing gets downloaded after all."""
        for entry in [e for entries in self._moved.values() for e in entries]:
            if entry.path.exists():  # an earlier run fetched the new file
                self._undecided.append(entry)
            self._put_back(entry)
        self._moved = {}
        self.close()

    def settle(
        self, idx: int, *, complete: bool, failed_check: bool, unchecked: bool = False
    ) -> None:
        """file `idx` is over: delete the old file if the new one took its place.

        `failed_check`: the new file is there, but a check or command failed.
        `unchecked`: it is there, but the job ended before its checks.
        """
        for entry in reversed(self._moved.pop(idx, [])):
            new_is_there = entry.path.is_file()
            if new_is_there and complete and unchecked:
                self._put_back(entry)
                self._undecided.append(entry)
            elif new_is_there and (complete or (failed_check and entry.own)):
                self._try(entry, lambda e: e.old.unlink(missing_ok=True))
            else:
                self._put_back(entry)

    def close(self) -> None:
        """settle what is left as failed, and forget the files that are settled."""
        for idx in list(self._moved):
            self.settle(idx, complete=False, failed_check=False)
        with suppress(sqlite3.Error):  # a full disk; the list is checked when used
            if _load(self._conn, self._job_id):
                stuck = [e for e in self._waiting() if e.old.name.endswith(old_suffix)]
                more = [e for e in self._undecided if e not in stuck]
                _save(self._conn, self._job_id, [*stuck, *more])

    def _waiting(self) -> list[old_file]:
        return [e for e in _load(self._conn, self._job_id) if e.is_waiting]

    def _put_back(self, entry: old_file) -> None:
        """to its own name, or a numbered one when that is taken."""
        n = 0
        while True:
            stem, suffix = entry.path.stem, entry.path.suffix
            target = entry.path.with_name(f"{stem} ({n}){suffix}") if n else entry.path
            if target == entry.old:
                return  # a stopped run has done it
            # another job may be about to write there
            if not target.exists() and (
                self._claims is None or self._claims.take(claim_name(target))
            ):
                break
            n += 1
        if self._try(entry, lambda e: e.old.rename(target)):
            entry.old = target

    @staticmethod
    def _try(entry: old_file, action: Callable[[old_file], object]) -> bool:
        try:
            action(entry)
            return True
        except OSError as exc:
            print(
                f"warning: the previous {entry.path.name} is still at {entry.old}: {exc}",
                file=sys.stderr,
            )
            return False
