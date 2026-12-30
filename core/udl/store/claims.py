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
import sys
import unicodedata
import uuid
from contextlib import suppress
from pathlib import Path

from udl.paths import app_data_dir

damaged_codes = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


def normalized(name: str) -> str:
    """equal for every spelling of one name on Windows and macOS."""
    return unicodedata.normalize("NFC", name).casefold()


def path_key(path: str | Path) -> str:
    """equal for every spelling of one file on Windows and macOS."""
    return normalized(os.path.realpath(path))


def _is_damaged(database: Path) -> bool:
    conn = sqlite3.connect(database, timeout=30, isolation_level=None)
    try:
        return conn.execute("pragma integrity_check").fetchone()[0] != "ok"
    except sqlite3.DatabaseError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in damaged_codes:
            raise
        return True
    finally:
        conn.close()


class live_claims:
    """names held until `close()` or the end of the process."""

    def __init__(self) -> None:
        self._folder = app_data_dir() / "locks"
        self._owner = uuid.uuid4().hex
        self._table: sqlite3.Connection | None = None
        self._alive: sqlite3.Connection | None = None
        self._broken = False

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
            table = self._folder / "claims.sqlite3"
            # before the first claim: one written to a damaged table would get lost
            if table.exists() and _is_damaged(table):
                self._rebuild()
            self._table = sqlite3.connect(table, timeout=30, isolation_level=None)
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
        """hold `name`; False while another live job holds it.

        Claims only guard against rare clashes, so a job goes on without them when
        they cannot be stored.
        """
        key = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()
        if self._broken:
            return True
        try:
            for attempt in range(3):
                try:
                    return self._take(key)
                except sqlite3.DatabaseError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                    # waiting for a lock has taken 30 seconds already
                    if attempt == 2 or code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    # another process may have replaced the table in the meantime
                    self.close()
                    if code in damaged_codes:
                        self._rebuild()
        except (sqlite3.Error, OSError) as exc:
            self.close()
            self._broken = True
            print(
                f"warning: cannot lock files against other downloads: {exc}", file=sys.stderr
            )
            return True

    def _rebuild(self) -> None:
        """delete a damaged table, unless another process has replaced it already."""
        table = self._folder / "claims.sqlite3"
        # never written to, so it cannot be damaged itself
        turn = sqlite3.connect(
            self._folder / "claims.rebuild", timeout=30, isolation_level=None
        )
        try:
            turn.execute("begin exclusive")
            if _is_damaged(table):
                table.unlink(missing_ok=True)  # only throwaway data
        finally:
            turn.close()

    def _take(self, key: str) -> bool:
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
            if table.in_transaction:
                table.execute("commit")

    def close(self) -> None:
        with suppress(sqlite3.Error, OSError):
            if self._table is not None:
                self._table.execute("delete from claims where owner = ?", (self._owner,))
        for lock in (self._table, self._alive):
            if lock is not None:
                lock.close()
        if self._alive is not None:
            with suppress(OSError):
                self._lock_path(self._owner).unlink(missing_ok=True)
        self._table = self._alive = None
