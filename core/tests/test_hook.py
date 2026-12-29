"""post-download commands must receive the real file path."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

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


tricky = str(Path(r"C:\dl\clip&calc^.mp4").resolve())


@pytest.mark.parametrize(
    ("command", "inner"),
    [
        (r"C:\tools\post.bat {path}", rf'"C:\tools\post.bat" "{tricky}"'),
        (r'"C:\my tools\post.CMD"', rf'"C:\my tools\post.CMD" "{tricky}"'),
        (r"post.bat --file={path} x", rf'"post.bat" --file="{tricky}" x'),
        ("cmd /c echo done {path}", f'echo done "{tricky}"'),
        ('cmd.exe /C "echo done {path} >> log.txt"', f'echo done "{tricky}" >> log.txt'),
        (r'cmd /c "echo \"{path}\" & echo {path}"', f'echo "{tricky}" & echo "{tricky}"'),
        (r'cmd /c "echo ^\" {path}"', f'echo ^" "{tricky}"'),
        ("cmd /c", f'"{tricky}"'),
        ("cmd /cecho {path}", f'echo "{tricky}"'),
        ('cmd /c start "" {path}', f'start "" "{tricky}"'),
        ("cmd /c start {path}", f'start "" "{tricky}"'),
        ('cmd /c "start {path}"', f'start "" "{tricky}"'),
        ('cmd /c start "" /wait {path}', f'start "" /wait "{tricky}"'),
        ("cmd /c START /wait {path}", f'START "" /wait "{tricky}"'),
        ('cmd /c "echo hi & start {path}"', f'echo hi & start "" "{tricky}"'),
        ("cmd /c start mpv {path}", f'start mpv "{tricky}"'),
        ('cmd /c mytool "" {path}', f'mytool "" "{tricky}"'),
        ("{path}.bat", f'"{tricky}.bat"'),
    ],
)
def test_windows_shell_always_gets_the_path_quoted(monkeypatch, command, inner):
    monkeypatch.setattr(hook.sys, "platform", "win32")
    line = hook.hook_command(command, tricky)
    assert isinstance(line, str)
    program, switches, rest = line.partition(" /d /s /v:off /c ")
    assert switches and program.lower().endswith(("cmd", "cmd.exe"))
    assert rest == f'"{inner}"'


def test_windows_shell_keeps_the_switches_of_the_user(monkeypatch):
    monkeypatch.setattr(hook.sys, "platform", "win32")
    for command in ("cmd /q /v:on /c echo {path}", "cmd /q/v:on/c echo {path}"):
        line = hook.hook_command(command, tricky)
        assert line == f'cmd /d /s /q /v:on /c "echo "{tricky}""'


@pytest.mark.parametrize(
    ("command", "name", "char"),
    [("post.bat {path}", "100%PATH%.mp4", "%"), ("cmd /v:on /c echo {path}", "Wow!X!.mp4", "!")],
)
def test_windows_shell_refuses_names_it_would_expand(tmp_path, monkeypatch, command, name, char):
    file = tmp_path / name
    file.touch()
    monkeypatch.setattr(hook.sys, "platform", "win32")
    monkeypatch.setattr(hook.subprocess, "run", lambda *_a, **_k: pytest.fail("must not run"))
    result = run_hook(file, hook_options(enabled=True, command=command))
    assert not result.ok
    assert f"misread {char} in the file path" in result.message


def test_other_windows_programs_still_get_an_argument_list(monkeypatch):
    monkeypatch.setattr(hook.sys, "platform", "win32")
    assert hook.hook_command(r"C:\Tools\scan.exe {path}", "100%.mp4")[0] == r"C:\Tools\scan.exe"
