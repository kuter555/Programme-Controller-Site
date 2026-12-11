"""SQLite state. The posts table is what stops a re-run double-posting."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, week TEXT NOT NULL, command TEXT NOT NULL,
  started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL DEFAULT 'running', report TEXT
);
CREATE TABLE IF NOT EXISTS candidates (
  week TEXT NOT NULL, album_id INTEGER NOT NULL, artist TEXT NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY (week, album_id)
);
CREATE TABLE IF NOT EXISTS artist_country_cache (
  key TEXT PRIMARY KEY, status TEXT NOT NULL, mbid TEXT, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS area_cache (area_id TEXT PRIMARY KEY, is_uk INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS picks (
  week TEXT NOT NULL, position INTEGER NOT NULL, album_id INTEGER NOT NULL, track_id INTEGER NOT NULL,
  artist TEXT NOT NULL, title TEXT NOT NULL, data TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (week, album_id)
);
CREATE TABLE IF NOT EXISTS renders (
  week TEXT NOT NULL, album_id INTEGER NOT NULL, track_id INTEGER NOT NULL, mp4_path TEXT NOT NULL,
  preview_path TEXT NOT NULL, has_audio INTEGER NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (week, album_id)
);
CREATE TABLE IF NOT EXISTS posts (
  week TEXT NOT NULL, album_id INTEGER NOT NULL, artist TEXT NOT NULL,
  -- hosted -> publishing -> published | failed. "publishing" with no media id
  -- means the outcome is unknown, and must never be retried automatically.
  status TEXT NOT NULL, hosted_url TEXT, hosted_path TEXT, media_id TEXT, error TEXT, updated_at TEXT NOT NULL,
  PRIMARY KEY (week, album_id)
);
"""

POSITIVE_CACHE_DAYS = 365
UNRESOLVED_CACHE_DAYS = 7


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def _run(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        self.conn.commit()
        return cur

    # runs
    def start_run(self, week: str, command: str) -> int:
        return self._run("INSERT INTO runs (week, command, started_at) VALUES (?,?,?)",
                         (week, command, now_iso())).lastrowid

    def finish_run(self, run_id: int, status: str, report: str = "") -> None:
        self._run("UPDATE runs SET finished_at=?, status=?, report=? WHERE id=?",
                  (now_iso(), status, report, run_id))

    # artist cache
    def cached_artist(self, key: str) -> str | None:
        row = self.conn.execute("SELECT status, checked_at FROM artist_country_cache WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        days = UNRESOLVED_CACHE_DAYS if row["status"] == "unknown" else POSITIVE_CACHE_DAYS
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["checked_at"])
        return row["status"] if age < timedelta(days=days) else None

    def cache_artist(self, key: str, status: str, mbid: str | None = None) -> None:
        self._run("INSERT OR REPLACE INTO artist_country_cache (key, status, mbid, checked_at) VALUES (?,?,?,?)",
                  (key, status, mbid, now_iso()))

    def cached_area(self, area_id: str) -> bool | None:
        row = self.conn.execute("SELECT is_uk FROM area_cache WHERE area_id=?", (area_id,)).fetchone()
        return bool(row["is_uk"]) if row else None

    def cache_area(self, area_id: str, is_uk: bool) -> None:
        self._run("INSERT OR REPLACE INTO area_cache (area_id, is_uk) VALUES (?,?)", (area_id, int(is_uk)))

    # candidates
    def save_candidates(self, week: str, candidates: list[dict]) -> None:
        self.conn.execute("DELETE FROM candidates WHERE week=?", (week,))
        self.conn.executemany("INSERT OR REPLACE INTO candidates VALUES (?,?,?,?)",
                              [(week, c["album_id"], c["artist"], json.dumps(c)) for c in candidates])
        self.conn.commit()

    def load_candidates(self, week: str) -> list[dict]:
        rows = self.conn.execute("SELECT data FROM candidates WHERE week=?", (week,)).fetchall()
        return [json.loads(r["data"]) for r in rows]

    # picks
    def save_picks(self, week: str, picks: list[dict]) -> None:
        """Replace this week's picks, keeping anything that may already have gone out."""
        locked = {p["album_id"] for p in self.posts(week) if p["status"] in ("publishing", "published")}
        # A Friday-morning re-check must not cancel what someone already approved.
        approved = {p["album_id"] for p in self.picks(week, approved_only=True)}
        self.conn.execute("DELETE FROM picks WHERE week=? AND album_id NOT IN (%s)"
                          % ",".join("?" * len(locked)), (week, *locked))
        for i, p in enumerate(picks, start=1 + len(locked)):
            if p["album_id"] in locked:
                continue
            self.conn.execute("INSERT OR REPLACE INTO picks VALUES (?,?,?,?,?,?,?,?)",
                              (week, i, p["album_id"], p["track_id"], p["artist"], p["title"], json.dumps(p),
                               int(p["album_id"] in approved)))
        self.conn.commit()

    def picks(self, week: str, approved_only: bool = False) -> list[dict]:
        sql = "SELECT data, approved FROM picks WHERE week=?" + (" AND approved=1" if approved_only else "")
        rows = self.conn.execute(sql + " ORDER BY position", (week,)).fetchall()
        return [{**json.loads(r["data"]), "approved": bool(r["approved"])} for r in rows]

    def set_approved(self, week: str, album_ids: list[int] | None, approved: bool = True) -> int:
        if album_ids is None:
            return self._run("UPDATE picks SET approved=? WHERE week=?", (int(approved), week)).rowcount
        n = 0
        for album_id in album_ids:
            n += self._run("UPDATE picks SET approved=? WHERE week=? AND album_id=?",
                           (int(approved), week, album_id)).rowcount
        return n

    def recently_posted_artists(self, week: str, weeks: int) -> set[str]:
        from datetime import date
        cutoff = (date.fromisoformat(week) - timedelta(weeks=weeks)).isoformat()
        rows = self.conn.execute(
            "SELECT artist FROM posts WHERE status IN ('publishing','published') AND week>=? AND week<?",
            (cutoff, week)).fetchall()
        return {r["artist"].casefold() for r in rows}

    # renders
    def save_render(self, week, album_id, track_id, mp4, preview, has_audio) -> None:
        self._run("INSERT OR REPLACE INTO renders VALUES (?,?,?,?,?,?,?)",
                  (week, album_id, track_id, str(mp4), str(preview), int(has_audio), now_iso()))

    def render(self, week: str, album_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM renders WHERE week=? AND album_id=?", (week, album_id)).fetchone()
        return dict(row) if row else None

    # posts
    def post(self, week: str, album_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM posts WHERE week=? AND album_id=?", (week, album_id)).fetchone()
        return dict(row) if row else None

    def posts(self, week: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM posts WHERE week=?", (week,)).fetchall()]

    def set_post(self, week: str, album_id: int, artist: str, status: str, **fields) -> None:
        current = self.post(week, album_id) or {}
        merged = {k: fields.get(k, current.get(k)) for k in ("hosted_url", "hosted_path", "media_id", "error")}
        self._run("INSERT OR REPLACE INTO posts (week, album_id, artist, status, hosted_url, hosted_path, media_id, error, updated_at)"
                  " VALUES (?,?,?,?,?,?,?,?,?)",
                  (week, album_id, artist, status, merged["hosted_url"], merged["hosted_path"],
                   merged["media_id"], merged["error"], now_iso()))

    def hosted_older_than(self, days: int) -> list[dict]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = self.conn.execute("SELECT * FROM posts WHERE hosted_path IS NOT NULL AND updated_at<?", (cutoff,)).fetchall()
        return [dict(r) for r in rows]

    def clear_hosted(self, week: str, album_id: int) -> None:
        self._run("UPDATE posts SET hosted_path=NULL WHERE week=? AND album_id=?", (week, album_id))
