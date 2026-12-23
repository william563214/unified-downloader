import pytest

from udl.extractors.iwara_browse import iwara_browser


class fake_extractor:
    def __init__(self):
        self.calls = []

    def _get_json(self, url, params=None):
        self.calls.append((url.rsplit("/", 1)[-1], params))
        return {"results": [], "count": 0}


@pytest.fixture
def browser():
    fake = fake_extractor()
    return iwara_browser(extractor=fake), fake.calls


def test_listing_sends_date_parameter(browser):
    b, calls = browser
    b.tag("mmd", period="2025-03")
    b.tag("mmd", period="2025")
    b.tag("mmd")
    assert [c[1].get("date") for c in calls] == ["2025-03", "2025", None]


@pytest.mark.parametrize(
    ("period", "query"),
    [
        ("2025-03", "miku {date: [1740787200..1743465599]}"),
        ("2024-12", "miku {date: [1733011200..1735689599]}"),
        ("2024", "miku {date: [1704067200..1735689599]}"),
        (None, "miku"),
    ],
)
def test_search_puts_date_range_in_query(browser, period, query):
    b, calls = browser
    page = b.search("miku", period=period)
    assert calls[0][1]["query"] == query
    assert page.query == "miku"


@pytest.mark.parametrize(
    ("search_type", "rating", "period", "query"),
    [
        ("videos", "general", None, "miku {rating: general}"),
        ("videos", "ecchi", "2024", "miku {date: [1704067200..1735689599]} {rating: ecchi}"),
        ("videos", "all", None, "miku"),
        ("playlists", "general", None, "miku"),
    ],
)
def test_search_puts_rating_in_query(browser, search_type, rating, period, query):
    b, calls = browser
    b.search("miku", search_type=search_type, rating=rating, period=period)
    assert calls[0][1]["query"] == query
    assert "rating" not in calls[0][1]


@pytest.mark.parametrize("period", ["2024-13", "2024-3", "0000", "march"])
def test_bad_period_is_rejected_without_a_request(browser, period):
    b, calls = browser
    assert "invalid date" in b.tag("mmd", period=period).error
    assert "invalid date" in b.search("miku", period=period).error
    assert calls == []
