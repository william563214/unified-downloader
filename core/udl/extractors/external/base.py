"""Base for extractors that download via an external CLI subprocess."""

from __future__ import annotations

import os
import shutil
from contextlib import suppress
from pathlib import Path

from udl.extractors.base import extract_result, extractor
from udl.naming import unique_path


class external_extractor(extractor):
    """marker base for subprocess-backed sites (MEGA etc).

    Subclasses override download() to run a CLI tool and map its output
    onto the shared JSON-lines events. Do not import or link foreign
    GPL-2.0-only libraries into this process.
    """

    transport: str = "external"


def is_inside(path: str | Path, folder: Path) -> bool:
    """true when `path` really is below `folder`, links and ".." included."""
    # gallery-dl marks long Windows paths like this
    text = str(path).replace("\\\\?\\UNC\\", "\\\\").replace("\\\\?\\", "")
    return Path(os.path.realpath(folder)) in Path(os.path.realpath(text)).parents


def place_file(
    path: Path,
    idx: int,
    result: extract_result,
    output_dir: Path,
    overrides: dict[int, Path] | None,
    skip_indexes: set[int] | None,
    *,
    fetched: bool | None = True,
) -> Path:
    """move what the tool wrote for file `idx` to its planned path.

    `fetched`: the tool said that it downloaded the file just now. False: it was
    there before; None: not known. Only a file that is surely ours is moved or
    deleted, others are copied. The real path goes back into `overrides`, where
    post-processing and history look for the file.

    Two notes for the caller go into the file's `meta`: "fetched_again" for a
    skipped file whose old copy is gone, "found" for a file that is not ours.
    """
    if not path.is_file() or not is_inside(path, output_dir):
        return path  # never touch a file the tool cannot have written
    meta = result.files[idx].meta
    planned = overrides.get(idx) if overrides is not None else None
    in_place = planned is None or (planned.exists() and os.path.samefile(path, planned))
    if skip_indexes and idx in skip_indexes:
        if not fetched:
            return path
        if planned is not None and planned.is_file():
            # the tool knows nothing about files an earlier run fetched and moved
            if not in_place:
                with suppress(OSError):  # in use: one copy too many does no harm
                    path.unlink(missing_ok=True)
            return planned
        meta["fetched_again"] = True
    # a stand-in for "whatever the tool finds" has no real name
    placeholder = meta.get("kind") == "url"
    if not in_place and not placeholder:
        try:
            planned.parent.mkdir(parents=True, exist_ok=True)
            # never replace another file
            target = unique_path(planned)
            if fetched:
                shutil.move(str(path), str(target))
            else:
                shutil.copy2(path, target)
            path = target
            in_place = True
        except OSError:
            in_place = False  # keep the file where the tool put it
    if fetched is False and (planned is None or placeholder or not in_place):
        meta["found"] = True
    if overrides is not None:
        overrides[idx] = path
    return path
