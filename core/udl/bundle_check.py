"""`udl check-bundle`: does this executable contain what it needs to connect?

Run by scripts/build-sidecar.sh on the packaged file. Iwara falls back to
requests without a word when curl_cffi cannot load, so a build that lost it
looks healthy until someone uses it. Only a listener on 127.0.0.1 is contacted.
"""

from __future__ import annotations

import importlib
import socket
from collections.abc import Callable
from pathlib import Path
from threading import Thread

# the alert "handshake_failure"
tls_refusal = bytes.fromhex("15030100020228")


def _curl_library() -> str:
    import curl_cffi

    return f"{curl_cffi.__version__}, {curl_cffi.Curl().version().decode()}"


def _certificates() -> str:
    import certifi

    path = Path(certifi.where())
    if "BEGIN CERTIFICATE" not in path.read_text(encoding="utf-8"):
        raise RuntimeError(f"no certificates in {path}")
    return str(path)


def _browser_handshake() -> str:
    """the session Iwara uses must start TLS and read the bundled certificates."""
    import certifi

    from udl.extractors.iwara import _curl_session

    session = _curl_session()
    if session is None:
        raise RuntimeError("the browser session cannot be created; Iwara would use requests")

    def refuse() -> None:
        try:
            client, _ = server.accept()
            with client:
                client.settimeout(10)
                if client.recv(65536)[:2] == b"\x16\x03":  # a TLS handshake
                    client.sendall(tls_refusal)
                client.shutdown(socket.SHUT_WR)
                while client.recv(65536):
                    pass
        except OSError:
            pass  # the session reports what went wrong

    with session, socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(10)
        Thread(target=refuse, daemon=True).start()
        try:
            session.get(
                f"https://127.0.0.1:{server.getsockname()[1]}/",
                # named here because curl_cffi prefers the system's file when there is one
                verify=certifi.where(),
                proxies={"all": ""},
                timeout=10,
            )
        except OSError as exc:
            # curl reads the certificates before it looks at the refusal, so
            # any other error means it did not get that far
            if "HANDSHAKE_FAILURE" not in str(exc):
                raise
    return f"impersonate={session.impersonate}"


def _imports(name: str) -> Callable[[], str]:
    return lambda: importlib.import_module(name).__name__


checks: dict[str, Callable[[], str]] = {
    "curl_cffi library": _curl_library,
    "certificate file": _certificates,
    "browser connection": _browser_handshake,
    "MEGA decryption": _imports("udl.extractors.mega.crypto"),
    "MCP server": _imports("mcp.server.mcpserver"),
}


def run() -> int:
    failed = 0
    for name, check in checks.items():
        try:
            print(f"ok      {name}: {check()}", flush=True)
        except Exception as exc:  # noqa: BLE001 — report every missing part, not just the first
            failed += 1
            print(f"FAILED  {name}: {type(exc).__name__}: {exc}", flush=True)
    return 1 if failed else 0
