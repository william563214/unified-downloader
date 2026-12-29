"""ZIP auto-extract: hostile archives are refused and the user's files survive."""

from __future__ import annotations

import os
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
    "name", ["../evil.txt", "a/../../evil.txt", "/evil.txt", "C:/evil.txt", "..\\evil.txt", "."]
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


def test_second_archive_of_the_same_name_gets_its_own_folder(tmp_path):
    for content in ("album A", "album B"):
        archive = make_zip(tmp_path / "photos.zip", ("001.jpg", content))
        assert extract_zip(archive, options(delete_zip=True)).deleted_archive
    assert (tmp_path / "photos/001.jpg").read_text() == "album A"
    assert (tmp_path / "photos (1)/001.jpg").read_text() == "album B"


def test_an_empty_folder_of_that_name_is_used(tmp_path):
    (tmp_path / "Vol.1").mkdir()
    archive = make_zip(tmp_path / "Vol.1.zip", ("a.txt", "1"))
    for _ in range(2):
        assert extract_zip(archive, options()).ok
    assert files_under(tmp_path) == ["Vol.1 (1)/a.txt", "Vol.1.zip", "Vol.1/a.txt"]


def test_members_differing_only_in_case_are_both_kept(tmp_path):
    archive = make_zip(tmp_path / "x.zip", ("README", "upper"), ("readme", "lower"))
    result = extract_zip(archive, options(delete_zip=True))
    assert result.ok
    contents = sorted(p.read_text() for p in (tmp_path / "x").iterdir())
    assert contents == ["lower", "upper"]


@pytest.mark.parametrize("destination", ["subfolder", "same_folder"])
def test_failure_part_way_removes_only_what_it_wrote(tmp_path, destination):
    archive = tmp_path / "x.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("new/good.txt", "fine")
        zf.writestr("mine/also.txt", "fine")
        zf.writestr("mine/v.bin", b"A" * 5000)
    archive.write_bytes(archive.read_bytes().replace(b"A" * 5000, b"A" * 4999 + b"B"))
    for folder in ("mine", "x/mine"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "v.bin").write_text("mine")
    before = sorted(tmp_path.rglob("*"))
    result = extract_zip(archive, options(destination=destination, delete_zip=True))
    assert (result.ok, result.code) == (False, "extract_failed")
    assert sorted(tmp_path.rglob("*")) == before
    assert (tmp_path / "x/mine/v.bin").read_text() == "mine"


@pytest.mark.parametrize("name", [
        "report.docx",
        "book.epub",
        "app.apk",
        "comic.cbz",
        "report.docx.2",
        "app.apk.1",
    ],
)
def test_documents_that_happen_to_be_zips_are_left_alone(tmp_path, name):
    archive = make_zip(tmp_path / name, ("a.xml", "1"))
    assert extract_zip(archive, options(delete_zip=True)) is None
    assert files_under(tmp_path) == [name]


@pytest.mark.parametrize("name", [
        "download",
        "download.bin",
        "My album Vol. 1",
        "x.ZIP",
        "download.php",
        "get.aspx",
        "Release v1.2",
        "pack.zip.1",
        "x.zip.001",
        "pack.v1.2.3",
        "tool.v1.2",
        "My.Album.2023",
    ],
)
def test_unnamed_archives_are_recognized_by_content(tmp_path, name):
    assert zip_extract.is_zip_candidate(make_zip(tmp_path / name, ("a.txt", "1")))


def test_member_names_windows_cannot_store(tmp_path, monkeypatch):
    members = [
        ("Episode 1: Foo.mp4", "1"),
        ("What?.mp3", "2"),
        ("What*.mp3", "3"),
        ("dir. /aux.txt", "4"),
        ("ab:c/", ""),
        (".htaccess", "5"),
    ]
    archive = make_zip(tmp_path / "x.zip", *members)
    monkeypatch.setattr(zip_extract.sys, "platform", "win32")
    result = extract_zip(archive, options())
    monkeypatch.undo()
    assert result.ok, result
    assert files_under(tmp_path / "x") == [
        ".htaccess",
        "Episode 1_ Foo.mp4",
        "What_ (1).mp3",
        "What_.mp3",
        "dir/_aux.txt",
    ]
    assert (tmp_path / "x/ab_c").is_dir()


def test_paths_outside_the_folder_are_refused_on_windows_too(tmp_path, monkeypatch):
    archive = make_zip(tmp_path / "x.zip", ("a/../../evil.txt", "x"))
    monkeypatch.setattr(zip_extract.sys, "platform", "win32")
    assert extract_zip(archive, options()).code == "zip_slip"


# every guess affects the others, so a change has to keep all of these
samples = [
    (encoding, name)
    for encodings, names in {
        "cp932": "画像ﾌｧｲﾙ.jpg ｶﾗｵｹ音源.mp3 ﾊﾞｯｸｱｯﾌﾟ.txt ﾃﾞｰﾀ.txt ﾃﾞｰﾀ.csv ﾌｧｲﾙ一覧.xls "
        "ﾎﾞｰｶﾛ曲集.mp3 ﾒﾆｭｰ.txt ﾃｽﾄ.txt ｲﾗｽﾄ集.jpg ﾏﾝｶﾞ用.jpg "
        "初音ミ.txt 初音ミク.txt 【東方】紅魔郷.mp3 第１話.mp4 "
        "（完全版）.mp4 第1話.mp4 写真.jpg 動画.mp4 新しいフォルダー/画像.png 十.txt 予定表.txt "
        "音楽.mp3 説明書.txt 日本語.txt 能力.txt 卒業アルバム/写真１.jpg",
        "gbk": "图片.jpg 图片/1.jpg 图片1.png 目录.txt 说明.txt 照片.jpg 视频教程.mp4 音乐.mp3 "
        "我的文档.doc 中文.txt 作品集.zip 下载.txt 第01话.mp4 资料.txt 风景.jpg 使用说明书.txt "
        "封面.jpg 高清.mp4 新建文本文档.txt",
        "cp950": "許蓋功.txt 新增資料夾/圖片.jpg 第一章.mp4 照片.jpg 影片.mp4 音樂.mp3 "
        "我的文件.doc 繁體中文.txt 下載.txt 風景.jpg 封面.jpg 使用說明書.txt 高畫質.mp4 "
        "上.mp4 新.txt 2023年.txt 6寸.jpg",
        "cp437 cp850 utf-8": "España.txt mañana.txt El\xa0niño.mp4 Año\xa0nuevo.jpg "
        "Muñoz\xa0-\xa0Señor.mp3 SEÑAL.txt baño.txt otoño.jpg piñata.png señores.txt café.txt "
        "Receta\xa0de\xa0ñoquis.mp4 ñoquis.mp4 Ñoño.txt Ñengo\xa0Flow.mp3 Ñuñoa.jpg Los\xa0ñus.txt "
        "Saúl\xa0Ñíguez.mp4 Compañía\xa0Ñoña.pdf",
        "utf-8": "Привет.txt Новая\xa0папка/Документ.doc Ελλάδα.txt Φωτογραφίες/1.jpg Łódź.txt "
        "İstanbul.txt Việt\xa0Nam.txt München.txt Espan\u0303a.txt 画像.jpg 图片.jpg 圖片.jpg",
    }.items()
    for encoding in encodings.split()
    for name in (n.replace("\xa0", " ") for n in names.split(" "))
]


@pytest.mark.parametrize(
    ("encoding", "name"),
    [
        ("gbk", "测试文件.txt"),
        ("gbk", "新建文件夹/图片.jpg"),
        ("gbk", "第一章.mp4"),
        ("cp950", "測試檔案.txt"),
        ("cp950", "說明.txt"),
        ("cp950", "功能.txt"),
        ("cp932", "ソフト.txt"),
        ("cp932", "表示.txt"),
        ("cp932", "ｱｲｳ.txt"),
        *samples,
    ],
)
@pytest.mark.parametrize("sep", ["/", "\\"])
def test_old_style_names_are_decoded(monkeypatch, encoding, name, sep):
    # on Windows zipfile replaces every 0x5C byte in ZipInfo.filename
    monkeypatch.setattr(zipfile.os, "sep", sep)
    info = zipfile.ZipInfo(name.encode(encoding).decode("cp437"))
    monkeypatch.undo()
    assert zip_extract.decode_zip_filename(info) == name


def test_unicode_path_extra_field_wins_over_the_old_name():
    info = zipfile.ZipInfo("測試.txt".encode("cp950").decode("cp437"))
    info.filename = "測試.txt"  # what zipfile does with that field
    assert zip_extract.decode_zip_filename(info) == "測試.txt"


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads all")
@pytest.mark.parametrize("mode", [0o000, 0o300])
def test_a_folder_that_cannot_be_listed_is_left_alone(tmp_path, mode):
    archive = make_zip(tmp_path / "p.zip", ("a.txt", "1"))
    (tmp_path / "p").mkdir(mode=mode)
    try:
        result = extract_zip(archive, options())
    finally:
        (tmp_path / "p").chmod(0o700)
    assert result.ok
    assert files_under(tmp_path) == ["p (1)/a.txt", "p.zip"]


def test_a_drive_that_disappears_ends_the_extraction(monkeypatch):
    calls = iter(range(1000))
    monkeypatch.setattr(zip_extract.Path, "exists", lambda _self: next(calls) < 0)
    created = []
    zip_extract._make_dirs(zip_extract.Path("/"), created)
    assert created == []


def test_the_first_part_of_a_split_archive_is_left_alone(tmp_path):
    whole = make_zip(tmp_path / "x.zip", ("a.txt", "1"), ("b.txt", "2")).read_bytes()
    part = tmp_path / "big.zip.001"
    part.write_bytes(whole[: len(whole) // 2])
    assert extract_zip(part, options(delete_zip=True)) is None
    assert part.exists()


@pytest.mark.parametrize("cut", range(5, 100, 10))
def test_a_split_part_with_whole_archives_inside_is_left_alone(tmp_path, cut):
    inner = make_zip(tmp_path / "inner.cbz", ("1.jpg", os.urandom(2000))).read_bytes()
    with zipfile.ZipFile(tmp_path / "big.zip", "w") as zf:
        for n in range(20):
            zf.writestr(f"{n}.cbz", inner)
    whole = (tmp_path / "big.zip").read_bytes()
    part = tmp_path / "big.zip.001"
    part.write_bytes(whole[: len(whole) * cut // 100])
    assert extract_zip(part, options(delete_zip=True)) is None
    assert part.exists()


def make_multi_disk_zip(path):
    data = make_zip(path, ("a.txt", "1")).read_bytes()
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 2)
    path.write_bytes(data[:-22] + locator + data[-22:])
    return path


@pytest.mark.parametrize("name", ["download", "x.zip.001"])
def test_a_damaged_archive_is_reported(tmp_path, name):
    result = extract_zip(make_multi_disk_zip(tmp_path / name), options())
    assert (result.ok, result.code) == (False, "extract_failed")
