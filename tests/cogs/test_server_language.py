"""What the bot says on its own is in the server's language.

A gateway listener runs where the current language is still English, so each of these
messages has to install the server's before it is written. Every test starts from that
state, on a server set to French.
"""

import datetime
import types

import discord
import pytest

from cogs.anilist import helpers
from cogs.community import afk, language, reminders
from cogs.community.leveling.leveling import Leveling
from cogs.config import rooms
from cogs.config.starboard import Starboard
from cogs.moderation import modactions, moderation, modlog, warns
from cogs.system import errors, suggestions
from tools import autoroom, embed_creator, i18n, interactions, settings
from tools.time import human_timedelta

NOW = datetime.datetime(2026, 1, 10, 12, tzinfo=datetime.timezone.utc)
GUILD = types.SimpleNamespace(id=1, name="Chez nous", preferred_locale="en-US")


@pytest.fixture(autouse=True)
def _french_server(monkeypatch):
    async def get_guild(_pool, _guild_id, key, default=None):
        return "fr" if key == "locale" else default

    async def get_user(_pool, _user_id, _key, default=None):
        return default

    monkeypatch.setattr(settings, "get_guild", get_guild)
    monkeypatch.setattr(settings, "get_user", get_user)


def _bot(**attrs):
    return types.SimpleNamespace(db_pool=None, get_guild=lambda _id: GUILD, **attrs)


class _Channel:
    id = 9
    mention = "<#9>"
    guild = GUILD

    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(kwargs.get("embed") or content)


def _user(user_id=5):
    return types.SimpleNamespace(
        id=user_id,
        display_name="Ami",
        mention=f"<@{user_id}>",
        display_avatar=types.SimpleNamespace(url="https://example.com/a.png"),
        created_at=NOW,
        guild=GUILD,
        bot=False,
    )


async def test_level_up(monkeypatch):
    channel = _Channel()
    config = types.SimpleNamespace(
        announce_mode="channel", announce_channel_id=None, announce_template=None
    )
    cog = Leveling.__new__(Leveling)
    cog.bot = _bot()
    # Even from a command typed by someone who reads the bot in Japanese.
    with i18n.locale("ja"):
        await cog._announce_levelup(
            member=_user(), channel=channel, guild=GUILD, config=config,
            new_level=5, granted=[],
        )  # fmt: skip
        assert i18n.current_locale.get() == "ja"
    assert channel.sent == ["<@5> a atteint le niveau **5** !"]


async def test_afk_notice_and_its_duration():
    since = discord.utils.utcnow() - datetime.timedelta(hours=2, seconds=0)

    async def fetchrow(_query, *_args):
        return {"message": "dodo", "since": since}

    channel = _Channel()
    cog = afk.AFK.__new__(afk.AFK)
    cog.bot = types.SimpleNamespace(db_pool=types.SimpleNamespace(fetchrow=fetchrow))
    cog.afk_users = {51: GUILD.id}
    message = types.SimpleNamespace(channel=channel, guild=GUILD, mentions=[_user(51)])
    await cog._notify_one_mention(message)
    (text,) = channel.sent
    assert "dodo" in text and "il y a 2 heures" in text


@pytest.mark.parametrize(
    ("action", "title"),
    [("ban", "Membre banni"), ("unban", "Membre débanni"), ("join", "Membre arrivé")],
)
async def test_mod_log_events(monkeypatch, action, title):
    cog = modlog.ModLog.__new__(modlog.ModLog)
    cog.bot = _bot()
    cog._recent_bans, cog._suppressed, posted = set(), set(), []

    async def enabled(*_args):
        return True

    async def post(_guild, embed):
        posted.append(embed)

    async def no_timer(*_args):
        return None

    cog._enabled, cog.post_action = enabled, post
    monkeypatch.setattr(modactions, "cancel_tempban_timers", no_timer)
    if action == "join":
        await cog.on_member_join(_user())
    else:
        await getattr(cog, f"on_member_{action}")(GUILD, _user())
    assert [embed.title for embed in posted] == [title]


async def test_a_case_card_and_the_reasons_the_bot_writes_itself():
    with i18n.locale("fr"):
        embed = modactions.case_embed(4, "mute", _user(), _user(6), modactions.NO_REASON)
        typed = modactions.case_embed(5, "ban", _user(), _user(6), "Spam")
    assert embed.title == "Cas n°4 - Mise en sourdine"
    assert [field.name for field in embed.fields] == ["Utilisateur", "Modérateur", "Raison"]
    assert embed.fields[2].value == "Aucune raison donnée"
    assert typed.fields[2].value == "Spam"
    # What the database keeps does not depend on who acted.
    assert modactions.NO_REASON == "No reason specified"


async def test_the_unknown_command_reply_is_in_the_members_language(monkeypatch):
    seen = []

    async def pick(_ctx):
        return [(types.SimpleNamespace(qualified_name="play"), "")]

    async def suggest(_self, _ctx, _picked, _surface):
        seen.append(i18n.current_locale.get())

    monkeypatch.setattr(suggestions, "pick", pick)
    monkeypatch.setattr(errors.Errors, "_suggest", suggest)
    cog = errors.Errors.__new__(errors.Errors)
    cog.bot = _bot(get_cog=lambda _name: None)
    ctx = types.SimpleNamespace(
        invoked_with="plya", command=None, guild=GUILD, author=_user()
    )
    await cog._on_command_error(ctx, discord.ext.commands.CommandNotFound())
    assert seen == ["fr"]


async def test_a_text_command_follows_the_guilds_discord_language(monkeypatch):
    async def nothing(_pool, _id, _key, default=None):
        return default

    monkeypatch.setattr(settings, "get_guild", nothing)
    bot = _bot()
    bot.get_guild = lambda _id: types.SimpleNamespace(preferred_locale="fr")
    assert await i18n.resolve_locale(bot, user_id=5, guild_id=1) == "fr"
    # On slash Discord gives the member's own language: English stays English.
    slash = types.SimpleNamespace(locale="en-GB")
    assert (
        await i18n.resolve_locale(bot, user_id=5, guild_id=1, interaction=slash) == "en"
    )
    bot.get_guild = lambda _id: None
    assert await i18n.resolve_locale(bot, user_id=5, guild_id=1) == "en"


async def test_the_default_failure_reply_is_translated(monkeypatch):
    said = []

    async def reply(_interaction, message, **_kwargs):
        said.append(message)

    monkeypatch.setattr(interactions, "reply", reply)
    with i18n.locale("fr"):
        await interactions.notify_failure(None)
        await interactions.notify_failure(None, "Autre chose.")
    assert said[0] != "Something went wrong." and said[1] == "Autre chose."


def test_the_language_menu_preselects_only_what_was_chosen():
    def chosen(current):
        options = language.LanguageSelect(current).options
        return [option.value for option in options if option.default]

    assert chosen(None) == [language.AUTO]
    assert chosen("en") == ["en"]
    assert chosen("fr") == ["fr"]


async def test_automatic_clears_the_choice_and_answers_in_the_language_found(monkeypatch):
    saved, edits = [], []

    async def set_user(_pool, user_id, key, value):
        saved.append((user_id, key, value))

    async def edit_message(**kwargs):
        edits.append(kwargs["content"])

    monkeypatch.setattr(settings, "set_user", set_user)
    view = language.LanguageView(5, "en")
    (menu,) = view.children
    menu._values = [language.AUTO]
    interaction = types.SimpleNamespace(
        client=_bot(), user=_user(), guild_id=1, guild=GUILD, locale="en-US",
        response=types.SimpleNamespace(edit_message=edit_message),
    )  # fmt: skip
    await menu.callback(interaction)
    assert saved == [(5, "locale", None)]
    assert "Français" in edits[0]


def test_durations_are_translated():
    past = NOW - datetime.timedelta(days=8, hours=1)
    with i18n.locale("fr"):
        assert human_timedelta(past, source=NOW) == "il y a 1 semaine, 1 jour et 1 heure"
        assert human_timedelta(past, source=NOW, suffix=False, accuracy=1) == "1 semaine"
        assert human_timedelta(NOW, source=NOW) == "à l'instant"


async def test_starboard_post():
    message = types.SimpleNamespace(
        channel=_Channel(), created_at=NOW, author=_user(), jump_url="https://x.y/1", id=3
    )
    posted = []

    async def fetchrow(*_args):
        return None

    class _Stop(Exception):
        pass

    async def send(embed):
        posted.append(embed)
        raise _Stop

    cog = Starboard(bot=types.SimpleNamespace(db_pool=types.SimpleNamespace(fetchrow=fetchrow)))
    board = types.SimpleNamespace(id=9, send=send)
    with pytest.raises(_Stop):
        await cog._sync_star(message, GUILD, board, 9, 3, 3)
    assert posted[0].fields[0].name == "Source"
    assert "<#9>" in posted[0].description
    assert posted[0].description != "A message in <#9> got starred."


# -- found by the review of the first version ------------------------------------


@pytest.mark.parametrize("own, expected", [(None, "il y a 2 heures"), ("es", "hace 2 horas")])
async def test_a_reminder_speaks_its_author_s_language(monkeypatch, own, expected):
    async def get_user(_pool, _user_id, key, default=None):
        return own if key == "locale" else default

    monkeypatch.setattr(settings, "get_user", get_user)
    channel = _Channel()
    cog = reminders.Reminder.__new__(reminders.Reminder)
    cog.bot = _bot(get_channel=lambda _id: channel)

    async def nobody_gone(*_args):
        return None

    cog._audience_gone = nobody_gone
    row = {
        "id": 1,
        "event": "reminder",
        "created": discord.utils.utcnow() - datetime.timedelta(hours=2),
        "extra": {"channel_id": 9, "author_id": 5, "guild_id": 1, "message": "pain"},
    }
    await cog.call_timer(row)
    (text,) = channel.sent
    assert text.startswith("<@5>") and expected in text and text.endswith("pain")


async def test_a_reminder_survives_a_failed_language_lookup(monkeypatch):
    async def get_user(*_args):
        raise OSError("database away")

    monkeypatch.setattr(settings, "get_user", get_user)
    cog = reminders.Reminder.__new__(reminders.Reminder)
    cog.bot = _bot()
    assert await cog._author_locale({"author_id": 5}) == "en"


async def test_a_room_panel_keeps_the_server_s_language():
    channel = _Channel()
    cog = types.SimpleNamespace(
        bot=_bot(get_channel=lambda _id: None), _owner_of=lambda _id: 5, _room_views={}
    )
    await rooms.TemporaryRooms._post_room_controls(cog, channel, None)
    panel = cog._room_views[9]
    assert "Renommer" in str(panel.to_components())
    # A member who reads the bot in Japanese clicks Lock.
    with i18n.locale("ja"):
        panel._build()
    assert "Renommer" in str(panel.to_components())


async def test_a_warn_removal_is_logged_in_the_server_s_language():
    cog, posted = warns.Warns.__new__(warns.Warns), []
    cog.bot = _bot()

    async def post(_guild, embed):
        posted.append(embed)

    cog._post_modlog = post
    with i18n.locale("ja"):
        await cog._log_warn_removal(
            GUILD, _user(), _user(6), lambda: i18n._("Removed all warns for {member}.")
        )
    (embed,) = posted
    assert embed.title == "Avertissement supprimé"
    assert embed.description.startswith("Tous les avertissements")
    assert [field.name for field in embed.fields] == ["Utilisateur", "Modérateur"]


async def test_an_edited_case_is_shown_in_the_server_s_language():
    cog = moderation.Moderation.__new__(moderation.Moderation)
    cog.bot = _bot()
    cog._case_record_embed = lambda _guild, _row: discord.Embed(title=i18n._("Reason"))
    with i18n.locale("ja"):
        embed = await cog._updated_case_embed(GUILD, {}, _user())
    assert (embed.title, embed.fields[0].name) == ("Raison", "Mis à jour par")


async def test_menus_built_from_a_table_are_translated():
    with i18n.locale("fr"):
        menu = embed_creator.make_edit_select(None)
        assert menu.placeholder == "Modifier l'embed..."
        assert [o.label for o in menu.options][:3] == ["Titre", "Description", "Couleur"]
        assert "Arrivées de membres" in modlog._event_lines({"join"})[0]
        assert autoroom.slot_value_label(0) == "Illimité"
        assert "illimitée" in autoroom.summarise_hub({})


def test_anilist_words_are_translated():
    manga = {"type": "MANGA"}
    with i18n.locale("fr"):
        assert helpers._status_label("CURRENT", manga) == "En cours de lecture"
        assert helpers._media_unit(manga, plural=True) == "chapitres"
        assert helpers._api_word("SIDE_STORY") == "Histoire parallèle"
        assert helpers._api_word("WINTER") == "Hiver"
        assert helpers._api_word("NEW_THING") == "New Thing"


def test_reasons_written_by_the_bot_are_translated_in_the_warnings():
    view = types.SimpleNamespace(
        member=_user(), index=0, page_count=1, warns=[{}], _mod_text=str,
        _page_slice=lambda: [
            {"case_number": 3, "reason": modactions.INVITE_REASON,
             "moderator_id": 6, "created_at": NOW}
        ],
    )  # fmt: skip
    with i18n.locale("fr"):
        text = warns.WarningsView.embed(view).description
        assert i18n._(modactions.INVITE_REASON) != modactions.INVITE_REASON
        assert i18n._(modactions.INVITE_REASON) in text
