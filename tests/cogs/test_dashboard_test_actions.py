"""The "Send a test" executors (cogs/system/dashboard_test_actions.py).

Welcome runs through the real ``get_config`` / ``build_greeting``: the point of the
test message is that it is the greeting a join would post.
"""

import json
import types

import discord
import pytest

from cogs.anilist.airing import AiringCard, sample_airing_card
from cogs.config.goodbye import Goodbye
from cogs.config.welcome import Welcome
from cogs.system import dashboard_actions
from cogs.system import dashboard_test_actions as ta
from tools import settings

GID = 100
CID = 877293049194057728  # past 2**53: must survive as a string


def _http(cls=discord.HTTPException, status=500):
    return cls(types.SimpleNamespace(status=status, reason="x"), "boom")


class _Channel:
    def __init__(self, *, denied=(), error=None, actor_denied=()):
        self.id = CID
        self.actor_denied = set(actor_denied)
        self.denied = set(denied)
        self.error = error
        self.sent = []

    def permissions_for(self, member):
        denied = self.denied if member is self.guild.me else self.actor_denied
        return type("P", (), {"__getattr__": lambda _s, name: name not in denied})()

    async def send(self, **kwargs):
        self.sent.append(kwargs)
        if self.error:
            raise self.error
        return types.SimpleNamespace(id=CID + 1)


class _Forum:
    id = CID


class _Guild:
    def __init__(self, channel=None):
        self.id = GID
        self.name = "Hub"
        self.member_count = 3
        self.preferred_locale = "en-US"
        self.me = object()
        self.channel = channel
        if channel is not None and not hasattr(channel, "guild"):
            channel.guild = self

    def get_channel(self, channel_id):
        return self.channel if channel_id == CID else None

    get_channel_or_thread = get_channel


class _Pool:
    def __init__(self, welcome=None, *, feeds=((GID, CID),), **others):
        self.welcome = welcome
        self.others = others
        self.feeds = set(feeds)

    async def fetchval(self, query, *args):
        if "anilist_feeds" in query:
            return True if args in self.feeds else None
        assert "guild_settings" in query
        blob = {} if self.welcome is None else {"welcome": self.welcome}
        return json.dumps({**blob, **self.others})

    async def fetchrow(self, _query, *_args):
        return None


def _actor(guild, *, manage=True):
    return types.SimpleNamespace(
        id=9,
        mention="<@9>",
        display_name="Admin",
        display_avatar=types.SimpleNamespace(url="https://cdn/a.png"),
        guild=guild,
        guild_permissions=types.SimpleNamespace(manage_guild=manage),
    )


class _Bot:
    def __init__(self, guild, pool, *, card="card", welcome=True):
        self.db_pool = pool
        self.guild = guild
        self.goodbye = Goodbye(self)
        self.renders = 0
        self.cog = Welcome(self) if welcome else None

        async def _render(member, config=None):
            self.renders += 1
            return card

        if welcome:
            self.cog._render_card_file = _render

    def get_guild(self, guild_id):
        return self.guild if self.guild and guild_id == self.guild.id else None

    def get_channel(self, _channel_id):
        return None  # the cache forgets an archived thread

    async def fetch_channel(self, channel_id):
        channel = self.guild.get_channel(channel_id)
        if channel is None:
            raise _http(status=404)
        return channel

    def get_cog(self, name):
        return {"Welcome": self.cog, "Goodbye": self.goodbye}.get(name)


@pytest.fixture(autouse=True)
def _clean():
    ta._cooldown._seen.clear()
    settings.invalidate_guild(GID)
    yield
    ta._cooldown._seen.clear()
    settings.invalidate_guild(GID)


_SAVED = {"channel_id": str(CID), "enabled": True}


async def _welcome(channel, saved=_SAVED, *, manage=True, **bot_kwargs):
    guild = _Guild(channel)
    bot = _Bot(guild, _Pool(saved), **bot_kwargs)
    result = await ta._exec_welcome_test(bot, GID, {}, _actor(guild, manage=manage))
    return result, bot


async def _feed(channel, *, manage=True, payload=None, **pool_kwargs):
    guild = _Guild(channel)
    bot = _Bot(guild, _Pool(**pool_kwargs))
    payload = {"channel_id": str(CID)} if payload is None else payload
    return await ta._exec_anilist_feed_test(
        bot, GID, payload, _actor(guild, manage=manage)
    )


_OK = {"ok": True, "channel_id": str(CID), "message_id": str(CID + 1), "warnings": []}


def test_the_kinds_are_in_the_queue_table():
    for kind, executor in ta.EXECUTORS.items():
        assert dashboard_actions._EXECUTORS[kind] is executor
        assert kind in dashboard_actions._ACTOR_KINDS


# ---------------------------------------------------------------------------
# welcome_test
# ---------------------------------------------------------------------------


async def test_welcome_test_posts_the_saved_greeting():
    channel = _Channel()
    result, _bot = await _welcome(channel, {**_SAVED, "embed": {"title": "Hey {user}"}})
    assert result == _OK
    (sent,) = channel.sent
    assert sent["embed"].title == "Hey Admin" and sent["file"] == "card"
    assert sent["content"] == "<@9>"
    assert [u.id for u in sent["allowed_mentions"].users] == [9]
    assert not sent["allowed_mentions"].everyone and not sent["allowed_mentions"].roles


async def test_welcome_test_follows_mode_and_ping_and_works_while_off():
    channel = _Channel()
    result, bot = await _welcome(
        channel, {**_SAVED, "enabled": False, "mode": "text", "ping": False}
    )
    assert result == _OK and bot.renders == 0
    (sent,) = channel.sent
    assert set(sent) == {"content", "allowed_mentions"}
    assert sent["allowed_mentions"].users is False


async def test_welcome_test_reads_a_save_that_was_not_notified_yet():
    settings._cache[(settings._GUILD[0], GID)] = {"welcome": {"channel_id": None}}
    result, _bot = await _welcome(_Channel())
    assert result == _OK


async def test_welcome_test_says_when_the_card_was_left_out():
    result, _bot = await _welcome(_Channel(), card=None)
    assert result == {**_OK, "warnings": ["card_failed"]}
    ta._cooldown._seen.clear()
    result, _bot = await _welcome(_Channel(), {**_SAVED, "card": False}, card=None)
    assert result == _OK


@pytest.mark.parametrize(
    "saved, denied, missing",
    [
        ({}, {"send_messages"}, ["send_messages"]),
        ({}, {"embed_links", "attach_files"}, ["embed_links", "attach_files"]),
        ({"card": False}, {"embed_links", "attach_files"}, ["embed_links"]),
        ({"mode": "card"}, {"embed_links", "attach_files"}, ["attach_files"]),
        ({"mode": "text"}, {"embed_links", "attach_files"}, None),
    ],
)
async def test_welcome_test_names_only_what_this_greeting_needs(saved, denied, missing):
    channel = _Channel(denied=denied)
    result, bot = await _welcome(channel, {**_SAVED, **saved})
    if missing is None:
        assert result == _OK
        return
    assert result == {"ok": False, "error": "forbidden", "missing": missing}
    assert channel.sent == [] and bot.renders == 0


async def test_welcome_test_refusals():
    assert (await _welcome(_Channel(), {"enabled": True}))[0]["error"] == "no_channel"
    assert (await _welcome(_Channel(), None))[0]["error"] == "no_channel"
    assert (await _welcome(None))[0]["error"] == "channel_missing"
    assert (await _welcome(_Forum()))[0]["error"] == "wrong_type"
    assert (await _welcome(_Channel(), welcome=False))[0]["error"] == "engine_unavailable"
    channel = _Channel()
    result, _bot = await _welcome(channel, manage=False)
    assert result == {"ok": False, "error": "actor_missing_manage_guild"}
    assert channel.sent == []


@pytest.mark.parametrize(
    "error, expected",
    [
        (_http(discord.Forbidden, 403), {"error": "forbidden", "missing": []}),
        (_http(discord.NotFound, 404), {"error": "channel_missing"}),
        (_http(status=400), {"error": "greeting_rejected"}),
        (_http(status=500), {"error": "discord_error"}),
    ],
)
async def test_welcome_test_reports_what_discord_answered(error, expected):
    result, _bot = await _welcome(_Channel(error=error))
    assert result == {"ok": False, **expected}


async def test_welcome_test_cooldown_is_taken_by_a_test_not_by_a_refusal():
    assert (await _welcome(_Channel(denied={"send_messages"})))[0]["error"] == "forbidden"
    assert (await _welcome(_Channel()))[0] == _OK
    channel = _Channel()
    result, bot = await _welcome(channel)
    assert result == {"ok": False, "error": "cooldown"}
    assert channel.sent == [] and bot.renders == 0


# ---------------------------------------------------------------------------
# goodbye_test
# ---------------------------------------------------------------------------


async def _goodbye(channel, saved=_SAVED, *, manage=True, loaded=True):
    guild = _Guild(channel)
    bot = _Bot(guild, _Pool(goodbye=saved))
    if not loaded:
        bot.goodbye = None
    return await ta._exec_goodbye_test(bot, GID, {}, _actor(guild, manage=manage))


_NOBODY_LEFT = "-# This is a test sent from the dashboard: nobody left."


async def test_goodbye_test_never_claims_that_the_admin_left():
    channel = _Channel()
    saved = {**_SAVED, "mode": "text", "embed": {"description": "x" * 4000}}
    assert await _goodbye(channel, saved) == _OK
    content = channel.sent[0]["content"]
    assert len(content) == 2000 and content.endswith("x\n" + _NOBODY_LEFT)


@pytest.mark.parametrize("enabled", [True, False])
async def test_goodbye_test_posts_the_saved_goodbye(enabled):
    channel = _Channel()
    saved = {**_SAVED, "enabled": enabled, "embed": {"title": "Bye {user}"}}
    assert await _goodbye(channel, saved) == _OK
    (sent,) = channel.sent
    assert set(sent) == {"content", "embed", "allowed_mentions"}
    assert sent["embed"].title == "Bye Admin"
    assert sent["content"] == _NOBODY_LEFT
    assert sent["allowed_mentions"].to_dict()["parse"] == []


@pytest.mark.parametrize(
    "mode, denied, missing",
    [
        ("embed", {"embed_links", "attach_files"}, ["embed_links"]),
        ("text", {"embed_links", "attach_files"}, None),
        ("text", {"view_channel", "send_messages"}, ["view_channel", "send_messages"]),
    ],
)
async def test_goodbye_test_names_only_what_it_needs(mode, denied, missing):
    channel = _Channel(denied=denied)
    result = await _goodbye(channel, {**_SAVED, "mode": mode})
    if missing is None:
        assert result == _OK and channel.sent[0]["content"]
        return
    assert result == {"ok": False, "error": "forbidden", "missing": missing}
    assert channel.sent == []


async def test_goodbye_test_refusals():
    assert (await _goodbye(_Channel(), {"enabled": True}))["error"] == "no_channel"
    assert (await _goodbye(_Channel(), None))["error"] == "no_channel"
    assert (await _goodbye(None))["error"] == "channel_missing"
    assert (await _goodbye(_Forum()))["error"] == "wrong_type"
    assert (await _goodbye(_Channel(), loaded=False))["error"] == "engine_unavailable"
    assert (await _goodbye(_Channel(), manage=False))["error"] == "actor_missing_manage_guild"
    assert (await _goodbye(_Channel(error=_http(status=400))))["error"] == "goodbye_rejected"


async def test_goodbye_test_reads_a_save_that_was_not_notified_yet():
    settings._cache[(settings._GUILD[0], GID)] = {"goodbye": {"channel_id": None}}
    assert await _goodbye(_Channel()) == _OK


async def test_goodbye_test_has_a_cooldown_of_its_own():
    assert await _goodbye(_Channel()) == _OK
    channel = _Channel()
    assert await _goodbye(channel) == {"ok": False, "error": "cooldown"}
    assert channel.sent == []
    assert (await _welcome(_Channel()))[0] == _OK


# ---------------------------------------------------------------------------
# anilist_feed_test
# ---------------------------------------------------------------------------


def _texts(view):
    return [i.content for i in view.walk_children() if hasattr(i, "content")]


async def test_feed_test_posts_one_card_that_says_it_is_a_test():
    channel = _Channel()
    assert await _feed(channel) == _OK
    (sent,) = channel.sent
    assert set(sent) == {"view", "allowed_mentions"}
    assert sent["allowed_mentions"].to_dict()["parse"] == []
    assert isinstance(sent["view"], AiringCard)
    assert "test sent from the dashboard" in _texts(sent["view"])[-1]


async def test_the_sample_card_has_no_button_or_link():
    # A Seen button here would write an episode to the clicker's AniList list.
    view = sample_airing_card()
    assert not [i for i in view.walk_children() if isinstance(i, discord.ui.Button)]
    assert "Sample anime" in "\n".join(_texts(view))


async def test_feed_test_refusals():
    for bad in ({}, {"channel_id": None}, {"channel_id": "x"}, {"channel_id": str(2**64)}):
        assert (await _feed(_Channel(), payload=bad))["error"] == "bad_channel_id"
    # A channel of this server that is no feed, and another server's feed.
    assert (await _feed(_Channel(), feeds=()))["error"] == "feed_not_found"
    assert (await _feed(_Channel(), feeds=((1, CID),)))["error"] == "feed_not_found"
    assert (await _feed(None))["error"] == "channel_missing"
    assert (await _feed(_Forum()))["error"] == "wrong_type"
    elsewhere = _Channel()
    elsewhere.guild = _Guild()  # a row that names another server's channel
    assert (await _feed(elsewhere))["error"] == "channel_missing"
    assert elsewhere.sent == []
    channel = _Channel(denied={"view_channel"})
    assert await _feed(channel) == {
        "ok": False, "error": "forbidden", "missing": ["view_channel"],
    }
    assert (await _feed(channel, manage=False))["error"] == "actor_missing_manage_guild"
    assert channel.sent == []


async def test_feed_test_in_a_thread_needs_the_thread_permission():
    class _Thread(_Channel, discord.Thread):
        __slots__ = ("__dict__",)
        archived, locked = True, False
        name = "episodes"

        async def edit(self, *, archived):
            self.archived = archived

    thread = _Thread(denied={"send_messages"})
    assert await _feed(thread) == _OK
    assert thread.archived is False  # reopened, as for a real post
    thread = _Thread()
    assert (await _feed(thread))["error"] == "cooldown"
    assert thread.archived is True
    thread = _Thread(denied={"manage_threads"})
    thread.locked = True
    assert (await _feed(thread))["missing"] == ["manage_threads"]
    ta._cooldown._seen.clear()
    thread = _Thread(denied={"send_messages_in_threads"})
    assert (await _feed(thread))["missing"] == ["send_messages_in_threads"]


async def test_feed_test_cooldown_is_per_feed():
    assert await _feed(_Channel()) == _OK
    assert await _feed(_Channel()) == {"ok": False, "error": "cooldown"}
    assert ta._claim_cooldown(("anilist", GID, CID + 5))
    # The welcome test of the same server has its own.
    assert (await _welcome(_Channel()))[0] == _OK


async def test_feed_test_reports_an_error_from_discord():
    assert (await _feed(_Channel(error=_http(status=400))))["error"] == "discord_error"


@pytest.mark.parametrize("denied", ["view_channel", "send_messages"])
async def test_no_test_is_posted_where_the_person_may_not_write(denied):
    refused = {"ok": False, "error": "actor_cannot_post"}
    channels = [_Channel(actor_denied=[denied]) for _ in range(3)]
    assert (await _welcome(channels[0]))[0] == refused
    assert await _goodbye(channels[1]) == refused
    assert await _feed(channels[2]) == refused
    assert not any(each.sent for each in channels) and not ta._cooldown._seen
