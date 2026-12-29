"""The slash descriptions are extracted and translated.

Discord shows the strings of the command tree in its picker.
tools/translator.py translates them from the catalogs, and quietly keeps the
English one when it is missing there or too long. So a new command whose text
was never extracted, or never translated, shows up in English for everybody and
nothing says so. The real tree comes from the child process of
tests/test_command_tree_capacity.py.
"""

import gettext
import pathlib

import pytest
from babel.messages.pofile import read_po

from locales.command_strings import _COMMAND_STRINGS
from tests.test_command_tree_capacity import _tree

_LOCALES = pathlib.Path(__file__).resolve().parent.parent / "locales"
_CODES = sorted(p.parts[-3] for p in _LOCALES.glob("*/LC_MESSAGES/yasuho.po"))

# Discord refuses a longer description or choice name.
_DISCORD_LIMIT = 100


def test_the_languages_are_found():
    assert _CODES == ["el", "es", "fr", "ja", "zh_CN", "zh_TW"]


def test_command_strings_match_the_real_tree():
    in_tree = set(_tree()["strings"])
    assert len(in_tree) > 300
    listed = set(_COMMAND_STRINGS)
    assert in_tree == listed, (
        "locales/command_strings.py is out of date: run ?i18ndump, then extract, "
        f"translate and compile.\nMissing: {sorted(in_tree - listed)}\n"
        f"No longer used: {sorted(listed - in_tree)}"
    )


@pytest.mark.parametrize("code", _CODES)
def test_every_command_string_is_translated(code):
    with open(_LOCALES / code / "LC_MESSAGES" / "yasuho.po", "rb") as fp:
        catalog = read_po(fp, locale=code)
    # The bot reads the compiled file, which is easy to forget to rebuild.
    with open(_LOCALES / code / "LC_MESSAGES" / "yasuho.mo", "rb") as fp:
        compiled = gettext.GNUTranslations(fp)
    missing, too_long, not_compiled = [], [], []
    for source in _COMMAND_STRINGS:
        message = catalog.get(source)
        if message is None or message.fuzzy or not message.string:
            missing.append(source)
        elif len(message.string) > _DISCORD_LIMIT:
            too_long.append(source)
        elif compiled.gettext(source) != message.string:
            not_compiled.append(source)
    assert not missing, f"Not translated in {code}: {missing}"
    assert not not_compiled, f"Not compiled in {code}: {not_compiled}"
    assert not too_long, (
        f"Over {_DISCORD_LIMIT} characters in {code}, so shown in English: {too_long}"
    )


def test_every_description_is_one_plain_sentence():
    """discord.py keeps the first line of the docstring only: a sentence that goes on
    below is cut, and a developer's note is shown to everybody."""
    lines = _tree()["help"]
    cut = {name: text for name, text in lines.items() if text and text[-1] not in ".!?"}
    assert not cut
    jargon = ("guild", "fallback", "websocket", "docstring", "1-based")
    assert not {
        name: text
        for name, text in lines.items()
        if any(word in text.lower().replace("{guild}", "") for word in jargon)
    }
