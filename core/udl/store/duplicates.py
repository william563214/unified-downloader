"""duplicate detection against download history."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from udl.metadata import item_metadata
from udl.store.hashutil import hash_file_for_history

# how far a download has come, next to its .part file: segments, fragments, MEGA
resume_suffixes = (".part.udl-seg.json", ".part.udl.frag.json", ".udl.segments.json")

duplicate_mode = Literal["skip", "overwrite", "rename"]


@dataclass
class duplicate_hit:
    matched_by: str
    job_id: str | None
    file_id: str | None
    path: str | None
    site: str | None
    item_id: str | None
    status: str | None
    size: int | None = None
    sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched_by": self.matched_by,
            "job_id": self.job_id,
            "file_id": self.file_id,
            "path": self.path,
            "site": self.site,
            "item_id": self.item_id,
            "status": self.status,
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass
class duplicate_action:
    action: duplicate_mode
    hit: duplicate_hit | None = None
    dest: Path | None = None
    already_downloaded: bool = False
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "already_downloaded": self.already_downloaded,
            "message": self.message,
            "dest": str(self.dest) if self.dest else None,
            "hit": self.hit.to_dict() if self.hit else None,
        }


def find_duplicate(
    conn: sqlite3.Connection,
    *,
    site: str,
    item_id: str | None = None,
    canonical_url: str | None = None,
    size: int | None = None,
    sha256: str | None = None,
    path: str | Path | None = None,
    job_id: str | None = None,
    file_id: str | None = None,
) -> duplicate_hit | None:
    """prefer (site, item_id) then URL then size+hash then existing path.

    MEGA uses node handle as item_id and requires size as well so folder-level
    handles do not falsely skip sibling files of different sizes.

    job_id / file_id name the file being planned: when a job is resumed, its own
    history says nothing about the sibling files it has not downloaded yet.
    """
    # "is not" also keeps rows without a file id out of the caller's own job
    others = "not (job_id is ? and file_id is not ?)"
    # a file skipped by a rule was never downloaded: "skipped" without a path
    # nor was one with a download folder as path (written by older versions)
    # an NFO or cover (role) is not the item, nor is a skipped file that names one
    def not_media(row: str) -> str:
        return f"""(exists (select 1 from history_jobs o where o.output_dir = {row}.path)
            or exists (select 1 from history_files r
                where r.role is not null and r.path = {row}.path))"""

    downloaded = f"""role is null and (status = 'done'
        or (status = 'skipped' and path is not null and not {not_media("history_files")}))"""
    whole_job = f"""status in ('done', 'skipped') and not exists (
        select 1 from history_files f
        where f.job_id = history_jobs.id and f.role is null
          and (f.status = 'error' or (f.status = 'skipped' and (f.path is null
            or {not_media("f")})))
    )"""
    if site and item_id:
        row = None
        # mega: match node handle + size when size is known
        if site == "mega" and size is not None and size > 0:
            row = conn.execute(
                f"""
                select job_id, file_id, path, site, item_id, status, size, sha256
                from history_files
                where site = ? and item_id = ? and size = ?
                  and {downloaded} and {others}
                order by updated_at desc
                limit 1
                """,
                (site, item_id, size, job_id, file_id),
            ).fetchone()
            if row is not None:
                return _hit("mega_handle_size", row)
        else:
            row = conn.execute(
                f"""
                select job_id, file_id, path, site, item_id, status, size, sha256
                from history_files
                where site = ? and item_id = ?
                  and {downloaded} and {others}
                order by updated_at desc
                limit 1
                """,
                (site, item_id, job_id, file_id),
            ).fetchone()
        if row is None:
            # external tools leave no file row; the job itself is this very item
            if site == "mega":
                # older versions stored the folder for every link into it, so the
                # link has to be the same; without a size it stands for all of it
                item = "(canonical_url = :url or source_url = :url)"
                if size:
                    item += " and item_id = :item_id"
            else:
                item = "item_id = :item_id"
            row = conn.execute(
                f"""
                select id as job_id, null as file_id, null as path,
                       site, item_id, status, null as size, null as sha256
                from history_jobs
                where site = :site and {item} and {whole_job}
                order by updated_at desc
                limit 1
                """,
                {"site": site, "item_id": item_id, "url": canonical_url},
            ).fetchone()
        if row is not None:
            return _hit("site_item_id", row)

    if canonical_url:
        # files of one folder share its URL, so a different item id wins;
        # an episode URL names one video, whose id was built differently before
        url_item_id = None if "/bangumi/play/ep" in canonical_url else item_id
        row = conn.execute(
            f"""
            select job_id, file_id, path, site, item_id, status, size, sha256
            from history_files
            where canonical_url = ? and {downloaded}
              and (item_id is null or ? is null or item_id = ?) and {others}
            order by updated_at desc
            limit 1
            """,
            (canonical_url, url_item_id, url_item_id, job_id, file_id),
        ).fetchone()
        # a job says nothing about one file of a folder: the folder may have grown
        if row is None and not item_id:
            row = conn.execute(
                f"""
                select id as job_id, null as file_id, null as path,
                       site, item_id, status, null as size, null as sha256
                from history_jobs
                where (canonical_url = ? or source_url = ?)
                  and {whole_job}
                order by updated_at desc
                limit 1
                """,
                (canonical_url, canonical_url),
            ).fetchone()
        if row is not None:
            return _hit("url", row)

    digest = sha256
    if digest is None and path is not None and Path(path).is_file():
        digest = hash_file_for_history(path)
    if digest:
        row = conn.execute(
            f"""
            select job_id, file_id, path, site, item_id, status, size, sha256
            from history_files
            where sha256 = ? and {downloaded} and {others}
            order by updated_at desc
            limit 1
            """,
            (digest, job_id, file_id),
        ).fetchone()
        if row is not None:
            return _hit("hash", row)

    if size is not None and size > 0 and digest:
        row = conn.execute(
            f"""
            select job_id, file_id, path, site, item_id, status, size, sha256
            from history_files
            where size = ? and sha256 = ? and {downloaded}
              and {others}
            order by updated_at desc
            limit 1
            """,
            (size, digest, job_id, file_id),
        ).fetchone()
        if row is not None:
            return _hit("size_hash", row)

    if path is not None and Path(path).is_file() and Path(path).stat().st_size > 0:
        return duplicate_hit(
            matched_by="path",
            job_id=None,
            file_id=None,
            path=str(path),
            site=site,
            item_id=item_id,
            status="done",
            size=Path(path).stat().st_size,
            sha256=digest,
        )
    return None


def resolve_duplicate(
    conn: sqlite3.Connection,
    *,
    site: str,
    dest: Path,
    mode: duplicate_mode = "skip",
    metadata: item_metadata | None = None,
    item_id: str | None = None,
    canonical_url: str | None = None,
    size: int | None = None,
    sha256: str | None = None,
    job_id: str | None = None,
    file_id: str | None = None,
    keep_old: Callable[[Path], None] | None = None,
    keep_partial: bool = False,
) -> duplicate_action:
    """for overwrite mode: `keep_old` puts the file that gets replaced somewhere safe;
    `keep_partial`: this job goes on, so what it has fetched so far stays.
    """
    meta = metadata
    if not dest.with_name(dest.name + ".part").exists():
        _forget_progress(dest)  # killed just after the file was complete
    hit = find_duplicate(
        conn,
        site=site,
        item_id=item_id or (meta.item_id if meta else None),
        canonical_url=canonical_url or (meta.canonical_url if meta else None),
        size=size,
        sha256=sha256,
        path=dest,
        job_id=job_id,
        file_id=file_id,
    )
    if hit is None and not (dest.exists() and dest.stat().st_size > 0):
        if mode == "overwrite" and keep_old is not None:
            keep_old(dest)
        return duplicate_action(action=mode, dest=dest, already_downloaded=False)

    if hit is None and dest.exists():
        hit = duplicate_hit(
            matched_by="path",
            job_id=None,
            file_id=None,
            path=str(dest),
            site=site,
            item_id=item_id or (meta.item_id if meta else None),
            status="done",
            size=dest.stat().st_size,
        )

    if mode == "overwrite" and keep_old is not None:
        keep_old(dest)
    if mode == "overwrite" and not dest.exists():
        if keep_partial:
            return duplicate_action(
                action="overwrite",
                hit=hit,
                dest=dest,
                already_downloaded=False,
                message="overwriting existing download",
            )
        _forget_progress(dest)  # the .part it describes is deleted below

    if mode == "skip":
        return duplicate_action(
            action="skip",
            hit=hit,
            dest=dest,
            already_downloaded=True,
            message="already downloaded",
        )
    if mode == "overwrite":
        # udl.download imports the store package
        from udl.download.partial import discard_all_partials

        if dest.exists():
            dest.unlink(missing_ok=True)
        discard_all_partials(dest)
        return duplicate_action(
            action="overwrite",
            hit=hit,
            dest=dest,
            already_downloaded=False,
            message="overwriting existing download",
        )
    # rename
    new_dest = _unique_path(dest)
    return duplicate_action(
        action="rename",
        hit=hit,
        dest=new_dest,
        already_downloaded=False,
        message=f"renamed to avoid overwrite: {new_dest.name}",
    )


def _forget_progress(dest: Path) -> None:
    for suffix in resume_suffixes:
        dest.with_name(dest.name + suffix).unlink(missing_ok=True)


def _unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    n = 1
    while True:
        candidate = parent / f"{stem} ({n}){suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def _hit(matched_by: str, row: sqlite3.Row) -> duplicate_hit:
    return duplicate_hit(
        matched_by=matched_by,
        job_id=row["job_id"],
        file_id=row["file_id"] if "file_id" in row.keys() else None,
        path=row["path"],
        site=row["site"],
        item_id=row["item_id"],
        status=row["status"],
        size=row["size"] if "size" in row.keys() else None,
        sha256=row["sha256"] if "sha256" in row.keys() else None,
    )
