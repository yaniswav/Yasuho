"""Pick a font that can write the text of a card.

The fonts chosen for their look only know Latin letters: a Greek or Japanese name
came out as a row of boxes. Rendering only, no discord import.
"""

from PIL import ImageFont

# M PLUS 1p ExtraBold (SIL Open Font License, see mplus1p-OFL.txt): Latin, Greek,
# Cyrillic and Japanese in one file.
WIDE_FONT_PATH = "ressources/fonts/mplus1p.ttf"
# Noto Sans SC Black (same license, see notosanssc-OFL.txt): both ways of writing
# Chinese. Second, because it is a big file and draws kanji the Chinese way.
CHINESE_FONT_PATH = "ressources/fonts/notosanssc.otf"
_NO_SUCH_LETTER = "\U0010ffff"


def _missing(font, text):
    """How many letters of ``text`` the font draws as its "unknown letter" sign."""
    unknown = font.getmask(_NO_SUCH_LETTER)
    unknown = (unknown.size, bytes(unknown))
    count = 0
    for letter in text:
        if letter.isspace():
            continue
        mask = font.getmask(letter)
        count += (mask.size, bytes(mask)) == unknown
    return count


def font_for(text, path, size):
    """The font at ``path``, or the first other one that writes more of ``text``."""
    try:
        font = ImageFont.truetype(path, size=size)
        missing = _missing(font, text)
        for other_path in (WIDE_FONT_PATH, CHINESE_FONT_PATH):
            if not missing:
                break
            other = ImageFont.truetype(other_path, size=size)
            left = _missing(other, text)
            if left < missing:
                font, missing = other, left
        return font
    except Exception:
        return ImageFont.load_default()
