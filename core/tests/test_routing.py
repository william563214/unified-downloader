"""plain file links belong to `direct`; site links stay with external tools."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from udl.extractors.external import gallerydl, ytdlp

directlink = 'Category / Subcategory\n  "directlink" / "example.com"\n\nFilename format'
imgur = 'Category / Subcategory\n  "imgur" / "image"\n\nFilename format'


@pytest.mark.parametrize(
    ("module", "finder", "stdout", "expected"),
    [
        (gallerydl, "find_gallerydl_tool", directlink, False),
        (gallerydl, "find_gallerydl_tool", imgur, True),
        (ytdlp, "find_ytdlp_tool", "generic True\n", False),
        (ytdlp, "find_ytdlp_tool", "generic NA\n", True),
        (ytdlp, "find_ytdlp_tool", "youtube NA\n", True),
    ],
)
def test_external_tools_skip_plain_files(monkeypatch, module, finder, stdout, expected):
    def run(cmd, **_kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(module, "is_enabled", lambda: True)
    monkeypatch.setattr(module, finder, lambda: SimpleNamespace(prefix=["tool"]))
    monkeypatch.setattr(module, "_match_cache", {})
    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.matches("https://example.com/file") is expected
