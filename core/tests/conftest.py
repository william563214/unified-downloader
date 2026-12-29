from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def private_store(tmp_path_factory, monkeypatch):
    """no test may touch the user's real database."""
    path = tmp_path_factory.mktemp("store") / "default.sqlite3"
    monkeypatch.setenv("UDL_DB", str(path))
    # settings, tools and the locks of running jobs
    monkeypatch.setenv("UDL_DATA_DIR", str(path.parent / "data"))
    # nor the folder with the secrets fallback file and locks
    monkeypatch.setattr("udl.secrets._app_data_dir", lambda: path.parent)
    return path
