"""Deezer public API: album and track details, covers, previews.

Checked live on 2026-11-05:
- /editorial/{id}/releases and /chart/{id}/albums returned empty lists from a UK
  home connection. /editorial/{id}/selection works, but with no release_date, so
  each entry needs an /album lookup. MusicBrainz is therefore the main pool.
- /search/album is fuzzy: artist:"Wet Leg" returned a compilation by someone else.
  Never trust a result without matches_release().
- Preview URLs are signed and last about 15 minutes, so fetch them when rendering.
- Errors come back as HTTP 200 with an "error" object. Code 4 is the rate limit.
"""
from __future__ import annotations

import re
import unicodedata

from .client import ThrottledClient

BASE = "https://api.deezer.com"
RATE_LIMIT_CODE = 4
NOT_FOUND_CODE = 800
VERSION_TAG = re.compile(r"[\(\[][^\)\]]*(feat|ft\.|with |edit|remaster|deluxe|version|mix\b|single|\bep\b)[^\)\]]*[\)\]]", re.I)


class DeezerError(RuntimeError):
    pass


def normalise(text: str) -> str:
    """For comparing names across catalogues: no accents, case, punctuation or version tags."""
    text = VERSION_TAG.sub(" ", text)
    text = re.sub(r"\s+-\s+(single|ep)\s*$", " ", text, flags=re.I)
    text = re.sub(r"\s+(feat\.?|ft\.?)\s.*$", " ", text, flags=re.I)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold().replace("&", " and ")
    words = re.sub(r"[^\w\s]", " ", text).split()
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def matches_release(album: dict, artist: str, title: str) -> bool:
    """Exact match on normalised artist and title, so a fuzzy search can't pick the wrong release."""
    album_artist = (album.get("artist") or {}).get("name", "")
    return normalise(album_artist) == normalise(artist) and normalise(album.get("title", "")) == normalise(title)


class Deezer:
    def __init__(self, client: ThrottledClient | None = None):
        # Deezer allows 50 requests per 5 seconds; stay comfortably under.
        self.client = client or ThrottledClient(0.15)

    def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(4):
            data = self.client.get_json(BASE + path, params)
            error = data.get("error") if isinstance(data, dict) else None
            if not error:
                return data
            if error.get("code") == RATE_LIMIT_CODE and attempt < 3:
                self.client.sleep(5 * (attempt + 1))
                continue
            raise DeezerError(f"{path}: {error.get('message')} (code {error.get('code')})")
        raise DeezerError(f"{path}: still rate limited")

    def editorial_album_ids(self, genre_id: int) -> tuple[list[int], dict]:
        """Album ids from Deezer's lists for a genre, plus how many each endpoint gave."""
        ids, counts = [], {}
        for name, path, params in (("releases", f"/editorial/{genre_id}/releases", {"limit": 100}),
                                   ("selection", f"/editorial/{genre_id}/selection", None),
                                   ("chart", f"/chart/{genre_id}/albums", {"limit": 100})):
            rows = self._get(path, params).get("data", [])
            counts[name] = len(rows)
            ids += [a["id"] for a in rows if "id" in a]
        return list(dict.fromkeys(ids)), counts

    def album(self, album_id: int) -> dict:
        return self._get(f"/album/{album_id}")

    def track(self, track_id: int) -> dict:
        return self._get(f"/track/{track_id}")

    def find_album(self, artist: str, title: str) -> dict | None:
        safe = lambda s: s.replace('"', " ")
        query = f'artist:"{safe(artist)}" album:"{safe(title)}"'
        rows = self._get("/search/album", {"q": query, "limit": 10}).get("data", [])
        for album in rows:
            if matches_release(album, artist, title):
                return album
        return None
