"""download session helpers: history queue duplicates naming rules around extractors."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from udl.checksum import checksum_result, expected_checksum
from udl.config import load_config, udl_config
from udl.events import emitter
from udl.extractors.base import extract_result
from udl.metadata import item_metadata
from udl.naming import detect_media_type, pick_template, resolve_output_path
from udl.postprocess.chain import (
    chain_options,
    exec_options,
    run_postprocessor_chain,
)
from udl.postprocess.hook import hook_options
from udl.postprocess.options import postprocess_options
from udl.postprocess.zip_extract import extract_options
from udl.rules import apply_rules
from udl.store.db import connect
from udl.store.duplicates import duplicate_mode, resolve_duplicate
from udl.store.hashutil import hash_file_for_history
from udl.store.history import record_file_done, record_job_finished, record_job_started
from udl.store.queue import (
    load_queue_job,
    queue_job,
    requested_stop,
    save_queue_job,
    update_queue_status,
)


def open_store(db_path: str | Path | None = None) -> sqlite3.Connection:
    return connect(db_path)


def plan_file_destinations(
    result: extract_result,
    output_dir: Path,
    *,
    config: udl_config | None = None,
    name_template: str | None = None,
    on_duplicate: duplicate_mode = "skip",
    source_url: str | None = None,
) -> tuple[set[int], dict[int, Path], dict[int, Any]]:
    """apply classification rules + naming templates without touching the DB.

    returns (rule_skip_indexes, dest_overrides, per_index_decision_dict)
    """
    cfg = config if config is not None else load_config()
    meta = result.metadata or item_metadata(site=result.site, title=result.title)
    job_url = source_url or getattr(result, "url", None) or meta.canonical_url
    rules = cfg.effective_rules()
    skip_indexes: set[int] = set()
    overrides: dict[int, Path] = {}
    decisions: dict[int, Any] = {}
    for idx, f in enumerate(result.files):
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
            skip_indexes.add(idx)
            continue
        template = decision.template or pick_template(
            cli_template=name_template,
            site=result.site,
            media_type=media_type,
            config_default=cfg.name_template,
            site_templates=cfg.site_templates,
            type_templates=cfg.type_templates,
        )
        conflict = "overwrite" if on_duplicate == "overwrite" else cfg.name_conflict
        rendered = resolve_output_path(
            output_dir,
            original_name=f.name,
            relative_dir=f.relative_dir,
            metadata=file_meta,
            template=template or None,
            folder_override=decision.folder,
            size=f.size,
            media_type=media_type,
            on_conflict=conflict,
            na_placeholder=cfg.outtmpl_na_placeholder,
        )
        if template or decision.folder or rendered.conflict_renamed:
            overrides[idx] = rendered.absolute
    return skip_indexes, overrides, decisions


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

    rule_skips, overrides, decisions = plan_file_destinations(
        result,
        output_dir,
        config=cfg,
        name_template=name_template,
        on_duplicate=on_duplicate,
        source_url=url,
    )
    skip_indexes: set[int] = set(rule_skips)
    fetched: set[int] = set()
    earlier = _unfinished_files(conn, job_id, failed_too=on_duplicate == "skip")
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
            )
            continue

        dest_dir = output_dir / f.relative_dir if f.relative_dir else output_dir
        dest = overrides.get(idx, dest_dir / f.name)
        item_id = file_meta.item_id if file_meta else None

        old = earlier.get(f"{job_id}:{idx}")
        if old is not None and old["item_id"] == item_id:
            fetched.add(idx)
            overrides[idx] = Path(old["path"])
            continue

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
            overrides[idx] = action.dest
            dest = action.dest
        matched_rule = decision.matched if decision is not None else False
        should_emit = (
            action.hit is not None
            or action.already_downloaded
            or action.action == "rename"
            or matched_rule
            or idx in overrides
        )
        if emit and should_emit:
            message = action.message
            if decision is not None and decision.matched and decision.message:
                message = f"{decision.message}; {message}" if message else decision.message
            emit.duplicate(
                job=job_id,
                file=f"{job_id}:{idx}",
                action=action.action,
                message=message,
                path=str(dest),
                matched_by=action.hit.matched_by if action.hit else (
                    f"rule:{decision.rule_id}" if matched_rule and decision else None
                ),
                already_downloaded=action.already_downloaded,
                metadata=file_meta.to_dict(omit_empty=True) if file_meta else None,
            )
        if action.action == "skip" and action.already_downloaded:
            skip_indexes.add(idx)
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=action.hit.path if action.hit and action.hit.path else dest,
                status="skipped",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                size=f.size,
                metadata=file_meta,
                compute_hash=False,
            )

    all_skipped = bool(result.files) and len(skip_indexes) == len(result.files)
    return skip_indexes, overrides, all_skipped, fetched


def _unfinished_files(
    conn: sqlite3.Connection, job_id: str, *, failed_too: bool
) -> dict[str, sqlite3.Row]:
    """files on disk whose post-processing was interrupted (or failed)."""
    rows = conn.execute(
        "select file_id, item_id, path, size, status from history_files where job_id = ?",
        (job_id,),
    ).fetchall()
    wanted = {"downloaded", "error"} if failed_too else {"downloaded"}
    return {
        row["file_id"]: row
        for row in rows
        if row["status"] in wanted
        and row["path"]
        # no size: the download itself failed, so the file there is not ours
        and row["size"] is not None
        and Path(row["path"]).is_file()
        # damaged since then: download it again
        and Path(row["path"]).stat().st_size == row["size"]
    }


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
) -> None:
    skip_indexes = skip_indexes or set()
    file_dest_overrides = file_dest_overrides or {}
    file_failures = file_failures or {}
    for idx, f in enumerate(result.files):
        if idx in skip_indexes:
            continue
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
                path=dest,
                status="error",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                sha256=expected_hex if algo == "sha256" else None,
                metadata=meta_payload,
                compute_hash=False,
            )
        elif dest.exists() and dest.is_file():
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=dest,
                # "downloaded": a resumed job still has to post-process it
                status="downloaded" if cancelled else "done",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                metadata=file_meta,
                compute_hash=True,
            )
        elif failed > 0:
            record_file_done(
                conn,
                job_id=job_id,
                site=result.site,
                file_id=f"{job_id}:{idx}",
                name=f.name,
                path=dest,
                status="error",
                item_id=file_meta.item_id if file_meta else None,
                canonical_url=file_meta.canonical_url if file_meta else None,
                metadata=file_meta,
                compute_hash=False,
            )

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
        status = requested_stop(conn, job_id) or ("queued" if interrupted else status)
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
