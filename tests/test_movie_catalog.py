"""Offline checks for discovery metadata and stable live-feed ordering."""
import re

from modules.movies.catalog import balanced_titles, curated_titles
from modules.movies.service import TitleItem, filter_titles, make_slug


def test_catalog_has_fresh_identifiable_titles_in_every_era():
    titles = curated_titles()
    again = curated_titles()
    assert titles == again and titles is not again
    assert all(a is not b for a, b in zip(titles, again))
    assert len({item.slug for item in titles}) == len(titles)
    for item in titles:
        assert re.fullmatch(r"tt\d{7,8}", item.imdb_id)
        assert item.slug == make_slug(imdb_id=item.imdb_id)
        assert item.title_en and item.title_fa and item.genres
        assert item.runtime_minutes > 0 and item.status in {"ongoing", "finished"}
        assert not item.sources
        assert TitleItem.from_cache_dict(item.to_cache_dict()) == item
    for kind in ("فیلم", "سریال", "انیمه"):
        years = [int(item.year) for item in titles if item.kind == kind]
        assert sum(year < 2010 for year in years) >= 10
        assert sum(2010 <= year <= 2020 for year in years) >= 5
        assert set(range(2021, 2027)) <= set(years)
        assert sum(year >= 2021 for year in years) >= 10


def test_catalog_supports_combined_detail_filters():
    titles = curated_titles()
    crime = filter_titles(titles, kind="series", genre="crime", min_rating=9, status="finished")
    assert any(item.imdb_id == "tt0903747" and sum(item.seasons) == 62 for item in crime)
    short = filter_titles(titles, kind="anime", anime_attr="short", runtime="short")
    assert any(item.title_en == "Erased" for item in short)
    iranian = filter_titles(titles, genre="iranian", kind="movie", runtime="long")
    assert {"A Separation", "Children of Heaven"} <= {item.title_en for item in iranian}


def test_balancing_preserves_live_rank_across_boundaries_and_unknowns():
    def title(key, year, kind="فیلم"):
        return TitleItem(key, key, key, year=year, kind=kind)

    live = [
        title("missing", ""), title("mid1", "2010"), title("mid2", "2020"),
        title("first", "2021"), title("second", "2025"), title("old", "2009"),
        title("other", "2022", "نامشخص"), title("future", "2999"), title("bad", "????"),
        title("show", "۲۰۲۲", "سریال"), title("classic", "1990–1995", "سریال"),
        title("anime", "2023", "انیمه"), title("early", "1998", "انیمه"),
    ]
    result = balanced_titles(iter(live))
    assert {item.slug for item in result[:6]} == {"first", "old", "show", "classic", "anime", "early"}
    assert [item.slug for item in result[6:]] == [
        "mid1", "missing", "second", "mid2", "other", "future", "bad",
    ]
    assert balanced_titles(result) == result
    assert balanced_titles([]) == []
    assert balanced_titles([live[0], live[0]]) == [live[0], live[0]]
