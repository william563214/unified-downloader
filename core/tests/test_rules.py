"""classification rules: which rule wins, what matches, and lossless export."""

from __future__ import annotations

import pytest

from udl.metadata import item_metadata
from udl.rules import (
    apply_rules,
    classify_paths,
    default_extension_rules,
    flatten_rules,
    import_download_classify_export,
    parse_classification_config,
    to_download_classify_export,
)


def decide(config, name="a.pdf", **fields):
    size = fields.pop("size", None)
    url = fields.pop("url", None)
    meta = item_metadata(site=fields.pop("site", "direct"), **fields)
    return apply_rules(
        parse_classification_config(config),
        meta,
        original_name=name,
        size=size,
        source_url=url,
    )


def custom(match, folder="F", **extra):
    return {"rules": [{"match": match, "action": {"type": "folder", "folder": folder}, **extra}]}


def test_site_then_custom_then_extension():
    config = {
        "extension_rules": default_extension_rules(),
        **custom({"title_regex": "report"}, "Custom"),
        "site_rules": [{"host": "example.com", "target_folder": "Site"}],
    }
    assert decide(config, title="report", url="https://cdn.example.com/a").folder == "Site"
    assert decide(config, title="report", url="https://other.net/a").folder == "Custom"
    assert decide(config, title="x", url="https://notexample.com/a").folder == "Documents"
    assert not decide(config, name="a.unknown", title="x").matched


def test_priority_overrides_layer_and_disabled_rules_are_ignored():
    config = {
        **custom({"extensions": ["pdf"]}, "First", priority=1),
        "site_rules": [{"host": "example.com", "target_folder": "Site"}],
    }
    assert decide(config, url="https://example.com/a").folder == "First"
    config["rules"][0]["enabled"] = False
    assert decide(config, url="https://example.com/a").folder == "Site"


@pytest.mark.parametrize(
    "config",
    [
        {"site_rules": [{"host": "", "target_folder": "S"}]},
        {"extension_rules": [{"extension": "", "target_folder": "E"}]},
        custom({}),
        custom({"site": "", "hosts": [], "match_target": "either"}),
    ],
)
def test_blank_rules_match_nothing(config):
    assert not decide(config, url="https://example.com/a").matched


def test_catch_all_is_explicit():
    assert decide(custom({"filename": ["*"]})).matched


@pytest.mark.parametrize(
    ("match", "fields", "expected"),
    [
        ({"site": "iwara", "duration_min": 600}, {"site": "iwara", "duration": 700}, True),
        ({"site": "iwara", "duration_min": 600}, {"site": "iwara", "duration": 60}, False),
        ({"site": "iwara", "duration_min": 600}, {"site": "iwara"}, False),
        ({"author": "Alice"}, {"author": "alice"}, True),
        ({"tags_all": ["a", "b"]}, {"tags": ["A"]}, False),
        ({"tags_any": ["a", "b"]}, {"tags": ["A"]}, True),
        ({"size_max": 10}, {"size": 11}, False),
        ({"media_type": "document"}, {}, True),
        ({"title_regex": "["}, {"title": "["}, False),
        ({"hosts": ["*.example.com"]}, {"url": "https://example.com/a"}, True),
        ({"source_page": ["*example.com/post/*"]}, {"url": "https://example.com/post/1"}, True),
        ({"hosts": ["other.net"], "extensions": [".PDF"]}, {"url": "https://example.com/"}, True),
        ({"site": "iwara", "extensions": ["pdf"]}, {"site": "bunkr"}, False),
    ],
)
def test_conditions(match, fields, expected):
    assert decide(custom(match), **fields).matched is expected


def exported(*rules):
    return to_download_classify_export(rules=parse_classification_config({"rules": list(rules)}))


def test_export_keeps_every_condition_and_action():
    original = [
        {
            "id": "long",
            "name": "long",
            "match": {"site": "iwara", "duration_min": 600, "hosts": ["iwara.tv"]},
            "action": {"type": "folder", "folder": "Iwara/Long"},
        },
        {
            "id": "skip",
            "name": "skip",
            "match": {"title_regex": "sample"},
            "action": {"type": "skip"},
        },
    ]
    before = parse_classification_config({"rules": original})
    after = flatten_rules(**import_download_classify_export(exported(*original)))
    assert [r.to_dict() for r in after] == [r.to_dict() for r in before]


def test_edits_made_in_download_classify_win():
    data = exported(
        {
            "match": {"hosts": ["old.com"], "extensions": ["pdf"], "author": "A"},
            "action": {"type": "folder", "folder": "Old"},
        }
    )
    data["rules"][0].update(matchers={"site": ["new.com"]}, target_folder="New")
    rule = import_download_classify_export(data)["rules"][0]
    assert (rule.match.hosts, rule.match.extensions) == (["new.com"], [])
    assert (rule.match.author, rule.action.folder) == ("A", "New")


def test_plain_download_classify_rule():
    config = {"rules": [{"target_folder": "Ex", "matchers": {"site": ["example.com"]}}]}
    assert decide(config, url="https://example.com/a").folder == "Ex"
    assert not decide(config, url="https://other.net/a").matched


def test_moving_stays_inside_root_and_keeps_existing_files(tmp_path):
    (tmp_path / "Docs").mkdir()
    (tmp_path / "Docs" / "a.pdf").write_text("old")
    source = tmp_path / "a.pdf"
    source.write_text("new")
    rules = parse_classification_config(custom({"extensions": ["pdf"]}, "../../Docs"))
    moved = classify_paths([source], rules, root=tmp_path)
    assert moved[0]["to"] == str(tmp_path / "Docs" / "a (1).pdf")
    assert (tmp_path / "Docs" / "a.pdf").read_text() == "old"
