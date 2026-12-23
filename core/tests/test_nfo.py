"""NFO fields use the formats Kodi and Jellyfin can read."""

from __future__ import annotations

import xml.etree.ElementTree as et

import pytest

from udl.metadata import item_metadata
from udl.postprocess.nfo import build_nfo_xml


def nfo(**fields):
    return et.fromstring(build_nfo_xml(item_metadata(site="x", item_id="1", title="t", **fields)))


@pytest.mark.parametrize(
    ("raw", "premiered", "year"),
    [
        ("2025-11-02T03:04:05.000Z", "2025-11-02", "2025"),
        ("2025-11-02 03:04:05", "2025-11-02", "2025"),
        ("20251102", "2025-11-02", "2025"),
        ("2025", None, "2025"),
        ("unknown", None, None),
    ],
)
def test_dates(raw, premiered, year):
    root = nfo(upload_date=raw)
    assert (root.findtext("premiered"), root.findtext("year")) == (premiered, year)


def test_numeric_score_is_a_rating():
    root = nfo(extra={"rating": "9.7"})
    assert (root.findtext("rating"), root.findtext("mpaa")) == ("9.7", None)


def test_content_rating_is_not_a_score():
    root = nfo(extra={"rating": "ecchi"})
    assert root.findtext("mpaa") == "ecchi"
    assert root.find("rating") is None
    assert root.find("userrating") is None
