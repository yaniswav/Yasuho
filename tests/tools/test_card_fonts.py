"""Names the look-only fonts cannot write used to come out as rows of boxes."""

import types

import pytest

from tools import card_fonts

IMPACT = "ressources/fonts/impact.ttf"
PLAYTIME = "ressources/fonts/playtime.ttf"


def _family(text, path):
    return card_fonts.font_for(text, path, 40).getname()[0]


@pytest.mark.parametrize("name, path", [
    *((name, card_fonts.WIDE_FONT_PATH) for name in (
        "Γιώργος", "Жук", "さくら", "山田太郎", "Ada さくら")),
    *((name, card_fonts.CHINESE_FONT_PATH) for name in ("张伟", "Ada 刘芳", "傅丟丟")),
])
def test_a_name_in_another_alphabet_gets_letters(name, path):
    wide = card_fonts.ImageFont.truetype(path, 40)
    assert _family(name, IMPACT) == wide.getname()[0]
    drawn = {bytes(wide.getmask(letter)) for letter in set(name) - {" "}}
    assert len(drawn) == len(set(name) - {" "})  # each letter has its own shape


@pytest.mark.parametrize("name", ["Ada", "Zoé d'Àrç", "Ada 🎮", "", "   "])
def test_a_name_the_usual_font_writes_keeps_its_look(name):
    usual = card_fonts.ImageFont.truetype(IMPACT, 40).getname()[0]
    assert _family(name, IMPACT) == usual


def test_the_hug_font_has_no_accents():
    assert _family("Zoé", PLAYTIME) != _family("Zoe", PLAYTIME)


def test_a_missing_file_still_draws():
    assert card_fonts.font_for("Ada", "nowhere.ttf", 20) is not None


@pytest.mark.parametrize("shown, written", [
    ("Sora", "Sora"),
    ("Zoe\u0301", "Zoé"),  # the accent typed apart
    ("Sora 🌸", "Sora"),
    ("꧁ Sora ꧂", "Sora"),
    ("👨\u200d👩\u200d👧 Ada\ufe0f", "Ada"),
    ("𝓢𝓸𝓻𝓪", "Sora"),
    ("소라", "소라"),
    ("محمد", "محمد"),
    ("สมชาย", "สมชาย"),
    ("გიორგი", None),  # letters no font has: not half a name
    ("🌸", None),
    ("\u3164\u3164", None),  # looks empty
    ("Sora \u3164\x07", "Sora"),
    ("\ufdfd", None),  # a whole sentence in one sign: too wide to draw
    ("", None),
])
def test_a_name_is_written_in_letters_some_font_has(shown, written):
    member = types.SimpleNamespace(display_name=shown, name="ada_01")
    assert card_fonts.name_of(member, IMPACT) == (written or "ada_01")


@pytest.mark.parametrize("name", ["소라", "محمد", "สมชาย", "さくら", "刘芳"])
def test_a_line_leaves_no_box(name):
    pen = card_fonts.Pen(f"Welcome {name}!", IMPACT, 38)
    parts = list(pen._parts(f"Welcome {name}!"))
    assert not any(card_fonts._missing(font, part) for part, font in parts)
    assert len(parts) in (1, 3)  # one font for all of it, or the name in its own


def _drawn(text):
    return "".join(drawn for _letter, drawn in card_fonts._in_order(text))


@pytest.mark.parametrize("read, drawn", [
    ("Sora 12!", "Sora 12!"),
    # Meem, hah, meem, dal: first, two middles, last; drawn from the last one on.
    ("محمد", "\ufeaa\ufee4\ufea4\ufee3"),
    ("ل\u064eا", "\ufefb"),  # lam and alef make one sign, the vowel is left out
    ("שלום", "םולש"),
    ("A שלום_דן!", "A ןד_םולש!"),  # the words around stay where they are
    ("שלום 12 דן", "ןד 12 םולש"),  # a number is read from the left
    ("דן 12 Ada", "12 ןד Ada"),
    ("דן ١٢٣", "١٢٣ ןד"),
])
def test_a_name_that_runs_from_the_right(read, drawn):
    assert _drawn(read) == drawn


def test_a_text_is_shortened_from_its_end():
    pen = card_fonts.Pen("Sora", IMPACT, 40)
    assert pen.shorten("Sora", 500, "!") == "Sora!"
    short = pen.shorten("Sora " * 9, 200, "!")
    assert short.startswith("Sora S") and short.endswith("...!")
    assert pen.width(short) <= 200


@pytest.mark.parametrize("name, start", [("สมชาย " * 9, "ส"), ("דן " * 20, "...")])
def test_a_shortened_name_leaves_no_box_in_any_alphabet(name, start):
    pen = card_fonts.Pen(name, IMPACT, 40)
    parts = list(pen._parts(pen.shorten(name, 200)))
    assert "".join(part for part, _font in parts).startswith(start)
    assert not any(card_fonts._missing(font, part) for part, font in parts)
