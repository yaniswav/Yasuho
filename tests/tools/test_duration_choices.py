"""Durations offered while typing (tools/duration_choices.py)."""

import pytest

from tools import duration_choices, i18n
from tools.time import ShortTime

PRESETS = ((1, "h"), (1, "d"), (7, "d"))


def _offered(typed, **limits):
    return [
        (choice.name, choice.value)
        for choice in duration_choices.suggest(typed, PRESETS, **limits)
    ]


@pytest.mark.parametrize(
    "typed, values",
    [
        ("", ["1h", "1d", "7d"]),
        ("jour", ["1d", "7d"]),
        ("2 jours", ["2d"]),
        ("2j", ["2d"]),
        ("2 SEMAINES", ["2w"]),
        ("3", ["3m", "3h", "3d", "3w"]),
        ("2d", ["2d"]),
        ("2h30m", ["2h30m"]),
        # Seconds, not "semaines".
        ("30s", ["30s"]),
        ("3 se", ["3w"]),
        # One or several, in the member's language or in English.
        ("1 jours", ["1d"]),
        ("2 jour", ["2d"]),
        ("2 days", ["2d"]),
        ("2 mois", []),
        ("0", []),
        ("bientôt", []),
        ("9" * 200, []),
    ],
)
def test_words_become_what_the_command_reads(typed, values):
    with i18n.locale("fr"):
        offered = _offered(typed)
    assert [value for _name, value in offered] == values
    for value in values:
        ShortTime(value)


def test_the_label_is_in_the_members_language():
    assert _offered("2d") == [("2 days", "2d")]
    with i18n.locale("fr"):
        assert _offered("2d") == [("2 jours", "2d")]


def test_the_limits_of_the_command_are_respected():
    assert _offered("3", low=3600, high=86400 * 3) == [("3 hours", "3h"), ("3 days", "3d")]


@pytest.mark.parametrize("typed", ["30s", "15d", "30d", "1y", "1mo"])
@pytest.mark.parametrize("locale", ["en", "fr", "es", "el", "ja"])
def test_nothing_the_command_refuses_is_offered(typed, locale):
    with i18n.locale(locale):
        assert _offered(typed, low=60, high=14 * 86400) == []
