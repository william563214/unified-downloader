"""MCP downloads follow the folders chosen in the GUI, and stay inside them."""

import json

import pytest

from udl import mcp_server
from udl.mcp_server import confine_output_path, mcp_error


@pytest.fixture
def configure(tmp_path, monkeypatch):
    monkeypatch.delenv("UDL_DOWNLOAD_ROOT", raising=False)

    def _configure(**settings):
        monkeypatch.setattr(
            mcp_server, "load_app_settings", lambda *a, **k: json.loads(json.dumps(settings))
        )

    return _configure


def test_source_folder_wins_over_the_default(tmp_path, configure):
    dirs = {"iwara": str(tmp_path / "iw"), "mega": " "}
    configure(downloadDir=str(tmp_path / "dl"), siteDirs=dirs)
    assert confine_output_path(None, site="iwara") == tmp_path / "iw"
    assert confine_output_path("a/b", site="iwara") == tmp_path / "iw" / "a" / "b"
    assert confine_output_path(None, site="mega") == tmp_path / "dl"
    assert confine_output_path(str(tmp_path / "dl" / "x"), site="iwara") == tmp_path / "dl" / "x"


def test_only_source_folders_configured(tmp_path, configure):
    configure(downloadDir="", siteDirs={"iwara": str(tmp_path / "iw")})
    assert confine_output_path(None, site="iwara") == tmp_path / "iw"
    with pytest.raises(mcp_error) as err:
        confine_output_path(None, site="mega")
    assert err.value.code == "download_root_missing"


@pytest.mark.parametrize("path", ["../other", "/etc", "a/../../other"])
def test_other_paths_are_still_refused(tmp_path, configure, path):
    configure(downloadDir=str(tmp_path / "dl"), siteDirs={"iwara": str(tmp_path / "iw")})
    with pytest.raises(mcp_error) as err:
        confine_output_path(path, site="iwara")
    assert err.value.code == "path_traversal"


def test_env_root_replaces_every_setting(tmp_path, configure, monkeypatch):
    configure(downloadDir=str(tmp_path / "dl"), siteDirs={"iwara": str(tmp_path / "iw")})
    monkeypatch.setenv("UDL_DOWNLOAD_ROOT", str(tmp_path / "root"))
    assert confine_output_path(None, site="iwara") == tmp_path / "root"
    with pytest.raises(mcp_error):
        confine_output_path(str(tmp_path / "iw"), site="iwara")


def test_add_download_uses_the_source_folder(tmp_path, configure):
    configure(downloadDir=str(tmp_path / "dl"), siteDirs={"iwara": str(tmp_path / "iw")})
    added = mcp_server.add_download(
        "https://www.iwara.tv/video/abcdefgh1234", db_path=tmp_path / "q.sqlite3"
    )
    assert added["job"]["output_dir"] == str(tmp_path / "iw")
