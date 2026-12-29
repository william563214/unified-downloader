"""Bilibili login, item selection and output files; every API reply is faked."""

from __future__ import annotations

import http.server
import json
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from udl.cli import _bilibili_from_args, _build_parser
from udl.config import udl_config
from udl.events import emitter
from udl.extractors.bilibili import extractor as bili
from udl.extractors.bilibili import login
from udl.session import finalize_download, prepare_download
from udl.store.db import connect
from udl.store.history import list_history

space_url = "https://space.bilibili.com/1/video"


class fake_api:
    """an UP space of `videos` ([id, number of parts]), ten to a page."""

    has_session = True

    def __init__(self, videos, base="http://x.invalid"):
        self.videos = [(v, 1) if isinstance(v, str) else v for v in videos]
        self.base = base
        self.asked = []
        self.history_list = []
        self.watchlater_list = []
        self.folders = {}

    def bootstrap(self):
        pass

    def close(self):
        pass

    def space_card(self, mid):
        return {"card": {"name": "up"}}

    def space_videos(self, mid, pn=1, keyword=""):
        rows = [
            {"bvid": v, "title": f"t{v}", "length": f"{i}:00"}
            for i, (v, _) in enumerate(self.videos, start=1)
        ]
        return {
            "list": {"vlist": rows[(pn - 1) * 10 : pn * 10]},
            "page": {"count": len(rows), "ps": 10, "pn": pn},
        }

    def history(self, pn=1, keyword=""):
        return {"list": self.history_list, "page": {"total": len(self.history_list)}}

    def watchlater(self, pn=1, keyword=""):
        return {"list": self.watchlater_list, "count": len(self.watchlater_list)}

    def followed_bangumi(self, pn=1):
        return {"list": [{"season_id": 5, "title": "S"}], "total": 1}

    def bangumi_season(self, **_):
        episodes = [{"id": 70 + i, "bvid": f"BVe{i}", "cid": 700 + i} for i in (1, 2)]
        return {"title": "S", "season_id": 5, "episodes": episodes}

    def favorite_folders(self):
        return {"list": [{"id": fid, "title": f"f{fid}"} for fid in self.folders]}

    def favlist(self, fid, pn=1, keyword=""):
        medias = [{"bvid": v, "title": f"t{v}"} for v in self.folders[fid]]
        return {"info": {"title": "fav", "media_count": len(medias)}, "medias": medias}

    def view(self, bvid):
        count = dict(self.videos).get(bvid, 1)
        pages = [
            {"page": n, "cid": self.cid(bvid, n), "part": f"part{n}"}
            for n in range(1, count + 1)
        ]
        return {"bvid": bvid, "aid": 9, "title": f"t{bvid}", "pages": pages}

    @staticmethod
    def cid(bvid, page):
        return int.from_bytes(bvid.encode()[-3:], "big") * 100 + page

    def playurl_video(self, *, bvid, cid, qn=127):
        self.asked.append((bvid, cid))
        return {
            "dash": {
                "video": [{"id": 80, "codecid": 7, "baseUrl": f"{self.base}/{bvid}/v"}],
                "audio": [{"id": 30280, "baseUrl": f"{self.base}/{bvid}/a"}],
            }
        }

    def player_v2(self, **_):
        tracks = [
            {"lan": lan, "subtitle_url": f"//x.invalid/{lan}"}
            for lan in ("zh-CN", "en-US", "ja")
        ]
        return {"subtitle": {"subtitles": tracks}}

    def get_json_url(self, url):
        return {"body": [{"from": 0, "to": 1, "content": url.rsplit("/", 1)[1]}]}

    def fetch_danmaku_entries(self, cid, **_):
        return [{"stime": 0, "mode": 1, "color": 0xFFFFFF, "text": "hello"}]


def extractor(api, *argv, url=space_url):
    args = _build_parser().parse_args(["get", url, "-o", "out", *argv])
    ext = _bilibili_from_args(args)
    ext._client = api
    return ext


def picked(api, *argv, url=space_url):
    return [f.meta["bvid"] for f in extractor(api, *argv, url=url).resolve(url).files]


def bv(*numbers):
    return [f"BV{n}" for n in numbers]


@pytest.fixture
def no_ffmpeg(monkeypatch):
    """merge = copy the video stream; records the subtitle tracks it was given."""
    merged = []

    def merge(video, audio, dest, *, subtitle_paths=None, **_):
        merged.append([(p.name, p.read_text("utf-8")) for p, _ in subtitle_paths or []])
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(video.read_bytes())

    monkeypatch.setattr(bili, "find_ffmpeg", lambda *_: "ffmpeg")
    monkeypatch.setattr(bili, "merge_dash", merge)
    return merged


@pytest.fixture
def cdn():
    """serves /BVx/v as a long run of `BVx|`; `stall` stops a stream half way."""
    state = SimpleNamespace(stall=None, stalled=threading.Event(), size=2_000_000)

    class handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            name = self.path.split("/")[1]
            body = (f"{name}|".encode() * state.size)[: state.size]
            start = int((self.headers.get("Range") or "bytes=0-")[6:].split("-")[0])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{state.size - 1}/{state.size}")
            self.send_header("Content-Length", str(state.size - start))
            self.end_headers()
            try:
                if self.path == state.stall:
                    self.wfile.write(body[start : state.size // 2])
                    self.wfile.flush()
                    state.stalled.set()
                    state.release.wait(10)
                else:
                    self.wfile.write(body[start:])
            except OSError:
                pass

        def log_message(self, *args):
            pass

    state.release = threading.Event()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    state.release.set()
    server.shutdown()


# --- QR login ---


@pytest.fixture
def qr_server(monkeypatch):
    reply = {}

    class handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            if reply["code"] == 0:
                self.send_header("Set-Cookie", "SESSDATA=fake; Path=/")
            self.end_headers()
            data = {"refresh_token": "rt", "message": "", **reply}
            self.wfile.write(json.dumps({"code": 0, "data": data}).encode())

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(login, "qr_poll_api", f"http://127.0.0.1:{server.server_port}/")
    saved = []
    monkeypatch.setattr(
        login, "save_session_cookies", lambda cookies, **kw: saved.append((cookies, kw))
    )
    monkeypatch.setattr(
        login, "validate_session", lambda *a, **k: login.account_profile(logged_in=True)
    )
    yield reply, saved
    server.shutdown()


def test_confirmed_qr_code_logs_in(qr_server):
    reply, saved = qr_server
    reply["code"] = 0
    result = login.qr_poll("key")
    assert result.code == 0 and result.to_dict()["logged_in"]
    assert saved[0][0]["SESSDATA"] == "fake"
    assert saved[0][1]["refresh_token"] == "rt"


def test_unscanned_qr_code_keeps_waiting(qr_server):
    reply, saved = qr_server
    reply["code"] = login.qr_code_unscanned
    assert login.qr_poll("key").code == login.qr_code_unscanned
    assert saved == []


# --- which items are downloaded ---


@pytest.mark.parametrize("extra", [[], ["--filter-title", "part"]])
def test_only_the_ticked_parts_of_a_video(extra):
    api = fake_api([("BV1", 10)])
    url = "https://www.bilibili.com/video/BV1?p=4"
    files = extractor(api, "--pages", "2,9", *extra, url=url).resolve(url).files
    assert [f.meta["page"] for f in files] == [2, 9]


@pytest.mark.parametrize("argv", [["--pages", "a"], ["--pages", "0"]])
def test_bad_page_numbers_are_refused(argv):
    with pytest.raises((ValueError, SystemExit)):
        extractor(fake_api(["BV1"]), *argv)


def test_ticked_list_items_survive_a_shifted_list():
    before = fake_api(bv(*range(30)))
    after = fake_api(["BVnew", *bv(*range(30))])
    for api in (before, after):
        assert picked(api, "--expand-all", "--items", "BV7,BV25") == bv(7, 25)


def test_missing_items_are_reported():
    api = fake_api(bv(1, 2))
    result = extractor(api, "--items", "BV1,BVgone").resolve(space_url)
    assert [f.meta["bvid"] for f in result.files] == ["BV1"]
    assert "BVgone" in result.metadata.extra["notice"]
    with pytest.raises(RuntimeError):
        extractor(api, "--items", "BVgone").resolve(space_url)


def test_items_are_told_apart_by_what_the_probe_returns():
    api = fake_api([])
    api.history_list = [
        {"title": "a", "history": {"bvid": "BVh", "cid": 3, "page": 3}},
        {"title": "b", "history": {"bvid": "BVh", "cid": 1, "page": 1}},
    ]
    url = "https://www.bilibili.com/account/history"
    ext = extractor(api, url=url)
    keys = [p["item"] for p in ext.probe(url).parts]
    assert len(set(keys)) == 2
    files = extractor(api, "--items", keys[0], url=url).resolve(url).files
    assert [f.meta["cid"] for f in files] == [3]

    url = "https://www.bilibili.com/bangumi/play/ss5"
    api.playurl_bangumi = api.playurl_video
    assert [p["item"] for p in extractor(api, url=url).probe(url).parts] == ["ep71", "ep72"]
    assert picked(api, "--items", "ep72", url=url) == ["BVe2"]

    url = "https://www.bilibili.com/video/BV1"
    assert "item" not in extractor(api, url=url).probe(url).parts[0]


def test_an_item_listed_in_two_folders_is_downloaded_once():
    api = fake_api([])
    api.folders = {1: ["BVa", "BVb"], 2: ["BVa"]}
    url = "https://space.bilibili.com/1/favlist"
    assert picked(api, "--expand-all", "--items", "BVa", url=url) == ["BVa"]


def test_one_item_of_an_expanded_list_is_named_after_the_item():
    api = fake_api(bv(*range(30)))
    result = extractor(api, "--expand-all", "--items", "BV7").resolve(space_url)
    assert [f.name for f in result.files] == ["P08_tBV7.mp4"]


def test_items_come_from_the_probed_list_page():
    api = fake_api(bv(*range(1, 31)))
    assert picked(api, "--page", "2", "--part", "3") == ["BV13"]
    assert picked(api, "--part", "3") == ["BV3"]


@pytest.mark.parametrize(
    ("span", "expected"), [("2-5", bv(2, 3, 4, 5)), ("5-8", bv(5, 6, 7, 8)), ("1-2", bv(1, 2))]
)
def test_range_of_an_expanded_list(span, expected):
    api = fake_api(bv(*range(1, 31)))
    assert picked(api, "--expand-all", "--part", "all", "--part-range", span) == expected


def test_probe_says_when_a_filter_dropped_items():
    api = fake_api(bv(*range(1, 31)))
    plain = extractor(api, "--expand-all").probe(space_url)
    ranged = extractor(api, "--expand-all", "--part-range", "5-8").probe(space_url)
    assert not plain.pagination["filtered"] and ranged.pagination["filtered"]
    assert [p["page"] for p in ranged.parts] == [5, 6, 7, 8]


# --- options ---


def test_container_and_chapters_choice_are_kept():
    api = fake_api(bv(1))
    ext = extractor(api, "--container", "mkv", "--no-chapters")
    assert ext.options.container == "mkv" and ext.options.write_chapters is False
    assert ext.resolve(space_url).files[0].name.endswith(".mkv")
    default = extractor(api).options
    assert (default.container, default.write_chapters, default.page_num) == ("mp4", True, 1)


# --- identity in the history ---


def run(conn, api, out, job_id, *argv, url=space_url):
    ext = extractor(api, *argv, url=url)
    result = ext.resolve(url)
    skip, overrides, _, _ = prepare_download(
        conn, job_id=job_id, url=url, output_dir=out, result=result, config=udl_config()
    )
    ok, failed = ext.download(
        result, out, job_id=job_id, skip_indexes=skip, file_dest_overrides=overrides
    )
    finalize_download(
        conn, job_id=job_id, result=result, output_dir=out,
        ok=ok, failed=failed, skip_indexes=skip, file_dest_overrides=overrides,
    )  # fmt: skip
    return result, skip


def test_list_position_is_not_a_part_number(tmp_path, cdn, no_ffmpeg):
    conn = connect(tmp_path / "q.sqlite3")
    api = fake_api([("BV1", 1), ("BV2", 2)], cdn.url)
    run(conn, api, tmp_path / "a", "j1")

    # a new upload moves every item down one place
    api.videos.insert(0, ("BV0", 1))
    result, skip = run(conn, api, tmp_path / "a", "j2")
    assert [result.files[i].meta["bvid"] for i in sorted(skip)] == ["BV1", "BV2"]

    # only part 1 of BV2 was downloaded with the list
    url = "https://www.bilibili.com/video/BV2"
    result, skip = run(conn, api, tmp_path / "b", "j3", "--part", "all", url=url)
    assert skip == {0}
    assert (tmp_path / "b" / "tBV2" / "P02_part2.mp4").is_file()


def test_ids_of_entries_that_name_their_part():
    api = fake_api([])
    api.history_list = [
        {"title": "a", "history": {"bvid": "BVx", "cid": 1, "page": 1}},
        {"title": "b", "history": {"bvid": "BVh", "cid": 3, "page": 3}},
        {"title": "c", "history": {"bvid": "BVn", "page": 3}},
    ]
    url = "https://www.bilibili.com/account/history"
    metas = [f.metadata for f in extractor(api, url=url).resolve(url).files]
    # without a cid the first part is what gets downloaded
    assert [m.item_id for m in metas] == ["BVx/p1", "BVh/p3", "BVn/p1"]
    assert metas[1].canonical_url == "https://www.bilibili.com/video/BVh?p=3"

    url = "https://www.bilibili.com/bangumi/list"
    metas = [f.metadata for f in extractor(api, "--expand-all", url=url).resolve(url).files]
    assert [m.item_id for m in metas] == ["bangumi/ep71", "bangumi/ep72"]
    assert metas[1].canonical_url == "https://www.bilibili.com/bangumi/play/ep72"


# --- downloads ---


def test_resume_after_the_list_shifted_does_not_mix_videos(tmp_path, cdn, no_ffmpeg):
    api = fake_api(["BVaaa", "BVbbb"], cdn.url)
    ext = extractor(api, "--expand-all", "--no-chapters")
    cdn.stall = "/BVbbb/v"
    cancel = threading.Event()

    def pause():
        cdn.stalled.wait(10)
        while not any(p.stat().st_size for p in tmp_path.rglob("*.part")):
            time.sleep(0.01)
        cancel.set()
        cdn.release.set()

    threading.Thread(target=pause, daemon=True).start()
    with pytest.raises(InterruptedError):
        ext.download(ext.resolve(space_url), tmp_path, cancel=cancel, job_id="j")
    (part,) = tmp_path.rglob("*.part")
    assert 0 < part.stat().st_size < cdn.size

    cdn.stall = None
    api.videos.insert(0, ("BVnew", 1))
    ext = extractor(api, "--expand-all", "--no-chapters")
    assert ext.download(ext.resolve(space_url), tmp_path, job_id="j") == (3, 0)
    for path in tmp_path.rglob("P*.mp4"):
        name = path.stem.split("_t")[1]
        assert set(path.read_text().split("|")[:-1]) == {name}, path


def test_multi_part_video_in_a_list_is_announced(tmp_path, cdn, no_ffmpeg, capsys):
    conn = connect(tmp_path / "q.sqlite3")
    api = fake_api([("BVone", 1), ("BVmany", 30)], cdn.url)
    run(conn, api, tmp_path / "out", "j1")
    assert "tBVmany" in capsys.readouterr().err
    (job,) = list_history(conn)
    notices = [f["metadata"].get("extra", {}).get("notice") for f in job.files]
    assert notices[0] is None and "還有 29 個分 P 沒下載" in notices[1]

    ext = extractor(api)
    lines = []
    stream = SimpleNamespace(write=lines.append, flush=lambda: None)
    result = ext.resolve(space_url)
    ext.download(result, tmp_path / "b", emit=emitter(stream), job_id="j2")
    (warning,) = [e for e in map(json.loads, lines) if e["ev"] == "warning"]
    assert "tBVmany" in warning["message"] and warning["file"] == "j2:1"


def test_watch_later_entry_with_more_parts_is_announced(tmp_path, cdn, no_ffmpeg, capsys):
    api = fake_api([], cdn.url)
    api.watchlater_list = [{"bvid": "BVw", "title": "tw", "cid": 5, "videos": 4}]
    url = "https://www.bilibili.com/watchlater"
    ext = extractor(api, url=url)
    ext.download(ext.resolve(url), tmp_path, job_id="j")
    assert "tw" in capsys.readouterr().err


@pytest.mark.parametrize("fmt", ["ass", "xml", "json"])
def test_every_subtitle_and_danmaku_file_is_kept(tmp_path, cdn, no_ffmpeg, fmt):
    api = fake_api(["BVs"], cdn.url)
    ext = extractor(api, "--subtitle", "srt", "--danmaku", fmt)
    ext.download(ext.resolve(space_url), tmp_path, job_id="j")
    names = {p.name for p in tmp_path.iterdir()}
    stem = "P01_tBVs"
    assert names == {
        f"{stem}.mp4", f"{stem}.danmaku.{fmt}",
        f"{stem}.zh-CN.srt", f"{stem}.en-US.srt", f"{stem}.ja.srt",
    }  # fmt: skip
    assert "en-US" in (tmp_path / f"{stem}.en-US.srt").read_text("utf-8")


@pytest.mark.parametrize("fmt", [None, "ass", "xml"])
def test_danmaku_goes_into_the_one_merge(tmp_path, cdn, no_ffmpeg, fmt):
    api = fake_api(["BVs"], cdn.url)
    ext = extractor(api, "--embed-danmaku", *(["--danmaku", fmt] if fmt else []))
    ext.download(ext.resolve(space_url), tmp_path, job_id="j")
    ((track,),) = no_ffmpeg
    assert track[0].endswith(".ass") and "hello" in track[1]
    assert (tmp_path / f"P01_tBVs.danmaku.{fmt or 'ass'}").is_file()


def test_failed_embedding_keeps_the_video_and_says_so(
    tmp_path, cdn, no_ffmpeg, monkeypatch, capsys
):
    copy = bili.merge_dash

    def merge(*args, subtitle_paths=None, **kwargs):
        if subtitle_paths:
            raise bili.merge_error("no subtitle support")
        return copy(*args, **kwargs)

    monkeypatch.setattr(bili, "merge_dash", merge)
    ext = extractor(fake_api(["BVs"], cdn.url), "--embed-danmaku")
    assert ext.download(ext.resolve(space_url), tmp_path, job_id="j") == (1, 0)
    assert (tmp_path / "P01_tBVs.mp4").stat().st_size == cdn.size
    assert "no subtitle support" in capsys.readouterr().err


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
@pytest.mark.parametrize("container", ["mp4", "mkv"])
def test_real_merge_keeps_audio_next_to_the_danmaku(tmp_path, monkeypatch, container):
    def lavfi(name, source, codec):
        subprocess.run(
            ["ffmpeg", "-f", "lavfi", "-i", source, "-t", "1", *codec, "-f", "mp4",
             str(tmp_path / name)], check=True, capture_output=True,
        )  # fmt: skip

    lavfi("v", "testsrc=size=64x64:rate=5", ["-c:v", "mpeg4"])
    lavfi("a", "sine", ["-c:a", "aac"])

    def fetch(self, urls, dest, **_):
        shutil.copy(tmp_path / urls[0].rsplit("/", 1)[1], dest)

    monkeypatch.setattr(bili.bilibili_extractor, "_download_with_fallbacks", fetch)
    ext = extractor(fake_api(["BVs"]), "--embed-danmaku", "--container", container)
    out = tmp_path / "out"
    assert ext.download(ext.resolve(space_url), out, job_id="j") == (1, 0)
    info = subprocess.run(
        ["ffmpeg", "-i", str(out / f"P01_tBVs.{container}")],
        capture_output=True, encoding="utf-8", errors="replace",
    ).stderr  # fmt: skip
    assert [kind for kind in ("Video:", "Audio:", "Subtitle:") if kind in info] == [
        "Video:", "Audio:", "Subtitle:",
    ]  # fmt: skip
