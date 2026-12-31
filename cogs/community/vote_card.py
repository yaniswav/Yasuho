"""The picture of the thank-you message: one star for each vote in a row.

Seven stars to a row: the ones already earned, today's, large and lit, then the ones
to come. An eighth vote starts the row again, and the number goes on.
"""

import functools
import io

from PIL import Image, ImageDraw

from tools import card_fonts

SIZE = WIDTH, HEIGHT = 1024, 400
MARGIN = 64
STARS = 7
STAR_Y = 296
STAR, TODAY, GLOW = 36, 75, 230  # half their width

TITLE, BOOST, SMALL = "#f7efe8", "#ffc3a0", "#c9bfd6"
LIT, TO_COME = "#fff6ec", "#8d83a5"
CORAL, PEACH, LILAC = (255, 154, 139), (255, 195, 160), (161, 140, 209)
NIGHT, DEEP = (46, 32, 73), (23, 20, 37)

_SMOOTH = 4  # shapes are drawn this many times larger, then reduced


def _mix(one, other, share):
    share = min(1.0, max(0.0, share))
    return tuple(round(a + (b - a) * share) for a, b in zip(one, other))


def _slope(size, colour_at, down=1.0):
    """A picture whose colour goes from its top left corner to the opposite one."""
    small = Image.new("RGB", (64, 64))
    small.putdata([
        colour_at((x + y * down) / (63 * (1 + down))) for y in range(64) for x in range(64)
    ])
    return small.resize(size, Image.Resampling.BICUBIC)


def _outline(half):
    """The points of a star with four branches, ``half`` wide on each side."""
    side = []
    for step in range(33):
        t = step / 32
        # One branch to the next: the curve of the bot's own star.
        x = 3 * (1 - t) ** 2 * t * 0.076 + 3 * (1 - t) * t**2 * 0.338 + t**3
        y = -((1 - t) ** 3) - 3 * (1 - t) ** 2 * t * 0.338 - 3 * (1 - t) * t**2 * 0.076
        side.append((x, y))
    points = []
    for _quarter in range(4):
        points += side
        side = [(-y, x) for x, y in side]
    return [(half * (1 + x) * _SMOOTH, half * (1 + y) * _SMOOTH) for x, y in points]


@functools.lru_cache(maxsize=4)
def _star(half, line=0):
    """The mask of a star, or of its outline alone when ``line`` is its width."""
    mask = Image.new("L", (2 * half * _SMOOTH,) * 2)
    draw = ImageDraw.Draw(mask)
    if line:
        points = _outline(half - line)
        points = [(x + line * _SMOOTH, y + line * _SMOOTH) for x, y in points]
        draw.line([*points, points[0]], fill=255, width=round(line * _SMOOTH), joint="curve")
    else:
        draw.polygon(_outline(half), fill=255)
    return mask.resize((2 * half,) * 2, Image.Resampling.LANCZOS)


@functools.lru_cache(maxsize=1)
def _night():
    return _slope(SIZE, lambda at: _mix(NIGHT, DEEP, at / 0.6), down=0.6)


@functools.lru_cache(maxsize=1)
def _light():
    """What the star of today spreads around it, and how strong it is there."""
    far = Image.radial_gradient("L").resize((2 * GLOW,) * 2, Image.Resampling.BICUBIC)

    def strength(at):
        at /= 180  # the edge of the circle: the corners go further
        if at >= 1:
            return 0
        return round(255 * (0.5 - at / 0.45 * 0.3 if at < 0.45 else 0.2 * (1 - at) / 0.55))

    colours = Image.new("RGB", far.size, CORAL)
    colours.paste(LILAC, mask=far.point(lambda at: min(255, round(at / 180 / 0.45 * 255))))
    return colours, far.point(strength)


def _pen(text, size, room):
    """The largest writing, up to ``size``, in which ``text`` fits in ``room``."""
    pen = card_fonts.Pen(text, card_fonts.WIDE_FONT_PATH, size)
    while size > 18 and pen.width(text) > room:
        size -= 2
        pen = card_fonts.Pen(text, card_fonts.WIDE_FONT_PATH, size)
    return pen


def _right(draw, text, baseline, size, room, colour):
    """Write against the right edge; return the room it leaves on the left."""
    pen = _pen(text, size, room)
    width = pen.width(text)
    pen.write(draw, WIDTH - MARGIN - width, baseline, text, fill=colour)
    return WIDTH - 2 * MARGIN - width - 32


def render(title, boost, streak, in_a_row) -> bytes:
    """The card as a PNG. ``in_a_row`` names what ``streak`` counts, from two on."""
    card = _night().copy()
    draw = ImageDraw.Draw(card)

    today = (streak - 1) % STARS
    step = (WIDTH - 2 * MARGIN - 96) / (STARS - 1)
    places = [round(MARGIN + 48 + step * place) for place in range(STARS)]
    colours, strength = _light()
    card.paste(colours, (places[today] - GLOW, STAR_Y - GLOW), strength)

    earned = _slope(
        (2 * STAR,) * 2,
        lambda at: _mix(CORAL, PEACH, at * 2) if at < 0.5 else _mix(PEACH, LILAC, at * 2 - 1),
    )
    for place, x in enumerate(places):
        if place == today:
            card.paste(LIT, (x - TODAY, STAR_Y - TODAY), _star(TODAY))
        elif place < today:
            card.paste(earned, (x - STAR, STAR_Y - STAR), _star(STAR))
        else:
            card.paste(TO_COME, (x - STAR, STAR_Y - STAR), _star(STAR, 2))

    first = second = WIDTH - 2 * MARGIN
    if streak > 1:  # "1 in a row" says nothing
        first = _right(draw, f"{streak}", 112, 60, 260, TITLE)
        second = _right(draw, in_a_row, 168, 33, 330, SMALL)
    _pen(title, 60, first).write(draw, MARGIN, 112, title, fill=TITLE)
    _pen(boost, 33, second).write(draw, MARGIN, 168, boost, fill=BOOST)

    out = io.BytesIO()
    card.save(out, "PNG")
    return out.getvalue()
