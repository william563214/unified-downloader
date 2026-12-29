"""files of gallery-dl and yt-dlp end up where the rest of the job looks for them."""

from __future__ import annotations

import json
import sys

import pytest

from udl import cli
from udl.extractors.external import gallerydl, ytdlp
from udl.store.db import connect

# prints and writes what the real tools do for the given pages
fake_gallerydl = """
import json, os, sys
pages = json.load(open(os.path.join(os.path.dirname(__file__), "pages.json")))
if "-j" in sys.argv:
    out = []
    for p in pages:
        meta = {"category": "pix", "id": p["id"], "num": p["num"], "title": "work",
                "filename": p["name"], "extension": "jpg"}
        out += [[2, {k: meta[k] for k in ("category", "id", "title")}], [3, p["url"], meta]]
    print(json.dumps(out)); sys.exit()
folder = sys.argv[sys.argv.index("-D") + 1]
for p in pages:
    path = os.path.join(folder, p["name"] + ".jpg")
    if os.path.exists(path):
        print("# " + path); continue
    line = "\\t".join(["pix", str(p["id"]), path, p["name"] + ".jpg", "None", str(p["num"])])
    print(line)
    with open(path, "w") as f: f.write(p["url"])
    print(path)
    print(path)
"""

fake_ytdlp = """
import json, os, sys
videos = json.load(open(os.path.join(os.path.dirname(__file__), "pages.json")))
infos = [{"id": v["id"], "title": v["title"], "ext": "mp4", "extractor": "site"} for v in videos]
if "-J" in sys.argv:
    print(json.dumps({"_type": "playlist", "entries": infos})); sys.exit()
template = sys.argv[sys.argv.index("-o") + 1]
for info in infos:
    path = template
    for old, key in (("%(extractor)s", "extractor"), ("%(title).200B", "title"),
                     ("%(id)s", "id"), ("%(ext)s", "ext")):
        path = path.replace(old, info[key])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if "--progress" in sys.argv:
        print(json.dumps({"udl": "progress", "downloaded": 5, "total": 10, "speed": 1.0,
                          "eta": 0, "id": info["id"]}))
    with open(path, "w") as f: f.write(info["id"])
    print(json.dumps({"udl": "done", "path": path, "title": info["title"], "id": info["id"],
                      "ext": "mp4"}))
"""


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    tools = tmp_path / "tools"
    tools.mkdir()

    def go(tool, pages, *args, job="j", cfg=None):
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
            ["--db", str(tmp_path / "t.sqlite3"), "get", "http://x.invalid/1", "-o", str(out),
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


def test_ids_that_start_alike_are_not_mixed_up(run):
    pages = [page(0, post=12, name="12"), page(0, post=123, name="123")]
    _, _, files = run("gallerydl", pages, "--name-template", "{id}/{filename}")
    assert sorted(files.values()) == ["u12-0", "u123-0"]
    assert all(("123" in name) == (text == "u123-0") for name, text in files.items())


def test_grown_gallery_only_reports_the_new_page(run, tmp_path):
    run("gallerydl", [page(0), page(1)], cfg=to_pics)
    _, events, files = run("gallerydl", [page(n) for n in range(3)], job="k", cfg=to_pics)
    assert files["Pics/12345_p2.jpg"] == "u12345-2"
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
