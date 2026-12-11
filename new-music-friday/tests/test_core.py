import io
from datetime import date

import pytest

from nmf.cli import make_output_safe
from nmf.config import friday_for, parse_env, release_window, update_env_file
from nmf.db import DB
from nmf.selection import filter_reason, pick_track, select_picks
from nmf.sources.deezer import matches_release, normalise
from nmf.sources.musicbrainz import MusicBrainz, classify_artist, in_window, keep_release

START, END = date(2026, 10, 30), date(2026, 11, 6)


def cand(album_id, artist="A", release="2026-11-06", kind="single", genres=("Pop",), fans=10, **kw):
    return {"album_id": album_id, "artist": artist, "release_date": release, "record_type": kind,
            "genres": list(genres), "fans": fans, "cover_url": "c", "track_id": album_id * 10,
            "title": f"T{album_id}", **kw}


# weeks and windows
@pytest.mark.parametrize("day,expected", [(date(2026, 11, 5), date(2026, 11, 6)), (date(2026, 11, 6), date(2026, 11, 6)),
                                          (date(2026, 11, 7), date(2026, 11, 13))])
def test_friday_for(day, expected):
    assert friday_for(day) == expected


def test_window_includes_last_friday():
    assert release_window(date(2026, 11, 6), 7) == (START, END)


@pytest.mark.parametrize("value,ok", [("2026-10-30", True), ("2026-11-06", True), ("2026-10-29", False),
                                      ("2026-11-07", False), ("2026", False), ("2026-11", False), (None, False)])
def test_in_window_rejects_partial_dates(value, ok):
    assert in_window(value, START, END) is ok


def test_release_filters():
    good = {"date": "2026-11-01", "release-group": {"id": "g", "primary-type": "EP"}}
    assert keep_release(good, START, END)
    assert not keep_release({**good, "release-group": {"primary-type": "EP", "secondary-types": ["Compilation"]}}, START, END)
    assert not keep_release({**good, "release-group": {"primary-type": "Other"}}, START, END)
    assert not keep_release({**good, "status": "Bootleg"}, START, END)
    assert not keep_release({**good, "date": "2026"}, START, END)
    assert keep_release({**good, "date": "2026", "release-events": [{"date": "2026-11-02"}]}, START, END)


class SearchMB(MusicBrainz):
    """Fake search: a query's count depends on how far it has been narrowed."""

    def __init__(self, counts):
        self.counts, self.queries, self.truncated, self.db = counts, [], 0, None

    def _get(self, path, params):
        query = params["query"]
        self.queries.append((query, params.get("offset")))
        count = next((n for term, n in self.counts if term in query), 0)
        if params["limit"] == 1:
            return {"count": count}
        row = {"title": query, "date": "2026-11-01", "artist-credit": [],
               "release-group": {"id": f"{query}|{params['offset']}", "primary-type": "Single"}}
        return {"releases": [row]}


def test_oversized_search_is_split_until_it_fits():
    mb = SearchMB([("tracks:", 150), ("country:XW", 900), ("country:GB", 120)])
    rows = list(mb.release_groups(START, END))
    assert not mb.truncated
    assert rows
    assert all(o is None or o + 100 <= 500 for _, o in mb.queries)
    assert any("country:GB" in q and "primarytype" not in q and o == 100 for q, o in mb.queries)
    assert any("country:XW" in q and "tracks:[7 TO 9]" in q for q, _ in mb.queries)


def test_search_still_over_cap_is_reported_not_hidden():
    mb = SearchMB([("country:XW", 900), ("country:GB", 0)])
    list(mb.release_groups(START, END))
    assert mb.truncated > 0
    assert all(o is None or o + 100 <= 500 for _, o in mb.queries)


def test_one_row_per_release_group():
    class Same(SearchMB):
        def _get(self, path, params):
            if params["limit"] == 1:
                return {"count": 1}
            return {"releases": [{"title": "T", "date": "2026-11-01", "release-group": {"id": "same", "primary-type": "EP"}}]}
    assert len(list(Same([]).release_groups(START, END))) == 1


# UK resolution
NO_LOOKUP = lambda area_id: pytest.fail("should not need an area lookup")


def test_country_code_decides():
    assert classify_artist({"country": "GB"}, NO_LOOKUP) == "uk"
    assert classify_artist({"country": "US", "begin-area": {"name": "England"}}, NO_LOOKUP) == "not_uk"


@pytest.mark.parametrize("name", ["Scotland", "Wales", "Northern Ireland", "England", "United Kingdom"])
def test_home_nations(name):
    assert classify_artist({"area": {"id": "x", "name": name}}, NO_LOOKUP) == "uk"


def test_iso_subdivision_code():
    assert classify_artist({"begin-area": {"id": "x", "name": "Fife", "iso-3166-2-codes": ["GB-FIF"]}}, NO_LOOKUP) == "uk"


def test_city_walks_up_and_same_named_city_differs():
    lookups = {"glasgow": True, "london-ontario": False}
    assert classify_artist({"begin-area": {"id": "glasgow", "name": "Glasgow"}}, lookups.get) == "uk"
    assert classify_artist({"begin-area": {"id": "london-ontario", "name": "London"}}, lookups.get) == "not_uk"


def test_area_walk_uses_real_musicbrainz_shape():
    areas = {
        "glasgow": {"name": "Glasgow", "relations": [
            {"type": "part of", "direction": "backward", "area": {"id": "scot"}},
            {"type": "part of", "direction": "forward", "area": {"id": "partick"}}]},
        "scot": {"name": "Scotland", "iso-3166-2-codes": ["GB-SCT"]},
    }

    class AreaMB(MusicBrainz):
        def __init__(self):
            self.db = None

        def _get(self, path, params):
            return areas[path.split("/")[1]]

    assert AreaMB().area_is_uk("glasgow") is True


def test_no_information_is_unknown():
    assert classify_artist({}, NO_LOOKUP) == "unknown"
    assert classify_artist({"area": {"id": "x", "name": "Atlantis"}}, lambda a: None) == "unknown"


class FakeMB(MusicBrainz):
    def __init__(self, artists, credited=()):
        self.artists, self.credited = artists, set(credited)

    def search_artists(self, name):
        return self.artists

    def artist_ids_with_release(self, name, title):
        return self.credited


def test_same_name_artists_need_the_release_to_tell_apart():
    a, b = {"id": "a"}, {"id": "b"}
    assert FakeMB([a]).choose_artist("X", "Y") == a
    assert FakeMB([a, b], ["b"]).choose_artist("X", "Y") == b
    assert FakeMB([a, b]).choose_artist("X", "Y") is None
    assert FakeMB([]).choose_artist("X", "Y") is None


def test_mb_refuses_placeholder_user_agent():
    with pytest.raises(ValueError):
        MusicBrainz("URB-NewMusicFriday/1.0 (replace-with-urb-contact@example.org)")


# Deezer matching: the live search returned a stranger's compilation for "Wet Leg"
def test_fuzzy_search_results_are_rejected():
    stranger = {"title": "Miami Music Week 2018", "artist": {"name": "Alberto Dimeo"}}
    assert not matches_release(stranger, "Wet Leg", "Moisturizer")


@pytest.mark.parametrize("a,b", [("Beyoncé", "Beyonce"), ("The Beatles", "Beatles"), ("Song (feat. X)", "Song"),
                                 ("Song - Single", "Song"), ("Song (Radio Edit)", "Song"), ("Rock & Roll", "Rock and Roll")])
def test_normalise_equal(a, b):
    assert normalise(a) == normalise(b)


def test_normalise_keeps_real_differences():
    assert normalise("Song (Part 2)") != normalise("Song")


# selection
def test_pick_track():
    single = {"record_type": "single", "tracks": {"data": [{"id": 1, "preview": "p", "rank": 1}, {"id": 2, "preview": "p", "rank": 9}]}}
    assert pick_track(single)["id"] == 1
    album = {**single, "record_type": "album"}
    assert pick_track(album)["id"] == 2
    no_rank = {"record_type": "album", "tracks": {"data": [{"id": 1, "preview": "p"}, {"id": 2, "preview": "p"}]}}
    assert pick_track(no_rank)["id"] == 1
    assert pick_track({"record_type": "album", "tracks": {"data": [{"id": 1, "preview": ""}]}}) is None


@pytest.mark.parametrize("change,fragment", [({"release_date": "2026-01-01"}, "outside"), ({"release_date": None}, "outside"),
                                             ({"cover_url": None}, "cover"), ({"track_id": None}, "preview"),
                                             ({"artist": "Recent"}, "recently")])
def test_filter_reasons(change, fragment):
    assert fragment in filter_reason({**cand(1), **change}, START, END, {"recent"})


def test_singles_and_new_releases_score_higher():
    picks, _ = select_picks([cand(1, "A", "2026-10-30", "album"), cand(2, "B", "2026-11-06", "single")], START, END, 7, set(), 1)
    assert picks[0]["album_id"] == 2


def test_one_release_per_artist_and_max_picks():
    picks, rejected = select_picks([cand(1, "A"), cand(2, "a"), cand(3, "B", genres=["Rock"]), cand(4, "C", genres=["Jazz"])],
                                   START, END, 7, set(), 2)
    assert len(picks) == 2
    assert len({p["artist"].casefold() for p in picks}) == 2
    assert rejected


def test_genres_are_varied():
    pool = [cand(1, "A", genres=["Pop"]), cand(2, "B", genres=["Pop"]), cand(3, "C", "2026-11-05", genres=["Rock"])]
    picks, _ = select_picks(pool, START, END, 7, set(), 2)
    assert {p["genres"][0] for p in picks} == {"Pop", "Rock"}


def test_max_fans_is_a_mild_penalty():
    pool = [cand(1, "Star", fans=10_000_000), cand(2, "New", fans=100)]
    picks, _ = select_picks(pool, START, END, 7, set(), 1, max_fans=100_000)
    assert picks[0]["artist"] == "New"


def test_too_few_are_not_padded():
    picks, rejected = select_picks([cand(1), {**cand(2, "B"), "track_id": None}], START, END, 7, set(), 7)
    assert len(picks) == 1 and len(rejected) == 1


# state
def test_recent_artists_only_counts_what_went_out_in_range():
    db = DB(":memory:")
    db.set_post("2026-10-30", 1, "Posted", "published")
    db.set_post("2026-10-30", 2, "Maybe", "publishing")
    db.set_post("2026-10-30", 3, "Failed", "failed")
    db.set_post("2026-01-02", 4, "Old", "published")
    assert db.recently_posted_artists("2026-11-06", 8) == {"posted", "maybe"}


def test_reselecting_keeps_published_picks():
    db = DB(":memory:")
    db.save_picks("w", [cand(1, "A"), cand(2, "B")])
    db.set_post("w", 1, "A", "published")
    db.save_picks("w", [cand(3, "C")])
    assert {p["album_id"] for p in db.picks("w")} == {1, 3}


def test_approval():
    db = DB(":memory:")
    db.save_picks("w", [cand(1, "A"), cand(2, "B")])
    assert db.picks("w", approved_only=True) == []
    db.set_approved("w", [2])
    assert [p["album_id"] for p in db.picks("w", approved_only=True)] == [2]


def test_reselecting_keeps_approval_of_picks_that_stay():
    db = DB(":memory:")
    db.save_picks("w", [cand(1, "A"), cand(2, "B")])
    db.set_approved("w", [1])
    db.save_picks("w", [cand(1, "A"), cand(3, "C")])
    assert [p["album_id"] for p in db.picks("w", approved_only=True)] == [1]


def test_unresolved_artist_cache_expires_sooner():
    db = DB(":memory:")
    db.cache_artist("k", "unknown")
    db.conn.execute("UPDATE artist_country_cache SET checked_at='2020-01-01T00:00:00+00:00'")
    assert db.cached_artist("k") is None


def test_unusual_artist_names_can_always_be_printed():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252")
    make_output_safe(stream)
    print("⟡ \U0001d64f artist", file=stream)
    stream.flush()
    assert "artist" in raw.getvalue().decode("utf-8")


# env handling
def test_env_update_changes_only_one_key(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# note\nIG_ACCESS_TOKEN=old\nOTHER=1\n", encoding="utf-8")
    update_env_file(path, "IG_ACCESS_TOKEN", "new")
    assert parse_env(path.read_text(encoding="utf-8")) == {"IG_ACCESS_TOKEN": "new", "OTHER": "1"}
    assert "# note" in path.read_text(encoding="utf-8")
