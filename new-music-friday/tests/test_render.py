"""Label fitting, overlay layout, and a real ffmpeg render checked with ffprobe."""
import shutil
from pathlib import Path

import pytest
from PIL import Image, ImageChops

from nmf.render import overlay as ov
from nmf.render import video

ROOT = Path(__file__).resolve().parent.parent
FONT = ROOT / "assets" / "urb_font.ttf"
GOLDEN = Path(__file__).parent / "golden" / "overlay.png"
BRAND = {"font": "assets/urb_font.ttf", "logo": "assets/urb_logo.png", "purple": "#381f52", "fallback_fonts": []}
MAX_W = ov.COVER_SIZE - 2 * ov.LABEL_PAD_X
resolve = lambda p: ROOT / p
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


@pytest.fixture
def cover(tmp_path):
    path = tmp_path / "cover.jpg"
    img = Image.new("RGB", (1000, 1000), (200, 60, 90))
    img.paste((40, 180, 220), (250, 250, 750, 750))
    img.save(path, quality=95)
    return path


def test_short_label_uses_one_line_at_full_size():
    label = ov.fit_label("Wet Leg", "CPR", FONT, MAX_W)
    assert label.lines == ["WET LEG / CPR"] and label.size == ov.MAX_FONT


def test_longer_label_uses_two_lines():
    label = ov.fit_label("Florence and the Machine", "Everybody Scream", FONT, MAX_W)
    assert label.lines == ["FLORENCE AND THE MACHINE", "Everybody Scream"]


def test_long_title_shrinks_to_fit():
    label = ov.fit_label("Band", "A Rather Longer Title Than Usual For A Single Song", FONT, MAX_W)
    assert ov.MIN_FONT <= label.size < ov.MAX_FONT and label.width <= MAX_W
    assert not label.lines[1].endswith("…")


def test_very_long_title_truncates_with_ellipsis():
    label = ov.fit_label("Band", "Long words here " * 20, FONT, MAX_W)
    assert label.lines[1].endswith("…") and label.size == ov.MIN_FONT and label.width <= MAX_W


def test_fallback_font_chosen_when_main_font_lacks_glyphs(tmp_path):
    assert ov.font_covers(FONT, "Plain Latin")
    assert not ov.font_covers(FONT, "東京")
    path, covered = ov.choose_font("東京", FONT, [tmp_path / "missing.ttf"])
    assert path == FONT and covered is False


def test_non_latin_warns_rather_than_crashing(cover, tmp_path):
    warnings = ov.make_overlay(cover, "東京", "夜", BRAND, resolve, tmp_path / "o.png")
    assert warnings and (tmp_path / "o.png").exists()


def test_layout_respects_safe_zones_and_transparency(cover, tmp_path):
    out = tmp_path / "o.png"
    assert ov.make_overlay(cover, "Artist Name", "A Title", BRAND, resolve, out) == []
    img = Image.open(out)
    assert img.size == (1080, 1920) and img.mode == "RGBA"
    alpha = img.getchannel("A")
    left, top, right, bottom = alpha.point(lambda a: 255 if a > 200 else 0).getbbox()
    assert top >= 250 and bottom <= ov.SAFE_BOTTOM and right < 1080
    assert alpha.getpixel((10, 10)) == 0
    assert img.getpixel((ov.COVER_X + 5, ov.COVER_Y + 5))[3] == 255
    # Label's right edge lines up with the cover's.
    label_y = ov.COVER_Y + ov.COVER_SIZE + ov.LABEL_GAP + 3
    assert img.getpixel((ov.COVER_RIGHT - 1, label_y)) == (255, 255, 255, 255)
    assert img.getpixel((ov.COVER_RIGHT + 1, label_y))[:3] != (255, 255, 255)


def test_overlay_matches_golden_image(cover, tmp_path):
    """Delete tests/golden/overlay.png to accept a deliberate design change."""
    out = tmp_path / "o.png"
    ov.make_overlay(cover, "Golden Artist", "Golden Title", BRAND, resolve, out)
    if not GOLDEN.exists():
        GOLDEN.parent.mkdir(exist_ok=True)
        shutil.copyfile(out, GOLDEN)
    diff = ImageChops.difference(Image.open(out).convert("RGBA"), Image.open(GOLDEN).convert("RGBA"))
    assert max(hi for _, hi in diff.getextrema()) <= 8


GOOD = {"streams": [{"codec_type": "video", "codec_name": "h264", "profile": "High", "width": 1080, "height": 1920, "pix_fmt": "yuv420p"},
                    {"codec_type": "audio", "codec_name": "aac", "sample_rate": "44100", "channels": 2}],
        "format": {"duration": "10.02", "size": "1000000"}}


def test_probe_check_passes_good_file():
    assert video.check_probe(GOOD) == []


@pytest.mark.parametrize("stream,field,value,fragment", [(0, "width", 720, "resolution"), (0, "codec_name", "hevc", "codec"),
                                                         (0, "pix_fmt", "yuvj420p", "pixel"), (1, "codec_name", "mp3", "codec")])
def test_probe_check_catches_bad_streams(stream, field, value, fragment):
    bad = {"streams": [dict(s) for s in GOOD["streams"]], "format": GOOD["format"]}
    bad["streams"][stream][field] = value
    assert any(fragment in p for p in video.check_probe(bad))


def test_probe_check_catches_length_size_and_missing_audio():
    assert "duration 7.00s" in video.check_probe({**GOOD, "format": {"duration": "7", "size": "1"}})
    assert any("size" in p for p in video.check_probe({**GOOD, "format": {"duration": "10", "size": str(20 * 1024 * 1024)}}))
    assert "no audio stream" in video.check_probe({**GOOD, "streams": GOOD["streams"][:1]})
    assert video.check_probe({"streams": []}) == ["no video stream"]


def _render(cover, tmp_path, audio=None, clip=None):
    bg, over, out = tmp_path / "bg.jpg", tmp_path / "o.png", tmp_path / "out.mp4"
    video.make_background(cover, bg)
    ov.make_overlay(cover, "Artist", "Title", BRAND, resolve, over)
    video.run(video.ffmpeg_command(bg, over, out, "#381f52", 0.55, audio, 1, 2 if audio else 10, clip))
    return out


def _tone(tmp_path, seconds=5):
    path = tmp_path / "tone.mp3"
    video.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", str(path)])
    return path


@needs_ffmpeg
def test_silent_render_meets_spec(cover, tmp_path):
    info = video.probe(_render(cover, tmp_path))
    assert video.check_probe(info) == []
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["nb_frames"] == "300" and v["color_range"] == "tv"


@needs_ffmpeg
def test_short_audio_still_gives_full_length_video(cover, tmp_path):
    assert video.check_probe(video.probe(_render(cover, tmp_path, audio=_tone(tmp_path)))) == []


@needs_ffmpeg
def test_supplied_clip_shorter_than_ten_seconds_is_looped(cover, tmp_path):
    clip = tmp_path / "clip.mp4"
    video.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25:duration=3",
               "-pix_fmt", "yuv420p", str(clip)])
    assert video.check_probe(video.probe(_render(cover, tmp_path, clip=clip))) == []
