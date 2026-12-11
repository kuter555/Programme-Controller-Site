"""Command line: nmf discover | select | render | publish | run-thursday | run-friday | ..."""
from __future__ import annotations

import argparse
import logging
import sys
import traceback
from pathlib import Path

from . import notify, pipeline
from .config import load_config, resolve_week, update_env_file
from .db import DB
from .publish.instagram import Instagram


def _picks_text(picks: list[dict]) -> str:
    return "\n".join(f"{i}. {p['artist']} - {p['title']} [{p.get('record_type')}, {p.get('release_date')}] "
                     f"album {p['album_id']} {p.get('link', '')}" for i, p in enumerate(picks, 1)) or "(none)"


def _shortfall(cfg, picks) -> str:
    return (f"\nWARNING: only {len(picks)} picks, below the target of {cfg['picks']['min']}. Not padded."
            if len(picks) < cfg["picks"]["min"] else "")


def cmd_discover(cfg, db, week, args):
    report = pipeline.discover(cfg, db, week, args.dry_run)
    print(report.text())
    print(_picks_text(report.candidates))
    return report


def cmd_select(cfg, db, week, args):
    picks, rejected = pipeline.select(cfg, db, week, dry_run=args.dry_run)
    print(_picks_text(picks) + _shortfall(cfg, picks))
    if args.verbose:
        for r in rejected:
            print(f"  rejected {r['artist']} - {r.get('album_title')}: {r['reason']}")


def cmd_render(cfg, db, week, args):
    done, failed = pipeline.render(cfg, db, week, args.dry_run, args.force)
    for p in done:
        print(f"rendered {p['artist']} - {p['title']}")
        for w in p["warnings"]:
            print(f"  warning: {w}")
    for p in failed:
        print(f"FAILED {p['artist']} - {p['title']}: {p['error']}")
    return done, failed


def _deliver(cfg, db, week, dry_run):
    """publish.method picks the route: email the clips (default) or post to Instagram."""
    if cfg["publish"].get("method", "email") == "email":
        return pipeline.email_clips(cfg, db, week, dry_run)
    return pipeline.publish(cfg, db, week, dry_run)


def cmd_publish(cfg, db, week, args):
    outcome = _deliver(cfg, db, week, args.dry_run)
    if not args.dry_run:  # a dry run has already listed what it would post
        print(pipeline.publish_report(outcome))
    return outcome


def cmd_run_thursday(cfg, db, week, args):
    report = pipeline.discover(cfg, db, week, args.dry_run)
    picks, _ = pipeline.select(cfg, db, week, report.candidates, args.dry_run)
    if args.dry_run:
        print(report.text())
        print(_picks_text(picks) + _shortfall(cfg, picks))
        return
    done, failed = pipeline.render(cfg, db, week, force=args.force)
    body = [_picks_text(db.picks(week.isoformat())) + _shortfall(cfg, picks), ""]
    if cfg["selection"]["require_approval"]:
        body += [f"Approve with: nmf approve --week {week} --all (or --album ID)", ""]
    body += [f"RENDER FAILED {p['artist']}: {p['error']}" for p in failed]
    body += [f"warning, {p['artist']}: {w}" for p in done for w in p["warnings"]]
    body.append(report.text())
    notify.send(cfg, f"New Music Friday {week}: picks", "\n".join(body), [Path(p["still"]) for p in done])


def cmd_run_friday(cfg, db, week, args):
    outcome = _deliver(cfg, db, week, args.dry_run)
    if not args.dry_run:
        sent = "emailed" if cfg["publish"].get("method", "email") == "email" else "posted"
        notify.send(cfg, f"New Music Friday {week}: {sent}", pipeline.publish_report(outcome))


def cmd_refresh_token(cfg, db, week, args):
    if args.dry_run:
        print("would refresh the access token")
        return
    pipeline.refresh_token(cfg)
    print("token refreshed")


def cmd_check_instagram(cfg, db, week, args):
    """Read-only. Shows who the token belongs to, and fills in IG_USER_ID if it's blank."""
    token, settings = cfg.env.get("IG_ACCESS_TOKEN"), cfg["publish"]
    if not token:
        print("IG_ACCESS_TOKEN is not set in .env")
        return
    info = Instagram(cfg.env.get("IG_USER_ID") or "me", token, settings["login_flow"], settings["api_version"]).whoami()
    print(f"Token belongs to: @{info.get('username')} ({info.get('account_type')}), user id {info.get('user_id')}")
    if info.get("account_type") != "BUSINESS":
        print("WARNING: Stories publishing needs a Business account")
    saved = cfg.env.get("IG_USER_ID")
    if not saved:
        update_env_file(cfg.root / ".env", "IG_USER_ID", str(info["user_id"]))
        print("Saved IG_USER_ID to .env")
    elif saved != str(info.get("user_id")):
        print(f"WARNING: IG_USER_ID in .env is {saved}, which is a different account from this token")


def cmd_cleanup_media(cfg, db, week, args):
    if args.dry_run:
        print(f"would remove {len(db.hosted_older_than(cfg['hosting']['retain_days']))} hosted files")
        return
    print(f"removed {pipeline.cleanup_media(cfg, db)} hosted files")


def cmd_render_one(cfg, db, week, args):
    result = pipeline.render_one(cfg, args.album_id)
    print(f"{result['mp4']}\n{result['still']}\naudio: {result['has_audio']}")
    for w in result["warnings"]:
        print(f"warning: {w}")


def cmd_approve(cfg, db, week, args):
    ids = None if args.all else args.album
    if ids is None and not args.all:
        for p in db.picks(week.isoformat()):
            print(f"{'approved' if p['approved'] else 'pending '} {p['album_id']} {p['artist']} - {p['title']}")
        return
    print(f"{db.set_approved(week.isoformat(), ids, not args.reject)} updated")


COMMANDS = {
    "discover": cmd_discover, "select": cmd_select, "render": cmd_render, "publish": cmd_publish,
    "run-thursday": cmd_run_thursday, "run-friday": cmd_run_friday,
    "refresh-token": cmd_refresh_token, "cleanup-media": cmd_cleanup_media,
    "render-one": cmd_render_one, "approve": cmd_approve, "check-instagram": cmd_check_instagram,
}


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dry-run", action="store_true", help="change nothing, post nothing, send nothing")
    common.add_argument("--week", help="any date in the target week, YYYY-MM-DD (default: the coming Friday)")
    common.add_argument("--verbose", action="store_true")
    common.add_argument("--force", action="store_true", help="re-render videos that already exist")
    parser = argparse.ArgumentParser(prog="nmf", parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        p = sub.add_parser(name, parents=[common])
        if name == "render-one":
            p.add_argument("album_id", type=int)
        if name == "approve":
            p.add_argument("--album", type=int, action="append")
            p.add_argument("--all", action="store_true")
            p.add_argument("--reject", action="store_true")
    return parser


def make_output_safe(*streams) -> None:
    """Artist names can hold any character, and a plain console or cron locale can't
    print them all. A report must never crash a run that has already done its work."""
    for stream in streams:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    make_output_safe(sys.stdout, sys.stderr)
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    week = resolve_week(args.week, cfg)
    db = DB(cfg.db_path)
    run_id = db.start_run(week.isoformat(), args.command)
    try:
        COMMANDS[args.command](cfg, db, week, args)
    except Exception as exc:
        db.finish_run(run_id, "crashed", traceback.format_exc())
        if not args.dry_run:
            notify.send(cfg, f"New Music Friday: {args.command} crashed", f"{type(exc).__name__}: {exc}")
        raise
    db.finish_run(run_id, "ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
