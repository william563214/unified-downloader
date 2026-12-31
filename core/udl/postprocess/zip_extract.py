"""safe ZIP auto-extract postprocessor (stdlib zipfile only).

Runs after download completes and checksum / AV hook (if configured) pass.
Guards against zip-slip absolute paths symlinks and zip bombs.
Filename encoding: UTF-8 flag then cp437 with cp932/gbk/cp950 detection for CJK names.
Encrypted archives are not cracked; status needs_password when password required.
"""

from __future__ import annotations

import re
import stat
import sys
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any, Literal

from udl.events import emitter
from udl.naming import _file_ext_re, _windows_reserved, unique_path
from udl.postprocess.zip_passwords import passwords_for_try, promote_password

# lowercase constants per project convention
zip_magic = b"PK\x03\x04"
default_max_uncompressed = 4 * 1024 * 1024 * 1024
default_max_ratio = 100.0
extract_destination = Literal["subfolder", "same_folder"]
extract_override = Literal["inherit", "on", "off"]
password_mode = Literal["list", "single", "off"]

# unix symlink file type in zip external_attr high word
_unix_ifmt = 0o170000
_unix_iflnk = 0o120000
# half-width katakana in an order Japanese allows, e.g. a small ｬ only after ｷ, ｼ, ...
_kana_run_re = re.compile("[ｦ-ﾟ]+")
_kana_word_re = re.compile(
    "(?:(?:[ｷｼﾁﾆﾋﾐﾘ][ﾞﾟ]?[ｬｭｮ]|[ｳｼﾁﾂﾃﾄﾌ]ﾞ?[ｧ-ｫｭ]|[ｳｶ-ﾄﾊ-ﾎ]ﾞ|[ﾊ-ﾎ]ﾟ|[ｦｱ-ﾜ])ｰ?ﾝ?ｯ?)+"
)
# endings that say nothing about the content: "v1.2", "pack.zip.1", "download.php"
_vague_ext_re = re.compile(r"\.(\d+|bin|php|aspx?|jsp|cgi)", re.IGNORECASE)
# ZIP-based types: "report.docx.2" is a document, "tool.v1.2" may be an archive
_zip_based_exts = frozenset(
    ".docx .xlsx .pptx .odt .ods .odp .epub .apk .jar .cbz .ipa".split()
)
# WinZip AES marker; zipfile only decrypts the traditional cipher
_aes_method = 99


@dataclass
class extract_options:
    """auto-extract settings (global + per-job override)."""

    enabled: bool = False
    override: extract_override = "inherit"
    destination: extract_destination = "subfolder"
    delete_zip: bool = False
    max_uncompressed: int = default_max_uncompressed
    max_ratio: float = default_max_ratio
    password: str | None = None
    password_mode: password_mode = "list"
    promote_on_success: bool = True
    use_secret_password: bool = True

    def resolved_enabled(self) -> bool:
        if self.override == "on":
            return True
        if self.override == "off":
            return False
        return bool(self.enabled)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "override": self.override,
            "destination": self.destination,
            "delete_zip": self.delete_zip,
            "max_uncompressed": self.max_uncompressed,
            "max_ratio": self.max_ratio,
            "password_mode": self.password_mode,
            "promote_on_success": self.promote_on_success,
            "use_secret_password": self.use_secret_password,
            # never serialize password material
        }

    @classmethod
    def from_mapping(cls, data: dict[str, Any] | None) -> extract_options:
        if not data:
            return cls()
        dest = str(
            data.get("destination")
            or data.get("extract_to")
            or data.get("extractTo")
            or "subfolder"
        ).strip().lower()
        if dest in {"same", "same_folder", "flat"}:
            dest = "same_folder"
        else:
            dest = "subfolder"
        override = str(
            data.get("override")
            or data.get("auto_extract_override")
            or data.get("autoExtractOverride")
            or "inherit"
        ).strip().lower()
        if override not in {"inherit", "on", "off"}:
            override = "inherit"
        mode = str(
            data.get("password_mode")
            or data.get("extract_password_mode")
            or data.get("extractPasswordMode")
            or "list"
        ).strip().lower()
        if mode in {"single", "one", "password"}:
            mode = "single"
        elif mode in {"off", "none", "disable", "disabled"}:
            mode = "off"
        else:
            mode = "list"
        try:
            max_bytes = int(
                data.get("max_uncompressed")
                or data.get("extract_max_uncompressed")
                or default_max_uncompressed
            )
        except (TypeError, ValueError):
            max_bytes = default_max_uncompressed
        try:
            max_ratio = float(
                data.get("max_ratio")
                or data.get("extract_max_ratio")
                or default_max_ratio
            )
        except (TypeError, ValueError):
            max_ratio = default_max_ratio
        password = data.get("password") or data.get("extract_password")
        password_s = str(password) if password else None
        use_secret = data.get("use_secret_password")
        if use_secret is None:
            use_secret = data.get("useSecretPassword")
        if use_secret is None:
            use_secret = True
        promote = data.get("promote_on_success")
        if promote is None:
            promote = data.get("extract_promote_password")
        if promote is None:
            promote = data.get("extractPromotePassword")
        if promote is None:
            promote = True
        enabled = bool(
            data.get("enabled")
            if "enabled" in data
            else data.get("auto_extract_zip")
            if "auto_extract_zip" in data
            else data.get("autoExtractZip")
        )
        return cls(
            enabled=enabled,
            override=override,  # type: ignore[arg-type]
            destination=dest,  # type: ignore[arg-type]
            delete_zip=bool(
                data.get("delete_zip")
                or data.get("extract_delete_zip")
                or data.get("extractDeleteZip")
            ),
            max_uncompressed=max(1, max_bytes),
            max_ratio=max(1.0, max_ratio),
            password=password_s,
            password_mode=mode,  # type: ignore[arg-type]
            promote_on_success=bool(promote),
            use_secret_password=bool(use_secret),
        )


@dataclass
class extract_result:
    ok: bool
    path: str
    dest: str | None = None
    members: int = 0
    deleted_archive: bool = False
    code: str | None = None
    message: str | None = None
    extracted_paths: list[str] = field(default_factory=list)
    password_index: int | None = None
    password_count: int | None = None
    placement: str | None = None  # the settings that chose the place, see chain.py

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "path": self.path,
            "dest": self.dest,
            "members": self.members,
            "deleted_archive": self.deleted_archive,
            "code": self.code,
            "message": self.message,
            "extracted_paths": list(self.extracted_paths),
            "password_index": self.password_index,
            "password_count": self.password_count,
            "placement": self.placement,
        }


def is_zip_candidate(path: str | Path) -> bool:
    """true for .zip, and for ZIP content when the name says nothing about the type.

    .docx, .epub, .apk and .cbz are ZIP files too, but not archives to unpack.
    """
    target = Path(path)
    if not target.is_file():
        return False
    if target.suffix.lower() == ".zip":
        return True
    ext = _file_ext_re.search(target.name)
    if ext and not _vague_ext_re.fullmatch(ext.group()):
        return False
    numbered = ext is not None and ext.group()[1:].isdigit()
    if numbered and Path(target.stem).suffix.lower() in _zip_based_exts:
        return False
    try:
        with target.open("rb") as fh:
            if fh.read(4) != zip_magic:
                return False
            # the end of the index is followed by a comment of at most 64 KB;
            # is_zipfile() treats damaged archives differently in each Python version
            fh.seek(max(0, target.stat().st_size - 65_557))
            tail = fh.read()
    except OSError:
        return False
    # the first part of a split archive has no index, or that of a ZIP inside it
    if b"PK\x05\x06" not in tail:
        return False
    if numbered:
        try:
            with zipfile.ZipFile(target) as zf:
                return min((i.header_offset for i in zf.infolist()), default=0) == 0
        except Exception:  # noqa: BLE001 — damaged: the extraction reports why
            pass
    return True


def resolve_password_candidates(
    options: extract_options,
) -> list[tuple[str | None, str]]:
    """ordered (entry_id|None, password) candidates. capped to user-supplied list."""
    mode = options.password_mode
    if mode == "off":
        return []
    if mode == "single":
        if options.password:
            return [(None, options.password)]
        return []
    # list mode: optional one-off password first then global table
    candidates: list[tuple[str | None, str]] = []
    if options.password:
        candidates.append((None, options.password))
    if options.use_secret_password:
        for entry_id, password in passwords_for_try():
            if options.password and password == options.password:
                continue
            candidates.append((entry_id, password))
    return candidates


def decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """decode member name: UTF-8 flag else cp437 bytes with cp932/gbk/cp950 fallback."""
    # on Windows zipfile has turned every 0x5C byte of .filename into "/", even
    # the second half of a Shift-JIS or Big5 character
    original = info.orig_filename.split("\0")[0]
    if info.flag_bits & 0x800 or info.filename.replace("\\", "/") != original.replace("\\", "/"):
        # the second case: the archive also has the name as UTF-8 (extra field 0x7075)
        return info.filename.replace("\\", "/")
    try:
        raw = original.encode("cp437")
    except UnicodeEncodeError:
        return info.filename.replace("\\", "/")
    # prefer utf-8 if the bytes happen to be utf-8
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    else:
        # the GBK bytes of a few common words are valid UTF-8, for characters
        # that hardly occur in names ("图片" gives U+037C, "目录" U+013F)
        if re.search("[\u0370-\u037f\u013f]", text):
            try:
                text = raw.decode("gb2312")
            except UnicodeDecodeError:
                pass
        return text.replace("\\", "/")
    best = raw.decode("cp437", errors="replace").replace("\\", "/")
    best_score = _cjk_score(best)
    for enc in ("cp932", "gbk", "cp950"):
        try:
            text = raw.decode(enc).replace("\\", "/")
        except UnicodeDecodeError:
            continue
        if enc == "cp950" and _is_western(text):
            continue
        score = _cjk_score(text)
        if enc == "gbk":
            # rare characters count nothing: rather another encoding read as GBK
            score -= 2 * sum(1 for ch in text if _is_hanzi(ch) and not _in_gb2312(ch))
        if score > best_score:
            best = text
            best_score = score
    return best


def _is_hanzi(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff"


def _in_gb2312(ch: str) -> bool:
    try:
        ch.encode("gb2312")
    except UnicodeEncodeError:
        return False
    return True


def _is_western(big5_text: str) -> bool:
    """true for "España": cp950 reads ñ and the next letter as one character."""
    hanzi = "[\u3400-\u9fff\uf900-\ufaff]"
    # "Ñoño": nothing but ñ or Ñ with a vowel, í or ó; after a digit it is "6寸"
    pairs = [ch.encode("cp950") for ch in big5_text if _is_hanzi(ch)]
    if (
        pairs
        and all(re.fullmatch(rb"[\xa4\xa5][aeiou\xa1\xa2]", pair) for pair in pairs)
        and not re.search(rf"\d{hanzi}", big5_text)
    ):
        return True
    return bool(re.search(f"[A-Za-z]{hanzi}", big5_text)) and not re.search(
        f"{hanzi}{{2}}", big5_text
    )


def _is_kana_spelling(text: str) -> bool:
    """true when half-width katakana look like Japanese rather than Chinese bytes."""
    runs = _kana_run_re.findall(text)
    marks = re.findall("[ｧ-ｰﾞﾟ]", "".join(runs))
    return len(marks) >= 2 and all(_kana_word_re.fullmatch(run) for run in runs)


def _cjk_score(text: str) -> float:
    score = 0.0
    half_width = 2 if _is_kana_spelling(text) else 0.5
    for ch in text:
        code = ord(ch)
        if ch == "\ufffd":
            score -= 8
            continue
        if (
            0x3040 <= code <= 0x30FF
            or 0x3400 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
        ):
            score += 2
        elif 0xFF66 <= code <= 0xFF9F:
            # what Chinese bytes look like when read as cp932
            score += half_width
        elif code < 32 and ch not in "\t\n\r":
            score -= 4
    return score


def _is_symlink_member(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0xFFFF
    if mode and (mode & _unix_ifmt) == _unix_iflnk:
        return True
    # some creators set ms-dos directory bit oddly ignore unless unix mode says link
    name = info.filename
    return name.endswith("/") and bool(mode and stat.S_ISLNK(mode))


def _is_unsafe_member_name(name: str) -> bool:
    if not name or name.strip() == "":
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("//"):
        return True
    # windows drive / unc
    if len(normalized) >= 2 and normalized[1] == ":":
        return True
    parts = normalized.split("/")
    if any(p == ".." for p in parts):
        return True
    return False


def _windows_member_name(name: str) -> str:
    """replace what Windows cannot store; ":" would even hide the data in a stream."""
    parts = []
    for part in name.split("/"):
        if part in {"", "."}:
            continue
        part = re.sub(r'[:<>|"?*\x00-\x1f]', "_", part).rstrip(". ") or "_"
        if part.split(".")[0].rstrip().upper() in _windows_reserved:
            part = f"_{part}"
        parts.append(part)
    return "/".join(parts)


def destination_dir(archive: Path, destination: extract_destination) -> Path:
    if destination == "same_folder":
        return archive.parent
    # subfolder named after archive stem next to it
    folder = archive.parent / archive.stem
    if folder.is_file():
        # an archive without a suffix would have to be its own folder
        folder = archive.parent / f"{archive.name}_extracted"
    base = folder
    numbers = count(1)
    # another archive of that name, or the user, may have files there
    while folder.exists() and not _is_empty_dir(folder):
        folder = base.with_name(f"{base.name} ({next(numbers)})")
    return folder


def _is_empty_dir(folder: Path) -> bool:
    try:
        return not any(folder.iterdir())
    except OSError:  # a file, or a folder that may not be listed
        return False


def _make_dirs(folder: Path, created: list[Path]) -> None:
    missing = []
    # a drive that is gone is its own parent
    while not folder.exists() and folder != folder.parent:
        missing.append(folder)
        folder = folder.parent
    for path in reversed(missing):
        path.mkdir(exist_ok=True)
        created.append(path)


def _remove_created(created: list[Path]) -> None:
    """undo a failed extraction, so a retry does not leave half a copy behind."""
    for path in reversed(created):
        try:
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
        except OSError:
            continue


def after_extract_classify_hook(
    extracted_paths: list[Path],
    *,
    archive: Path,
    source_url: str | None = None,
    metadata: dict[str, Any] | None = None,
    rules: list[Any] | None = None,
    classify_root: Path | None = None,
    move_template: str | None = None,
    output_root: Path | None = None,
    name_conflict: str = "rename",
    na_placeholder: str = "",
    emit: emitter | None = None,
    job: str | None = None,
    file: str | None = None,
    written: set[str] | None = None,
) -> list[dict[str, Any]]:
    """apply folder classification and optional move_template after ZIP extract.

    Uses #27 ``classify_paths`` for type/URL rules, then optional #26
    ``move_template`` relocation. Best-effort; never raises.
    """
    if not extracted_paths:
        return []
    root = (
        classify_root
        if classify_root is not None
        else (output_root if output_root is not None else archive.parent)
    )
    moved: list[dict[str, Any]] = []
    current_paths = list(extracted_paths)
    if rules:
        from udl.rules import classify_paths

        moved = classify_paths(
            current_paths,
            rules,
            source_url=source_url,
            metadata=metadata,
            root=root,
        )
        if moved:
            current_paths = [
                Path(str(item.get("to") or item.get("from") or ""))
                for item in moved
                if item.get("to") or item.get("from")
            ]
            current_paths = [p for p in current_paths if p]
    if (move_template or "").strip():
        from udl.postprocess.chain import classify_and_move_paths

        extra = classify_and_move_paths(
            current_paths,
            metadata=metadata,
            rules=None,
            move_template=move_template,
            output_root=root,
            name_conflict=name_conflict,
            na_placeholder=na_placeholder,
            source_url=source_url,
            written=written,
        )
        for old, new in extra:
            moved.append({"from": str(old), "to": str(new), "via": "move_template"})
    if emit is not None and moved:
        emit.postprocess(
            job=job or "",
            step="move",
            file=file,
            path=str(archive),
            role="classify",
            message=f"classified {len(moved)} extracted files",
            ok=True,
        )
    return moved


def extract_zip(
    path: str | Path,
    options: extract_options,
    *,
    emit: emitter | None = None,
    job: str | None = None,
    file: str | None = None,
    source_url: str | None = None,
    metadata: dict[str, Any] | None = None,
    rules: list[Any] | None = None,
    classify_root: Path | None = None,
    classify_hook: Callable[..., None] | None = None,
    move_template: str | None = None,
    name_conflict: str = "rename",
    na_placeholder: str = "",
    written: set[str] | None = None,
) -> extract_result | None:
    """extract one archive when enabled and recognized. returns None when skipped.

    written: see ``chain.move_file``.
    """
    if not options.resolved_enabled():
        return None
    archive = Path(path)
    if not is_zip_candidate(archive):
        return None

    dest_root = destination_dir(archive, options.destination)
    if emit is not None:
        emit.extracting(
            job=job or "",
            file=file,
            path=str(archive),
            dest=str(dest_root),
        )
        emit.postprocess(
            job=job or "",
            step="extracting",
            file=file,
            path=str(archive),
            role="extract",
            message="extracting zip",
            ok=None,
        )

    created: list[Path] = []
    try:
        result = _extract_safe(
            archive,
            dest_root,
            options=options,
            created=created,
        )
    except Exception as exc:  # noqa: BLE001
        result = extract_result(
            ok=False,
            path=str(archive),
            dest=str(dest_root),
            code="extract_failed",
            message=str(exc),
        )

    if not result.ok:
        _remove_created(created)

    if result.ok:
        hook = classify_hook or after_extract_classify_hook
        try:
            moved = hook(
                [Path(p) for p in result.extracted_paths],
                archive=archive,
                source_url=source_url,
                metadata=metadata,
                rules=rules,
                classify_root=classify_root if classify_root is not None else dest_root,
                move_template=move_template,
                output_root=dest_root,
                name_conflict=name_conflict,
                na_placeholder=na_placeholder,
                emit=emit,
                job=job,
                file=file,
                written=written,
            )
            if isinstance(moved, list) and moved:
                # a rule and then the template may both move a file
                places = list(result.extracted_paths)
                for item in moved:
                    old, new = str(item.get("from") or ""), str(item.get("to") or "")
                    if new:
                        places = [new if place == old else place for place in places]
                result.extracted_paths = places
        except TypeError:
            # custom classify_hook with older signature
            try:
                hook(
                    [Path(p) for p in result.extracted_paths],
                    archive=archive,
                    source_url=source_url,
                    metadata=metadata,
                    rules=rules,
                )
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            # classification is best-effort never fail extract
            pass
        if emit is not None:
            emit.extracted(
                job=job or "",
                file=file,
                path=str(archive),
                dest=result.dest,
                members=result.members,
                deleted_archive=result.deleted_archive,
                message=result.message,
            )
            emit.postprocess(
                job=job or "",
                step="extracted",
                file=file,
                path=result.dest or str(archive),
                role="extract",
                message=result.message or "extracted",
                ok=True,
            )
        return result

    if emit is not None:
        emit.failed(
            job=job or "",
            file=file,
            path=str(archive),
            dest=result.dest,
            code=result.code,
            message=result.message,
            phase="extract",
        )
        emit.postprocess(
            job=job or "",
            step="failed",
            file=file,
            path=str(archive),
            role="extract",
            message=result.message or "extract failed",
            ok=False,
            code=result.code,
        )
        emit.error(
            job=job,
            file=file,
            message=result.message or "extract failed",
            code=result.code or "extract_failed",
        )
    return result


def _probe_password(
    zf: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    candidates: list[tuple[str | None, str]],
) -> tuple[bytes | None, int | None, str | None, int]:
    """try candidates in order against the smallest encrypted member.

    The header check is one byte, so 1 wrong password in 256 passes it; only
    reading the member to its end (CRC) tells them apart.

    returns (pwd_bytes, 1-based index, entry_id, candidate_count).
    index/entry_id are None when archive is not encrypted.
    """
    count = len(candidates)
    encrypted = [info for info in infos if info.flag_bits & 0x1]
    if not encrypted:
        return None, None, None, count
    probe = min(encrypted, key=lambda info: (info.file_size == 0, info.file_size))
    for index, (entry_id, password) in enumerate(candidates, start=1):
        pwd_bytes = password.encode("utf-8")
        try:
            with zf.open(probe, "r", pwd=pwd_bytes) as src:
                while src.read(1024 * 1024):
                    pass
            return pwd_bytes, index, entry_id, count
        except RuntimeError:
            continue
        except zipfile.BadZipFile:
            continue
        except Exception:  # noqa: BLE001 — try next user password only
            continue
    return None, None, None, count


def _extract_safe(
    archive: Path,
    dest_root: Path,
    *,
    options: extract_options,
    created: list[Path],
) -> extract_result:
    """extract into dest_root; ``created`` collects every new file and folder."""
    if not archive.is_file():
        return extract_result(
            ok=False,
            path=str(archive),
            dest=str(dest_root),
            code="extract_failed",
            message="archive missing",
        )

    try:
        zf = zipfile.ZipFile(archive, "r")
    except zipfile.BadZipFile:
        return extract_result(
            ok=False,
            path=str(archive),
            dest=str(dest_root),
            code="extract_failed",
            message="not a valid zip archive",
        )

    extracted: list[str] = []
    total_uncompressed = 0
    total_compressed = 0
    password_index: int | None = None
    password_count: int | None = None
    used_entry_id: str | None = None

    with zf:
        infos = zf.infolist()
        # pre-scan bomb / slip / symlink / encryption
        encrypted = False
        for info in infos:
            name = decode_zip_filename(info)
            if _is_unsafe_member_name(name):
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="zip_slip",
                    message=f"unsafe zip member path: {name}",
                )
            if _is_symlink_member(info):
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="zip_symlink",
                    message=f"symlink members are not allowed: {name}",
                )
            if info.compress_type == _aes_method:
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="extract_failed",
                    message="AES-encrypted zip is not supported",
                )
            if info.flag_bits & 0x1:
                encrypted = True
            total_uncompressed += max(0, int(info.file_size))
            total_compressed += max(0, int(info.compress_size))
            if info.compress_size > 0:
                ratio = float(info.file_size) / float(info.compress_size)
                if ratio > options.max_ratio:
                    return extract_result(
                        ok=False,
                        path=str(archive),
                        dest=str(dest_root),
                        code="zip_bomb",
                        message=(
                            f"member compression ratio {ratio:.1f} exceeds "
                            f"limit {options.max_ratio}"
                        ),
                    )

        if total_uncompressed > options.max_uncompressed:
            return extract_result(
                ok=False,
                path=str(archive),
                dest=str(dest_root),
                code="zip_bomb",
                message=(
                    f"total uncompressed size {total_uncompressed} exceeds "
                    f"limit {options.max_uncompressed}"
                ),
            )
        if total_compressed > 0:
            overall = float(total_uncompressed) / float(total_compressed)
            if overall > options.max_ratio:
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="zip_bomb",
                    message=(
                        f"archive compression ratio {overall:.1f} exceeds "
                        f"limit {options.max_ratio}"
                    ),
                )

        candidates = resolve_password_candidates(options)
        password_count = len(candidates) if encrypted else None
        pwd_bytes: bytes | None = None
        if encrypted:
            if not candidates:
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="needs_password",
                    message="zip is password-protected",
                    password_count=0,
                )
            pwd_bytes, password_index, used_entry_id, password_count = _probe_password(
                zf, infos, candidates
            )
            if pwd_bytes is None:
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="needs_password",
                    message=(
                        f"zip password required or incorrect "
                        f"(tried {password_count} of {password_count})"
                    ),
                    password_count=password_count,
                )

        _make_dirs(dest_root, created)
        dest_resolved = dest_root.resolve()

        for info in infos:
            name = decode_zip_filename(info)
            is_dir = name.endswith("/")
            if sys.platform == "win32":
                name = _windows_member_name(name)
            if is_dir:
                target = dest_resolved / name.rstrip("/")
                if not _is_within_dir(dest_resolved, target):
                    return extract_result(
                        ok=False,
                        path=str(archive),
                        dest=str(dest_root),
                        code="zip_slip",
                        message=f"zip-slip blocked: {name}",
                    )
                _make_dirs(target, created)
                continue

            target = dest_resolved / name
            if target == dest_resolved or not _is_within_dir(dest_resolved, target):
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="zip_slip",
                    message=f"zip-slip blocked: {name}",
                )
            _make_dirs(target.parent, created)
            # same_folder holds the user's other downloads and the archive itself;
            # anywhere, two members may differ only in case or share a name
            target = unique_path(target)
            created.append(target)
            complete = False
            try:
                with zf.open(info, "r", pwd=pwd_bytes) as src, target.open("wb") as out:
                    written = 0
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > options.max_uncompressed:
                            return extract_result(
                                ok=False,
                                path=str(archive),
                                dest=str(dest_root),
                                code="zip_bomb",
                                message="uncompressed write exceeded limit",
                            )
                        out.write(chunk)
                complete = True
            except RuntimeError as exc:
                # zipfile raises RuntimeError for bad password
                msg = str(exc).lower()
                if "password" in msg or "encrypted" in msg:
                    return extract_result(
                        ok=False,
                        path=str(archive),
                        dest=str(dest_root),
                        code="needs_password",
                        message="zip password required or incorrect",
                        password_count=password_count,
                    )
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="extract_failed",
                    message=str(exc),
                )
            except zipfile.BadZipFile as exc:
                return extract_result(
                    ok=False,
                    path=str(archive),
                    dest=str(dest_root),
                    code="extract_failed",
                    message=str(exc),
                )
            finally:
                if not complete:
                    target.unlink(missing_ok=True)
            extracted.append(str(target))

    deleted = False
    if options.delete_zip and extracted:
        try:
            archive.unlink()
            deleted = True
        except OSError:
            deleted = False

    if (
        options.promote_on_success
        and used_entry_id
        and password_index is not None
        and password_index > 1
    ):
        try:
            promote_password(used_entry_id)
        except Exception:  # noqa: BLE001
            pass

    if password_index is not None and password_count:
        message = (
            f"extracted {len(extracted)} files "
            f"(password {password_index} of {password_count})"
        )
    else:
        message = f"extracted {len(extracted)} files"

    return extract_result(
        ok=True,
        path=str(archive),
        dest=str(dest_root),
        members=len(extracted),
        deleted_archive=deleted,
        message=message,
        extracted_paths=extracted,
        password_index=password_index,
        password_count=password_count,
    )


def _is_within_dir(root: Path, target: Path) -> bool:
    try:
        root_r = root.resolve()
        target_r = target.resolve()
    except OSError:
        return False
    try:
        target_r.relative_to(root_r)
        return True
    except ValueError:
        return False


def retry_extract_path(
    archive: str | Path,
    options: extract_options | None = None,
    *,
    password: str | None = None,
    password_mode: password_mode | None = None,
    promote_on_success: bool | None = None,
    emit: emitter | None = None,
    job: str | None = None,
    file: str | None = None,
) -> extract_result:
    """re-run extraction for repair center / GUI retry."""
    opts = options or extract_options(enabled=True, override="on")
    mode: password_mode
    if password_mode is not None:
        mode = password_mode
    elif password:
        mode = "single"
    else:
        mode = "list"
    opts = extract_options(
        enabled=True,
        override="on",
        destination=opts.destination,
        delete_zip=opts.delete_zip,
        max_uncompressed=opts.max_uncompressed,
        max_ratio=opts.max_ratio,
        password=password if password is not None else opts.password,
        password_mode=mode,
        promote_on_success=(
            opts.promote_on_success if promote_on_success is None else promote_on_success
        ),
        use_secret_password=True,
    )
    result = extract_zip(
        archive,
        opts,
        emit=emit,
        job=job,
        file=file,
    )
    if result is None:
        return extract_result(
            ok=False,
            path=str(archive),
            code="extract_failed",
            message="not a zip archive",
        )
    return result
