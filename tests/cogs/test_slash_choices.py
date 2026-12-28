"""Lists to pick from on slash, whose words still work when typed."""

import types

import pytest

from cogs.anilist import helpers, hub
from cogs.community import language, reminders
from cogs.community.birthdays import cog as birthdays
from cogs.utility import utility
from tools import i18n


def _choices(command, name):
    return command.app_command.get_parameter(name).choices


def test_every_status_and_season_offered_is_one_the_command_reads():
    for choice in helpers.STATUS_CHOICES:
        assert helpers._parse_status(choice.value) == choice.value
    assert [c.value for c in helpers.SEASON_CHOICES] == list(helpers.SEASONS)


def test_a_status_can_be_typed_as_the_cards_show_it():
    with i18n.locale("fr"):
        assert helpers._parse_status("terminé") == "COMPLETED"
        assert helpers._parse_status("Abandonne") == "DROPPED"
        assert helpers._parse_status("completed") == "COMPLETED"
        for label in [c.name for c in helpers.STATUS_CHOICES] + ["Reading"]:
            assert helpers._parse_status(i18n._(label))
        assert "`Terminé`" in helpers._status_refusal()
        assert helpers._parse_status("bidule") is None


def test_the_twelve_months_are_offered():
    months = _choices(birthdays.Birthdays.birthday_set, "month")
    assert [month.value for month in months] == list(range(1, 13))


def test_the_server_language_can_be_a_code_or_a_name():
    offered = _choices(language.Language.language_server, "code")
    assert {c.value for c in offered} == set(i18n.LOCALES)
    for choice in offered:
        assert language._named(choice.name) == choice.value
        assert language._named(choice.value) == choice.value
    assert language._named("francais") == "fr"
    assert language._named('"fr"') == language._named("FR") == "fr"
    assert language._named("klingon") is None


@pytest.mark.parametrize(
    "typed, first",
    [
        ("", ("chaque heure", "1h")),
        ("daily", ("chaque jour", "daily")),
        ("2j", ("tous les 2 jours", "2d")),
        ("12 h", ("toutes les 12 heures", "12h")),
        ("5 min", None),
        ("5m", None),
        ("30s", None),
    ],
)
async def test_repeat_is_offered_in_words(monkeypatch, typed, first):
    async def resolve_locale(_bot, **_kwargs):
        return "fr"

    monkeypatch.setattr(i18n, "resolve_locale", resolve_locale)
    interaction = types.SimpleNamespace(
        client=None, user=types.SimpleNamespace(id=1), guild_id=None
    )
    choices = await reminders.Reminder.repeat_autocomplete(None, interaction, typed)
    offered = [(choice.name, choice.value) for choice in choices]
    assert offered[:1] == ([first] if first else [])


# -- /translate --------------------------------------------------------------------


class _Ctx:
    def __init__(self):
        self.sent = []

    def typing(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def send(self, content=None, *, embed=None):
        self.sent.append(content or (embed.description, embed.footer.text))


@pytest.mark.parametrize(
    "source, to, asked, footer",
    [
        ("en", None, ["fr"], "English -> Français"),
        # Already in the member's language: English is the useful one.
        ("fr", None, ["fr", "en"], "Français -> English"),
        ("fr", "fr", ["fr"], "Français -> Français"),
        ("en", "ja", ["ja"], "English -> 日本語"),
        ("xx", None, ["fr"], "xx -> Français"),
        ("pt-PT", None, ["fr"], "Português -> Français"),
        ("", None, ["fr"], "Français"),
    ],
)
async def test_translate_goes_to_the_members_language(source, to, asked, footer):
    targets = []

    async def translated(text, target):
        targets.append(target)
        return f"{text} in {target}", source

    cog = types.SimpleNamespace(_translated=translated)
    ctx = _Ctx()
    with i18n.locale("fr"):
        await utility.Utility.translate.callback(cog, ctx, text="x", to=to)
    assert targets == asked
    assert ctx.sent == [(f"x in {asked[-1]}", footer)]


async def test_an_empty_translation_says_it_failed():
    async def translated(_text, _target):
        return "", "en"

    ctx = _Ctx()
    cog = types.SimpleNamespace(_translated=translated)
    await utility.Utility.translate.callback(cog, ctx, text="hello", to="fr")
    assert ctx.sent == ["Translation failed."]


# -- the AniList page --------------------------------------------------------------


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize(
    "button",
    [
        lambda page: hub._HubBrowseButton(page, "trending"),
        lambda page: hub._HubBrowseButton(page, "seasonal"),
        hub._HubListButton,
        hub._HubStatsButton,
    ],
)
async def test_a_private_page_answers_privately(button, private):
    async def payload(*_args):
        return {"content": "x"}, None

    async def collection(*_args):
        return None, types.SimpleNamespace(message=None)

    async def profile(*_args):
        return None, {"content": "x"}

    async def defer():
        pass

    sent = []

    async def send(**kwargs):
        sent.append(kwargs["ephemeral"])

    cog = types.SimpleNamespace(
        _browse_payload=payload,
        _seasonal_payload=payload,
        _collection_payload=collection,
        _profile_payload=profile,
    )
    interaction = types.SimpleNamespace(
        user=types.SimpleNamespace(id=1),
        channel=None,
        message=types.SimpleNamespace(flags=types.SimpleNamespace(ephemeral=private)),
        response=types.SimpleNamespace(defer=defer),
        followup=types.SimpleNamespace(send=send),
    )
    await button(types.SimpleNamespace(cog=cog)).callback(interaction)
    assert sent == [private]
