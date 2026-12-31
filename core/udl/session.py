"""download session helpers: history queue duplicates naming rules around extractors."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import replace as dataclass_replace
from functools import wraps
from pathlib import Path
from threading import Lock
from typing import Any

from udl.checksum import checksum_result, expected_checksum
from udl.config import load_config, udl_config
from udl.events import emitter
from udl.extractors.base import extract_result
from udl.metadata import item_metadata
from udl.naming import (
    detect_media_type,
    is_numbered_copy,
    pick_template,
    resolve_output_path,
    sanitize_component,
    sanitize_relative_path,
)
from udl.postprocess.chain import (
    chain_options,
    exec_options,
    run_postprocessor_chain,
)
from udl.postprocess.hook import hook_options
from udl.postprocess.options import postprocess_options
from udl.postprocess.zip_extract import extract_options
from udl.rules import apply_rules
from udl.store.claims import live_claims, normalized, path_key
from udl.store.db import connect
from udl.store.duplicates import duplicate_mode, resolve_duplicate
from udl.store.hashutil import hash_file_for_history
from udl.store.history import record_file_done, record_job_finished, record_job_started
from udl.store.queue import (
    load_queue_job,
    queue_job,
    requested_stop,
    save_queue_job,
    status_after_stop,
    update_queue_status,
)
from udl.store.set_aside import set_aside_files


def open_store(db_path: str | Path | None = None) -> sqlite3.Connection:
    return connect(db_path)


class _destination_picker:
    """gives every file of a job a path of its own.

    Two files of one job may have the same name, and another job may be writing
    to the same path right now; neither shows on disk yet.
    """

    def __init__(
        self,
        conflict: str,
        claims: live_claims | None,
        planned: Iterable[Path],
        *,
        replace: bool = False,
    ) -> None:
        """`replace`: a file may take the place its own earlier download has."""
        self._conflict = conflict
        self._claims = claims
        self._replace = replace
        self._owners: dict[str, int] = {}
        self._folder_keys: dict[Path, str] = {}
        # where numbering stopped, or a thousand equal names take a million tries
        self._last: dict[str, int] = {}
        # no file may take the name of a folder another file needs
        folders = {folder for path in planned for folder in path.parents}
        self._folders = {self._key(folder) for folder in folders if folder.name}

    def _key(self, path: Path) -> str:
        """like path_key, but asks the disk only once per folder."""
        folder = self._folder_keys.get(path.parent)
        if folder is None:
            folder = self._folder_keys[path.parent] = path_key(path.parent)
        return f"{folder}/{normalized(path.name)}"

    def keep(self, idx: int, path: str | Path) -> None:
        """`path` belongs to file `idx`; -1 for a file that is not in the job now."""
        self._owners[self._key(Path(path))] = idx

    def pick(self, idx: int, path: Path, recorded: Path | None = None) -> Path:
        """`recorded`: where an earlier run put this file."""

        def is_free(candidate: Path) -> bool:
            key = self._key(candidate)
            if key in self._folders or self._owners.get(key, idx) != idx:
                return False
            return self._claims is None or self._claims.take(f"file|{key}")

        if self._conflict == "error":
            if path.exists() or not is_free(path):
                raise FileExistsError(str(path))
            return path
        if self._replace and recorded is not None and is_free(recorded):
            return recorded
        base = self._key(path)
        n = self._last.get(base, 0)
        while True:
            candidate = path.with_name(f"{path.stem} ({n}){path.suffix}") if n else path
            # a numbered name was never asked for: whoever has it keeps it
            mine = self._replace and self._owners.get(self._key(candidate)) == idx
            may_exist = mine or (self._conflict == "overwrite" and not n)
            on_disk = candidate.is_dir() if may_exist else candidate.exists()
            if not on_disk and is_free(candidate):
                self._last[base] = n
                return candidate
            n += 1


def _render_destinations(
    result: extract_result,
    output_dir: Path,
    *,
    cfg: udl_config,
    name_template: str | None,
    job_url: str | None,
) -> tuple[dict[int, Path], set[int], dict[int, Any]]:
    """apply classification rules + naming templates.

    returns (path per file, files with a path the user asked for, decisions);
    files skipped by a rule have no path.
    """
    meta = result.metadata or item_metadata(site=result.site, title=result.title)
    job_url = job_url or getattr(result, "url", None) or meta.canonical_url
    rules = cfg.effective_rules()
    planned: dict[int, Path] = {}
    explicit: set[int] = set()
    decisions: dict[int, Any] = {}
    for idx, f in enumerate(result.files):
        # names come from the site or the uploader; downloaders join them as they are
        f.name = sanitize_component(f.name)
        f.relative_dir = sanitize_relative_path(f.relative_dir) if f.relative_dir else ""
        file_meta = f.metadata or meta
        media_type = detect_media_type(f.name)
        file_url = getattr(f, "url", None) or job_url
        decision = apply_rules(
            rules,
            file_meta,
            size=f.size,
            media_type=media_type,
            original_name=f.name,
            source_url=job_url,
            download_url=file_url,
        )
        decisions[idx] = decision
        if decision.skip:
            continue
        template = decision.template or pick_template(
            cli_template=name_template,
            site=result.site,
            media_type=media_type,
            config_default=cfg.name_template,
            site_templates=cfg.site_templates,
            type_templates=cfg.type_templates,
        )
        planned[idx] = resolve_output_path(
            output_dir,
            original_name=f.name,
            relative_dir=f.relative_dir,
            metadata=file_meta,
            template=template or None,
            folder_override=decision.folder,
            size=f.size,
            media_type=media_type,
            on_conflict="overwrite",  # _destination_picker handles conflicts
            na_placeholder=cfg.outtmpl_na_placeholder,
        ).absolute
        if template or decision.folder:
            explicit.add(idx)
    return planned, explicit, decisions


def _conflict_mode(cfg: udl_config, on_duplicate: duplicate_mode) -> str:
    return "overwrite" if on_duplicate == "overwrite" else cfg.name_conflict


def plan_file_destinations(
    result: extract_result,
    output_dir: Path,
    *,
    config: udl_config | None = None,
    name_template: str | None = None,
    on_duplicate: duplicate_mode = "skip",
    source_url: str | None = None,
    claims: live_claims | None = None,
) -> tuple[set[int], dict[int, Path], dict[int, Any]]:
    """apply classification rules + naming templates without touching the DB.

    returns (rule_skip_indexes, dest_overrides, per_index_decision_dict)
    """
    cfg = config if config is not None else load_config()
    planned, explicit, decisions = _render_destinations(
        result, output_dir, cfg=cfg, name_template=name_template, job_url=source_url
    )
    replace = on_duplicate == "overwrite"
    picker = _destination_picker(
        _conflict_mode(cfg, on_duplicate), claims, planned.values(), replace=replace
    )
    overrides: dict[int, Path] = {}
    for idx, path in planned.items():
        dest = picker.pick(idx, path)
        picker.keep(idx, dest)
        f = result.files[idx]
        if idx in explicit or dest != output_dir / f.relative_dir / f.name:
            overrides[idx] = dest
    return set(decisions) - set(planned), overrides, decisions


def _on_error(cleanup: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """no old file stays hidden when the function fails halfway."""

    def decorate(function: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(function)
        def wrapper(*args: Any, result: extract_result, **kwargs: Any) -> Any:
            try:
                return function(*args, result=result, **kwargs)
            except BaseException:
                if result.set_aside is not None:
                    getattr(result.set_aside, cleanup)()
                raise

        return wrapper

    return decorate


@_on_error("undo")
def prepare_download(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    url: str,
    output_dir: Path,
    result: extract_result,
    on_duplicate: duplicate_mode = "skip",
    emit: emitter | None = None,
    quality: str | None = None,
    part: str | None = None,
    cloudflare_bypass: bool = False,
    workers: int | None = None,
    ffmpeg: str | None = None,
    config: udl_config | None = None,
    name_template: str | None = None,
    claims: live_claims | None = None,
) -> tuple[set[int], dict[int, Path], bool, set[int]]:
    """record job start apply rules naming duplicate policy.

    returns skip set dest overrides all-skipped, and the files an earlier run of
    this job fetched but did not finish: no download, only post-processing.
    """
    cfg = config if config is not None else load_config()
    meta = result.metadata or item_metadata(site=result.site, title=result.title)
    if meta.canonical_url is None:
        meta.canonical_url = url
    if meta.title is None:
        meta.title = result.title

    last_run = conn.execute(
        "select status from history_jobs where id = ?", (job_id,)
    ).fetchone()
    # a .part from a run that did not end is this job's own progress
    continues = last_run is not None and last_run["status"] not in ("done", "skipped")
    # keep what was stored at enqueue time (named queue, request options)
    existing = load_queue_job(conn, job_id)
    if requested_stop(conn, job_id):
        raise InterruptedError("stopped before start")
    if result.site == "bilibili":
        _follow_moved_items(conn, job_id, result)
        _correct_missing_notice(conn, job_id, result)
    save_queue_job(
        conn,
        queue_job(
            id=job_id,
            url=url,
            output_dir=str(output_dir),
            status="running",
            site=result.site,
            title=result.title,
            quality=quality,
            part=part,
            cloudflare_bypass=cloudflare_bypass,
            workers=workers,
            ffmpeg=ffmpeg,
            on_duplicate=on_duplicate,
            **({"queue_name": existing.queue_name} if existing else {}),
            metadata=meta.to_dict(omit_empty=True),
            options={
                **(existing.options if existing else {}),
                "name_template": name_template or cfg.name_template,
            },
        ),
        metadata=meta,
    )
    record_job_started(
        conn,
        job_id=job_id,
        site=result.site,
        source_url=url,
        output_dir=output_dir,
        metadata=meta,
        status="running",
    )

    planned, explicit, decisions = _render_destinations(
        result, output_dir, cfg=cfg, name_template=name_template, job_url=url
    )
    rule_skips = set(decisions) - set(planned)
    overrides: dict[int, Path] = {}
    replace = on_duplicate == "overwrite"
    picker = _destination_picker(
        _conflict_mode(cfg, on_duplicate), claims, planned.values(), replace=replace
    )
    _drop_old_aria2_files(conn, job_id)
    aside = result.set_aside = set_aside_files(conn, job_id, claims)
    aside.recover(_own_paths(_earlier_paths(conn, job_id, result)))
    recorded = _recorded_paths(conn, result, planned) if replace else {}
    for idx, path in recorded.items():
        picker.keep(idx, path)
    own_files = _earlier_paths(conn, job_id, result)
    for idx, path, _ in own_files:
        picker.keep(idx, path)
    downloaded = {idx for idx, *_ in own_files}
    own_paths = _own_paths(own_files)
    for idx, path, own in own_files:
        if own and idx >= 0:
            result.files[idx].meta["own_path"] = path  # for place_file
    if replace:
        places = [path for idx, path, own in own_files if own and idx >= 0]
        # a download that passed its checks is as good as a file of the user
        checked = _checked_paths(conn, job_id)
        aside.plan(
            [*planned.values(), *recorded.values(), *map(Path, places)],
            {key: idx for key, idx in own_paths.items() if key not in checked},
        )
    skip_indexes: set[int] = set(rule_skips)
    fetched: set[int] = set()
    earlier = _unfinished_files(
        conn,
        job_id,
        failed_too=on_duplicate == "skip",
        unpacked_too=replace and continues,
    )
    if replace:
        for idx, f in enumerate(result.files):
            old = earlier.get(f"{job_id}:{idx}")
            if old is not None and old["status"] != "downloaded" and f.size and old["listed"]:
                # not compared with the file: a site may round its sizes
                if old["listed"] != f.size:
                    del earlier[f"{job_id}:{idx}"]  # a new version
            if f.metadata is not None and f.size:
                # a copy, because files may share their metadata
                extra = {**f.metadata.extra, "listed_size": f.size}
                f.metadata = dataclass_replace(f.metadata, extra=extra)
    kept_paths = {
        str(old["path"]).casefold()
        for idx, f in enumerate(result.files)
        if (old := earlier.get(f"{job_id}:{idx}"))
        and old["item_id"] == (f.metadata or meta).item_id
    }
    for idx, f in enumerate(result.files):
        path = overrides.get(idx, output_dir / (f.relative_dir or "") / f.name)
        if str(path).casefold() in kept_paths:
            # the finished file of another item, which had this place in the list
            from udl.naming import unique_path

            overrides[idx] = unique_path(path)

    for idx, f in enumerate(result.files):
        file_meta = f.metadata or meta
        decision = decisions.get(idx)
        if idx in rule_skips:
            if emit and decision is not None:
                emit.duplicate(
                    job=job_id,
                    file=f"{job_id}:{idx}",
                    action="skip",
                    message=decision.message or "skipped by classification rule",
                    path=None,
                    matched_by=f"rule:{decision.rule_id}",
                    already_downloaded=False,
                    metadata=file_meta.to_dict(omit_empty=True) if file_meta else None,
                )
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=None,
                status="skipped",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                size=f.size,
                metadata=file_meta,
                compute_hash=False,
                # the path of a failed attempt is not a downloaded file
                clear_path=idx not in downloaded,
            )
            continue

        item_id = file_meta.item_id if file_meta else None

        old = earlier.get(f"{job_id}:{idx}")
        if old is not None and old["item_id"] == item_id:
            fetched.add(idx)
            overrides[idx] = Path(old["path"])
            continue

        # before resolve_duplicate: overwrite mode deletes what is at `dest`
        dest = picker.pick(idx, planned[idx], recorded.get(idx))
        action = resolve_duplicate(
            conn,
            site=result.site,
            dest=dest,
            mode=on_duplicate,
            metadata=file_meta,
            item_id=item_id,
            canonical_url=file_meta.canonical_url if file_meta else None,
            size=f.size,
            job_id=job_id,
            file_id=f"{job_id}:{idx}",
            keep_old=lambda path, idx=idx: aside.move(idx, path),
            keep_partial=continues,
        )
        if on_duplicate == "overwrite":
            # whichever item of this job had its file there has lost it
            with conn:
                conn.execute(
                    "update history_files set path = null"
                    " where job_id = ? and path = ? and file_id != ?",
                    (job_id, str(dest), f"{job_id}:{idx}"),
                )
        if action.dest is not None and action.dest != dest:
            dest = picker.pick(idx, action.dest)
        if idx in explicit or dest != output_dir / f.relative_dir / f.name:
            overrides[idx] = dest
        skipped = action.action == "skip" and action.already_downloaded
        if not skipped and not continues:
            _drop_blocking_part(dest, f.size)
        hit = action.hit
        existing_path = hit.path if skipped and hit else None
        if existing_path and Path(existing_path).is_file():
            # external tools fetch it again; place_file drops that copy
            overrides[idx] = Path(existing_path)
        elif existing_path:
            picker.keep(idx, dest)  # an external tool may fetch it again
        picker.keep(idx, existing_path or dest)
        # a new name or folder alone does not make a file a duplicate
        if emit and action.hit is not None:
            message = action.message
            if decision is not None and decision.matched and decision.message:
                message = f"{decision.message}; {message}" if message else decision.message
            emit.duplicate(
                job=job_id,
                file=f"{job_id}:{idx}",
                action=action.action,
                message=message,
                path=str(overrides.get(idx, dest)),
                matched_by=action.hit.matched_by,
                already_downloaded=action.already_downloaded,
                metadata=file_meta.to_dict(omit_empty=True) if file_meta else None,
            )
        if skipped:
            skip_indexes.add(idx)
            # downloaded, but no file to name: an archive deleted after extraction,
            # or whatever an external tool wrote
            no_file = hit is not None and hit.path is None
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=None if no_file else (existing_path or dest),
                status="done" if no_file else "skipped",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                size=f.size,
                metadata=file_meta,
                compute_hash=False,
                clear_path=no_file,
            )

    all_skipped = bool(result.files) and len(skip_indexes) == len(result.files)
    return skip_indexes, overrides, all_skipped, fetched


def _drop_old_aria2_files(conn: sqlite3.Connection, job_id: str) -> None:
    """older versions let aria2 write to the final name, at full size from the start."""
    rows = conn.execute(
        "select path, size from history_files where job_id = ? and role is null"
        " and status in ('downloaded', 'done', 'error') and path is not null",
        (job_id,),
    ).fetchall()
    for row in rows:
        path = Path(row["path"])
        control = path.with_name(path.name + ".aria2")
        # aria2 deletes the control file when the download is complete; another
        # size, or none: somebody else is downloading to this name
        if control.is_file() and _is_unchanged(path, row["size"]):
            path.unlink(missing_ok=True)
            control.unlink(missing_ok=True)


def _drop_blocking_part(dest: Path, size: int | None) -> None:
    """a stopped job left the .part of a much larger file here, which the download
    engine would take for ours, and our file for an error page."""
    # udl.download imports the store package
    from udl.download.http import saved_info
    from udl.download.partial import discard_all_partials
    from udl.download.segmented import is_much_smaller

    part = dest.with_name(dest.name + ".part")
    saved = saved_info(part)
    if saved is not None and is_much_smaller(size, saved.total or part.stat().st_size):
        discard_all_partials(dest)


def _is_unchanged(path: Path, size: int | None) -> bool:
    """false when another file has taken the place of the one in history."""
    return size is not None and path.is_file() and path.stat().st_size == size


def _recorded_paths(
    conn: sqlite3.Connection, result: extract_result, planned: dict[int, Path]
) -> dict[int, Path]:
    """where any earlier job put these files, if only the number differs from now."""
    out: dict[int, Path] = {}
    for idx, plan in planned.items():
        meta = result.files[idx].metadata
        if meta is None or not meta.item_id:
            continue
        row = conn.execute(
            """
            select path, size from history_files f
            where site = ? and item_id = ? and path is not null
              and (status = 'done' or (status = 'skipped' and sha256 is not null))
              and not exists (  -- replaced by another item since then
                select 1 from history_files n
                where n.path = f.path and n.item_id is not f.item_id
                  and n.status in ('done', 'downloaded')
                  and (n.updated_at, n.id) > (f.updated_at, f.id)
              )
            order by updated_at desc, id desc
            limit 1
            """,
            (result.site, meta.item_id),
        ).fetchone()
        if row is None:
            continue
        path = Path(row["path"])
        if path.exists() and not _is_unchanged(path, row["size"]):
            continue
        if is_numbered_copy(path, plan):
            out[idx] = path
    return out


def _earlier_paths(
    conn: sqlite3.Connection, job_id: str, result: extract_result
) -> list[tuple[int, str, bool]]:
    """(current index, path, own) of the files an earlier run of this job named.

    `own`: that run downloaded the file; it did not just find it there.
    """
    ids = {
        f"{job_id}:{idx}": (idx, f.metadata.item_id if f.metadata else None)
        for idx, f in enumerate(result.files)
    }
    rows = conn.execute(
        "select file_id, item_id, path, size, status from history_files"
        # no size: the download failed, so a file there now is not ours
        " where job_id = ? and path is not null and size is not null",
        (job_id,),
    ).fetchall()
    out: list[tuple[int, str, bool]] = []
    for row in rows:
        idx, item_id = ids.get(row["file_id"], (-1, None))
        if Path(row["path"]).is_file() and _is_unchanged(Path(row["path"]), row["size"]):
            idx = idx if row["item_id"] == item_id else -1
            out.append((idx, row["path"], row["status"] != "skipped"))
    return out


def _own_paths(files: list[tuple[int, str, bool]]) -> dict[str, int]:
    return {path_key(path): idx for idx, path, own in files if own}


def _checked_paths(conn: sqlite3.Connection, job_id: str) -> set[str]:
    rows = conn.execute(
        "select path from history_files"
        " where job_id = ? and status = 'done' and path is not null",
        (job_id,),
    )
    return {path_key(row["path"]) for row in rows}


def file_recorder(
    db: Path, job_id: str, result: extract_result, skip_indexes: set[int]
) -> Callable[[str, str], None]:
    """notes each file as soon as it is complete (file id, path).

    After a kill the next run then knows that the file is the job's own and only
    has to post-process it.
    """
    lock = Lock()

    def note(file_id: str, path: str) -> None:
        number = file_id.removeprefix(f"{job_id}:")
        idx = int(number) if number.isdecimal() else len(result.files)
        if idx >= len(result.files):
            return  # a sidecar, or a file that was not in the list
        f = result.files[idx]
        if f.meta.get("found") or (idx in skip_indexes and not f.meta.get("fetched_again")):
            return
        if not Path(path).is_file():
            return
        file_meta = f.metadata or result.metadata
        try:
            # downloads finish in threads of their own
            with lock, closing(sqlite3.connect(db, timeout=30)) as conn:
                # no row for a job that was deleted meanwhile
                conn.execute("pragma foreign_keys = on")
                record_file_done(
                    conn,
                    job_id=job_id,
                    site=result.site,
                    file_id=file_id,
                    name=f.name,
                    path=path,
                    status="downloaded",
                    item_id=file_meta.item_id if file_meta else None,
                    canonical_url=file_meta.canonical_url if file_meta else None,
                    metadata=file_meta,
                    compute_hash=False,
                )
        except sqlite3.Error as exc:  # the end of the job writes it again
            print(f"warning: cannot store {path}: {exc}", file=sys.stderr)

    return note


def _unfinished_files(
    conn: sqlite3.Connection, job_id: str, *, failed_too: bool, unpacked_too: bool
) -> dict[str, sqlite3.Row]:
    """files on disk whose post-processing was interrupted (or failed).

    `unpacked_too`: also a good archive that was unpacked before a later step, or
    another file of the job, failed.
    """
    rows = conn.execute(
        "select file_id, item_id, path, size, status,"
        " json_extract(metadata_json, '$.extra.listed_size') as listed,"
        " json_extract(metadata_json, '$.extra.extract.ok')"
        " and json_extract(metadata_json, '$.extra.checksum.ok') is not 0 as unpacked"
        " from history_files where job_id = ?",
        (job_id,),
    ).fetchall()
    wanted = {"downloaded", "error"} if failed_too else {"downloaded"}
    return {
        row["file_id"]: row
        for row in rows
        if (
            row["status"] in wanted
            or (unpacked_too and row["status"] in {"error", "done"} and row["unpacked"])
        )
        and row["path"]
        # no size: the download itself failed, so the file there is not ours
        and row["size"] is not None
        and Path(row["path"]).is_file()
        # damaged since then: download it again
        and Path(row["path"]).stat().st_size == row["size"]
    }


def _archive_was_deleted(meta: item_metadata | None, dest: Path) -> bool:
    """true when auto-extract unpacked `dest` and then deleted it as configured."""
    extracted = (meta.extra.get("extract") if meta else None) or {}
    return bool(
        extracted.get("ok")
        and extracted.get("deleted_archive")
        and extracted.get("path") == str(dest)
        and not dest.exists()
    )


def _forget_removed_file(conn: sqlite3.Connection, job_id: str, idx: int) -> bool:
    """a command of the user moved or deleted a finished file: that is not a loss.

    returns whether that is what happened.
    """
    row = conn.execute(
        "select id, path from history_files where job_id = ? and file_id = ?"
        " and path is not null and size is not null",
        (job_id, f"{job_id}:{idx}"),
    ).fetchone()
    if row is None or Path(row["path"]).exists():
        return False
    conn.execute(
        "update history_files set status = 'done', path = null,"
        " updated_at = datetime('now') where id = ?",
        (row["id"],),
    )
    conn.commit()
    return True


@_on_error("close")
def finalize_download(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    result: extract_result,
    output_dir: Path,
    ok: int,
    failed: int,
    cancelled: bool = False,
    interrupted: bool = False,
    error_message: str | None = None,
    skip_indexes: set[int] | None = None,
    file_dest_overrides: dict[int, Path] | None = None,
    file_failures: dict[int, dict[str, Any]] | None = None,
    failed_indexes: set[int] | None = None,
    unprocessed: bool = False,
    processed: set[int] | None = None,
) -> None:
    """store the outcome of a job.

    `failed_indexes`: files whose own download failed. `unprocessed`: the job
    ended before post-processing, which a retry still has to do. `processed`: files
    that were there when post-processing began.
    """
    skip_indexes = skip_indexes or set()
    failed_indexes = failed_indexes or set()
    file_dest_overrides = file_dest_overrides or {}
    file_failures = file_failures or {}
    for idx, f in enumerate(result.files):
        if idx in skip_indexes:
            continue
        # an external tool found a file it did not write
        found = bool(f.meta.get("found"))
        dest_dir = output_dir / f.relative_dir if f.relative_dir else output_dir
        dest = file_dest_overrides.get(idx, dest_dir / f.name)
        file_meta = f.metadata or result.metadata
        failure = file_failures.get(idx)
        if failure:
            # store expected digest in sha256 so repair verify_hash surfaces mismatch
            expected_hex = failure.get("expected")
            algo = failure.get("algo") or "sha256"
            meta_payload: dict[str, Any]
            if file_meta is not None:
                meta_payload = file_meta.to_dict(omit_empty=True)
            else:
                meta_payload = {"site": result.site}
            extra = dict(meta_payload.get("extra") or {})
            if failure.get("checksum") or failure.get("expected") is not None:
                extra["checksum"] = failure.get("checksum") or {
                    "ok": False,
                    "algo": algo,
                    "expected": expected_hex,
                    "actual": failure.get("actual"),
                    "source": failure.get("source"),
                    "message": failure.get("message"),
                }
            if failure.get("hook"):
                extra["hook"] = failure["hook"]
            if failure.get("extract"):
                extra["extract"] = failure["extract"]
            meta_payload["extra"] = extra
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=None if found else dest,
                clear_path=found,
                status="error",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                sha256=expected_hex if algo == "sha256" else None,
                metadata=meta_payload,
                compute_hash=False,
            )
        elif found and (cancelled or unprocessed):
            pass  # "skipped" would make the next run leave out its checks
        elif dest.is_file() and idx not in failed_indexes:
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=dest,
                # "downloaded": a resumed job still has to post-process it
                status="skipped"
                if found
                else "downloaded"
                if cancelled or unprocessed
                else "done",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                metadata=file_meta,
                compute_hash=not found,
            )
        elif _archive_was_deleted(file_meta, dest):
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=None,
                status="done",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                size=f.size,
                metadata=file_meta,
                compute_hash=False,
                clear_path=True,
            )
        elif (
            not (cancelled or unprocessed)
            and idx not in failed_indexes
            # otherwise a file failed without a name, and it may be this one
            and failed <= len(failed_indexes) + len(file_failures)
            # or the disk was unplugged, and nothing has looked at the file yet
            and idx in (processed or ())
            and output_dir.is_dir()
            and _forget_removed_file(conn, job_id, idx)
        ):
            pass
        elif failed > 0:
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                # a file that is there anyway came from somewhere else
                path=None if dest.exists() else dest,
                status="error",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                metadata=file_meta,
                compute_hash=False,
            )

    if result.set_aside is not None:
        # after all rows: an old file may go to the planned name of another file
        for idx in (i for i in range(len(result.files)) if i not in skip_indexes):
            result.set_aside.settle(
                idx,
                complete=idx not in file_failures and idx not in failed_indexes,
                failed_check=idx in file_failures,
                unchecked=cancelled or unprocessed,
            )
        result.set_aside.close()
    if cancelled:
        status = "cancelled"
    elif failed == 0:
        status = "done" if ok > 0 else "skipped"
    else:
        status = "error"
    record_job_finished(
        conn,
        job_id=job_id,
        status=status,
        ok=ok,
        failed=failed,
        error_message=error_message,
    )
    if cancelled:
        # keep "paused"; a host shutdown goes back to "queued" so it resumes
        status = status_after_stop(conn, job_id) or ("queued" if interrupted else status)
    update_queue_status(
        conn,
        job_id,
        status,
        error_message=error_message,
        title=result.title,
        site=result.site,
    )


def _follow_moved_items(
    conn: sqlite3.Connection, job_id: str, result: extract_result
) -> None:
    """point the rows of an earlier run of this job at the items' current places.

    A list grows while its job is paused, and older versions put the place in the
    list into the item id. The video itself is the same, so its row gets the new
    index and id, and the notice stored with it is kept. Rows of items that left
    the list are called `gone<row id>`, and are found again when the item is back.
    """

    def identity(extra: dict[str, Any]) -> tuple[Any, ...] | None:
        key = tuple(extra.get(k) for k in ("bvid", "cid", "ep_id", "audio_id"))
        return key if any(key) else None

    def same_part(meta: item_metadata, row: sqlite3.Row, extra: dict[str, Any]) -> bool:
        # the id has the number of the part, which changes when one is put before it
        cids = {meta.extra.get("cid"), extra.get("cid")} - {None, 0}
        return meta.item_id == row["item_id"] and len(cids) < 2

    prefix = f"{job_id}:"
    rows = []  # (row, index or "gone…", ":nfo" and the like, extra)
    lost = []  # failed without a file; the next one of that name is not theirs
    for row in conn.execute(
        "select id, site, file_id, item_id, path, status, role, metadata_json"
        " from history_files where job_id = ?",
        (job_id,),
    ).fetchall():
        index, _, role = str(row["file_id"] or "").removeprefix(prefix).partition(":")
        # a sidecar that is gone has lost its suffix, but not its role
        if index.isdecimal() or (index.startswith("gone") and row["role"] is None):
            extra = json.loads(row["metadata_json"] or "{}").get("extra") or {}
            rows.append((row, index, role, extra))
        if (
            row["site"] == result.site
            and row["status"] == "error"
            and row["path"]
            and not Path(row["path"]).is_file()
        ):
            lost.append((row["id"],))
    rows.sort(key=lambda r: not r[1].isdecimal())
    metas = {i: f.metadata for i, f in enumerate(result.files) if f.metadata}
    free = dict(metas)
    moved: dict[str, int] = {}
    media = [r for r in rows if not r[2]]
    # one video can be in the list twice: whoever did not move goes first
    for row, index, _, extra in media:
        place = int(index) if index.isdecimal() else -1
        meta = free.get(place)
        if meta and (
            same_part(meta, row, extra) or identity(meta.extra) == identity(extra)
        ):
            moved[index] = place
            del free[place]
    for _, index, _, extra in media:
        key = identity(extra)
        if index in moved or key is None:
            continue
        for new, meta in free.items():
            if identity(meta.extra) == key:
                moved[index] = new
                del free[new]
                break

    with conn:
        conn.executemany("update history_files set path = null where id = ?", lost)
        # two steps, because (job_id, file_id) is unique at every moment
        for row, index, _, _ in rows:
            if str(moved.get(index)) != index:
                conn.execute(
                    "update history_files set file_id = ? where id = ?",
                    (f"{prefix}gone{row['id']}", row["id"]),
                )
        for row, index, role, extra in rows:
            new = moved.get(index)
            if new is None:
                continue  # no longer in the list; the entry stays in the history
            if str(new) != index:
                conn.execute(
                    "update history_files set file_id = ? where id = ?",
                    (f"{prefix}{new}" + (f":{role}" if role else ""), row["id"]),
                )
            if not role:
                meta = metas[new]
                conn.execute(
                    "update history_files set item_id = ?, canonical_url = ? where id = ?",
                    (meta.item_id, meta.canonical_url, row["id"]),
                )
                if extra.get("notice"):
                    meta.extra["notice"] = extra["notice"]


def _correct_missing_notice(
    conn: sqlite3.Connection, job_id: str, result: extract_result
) -> None:
    """a ticked item that left the list is not missing when this job has its file."""
    from udl.extractors.bilibili.extractor import missing_notice

    missing = result.meta.get("missing")
    if not missing or result.metadata is None:
        return
    have: set[str] = set()
    for row in conn.execute(
        "select item_id, path, metadata_json from history_files where job_id = ?"
        " and site = ? and role is null and status in ('done', 'skipped', 'downloaded')",
        (job_id, result.site),
    ):
        if row["path"] and Path(row["path"]).is_file():
            extra = json.loads(row["metadata_json"] or "{}").get("extra") or {}
            have |= {
                str(row["item_id"]),
                str(extra.get("bvid")),
                f"ep{extra.get('ep_id')}",
                f"au{extra.get('audio_id')}",
                f"P{extra.get('page')}",
            }
    result.metadata.extra["notice"] = missing_notice([i for i in missing if i not in have])


def build_chain_options(
    cfg: udl_config,
    *,
    cli_checksum: expected_checksum | None = None,
    checksum_auto: bool | None = None,
    hook: hook_options | None = None,
    extract: extract_options | None = None,
    artifacts: postprocess_options | None = None,
    exec_opts: exec_options | None = None,
    pp_order: list[str] | None = None,
) -> chain_options:
    """assemble chain_options from udl_config plus per-job overrides."""
    return chain_options(
        order=list(pp_order or cfg.pp_order or []),
        checksum_auto=cfg.checksum_auto if checksum_auto is None else checksum_auto,
        cli_checksum=cli_checksum,
        hook=hook or hook_options(),
        extract=extract or extract_options(),
        artifacts=artifacts or postprocess_options(),
        exec_opts=exec_opts
        or exec_options(
            enabled=bool(cfg.exec_enabled),
            command=cfg.exec_cmd,
            timeout=cfg.exec_timeout,
        ),
        move_template=cfg.move_template,
        rules=list(cfg.effective_rules()),
        name_conflict=cfg.name_conflict,
        outtmpl_na_placeholder=cfg.outtmpl_na_placeholder,
    )


def post_download_verify(
    result: extract_result,
    output_dir: Path,
    *,
    job_id: str,
    skip_indexes: set[int] | None = None,
    file_dest_overrides: dict[int, Path] | None = None,
    cli_checksum: expected_checksum | None = None,
    checksum_auto: bool = True,
    hook: hook_options | None = None,
    extract: extract_options | None = None,
    emit: emitter | None = None,
    config: udl_config | None = None,
    artifacts: postprocess_options | None = None,
    exec_opts: exec_options | None = None,
    pp_order: list[str] | None = None,
    conn: Any | None = None,
    cancel: Any | None = None,
    kind_hint: str | None = None,
    run_full_chain: bool = False,
) -> tuple[dict[int, dict[str, Any]], list[checksum_result]]:
    """run post-download verification via the ordered PP chain.

    When run_full_chain is False (default, backward compatible), only
    checksum / av / extract steps run (nfo/cover/move/exec skipped here so
    callers that still invoke run_postprocess separately keep working).
    When True, the full configured order runs including nfo/cover/move/exec.
    """
    cfg = config if config is not None else load_config()
    order = list(pp_order or cfg.pp_order or [])
    if not run_full_chain:
        # preserve legacy split: verify-only subset in default relative order
        verify_steps = {"checksum", "av", "extract"}
        order = [s for s in (order or []) if s in verify_steps] or [
            "checksum",
            "av",
            "extract",
        ]
    opts = build_chain_options(
        cfg,
        cli_checksum=cli_checksum,
        checksum_auto=checksum_auto,
        hook=hook,
        extract=extract,
        artifacts=artifacts,
        exec_opts=exec_opts,
        pp_order=order,
    )
    chain = run_postprocessor_chain(
        result,
        output_dir,
        opts,
        job_id=job_id,
        emit=emit,
        conn=conn,
        cancel=cancel,
        skip_indexes=skip_indexes,
        file_dest_overrides=file_dest_overrides,
        kind_hint=kind_hint or result.kind,
    )
    if file_dest_overrides is not None:
        file_dest_overrides.update(chain.path_overrides)
    return chain.file_failures, chain.checksum_results


def file_digest(path: Path) -> tuple[int | None, str | None]:
    if not path.is_file():
        return None, None
    return path.stat().st_size, hash_file_for_history(path)


def metadata_payload(result: extract_result) -> dict[str, Any] | None:
    if result.metadata is None:
        return None
    return result.metadata.to_dict(omit_empty=True)
