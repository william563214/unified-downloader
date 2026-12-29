"""Base for extractors that download via an external CLI subprocess."""

from __future__ import annotations

import os
import shutil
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
) -> Path:
    """move what the tool wrote for file `idx` to its planned path.

    The real path goes back into `overrides`, where post-processing and history
    look for the file.
    """
    if not path.is_file() or not is_inside(path, output_dir):
        return path  # never touch a file the tool cannot have written
    planned = overrides.get(idx) if overrides is not None else None
    in_place = planned is None or (planned.exists() and os.path.samefile(path, planned))
    if skip_indexes and idx in skip_indexes:
        # the tool knows nothing about files an earlier run fetched and moved
        if not in_place and planned.is_file():
            path.unlink(missing_ok=True)
            return planned
        return path
    # a stand-in for "whatever the tool finds" has no real name
    placeholder = result.files[idx].meta.get("kind") == "url"
    if not in_place and not placeholder:
        try:
            planned.parent.mkdir(parents=True, exist_ok=True)
            # overwrite mode has removed the old file already; never replace another
            target = unique_path(planned)
            shutil.move(str(path), str(target))
            path = target
        except OSError:
            pass  # keep the file where the tool put it
    if overrides is not None:
        overrides[idx] = path
    return path
