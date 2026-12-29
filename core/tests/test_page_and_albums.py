"""page scans list real files only; albums name the items they had to skip."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from udl.extractors import bunkr
from udl.extractors.external import gallerydl, ytdlp
from udl.page import page_filter, scan_page

links = (
    '<a href="a.mp4">a</a><a href="b.zip">b</a><a href="login">login</a>'
    '<a href="about.html">about</a><a href="mega://node/AbCdEfGh">mine</a>'
    '<a href="https://mega.nz/file/AAAA#BBBB">mega</a>'
)


@pytest.fixture
def site():
    class handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self.server.requests.append((self.command, self.path))
            if self.path == "/files":
                self.send_response(301)
                self.send_header("Location", "/files/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = self.server.links.encode() if self.path == "/files/" else b"x" * 50
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.requests, srv.links = [], links
    srv.base = f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture(autouse=True)
def no_external_tools(monkeypatch):
    for tool in (gallerydl, ytdlp):
        monkeypatch.setattr(tool, "matches", lambda _url: pytest.fail("started a tool"))


def scan(site, **filters):
    result = scan_page(f"{site.base}/files", filters=page_filter(**filters))
    assert result.message is None
    return {c.url.removeprefix(site.base): (c.kind, c.site) for c in result.candidates}


# the part after "#" is the decryption key
mega = {"https://mega.nz/file/AAAA#BBBB": ("site", "mega")}


def test_page_scan_lists_files_and_site_links_only(site):
    assert scan(site) == {
        "/files/a.mp4": ("video", None),
        "/files/b.zip": ("archive", None),
        **mega,
    }
    assert ("HEAD", "/files/a.mp4") in site.requests


def test_page_filters_apply_to_files(site):
    assert set(scan(site, types={"video"})) == {"/files/a.mp4"}
    assert set(scan(site, extensions={"zip"})) == {"/files/b.zip", *mega}
    assert set(scan(site, size_min=100)) == set(mega)
    assert set(scan(site, same_domain=True)) == {"/files/a.mp4", "/files/b.zip"}


def test_page_scan_lists_other_file_types(site):
    names = [
        "setup.exe", "app.dmg", "app.apk", "pkg.deb", "disc.iso", "x.torrent",
        "live.m3u8", "clip.m2ts", "photo.jpg", "a.7z", "song.opus",
    ]  # fmt: skip
    site.links = "".join(f'<a href="{n}">x</a>' for n in [*names, "app.js", "x.css"])
    assert set(scan(site)) == {f"/files/{n}" for n in names}


def test_page_scan_lists_what_was_asked_for(site):
    site.links = '<a href="data.xyz">x</a><a href="get?id=1" download>y</a><a href="z.q">z</a>'
    assert set(scan(site)) == {"/files/get?id=1"}
    assert set(scan(site, extensions={"xyz"})) == {"/files/data.xyz"}


def test_old_mega_links_keep_their_key(site):
    site.links = '<a href="https://mega.nz/#!AAAA!BBBB">x</a><a href="a.mp4#t=10">y</a>'
    assert set(scan(site)) == {"https://mega.nz/#!AAAA!BBBB", "/files/a.mp4"}


item = 'class="after:absolute after:z-10 after:inset-0"'
title = 'class="text-subs font-semibold text-base sm:text-lg truncate"'


def test_bunkr_album_names_the_items_it_skipped(monkeypatch):
    monkeypatch.setattr(bunkr, "base_delay", 0)
    pages = {
        "/a/album": "".join(f'<a {item} href="/f/{n}"></a>' for n in "1234"),
        **{f"/f/{n}": f"<h1 {title}>{n}.mp4</h1>" for n in "134"},
    }

    def request(_self, method, url, **kwargs):
        reply = bunkr.requests.Response()
        path = "/" + url.partition("//")[2].partition("/")[2]
        reply.status_code, reply.url = 200, url
        if path == "/f/2":
            reply.status_code = 429
        elif path in pages:
            n = path[-1]
            script = f'<script>var jsCDN = "https://cdn.test/{n}";</script>'
            reply._content = (pages[path] + script).encode()
        elif kwargs["params"]["path"] == "/3":
            reply.status_code = 403
        elif kwargs["params"]["path"] == "/4":
            reply._content = b'{"ex": 0}'
        else:
            reply._content = b'{"token": "t", "ex": 1}'
        return reply

    monkeypatch.setattr(bunkr.Session, "request", request)
    result = bunkr.bunkr_extractor().resolve("https://bunkr.cr/a/album")
    # "4" keeps its unsigned address, as before
    assert [f.name for f in result.files] == ["1.mp4", "4.mp4"]
    assert result.metadata.extra == {
        "items": 4,
        "skipped": [
            {"id": "2", "title": "2", "reason": "HTTP 429"},
            {"id": "3", "title": "3.mp4", "reason": "HTTP 403"},
        ],
    }
