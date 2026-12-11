"""Filtering and scoring. Pure functions, so they can be tested without any network."""
from __future__ import annotations

from datetime import date

TYPE_SCORE = {"single": 3.0, "ep": 3.0, "album": 2.0, "compile": 0.0}
GENRE_REPEAT_PENALTY = 0.75
FAN_PENALTY = 1.5


def pick_track(album: dict) -> dict | None:
    """Singles: the first playable track. Albums and EPs: highest rank, else the first playable."""
    tracks = [t for t in (album.get("tracks") or {}).get("data", []) if t.get("preview") and t.get("readable", True)]
    if not tracks:
        return None
    if album.get("record_type") == "single" or not any(t.get("rank") for t in tracks):
        return tracks[0]
    return max(tracks, key=lambda t: t.get("rank") or 0)


def filter_reason(c: dict, start: date, end: date, recent_artists: set[str]) -> str | None:
    """Why a candidate can't run, or None if it can."""
    release = c.get("release_date")
    try:
        if not release or not start <= date.fromisoformat(release) <= end:
            return f"released {release}, outside {start} to {end}"
    except ValueError:
        return f"bad release date {release}"
    if not c.get("cover_url"):
        return "no cover"
    if not c.get("track_id"):
        return "no playable preview"
    if c["artist"].casefold() in recent_artists:
        return "artist featured recently"
    return None


def score(c: dict, end: date, window_days: int, max_fans: int | None) -> float:
    total = TYPE_SCORE.get(c.get("record_type"), 1.0)
    age = (end - date.fromisoformat(c["release_date"])).days
    total += 2.0 * max(0.0, 1 - age / max(window_days, 1))
    if max_fans:
        total -= FAN_PENALTY * min(1.0, (c.get("fans") or 0) / max_fans)
    return total


def select_picks(candidates: list[dict], start: date, end: date, window_days: int, recent_artists: set[str],
                 max_picks: int, max_fans: int | None = None) -> tuple[list[dict], list[dict]]:
    """Returns (picks, rejected). Rejected rows gain a "reason". Greedy, so genres stay varied."""
    eligible, rejected = [], []
    for c in candidates:
        reason = filter_reason(c, start, end, recent_artists)
        if reason:
            rejected.append({**c, "reason": reason})
        else:
            eligible.append({**c, "score": score(c, end, window_days, max_fans)})
    eligible.sort(key=lambda c: (-c["score"], c["album_id"]))

    picks, artists, genres = [], set(), {}
    remaining = list(eligible)
    while remaining and len(picks) < max_picks:
        def adjusted(c):
            return c["score"] - GENRE_REPEAT_PENALTY * sum(genres.get(g, 0) for g in c.get("genres", []))
        best = max(remaining, key=lambda c: (adjusted(c), -c["album_id"]))
        remaining.remove(best)
        key = best["artist"].casefold()
        if key in artists:
            rejected.append({**best, "reason": "another release by this artist was picked"})
            continue
        artists.add(key)
        for g in best.get("genres", []):
            genres[g] = genres.get(g, 0) + 1
        picks.append(best)
    rejected += [{**c, "reason": "scored below the cut"} for c in remaining]
    return picks, rejected
