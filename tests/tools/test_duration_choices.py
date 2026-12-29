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
@pytest.mark.parametrize("locale", ["en", "fr", "es", "el", "ja", "zh_CN", "zh_TW"])
def test_nothing_the_command_refuses_is_offered(typed, locale):
    with i18n.locale(locale):
        assert _offered(typed, low=60, high=14 * 86400) == []


@pytest.mark.parametrize(
    "text, seconds, rest",
    [
        ("10m spam", 600, "spam"),
        ("10m, spam", 600, "spam"),
        ("10m", 600, ""),
        ("1h30 spam", 5400, "spam"),
        ("2h30m: Spam ici", 9000, "Spam ici"),
        ("10 minutes, Spam", 600, "Spam"),
        ("1 day.", 86400, ""),
        ("2 jours de pause", 172800, "de pause"),
        ("2 semanas por spam", 1209600, "por spam"),
        ("2 \u03bc\u03ad\u03c1\u03b5\u03c2 spam", 172800, "spam"),
        ("10\u5206\u30b9\u30d1\u30e0", 600, "\u30b9\u30d1\u30e0"),
        ("3\u65e5\u9593\u30df\u30e5\u30fc\u30c8", 259200, "\u30df\u30e5\u30fc\u30c8"),
        ("7 days ban", 604800, "ban"),
        ("10m\nspam", 600, "spam"),
        ("1 h 30 spam", 5400, "spam"),
        ("1h 30 spam", 5400, "spam"),
        ("1d 12h spam", 129600, "spam"),
        ("1 hour 30 minutes spam", 5400, "spam"),
        ("2 jours et 12 heures, spam", 216000, "spam"),
        # A second duration that is not smaller belongs to the reason.
        ("10m 2 days of spam", 600, "2 days of spam"),
        ("1h 24/7 spam", 3600, "24/7 spam"),
        ("2 hrs spam", 7200, "spam"),
        ("1 wk x", 604800, "x"),
        ("10 mn spam", 600, "spam"),
        ("90 s spam", 90, "spam"),
        ("2 sem x", 1209600, "x"),
        ("10\u5206\u9593\u30df\u30e5\u30fc\u30c8", 600, "\u30df\u30e5\u30fc\u30c8"),
    ],
)
def test_a_duration_in_front_of_a_reason_is_read(text, seconds, rest):
    assert duration_choices.leading_duration(text) == (seconds, rest)


@pytest.mark.parametrize(
    "text",
    [
        None, "", "spam", "spam 10m", "2 he said", "3 mi amigo", "2 se pelean",
        "3 d'affil\u00e9e", "2x spam", "1st offence", "24/7 spam", "3 warnings already", "10",
        "24h/24 spam", "7j/7 spam", "3D porn", "2 day-old account", "1 h4x link", "2h-3h",
        "1\u65e5\u4e2d\u30b9\u30d1\u30e0", "12\u65e5\u306e\u30b9\u30d1\u30e0", "3\u65e5\u524d\u304b\u3089", "1.5h spam",
    ],
)  # fmt: skip
def test_a_reason_that_only_starts_with_a_number_is_left_alone(text):
    assert duration_choices.leading_duration(text) is None


@pytest.mark.parametrize("text, expected", [
    ("10分钟刷屏", (600, "刷屏")),
    ("10分鐘 洗版", (600, "洗版")),
    ("2个小时，刷屏", (7200, "刷屏")),
    ("3天广告", (259200, "广告")),
    ("1小时30分钟刷屏", (5400, "刷屏")),
    ("1个钟头 刷屏", (3600, "刷屏")),
    ("1小时半 刷屏", (5400, "刷屏")),
    ("1時間半 スパム", (5400, "スパム")),
    ("1天半刷屏", (129600, "刷屏")),
    ("5天連續洗版", None),
    ("24小时不停刷屏", None),
    ("10分钟内刷屏", None),  # spam within ten minutes: the reason
    ("3天前的消息", None),
])
def test_a_chinese_reason_can_start_with_a_duration(text, expected):
    assert duration_choices.leading_duration(text) == expected
