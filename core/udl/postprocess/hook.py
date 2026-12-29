"""optional post-download command hook (antivirus scan presets).

Off by default. Templates may include {path} placeholder for the local file.
Presets:
  - defender: Windows Defender MpCmdRun.exe -Scan -ScanType 3 -File {path}
  - clamav: clamscan {path}
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from udl.events import emitter

# lowercase constants per project convention
default_hook_timeout = 120
# not on PATH, so it needs the full path
preset_defender = (
    f'"{os.environ.get("ProgramFiles", "C:/Program Files")}/Windows Defender/MpCmdRun.exe"'
    " -Scan -ScanType 3 -File {path}"
)
preset_clamav = "clamscan {path}"
hook_presets: dict[str, str] = {
    "defender": preset_defender,
    "windows_defender": preset_defender,
    "clamav": preset_clamav,
    "clamscan": preset_clamav,
}


@dataclass
class hook_options:
    """post-download command hook settings."""

    enabled: bool = False
    command: str = ""
    preset: str | None = None
    timeout: int = default_hook_timeout

    def resolved_command(self) -> str | None:
        if not self.enabled:
            return None
        preset = (self.preset or "").strip().lower()
        if preset and preset in hook_presets:
            return hook_presets[preset]
        text = (self.command or "").strip()
        return text or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "command": self.command,
            "preset": self.preset,
            "timeout": self.timeout,
        }

    @classmethod
    def from_mapping(cls, data: dict[str, Any] | None) -> hook_options:
        if not data:
            return cls()
        timeout = data.get("timeout") or data.get("post_cmd_timeout") or default_hook_timeout
        try:
            timeout_i = int(timeout)
        except (TypeError, ValueError):
            timeout_i = default_hook_timeout
        preset_raw = data.get("preset") or data.get("avHookPreset") or data.get("av_hook_preset")
        preset = str(preset_raw).strip() if preset_raw else None
        return cls(
            enabled=bool(
                data.get("enabled")
                or data.get("post_cmd_enabled")
                or data.get("avHookEnabled")
                or data.get("av_hook_enabled")
            ),
            command=str(
                data.get("command")
                or data.get("post_cmd")
                or data.get("avHookCommand")
                or data.get("av_hook_command")
                or ""
            ),
            preset=preset or None,
            timeout=max(1, timeout_i),
        )


@dataclass
class hook_result:
    ok: bool
    command: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "message": self.message,
        }


def _split_command(template: str) -> list[str]:
    if sys.platform == "win32":
        # shlex would drop the backslashes of C:\Tools\scan.exe
        template = re.sub(r'\\(?!")', r"\\\\", template)
    argv = shlex.split(template)
    if argv and "{path}" not in template:
        argv.append("{path}")
    return argv


def hook_argv(template: str, path: str | Path) -> list[str]:
    """split the command first, so the file path always stays one argument."""
    target = str(Path(path).resolve())
    return [arg.replace("{path}", target) for arg in _split_command(template)]


def hook_command(template: str, path: str | Path) -> list[str] | str:
    """what to start: an argument list, or a whole command line for cmd.exe.

    Windows runs batch files through cmd.exe, and Python does not quote an
    argument for it. Raises ValueError for a path that quotes cannot protect.
    """
    argv = hook_argv(template, path)
    if sys.platform != "win32" or not argv:
        return argv
    name = PureWindowsPath(argv[0]).name.lower().rstrip(". ")
    args = _split_command(template)
    if name in {"cmd", "cmd.exe"}:
        shell, *args = args
        switches = []
        for i, arg in enumerate(args):
            # also joined, as in /q/c or /cecho
            found = re.fullmatch(r"((?:/[^/ck][^/]*)*)/[ck](.*)", arg, re.IGNORECASE | re.DOTALL)
            if found:
                switches = args[:i] + re.findall("/[^/]+", found[1])
                args = ([found[2]] if found[2] else []) + args[i + 1 :]
                break
        # a single argument is a command line the user has quoted as a whole
        inner = args[0] if len(args) == 1 else subprocess.list2cmdline(args)
        # START takes the first quoted argument for a window title
        inner = re.sub(
            r"((?:^|[&|(])\s*@?start)(?=(?:\s+/\S+)*\s+\{path\})",
            r'\1 ""',
            inner,
            flags=re.IGNORECASE,
        )
    elif name.endswith((".bat", ".cmd")):
        shell, switches = os.environ.get("ComSpec") or "cmd.exe", []
        inner = f'"{args[0]}" {subprocess.list2cmdline(args[1:])}'.rstrip()
    else:
        return argv

    target = str(Path(path).resolve())
    delayed = any(s.lower().startswith("/v") for s in switches)
    for char in '%"!' if delayed else '%"':
        if char in target:
            raise ValueError(
                f"post-download command not run: Windows would misread {char} in the file path; "
                "rename the file or use a program that is not a batch file"
            )
    before, *rest = inner.split("{path}")
    for after in rest:
        before += (target if _inside_quotes(before) else f'"{target}"') + after
    # /s strips exactly the outer quotes; /v:off keeps ! from being expanded
    options = ["/d", "/s", *switches] if delayed else ["/d", "/s", *switches, "/v:off"]
    return f'{subprocess.list2cmdline([shell, *options])} /c "{before}"'


def _inside_quotes(text: str) -> bool:
    """true when cmd.exe is within double quotes after reading text."""
    inside = False
    chars = iter(text)
    for char in chars:
        if char == '"':
            inside = not inside
        elif char == "^" and not inside:
            next(chars, None)
    return inside


def run_hook(
    path: str | Path,
    options: hook_options,
    *,
    emit: emitter | None = None,
    job: str | None = None,
    file: str | None = None,
) -> hook_result | None:
    """run configured post-download command. returns None when disabled."""
    template = options.resolved_command()
    if not template:
        return None
    target = Path(path)
    if not target.is_file():
        result = hook_result(
            ok=False,
            command=template,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            message="file missing for post-download hook",
        )
        _emit(emit, job=job, file=file, path=str(target), result=result)
        return result

    argv = hook_argv(template, target)
    rendered = subprocess.list2cmdline(argv)
    try:
        command = hook_command(template, target)
    except ValueError as exc:
        result = hook_result(
            ok=False,
            command=rendered,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            message=str(exc),
        )
        _emit(emit, job=job, file=file, path=str(target), result=result)
        return result
    if isinstance(command, str):
        rendered = command
    if not argv:
        result = hook_result(
            ok=False,
            command=rendered,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=0,
            message="empty post-download command",
        )
        _emit(emit, job=job, file=file, path=str(target), result=result)
        return result

    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=max(1, int(options.timeout)),
            check=False,
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        ok = proc.returncode == 0
        result = hook_result(
            ok=ok,
            command=rendered,
            exit_code=proc.returncode,
            stdout=(proc.stdout or "")[-4000:],
            stderr=(proc.stderr or "")[-4000:],
            duration_ms=duration_ms,
            message=None if ok else f"post-download command exit {proc.returncode}",
        )
    except subprocess.TimeoutExpired as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        result = hook_result(
            ok=False,
            command=rendered,
            exit_code=None,
            stdout=((exc.stdout or "") if isinstance(exc.stdout, str) else "")[-4000:],
            stderr=((exc.stderr or "") if isinstance(exc.stderr, str) else "")[-4000:],
            duration_ms=duration_ms,
            timed_out=True,
            message=f"post-download command timed out after {options.timeout}s",
        )
    except FileNotFoundError:
        duration_ms = int((time.monotonic() - started) * 1000)
        result = hook_result(
            ok=False,
            command=rendered,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=duration_ms,
            message=f"post-download command not found: {argv[0]}",
        )
    except Exception as exc:  # noqa: BLE001
        duration_ms = int((time.monotonic() - started) * 1000)
        result = hook_result(
            ok=False,
            command=rendered,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=duration_ms,
            message=str(exc),
        )

    _emit(emit, job=job, file=file, path=str(target), result=result)
    return result


def _emit(
    emit: emitter | None,
    *,
    job: str | None,
    file: str | None,
    path: str,
    result: hook_result,
) -> None:
    if emit is None:
        return
    emit.postprocess(
        job=job or "",
        step="hook",
        file=file,
        path=path,
        role="hook",
        message=result.message or ("hook ok" if result.ok else "hook failed"),
        ok=result.ok,
        code=None if result.ok else ("hook_timeout" if result.timed_out else "hook_failed"),
    )
    emit.emit(
        "hook",
        job=job,
        file=file,
        path=path,
        ok=result.ok,
        command=result.command,
        exit_code=result.exit_code,
        duration_ms=result.duration_ms,
        timed_out=result.timed_out,
        message=result.message,
        stdout=result.stdout,
        stderr=result.stderr,
    )
