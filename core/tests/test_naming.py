"""name templates produce safe, complete paths."""

from __future__ import annotations

import pytest

from udl.metadata import item_metadata
from udl.naming import (
    preview_template,
    render_template,
    resolve_output_path,
    sanitize_component,
    sanitize_relative_path,
)


def meta(**kwargs):
    return item_metadata(site="site", **kwargs)


def output(tmp_path, template, *, original="a.mp4", conflict="rename", **fields):
    return resolve_output_path(
        tmp_path,
        original_name=original,
        metadata=meta(**fields),
        template=template,
        on_conflict=conflict,
    ).relative


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('a<b>:"c"|?*', "a_b___c____"),
        ("CON", "_CON"),
        ("nul.txt", "_nul.txt"),
        (" name. ", "name"),
        ("...", "unnamed"),
        ("a\nb", "a_b"),
    ],
)
def test_unsafe_names(raw, expected):
    assert sanitize_component(raw) == expected


def test_long_names_keep_their_extension():
    name = sanitize_component("x" * 500 + ".mp4")
    assert len(name) == 200 and name.endswith(".mp4")


def test_paths_cannot_leave_the_output_folder(tmp_path):
    assert sanitize_relative_path("../../etc/./passwd") == "etc/passwd"
    assert output(tmp_path, "{author}/{title}.{ext}", author="..", title="../../x") == "_.._x.mp4"


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{author}/{title}.{ext}", "A/T.mp4"),
        ("%(author)s/%(title)s.%(ext)s", "A/T.mp4"),
        ("{date:%Y-%m}/{title}.{ext}", "2026-12/T.mp4"),
        ("{date>%Y}/{title}.{ext}", "2026/T.mp4"),
        ("{collection|misc}/{title}.{ext}", "misc/T.mp4"),
        ("{collection,author}/{title}.{ext}", "A/T.mp4"),
        ("{collection}/{title}.{ext}", "T.mp4"),
    ],
)
def test_template_forms(template, expected):
    fields = meta(title="T", author="A", upload_date="2026-12-23")
    assert render_template(template, fields, original_name="a.mp4") == expected


@pytest.mark.parametrize("template", ["{title}.{ext}", "%(title)s.%(ext)s"])
def test_braces_inside_a_title_are_kept(template):
    title = "{MMD} dance {id} %(author)s"
    assert render_template(template, meta(title=title), original_name="a.mp4") == title + ".mp4"


@pytest.mark.parametrize(
    ("template", "title", "expected"),
    [
        ("{title}", "plain", "plain.mp4"),
        ("{title}", "Episode 1.5", "Episode 1.5.mp4"),
        ("{title}", "Vol. 2 [v1.0]", "Vol. 2 [v1.0].mp4"),
        ("{title}", "clip.MP4", "clip.MP4"),
        ("{title}.{ext}", "Episode 1.5", "Episode 1.5.mp4"),
        ("{title}.mkv", "chosen by the template", "chosen by the template.mkv"),
    ],
)
def test_extension_is_not_lost(tmp_path, template, title, expected):
    assert output(tmp_path, template, title=title) == expected
    preview = preview_template(template, meta(title=title), original_name="a.mp4")
    assert preview["relative"] == expected


def test_conflicts(tmp_path):
    (tmp_path / "T.mp4").write_text("x")
    assert output(tmp_path, "{title}.{ext}", title="T") == "T (1).mp4"
    assert output(tmp_path, "{title}.{ext}", title="T", conflict="overwrite") == "T.mp4"
    with pytest.raises(FileExistsError):
        output(tmp_path, "{title}.{ext}", title="T", conflict="error")
