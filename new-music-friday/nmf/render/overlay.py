"""The static foreground of a Story: cover, label and logo on a transparent PNG."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fontTools.ttLib import TTCollection, TTFont
from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
COVER_SIZE = 756
COVER_X = (W - COVER_SIZE) // 2     # 162, so 15% margin either side
COVER_Y = 480                       # above centre, leaving room for the label
COVER_RIGHT = COVER_X + COVER_SIZE  # 918
LABEL_GAP = 24
LABEL_PAD_X, LABEL_PAD_Y = 20, 12
LINE_GAP = 6
MAX_FONT, MIN_FONT = 46, 26
SAFE_BOTTOM = H - 250               # Instagram's reply bar sits below this
LOGO_WIDTH = 230
LOGO_RIGHT_MARGIN = 72
SINGLE_LINE_MAX = 34                # characters; longer labels always use two lines


@dataclass
class Label:
    lines: list[str]
    size: int
    font_path: Path
    width: int
    height: int


def font_covers(path: Path, text: str) -> bool:
    if path.suffix.lower() == ".ttc":
        with TTCollection(str(path), lazy=True) as coll:
            cmap = coll.fonts[0].getBestCmap()
    else:
        with TTFont(str(path), lazy=True) as font:
            cmap = font.getBestCmap()
    return all(ord(c) in cmap or c.isspace() for c in text)


def choose_font(text: str, primary: Path, fallbacks: list[Path]) -> tuple[Path, bool]:
    """Returns the first font with every glyph, and False if none has them all."""
    for path in [primary, *fallbacks]:
        if path.exists() and font_covers(path, text):
            return path, True
    return primary, False


def text_width(font: ImageFont.FreeTypeFont, text: str) -> int:
    return int(round(font.getlength(text)))


def truncate(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> str:
    if text_width(font, text) <= max_width:
        return text
    while text and text_width(font, text.rstrip() + "…") > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def fit_label(artist: str, title: str, font_path: Path, max_width: int) -> Label:
    """One line if short, else two. Shrink to fit, then truncate as a last resort."""
    artist = " ".join(artist.upper().split())
    title = " ".join(title.split())
    single = f"{artist} / {title}"
    candidates = [[single]] if len(single) <= SINGLE_LINE_MAX else []
    candidates.append([artist, title])
    for size in range(MAX_FONT, MIN_FONT - 1, -2):
        font = ImageFont.truetype(str(font_path), size)
        for lines in candidates:
            if all(text_width(font, line) <= max_width for line in lines):
                return _label(lines, size, font_path, font)
    font = ImageFont.truetype(str(font_path), MIN_FONT)
    return _label([truncate(artist, font, max_width), truncate(title, font, max_width)], MIN_FONT, font_path, font)


def _label(lines, size, font_path, font) -> Label:
    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    return Label(lines, size, font_path, max(text_width(font, l) for l in lines),
                 line_h * len(lines) + LINE_GAP * (len(lines) - 1))


def prepare_logo(path: Path, width: int = LOGO_WIDTH) -> Image.Image:
    logo = Image.open(path).convert("RGBA")
    bbox = logo.getchannel("A").getbbox()
    if bbox:
        logo = logo.crop(bbox)
    return logo.resize((width, round(logo.height * width / logo.width)), Image.LANCZOS)


def make_overlay(cover_path: Path, artist: str, title: str, brand: dict, resolve, out_path: Path) -> list[str]:
    """Writes the overlay and returns any warnings. resolve() turns config paths into real paths."""
    warnings = []
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    # Drop shadow, then the cover.
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle((COVER_X + 4, COVER_Y + 14, COVER_RIGHT + 4, COVER_Y + COVER_SIZE + 14),
                                     fill=(0, 0, 0, 170))
    canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(26)))
    cover = Image.open(cover_path).convert("RGB").resize((COVER_SIZE, COVER_SIZE), Image.LANCZOS)
    canvas.paste(cover, (COVER_X, COVER_Y))

    # Label: purple text on white, right edge flush with the cover.
    primary = resolve(brand["font"])
    fallbacks = [resolve(p) for p in brand.get("fallback_fonts", [])]
    font_path, covered = choose_font(artist.upper() + title, primary, fallbacks)
    if not covered:
        warnings.append(f"no font has every character of: {artist} / {title}")
    label = fit_label(artist, title, font_path, COVER_SIZE - 2 * LABEL_PAD_X)
    font = ImageFont.truetype(str(font_path), label.size)
    box_w, box_h = label.width + 2 * LABEL_PAD_X, label.height + 2 * LABEL_PAD_Y
    box_x, box_y = COVER_RIGHT - box_w, COVER_Y + COVER_SIZE + LABEL_GAP
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((box_x, box_y, COVER_RIGHT - 1, box_y + box_h - 1), fill=(255, 255, 255, 255))
    ascent, descent = font.getmetrics()
    y = box_y + LABEL_PAD_Y
    for line in label.lines:
        draw.text((COVER_RIGHT - LABEL_PAD_X, y), line, font=font, fill=brand["purple"], anchor="ra")
        y += ascent + descent + LINE_GAP

    # Logo: bottom right, inside the safe zone.
    logo = prepare_logo(resolve(brand["logo"]))
    canvas.alpha_composite(logo, (W - LOGO_RIGHT_MARGIN - logo.width, SAFE_BOTTOM - logo.height))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
    return warnings
