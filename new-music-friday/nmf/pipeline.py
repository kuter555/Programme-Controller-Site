"""The stages: discover -> select -> render -> publish. Each can be re-run alone."""
from __future__ import annotations

import logging
import tempfile
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import requests

from . import notify
from .config import Config, release_window, update_env_file
from .db import DB
from .publish.hosting import host_file
from .publish.instagram import Instagram, InstagramError, UnknownOutcome
from .render.overlay import make_overlay
from .render.video import (RenderError, check_probe, extract_still, ffmpeg_command, make_background, probe, run)
from .selection import pick_track, select_picks
from .sources.deezer import Deezer, DeezerError, normalise
from .sources.musicbrainz import MusicBrainz, SKIP_ARTISTS, classify_artist, primary_artist

log = logging.getLogger(__name__)


@dataclass
class DiscoveryReport:
    sources: dict = field(default_factory=dict)
    candidates: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    no_deezer_match: list = field(default_factory=list)
    lookup_cap_hit: bool = False

    def text(self) -> str:
        lines = [f"Sources: {self.sources}", f"UK candidates with a Deezer match: {len(self.candidates)}"]
        if self.lookup_cap_hit:
            lines.append("WARNING: hit discovery.mb_max_artist_lookups, so some artists were not checked this run")
        if self.unresolved:
            lines.append(f"Country unknown, so excluded ({len(self.unresolved)}). Add any UK ones to manual_uk_artists.txt:")
            lines += [f"  {a}" for a in sorted(set(self.unresolved))[:40]]
        if self.no_deezer_match:
            lines.append(f"UK releases with no Deezer match ({len(self.no_deezer_match)}):")
            lines += [f"  {r}" for r in self.no_deezer_match[:20]]
        return "\n".join(lines)


def load_allowlist(cfg: Config) -> set[str]:
    path = cfg.root / "manual_uk_artists.txt"
    if not path.exists():
        return set()
    lines = (l.strip() for l in path.read_text(encoding="utf-8").splitlines())
    return {normalise(l) for l in lines if l and not l.startswith("#")}


def candidate_from_album(album: dict) -> dict:
    """The fields later stages need. Preview URLs are not kept, because they expire in minutes."""
    track = pick_track(album)
    return {
        "album_id": album["id"],
        "artist": (album.get("artist") or {}).get("name", ""),
        "album_title": album.get("title", ""),
        "record_type": album.get("record_type"),
        "release_date": album.get("release_date"),
        "fans": album.get("fans"),
        "genres": [g["name"] for g in (album.get("genres") or {}).get("data", [])],
        "cover_url": album.get("cover_xl"),
        "link": album.get("link"),
        "track_id": track["id"] if track else None,
        "title": (track.get("title_short") or track.get("title")) if track else album.get("title", ""),
    }


class UKResolver:
    def __init__(self, db: DB, mb: MusicBrainz, allowlist: set[str]):
        self.db, self.mb, self.allowlist = db, mb, allowlist

    def by_mbid(self, mbid: str, name: str) -> str:
        if normalise(name) in self.allowlist:
            return "uk"
        cached = self.db.cached_artist(f"mbid:{mbid}")
        if cached:
            return cached
        status = classify_artist(self.mb.lookup_artist(mbid), self.mb.area_is_uk)
        self.db.cache_artist(f"mbid:{mbid}", status, mbid)
        return status

    def by_name(self, name: str, release_title: str) -> str:
        if normalise(name) in self.allowlist:
            return "uk"
        key = f"name:{normalise(name)}"
        cached = self.db.cached_artist(key)
        if cached:
            return cached
        artist = self.mb.choose_artist(name, release_title)
        if not artist:
            status = "unknown"
        else:
            # Search results carry "country" and "area" but not always the begin area.
            status = classify_artist(artist, self.mb.area_is_uk)
        self.db.cache_artist(key, status, artist["id"] if artist else None)
        return status


def discover(cfg: Config, db: DB, week: date, dry_run: bool = False, deezer: Deezer | None = None,
             mb: MusicBrainz | None = None) -> DiscoveryReport:
    start, end = release_window(week, cfg["window_days"])
    deezer = deezer or Deezer()
    mb = mb or MusicBrainz(cfg.env.get("MB_USER_AGENT", ""), db=db)
    resolver = UKResolver(db, mb, load_allowlist(cfg))
    settings = cfg["discovery"]
    uk_only = cfg["selection"]["uk_only"]
    report = DiscoveryReport()
    albums: dict[int, dict] = {}

    # Pool 1: Deezer's own lists. Cheap, but often thin.
    if settings["use_deezer_editorial"]:
        ids, totals = [], {}
        for genre in settings["deezer_genres"]:
            try:
                genre_ids, counts = deezer.editorial_album_ids(genre)
            except (DeezerError, requests.RequestException) as exc:
                log.warning("Deezer list for genre %s failed: %s", genre, exc)
                continue
            ids += genre_ids
            for key, n in counts.items():
                totals[key] = totals.get(key, 0) + n
        report.sources["deezer"] = totals
        for album_id in dict.fromkeys(ids):
            try:
                album = deezer.album(album_id)
                if not _in_window(album, start, end):
                    continue
                name = (album.get("artist") or {}).get("name", "")
                status = resolver.by_name(name, album.get("title", "")) if uk_only else "uk"
            except (DeezerError, requests.RequestException) as exc:
                log.warning("album %s: %s", album_id, exc)
                continue
            if status == "unknown":
                report.unresolved.append(name)
            elif status == "uk":
                albums[album["id"]] = album
        report.sources["deezer_uk_in_window"] = len(albums)

    # Pool 2: MusicBrainz, the main pool. Nationality first, as it needs no Deezer calls.
    if settings["use_musicbrainz"]:
        seen_groups, lookups = 0, 0
        for rg in mb.release_groups(start, end):
            seen_groups += 1
            artist = primary_artist(rg)
            if not artist or artist["id"] in SKIP_ARTISTS:
                continue
            if uk_only:
                was_cached = db.cached_artist(f"mbid:{artist['id']}") is not None
                if not was_cached and lookups >= settings["mb_max_artist_lookups"]:
                    report.lookup_cap_hit = True
                    continue
                try:
                    status = resolver.by_mbid(artist["id"], artist["name"])
                except requests.RequestException as exc:  # e.g. a merged artist id; don't lose the whole run
                    log.warning("artist lookup failed for %s: %s", artist["name"], exc)
                    status = "unknown"
                lookups += 0 if was_cached else 1
                if status == "unknown":
                    report.unresolved.append(artist["name"])
                if status != "uk":
                    continue
            try:
                match = deezer.find_album(artist["name"], rg["title"])
                album = deezer.album(match["id"]) if match else None
            except (DeezerError, requests.RequestException) as exc:
                log.warning("Deezer match for %s: %s", rg["title"], exc)
                continue
            if not album or not _in_window(album, start, end):
                report.no_deezer_match.append(f"{artist['name']} - {rg['title']}")
                continue
            albums[album["id"]] = album
        report.sources["musicbrainz_in_window"] = seen_groups
        report.sources["musicbrainz_artist_lookups"] = lookups
        report.sources["musicbrainz_rows_past_search_cap"] = mb.truncated

    report.candidates = [candidate_from_album(a) for a in albums.values()]
    if not dry_run:
        db.save_candidates(week.isoformat(), report.candidates)
    return report


def _in_window(album: dict, start: date, end: date) -> bool:
    try:
        return start <= date.fromisoformat(album.get("release_date") or "") <= end
    except ValueError:
        return False


def select(cfg: Config, db: DB, week: date, candidates: list[dict] | None = None, dry_run: bool = False) -> tuple[list, list]:
    key = week.isoformat()
    start, end = release_window(week, cfg["window_days"])
    if candidates is None:
        candidates = db.load_candidates(key)
    recent = db.recently_posted_artists(key, cfg["selection"]["exclude_artist_repeat_weeks"])
    picks, rejected = select_picks(candidates, start, end, cfg["window_days"], recent,
                                   cfg["picks"]["max"], cfg["selection"].get("max_fans"))
    if not dry_run:
        db.save_picks(key, picks)
    return picks, rejected


def _download(url: str, out: Path, attempts: int = 4, sleep=time.sleep) -> None:
    """Deezer's CDN occasionally stalls (seen in testing), so retry rather than lose a Story."""
    for attempt in range(attempts):
        try:
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            out.write_bytes(resp.content)
            return
        except requests.RequestException:
            if attempt == attempts - 1:
                raise
            sleep(2 ** (attempt + 1))


def _read_label(folder: Path, artist: str, title: str) -> tuple[str, str]:
    label = folder / "label.txt"
    if label.exists():
        lines = [l.strip() for l in label.read_text(encoding="utf-8").splitlines() if l.strip()]
        if lines:
            return lines[0], lines[1] if len(lines) > 1 else title
    return artist, title


def render_pick(cfg: Config, pick: dict, out_dir: Path, deezer: Deezer | None = None) -> dict:
    """Renders one Story, fetching the preview URL now because it expires in minutes."""
    deezer = deezer or Deezer()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{pick['album_id']}"
    mp4, still = out_dir / f"{stem}.mp4", out_dir / f"{stem}.jpg"
    override = cfg.root / "overrides" / str(pick["album_id"])
    artist, title = _read_label(override, pick["artist"], pick["title"])
    supplied = override / "background.mp4"
    warnings = []

    with tempfile.TemporaryDirectory(prefix="nmf-") as tmp:
        tmp = Path(tmp)
        cover, bg, overlay = tmp / "cover.jpg", tmp / "bg.jpg", tmp / "overlay.png"
        _download(pick["cover_url"], cover)
        make_background(cover, bg)
        warnings += make_overlay(cover, artist, title, cfg["brand"], cfg.path, overlay)

        audio_path = None
        if cfg["audio"]["mode"] == "on" and pick.get("track_id"):
            try:
                preview = deezer.track(pick["track_id"]).get("preview")
                if preview:
                    audio_path = tmp / "preview.mp3"
                    _download(preview, audio_path)
                else:
                    warnings.append("no preview audio, so silent")
            except (DeezerError, requests.RequestException) as exc:
                audio_path = None
                warnings.append(f"no preview audio, so silent: {type(exc).__name__}")

        run(ffmpeg_command(bg, overlay, mp4, cfg["brand"]["purple"], cfg["brand"]["overlay_opacity"],
                           audio_path, cfg["audio"]["clip_start"], cfg["audio"]["clip_seconds"],
                           supplied if supplied.exists() else None))
    problems = check_probe(probe(mp4))
    if problems:
        raise RenderError(f"{mp4.name} failed checks: {'; '.join(problems)}")
    extract_still(mp4, still)
    return {"mp4": mp4, "still": still, "has_audio": audio_path is not None, "warnings": warnings}


def render_one(cfg: Config, album_id: int) -> dict:
    deezer = Deezer()
    album = deezer.album(album_id)
    pick = candidate_from_album(album)
    return render_pick(cfg, pick, cfg.output_dir / "single", deezer)


def render(cfg: Config, db: DB, week: date, dry_run: bool = False, force: bool = False) -> tuple[list, list]:
    key = week.isoformat()
    done, failed = [], []
    deezer = Deezer()
    for pick in db.picks(key):
        existing = db.render(key, pick["album_id"])
        if existing and existing["track_id"] == pick["track_id"] and Path(existing["mp4_path"]).exists() and not force:
            done.append({**pick, "still": existing["preview_path"], "warnings": []})
            continue
        if dry_run:
            print(f"would render {pick['artist']} - {pick['title']}")
            continue
        try:
            result = render_pick(cfg, pick, cfg.output_dir / key, deezer)
        except (RenderError, requests.RequestException, DeezerError, OSError) as exc:
            log.error("render failed for %s: %s", pick["artist"], exc)
            failed.append({**pick, "error": str(exc)})
            continue
        db.save_render(key, pick["album_id"], pick["track_id"], result["mp4"], result["still"], result["has_audio"])
        done.append({**pick, "still": str(result["still"]), "warnings": result["warnings"]})
    return done, failed


def publish(cfg: Config, db: DB, week: date, dry_run: bool = False, ig: Instagram | None = None,
            sleep=time.sleep) -> dict:
    """Posts each rendered pick once. Any "publishing" row with no media id blocks a repost."""
    key = week.isoformat()
    settings = cfg["publish"]
    picks = db.picks(key, approved_only=cfg["selection"]["require_approval"])
    outcome = {"posted": [], "skipped": [], "failed": [], "uncertain": []}
    if dry_run:
        for pick in picks:
            post = db.post(key, pick["album_id"])
            state = post["status"] if post else "not posted"
            print(f"would publish {pick['artist']} - {pick['title']} ({state})")
        return outcome
    ig = ig or Instagram(cfg.env.get("IG_USER_ID", ""), cfg.env.get("IG_ACCESS_TOKEN", ""), settings["login_flow"],
                         settings["api_version"], settings["poll_seconds"], settings["poll_timeout_seconds"])
    hosting = cfg["hosting"]
    first = True
    for pick in picks:
        album_id, artist = pick["album_id"], pick["artist"]
        post = db.post(key, album_id)
        if post and post["status"] == "published":
            outcome["skipped"].append(pick)
            continue
        if post and post["status"] == "publishing":
            outcome["uncertain"].append(pick)
            continue
        rendered = db.render(key, album_id)
        if not rendered or not Path(rendered["mp4_path"]).exists():
            db.set_post(key, album_id, artist, "failed", error="no rendered video")
            outcome["failed"].append({**pick, "error": "no rendered video"})
            continue
        if not first:
            sleep(settings["gap_seconds"])
        first = False
        try:
            problems = check_probe(probe(Path(rendered["mp4_path"])))
            if problems:
                raise RenderError("; ".join(problems))
            if post and post.get("hosted_path") and Path(post["hosted_path"]).exists():
                hosted_url, hosted_path = post["hosted_url"], post["hosted_path"]
            else:
                path, hosted_url = host_file(Path(rendered["mp4_path"]), cfg.path(hosting["local_dir"]),
                                             hosting["public_base_url"])
                hosted_path = str(path)
            db.set_post(key, album_id, artist, "hosted", hosted_url=hosted_url, hosted_path=hosted_path, error=None)
            # Containers are created now, as they expire after 24 hours.
            container = ig.create_story_container(hosted_url)
            ig.wait_until_ready(container)
            db.set_post(key, album_id, artist, "publishing")
            media_id = ig.publish_container(container)
            db.set_post(key, album_id, artist, "published", media_id=media_id)
            outcome["posted"].append({**pick, "media_id": media_id})
        except UnknownOutcome as exc:
            db.set_post(key, album_id, artist, "publishing", error=str(exc))
            outcome["uncertain"].append({**pick, "error": str(exc)})
        except (InstagramError, RenderError, OSError) as exc:
            db.set_post(key, album_id, artist, "failed", error=str(exc))
            outcome["failed"].append({**pick, "error": str(exc)})
    return outcome


def email_clips(cfg: Config, db: DB, week: date, dry_run: bool = False, send=notify.send_email) -> dict:
    """Emails every rendered clip not yet sent, as one message, to publish.email_to.
    A sent clip is recorded as published, so a re-run never sends it twice and the
    artist counts as recently posted."""
    key = week.isoformat()
    to = cfg["publish"].get("email_to") or []
    picks = db.picks(key, approved_only=cfg["selection"]["require_approval"])
    outcome = {"posted": [], "skipped": [], "failed": [], "uncertain": []}
    ready = []
    for pick in picks:
        post = db.post(key, pick["album_id"])
        if post and post["status"] == "published":
            outcome["skipped"].append(pick)
            continue
        rendered = db.render(key, pick["album_id"])
        if not rendered or not Path(rendered["mp4_path"]).exists():
            outcome["failed"].append({**pick, "error": "no rendered video"})
            continue
        ready.append((pick, Path(rendered["mp4_path"])))
    if dry_run:
        for pick, _ in ready:
            print(f"would email {pick['artist']} - {pick['title']} to {', '.join(to)}")
        return outcome
    if not ready:
        return outcome
    if not to:
        outcome["failed"] += [{**p, "error": "publish.email_to is empty"} for p, _ in ready]
        return outcome
    lines = [f"New Music Friday clips for Friday {week.day} {week:%B %Y}:", ""]
    for i, (pick, mp4) in enumerate(ready, 1):
        lines.append(f"{i}. {pick['artist']} - {pick['title']} ({mp4.name})" + (f"\n   {pick['link']}" if pick.get("link") else ""))
    lines += ["", "Each clip is a 10-second 1080x1920 video, ready for Instagram Stories."]
    try:
        send(cfg.env, to, f"New Music Friday {key}: {len(ready)} clips", "\n".join(lines),
             [(mp4, "video", "mp4") for _, mp4 in ready])
    except Exception as exc:  # nothing is marked sent, so the next run retries
        error = f"email not sent: {type(exc).__name__}: {exc}"
        outcome["failed"] += [{**p, "error": error} for p, _ in ready]
        return outcome
    for pick, _ in ready:
        db.set_post(key, pick["album_id"], pick["artist"], "published", media_id="email", error=None)
        outcome["posted"].append({**pick, "media_id": "email"})
    return outcome


def publish_report(outcome: dict) -> str:
    lines = []
    for p in outcome["posted"]:
        how = "EMAILED" if p["media_id"] == "email" else "POSTED"
        lines.append(f"{how} {p['artist']} - {p['title']}" + ("" if p["media_id"] == "email" else f" (media {p['media_id']})"))
    for p in outcome["skipped"]:
        lines.append(f"already posted: {p['artist']} - {p['title']}")
    for p in outcome["failed"]:
        lines.append(f"FAILED {p['artist']} - {p['title']}: {p.get('error')}")
    for p in outcome["uncertain"]:
        lines.append(f"CHECK THE APP {p['artist']} - {p['title']}: may or may not have posted, so not retried. {p.get('error', '')}")
    return "\n".join(lines) or "Nothing to publish."


def refresh_token(cfg: Config) -> None:
    settings = cfg["publish"]
    ig = Instagram(cfg.env.get("IG_USER_ID", ""), cfg.env.get("IG_ACCESS_TOKEN", ""), settings["login_flow"], settings["api_version"])
    token = ig.refresh_token(cfg.env.get("IG_APP_ID", ""), cfg.env.get("IG_APP_SECRET", ""))
    update_env_file(cfg.root / ".env", "IG_ACCESS_TOKEN", token)


def cleanup_media(cfg: Config, db: DB) -> int:
    removed = 0
    for post in db.hosted_older_than(cfg["hosting"]["retain_days"]):
        Path(post["hosted_path"]).unlink(missing_ok=True)
        db.clear_hosted(post["week"], post["album_id"])
        removed += 1
    return removed
