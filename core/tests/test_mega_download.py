"""MEGA downloads against a local CDN with real MEGA encryption."""

from __future__ import annotations

import base64
import functools
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from Crypto.Cipher import AES

from udl.cli import main
from udl.extractors.mega import auth
from udl.extractors.mega.api import mega_client, public_file_info
from udl.extractors.mega.crypto import (
    a32_to_bytes,
    bytes_to_a32,
    derive_file_key_parts,
    get_mac_chunks,
    make_aes_ctr,
    verify_cbc_mac,
)
from udl.extractors.mega.download import download_mega_file
from udl.extractors.mega.errors import mega_integrity_error
from udl.extractors.mega.stream import mega_stream_server
from udl.router import resolve

base_key = (1, 2, 3, 4, 5, 6)


def reference_mac(data, key, iv):
    """the MEGA chunk MAC, one AES block at a time."""
    ecb = AES.new(a32_to_bytes(key), AES.MODE_ECB)

    def step(state, block):
        return ecb.encrypt(bytes(a ^ b for a, b in zip(state, block, strict=True)))

    mac = bytes(16)
    for start, length in get_mac_chunks(len(data)):
        chunk = data[start : start + length]
        state = a32_to_bytes([iv[0], iv[1], iv[0], iv[1]])
        for i in range(0, length, 16):
            state = step(state, chunk[i : i + 16].ljust(16, b"\0"))
        mac = step(mac, state)
    a, b, c, d = bytes_to_a32(mac)
    return a ^ b, c ^ d


@functools.cache
def sample():
    """one encrypted-file worth of data; the reference MAC is slow."""
    data = os.urandom(1_000_000)
    return data, file_key(data)


def file_key(data):
    k, iv, _ = derive_file_key_parts((*base_key, 0, 0))
    # k depends on the MAC, so choose the first half to keep it fixed
    mac = reference_mac(data, k, iv)
    full = (k[0] ^ iv[0], k[1] ^ iv[1], k[2] ^ mac[0], k[3] ^ mac[1], *iv[:2], *mac)
    assert derive_file_key_parts(full) == (k, iv, mac)
    return full


@pytest.mark.parametrize(
    "size", [1, 16, 17, 131_072, 131_073, 131_088, 131_089, 300_000, 393_226]
)
def test_intact_files_pass_the_integrity_check(tmp_path, size):
    data = os.urandom(size)
    k, iv, mac = derive_file_key_parts(file_key(data))
    path = tmp_path / "f"
    path.write_bytes(data)
    for source in (data, str(path)):
        args = {"file_size": size, "key_a32": k, "iv_a32": iv}
        assert verify_cbc_mac(source, meta_mac=mac, **args)
        assert not verify_cbc_mac(source, meta_mac=(mac[0] ^ 1, mac[1]), **args)


def test_integrity_check_stops_on_cancel():
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(InterruptedError):
        verify_cbc_mac(
            bytes(100), file_size=100, key_a32=(1, 2, 3, 4), iv_a32=(1, 2, 0, 0),
            meta_mac=(0, 0), cancel=cancel,
        )  # fmt: skip


@pytest.fixture
def cdn():
    class handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            srv = self.server
            start, _, end = self.path.rpartition("/")[2].partition("-")
            body = srv.encrypted[int(start) : int(end) + 1 if end else None]
            srv.starts.append(int(start))
            srv.on_get()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if srv.drop_once and int(start):
                srv.drop_once = False
                body = body[: len(body) // 2]
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.data, srv.key = sample()
    k, iv, mac = derive_file_key_parts(srv.key)
    srv.encrypted = make_aes_ctr(k, iv).encrypt(srv.data)
    srv.starts, srv.drop_once, srv.on_get = [], False, lambda: None
    srv.url = f"http://127.0.0.1:{srv.server_port}/dl"
    srv.info = public_file_info(
        handle="h1", name="影片.mp4", size=len(srv.data), key_a32=k, iv_a32=iv,
        meta_mac=mac, download_url=srv.url, attrs={},
    )  # fmt: skip
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


client = SimpleNamespace(session=SimpleNamespace(headers={}))


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def test_dropped_connection_is_retried(cdn, tmp_path):
    cdn.drop_once = True
    dest = tmp_path / "f.bin"
    download_mega_file(client, cdn.info, dest, retries=2)
    assert dest.read_bytes() == cdn.data
    assert len(cdn.starts) == len(set(cdn.starts)) + 1


def all_done(cdn, tmp_path, *, handle="h1"):
    """state files that claim every segment was fetched."""
    (tmp_path / "f.bin.udl.segments.json").write_text(
        json.dumps(
            {
                "version": 1,
                "total_size": len(cdn.data),
                "completed": list(range(10)),
                "meta": {"handle": handle},
            }
        )
    )
    return tmp_path / "f.bin.part"


@pytest.mark.parametrize("problem", ["missing part", "another file"])
def test_progress_that_does_not_fit_is_dropped(cdn, tmp_path, problem):
    if problem == "another file":
        all_done(cdn, tmp_path, handle="h2").write_bytes(bytes(len(cdn.data)))
    else:
        all_done(cdn, tmp_path)
    download_mega_file(client, cdn.info, tmp_path / "f.bin")
    assert (tmp_path / "f.bin").read_bytes() == cdn.data


def test_corrupt_part_is_fetched_again_on_the_next_try(cdn, tmp_path):
    all_done(cdn, tmp_path).write_bytes(bytes(len(cdn.data)))
    with pytest.raises(mega_integrity_error):
        download_mega_file(client, cdn.info, tmp_path / "f.bin")
    assert names(tmp_path) == []
    download_mega_file(client, cdn.info, tmp_path / "f.bin")
    assert (tmp_path / "f.bin").read_bytes() == cdn.data


@pytest.mark.parametrize("when", ["before", "during"])
def test_another_file_at_the_target_is_kept(cdn, tmp_path, when):
    dest = tmp_path / "f.bin"
    if when == "before":
        dest.write_bytes(b"mine")
    else:
        cdn.on_get = lambda: dest.write_bytes(b"mine")
    with pytest.raises(FileExistsError):
        download_mega_file(client, cdn.info, dest)
    assert dest.read_bytes() == b"mine"
    assert bool(cdn.starts) is (when == "during")


# --- cloud drive ---

master = (11, 12, 13, 14)


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def encrypt_key(key, with_key):
    return b64(AES.new(a32_to_bytes(with_key), AES.MODE_ECB).encrypt(a32_to_bytes(key)))


@pytest.fixture
def cloud(cdn, monkeypatch):
    k, _, _ = derive_file_key_parts(cdn.key)
    attrs = b'MEGA{"n":"clip.bin"}'
    attrs += b"\0" * (-len(attrs) % 16)
    node = {
        "h": "AbCdEfGh", "p": "root", "u": "me", "t": 0, "s": len(cdn.data),
        "a": b64(AES.new(a32_to_bytes(k), AES.MODE_CBC, bytes(16)).encrypt(attrs)),
        "k": f"me:{encrypt_key(cdn.key, master)}",
    }  # fmt: skip

    def request(self, command, **_kwargs):
        if command["a"] == "f":
            return {"f": [node]}
        assert (command["a"], command["n"]) == ("g", "AbCdEfGh")
        return {"g": cdn.url, "s": len(cdn.data)}

    monkeypatch.setattr(mega_client, "request", request)
    monkeypatch.setattr(
        auth, "load_session", lambda: mega_client(sid="sid", master_key=master)
    )
    return node


@pytest.mark.parametrize("url", ["mega://node/AbCdEfGh", " MEGA:node:AbCdEfGh "])
def test_cloud_drive_addresses_reach_the_mega_extractor(url):
    info = resolve(url)
    assert (info.site, info.supported, info.url) == ("mega", True, url.strip())


def test_other_schemes_are_still_rejected():
    assert not resolve("mega://other").supported
    assert not resolve("ftp://node/x").supported


def test_cloud_drive_file_downloads(cloud, cdn, tmp_path, monkeypatch):
    monkeypatch.setenv("UDL_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("UDL_GALLERY_DL_ENABLED", "0")
    monkeypatch.setenv("UDL_YTDLP_ENABLED", "0")
    out = tmp_path / "out"
    assert main(["get", "mega://node/AbCdEfGh", "-o", str(out), "--json"]) == 0
    assert (out / "clip.bin").read_bytes() == cdn.data


@pytest.mark.parametrize("own_key_first", [True, False])
def test_files_in_a_shared_folder_use_the_owner_key(cloud, cdn, own_key_first):
    keys = [cloud["k"], f"share:{encrypt_key(cdn.key, (9, 9, 9, 9))}"]
    cloud["k"] = "/".join(keys if own_key_first else reversed(keys))
    (node,) = mega_client(sid="sid", master_key=master).list_cloud_drive()
    assert (node.name, tuple(node.key_a32)) == ("clip.bin", cdn.key)


# --- preview ---


def test_preview_works_for_names_outside_latin_1(cdn):
    server = mega_stream_server(client, cdn.info)
    try:
        url = server.start()
        assert url.isascii()
        reply = requests.get(url, timeout=5)
    finally:
        server.stop()
    assert (reply.status_code, reply.content) == (200, cdn.data)
    assert "filename*=UTF-8''%E5%BD%B1%E7%89%87.mp4" in reply.headers["Content-Disposition"]


def test_preview_address_is_one_line_sent_while_the_server_runs(tmp_path):
    fake = (
        "from udl.extractors.mega import stream\n"
        "from types import SimpleNamespace as ns\n"
        "stream.start_stream_for_link = lambda url: {'url': 'http://127.0.0.1:1/t',"
        " 'token': 't', 'name': '影片', 'size': 1, 'handle': 'h', 'server': ns(stop=int)}\n"
        "from udl.cli import main\n"
        "main(['mega', 'stream', 'https://mega.nz/file/a#b', '--json', '--wait'])\n"
    )
    env = {**os.environ, "UDL_DATA_DIR": str(tmp_path), "PYTHONUTF8": "1"}
    env.pop("PYTHONUNBUFFERED", None)
    proc = subprocess.Popen(
        [sys.executable, "-c", fake], env=env, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    lines = []
    reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()))
    reader.start()
    reader.join(15)
    running = proc.poll() is None
    proc.kill()
    proc.wait()
    reader.join(5)
    assert running and json.loads(lines[0])["url"] == "http://127.0.0.1:1/t"
