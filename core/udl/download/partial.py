"""Files that belong to one unfinished download, and how to drop or finish them.

A ``.part`` alone does not say which remote file its bytes came from, so every
engine keeps a small state file next to it. The two must be removed together:
a state file without its ``.part`` (or the other way round) mixes contents.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from udl.download.segment import state_path_for as mega_state_path

part_suffix = ".part"
# next to the .part file
part_info_suffix = ".udl-part.json"  # single connection
segment_state_suffix = ".udl-seg.json"  # multi connection
fragment_state_suffix = ".udl.frag.json"  # HLS / DASH fragments
# aria2 must not share .part: it leaves holes the built-in engines would append to
aria2_part_suffix = ".aria2part"
aria2_control_suffix = ".aria2"


@dataclass
class part_info:
    """the remote file a single-connection ``.part`` was started from."""

    total: int | None = None
    etag: str | None = None
    last_modified: str | None = None

    def matches(self, other: part_info) -> bool:
        """true when nothing differs; an equal size is enough without validators."""
        if (self.etag or self.last_modified) and not (other.etag or other.last_modified):
            return False
        pairs = [
            (mine, theirs)
            for mine, theirs in zip(
                (self.total, self.etag, self.last_modified),
                (other.total, other.etag, other.last_modified),
                strict=True,
            )
            if mine is not None and theirs is not None
        ]
        return bool(pairs) and all(mine == theirs for mine, theirs in pairs)


def _beside(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def load_part_info(tmp: Path) -> part_info | None:
    try:
        data: Any = json.loads(_beside(tmp, part_info_suffix).read_text(encoding="utf-8"))
        return part_info(**data)
    except (OSError, ValueError, TypeError):
        return None


def save_part_info(tmp: Path, info: part_info) -> None:
    _beside(tmp, part_info_suffix).write_text(json.dumps(asdict(info)), encoding="utf-8")


def discard_partial(tmp: Path) -> None:
    """remove a ``.part`` and the state files that describe it."""
    # state first: a .part without state is never resumed
    for suffix in (part_info_suffix, segment_state_suffix, fragment_state_suffix):
        _beside(tmp, suffix).unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)


def discard_all_partials(dest: Path) -> None:
    """remove what any engine left behind for ``dest``."""
    mega_state_path(dest).unlink(missing_ok=True)
    discard_partial(_beside(dest, part_suffix))
    aria2_part = _beside(dest, aria2_part_suffix)
    aria2_part.unlink(missing_ok=True)
    _beside(aria2_part, aria2_control_suffix).unlink(missing_ok=True)


def finish_partial(tmp: Path, dest: Path) -> None:
    """move a complete download to its final name without replacing a file."""
    # overwrite mode removes the old file before the download starts, so a file
    # that is here now was written by something else in the meantime
    if dest.exists() and dest.stat().st_size > 0:
        raise FileExistsError(f"destination already exists, not replaced: {dest}")
    tmp.replace(dest)
    discard_all_partials(dest)
