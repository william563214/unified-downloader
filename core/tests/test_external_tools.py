"""files of gallery-dl and yt-dlp end up where the rest of the job looks for them."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from udl import cli
from udl.extractors.base import extract_result, extracted_file
from udl.extractors.external import gallerydl, ytdlp
from udl.extractors.external.base import place_file
from udl.repair import cleanup_partial_files, scan_repair
from udl.store.db import connect
from udl.store.history import delete_history

# prints and writes what the real tools do for the given pages
fake_gallerydl = """
import json, os, re, sys
for line in json.loads(os.environ.get("FAKE_LOG", "[]")): print(line, file=sys.stderr)
pages = json.load(open(os.path.join(os.path.dirname(__file__), "pages.json")))
if "-j" in sys.argv:
    out = []
    for p in pages:
        meta = {"category": "pix", "id": p["id"], "num": p["num"], "title": "work",
                "filename": p["name"], "extension": "jpg", "gallery_id": p.get("gallery")}
        out += [[2, {k: meta[k] for k in ("category", "id", "title")}], [3, p["url"], meta]]
    print(json.dumps(out)); sys.exit()
folder = sys.argv[sys.argv.index("-D") + 1]
for p in pages:
    name = re.sub("[\\x00-\\x1f/]", "", p.get("file") or p["name"])[:50]
    path = os.path.join(folder, name + ".jpg")
    if os.path.exists(path):
        print("# " + path); continue
    old = os.environ.get("FAKE_OLD")  # before 1.32
    values = {"_path": None if old else path, "filename": p["name"], "extension": "jpg",
              "id": p["id"], "num": p["num"]}
    def fill(event):
        text = next(a for a in sys.argv if a.startswith(event + ":"))[len(event) + 1:]
        print(re.sub(r"{(\\w+)(!j)?}", lambda m: json.dumps(values.get(m[1])) if m[2]
                     else str(values.get(m[1])), text))
    fill("file")
    with open(path, "w") as f: f.write(p["url"])
    print(path)
    fill("after")
"""

fake_ytdlp = """
import json, os, sys
videos = json.load(open(os.path.join(os.path.dirname(__file__), "pages.json")))
infos = [{"id": v["id"], "title": v["title"], "ext": "mp4", "extractor": v.get("from", "site")}
         for v in videos]
if "-J" in sys.argv:
    print(json.dumps({"_type": "playlist", "entries": infos})); sys.exit()
template = sys.argv[sys.argv.index("-o") + 1]
if os.environ.get("FAKE_EMPTY"):
    infos = []
for info in infos:
    path = template
    for old, key in (("%(extractor)s", "extractor"), ("%(title).200B", "title"),
                     ("%(id)s", "id"), ("%(ext)s", "ext")):
        path = path.replace(old, info[key])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.environ.get("FAKE_OTHER_JOB") == info["id"]:
        with open(path, "w") as f: f.write("other job")
    new = not os.path.exists(path)
    if "--progress" in sys.argv:
        print(json.dumps({"udl": "progress", "downloaded": 5, "total": 10, "speed": 1.0,
                          "eta": 0, "id": info["id"]}))
    if new:
        with open(path, "w") as f: f.write(info["id"])
    # the real tool prints absolute paths
    print(json.dumps({"udl": "done", "path": os.path.abspath(path), "title": info["title"],
                      "id": info["id"], "ext": "mp4", "new": new}))
for line in json.loads(os.environ.get("FAKE_LOG", "[]")): print(line, file=sys.stderr)
if os.environ.get("FAKE_NOISE"):
    print("x" * 300_000)
if os.environ.get("FAKE_FAIL"):
    sys.exit(os.environ["FAKE_FAIL"])
"""


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    tools = tmp_path / "tools"
    tools.mkdir()

    def go(tool, pages, *args, job="j", cfg=None, url="http://x.invalid/1"):
        script = tools / f"{tool}.py"
        script.write_text(fake_gallerydl if tool == "gallerydl" else fake_ytdlp)
        (tools / "pages.json").write_text(json.dumps(pages))
        if tool == "gallerydl":
            found = gallerydl.gallerydl_tool(
                kind="python", path=script, prefix=(sys.executable, str(script))
            )
            monkeypatch.setattr(gallerydl, "find_gallerydl_tool", lambda *_: found)
            ext = gallerydl.gallerydl_extractor()
        else:
            found = ytdlp.ytdlp_tool(
                kind="binary", path=script, prefix=(sys.executable, str(script))
            )
            monkeypatch.setattr(ytdlp, "find_ytdlp_tool", lambda *_: found)
            ext = ytdlp.ytdlp_extractor()
        monkeypatch.setattr(cli, "get_extractor", lambda _url: ext)
        info = type("info", (), {"supported": True, "site": tool})
        monkeypatch.setattr(cli, "resolve", lambda _url: info)
        config = tmp_path / "cfg.json"
        config.write_text(json.dumps(cfg or {}))
        out = tmp_path / "out"
        code = cli.main(
            ["--db", str(tmp_path / "t.sqlite3"), "get", url, "-o", str(out),
             "--config", str(config), "--json", "--job-id", job, *args]
        )  # fmt: skip
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        files = {
            p.relative_to(out).as_posix(): p.read_text() for p in out.rglob("*") if p.is_file()
        }
        return code, events, files

    return go


def page(num, *, post=12345, name=None):
    return {"id": post, "num": num, "name": name or f"{post}_p{num}", "url": f"u{post}-{num}"}


to_pics = {"extension_rules": [{"extension": "jpg", "target_folder": "Pics"}]}


def test_all_pages_of_a_post_survive_a_rule_folder(run):
    code, events, files = run("gallerydl", [page(n) for n in range(4)], cfg=to_pics)
    assert code == 0
    assert files == {f"Pics/12345_p{n}.jpg": f"u12345-{n}" for n in range(4)}
    assert (events[-1]["ok"], events[-1]["failed"]) == (4, 0)


def test_all_pages_survive_a_template_that_gives_them_one_name(run):
    _, events, files = run(
        "gallerydl", [page(n) for n in range(3)], "--name-template", "{title}.{ext}"
    )
    assert files == {"work.jpg": "u12345-0", "work (1).jpg": "u12345-1", "work (2).jpg": "u12345-2"}
    ids = [e["file"] for e in events if e["ev"] == "done" and "file" in e]
    assert ids == ["j:0", "j:1", "j:2"]


@pytest.mark.parametrize("known", ["gallery id", "link only"])
def test_the_next_gallery_may_have_the_same_page_names(run, known):
    """sites without an id per page call them 1, 2, 3 in every gallery."""

    def book(number, count):
        gallery = number if known == "gallery id" else None
        return [
            {**page(n, name=str(n)), "id": None, "gallery": gallery, "file": f"{number}_{n}",
             "url": f"{number}-{n}"}
            for n in range(1, count + 1)
        ]  # fmt: skip

    def add(number, count, job):
        url = f"http://x.invalid/g/{number}/"
        return run("gallerydl", book(number, count), job=job, url=url)

    want = {}
    for number, count in ((101, 3), (202, 5), (303, 3)):
        code, events, files = add(number, count, f"j{number}")
        want |= {f"{number}_{n}.jpg": f"{number}-{n}" for n in range(1, count + 1)}
        assert (code, events[-1]["ok"], events[-1]["failed"]) == (0, count, 0)
        assert files == want
    _, events, files = add(202, 5, "again")
    assert files == want and events[-1].get("already_downloaded")


@pytest.mark.parametrize("tool", ["generic", "HTML5MediaEmbed", "html5"])
def test_two_pages_may_number_their_videos_alike(run, tool):
    def add(name, job, count=2):
        videos = [
            {"id": f"index-{n}", "title": f"{name} {n}", "from": tool} for n in range(1, count + 1)
        ]
        return run("ytdlp", videos, job=job, url=f"http://{name}.invalid/index.html")

    add("a", "j")
    _, events, files = add("b", "k", 3)
    assert len(files) == 5 and events[-1]["ok"] == 3
    _, events, files = add("b", "l", 3)
    assert len(files) == 5 and events[-1].get("already_downloaded")


def test_a_single_video_keeps_the_id_older_versions_stored(run, tmp_path):
    run("ytdlp", [{"id": "index", "title": "V", "from": "generic"}])
    row = connect(tmp_path / "t.sqlite3").execute("select item_id from history_files").fetchone()
    assert row[0] == "generic:index"


def test_ids_that_start_alike_are_not_mixed_up(run):
    pages = [page(0, post=12, name="12"), page(0, post=123, name="123")]
    _, _, files = run("gallerydl", pages, "--name-template", "{id}/{filename}")
    assert sorted(files.values()) == ["u12-0", "u123-0"]
    assert all(("123" in name) == (text == "u123-0") for name, text in files.items())


def odd_names(target):
    """a page whose name looks like the lines the app reads, in every format it had."""
    fields = [str(target), "12345_p1", "jpg", 12345, 1, None]
    lines = [
        "\t".join(["x", "12345", str(target), "12345_p1.jpg", "None", "1"]),
        json.dumps(["file", *fields]),
        json.dumps(["after", *fields]),
        str(target),
    ]
    return [page(0, name="b\n" + "\n".join(lines) + "\n"), page(1)]


@pytest.mark.parametrize("extra", [[], ["--name-template", "T/{title}.{ext}"], "rule", "move"])
@pytest.mark.parametrize("where", ["private", "out"])
def test_names_never_point_the_app_at_other_files(run, tmp_path, monkeypatch, extra, where):
    target = tmp_path / where / "diary.txt"
    target.parent.mkdir()
    target.write_text("mine")
    pages = odd_names(target)
    # tools quote names in their log too
    monkeypatch.setenv("FAKE_LOG", json.dumps(pages[0]["name"].split("\n")))
    cfg = to_pics if extra == "rule" else None
    args = ["--move-template", "S/{title}.{ext}"] if extra == "move" else extra
    code, events, files = run("gallerydl", pages, *(args if extra != "rule" else []), cfg=cfg)
    assert code == 0, events
    assert target.read_text() == "mine"
    assert sorted(t for t in files.values() if t != "mine") == ["u12345-0", "u12345-1"]
    conn = connect(tmp_path / "t.sqlite3")
    paths = [r[0] for r in conn.execute("select path from history_files")]
    assert len(paths) == 2 and str(target) not in paths
    assert str(target) not in {e.get("path") for e in events}
    delete_history(conn, ["j"], delete_files=True)
    assert target.read_text() == "mine"


def test_only_files_inside_the_output_folder_are_moved(tmp_path):
    out, other = tmp_path / "out", tmp_path / "other.txt"
    out.mkdir()
    other.write_text("mine")
    result = extract_result(site="x", title="t", files=[extracted_file(url="u", name="a.txt")])
    for path in (other, out / ".." / "other.txt"):
        overrides = {0: out / "a.txt"}
        assert place_file(path, 0, result, out, overrides, None) == path
        assert overrides == {0: out / "a.txt"}
        assert place_file(path, 0, result, out, overrides, {0}) == path
    assert other.read_text() == "mine"


def test_a_log_line_is_not_a_file(run, tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()
    monkeypatch.chdir(tmp_path / "out")
    monkeypatch.setenv("FAKE_LOG", json.dumps(["[pix][info] Refreshing access token"]))
    args = ["-o", ".", "--name-template", "T/{title}.{ext}"]
    code, events, files = run("gallerydl", [page(0)], *args)
    assert (code, files) == (0, {"T/work.jpg": "u12345-0"})
    assert events[-1]["ok"] == 1
    rows = connect(tmp_path / "t.sqlite3").execute("select status from history_files")
    assert [r[0] for r in rows] == ["done"]


def test_grown_playlist_leaves_no_second_copy(run):
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(3)]
    args = ["--name-template", "P/{title}.{ext}"]
    run("ytdlp", videos[:2], *args)
    _, events, files = run("ytdlp", videos, *args, job="k")
    assert files == {f"P/Clip {n}.mp4": f"v{n}" for n in range(3)}
    paths = {e["file"]: e["path"] for e in events if e["ev"] == "done" and e.get("skipped")}
    assert [p.rpartition("/")[2] for p in paths.values()] == ["Clip 0.mp4", "Clip 1.mp4"]


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_items_whose_old_files_were_moved_away_are_sorted_again(run, tmp_path, tool):
    def items(count):
        if tool == "gallerydl":
            return [page(n) for n in range(count)]
        return [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(count)]

    args = ["--name-template", "P/{filename}"]
    _, _, before = run(tool, items(2), *args)
    for name in before:
        (tmp_path / "out" / name).unlink()
    code, events, files = run(tool, items(3), *args, job="k")
    assert code == 0 and before.items() <= files.items() and len(files) == 3
    assert events[-1]["ok"] == 3
    assert all(name.startswith("P/") for name in files)
    rows = connect(tmp_path / "t.sqlite3").execute(
        "select status, path from history_files where job_id = 'k' order by file_id"
    )
    assert [tuple(r) for r in rows] == [
        ("done", str(tmp_path / "out" / name)) for name in sorted(files)
    ]


@pytest.mark.parametrize("version", ["old", "new"])
@pytest.mark.parametrize("extra", [[], ["--name-template", "T/{title}.{ext}"], "rule"])
def test_every_gallerydl_version_is_understood(run, tmp_path, monkeypatch, version, extra):
    if version == "old":
        monkeypatch.setenv("FAKE_OLD", "1")
    args, cfg = ([], to_pics) if extra == "rule" else (extra, None)
    run("gallerydl", [page(0), page(1)], *args, cfg=cfg)
    _, _, files = run("gallerydl", [page(n) for n in range(3)], *args, cfg=cfg, job="k")
    assert sorted(files.values()) == ["u12345-0", "u12345-1", "u12345-2"]
    folder = "Pics/" if extra == "rule" else "T/" if extra else ""
    assert all(name.startswith(folder) for name in files)
    rows = connect(tmp_path / "t.sqlite3").execute(
        "select path from history_files where status = 'done'"
    )
    assert {r[0] for r in rows} == {str(tmp_path / "out" / name) for name in files}


def test_a_copy_that_is_in_use_does_not_stop_the_job(run, tmp_path, monkeypatch):
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(3)]
    args = ["--name-template", "P/{title}.{ext}"]
    run("ytdlp", videos[:2], *args)
    real = Path.unlink

    def unlink(path, **kwargs):
        if path.parent.name == "site":
            raise PermissionError(13, "in use")
        real(path, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setenv("FAKE_NOISE", "1")
    code, _, files = run("ytdlp", videos, *args, job="k")
    assert code == 0 and files["P/Clip 2.mp4"] == "v2"
    rows = connect(tmp_path / "t.sqlite3").execute(
        "select status from history_files where file_id = 'k:2'"
    )
    assert [r[0] for r in rows] == ["done"]


def test_one_bad_line_does_not_stop_the_reading(capsys):
    def handle(line):
        if line == "bad":
            raise OSError("disk")
        seen.append(line)

    for module in (gallerydl, ytdlp):
        seen, sink = [], []
        module._reader(io.StringIO("a\nbad\nb\n"), sink, handle)
        assert (seen, sink) == (["a", "b"], ["a", "bad", "b"])


@pytest.mark.parametrize("args", [[], ["--name-template", "T/{title}.{ext}"]])
def test_ytdlp_messages_never_name_files(run, tmp_path, monkeypatch, args):
    mine = tmp_path / "out" / "tax.pdf"
    mine.parent.mkdir()
    mine.write_text("mine")
    line = {"udl": "done", "path": str(mine), "title": "t", "id": "v1", "ext": "mp4", "new": True}
    monkeypatch.setenv("FAKE_LOG", json.dumps([json.dumps(line)]))
    monkeypatch.setenv("FAKE_FAIL", "ERROR: broken")
    monkeypatch.setenv("FAKE_EMPTY", "1")
    run("ytdlp", [{"id": "v1", "title": "Clip"}], *args)
    conn = connect(tmp_path / "t.sqlite3")
    assert str(mine) not in {r[0] for r in conn.execute("select path from history_files")}
    delete_history(conn, ["j"], delete_files=True)
    assert mine.read_text() == "mine"


def test_a_file_the_tool_found_is_copied_not_moved(run, tmp_path):
    video = [{"id": "v1", "title": "Clip"}]
    mine = tmp_path / "out/site/Clip [v1].mp4"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    _, _, files = run("ytdlp", video, "--name-template", "P/{title}.{ext}")
    assert files == {"site/Clip [v1].mp4": "mine", "P/Clip.mp4": "mine"}
    # default names: used where it is, but it does not belong to the job
    conn = connect(tmp_path / "t.sqlite3")
    delete_history(conn, ["j"], delete_files=True)
    run("ytdlp", video, "--write-nfo", "--move-template", "S/{title}.{ext}", job="k")
    delete_history(conn, ["k"], delete_files=True)
    assert mine.read_text() == "mine"


def test_the_job_waits_for_slow_copies_and_the_lines_after_them(run, tmp_path, monkeypatch):
    """three found files take longer than the time a silent tool gets."""
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(4)]
    for n in range(3):
        found = tmp_path / f"out/site/Clip {n} [v{n}].mp4"
        found.parent.mkdir(parents=True, exist_ok=True)
        found.write_text(f"mine {n}")

    def copy(source, target):
        data = Path(source).read_text()
        Path(target).write_text(data[:3])
        time.sleep(2)
        Path(target).write_text(data)

    monkeypatch.setattr(shutil, "copy2", copy)
    code, events, files = run("ytdlp", videos, "--name-template", "P/{title}.{ext}")
    assert (code, events[-1]["ok"]) == (0, 4)
    placed = {name: text for name, text in files.items() if name.startswith("P/")}
    assert placed == {**{f"P/Clip {n}.mp4": f"mine {n}" for n in range(3)}, "P/Clip 3.mp4": "v3"}
    rows = connect(tmp_path / "t.sqlite3").execute("select status, size from history_files")
    assert sorted(map(tuple, rows)) == [("done", 2), ("done", 6), ("done", 6), ("done", 6)]


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
def test_a_failed_copy_leaves_nothing_behind(run, tmp_path, monkeypatch, mode):
    out = tmp_path / "out"
    (out / "site").mkdir(parents=True)
    (out / "site/Clip [v1].mp4").write_text("mine")
    (out / "P").mkdir()
    (out / "P/Clip.mp4").write_text("good")

    def copy(source, target):
        Path(target).write_text("mi")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copy2", copy)
    args = ["--name-template", "P/{title}.{ext}", "--on-duplicate", mode]
    _, _, files = run("ytdlp", [{"id": "v1", "title": "Clip"}], *args)
    assert files == {"site/Clip [v1].mp4": "mine", "P/Clip.mp4": "good"}


bad_sum = ["--sha256", "0" * 64]


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
@pytest.mark.parametrize("step", ["checksum", "hook"])
def test_a_retry_runs_the_failed_step_again(run, tmp_path, mode, step):
    video = [{"id": "v1", "title": "Clip"}]
    ran = tmp_path / "ran.txt"
    command = f'"{sys.executable}" -c "open({str(ran)!r}, {{}}).write(\'1\'); {{}}"'
    bad = ["--post-cmd", command.format("'a'", "raise SystemExit(3)")]
    bad = bad_sum if step == "checksum" else bad
    args = ["--on-duplicate", mode]
    for _ in range(2):
        assert run("ytdlp", video, *args, *bad)[0] == 1
    good = ["--post-cmd", command.format("'a'", "pass"), "--write-nfo"]
    ran.unlink(missing_ok=True)
    code, _, files = run("ytdlp", video, *args, *good)
    assert code == 0 and ran.read_text() == "1"
    assert set(files) == {"site/Clip [v1].mp4", "site/Clip [v1].nfo"}
    conn = connect(tmp_path / "t.sqlite3")
    row = conn.execute("select status from history_files where file_id = 'j:0'").fetchone()
    assert row[0] == "done"
    delete_history(conn, ["j"], delete_files=True)
    assert not (tmp_path / "out/site/Clip [v1].mp4").exists()


def test_found_files_are_checked_but_not_touched(run, tmp_path):
    video = [{"id": "v1", "title": "Clip"}]
    mine = tmp_path / "out/site/Clip [v1].mp4"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    move = ["--move-template", "S/{title}.{ext}"]
    for _ in range(2):  # the failed attempt does not make it the job's own file
        assert run("ytdlp", video, *move, *bad_sum, "--on-duplicate", "overwrite")[0] == 1
    ran = tmp_path / "ran.txt"
    command = f'"{sys.executable}" -c "open({str(ran)!r}, \'w\')"'
    code, _, files = run("ytdlp", video, *move, "--post-cmd", command, "--write-nfo", job="k")
    assert code == 0 and ran.exists()
    assert set(files) == {"site/Clip [v1].mp4", "site/Clip [v1].nfo"}
    delete_history(connect(tmp_path / "t.sqlite3"), ["j", "k"], delete_files=True)
    assert mine.read_text() == "mine"


def test_a_file_in_a_linked_folder_is_never_the_jobs_own(run, tmp_path):
    """the folder of the site is a link to a place outside the download folder."""
    drive = tmp_path / "drive"
    drive.mkdir()
    mine = drive / "Clip [v1].mp4"
    mine.write_text("mine")
    (tmp_path / "out").mkdir()
    try:
        (tmp_path / "out/site").symlink_to(drive, target_is_directory=True)
    except OSError:
        pytest.skip("no right to make links")
    video = [{"id": "v1", "title": "Clip"}]
    for _ in range(2):
        run("ytdlp", video, "--move-template", "S/{title}.{ext}")
        assert mine.read_text() == "mine"
    conn = connect(tmp_path / "t.sqlite3")
    assert not conn.execute("select 1 from history_files where path is not null").fetchall()
    assert delete_history(conn, ["j"], delete_files=True)["removed_files"] == []
    assert mine.read_text() == "mine"


@pytest.mark.parametrize("how", ["pause", "another file fails"])
@pytest.mark.parametrize("mode", ["skip", "overwrite"])
def test_found_files_are_checked_after_an_early_end(run, tmp_path, monkeypatch, how, mode):
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(2)]
    mine = tmp_path / "out/site/Clip 0 [v0].mp4"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    ran = tmp_path / "ran.txt"
    command = f'"{sys.executable}" -c "open({str(ran)!r}, \'a\').write(\'1\')"'
    args = ["--post-cmd", command, "--write-nfo", "--on-duplicate", mode]
    with monkeypatch.context() as patch:
        if how == "pause":

            def verify(*_args, cancel, **_kwargs):
                cancel.set()
                return {}, 0

            patch.setattr(cli, "post_download_verify", verify)
        else:
            patch.setenv("FAKE_FAIL", "ERROR: private")
        assert run("ytdlp", videos, *args)[0] != 0
    assert not ran.exists()
    with connect(tmp_path / "t.sqlite3") as conn:  # what "resume" does
        conn.execute("update queue_jobs set status = 'queued'")
    code, _, files = run("ytdlp", videos, *args)
    assert code == 0 and ran.read_text() == "11"
    assert {"site/Clip 0 [v0].nfo", "site/Clip 1 [v1].nfo"} <= set(files)
    delete_history(connect(tmp_path / "t.sqlite3"), ["j"], delete_files=True)
    assert mine.read_text() == "mine"


def test_killed_copies_do_not_pile_up(run, tmp_path, monkeypatch):
    mine = tmp_path / "out/site/Clip [v1].mp4"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    args = ["ytdlp", [{"id": "v1", "title": "Clip"}], "--name-template", "P/{title}.{ext}"]
    with monkeypatch.context() as patch:

        def killed(source, target):
            Path(target).write_text("mi")
            raise OSError("killed")

        patch.setattr(shutil, "copy2", killed)
        patch.setattr(Path, "unlink", lambda *_args, **_kwargs: None)
        for _ in range(3):
            _, _, files = run(*args, "--on-duplicate", "rename")
    assert files == {"site/Clip [v1].mp4": "mine", "P/Clip.mp4.udl.part": "mi"}
    conn = connect(tmp_path / "t.sqlite3")
    issues = scan_repair(conn, output_dirs=[tmp_path / "out"]).issues
    (left,) = [issue.path for issue in issues if issue.kind == "partial"]
    assert cleanup_partial_files([left])["removed"] == [left]
    _, _, files = run(*args, "--on-duplicate", "rename")
    assert files == {"site/Clip [v1].mp4": "mine", "P/Clip.mp4": "mine"}


@pytest.mark.parametrize("mode", ["skip", "rename", "overwrite"])
def test_a_failed_copy_is_reported(run, tmp_path, monkeypatch, mode):
    mine = tmp_path / "out/site/Clip [v1].mp4"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(shutil, "copy2", full)
    args = ["--name-template", "P/{title}.{ext}", "--on-duplicate", mode]
    code, events, _ = run("ytdlp", [{"id": "v1", "title": "Clip"}], *args)
    (message,) = [e["message"] for e in events if "No space" in str(e.get("message"))]
    assert code == 0
    assert str(mine) in message and str(tmp_path / "out/P/Clip.mp4") in message


def test_a_deleted_job_gets_no_file_rows(run, tmp_path, monkeypatch):
    real = ytdlp.place_file

    def place(*args, **kwargs):
        with connect(tmp_path / "t.sqlite3") as conn:
            conn.execute("delete from history_jobs")
        return real(*args, **kwargs)

    monkeypatch.setattr(ytdlp, "place_file", place)
    with suppress(sqlite3.Error):  # the end of the job finds no entry
        run("ytdlp", [{"id": "v1", "title": "Clip"}])
    conn = connect(tmp_path / "t.sqlite3")
    assert conn.execute("select * from history_files").fetchall() == []


def test_an_nfo_does_not_stand_for_the_video(run, tmp_path):
    video = [{"id": "v1", "title": "Clip"}]
    args = ["ytdlp", video, "--write-nfo", "--name-template", "P/{title}.{ext}"]
    code, _, files = run(*args, "--exec-cmd", "exit 3")
    assert code == 1 and set(files) == {"P/Clip.mp4", "P/Clip.nfo"}
    (tmp_path / "out/P/Clip.mp4").unlink()
    with connect(tmp_path / "t.sqlite3") as conn:  # what older versions stored then
        conn.execute(
            "insert into history_jobs (id, site, item_id, status, created_at, updated_at)"
            " select 'old', site, item_id, 'done', created_at, updated_at from history_jobs"
        )
        conn.execute(
            "insert into history_files (job_id, file_id, site, item_id, name, path, status,"
            " updated_at) select 'old', 'old:0', site, item_id, name, path, 'skipped',"
            " updated_at from history_files where role = 'nfo'"
        )
    _, _, files = run(*args, job="k")
    assert "P/Clip.mp4" in files


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_a_job_killed_after_the_download_is_still_processed(run, tmp_path, monkeypatch, tool):
    pages = [page(0)] if tool == "gallerydl" else [{"id": "v1", "title": "Clip"}]
    with monkeypatch.context() as patch:

        def killed(*_args, **_kwargs):
            raise SystemExit("killed")

        patch.setattr(cli, "post_download_verify", killed)
        with pytest.raises(SystemExit):
            run(tool, pages, "--write-nfo")
    code, _, files = run(tool, pages, "--write-nfo")
    assert code == 0 and len(files) == 2 and any(name.endswith(".nfo") for name in files)
    conn = connect(tmp_path / "t.sqlite3")
    rows = conn.execute("select status from history_files where role is null").fetchall()
    assert [r[0] for r in rows] == ["done"]
    assert len(delete_history(conn, ["j"], delete_files=True)["removed_files"]) == 2


@pytest.mark.parametrize("spelling", ["same", "relative", "case"])
def test_an_older_download_of_a_playlist_item_is_kept(run, tmp_path, monkeypatch, spelling):
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(2)]
    args = ["--name-template", "P/{title}.{ext}"]
    run("ytdlp", videos[:1], *args, job="new")
    _, _, before = run("ytdlp", videos[:1], "--on-duplicate", "rename", job="old")
    assert len(before) == 2
    with connect(tmp_path / "t.sqlite3") as conn:
        conn.execute("update history_files set updated_at = '2000-01-01' where job_id = 'old'")
    if spelling == "case":
        videos[0]["title"] = "CLIP 0"
    if spelling == "relative":
        monkeypatch.chdir(tmp_path)
        args += ["-o", "out"]
    # history names the copy in P/, but the tool finds its own one again
    _, _, files = run("ytdlp", videos, *args, job="k")
    assert before.items() <= files.items()
    if spelling != "case":  # a second file where the disk tells the two apart
        assert len(files) == 3


def test_a_file_another_job_just_finished_is_kept(run, tmp_path, monkeypatch):
    """written after this job started, so no list from the start has it."""
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(2)]
    args = ["--name-template", "P/{title}.{ext}"]
    run("ytdlp", videos[:1], *args)
    monkeypatch.setenv("FAKE_OTHER_JOB", "v0")
    _, _, files = run("ytdlp", videos, *args, job="k")
    assert files["site/Clip 0 [v0].mp4"] == "other job"


def test_ytdlp_failure_shows_the_reason(run, monkeypatch):
    reason = "ERROR: [youtube] abc: Private video. " + "Sign in if you have access. " * 17
    monkeypatch.setenv("FAKE_FAIL", reason)
    videos = [{"id": f"v{n}", "title": f"Clip {n}"} for n in range(9)]
    code, events, _ = run("ytdlp", videos)
    (message,) = {e["message"] for e in events if e["ev"] == "error"}
    assert code == 1
    assert "Private video" in message and '"udl"' not in message


def test_grown_gallery_only_reports_the_new_page(run, tmp_path):
    run("gallerydl", [page(0), page(1)], cfg=to_pics)
    _, events, files = run("gallerydl", [page(n) for n in range(3)], job="k", cfg=to_pics)
    assert files == {f"Pics/12345_p{n}.jpg": f"u12345-{n}" for n in range(3)}
    skipped = {e["file"] for e in events if e["ev"] == "done" and e.get("skipped")}
    assert skipped == {"k:0", "k:1"}


@pytest.mark.parametrize("tool", ["gallerydl", "ytdlp"])
def test_post_processing_finds_files_with_default_names(run, tmp_path, tool):
    pages = [page(0)] if tool == "gallerydl" else [{"id": "v1", "title": "My: Clip"}]
    code, events, files = run(tool, pages, "--move-template", "Sorted/{title}.{ext}")
    assert code == 0
    (name,) = files
    assert name.startswith("Sorted/")
    rows = connect(tmp_path / "t.sqlite3").execute("select status, path from history_files")
    assert [tuple(r) for r in rows] == [("done", str(tmp_path / "out" / name))]
    # known now, so the tool does not run again
    _, events, _ = run(tool, pages, job="k")
    assert events[-1]["already_downloaded"] is True


def test_ytdlp_reports_progress_for_the_right_video(run):
    videos = [{"id": "v1", "title": "Same"}, {"id": "v2", "title": "Same"}]
    _, events, files = run("ytdlp", videos, "--name-template", "{title}.{ext}")
    assert files == {"Same.mp4": "v1", "Same (1).mp4": "v2"}
    progress = [e["file"] for e in events if e["ev"] == "progress"]
    assert progress[:1] == ["j:0"]
    assert {e["id"] for e in events if e["ev"] == "file"} == {"j:0", "j:1"}


def test_a_link_that_needs_a_login_is_matched_with_the_cookies(tmp_path, monkeypatch):
    script = tmp_path / "tool.py"
    script.write_text(
        "import sys\n"
        "if '--cookies' not in sys.argv: sys.exit('Private video. Sign in')\n"
        "assert open(sys.argv[sys.argv.index('--cookies') + 1]).read() == 'jar'\n"
        "print('site False')\n"
    )
    jar = tmp_path / "cookies.txt"
    jar.write_text("jar")
    tool = ytdlp.ytdlp_tool(kind="binary", path=script, prefix=(sys.executable, str(script)))
    monkeypatch.setattr(ytdlp, "find_ytdlp_tool", lambda *_: tool)
    monkeypatch.setattr(ytdlp, "is_enabled", lambda: True)
    monkeypatch.setattr(ytdlp, "_match_cache", {})
    monkeypatch.delenv(ytdlp.ytdlp_cookies_env, raising=False)
    monkeypatch.setattr(ytdlp, "_cookies_path", None)
    assert ytdlp.matches("http://x.invalid/private") is False
    ytdlp._match_cache.clear()
    monkeypatch.setattr(ytdlp, "_cookies_path", str(jar))
    assert ytdlp.matches("http://x.invalid/private") is True


def test_a_bad_cookies_file_does_not_hide_that_the_link_is_known(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    script = tmp_path / "tool.py"
    script.write_text(
        "import sys\n"
        f"open({str(calls)!r}, 'a').write('x')\n"
        "url = sys.argv[-1]\n"
        "if 'other' in url: sys.exit('ERROR: Unsupported URL: ' + url)\n"
        "if 'plain' in url: print('generic True'); sys.exit()\n"
        "if '--cookies' in sys.argv: sys.exit('ERROR: invalid Netscape format cookies file')\n"
        "print('site False')\n"
    )
    jar = tmp_path / "cookies.txt"
    jar.write_text("[]")
    tool = ytdlp.ytdlp_tool(kind="binary", path=script, prefix=(sys.executable, str(script)))
    monkeypatch.setattr(ytdlp, "find_ytdlp_tool", lambda *_: tool)
    monkeypatch.setattr(ytdlp, "is_enabled", lambda: True)
    monkeypatch.setattr(ytdlp, "_match_cache", {})
    monkeypatch.setattr(ytdlp, "_cookies_path", str(jar))
    assert ytdlp.matches("http://x.invalid/video") is True
    assert calls.read_text() == "xx"
    # the answer does not depend on the cookies
    assert ytdlp.matches("http://x.invalid/other") is False
    assert ytdlp.matches("http://x.invalid/plain") is False
    assert calls.read_text() == "xxxx"

    # the download says what is wrong
    monkeypatch.setattr(cli, "get_extractor", lambda _url: ytdlp.ytdlp_extractor())
    info = type("info", (), {"supported": True, "site": "ytdlp"})
    monkeypatch.setattr(cli, "resolve", lambda _url: info)
    config = tmp_path / "cfg.json"
    config.write_text("{}")
    said = io.StringIO()
    monkeypatch.setattr(sys, "stdout", said)
    monkeypatch.setattr(sys, "stderr", said)
    code = cli.main(
        ["--db", str(tmp_path / "t.sqlite3"), "get", "http://x.invalid/video", "-o",
         str(tmp_path / "out"), "--config", str(config), "--json", "--ytdlp-cookies", str(jar)]
    )  # fmt: skip
    assert code != 0 and "invalid Netscape format" in said.getvalue()


def test_a_tool_that_does_not_answer_is_not_asked_twice(tmp_path, monkeypatch):
    calls = []

    def hang(*args, **_kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired("yt-dlp", 45)

    jar = tmp_path / "cookies.txt"
    jar.write_text("jar")
    tool = ytdlp.ytdlp_tool(kind="binary", path=jar, prefix=("yt-dlp",))
    monkeypatch.setattr(ytdlp, "find_ytdlp_tool", lambda *_: tool)
    monkeypatch.setattr(ytdlp, "is_enabled", lambda: True)
    monkeypatch.setattr(ytdlp, "_match_cache", {})
    monkeypatch.setattr(ytdlp, "_cookies_path", str(jar))
    monkeypatch.setattr(ytdlp.subprocess, "run", hang)
    assert ytdlp.matches("http://x.invalid/video") is False and len(calls) == 1
