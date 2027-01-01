"""`udl check-bundle` must notice what Iwara would silently do without."""

import sys

import certifi
import pytest

from udl.cli import main


def test_complete_install_passes(capsys):
    pytest.importorskip("mcp")
    assert main(["check-bundle"]) == 0
    assert "FAILED" not in capsys.readouterr().out


def test_missing_curl_cffi_fails(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "curl_cffi", None)
    assert main(["check-bundle"]) == 1
    out = capsys.readouterr().out
    assert "FAILED  curl_cffi library" in out
    assert "FAILED  browser connection" in out


@pytest.mark.parametrize("content", [None, "not a certificate"])
def test_unusable_certificate_file_fails(monkeypatch, capsys, tmp_path, content):
    path = tmp_path / "cacert.pem"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(certifi, "where", lambda: str(path))
    # what curl_cffi picks where the system has no file of its own, as on Windows
    monkeypatch.setattr("curl_cffi.curl.DEFAULT_CACERT", str(path))
    assert main(["check-bundle"]) == 1
    out = capsys.readouterr().out
    assert "FAILED  certificate file" in out
    assert "FAILED  browser connection" in out
