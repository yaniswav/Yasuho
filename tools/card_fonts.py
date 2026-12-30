"""Write any name on a card.

The fonts chosen for their look only know Latin letters, and Pillow draws what a font
does not know as a box: Greek, Japanese or Korean names, emoji, fancy letters.
Rendering only, no discord import.
"""

import functools
import itertools
import re
import unicodedata

from PIL import ImageFont

# All under the SIL Open Font License, see the *-OFL.txt files beside them.
# M PLUS 1p ExtraBold: Latin, Greek, Cyrillic and Japanese in one file.
WIDE_FONT_PATH = "ressources/fonts/mplus1p.ttf"
# Noto Sans SC Black: both ways of writing Chinese. Second, because it is a big file
# and draws kanji the Chinese way.
CHINESE_FONT_PATH = "ressources/fonts/notosanssc.otf"
KOREAN_FONT_PATH = "ressources/fonts/notosanskr.otf"
ARABIC_FONT_PATH = "ressources/fonts/notosansarabic.ttf"
THAI_FONT_PATH = "ressources/fonts/notosansthai.ttf"
_OTHER_PATHS = (
    WIDE_FONT_PATH,
    CHINESE_FONT_PATH,
    KOREAN_FONT_PATH,
    THAI_FONT_PATH,
    ARABIC_FONT_PATH,
)
_NO_SUCH_LETTER = "\U0010ffff"
# Says that what comes before it runs from the right; never drawn.
_RIGHT_TO_LEFT = "\u200f"
# Letters that show nothing, used for names that look empty.
_BLANKS = frozenset("\u034f\u115f\u1160\u3164\uffa0")


def _open(path, size):
    # BASIC: this file orders right-to-left names itself, nothing else may.
    return ImageFont.truetype(path, size, layout_engine=ImageFont.Layout.BASIC)


def _missing(font, text):
    """The letters of ``text`` the font draws as its "unknown letter" sign."""
    unknown = font.getmask(_NO_SUCH_LETTER)
    unknown = (unknown.size, bytes(unknown))
    missing = set()
    for letter in set(text):
        if letter.isspace():
            continue
        try:
            mask = font.getmask(letter)
            known = (mask.size, bytes(mask)) != unknown
        except OSError:  # one Arabic sign is a whole sentence, too wide to draw
            known = False
        if not known:
            missing.add(letter)
    return missing


def font_for(text, path, size):
    """The font at ``path``, or the first other one that writes more of ``text``."""
    try:
        font = _open(path, size)
        missing = _missing(font, text)
        for other_path in _OTHER_PATHS:
            # The Arabic font knows signs and digits but no Latin letter: as the main
            # font it would leave them in another style than the words around.
            if not missing or other_path == ARABIC_FONT_PATH:
                break
            other = _open(other_path, size)
            left = _missing(other, text)
            if sum(map(text.count, left)) < sum(map(text.count, missing)):
                font, missing = other, left
        return font
    except Exception:
        return ImageFont.load_default()


@functools.lru_cache(maxsize=512)
def clean(text, path):
    """``text`` in letters some font has, and whether all its letters are still there.

    Fancy letters become plain ones; emoji and decorations are left out.
    """
    text = "".join(
        each
        for each in unicodedata.normalize("NFC", text)
        if each.isspace()
        # Control signs, among them what joins emoji together, show nothing.
        or not (each in _BLANKS or unicodedata.category(each) in ("Cc", "Cf"))
    )
    if text.isascii():
        return " ".join(text.split()), True

    def unknown(letters):
        for each in (path, *_OTHER_PATHS):
            if letters:
                letters = _missing(_open(each, 20), letters)
        return letters

    plain = {letter: unicodedata.normalize("NFKC", letter) for letter in unknown(text)}
    lost = unknown("".join(plain.values()))
    whole = True
    for letter, other in plain.items():
        if lost.intersection(other):
            plain[letter] = ""
            whole = whole and unicodedata.category(letter)[0] not in "LN"
    text = "".join(plain.get(each, each) for each in text)
    return " ".join(text.split()), whole


def name_of(member, path):
    """The name of ``member`` to write on a card: their username, which only has plain
    letters, when no font can write the one they show."""
    for name in ("display_name", "name"):
        text, whole = clean(getattr(member, name), path)
        if text and whole:
            return text
    return member.display_name


def _arabic_forms():
    """``{letters: {place in the word: the shape it takes there}}``."""
    forms = {}
    for code in (*range(0xFB50, 0xFC00), *range(0xFE80, 0xFEFD)):
        place, *letters = unicodedata.decomposition(chr(code)).split() or [""]
        letters = "".join(chr(int(letter, 16)) for letter in letters)
        forms.setdefault(letters, {})[place] = chr(code)
    return forms


_ARABIC_FORMS = _arabic_forms()


def _joined(letters):
    """``(letter, the shape it takes among the others)`` for letters in reading order."""
    shapes = [_ARABIC_FORMS.get(letter, {}) for letter in letters]
    joins = [
        "<initial>" in shape and "<final>" in following
        for shape, following in zip(shapes, shapes[1:])
    ]
    for letter, shape, before, after in zip(
        letters, shapes, [False, *joins], [*joins, False]
    ):
        place = (
            "<medial>" if before and after
            else "<final>" if before
            else "<initial>" if after
            else "<isolated>"
        )
        yield letter, shape.get(place, letter)


def _in_order(text):
    """``(letter, what to draw for it)`` from left to right.

    Pillow only joins Arabic letters and turns right-to-left names round with a
    library this server does not have. Vowel signs of those names are left out.
    """
    kinds = "".join(
        {"R": "R", "AL": "R", "L": "L", "EN": "1", "AN": "1", "NSM": "~"}.get(
            unicodedata.bidirectional(letter), " "
        )
        for letter in text
    )
    at = 0
    for match in re.finditer(r"R(?:[^L]*[R1~])?", kinds):
        yield from zip(text[at : match.start()], text[at : match.start()])
        at = match.end()
        part = "".join(
            letter
            for letter, kind in zip(text[match.start() : at], match[0])
            if kind != "~"
        )
        pairs = list(_joined(re.findall("\u0644[\u0622\u0623\u0625\u0627]|.", part)))
        # Numbers are read from the left even there.
        for number, group in itertools.groupby(
            reversed(pairs), lambda pair: pair[0].isdecimal()
        ):
            yield from reversed(list(group)) if number else group
    yield from zip(text[at:], text[at:])


class Pen:
    """Writes ``text``, or parts of it, on one baseline and in as few fonts as it takes.

    The font of :func:`font_for` writes what it can, the other ones the rest.
    """

    def __init__(self, text, path, size):
        self.font = font_for(text, path, size)
        self._others = {}
        left = _missing(self.font, text + ".")  # see shorten
        for other_path in (path, *_OTHER_PATHS):
            if not left:
                break
            other = _open(other_path, size)
            still = _missing(other, left)
            self._others.update(dict.fromkeys(left - still, other))
            left = still

    def _parts(self, text):
        written = (
            (drawn, self._others.get(letter[0], self.font))
            for letter, drawn in _in_order(text)
            if letter != _RIGHT_TO_LEFT
        )
        for font, pairs in itertools.groupby(written, lambda pair: pair[1]):
            yield "".join(drawn for drawn, _font in pairs), font

    def width(self, text):
        return sum(font.getlength(part) for part, font in self._parts(text))

    def shorten(self, text, available, after=""):
        """``text`` then ``after``, with the end of ``text`` left out if it must be."""
        whole = text + after
        while text and self.width(whole) > available:
            text = text[:-1]
            whole = text.rstrip() + "..."
            if unicodedata.bidirectional(text.rstrip()[-1:] or " ") in ("R", "AL"):
                whole += _RIGHT_TO_LEFT  # the dots go where the name ends, on the left
            whole += after
        return whole

    def write(self, draw, x, baseline, text, **look):
        for part, font in self._parts(text):
            draw.text((x, baseline), part, font=font, anchor="ls", **look)
            x += font.getlength(part)
