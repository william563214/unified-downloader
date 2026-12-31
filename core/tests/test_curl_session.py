"""curl_session: Python reads the certificates, and curl still checks them."""

from __future__ import annotations

import select
import socket
import ssl
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest
from curl_cffi import requests as curl_requests

from udl.extractors import iwara
from udl.network import network_settings, request
from udl.network._curlcffi import CurlCffiRH
from udl.network.curl_session import curl_session
from udl.network.director import build_director
from udl.network.exceptions import certificate_verify_error


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_CONNECT(self):
        self.server.tunnels.append(self.path)
        host, port = self.path.split(":")
        with socket.create_connection((host, int(port))) as target:
            self.send_response(200)
            self.end_headers()
            ends = {self.connection: target, target: self.connection}
            while True:
                ready = [self.connection] if self.connection.pending() else []
                for end in ready or select.select(list(ends), [], [], 10)[0] or [None]:
                    data = end.recv(65536) if end else b""
                    if not data:
                        self.close_connection = True
                        return
                    ends[end].sendall(data)

    def log_message(self, *args):
        pass


class quiet_server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # a refused certificate ends the connection


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    """two self-signed certificates for 127.0.0.1, and a file with both."""
    folder = tmp_path_factory.mktemp("憑證 檔")
    for name in ("site", "proxy"):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2"]
            + ["-subj", f"/CN={name}", "-addext", "subjectAltName=IP:127.0.0.1"]
            + ["-keyout", folder / f"{name}.key", "-out", folder / f"{name}.pem"],
            check=True,
            capture_output=True,
        )
    both = (folder / "site.pem").read_text() + (folder / "proxy.pem").read_text()
    (folder / "both.pem").write_text(both)
    return folder


@pytest.fixture(scope="module")
def servers(certificates):
    running = {}
    for name in ("site", "proxy"):
        server = quiet_server(("127.0.0.1", 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificates / f"{name}.pem", certificates / f"{name}.key")
        # the handshake belongs to the connection's own thread
        server.socket = context.wrap_socket(
            server.socket, server_side=True, do_handshake_on_connect=False
        )
        server.tunnels = []
        Thread(target=server.serve_forever, daemon=True).start()
        running[name] = server
    yield running
    for server in running.values():
        server.shutdown()
        server.server_close()


@pytest.fixture
def trust(certificates, monkeypatch):
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)

    def use(name):
        path = str(certificates / f"{name}.pem")
        monkeypatch.setattr("curl_cffi.curl.DEFAULT_CACERT", path)
        return path

    return use


def url(server):
    return f"https://127.0.0.1:{server.server_port}/"


def fetch(session, address, **kwargs):
    kwargs.setdefault("proxies", {"all": ""})
    return session.get(address, timeout=10, **kwargs)


def in_a_thread(work):
    results = []
    thread = Thread(target=lambda: results.append(work()))
    thread.start()
    thread.join(20)
    return results[0]


def test_iwara_accepts_only_trusted_certificates(servers, trust):
    trust("site")
    with iwara._curl_session() as session:
        assert fetch(session, url(servers["site"])).text == "ok"
        # later requests, other threads and streams need the certificates as well
        assert fetch(session, url(servers["site"])).text == "ok"
        assert in_a_thread(lambda: fetch(session, url(servers["site"])).text) == "ok"
        stream = fetch(session, url(servers["site"]), stream=True)
        assert b"".join(stream.iter_content()) == b"ok"
        with pytest.raises(curl_requests.exceptions.CertificateVerifyError):
            fetch(session, url(servers["proxy"]))
    trust("proxy")
    with iwara._curl_session() as session:
        with pytest.raises(curl_requests.exceptions.CertificateVerifyError):
            fetch(session, url(servers["site"]))


@pytest.mark.parametrize("variable", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
def test_a_certificate_file_from_the_environment_still_wins(
    servers, trust, certificates, monkeypatch, variable
):
    trust("proxy")
    monkeypatch.setenv(variable, str(certificates / "site.pem"))
    with curl_session() as session:
        assert fetch(session, url(servers["site"])).text == "ok"
        with pytest.raises(curl_requests.exceptions.CertificateVerifyError):
            fetch(session, url(servers["proxy"]))


@pytest.mark.parametrize("variable", ["REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
@pytest.mark.parametrize("kind", ["missing", "folder"])
def test_unreadable_certificate_file_is_reported_on_use(
    servers, trust, tmp_path, monkeypatch, variable, kind
):
    trust("site")
    path = tmp_path / "old-ca"
    if kind == "folder":
        path.mkdir()
    monkeypatch.setenv(variable, str(path))
    # sites that never use curl_cffi go on working
    director = build_director(network_settings())
    try:
        assert {"RequestsRH", "UrllibRH", "CurlCffiRH"} <= {
            type(rh).__name__ for rh in director.handlers.values()
        }
    finally:
        director.close()
    session = iwara._curl_session()
    assert isinstance(session, curl_session)
    with session, pytest.raises(OSError, match=r"\(77\).*old-ca"):
        fetch(session, url(servers["site"]))


@pytest.mark.parametrize(("trusted", "works"), [("both", True), ("site", False), ("proxy", False)])
def test_https_proxy_and_site_are_both_checked(servers, trust, trusted, works):
    trust(trusted)
    servers["proxy"].tunnels.clear()
    with curl_session() as session:
        proxies = {"all": url(servers["proxy"])}
        if works:
            assert fetch(session, url(servers["site"]), proxies=proxies).text == "ok"
        else:
            with pytest.raises(OSError, match="certificate"):
                fetch(session, url(servers["site"]), proxies=proxies)
    # an untrusted proxy is not even told where to connect
    assert bool(servers["proxy"].tunnels) == (trusted != "site")


@pytest.mark.parametrize("code_page", ["cp1252", "cp950"])
def test_path_that_curl_cannot_open(servers, trust, monkeypatch, code_page):
    """Windows: the first cannot spell the path; the second gives curl other bytes."""
    trust("site")
    monkeypatch.setattr("curl_cffi.curl.sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        "curl_cffi.curl.locale", SimpleNamespace(getpreferredencoding=lambda _: code_page)
    )
    with curl_requests.Session() as plain, pytest.raises((UnicodeEncodeError, OSError)):
        fetch(plain, url(servers["site"]))
    with iwara._curl_session() as session:
        assert fetch(session, url(servers["site"])).text == "ok"


def test_request_handler_checks_certificates(servers, trust):
    trust("site")
    for verify, name, works in [
        (True, "site", True),
        (True, "proxy", False),
        (False, "proxy", True),
    ]:
        rh = CurlCffiRH(verify=verify)
        try:
            if works:
                assert rh.send(request(url(servers[name]))).read() == b"ok"
            else:
                with pytest.raises(certificate_verify_error):
                    rh.send(request(url(servers[name])))
        finally:
            rh.close()
