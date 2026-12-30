"""Pure Pillow rendering for the welcome card.

This module owns the image-drawing half of the welcome system: given plain
values (avatar bytes, a display name, a member count, a background colour) it
returns a PNG ``BytesIO``. It deliberately knows nothing about discord or the
cog so the rendering stays testable and side-effect free; the cog fetches the
avatar bytes and delegates here, then ships the buffer as a discord.File.
"""

import io
import re

from PIL import Image, ImageDraw, ImageOps

from cogs.community.leveling import rank_card
from tools import card_fonts, card_themes

# Reuse a TTF already shipped with the bot (see cogs/fun/fun.py); fall back to
# PIL's bitmap default if the file is missing so a render never hard-fails.
FONT_PATH = "ressources/fonts/impact.ttf"


# Yasuho+ custom lines: bounded on input (modal, dashboard) and again on render.
MAX_LINE_LENGTH = 60
# Cap of the filled line, so a long display name cannot blow the text up.
_MAX_FILLED_LENGTH = 120
# Tried in this order until the greeting fits, on one row and then on two.
_TITLE_SIZES = (38, 34, 30)
_TWO_ROW_SIZES = (30, 26)
# Where the rows of the greeting, then the line under them, are written.
_BASELINES = {1: (91, 132), 2: (72, 108, 145)}
# Darkening laid over a custom background so the text stays readable.
_BACKGROUND_SCRIM = (0, 0, 0, 140)


_PLACEHOLDER = re.compile(r"\{(user|server|count)\}")


def fill_template(template, user, server, count):
    """Fill a custom line: literal one-pass substitution of {user}/{server}/{count}.

    Never ``str.format``: the template is user text, so "{0}" or
    "{user.__class__}" must come out literally. Returns ``None`` for an empty
    template (the caller draws the stock line).
    """

    text = " ".join(str(template or "").split())[:MAX_LINE_LENGTH]
    if not text:
        return None
    values = {"user": str(user), "server": str(server), "count": str(count)}
    # One pass: a substituted value is never scanned for placeholders again.
    text = _PLACEHOLDER.sub(lambda m: values[m.group(1)], text)
    # Collapse after substitution: a newline in a name would make Pillow's
    # textlength raise on multiline text.
    return " ".join(text.split())[:_MAX_FILLED_LENGTH] or None


def _title(letters, before, name, after, available):
    """The pen and the one or two rows of the greeting, ``name`` in the middle of it.

    A long greeting gets smaller letters, then a second row; only what still does not
    fit is left out, from the name and never from the words around it.
    """

    for size in _TITLE_SIZES:
        pen = card_fonts.Pen(letters, FONT_PATH, size)
        if pen.width(before + name + after) <= available:
            return pen, [before + name + after]
    if before:
        cuts = [(before.rstrip(), name)]
    else:  # a line of the server's own: any space will do
        spaces = [at for at, letter in enumerate(name) if letter == " "]
        cuts = [(name[:at], name[at + 1 :]) for at in spaces]
    for size in _TWO_ROW_SIZES:
        pen = card_fonts.Pen(letters, FONT_PATH, size)
        cuts = [cut for cut in cuts if pen.width(cut[0]) <= available] or [("", name)]
        first, rest = min(
            cuts, key=lambda cut: max(pen.width(cut[0]), pen.width(cut[1] + after))
        )
        if pen.width(rest + after) <= available:
            break
    else:
        first, rest = cuts[-1]
    rows = [first, pen.shorten(rest, available, after)]
    return pen, [row for row in rows if row]


def _cover_background(background_bytes, size):
    """The stored image cover-fitted to ``size`` under a dark scrim, or None.

    ``ImageOps.fit`` crops before it resizes, so an odd-aspect source never
    builds a huge intermediate. Any decode failure means "no background".
    """

    try:
        with Image.open(io.BytesIO(background_bytes)) as source:
            if source.width * source.height > rank_card._pixel_ceiling():
                return None
            fitted = ImageOps.fit(
                source.convert("RGBA"), size, Image.LANCZOS, centering=(0.5, 0.5)
            )
    except Exception:
        return None
    return Image.alpha_composite(fitted, Image.new("RGBA", size, _BACKGROUND_SCRIM))


def render_card(
    avatar_bytes,
    display_name,
    member_count,
    bg_rgb,
    style=card_themes.DEFAULT.welcome,
    background_bytes=None,
    greeting=None,
    subtitle=None,
    stock=("Welcome {member}!", "Member #{count}"),
):
    """Render a welcome card and return it as a PNG ``BytesIO``.

    Parameters are plain values so this function is pure and never touches the
    event loop. ``avatar_bytes`` is the raw avatar image data, ``display_name``
    the greeting target, ``member_count`` the member ordinal, and ``bg_rgb`` an
    (r, g, b) tuple for the card background. The next three are the Yasuho+ extras,
    all optional: stored background bytes (drawn instead of the flat colour), and
    already-filled ``greeting`` / ``subtitle`` lines (see :func:`fill_template`). The
    text colour rides on ``style``. ``stock`` holds the two lines of a server without
    its own, in its language: this runs in a worker thread, where no language is set.
    """

    width, height = 640, 200
    size = 128
    ring = 6
    card = None
    if background_bytes:
        card = _cover_background(background_bytes, (width, height))
    if card is None:
        card = Image.new("RGBA", (width, height), bg_rgb + (255,))
    draw = ImageDraw.Draw(card)

    # Avatar drawn in a circle, with a white ring behind it. The mask is
    # built at 4x then downscaled so the circle edge stays smooth.
    avatar = (
        Image.open(io.BytesIO(avatar_bytes))
        .convert("RGBA")
        .resize((size, size), Image.LANCZOS)
    )
    mask = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4, size * 4), fill=255)
    mask = mask.resize((size, size), Image.LANCZOS)

    avatar_x = 36
    avatar_y = (height - size) // 2
    draw.ellipse(
        (
            avatar_x - ring,
            avatar_y - ring,
            avatar_x + size + ring,
            avatar_y + size + ring,
        ),
        fill=style.ring + (255,),
    )
    disc = Image.new("RGBA", (size, size), bg_rgb + (255,))  # behind a see-through one
    disc.alpha_composite(avatar)
    card.paste(disc, (avatar_x, avatar_y), mask)

    text_x = avatar_x + size + ring + 28
    available = width - text_x - 24

    welcome_line, member_line = stock
    greeting = greeting and card_fonts.clean(greeting, FONT_PATH)[0]
    if greeting:
        title = ("", greeting, "")
    else:
        before, _name, after = welcome_line.partition("{member}")
        title = (before, display_name, after)
    subtitle = subtitle and card_fonts.clean(subtitle, FONT_PATH)[0]
    sub_text = subtitle or member_line.replace("{count}", str(member_count))
    # Chosen for all the letters of the card, so that its lines look alike.
    letters = "".join(title) + sub_text
    pen, rows = _title(letters, *title, available)
    look = {"fill": style.text + (255,), "stroke_fill": style.stroke}
    *title_at, sub_at = _BASELINES[len(rows)]
    for row, baseline in zip(rows, title_at):
        pen.write(draw, text_x, baseline, row, stroke_width=2, **look)
    pen = card_fonts.Pen(letters, FONT_PATH, 24)
    sub_text = pen.shorten(sub_text, available)
    pen.write(draw, text_x, sub_at, sub_text, stroke_width=1, **look)

    buf = io.BytesIO()
    card.convert("RGB").save(buf, "PNG")
    buf.seek(0)
    return buf
