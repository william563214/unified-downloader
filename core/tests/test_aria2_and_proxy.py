"""aria2 keeps unfinished files apart and follows the proxy; so does its password."""

from __future__ import annotations

import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from udl.download.aria2 import try_aria2_client
from udl.download.external import aria2c_downloader, external_downloader_error
from udl.download.fragment import fragment_options, media_fragment
from udl.download.http import download_file, download_item, download_options
from udl.events import emitter
from udl.network import (
    active_network,
    build_proxy_url,
    configure_network,
    network_settings,
    settings,
)

content = b"0123456789" * 1000


class rpc(BaseHTTPRequestHandler):
    """writes to dir/out next to a control file, like aria2."""

    def log_message(self, *_args):
        pass

    def do_POST(self):
        call = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        srv, method = self.server, call["method"].removeprefix("aria2.")
        result: object = "OK"
        if method == "addUri":
            options = call["params"][1]
            srv.options.append(options)
            srv.out = Path(options["dir"], options["out"])
            srv.control = srv.out.with_name(srv.out.name + ".aria2")
            srv.had.append(srv.out.is_file())
            srv.out.write_bytes(content[: len(content) if srv.finish else 4000])
            srv.control.touch()
            result = "gid"
        elif method == "tellStatus":
            if srv.finish:
                srv.control.unlink(missing_ok=True)
            result = {
                "status": "complete" if srv.finish else "active",
                "completedLength": str(srv.out.stat().st_size),
                "totalLength": str(len(content)),
            }
            srv.polled.set()
        body = json.dumps({"id": "udl", "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def aria2():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), rpc)
    srv.options, srv.had, srv.finish, srv.polled = [], [], True, threading.Event()
    srv.url = f"http://127.0.0.1:{srv.server_port}/jsonrpc"
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    before = active_network()
    configure_network(network_settings(aria2_enabled=True, aria2_rpc_url=srv.url))
    yield srv
    configure_network(before)
    srv.shutdown()
    srv.server_close()


def fetch(dest, cancel=None):
    item = download_item(url="http://127.0.0.1:9/v", dest=dest, file_id="f", name=dest.name)
    opts = download_options(output_dir=dest.parent, cancel=cancel, retries=1)
    return download_file(item, opts, job_id="j")


def test_paused_aria2_download_is_not_taken_as_complete(aria2, tmp_path):
    dest = tmp_path / "v.mp4"
    aria2.finish = False
    cancel = threading.Event()
    threading.Thread(target=lambda: aria2.polled.wait(5) and cancel.set()).start()
    with pytest.raises(InterruptedError):
        fetch(dest, cancel)
    assert not dest.exists()

    aria2.finish = True
    assert fetch(dest) == dest
    assert dest.read_bytes() == content
    assert aria2.had == [False, True], "aria2 continues its own file"
    assert [p.name for p in tmp_path.iterdir()] == ["v.mp4"]


def test_aria2_file_without_control_file_is_not_continued(aria2, tmp_path):
    (tmp_path / "v.mp4.aria2part").write_bytes(b"unknown")
    fetch(tmp_path / "v.mp4")
    assert aria2.had == [False]


def use_proxy(aria2, url, **kwargs):
    configure_network(
        network_settings(
            aria2_enabled=True, aria2_rpc_url=aria2.url,
            proxy_mode="custom", proxy_url=url, **kwargs,
        )
    )  # fmt: skip


def test_aria2_gets_the_http_proxy(aria2, tmp_path):
    use_proxy(aria2, "http://127.0.0.1:9", proxy_username="u", proxy_password="p")
    fetch(tmp_path / "v.mp4")
    assert aria2.options[0]["all-proxy"] == "http://u:p@127.0.0.1:9"


@pytest.mark.parametrize("scheme", ["socks5", "socks5h", "https"])
def test_aria2_is_not_used_with_a_proxy_it_cannot_use(aria2, scheme):
    use_proxy(aria2, f"{scheme}://127.0.0.1:9")
    out = io.StringIO()
    assert try_aria2_client(emit=emitter(out), job_id="j", file_id="f") is None
    assert "built-in" in json.loads(out.getvalue())["message"]


def test_aria2c_process_refuses_a_socks_proxy(aria2, tmp_path, monkeypatch):
    tool = tmp_path / "aria2c"
    tool.touch(mode=0o755)
    monkeypatch.setattr("udl.download.external.subprocess.run", pytest.fail)
    use_proxy(aria2, "socks5://127.0.0.1:9")
    with pytest.raises(external_downloader_error):
        aria2c_downloader(str(tool)).download(
            [media_fragment(url="http://127.0.0.1:9/0", index=0)], tmp_path / "v.ts",
            job_id="j", file_id="f", opts=fragment_options(),
        )  # fmt: skip


@pytest.fixture
def saved_proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("UDL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "get_secret", lambda _key: "stored")
    saved = {"proxyUrl": "http://proxy.test:8080", "proxyUsername": "me"}
    (tmp_path / "settings.json").write_text(json.dumps(saved))


@pytest.mark.parametrize(
    ("url", "user", "sent"),
    [
        ("http://proxy.test:8080", "me", True),
        ("PROXY.test:8080/", "me", True),
        ("http://me@proxy.test:8080", None, True),
        ("http://other.test:8080", "me", False),
        ("http://proxy.test:8081", "me", False),
        ("socks5://proxy.test:8080", "me", False),
        ("http://proxy.test:8080", "you", False),
        ("http://proxy.test:8080", None, False),
    ],
)
def test_stored_password_only_goes_to_the_saved_proxy(saved_proxy, url, user, sent):
    cfg = network_settings(proxy_mode="custom", proxy_url=url, proxy_username=user)
    assert ("stored" in build_proxy_url(cfg)) is sent


def test_password_given_for_this_run_is_always_used(saved_proxy):
    cfg = network_settings(
        proxy_mode="custom", proxy_url="http://other.test:1", proxy_password="mine"
    )
    assert build_proxy_url(cfg) == "http://:mine@other.test:1"


def test_stored_password_needs_a_saved_proxy(saved_proxy, tmp_path):
    (tmp_path / "settings.json").unlink()
    cfg = network_settings(proxy_mode="custom", proxy_url="http://a:b@proxy.test:1")
    assert build_proxy_url(cfg) == "http://a:b@proxy.test:1"
