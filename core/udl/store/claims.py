"""names one running job holds: its job id and the files it is writing.

Same idea as ``secrets.secrets_lock``: the holder keeps an open transaction on a
file of its own, so the OS lets go even when the process is killed. A small table
next to it says who holds which name; one open file is enough for any number of
names (an album can have more files than a process may open).
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import unicodedata
import uuid
from pathlib import Path

from udl.paths import app_data_dir


def path_key(path: str | Path) -> str:
    """equal for every spelling of one file on Windows and macOS."""
    return unicodedata.normalize("NFC", os.path.realpath(path)).casefold()


class live_claims:
    """names held until `close()` or the end of the process."""

    def __init__(self) -> None:
        self._folder = app_data_dir() / "locks"
        self._owner = uuid.uuid4().hex
        self._table: sqlite3.Connection | None = None
        self._alive: sqlite3.Connection | None = None

    def __enter__(self) -> live_claims:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _open(self) -> sqlite3.Connection:
        if self._table is None:
            self._folder.mkdir(parents=True, exist_ok=True)
            # held before the first claim is written, so a claim never looks dead
            self._alive = sqlite3.connect(self._lock_path(self._owner), isolation_level=None)
            self._alive.execute("begin exclusive")
            self._table = sqlite3.connect(
                self._folder / "claims.sqlite3", timeout=30, isolation_level=None
            )
            self._table.execute("pragma synchronous = off")
            self._table.execute(
                "create table if not exists claims (name text primary key, owner text not null)"
            )
        return self._table

    def _lock_path(self, owner: str) -> Path:
        return self._folder / f"{owner}.lock"

    def _is_alive(self, owner: str) -> bool:
        path = self._lock_path(owner)
        if not path.exists():
            return False
        lock = sqlite3.connect(path, timeout=0, isolation_level=None)
        try:
            lock.execute("begin exclusive")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            return True
        finally:
            lock.close()
        path.unlink(missing_ok=True)
        return False

    def take(self, name: str) -> bool:
        """hold `name`; False while another live job holds it."""
        key = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()
        table = self._open()
        table.execute("begin immediate")
        try:
            row = table.execute("select owner from claims where name = ?", (key,)).fetchone()
            if row is not None and row[0] != self._owner:
                if self._is_alive(row[0]):
                    return False
                table.execute("delete from claims where owner = ?", (row[0],))
                row = None
            if row is None:
                table.execute("insert into claims values (?, ?)", (key, self._owner))
            return True
        finally:
            table.execute("commit")

    def close(self) -> None:
        if self._table is None or self._alive is None:
            return
        self._table.execute("delete from claims where owner = ?", (self._owner,))
        self._table.close()
        self._alive.close()
        self._lock_path(self._owner).unlink(missing_ok=True)
        self._table = self._alive = None
