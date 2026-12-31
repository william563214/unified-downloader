"""Files that belong to one unfinished download, and how to drop or finish them.

A ``.part`` alone does not say which remote file its bytes came from, so every
engine keeps a small state file next to it. The two must be removed together:
a state file without its ``.part`` (or the other way round) mixes contents.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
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
max_labels = 32  # in a state file; a server may send a new one every time


def labels_of(etag: str | None, last_modified: str | None) -> list[str]:
    """what a server calls this version of the file."""
    # W/ only says that the bytes may be packed differently
    return [v for v in ((etag or "").strip().removeprefix("W/"), last_modified) if v]


def same_version(known: list[str], other: list[str]) -> bool:
    """whether the labels have one in common; ETags count more than dates."""
    # a date ends in GMT; it may stay the same when the file is replaced
    tags = [{v for v in side if not v.endswith(" GMT")} for side in (known, other)]
    if all(tags):
        return not tags[0].isdisjoint(tags[1])
    return not set(known).isdisjoint(other)


def saved_labels(data: dict[str, Any]) -> list[str]:
    """the labels in a state file; older ones have a single ETag and date."""
    if "labels" in data:
        return [str(v) for v in data["labels"]]
    return labels_of(data.get("etag"), data.get("last_modified"))


@dataclass
class part_info:
    """what is known about the remote file that a ``.part`` was started from.

    Servers behind one address may label the same file differently, so all labels
    that were seen are kept. Without any, the size alone has to do.
    """

    total: int | None = None
    labels: list[str] = field(default_factory=list)
    _latest: list[str] = field(default_factory=list, compare=False, repr=False)
    _latest_since: float = field(default=0.0, compare=False, repr=False)

    def differs_in_size(self, other: part_info) -> bool:
        return None not in (self.total, other.total) and self.total != other.total

    def matches(self, other: part_info) -> bool:
        """true when ``other`` describes the same version of the file."""
        if self.differs_in_size(other):
            return False
        if self.labels:
            return same_version(self.labels, other.labels)
        return None not in (self.total, other.total)

    def remember(self, other: part_info, asked: float | None = None) -> None:
        """write down the labels of an answer once a different answer follows it.

        So the last label is missing when the file was replaced on the way, and the
        next run finds out. No labels at all means that they are of no use.
        ``asked`` is when the request was sent: a known version that was asked for
        before the latest answer came does not follow it, it is only late.
        """
        known = same_version(self.labels, other.labels)
        if asked is not None and asked < self._latest_since and known:
            return
        if same_version(self._latest, other.labels):
            return
        latest, self._latest = self._latest, other.labels
        self._latest_since = time.perf_counter()
        if self.labels and not same_version(self.labels, latest):
            new = [v for v in latest if v not in self.labels]
            self.labels.extend(new[: max_labels - len(self.labels)])


def _beside(path: Path, suffix: str) -> Path:
    return path.with_name(path.name + suffix)


def load_part_info(tmp: Path) -> part_info | None:
    try:
        data: Any = json.loads(_beside(tmp, part_info_suffix).read_text(encoding="utf-8"))
        return part_info(data["total"], saved_labels(data))
    except (OSError, ValueError, TypeError, KeyError):
        return None


def save_part_info(tmp: Path, info: part_info) -> None:
    _beside(tmp, part_info_suffix).write_text(
        json.dumps({"total": info.total, "labels": info.labels}), encoding="utf-8"
    )


def discard_partial(tmp: Path) -> None:
    """remove a ``.part`` and the state files that describe it."""
    # state first: a .part without state is never resumed
    for suffix in (part_info_suffix, segment_state_suffix, fragment_state_suffix):
        _beside(tmp, suffix).unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)


def discard_partial_of_one_engine(partial: Path) -> None:
    """remove an unfinished file and its state, not what another engine left."""
    if partial.name.endswith(aria2_part_suffix):
        partial.unlink(missing_ok=True)
        _beside(partial, aria2_control_suffix).unlink(missing_ok=True)
        return
    mega_state_path(partial.with_name(partial.name.removesuffix(part_suffix))).unlink(
        missing_ok=True
    )
    discard_partial(partial)


def discard_all_partials(dest: Path) -> None:
    """remove what any engine left behind for ``dest``."""
    for suffix in (part_suffix, aria2_part_suffix):
        discard_partial_of_one_engine(_beside(dest, suffix))


def finish_partial(tmp: Path, dest: Path) -> None:
    """move a complete download to its final name without replacing a file."""
    # overwrite mode removes the old file before the download starts, so a file
    # that is here now was written by something else in the meantime
    if dest.exists() and dest.stat().st_size > 0:
        raise FileExistsError(f"destination already exists, not replaced: {dest}")
    tmp.replace(dest)
    discard_all_partials(dest)
