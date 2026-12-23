"""ZIP auto-extract: hostile archives are refused and the user's files survive."""

from __future__ import annotations

import stat
import struct
import zipfile
import zlib

import pytest

from udl.postprocess import zip_extract
from udl.postprocess.zip_extract import extract_options, extract_zip


def make_zip(path, *members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return path


def options(**kwargs):
    kwargs.setdefault("use_secret_password", False)
    return extract_options(enabled=True, **kwargs)


def files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def test_extracts_into_folder_named_after_archive(tmp_path):
    archive = make_zip(tmp_path / "pack.zip", ("a.txt", "1"), ("sub/b.txt", "2"))
    result = extract_zip(archive, options())
    assert result.ok and result.members == 2
    assert files_under(tmp_path) == ["pack.zip", "pack/a.txt", "pack/sub/b.txt"]


@pytest.mark.parametrize(
    "name", ["../evil.txt", "a/../../evil.txt", "/evil.txt", "C:/evil.txt", "..\\evil.txt"]
)
def test_paths_outside_the_folder_are_refused(tmp_path, name):
    archive = make_zip(tmp_path / "x.zip", (name, "x"))
    result = extract_zip(archive, options())
    assert (result.ok, result.code) == (False, "zip_slip")
    assert files_under(tmp_path) == ["x.zip"]


def test_symlinks_are_refused(tmp_path):
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive = make_zip(tmp_path / "x.zip", (link, "/etc/passwd"))
    assert extract_zip(archive, options()).code == "zip_symlink"


@pytest.mark.parametrize("limits", [{"max_ratio": 10}, {"max_uncompressed": 1000}])
def test_zip_bombs_are_refused(tmp_path, limits):
    archive = make_zip(tmp_path / "x.zip", ("zeros", b"\0" * 100_000))
    limits.setdefault("max_ratio", 1e9)
    assert extract_zip(archive, options(**limits)).code == "zip_bomb"
    assert files_under(tmp_path) == ["x.zip"]


def test_same_folder_never_overwrites_existing_files(tmp_path):
    (tmp_path / "notes.txt").write_text("mine")
    archive = make_zip(tmp_path / "x.zip", ("notes.txt", "theirs"), ("x.zip", "not the archive"))
    before = archive.read_bytes()
    result = extract_zip(archive, options(destination="same_folder"))
    assert result.ok
    assert (tmp_path / "notes.txt").read_text() == "mine"
    assert (tmp_path / "notes (1).txt").read_text() == "theirs"
    assert archive.read_bytes() == before
    assert (tmp_path / "x (1).zip").read_text() == "not the archive"


def test_archive_without_suffix(tmp_path):
    archive = make_zip(tmp_path / "download", ("a.txt", "1"))
    result = extract_zip(archive, options())
    assert result.ok
    assert files_under(tmp_path) == ["download", "download_extracted/a.txt"]


def test_corrupt_member_leaves_no_file_and_keeps_archive(tmp_path):
    archive = tmp_path / "x.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("v.bin", b"A" * 5000)
    archive.write_bytes(archive.read_bytes().replace(b"A" * 5000, b"A" * 4999 + b"B"))
    result = extract_zip(archive, options(delete_zip=True))
    assert (result.ok, result.code) == (False, "extract_failed")
    assert files_under(tmp_path) == ["x.zip"]


class zip_crypto:
    """traditional PKWARE cipher; zipfile can read it but not write it."""

    def __init__(self, password):
        self.keys = [0x12345678, 0x23456789, 0x34567890]
        for byte in password:
            self._update(byte)

    def _update(self, byte):
        k = self.keys
        k[0] = ~zlib.crc32(bytes([byte]), ~k[0] & 0xFFFFFFFF) & 0xFFFFFFFF
        k[1] = ((k[1] + (k[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k[2] = ~zlib.crc32(bytes([k[1] >> 24]), ~k[2] & 0xFFFFFFFF) & 0xFFFFFFFF

    def _stream(self):
        t = (self.keys[2] | 2) & 0xFFFF
        return ((t * (t ^ 1)) >> 8) & 0xFF

    def encrypt(self, data):
        out = bytearray()
        for byte in data:
            out.append(byte ^ self._stream())
            self._update(byte)
        return bytes(out)

    def decrypt(self, data):
        out = bytearray()
        for byte in data:
            out.append(byte ^ self._stream())
            self._update(out[-1])
        return bytes(out)


def make_encrypted_zip(path, data, password, *, method=0):
    crc = zlib.crc32(data)
    body = zip_crypto(password).encrypt(b"\0" * 11 + bytes([crc >> 24]) + data)
    common = struct.pack("<HHHHHIII", 20, 1, method, 0, 0x21, crc, len(body), len(data))
    local = b"PK\x03\x04" + common + struct.pack("<HH", 5, 0) + b"v.bin" + body
    central = b"PK\x01\x02" + b"\x14\0" + common + struct.pack("<HHHHHII", 5, 0, 0, 0, 0, 0, 0)
    central += b"v.bin"
    end = b"PK\x05\x06" + struct.pack("<HHHHIIH", 0, 0, 1, 1, len(central), len(local), 0)
    path.write_bytes(local + central + end)
    return path, body[:12], crc >> 24


def test_password_list_skips_one_that_only_passes_the_header_check(tmp_path, monkeypatch):
    # the header check is a single byte, so about 1 wrong password in 256 gets past it
    data = bytes(range(256)) * 40
    archive, header, check = make_encrypted_zip(tmp_path / "x.zip", data, b"right")
    lucky = next(
        str(n) for n in range(100_000) if zip_crypto(str(n).encode()).decrypt(header)[11] == check
    )
    monkeypatch.setattr(zip_extract, "passwords_for_try", lambda: [("1", lucky), ("2", "right")])
    result = extract_zip(archive, options(use_secret_password=True, promote_on_success=False))
    assert (result.ok, result.password_index) == (True, 2)
    assert (tmp_path / "x" / "v.bin").read_bytes() == data


def test_wrong_or_missing_password(tmp_path):
    archive, *_ = make_encrypted_zip(tmp_path / "x.zip", b"secret", b"right")
    assert extract_zip(archive, options()).code == "needs_password"
    wrong = extract_zip(archive, options(password="nope", password_mode="single"))
    assert wrong.code == "needs_password"
    assert files_under(tmp_path) == ["x.zip"]


def test_aes_is_reported_as_unsupported_not_as_a_wrong_password(tmp_path):
    archive, *_ = make_encrypted_zip(tmp_path / "x.zip", b"secret", b"right", method=99)
    result = extract_zip(archive, options(password="right", password_mode="single"))
    assert result.code == "extract_failed"
    assert "AES" in result.message


def test_shift_jis_names_are_decoded(tmp_path):
    archive = make_zip(tmp_path / "x.zip", ("XXXXXX.txt", "1"))
    archive.write_bytes(archive.read_bytes().replace(b"XXXXXX", "初音ミ".encode("cp932")))
    assert extract_zip(archive, options()).ok
    assert files_under(tmp_path) == ["x.zip", "x/初音ミ.txt"]
