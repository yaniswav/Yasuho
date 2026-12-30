"""The goodbye message (cogs/config/goodbye.py, its config in arrivals.py).

Leaves are fed to the raw listener with a plain User, as Discord does for the many
members the bot has not cached.
"""

import asyncio
import copy
import json
import logging
import types

import discord
import pytest

from cogs.config import arrivals, config_transfer, goodbye
from cogs.config.goodbye import Goodbye, GoodbyePanel
from cogs.config.welcome import Welcome, WelcomeStatusView, _default_config
from cogs.system import dashboard_sync
from tools import i18n, retention, settings

GID = 6161
CID = 877293049194057728  # past 2**53: must survive as a string
SAVED = {"enabled": True, "channel_id": str(CID)}


class _Pool:
    """One guild's settings row."""

    def __init__(self, blob=None):
        self.blob = dict(blob or {})
        self.reads = 0

    async def fetchval(self, query, *args):
        assert "guild_settings" in query
        self.reads += 1
        return json.dumps(self.blob)

    async def fetchrow(self, _query, *_args):
        return None

    async def execute(self, query, _guild_id, key, value):
        assert "guild_settings" in query
        self.blob[key] = json.loads(value)


class _Channel(discord.Object):  # an Object is what a select accepts as a default
    def __init__(self, error=None):
        super().__init__(CID, type=discord.TextChannel)
        self.error = error
        self.sent = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        if self.error:
            raise self.error


class _Guild:
    def __init__(self, channel=None, *, denied=()):
        self.id = GID
        self.name = "Hub"
        self.member_count = 41
        self.preferred_locale = "en-US"
        self.channel = channel or _Channel()
        self.me = types.SimpleNamespace(
            guild_permissions=types.SimpleNamespace(
                view_audit_log="view_audit_log" not in denied,
                ban_members="ban_members" not in denied,
            )
        )

    def get_channel(self, channel_id):
        return self.channel if channel_id == CID else None


def _user(user_id=9, *, bot=False, name="Gone", avatar=None):
    """A real User: no guild, no nickname."""
    data = {"id": str(user_id), "username": "gone", "global_name": name, "discriminator": "0",
            "avatar": avatar, "bot": bot}
    return discord.User(state=types.SimpleNamespace(), data=data)


def _cog(stored=SAVED, *, guild=None, blacklist=()):
    guild = guild or _Guild()
    blob = {} if stored is None else {"goodbye": stored}
    bot = types.SimpleNamespace(
        db_pool=_Pool(blob),
        blacklist=set(blacklist),
        get_guild=lambda guild_id: guild if guild_id == GID else None,
    )
    cog = Goodbye(bot)
    bot.get_cog = {"Goodbye": cog}.get
    return cog, guild


def _leave(cog, user=None):
    return cog.on_raw_member_remove(
        types.SimpleNamespace(guild_id=GID, user=user or _user())
    )


def _entry(action, user_id=9):
    return types.SimpleNamespace(
        action=action, guild=types.SimpleNamespace(id=GID), target=discord.Object(user_id)
    )


@pytest.fixture(autouse=True)
def _cold_settings():
    settings.invalidate_all()
    yield
    settings.invalidate_all()


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    real, seen = asyncio.sleep, []

    async def _sleep(seconds):
        seen.append(seconds)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return seen


# ---------------------------------------------------------------------------
# What is posted
# ---------------------------------------------------------------------------


async def test_a_leave_posts_the_default_goodbye_and_pings_nobody(waits):
    cog, guild = _cog()
    await _leave(cog)
    (sent,) = guild.channel.sent
    assert set(sent) == {"embed", "allowed_mentions"}
    assert sent["embed"].description == "Gone is no longer in Hub."
    assert sent["embed"].thumbnail.url.startswith("https://cdn.discordapp.com/")
    assert sent["allowed_mentions"].to_dict()["parse"] == []
    assert waits == []


def test_the_raw_event_is_the_one_listened_to():
    names = {name for name, _method in Goodbye.__cog_listeners__}
    assert "on_raw_member_remove" in names and "on_member_remove" not in names


async def test_an_embed_and_its_tokens():
    embed = {"title": "Bye {user}", "footer": {"text": "{count}/{membercount} {mention}"}}
    cog, guild = _cog({**SAVED, "embed": embed})
    await _leave(cog)
    (sent,) = guild.channel.sent
    assert sent["embed"].title == "Bye Gone"
    # {mention} is not a goodbye token.
    assert sent["embed"].footer.text == "41/41 {mention}"
    assert sent["embed"].description is None


async def test_text_mode_posts_the_description_alone():
    embed = {"title": "unused", "description": "@everyone {user} left " + "x" * 3000}
    cog, guild = _cog({**SAVED, "mode": "text", "embed": embed})
    await _leave(cog)
    (sent,) = guild.channel.sent
    assert set(sent) == {"content", "allowed_mentions"}
    assert sent["content"].startswith("@everyone Gone left xxx")
    assert len(sent["content"]) == arrivals.MAX_CONTENT
    assert sent["allowed_mentions"].to_dict()["parse"] == []


@pytest.mark.parametrize("mode", ["embed", "text"])
async def test_an_emptied_goodbye_still_says_something(mode):
    cog, guild = _cog({**SAVED, "mode": mode, "embed": {"description": " " if mode == "text" else ""}})
    await _leave(cog)
    (sent,) = guild.channel.sent
    text = sent["content"] if mode == "text" else sent["embed"].description
    assert text == "Gone is no longer in Hub."


@pytest.mark.parametrize("mode", ["embed", "text"])
@pytest.mark.parametrize("embed", [None, {"description": ""}])
async def test_a_leaver_cannot_post_a_link_through_their_name(mode, embed):
    stored = {**SAVED, "mode": mode, **({"embed": embed} if embed else {})}
    cog, guild = _cog(stored)
    await _leave(cog, _user(name="[Free Nitro](https://evil.co)"))
    (sent,) = guild.channel.sent
    text = sent["content"] if mode == "text" else sent["embed"].description
    assert text == "\\[Free Nitro]\\(https\\://evil.co) is no longer in Hub."


async def test_a_name_or_a_server_called_like_a_token_is_left_as_it_is():
    embed = {
        "description": "{user} left {server}",
        "footer": {"text": "{user} left {server}"},
        "thumbnail": "{avatar}",
    }
    cog, guild = _cog({**SAVED, "embed": embed})
    guild.name = "{count}{avatar}"
    await _leave(cog, _user(name="{server}{avatar}"))
    sent = guild.channel.sent[0]["embed"]
    assert sent.description == sent.footer.text == "{server}{avatar} left {count}{avatar}"


async def test_a_name_is_escaped_only_where_the_backslashes_do_not_show():
    embed = {
        "description": "{user}",
        "fields": [{"name": "Who", "value": "{user}"}],
        "author": {"name": "{user}"},
        "footer": {"text": "{user}"},
        "thumbnail": "{avatar}",
    }
    cog, guild = _cog({**SAVED, "embed": embed})
    user = _user(name="cool_guy_", avatar="a_1234")
    await _leave(cog, user)
    sent = guild.channel.sent[0]["embed"]
    assert sent.description == sent.fields[0].value == "cool\\_guy\\_"
    assert sent.author.name == sent.footer.text == "cool_guy_"
    assert sent.thumbnail.url == user.display_avatar.url and "a_1234" in sent.thumbnail.url


# ---------------------------------------------------------------------------
# When nothing is posted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "nonsense",
        {},
        {"channel_id": str(CID)},
        {"enabled": True},
        {**SAVED, "enabled": "true"},
        {**SAVED, "channel_id": "12"},
    ],
)
async def test_off_or_unfinished_posts_nothing(stored):
    cog, guild = _cog(stored)
    await _leave(cog)
    await _leave(cog, _user(10))
    assert guild.channel.sent == []
    assert cog.bot.db_pool.reads == 1, "one cached settings read"


async def test_bots_and_blacklisted_members_leave_quietly():
    cog, guild = _cog(blacklist={2})
    await _leave(cog, _user(1, bot=True))
    await _leave(cog, _user(2))
    assert guild.channel.sent == []


async def test_a_channel_nobody_can_post_in_or_a_server_yasuho_left():
    cog, guild = _cog()
    guild.channel = object()  # a forum has no send
    await _leave(cog)
    cog.bot.get_guild = lambda _guild_id: None
    await _leave(cog)


async def test_a_refusal_from_discord_is_one_log_line(caplog):
    response = types.SimpleNamespace(status=403, reason="x")
    cog, guild = _cog(guild=_Guild(_Channel(discord.Forbidden(response, "no"))))
    await _leave(cog)
    (record,) = [r for r in caplog.records if r.name == goodbye.__name__]
    assert record.levelno == logging.WARNING and record.exc_info is None


async def test_a_mass_departure_does_not_fill_the_channel():
    cog, guild = _cog()
    for user_id in range(40):
        await _leave(cog, _user(user_id + 1))
    assert len(guild.channel.sent) == arrivals.BURST_SIZE - 1


# ---------------------------------------------------------------------------
# Kicks and bans
# ---------------------------------------------------------------------------

SKIPS = {**SAVED, "skip_removed": True}
KICK, BAN = discord.AuditLogAction.kick, discord.AuditLogAction.ban


@pytest.mark.parametrize("stored, posted", [(SAVED, 1), ({**SAVED, "skip_removed": "true"}, 1), (SKIPS, 0)])
@pytest.mark.parametrize("how", ["ban", KICK, BAN])
async def test_a_removal_is_skipped_only_on_demand(stored, posted, how):
    cog, guild = _cog(stored)
    if how == "ban":
        await cog.on_member_ban(guild, _user())
    else:
        await cog.on_audit_log_entry_create(_entry(how))
    await _leave(cog)
    assert len(guild.channel.sent) == posted


async def test_the_removal_may_be_announced_after_the_leave(monkeypatch):
    cog, guild = _cog(SKIPS)

    async def _kick_arrives(seconds):
        assert seconds == goodbye.REMOVAL_GRACE
        await cog.on_audit_log_entry_create(_entry(KICK))

    monkeypatch.setattr(asyncio, "sleep", _kick_arrives)
    await _leave(cog)
    assert guild.channel.sent == []


async def test_a_plain_leave_or_an_unrelated_entry_is_not_a_removal():
    cog, guild = _cog(SKIPS)
    await cog.on_audit_log_entry_create(_entry(KICK, 10))  # somebody else
    await cog.on_audit_log_entry_create(_entry(discord.AuditLogAction.member_update))
    prune = _entry(KICK)
    prune.target = None
    await cog.on_audit_log_entry_create(prune)
    await cog.on_member_ban(types.SimpleNamespace(id=1), _user())  # another server
    await _leave(cog)
    assert len(guild.channel.sent) == 1


# ---------------------------------------------------------------------------
# The config
# ---------------------------------------------------------------------------


async def _first_texts(cog):
    config = await Welcome(cog.bot).get_config(GID)
    goodbye = await cog.get_config(GID)
    return (
        config["embed"]["title"],
        config["embed"]["description"],
        goodbye["embed"]["description"],
    )


FRENCH = (
    "Bienvenue {user} !",
    "Bienvenue sur {server}, {mention} ! Tu es le membre n°{count}.",
    "{user} n'est plus dans {server}.",
)


async def test_the_first_messages_are_in_the_server_s_language():
    """Whatever the language of the person looking at them."""
    cog, guild = _cog(None)
    with i18n.locale("ja"):
        english = await _first_texts(cog)
        guild.preferred_locale = "fr"
        assert await _first_texts(cog) == FRENCH
        cog.bot.db_pool.blob["locale"] = "en"
        settings.invalidate_guild(GID)
        assert await _first_texts(cog) == english
        assert i18n.current_locale.get() == "ja"
    default = _default_config()["embed"]
    assert english[:2] == (default["title"], default["description"])


async def test_a_stored_message_does_not_follow_the_language():
    embed = {"title": "", "description": "Hey"}
    cog, guild = _cog({"embed": embed})
    cog.bot.db_pool.blob["welcome"] = {"embed": embed}
    guild.preferred_locale = "fr"
    assert await _first_texts(cog) == ("", "Hey", "Hey")
    # Switched on without a text of its own: the first one, not an empty message.
    for key in ("welcome", "goodbye"):
        cog.bot.db_pool.blob[key] = {"enabled": True}
    settings.invalidate_guild(GID)
    assert await _first_texts(cog) == FRENCH


async def test_a_first_save_keeps_the_language_it_was_shown_in():
    cog, guild = _cog(None)
    guild.preferred_locale = "fr"
    welcome_cog = Welcome(cog.bot)
    config = await welcome_cog.get_config(GID)
    base = copy.deepcopy(config)
    config["enabled"] = True
    await welcome_cog.save_changes(GID, base, config)
    guild.preferred_locale = "en-US"
    settings.invalidate_guild(GID)
    assert (await _first_texts(cog))[:2] == FRENCH[:2]


def test_the_config_is_read_strictly_and_keeps_what_it_does_not_know():
    assert arrivals.merge_goodbye(None) == arrivals.default_goodbye()
    config = arrivals.merge_goodbye(
        {"channel_id": "nope", "enabled": 1, "mode": "card", "skip_removed": 1, "embed": 4, "later": {"a": 1}}
    )
    assert config == {**arrivals.default_goodbye(), "later": {"a": 1}}


async def test_a_dashboard_save_applies_at_once_and_goes_with_the_server():
    cog, guild = _cog(None)
    await _leave(cog)
    cog.bot.db_pool.blob["goodbye"] = SAVED
    payload = json.dumps({"kind": "welcome", "guildId": str(GID)})
    assert await dashboard_sync.dispatch(cog.bot, payload) == "welcome"
    await _leave(cog)
    assert len(guild.channel.sent) == 1
    assert "guild_settings" in dict(retention.GUILD_DELETE_QUERIES)


def test_config_transfer_types_the_goodbye():
    clean = config_transfer._clean_goodbye
    assert clean({}) == clean(None) == arrivals.default_goodbye()
    cleaned = clean({**SKIPS, "mode": "text", "embed": {"title": 4, "description": "Bye"}, "junk": 1})
    assert cleaned["channel_id"] == CID and cleaned["skip_removed"] and cleaned["mode"] == "text"
    assert cleaned["embed"]["title"] == "" and cleaned["embed"]["description"] == "Bye"
    assert "junk" not in cleaned
    (ref,) = config_transfer.SECTIONS["goodbye"].refs
    assert ref.field == "channel_id"


# ---------------------------------------------------------------------------
# The panel
# ---------------------------------------------------------------------------


def _items(view, kind):
    return [item for item in view.walk_children() if isinstance(item, kind)]


def _text(view):
    return "\n".join(c.content for c in view.children[0].children if hasattr(c, "content"))


async def test_welcome_goodbye_opens_the_panel_and_status_shows_it():
    cog, guild = _cog()
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs["view"])

    ctx = types.SimpleNamespace(guild=guild, author=types.SimpleNamespace(id=1), send=_send)
    welcome_cog = Welcome(cog.bot)
    await Welcome.welcome_goodbye.callback(welcome_cog, ctx)
    await Welcome.welcome_status.callback(welcome_cog, ctx)
    panel, status = sent
    assert isinstance(panel, GoodbyePanel)
    assert "Enabled" in _text(panel) and f"<#{CID}>" in _text(panel)
    assert arrivals.GOODBYE_HINT in _text(panel) and "{mention}" not in _text(panel)
    assert f"**Goodbye message:** <#{CID}>" in _text(status)
    # The greeting itself is still not set up, whatever the goodbye is.
    assert "/welcome panel" in _text(status)


def test_the_status_hint_depends_on_the_greeting_alone():
    config = {**_default_config(), "enabled": True, "channel_id": 5}
    for stored in (None, {"enabled": True}, SAVED):
        view = WelcomeStatusView(_Guild(), config, goodbye=arrivals.merge_goodbye(stored))
        assert "/welcome panel" not in _text(view)


def _panel(stored, **guild_kwargs):
    cog, guild = _cog(stored, guild=_Guild(**guild_kwargs))
    panel = GoodbyePanel(cog, guild, 1, arrivals.merge_goodbye(stored))

    async def _rerender(_interaction):
        return None

    panel._rerender = _rerender
    return panel, cog


async def test_the_panel_saves_only_what_changed():
    panel, cog = _panel(SAVED)
    # Saved from the dashboard while the panel was open.
    cog.bot.db_pool.blob["goodbye"] = {**SAVED, "embed": {"title": "New"}}
    (mode,) = [s for s in _items(panel, discord.ui.Select) if len(s.options) == 2]
    assert [option.value for option in mode.options] == ["embed", "text"]
    mode._values = ["text"]
    await mode.callback(None)
    toggle = next(b for b in _items(panel, discord.ui.Button) if getattr(b, "key", "") == "skip_removed")
    await toggle.callback(None)
    stored = cog.bot.db_pool.blob["goodbye"]
    assert stored["mode"] == "text" and stored["skip_removed"] is True
    assert stored["embed"]["title"] == "New" and stored["channel_id"] == CID


async def test_a_rerendered_panel_is_still_a_goodbye_panel():
    cog, guild = _cog()
    panel = GoodbyePanel(cog, guild, 1, arrivals.merge_goodbye(SAVED))
    edits = []

    async def _edit(*, view):
        edits.append(view)

    panel.message = types.SimpleNamespace(edit=_edit)
    await panel.sync_message()
    assert type(edits[0]) is GoodbyePanel


@pytest.mark.parametrize(
    "stored, denied, says",
    [
        (SAVED, {"view_audit_log", "ban_members"}, None),
        (SKIPS, {"ban_members"}, None),
        (SKIPS, {"view_audit_log"}, "a kick from a leave"),
        (SKIPS, {"view_audit_log", "ban_members"}, "a kick or a ban from a leave"),
    ],
)
async def test_the_panel_says_what_it_cannot_recognise(stored, denied, says):
    panel, _cog_ = _panel(stored, denied=denied)
    text = _text(panel)
    assert (says in text) if says else ("Without View Audit Log" not in text)


async def test_the_preview_is_the_goodbye_of_the_admin():
    cog, guild = _cog()
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs)

    interaction = types.SimpleNamespace(
        user=_user(), guild=guild, followup=types.SimpleNamespace(send=_send)
    )
    await cog.send_preview(interaction, arrivals.merge_goodbye(SAVED))
    assert sent[0]["ephemeral"] and sent[0]["embed"].description == "Gone is no longer in Hub."
