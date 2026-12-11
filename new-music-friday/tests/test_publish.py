"""Publishing against a fake Instagram. Double-posting is the failure that matters most."""
from datetime import date
from pathlib import Path

import pytest
import requests

from nmf import pipeline
from nmf.config import Config
from nmf.db import DB
from nmf.publish.instagram import Instagram, InstagramError

WEEK = date(2026, 11, 6)
KEY = WEEK.isoformat()


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body


class FakeSession:
    """Scripted media_publish answers; everything else succeeds."""

    def __init__(self, publish_script=()):
        self.publish_script = list(publish_script)
        self.publish_calls = 0
        self.containers = []
        self.seen = []

    def request(self, method, url, **kw):
        self.seen.append(url)
        if url.endswith("/media"):
            self.containers.append(kw["data"]["video_url"])
            assert kw["data"]["media_type"] == "STORIES"
            return Resp(200, {"id": f"c{len(self.containers)}"})
        return Resp(200, {"status_code": "FINISHED"})

    def post(self, url, **kw):
        self.publish_calls += 1
        assert url.endswith("/media_publish")
        step = self.publish_script.pop(0) if self.publish_script else Resp(200, {"id": f"m{self.publish_calls}"})
        if isinstance(step, Exception):
            raise step
        return step


def make_ig(session):
    return Instagram("123", "SECRET", session=session, sleep=lambda s: None, poll_seconds=1, poll_timeout=3)


def make_cfg(tmp_path) -> Config:
    data = {"selection": {"require_approval": False},
            "publish": {"gap_seconds": 0, "login_flow": "instagram", "api_version": "v24.0", "poll_seconds": 1, "poll_timeout_seconds": 3},
            "hosting": {"local_dir": str(tmp_path / "hosted"), "public_base_url": "https://x/m/", "retain_days": 3},
            "notify": {"channel": "console"}}
    return Config(data=data, env={}, root=tmp_path)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Two picks with rendered files; the file check itself is covered in test_render."""
    monkeypatch.setattr(pipeline, "probe", lambda p: {})
    monkeypatch.setattr(pipeline, "check_probe", lambda i: [])
    db = DB(":memory:")
    db.save_picks(KEY, [{"album_id": i, "track_id": i, "artist": f"A{i}", "title": f"T{i}"} for i in (1, 2)])
    for i in (1, 2):
        mp4 = tmp_path / f"{i}.mp4"
        mp4.write_bytes(b"x")
        db.save_render(KEY, i, i, mp4, tmp_path / f"{i}.jpg", True)
    return make_cfg(tmp_path), db


def run(setup, session):
    cfg, db = setup
    return pipeline.publish(cfg, db, WEEK, ig=make_ig(session), sleep=lambda s: None)


def test_posts_each_in_order_with_hosted_urls(setup):
    session = FakeSession()
    out = run(setup, session)
    assert [p["media_id"] for p in out["posted"]] == ["m1", "m2"]
    assert all(u.startswith("https://x/m/") and u.endswith(".mp4") for u in session.containers)
    assert len(set(session.containers)) == 2


def test_rerun_never_double_posts(setup):
    run(setup, FakeSession())
    second = FakeSession()
    out = run(setup, second)
    assert second.publish_calls == 0 and second.containers == []
    assert len(out["skipped"]) == 2


def test_timeout_on_publish_is_never_retried_or_reposted(setup):
    session = FakeSession([requests.Timeout()])
    out = run(setup, session)
    assert session.publish_calls == 2  # once for each pick, no retry of the first
    assert [p["album_id"] for p in out["uncertain"]] == [1]
    assert [p["album_id"] for p in out["posted"]] == [2]
    again = FakeSession()
    out = run(setup, again)
    assert again.publish_calls == 0
    assert [p["album_id"] for p in out["uncertain"]] == [1]


def test_server_error_on_publish_counts_as_unknown(setup):
    session = FakeSession([Resp(500, {"error": {"code": 2, "message": "oops"}})])
    out = run(setup, session)
    assert session.publish_calls == 2
    assert [p["album_id"] for p in out["uncertain"]] == [1]


def test_clear_rate_limit_refusal_is_retried(setup):
    session = FakeSession([Resp(400, {"error": {"code": 4, "message": "limit"}})])
    out = run(setup, session)
    assert len(out["posted"]) == 2 and session.publish_calls == 3


def test_permanent_failure_continues_then_can_be_rerun(setup):
    session = FakeSession([Resp(400, {"error": {"code": 100, "message": "bad"}})])
    out = run(setup, session)
    assert [p["album_id"] for p in out["failed"]] == [1]
    assert [p["album_id"] for p in out["posted"]] == [2]
    retry = FakeSession()
    out = run(setup, retry)
    assert [p["album_id"] for p in out["posted"]] == [1]
    assert retry.publish_calls == 1


def test_missing_render_fails_that_pick_only(setup):
    cfg, db = setup
    Path(db.render(KEY, 1)["mp4_path"]).unlink()
    out = run(setup, FakeSession())
    assert [p["album_id"] for p in out["failed"]] == [1]
    assert [p["album_id"] for p in out["posted"]] == [2]


def test_approval_gate(setup):
    cfg, db = setup
    cfg["selection"]["require_approval"] = True
    db.set_approved(KEY, [2])
    out = run(setup, FakeSession())
    assert [p["album_id"] for p in out["posted"]] == [2]


def test_dry_run_makes_no_calls_and_needs_no_credentials(setup, capsys):
    cfg, db = setup
    pipeline.publish(cfg, db, WEEK, dry_run=True)
    assert "would publish A1" in capsys.readouterr().out
    assert db.posts(KEY) == []


def test_container_error_raises():
    class Bad(FakeSession):
        def request(self, method, url, **kw):
            return Resp(200, {"status_code": "ERROR", "status": "bad video"})
    with pytest.raises(InstagramError, match="ERROR"):
        make_ig(Bad()).wait_until_ready("c")


def test_poll_times_out():
    class Slow(FakeSession):
        def request(self, method, url, **kw):
            return Resp(200, {"status_code": "IN_PROGRESS"})
    with pytest.raises(InstagramError, match="still IN_PROGRESS"):
        make_ig(Slow()).wait_until_ready("c")


def test_token_never_appears_in_errors():
    class Leaky(FakeSession):
        def request(self, method, url, **kw):
            raise requests.ConnectionError(f"failed {url}?access_token=SECRET")
    with pytest.raises(InstagramError) as exc:
        make_ig(Leaky()).create_story_container("https://x/1.mp4")
    assert "SECRET" not in str(exc.value)

    class Echo(FakeSession):
        def request(self, method, url, **kw):
            return Resp(400, {"error": {"code": 100, "message": "bad token SECRET"}})
    with pytest.raises(InstagramError) as exc:
        make_ig(Echo()).create_story_container("https://x/1.mp4")
    assert "SECRET" not in str(exc.value)


def test_check_instagram_fills_in_id_and_warns_on_mismatch(tmp_path, monkeypatch, capsys):
    from nmf import cli
    env_file = tmp_path / ".env"
    env_file.write_text("IG_USER_ID=\nIG_ACCESS_TOKEN=SECRET\n", encoding="utf-8")
    monkeypatch.setattr(cli.Instagram, "whoami", lambda self: {"user_id": "999", "username": "uniradiobath", "account_type": "BUSINESS"})

    cfg = make_cfg(tmp_path)
    cfg.env = {"IG_USER_ID": "", "IG_ACCESS_TOKEN": "SECRET"}
    cli.cmd_check_instagram(cfg, None, WEEK, None)
    out = capsys.readouterr().out
    assert "@uniradiobath" in out and "SECRET" not in out
    assert "IG_USER_ID=999" in env_file.read_text(encoding="utf-8")

    cfg.env = {"IG_USER_ID": "111", "IG_ACCESS_TOKEN": "SECRET"}
    cli.cmd_check_instagram(cfg, None, WEEK, None)
    assert "different account" in capsys.readouterr().out
    assert "IG_USER_ID=999" in env_file.read_text(encoding="utf-8")


def test_whoami_is_a_read_only_get():
    class Me(FakeSession):
        def request(self, method, url, **kw):
            assert method == "GET" and url.endswith("/me")
            return Resp(200, {"user_id": "999", "username": "uniradiobath", "account_type": "BUSINESS"})
    assert Instagram("me", "SECRET", session=Me()).whoami()["user_id"] == "999"


def test_cleanup_removes_only_old_files(setup, tmp_path):
    cfg, db = setup
    old, new = tmp_path / "old.mp4", tmp_path / "new.mp4"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    db.set_post(KEY, 1, "A1", "published", hosted_path=str(old))
    db.set_post(KEY, 2, "A2", "published", hosted_path=str(new))
    db.conn.execute("UPDATE posts SET updated_at='2020-01-01T00:00:00+00:00' WHERE album_id=1")
    assert pipeline.cleanup_media(cfg, db) == 1
    assert not old.exists() and new.exists()


class FakeMailer:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    def __call__(self, env, to, subject, body, attachments):
        if self.fail:
            raise OSError("smtp down")
        self.sent.append((to, subject, body, attachments))


def email_setup(setup):
    cfg, db = setup
    cfg.data["publish"]["email_to"] = ["marketing@uniradiobath.com", "manager@uniradiobath.com"]
    return cfg, db


def test_email_sends_all_clips_once_to_both_addresses(setup):
    cfg, db = email_setup(setup)
    mailer = FakeMailer()
    out = pipeline.email_clips(cfg, db, WEEK, send=mailer)
    assert [p["album_id"] for p in out["posted"]] == [1, 2]
    (to, subject, body, attachments), = mailer.sent
    assert to == ["marketing@uniradiobath.com", "manager@uniradiobath.com"]
    assert [a[0].name for a in attachments] == ["1.mp4", "2.mp4"] and attachments[0][1:] == ("video", "mp4")
    assert "A1 - T1" in body
    again = pipeline.email_clips(cfg, db, WEEK, send=mailer)
    assert len(mailer.sent) == 1 and len(again["skipped"]) == 2
    assert db.recently_posted_artists("2026-11-13", 8) == {"a1", "a2"}


def test_failed_email_marks_nothing_so_it_retries(setup):
    cfg, db = email_setup(setup)
    out = pipeline.email_clips(cfg, db, WEEK, send=FakeMailer(fail=True))
    assert len(out["failed"]) == 2 and not out["posted"]
    mailer = FakeMailer()
    pipeline.email_clips(cfg, db, WEEK, send=mailer)
    assert len(mailer.sent) == 1


def test_email_dry_run_sends_nothing(setup, capsys):
    cfg, db = email_setup(setup)
    mailer = FakeMailer()
    pipeline.email_clips(cfg, db, WEEK, dry_run=True, send=mailer)
    assert not mailer.sent and "would email A1 - T1" in capsys.readouterr().out
