"""site behaviour that only shows up against the real servers."""

from __future__ import annotations

import http.server
import json
import threading
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from udl.download.aria2 import _header_list
from udl.download.http import download_file, download_item, download_options
from udl.extractors.bilibili.cdn import stream_headers
from udl.extractors.bunkr import extract_page_vars
from udl.extractors.mega.api import mega_client
from udl.extractors.mega.crypto import (
    a32_to_base64,
    base64_url_encode,
    derive_file_key_parts,
    encrypt_attr,
    encrypt_key,
)
from udl.extractors.mega.extractor import mega_extractor

# --- MEGA public folders ---

link_key = (11, 22, 33, 44)
folder_node_key = (1, 2, 3, 4)
file_node_key = (5, 6, 7, 8, 9, 10, 11, 12)
folder_url = f"https://mega.nz/folder/PUBLIC#{a32_to_base64(link_key)}"


def mega_nodes():
    def key(value):
        return a32_to_base64(encrypt_key(value, link_key))

    def attr(name, value):
        return base64_url_encode(encrypt_attr({"n": name}, value))

    file_attr_key = derive_file_key_parts(file_node_key)[0]
    return [
        {"h": "ROOT", "p": "HIDDEN", "t": 1, "k": f"ROOT:{key(folder_node_key)}",
         "a": attr("Dataset", folder_node_key)},
        {"h": "SUB", "p": "ROOT", "t": 1, "k": f"ROOT:{key(folder_node_key)}",
         "a": attr("part", folder_node_key)},
        {"h": "FILE1", "p": "SUB", "t": 0, "s": 3, "k": f"ROOT:{key(file_node_key)}",
         "a": attr("one.bin", file_attr_key)},
        # SUB is shared on its own as well, so the node carries two keys
        {"h": "FILE2", "p": "SUB", "t": 0, "s": 4,
         "k": f"SUB:{a32_to_base64((0,) * 8)}/ROOT:{key(file_node_key)}",
         "a": attr("two.bin", file_attr_key)},
    ]  # fmt: skip


class fake_mega_session:
    """answers like the real API: ESID unless the folder is in the query string."""

    def __init__(self):
        self.headers = {}

    def post(self, url, params, data, timeout):
        command = json.loads(data)[0]
        if params.get("n") != "PUBLIC":
            body = [-15]
        elif command["a"] == "f":
            body = [{"f": mega_nodes()}]
        else:
            body = [{"g": f"https://cdn.example/{command['n']}", "s": 3}]
        return SimpleNamespace(status_code=200, headers={}, json=lambda: body)

    def close(self):
        pass


@pytest.fixture
def mega():
    extractor = mega_extractor()
    extractor._client = mega_client(session=fake_mega_session())
    return extractor


def test_mega_folder_keeps_names_and_paths(mega):
    result = mega.resolve(folder_url)
    assert result.title == "Dataset"
    assert [(f.relative_dir, f.name) for f in result.files] == [
        ("Dataset/part", "one.bin"),
        ("Dataset/part", "two.bin"),
    ]


def test_mega_folder_file_gets_and_refreshes_its_url(mega):
    result = mega.resolve(folder_url)
    info = mega._file_info_for(mega._client, result.files[0], result)
    assert info.download_url == "https://cdn.example/FILE1"
    assert mega._client.refresh_download_url(info, public=True) == info.download_url


def test_mega_link_to_one_file_does_not_take_the_whole_folder(mega):
    result = mega.resolve(f"{folder_url}/file/FILE2")
    assert result.title == "two.bin"
    assert [f.name for f in result.files] == ["two.bin"]


# --- Bilibili ---


@pytest.fixture
def range_only_server():
    """like the Bilibili CDN: 403 when the request has no Range header."""
    body = bytes(range(256)) * 40

    class handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            value = self.headers.get("Range")
            if not value:
                self.send_error(403)
                return
            start = int(value.removeprefix("bytes=").split("-")[0])
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
            self.send_header("Content-Length", str(len(body) - start))
            self.end_headers()
            self.wfile.write(body[start:])

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/video.m4s", body
    server.shutdown()


@pytest.mark.parametrize("already", [0, 1000])
def test_bilibili_media_downloads_and_resumes(tmp_path, range_only_server, already):
    url, body = range_only_server
    dest = tmp_path / "video.m4s"
    if already:
        dest.with_name("video.m4s.part").write_bytes(body[:already])
    item = download_item(
        url=url, dest=dest, file_id="f", name=dest.name, headers=stream_headers()
    )
    download_file(item, download_options(output_dir=tmp_path), job_id="j")
    assert dest.read_bytes() == body


def test_aria2_does_not_get_a_second_range_header(tmp_path):
    item = download_item(
        url="https://x.example/a", dest=tmp_path / "a", file_id="f", name="a",
        headers=stream_headers(),
    )  # fmt: skip
    headers = _header_list(item, download_options(output_dir=tmp_path))
    assert any(h.startswith("Referer:") for h in headers)
    assert not any(h.lower().startswith("range:") for h in headers)


# --- Bunkr ---


def test_bunkr_decodes_escaped_file_names():
    html = r"""<script>
    var jsCDN = "https:\/\/cdn.example\/storage\/a \u0022\u0026\u003e.png"; var size = 12;
    </script>"""
    page = extract_page_vars(BeautifulSoup(html, "html.parser"))
    assert page["jsCDN"] == 'https://cdn.example/storage/a "&>.png'
    assert page["size"] == "12"
