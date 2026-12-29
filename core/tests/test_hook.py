"""post-download commands must receive the real file path."""

from __future__ import annotations

import argparse
import json
import sys

import pytest

from udl.cli import _hook_from_args
from udl.config import udl_config
from udl.postprocess import hook
from udl.postprocess.hook import hook_options, run_hook

show_args = '-c "import json,sys;print(json.dumps(sys.argv[1:]))"'


@pytest.mark.parametrize("arg", ["{path}", '"{path}"', "", "--file={path}"])
def test_path_stays_one_argument(tmp_path, arg):
    file = tmp_path / "Amy's movie 1 --remove 測試.mp4"
    file.touch()
    options = hook_options(enabled=True, command=f'"{sys.executable}" {show_args} {arg}')

    result = run_hook(file, options)

    assert result.ok, result
    prefix = "--file=" if arg.startswith("--file") else ""
    assert json.loads(result.stdout) == [prefix + str(file.resolve())]


@pytest.mark.parametrize("quote", ["", '"'])
def test_windows_program_path_keeps_backslashes(tmp_path, monkeypatch, quote):
    monkeypatch.setattr(hook.sys, "platform", "win32")
    argv = hook.hook_argv(rf"{quote}C:\Tools\scan.exe{quote} -File {{path}}", tmp_path)
    assert argv == [r"C:\Tools\scan.exe", "-File", str(tmp_path.resolve())]


@pytest.mark.parametrize("left", [{"post_cmd": "scan {path}"}, {"post_cmd_preset": "clamav"}])
def test_turned_off_command_does_not_run_while_its_text_is_kept(left):
    def enabled(on, **flags):
        config = udl_config(post_cmd_enabled=on, **left)
        return _hook_from_args(argparse.Namespace(**flags), config).enabled

    assert not enabled(False)
    assert enabled(True)
    # a flag on the command line still asks for it
    assert enabled(False, post_cmd="other {path}")
    assert enabled(False, post_cmd_preset="defender")
