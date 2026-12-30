"""The desktop app may only pass arguments that the core knows."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from udl import cli
from udl.extractors.mega import api, auth, stream

lib_rs = Path(__file__).parents[2] / "app/src-tauri/src/lib.rs"
source = lib_rs.read_text(encoding="utf-8").split("\nmod tests {")[0]
functions = {
    m[1]: m[0]
    for m in re.finditer(r"^(?:pub )?(?:async )?fn (\w+).*?^\}", source, re.MULTILINE | re.DOTALL)
}
helpers = {n: b for n, b in functions.items() if re.match(r"append_|run_bili_login_json$", n)}


def flags_in(body: str) -> set[str]:
    found = set(re.findall(r'"(--[a-z][a-z0-9-]*)"', body))
    for name, helper in helpers.items():
        if helper != body and re.search(rf"\b{name}\(", body):
            found |= flags_in(helper)
    return found


def subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    actions = parser._actions
    return next((a.choices for a in actions if isinstance(a, argparse._SubParsersAction)), {})


def app_commands():
    """the parser of each core command, with every flag that a Rust function can add to it"""
    found = []
    for name, body in functions.items():
        if name in helpers or name == "udl_mcp_launch":  # `udl mcp`, partly through uv
            continue
        for call in re.findall(r"vec!\[(.*?)\]", body, re.DOTALL):
            words = re.findall(r'"([^"]*)"\.into\(\)', call)
            if "run_bili_login_json(" in body:
                words = ["bili", "login", *words]
            parser, path = cli._build_parser(), []
            while words and words[0] in subparsers(parser):
                path.append(words.pop(0))
                parser = subparsers(parser)[path[-1]]
            if not path:
                continue
            flags = flags_in(body)
            if path[0] == "iwara":  # added by run_udl_json_with_input
                flags |= flags_in(helpers["append_proxy_ua_args"])
            # iwara_browse gets the last word from the page and checks it against a list
            last = {w: p for w, p in subparsers(parser).items() if f'"{w}"' in body}
            for word, command in last.items() or [("", parser)]:
                label = " ".join([f"{name}:", *path, word]).strip()
                found.append(pytest.param(command, flags, id=label))
    return found


def test_no_command_of_the_app_is_left_out():
    calls = r"\b(?:spawn_udl|run_udl_json|run_udl_json_with_input|run_bili_login_json)\("
    senders = {n for n, body in functions.items() if re.search(calls, body.split("{", 1)[1])}
    checked = {case.id.split(":")[0] for case in app_commands()} | {"udl_mcp_launch"}
    shared = {"run_udl_json", "run_udl_json_with_input", "run_bili_login_json"}
    assert senders - shared - checked == {"set_queue_status"}  # uses set_status_commands


@pytest.mark.parametrize(("parser", "flags"), app_commands())
def test_the_core_knows_every_flag_of_the_app(parser, flags):
    assert not subparsers(parser), "no complete command"
    assert flags <= set(parser._option_string_actions)


tools = {
    "append_gallerydl_args": (
        "--no-gallerydl --gallerydl-tool /t --gallerydl-cookies /c "
        "--gallerydl-option a=1 --gallerydl-option b=2 --gallerydl-archive"
    ),
    "append_ytdlp_args": (
        "--no-ytdlp --ytdlp-tool /t --ytdlp-cookies /c --ytdlp-format best "
        "--ytdlp-audio-only --ytdlp-audio-format mp3"
    ),
}
proxy = (
    "--proxy-mode custom --proxy http://127.0.0.1:9 --proxy-user u --user-agent x "
    "--request-handler urllib --impersonate chrome"
)
network = {
    "append_proxy_ua_args": proxy,
    "append_network_args": (
        f"{proxy} --speed-limit 1M --job-speed-limit 1M --aria2 --aria2-rpc http://127.0.0.1:9 "
        "--aria2-secret s --connections 8 --per-host-connections 8 --global-max-connections 24 "
        "--adaptive-concurrency --no-adaptive-concurrency --no-segmented --segmented-for-sites "
        "--external-downloader native --concurrent-fragments 1 --cdn-hosts h --prefer-cdn "
        "--custom-host h"
    ),
}


@pytest.mark.parametrize(("helper", "line"), [*tools.items(), *network.items()])
def test_the_lines_below_have_every_flag_of_the_app(helper, line):
    assert {w for w in line.split() if w.startswith("--")} == flags_in(helpers[helper])


@pytest.mark.parametrize("command", ["resolve", "probe"])
def test_a_link_is_checked_with_all_settings_of_the_app(command):
    line = " ".join([proxy, *tools.values()])
    args = cli._build_parser().parse_args([command, "http://127.0.0.1/a.mp4", *line.split()])
    assert args.gallerydl_option == ["a=1", "b=2"]
    assert (args.gallerydl_archive, args.ytdlp_format) == ("default", "best")


@pytest.fixture
def mega(monkeypatch):
    """`udl mega` as the app calls it, with a client that never connects."""
    file = SimpleNamespace(
        handle="H", parent=None, name="a.mp4", size=3, is_file=True, email="a@b.c"
    )
    client = SimpleNamespace(
        email="a@b.c",
        get_public_file=lambda *_a: file,
        list_public_folder=lambda *_a, **_k: [file],
        list_cloud_drive=lambda: [file],
        close=lambda: None,
    )
    started = {"url": "http://127.0.0.1:1/t", "token": "t", "name": "a.mp4", "size": 3}
    server = SimpleNamespace(stop=lambda: None)
    monkeypatch.setattr(api, "mega_client", lambda: client)
    monkeypatch.setattr(api, "build_folder_paths", lambda nodes: {n.handle: n.name for n in nodes})
    monkeypatch.setattr(auth, "load_session", lambda: client)
    monkeypatch.setattr(
        stream, "start_stream_for_link", lambda _url: {**started, "handle": "H", "server": server}
    )
    monkeypatch.setattr("udl.cli_mega.threading_event_wait", lambda: None)
    applied = []
    monkeypatch.setattr(cli, "configure_network", applied.append)

    def run(capsys, *args):
        code = cli.main(["mega", *args, *network["append_network_args"].split()])
        assert applied[0].proxy_url == "http://127.0.0.1:9"
        return code, json.loads(capsys.readouterr().out)

    return run


@pytest.mark.parametrize(
    ("link", "kind"),
    [
        (["https://mega.nz/folder/AAAAAAAA#BBBBBBBBBBBBBBBBBBBBBB"], "folder"),
        (["https://mega.nz/file/AAAAAAAA#" + "B" * 43], "file"),
        ([], "cloud"),
    ],
)
def test_mega_page_gets_its_file_list(mega, capsys, link, kind):
    code, reply = mega(capsys, "browse", "--json", *link)
    assert (code, reply["kind"]) == (0, kind)
    assert [n["path"] for n in reply["tree"]] == ["a.mp4"]


def test_mega_page_gets_its_preview(mega, capsys):
    link = "https://mega.nz/file/AAAAAAAA#" + "B" * 43
    code, reply = mega(capsys, "stream", link, "--json", "--wait")
    assert (code, reply["url"]) == (0, "http://127.0.0.1:1/t")
