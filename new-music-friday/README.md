# New Music Friday

Every Friday, emails 4–7 new releases by UK artists to marketing@uniradiobath.com and manager@uniradiobath.com, ready to post as Instagram Stories. Each is a 10-second video with an animated cover background and a clip of the track.

The clips go out as one email with the MP4s attached, through the `NOTIFY_SMTP_*` server in `.env`. The recipients are `publish.email_to` in `config.yaml`. To post straight to Instagram instead, set `publish.method: instagram`.

```
Thursday night: discover -> UK filter -> select -> render
Friday morning: email the clips -> report
```

## Set up

Needs Python 3.11+ and `ffmpeg`/`ffprobe` on the PATH.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
pytest
```

Then fill in `.env` and `config.yaml`. **Before going live**, set `hosting.public_base_url` and `notify.channel`.

## Commands

| Command | What it does |
|---|---|
| `nmf render-one <deezer_album_id>` | Renders one Story to `output/single/`, for reviewing the design |
| `nmf discover` | Finds this week's UK releases |
| `nmf select` | Chooses the picks from them |
| `nmf render` | Makes the MP4s. Skips ones already made, unless `--force` |
| `nmf publish` | Emails the clips (or posts to Instagram, per `publish.method`). Never sends the same pick twice; a failed email is retried on the next run |
| `nmf run-thursday` / `nmf run-friday` | The two scheduled runs |
| `nmf approve` | Lists picks. `--all`, `--album ID` and `--reject` set approval (only used with `require_approval: true`) |
| `nmf check-instagram` | Read-only: shows which account the token belongs to, and fills in `IG_USER_ID` if blank |
| `nmf refresh-token`, `nmf cleanup-media` | Maintenance |

All take `--dry-run` (changes nothing, posts nothing), `--week YYYY-MM-DD` and `--verbose`. A week is identified by its Friday, and any date in that week works.

## Schedule

`crontab -e` on the server, using the full path to `.venv/bin/nmf`:

```
CRON_TZ=Europe/London
0 22 * * 4  cd /opt/new-music-friday && .venv/bin/nmf run-thursday
# Friday re-check: catches midnight drops, re-picks and re-renders before the 08:00 post.
0 6 * * 5  cd /opt/new-music-friday && .venv/bin/nmf run-thursday
0 8  * * 5  cd /opt/new-music-friday && .venv/bin/nmf run-friday
0 3  * * 1  cd /opt/new-music-friday && .venv/bin/nmf refresh-token
0 4  * * *  cd /opt/new-music-friday && .venv/bin/nmf cleanup-media
```

The first Thursday run can take up to an hour, because MusicBrainz allows one request a second and every artist has to be looked up once. After that they come from the cache.

## How it differs from the original plan

These came from checking the live APIs on 5 November 2026.

- **MusicBrainz is the main pool, not the optional one.** Deezer's `/editorial/*/releases` and `/chart/*/albums` returned nothing, and `/selection` only gives 10 undated albums per genre. The Deezer lists are still tried, and the report shows what each one gave, in case a UK server gets more.
- **Deezer search results are checked strictly.** Its search is fuzzy, so a result only counts if the artist and title match exactly after tidying up.
- **MusicBrainz searches releases, not release groups, and splits big queries.** Any date query also matches releases dated only "2026", which swamp the results, and search stops at 500 results. So it searches UK and worldwide releases, narrows by type, track count and day until each slice fits, and re-checks every date itself. Rows it still can't reach show in the report as `musicbrainz_rows_past_search_cap`.
- **Status polling is every 15 seconds, not 5.** Meta suggests polling less often.
- **Encoding avoids edit lists**, which Instagram's spec forbids, and B-frames, which would then delay the video.

## If something goes wrong

| Report says | What it means | What to do |
|---|---|---|
| `CHECK THE APP` | Instagram gave no clear answer, so the Story may or may not be live. It's deliberately not retried. | Look in the app. If it went out, nothing more is needed. If not, delete that row from the `posts` table and run `nmf publish`. |
| `FAILED` | Instagram refused it, or the file failed its checks. | Fix the cause and run `nmf publish`. Only the failed ones are retried. |
| Country unknown | MusicBrainz couldn't say where the artist is from. | Add UK ones to `manual_uk_artists.txt`. |
| Fewer than 4 picks | Not enough qualified. It's never padded with non-UK artists. | Nothing, or add artists to the allowlist. |

A bad Story can't be deleted through the API. Remove it in the app.

**Audio risk:** Instagram fingerprints audio and may mute or flag commercial tracks, and repeat flags can affect the account. Post to a separate test Business account for 2–3 weeks first. To turn audio off, set `audio.mode: "off"`.

## Per-release overrides

For a release sent by an artist or label, create `overrides/<deezer_album_id>/`:

- `background.mp4` replaces the animated cover. It gets the purple overlay and is looped or trimmed to 10s.
- `label.txt` replaces the label text: artist on line 1, title on line 2.

## Not built

The audio-reactive glow (optional Phase 2 in the plan).
