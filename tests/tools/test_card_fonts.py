"""Names the look-only fonts cannot write used to come out as rows of boxes."""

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
