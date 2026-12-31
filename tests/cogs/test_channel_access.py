"""A channel Yasuho cannot write in is refused when it is chosen.

Every setting below used to answer with its normal confirmation and then post
nothing at all. ``channel`` and ``guild`` are also the stand-ins the older tests of
these commands use.
"""

import types

import discord
import pytest

from tests.cogs.test_music_lyrics import _timed_result

from cogs.anilist import feed, feed_views
from cogs.community import reminders
from cogs.config import arrivals, buttonroles, goodbye, reactionroles, starboard, twitch, welcome
from cogs.config.rolemenus import valid_emoji
from cogs.moderation import modlog
from cogs.music import lyrics
from cogs.music.music import Music
from tools import channel_access

ALL = discord.Permissions.all()


PERSON = types.SimpleNamespace(id=2)  # who runs the command


def channel(channel_id=5, person=ALL, **perms):
    """A text channel where Yasuho has everything, except what ``perms`` turns off.

    ``person`` is what the one who runs the command may do there.
    """

    granted = discord.Permissions(ALL.value)
    granted.update(**perms)
    return types.SimpleNamespace(
        id=channel_id, mention=f"<#{channel_id}>",
        permissions_for=lambda who: person if who is PERSON else granted,
    )


def guild(*channels, guild_id=1):
    known = {c.id: c for c in channels}
    return types.SimpleNamespace(
        id=guild_id, name="G", me=object(),
        get_channel=known.get, get_channel_or_thread=known.get,
    )


MUTE = channel(5, send_messages=False)
NO_EMBED = channel(5, embed_links=False)


class _Pool:
    def __init__(self):
        self.calls = []

    async def _call(self, sql, *args):
        self.calls.append(sql)

    fetchrow = fetchval = execute = fetch = _call

    def acquire(self):
        self.calls.append("acquire")
        raise AssertionError("nothing may be written")


class _Ctx:
    interaction = None

    def __init__(self, where, here=None):
        self.guild = guild(where)
        self.channel = here or where
        self.author = PERSON
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)

    async def defer(self, **kwargs):
        pass


class _Interaction:
    def __init__(self, where=MUTE):
        self.guild = guild(where)
        self.user = PERSON
        self.sent = []
        self.done = False
        self.response = types.SimpleNamespace(
            is_done=lambda: self.done, send_message=self._send, defer=self._send
        )
        self.followup = types.SimpleNamespace(send=self._send)

    async def _send(self, content=None, **kwargs):
        self.done = True
        self.sent.append(content)


def _bot():
    return types.SimpleNamespace(db_pool=_Pool())


def _refused(sent, *names):
    (text,) = sent
    assert text.startswith("I'm missing permissions in <#5>: " + ", ".join(names) + ".")


def test_only_what_is_missing_is_named():
    assert channel_access.refusal(guild(), channel(5)) is None
    assert channel_access.refusal(guild(), NO_EMBED) is None
    assert "Embed Links" in channel_access.refusal(guild(), NO_EMBED, "embed_links")
    assert "pick another one" in channel_access.refusal(guild(), 404)


def test_a_thread_needs_its_own_permission():
    thread = object.__new__(discord.Thread)
    answers = [discord.Permissions(view_channel=True, send_messages=True)]
    cls = type("T", (discord.Thread,), {"permissions_for": lambda self, me: answers[0]})
    thread = object.__new__(cls)
    assert channel_access.missing_permissions(thread, None) == ["Send Messages in Threads"]
    answers[0] = discord.Permissions(view_channel=True, send_messages_in_threads=True)
    assert channel_access.missing_permissions(thread, None) == []


@pytest.mark.parametrize("kind", ["modlog", "welcome", "twitch", "starboard", "board", "feed"])
async def test_a_command_refuses_the_channel_and_stores_nothing(kind):
    bot, ctx = _bot(), _Ctx(MUTE)
    if kind == "modlog":
        await modlog.ModLog.modlog_set.callback(modlog.ModLog(bot), ctx, MUTE)
    elif kind == "welcome":
        cog = types.SimpleNamespace(bot=bot)
        await welcome.Welcome.welcome_set.callback(cog, ctx, MUTE, message="Hi")
    elif kind == "twitch":
        async def get_config(_guild_id):
            return {"style": "text"}

        cog = types.SimpleNamespace(bot=bot, get_config=get_config)
        await twitch.Twitch.twitch_watch.callback(
            cog, ctx, types.SimpleNamespace(id=3, mention="m"), MUTE
        )
    elif kind == "starboard":
        await starboard.Starboard.starboard_set.callback(
            starboard.Starboard(bot), ctx, MUTE, 3
        )
    elif kind == "board":
        await starboard.Starboard.starboard_add.callback(
            starboard.Starboard(bot), ctx, MUTE, "\u2764", 3
        )
    else:
        cog = types.SimpleNamespace(bot=bot)
        await feed.AniListFeed.anilistfeed_set.callback(cog, ctx, MUTE)
    _refused(ctx.sent, "Send Messages")
    assert bot.db_pool.calls == []


def _picked(cls, panel, monkeypatch):
    select = cls(panel)
    monkeypatch.setattr(cls, "values", [types.SimpleNamespace(id=5)])
    return select


@pytest.mark.parametrize("kind", ["modlog", "welcome", "twitch", "feed"])
async def test_a_panel_refuses_the_channel_and_keeps_the_old_one(kind, monkeypatch):
    # A bare namespace: anything the callback would save through is missing, and
    # would show up as a second answer.
    panel = types.SimpleNamespace(
        guild=guild(MUTE), config={"channel_id": None}, channel_id=None,
        selected_channel_id=None, cog=types.SimpleNamespace(),
        channel_needs=tuple,
    )
    cls = {
        "modlog": modlog.LogChannelSelect,
        "welcome": welcome.WelcomeChannelSelect,
        "twitch": twitch.TwitchChannelSelect,
        "feed": feed_views._FeedChannelSelect,
    }[kind]
    interaction = _Interaction()
    await _picked(cls, panel, monkeypatch).callback(interaction)
    _refused(interaction.sent, "Send Messages")
    assert panel.config["channel_id"] is None and panel.channel_id is None


@pytest.mark.parametrize("style,refused", [("embed", True), ("text", False)])
async def test_a_twitch_alert_needs_embed_links_only_for_an_embed(
    monkeypatch, style, refused
):
    saved = []

    async def save(_guild_id, config):
        saved.append(config["channel_id"])

    async def rerender(_interaction):
        pass

    panel = types.SimpleNamespace(
        guild=guild(NO_EMBED), config={"channel_id": None, "style": style},
        cog=types.SimpleNamespace(save=save), _rerender=rerender,
    )
    interaction = _Interaction(NO_EMBED)
    await _picked(twitch.TwitchChannelSelect, panel, monkeypatch).callback(interaction)
    assert (saved == []) is refused is bool(interaction.sent)
    if refused:
        _refused(interaction.sent, "Embed Links")


def test_only_an_embed_goodbye_needs_embed_links():
    def needs(cls, mode):
        return cls.channel_needs(types.SimpleNamespace(config={"mode": mode}))

    assert needs(goodbye.GoodbyePanel, arrivals.MODE_EMBED) == ("embed_links",)
    assert needs(goodbye.GoodbyePanel, "text") == ()
    # A refused welcome embed is sent again as plain text.
    assert needs(welcome.WelcomePanel, arrivals.MODE_EMBED) == ()


def test_a_hidden_channel_does_not_blame_the_other_permissions():
    hidden = channel(5, view_channel=False, send_messages=False, embed_links=False)
    assert channel_access.missing_permissions(hidden, None, "embed_links") == ["View Channel"]


async def test_the_starboard_form_refuses_the_channel(monkeypatch):
    bot = _bot()
    modal = starboard.StarboardSetModal(starboard.Starboard(bot), threshold=3)
    modal.threshold_input._value = "3"
    monkeypatch.setattr(
        type(modal.channel_select), "values", [types.SimpleNamespace(id=5)]
    )
    interaction = _Interaction(NO_EMBED)
    await modal.on_submit(interaction)
    _refused(interaction.sent, "Embed Links")
    assert bot.db_pool.calls == []


@pytest.mark.parametrize("when", [None, "10m tea"])
async def test_remind_refuses_before_storing_or_opening_the_form(when):
    bot, ctx = _bot(), _Ctx(MUTE)
    cog = types.SimpleNamespace(bot=bot)
    await reminders.Reminder.remind.callback(cog, ctx, None, when=when)
    _refused(ctx.sent, "Send Messages")
    assert bot.db_pool.calls == []


# --- the mod-log card and panel -----------------------------------------------


def _text(view):
    return "\n".join(getattr(i, "content", "") for i in view.walk_children())


@pytest.mark.parametrize("where", [[], [MUTE], [NO_EMBED]])
def test_the_modlog_never_claims_to_work_where_it_cannot_write(where):
    status = _text(modlog.ModLogStatusView(guild(*where), 5, None))
    assert "Enabled" not in status and "Nothing is logged right now." in status
    panel = _text(
        modlog.ModLogPanel(None, guild(*where), 2, channel_id=5, events=None)
    )
    assert "\u26a0" in panel


def test_the_modlog_stays_quiet_when_all_is_well():
    status = _text(modlog.ModLogStatusView(guild(channel(5)), 5, None))
    assert "Enabled" in status and "\u26a0" not in status
    panel = _text(
        modlog.ModLogPanel(None, guild(channel(5)), 2, channel_id=5, events=None)
    )
    assert "\u26a0" not in panel


# --- reaction roles and button roles ------------------------------------------


def _http(cls, status, code):
    response = types.SimpleNamespace(status=status, reason="")
    return cls(response, {"code": code, "message": "no"})


class _Message:
    def __init__(self, error=None):
        self.error = error

    async def add_reaction(self, emoji):
        if self.error:
            raise self.error


def _where(message):
    async def fetch_message(mid):
        if isinstance(message, Exception):
            raise message
        return message

    return types.SimpleNamespace(mention="<#5>", fetch_message=fetch_message)


class _Rows:
    def __init__(self):
        self.stored = []

    async def fetch(self, _sql, *_args):
        return []

    async def fetchval(self, sql, *args):
        self.stored.append(args)
        return args[2]


async def _add(message, emoji):
    cog = reactionroles.ReactionRoles(types.SimpleNamespace(db_pool=_Rows()))
    role = types.SimpleNamespace(id=7)
    try:
        embed = await cog._persist_reaction_role(
            guild(), _where(message), 99, emoji, role
        )
    except reactionroles.ReactionRoleRefused as exc:
        assert cog.cache == {} and cog.bot.db_pool.stored == []
        return str(exc)
    assert cog.bot.db_pool.stored and cog.cache
    return embed.description


UNKNOWN_EMOJI = _http(discord.HTTPException, 400, 10014)


@pytest.mark.parametrize(
    "message,emoji,says",
    [
        (_http(discord.NotFound, 404, 10008), "🎉", "can't find that message"),
        (_http(discord.Forbidden, 403, 50001), "🎉", "can't find that message"),
        (_Message(UNKNOWN_EMOJI), ":tada:", "different emoji"),
        (_Message(UNKNOWN_EMOJI), "\u2014", "different emoji"),
        (_Message(_http(discord.Forbidden, 403, 50013)), "hello", "different emoji"),
        # Kept, with a word about the reaction she could not add.
        (_Message(UNKNOWN_EMOJI), "<:far:123456789012345678>", "React with that emoji"),
        (_Message(_http(discord.Forbidden, 403, 50013)), "🎉", "React with that emoji"),
        (_Message(), "🎉", None),
    ],
)
async def test_a_reaction_role_that_cannot_work_is_not_confirmed(message, emoji, says):
    text = await _add(message, emoji)
    assert text is None if says is None else says in text


@pytest.mark.parametrize("emoji,kept", [(":tada:", False), ("1\ufe0f\u20e3", True), ("", True)])
async def test_a_button_role_checks_its_emoji(emoji, kept):
    rendered = []

    async def _rerender(interaction):
        rendered.append(1)

    builder = types.SimpleNamespace(config={"buttons": []}, _rerender=_rerender)
    modal = buttonroles.AddButtonModal(
        builder, types.SimpleNamespace(id=7, name="R", mention="@R")
    )
    modal.emoji_field._value = emoji
    interaction = _Interaction()
    await modal.on_submit(interaction)
    assert bool(builder.config["buttons"]) is kept is bool(rendered)
    assert bool(interaction.sent) is not kept


@pytest.mark.parametrize("emoji", ["#\ufe0f\u20e3", "👨‍👩‍👧‍👦", "👩🏽‍❤️‍💋‍👨🏽"])
def test_long_and_keycap_emoji_are_emoji(emoji):
    assert valid_emoji(emoji)
    assert not valid_emoji("12") and not valid_emoji("#")


# --- synced lyrics --------------------------------------------------------------


async def test_follow_along_does_not_blame_other_servers_for_a_refused_post(monkeypatch):
    async def _refuse(self):
        raise _http(discord.Forbidden, 403, 50013)

    monkeypatch.setattr(lyrics.SyncedLyricsSession, "start", _refuse)
    ceiling = types.SimpleNamespace(
        acquire=lambda gid: True, release=lambda gid: released.append(gid)
    )
    released = []
    cog = types.SimpleNamespace(lyrics_sessions=lyrics.LyricsSessions(ceiling))
    player = types.SimpleNamespace(
        home=MUTE, channel=types.SimpleNamespace(guild=guild()), current=None
    )
    code = await Music._start_lyrics_follow(cog, player, _timed_result(), None)
    assert code == lyrics.START_UNAVAILABLE
    assert released and cog.lyrics_sessions.count() == 0
