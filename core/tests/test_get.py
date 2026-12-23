"""`udl get` from start to finish against a local server."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import threading
import zipfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from udl import cli


class quiet_handler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    (root / "clip.mp4").write_bytes(os.urandom(50_000))
    with zipfile.ZipFile(root / "pack.zip", "w") as zf:
        zf.writestr("初音.txt", "hello")
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(quiet_handler, directory=str(root))
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield root, f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def get(tmp_path, capsys):
    config = tmp_path / "cfg.json"
    by_type = {"extension_rules": [{"extension": "mp4", "target_folder": "Video"}]}

    def run(url, *args, rules=by_type):
        config.write_text(json.dumps(rules))
        out = tmp_path / "out"
        argv = ["--db", str(tmp_path / "t.sqlite3"), "get", url, "-o", str(out), "--json"]
        code = cli.main([*argv, "--config", str(config), "--no-gallerydl", "--no-ytdlp", *args])
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
        return code, events, files

    return run


def test_file_is_saved_and_classified(site, get, tmp_path):
    root, base = site
    code, _events, files = get(f"{base}/clip.mp4")
    assert (code, files) == (0, ["Video/clip.mp4"])
    assert (tmp_path / "out/Video/clip.mp4").read_bytes() == (root / "clip.mp4").read_bytes()


def test_zip_is_verified_and_extracted(site, get):
    root, base = site
    digest = hashlib.sha256((root / "pack.zip").read_bytes()).hexdigest()
    code, events, files = get(f"{base}/pack.zip", "--sha256", digest, "--auto-extract")
    assert (code, files) == (0, ["pack.zip", "pack/初音.txt"])
    assert "extracted" in {e["ev"] for e in events}


def test_checksum_mismatch_fails_and_is_not_extracted(site, get):
    _root, base = site
    code, _events, files = get(f"{base}/pack.zip", "--sha256", "a" * 64, "--auto-extract")
    assert code != 0
    assert files == ["pack.zip"]


def test_second_download_is_skipped(site, get):
    _root, base = site
    assert get(f"{base}/clip.mp4")[0] == 0
    code, _events, files = get(f"{base}/clip.mp4", "--on-duplicate", "skip")
    assert (code, files) == (0, ["Video/clip.mp4"])


def test_new_copy_is_numbered_once(site, get):
    _root, base = site
    get(f"{base}/clip.mp4")
    code, _events, files = get(f"{base}/clip.mp4", "--on-duplicate", "rename")
    assert (code, files) == (0, ["Video/clip (1).mp4", "Video/clip.mp4"])


def test_rule_template_is_applied_once(site, get):
    _root, base = site
    rule = {
        "match": {"extensions": ["mp4"]},
        "action": {"type": "folder_and_template", "folder": "V", "template": "new-{name}.{ext}"},
    }
    for expected in (["V/new-clip.mp4"], ["V/new-clip (1).mp4", "V/new-clip.mp4"]):
        code, _events, files = get(
            f"{base}/clip.mp4", "--on-duplicate", "rename", rules={"rules": [rule]}
        )
        assert (code, files) == (0, expected)


def test_move_template_runs_after_the_download(site, get):
    _root, base = site
    code, _events, files = get(f"{base}/clip.mp4", rules={"move_template": "Moved/{name}.{ext}"})
    assert (code, files) == (0, ["Moved/clip.mp4"])


def test_db_option_leaves_the_default_store_alone(site, get, private_store):
    _root, base = site
    assert get(f"{base}/clip.mp4")[0] == 0
    assert not private_store.exists()
