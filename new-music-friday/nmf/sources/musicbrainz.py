"""MusicBrainz: artist nationality, and the main pool of new releases.

Checked live on 2026-11-05:
- Any date query also matches releases dated only "2026", which swamp the results,
  so exact dates have to be filtered on our side.
- Search refuses to go past 500 results (offset + limit), so a large query has to
  be split up. Release-group search has no useful way to do that and came back
  almost entirely year-only, so this searches releases, which have a country field.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta

from .client import ThrottledClient
from .deezer import normalise

log = logging.getLogger(__name__)

BASE = "https://musicbrainz.org/ws/2"
VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"
UNKNOWN_ARTIST = "125ec42a-7229-4250-afc5-e057484327fe"
SKIP_ARTISTS = {VARIOUS_ARTISTS, UNKNOWN_ARTIST}
SKIP_SECONDARY = {"Compilation", "DJ-mix", "Live", "Soundtrack", "Spokenword", "Interview", "Audiobook",
                  "Audio drama", "Field recording", "Demo"}
UK_ISO_CODES = {"GB", "GB-ENG", "GB-SCT", "GB-WLS", "GB-NIR", "XUK"}
UK_AREA_NAMES = {"united kingdom", "england", "scotland", "wales", "northern ireland"}
MAX_AREA_WALK = 8
PAGE = 100
SEARCH_CAP = 500
RELEASE_COUNTRIES = ("GB", "XW")  # released in the UK, or worldwide (most digital releases)
TRACK_BUCKETS = ("1", "2", "3", "4", "5", "6", "[7 TO 9]", "[10 TO 12]", "[13 TO 999]")


def in_window(date_str: str | None, start: date, end: date) -> bool:
    """False for partial dates such as "2026" or "2026-11"."""
    if not date_str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        return False
    try:
        return start <= date.fromisoformat(date_str) <= end
    except ValueError:
        return False


def release_date_in_window(release: dict, start: date, end: date) -> str | None:
    """The exact date that puts a release in the window, from its date or release events."""
    dates = [release.get("date")] + [e.get("date") for e in release.get("release-events") or []]
    return next((d for d in dates if in_window(d, start, end)), None)


def keep_release(release: dict, start: date, end: date) -> bool:
    if not release_date_in_window(release, start, end):
        return False
    if release.get("status") not in (None, "Official"):
        return False
    group = release.get("release-group") or {}
    if group.get("primary-type") not in ("Album", "Single", "EP"):
        return False
    return not (set(group.get("secondary-types") or []) & SKIP_SECONDARY)


def area_is_uk_direct(area: dict | None) -> bool | None:
    """True or False if the area alone settles it, None if the hierarchy must be walked."""
    if not area:
        return None
    codes = set(area.get("iso-3166-1-codes") or []) | set(area.get("iso-3166-2-codes") or [])
    if codes & UK_ISO_CODES or any(c.startswith("GB-") for c in codes):
        return True
    if area.get("name", "").casefold() in UK_AREA_NAMES:
        return True
    if area.get("iso-3166-1-codes"):  # a different country
        return False
    return None


def classify_artist(artist: dict, area_lookup) -> str:
    """Returns "uk", "not_uk" or "unknown". area_lookup(area_id) -> bool | None walks the hierarchy.

    The country code decides if there is one. Otherwise the current area is
    checked before the begin area, because the first that settles it wins.
    """
    country = artist.get("country")
    if country == "GB":
        return "uk"
    if country:
        return "not_uk"
    for key in ("area", "begin-area", "begin_area"):
        area = artist.get(key)
        if not area:
            continue
        direct = area_is_uk_direct(area)
        if direct is None and area.get("id"):
            direct = area_lookup(area["id"])
        if direct is True:
            return "uk"
        if direct is False:
            return "not_uk"
    return "unknown"


def primary_artist(rg: dict) -> dict | None:
    credits = rg.get("artist-credit") or []
    return credits[0].get("artist") if credits else None


class MusicBrainz:
    def __init__(self, user_agent: str, client: ThrottledClient | None = None, db=None):
        if not user_agent or "example.org" in user_agent:
            raise ValueError("Set MB_USER_AGENT in .env with a real contact, or MusicBrainz will block requests")
        self.client = client or ThrottledClient(1.1, headers={"User-Agent": user_agent, "Accept": "application/json"})
        self.db = db
        self.truncated = 0

    def _get(self, path: str, params: dict) -> dict:
        return self.client.get_json(f"{BASE}/{path}", {**params, "fmt": "json"})

    def _search_releases(self, query: str, splits: list[list[str]]):
        """Every result of a query, splitting it further whenever it's over the search cap."""
        count = self._get("release", {"query": query, "limit": 1}).get("count", 0)
        if count > SEARCH_CAP and splits:
            for term in splits[0]:
                yield from self._search_releases(f"{query} AND {term}", splits[1:])
            return
        if count > SEARCH_CAP:
            self.truncated += count - SEARCH_CAP
            log.warning("MusicBrainz query still over the cap, missing %s rows: %s", count - SEARCH_CAP, query)
        for offset in range(0, min(count, SEARCH_CAP), PAGE):
            yield from self._get("release", {"query": query, "limit": PAGE, "offset": offset}).get("releases", [])

    def release_groups(self, start: date, end: date):
        """Releases in the window, one per release group, in release-group shape."""
        self.truncated = 0
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        splits = [[f"primarytype:{t}" for t in ("album", "single", "ep")],
                  [f"tracks:{b}" for b in TRACK_BUCKETS],
                  [f"date:{d}" for d in days]]
        seen = set()
        for country in RELEASE_COUNTRIES:
            query = f"date:[{start} TO {end}] AND country:{country}"
            for release in self._search_releases(query, splits):
                group = release.get("release-group") or {}
                if group.get("id") in seen or not keep_release(release, start, end):
                    continue
                seen.add(group.get("id"))
                yield {"id": group.get("id"), "title": release.get("title", ""),
                       "artist-credit": release.get("artist-credit"),
                       "first-release-date": release_date_in_window(release, start, end)}

    def lookup_artist(self, mbid: str) -> dict:
        return self._get(f"artist/{mbid}", {})

    def search_artists(self, name: str) -> list[dict]:
        escaped = name.replace("\\", " ").replace('"', " ")
        rows = self._get("artist", {"query": f'artist:"{escaped}"', "limit": 10}).get("artists", [])
        return [a for a in rows if normalise(a.get("name", "")) == normalise(name)]

    def artist_ids_with_release(self, name: str, title: str) -> set[str]:
        clean = lambda s: s.replace("\\", " ").replace('"', " ")
        query = f'artist:"{clean(name)}" AND releasegroup:"{clean(title)}"'
        rows = self._get("release-group", {"query": query, "limit": 10}).get("release-groups", [])
        ids = set()
        for rg in rows:
            if normalise(rg.get("title", "")) == normalise(title):
                ids |= {c["artist"]["id"] for c in rg.get("artist-credit", []) if c.get("artist")}
        return ids

    def area_is_uk(self, area_id: str) -> bool | None:
        """Walk "part of" relations up from a city or region until a country is reached."""
        seen = []
        current = area_id
        result = None
        for _ in range(MAX_AREA_WALK):
            if self.db:
                cached = self.db.cached_area(current)
                if cached is not None:
                    result = cached
                    break
            area = self._get(f"area/{current}", {"inc": "area-rels"})
            seen.append(current)
            direct = area_is_uk_direct(area)
            if direct is not None:
                result = direct
                break
            parent = next((r["area"]["id"] for r in area.get("relations", [])
                           if r.get("type") == "part of" and r.get("direction") == "backward" and r.get("area")), None)
            if not parent:
                break
            current = parent
        if self.db and result is not None:
            for a in seen:
                self.db.cache_area(a, result)
        return result

    def choose_artist(self, name: str, title: str) -> dict | None:
        """Pick the right same-named artist, or None if it can't be told which it is."""
        matches = self.search_artists(name)
        if not matches:
            return None
        if len(matches) == 1:
            return matches[0]
        ids = self.artist_ids_with_release(name, title)
        credited = [a for a in matches if a["id"] in ids]
        return credited[0] if len(credited) == 1 else None
