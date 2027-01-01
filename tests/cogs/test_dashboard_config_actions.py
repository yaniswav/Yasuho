"""The ticket panel, YouTube follow and birthday role executors
(cogs/system/dashboard_config_actions.py), run against the real cogs.

Only Discord, YouTube and Postgres are faked.

Typography rule: ASCII '-' and '...' only.
"""

import json
import types

import discord
import pytest

from cogs.community.birthdays.cog import Birthdays
from cogs.config import youtube
from cogs.config.tickets import guild_config, preflight
from cogs.config.tickets.open import TicketPanelView
from cogs.config.tickets.panel import Tickets
from cogs.system import dashboard_actions
from cogs.system import dashboard_config_actions as ca
from tools import i18n, premium, settings
from tools import youtube as yt

GID = 100
CID = 877293049194057728  # past 2**53: must survive as a string
VOICE = CID + 1
ROLE = CID + 2
OTHER_ROLE = CID + 3
UC_A = "UC" + "a" * 22

BAD_IDS = (None, "", "abc", "-1", "0", 0, True, 1.5, [], {}, "9" * 5000)


def _http(cls=discord.HTTPException, status=500):
    return cls(types.SimpleNamespace(status=status, reason="x"), "boom")


class _Message:
    def __init__(self, error=None):
        self.id = CID + 50
        self.deleted = 0
        self.error = error

    async def delete(self):
        self.deleted += 1
        if self.error:
            raise self.error


class _Channel(discord.TextChannel):
    def __init__(self, *, denied=(), error=None, delete_error=None, on_send=None, silent=()):
        self.id = CID
        self.denied = set(denied)
        self.silent = silent  # who may not write there
        self.error = error
        self.message = _Message(delete_error)
        self.on_send = on_send
        self.sent = []

    def permissions_for(self, member):
        denied = self.denied | ({"send_messages"} if member in self.silent else set())
        return type("P", (), {"__getattr__": lambda _s, name: name not in denied})()

    async def send(self, **kwargs):
        if self.on_send:
            self.on_send()
        if self.error:
            raise self.error
        self.sent.append(kwargs)
        return self.message


class _Role:
    managed, position = False, 1

    def __init__(self, role_id=ROLE):
        self.id = role_id
        self.members = []

    def is_default(self):
        return False


class _Member:
    def __init__(self, uid, role, error=None):
        self.id = uid
        self.guild = types.SimpleNamespace(id=GID, me=types.SimpleNamespace(
            top_role=types.SimpleNamespace(position=9),
            guild_permissions=discord.Permissions.all(),
        ))
        self.roles = [role]
        self.error = error
        role.members.append(self)

    async def remove_roles(self, role, reason=None):
        if self.error:
            raise self.error
        self.roles.remove(role)


class _Guild:
    def __init__(self, channel=None, roles=()):
        self.id = GID
        self.name = "Hub"
        self.preferred_locale = "en-US"
        self.me = object()
        self.channels = {VOICE: types.SimpleNamespace(id=VOICE)}
        if channel is not None:
            self.channels[channel.id] = channel
        self.roles = {role.id: role for role in roles}

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_role(self, role_id):
        return self.roles.get(role_id)

    def get_member(self, user_id):
        for role in self.roles.values():
            for member in role.members:
                if member.id == user_id:
                    return member
        return None


class _Pool:
    """One guild_settings row and the youtube_follows table."""

    def __init__(self, blob=None):
        self.blob = dict(blob or {})
        self.follows = {}  # channel -> the values written after it
        self.write_error = None

    async def fetchval(self, query, *args):
        if "FROM guild_settings" in query:
            return json.dumps(self.blob)
        if "count(*)" in query:
            return len(self.follows)
        assert "youtube_follows" in query
        return 1 if args[1] in self.follows else None

    async def fetch(self, query, *args):
        assert "FROM birthdays" in query
        return []

    async def execute(self, query, *args):
        if "guild_settings" in query:
            if self.write_error:
                raise self.write_error
            if len(args) == 2:
                self.blob.pop(args[1], None)
            else:
                self.blob[args[1]] = json.loads(args[2])
        elif "youtube_follows" in query:
            self.follows[args[1]] = args[2:]

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    transaction = acquire


class _Bot:
    def __init__(self, guild, pool, *, loaded=True):
        self.db_pool = pool
        self.guild = guild
        self.cogs = {}
        if loaded:
            self.cogs = {
                "Tickets": Tickets(self),
                "YouTubeAlerts": youtube.YouTubeAlerts(self),
                "Birthdays": Birthdays(self),
            }

    def get_guild(self, guild_id):
        return self.guild if self.guild and guild_id == GID else None

    def get_cog(self, name):
        return self.cogs.get(name)


@pytest.fixture(autouse=True)
def _clean():
    settings.invalidate_all()
    yield
    settings.invalidate_all()


@pytest.fixture
def locale(monkeypatch):
    async def _locale(bot, guild):
        return "en"

    monkeypatch.setattr(i18n, "resolve_guild_locale", _locale)


@pytest.fixture
def network(monkeypatch):
    """YouTube: records every channel or path asked for; ``answer`` is the feed."""

    state = types.SimpleNamespace(asked=[], answer=yt.Feed("Chan", ()), path=UC_A)

    async def _feed(session, channel_id):
        state.asked.append(channel_id)
        if isinstance(state.answer, Exception):
            raise state.answer
        return state.answer

    async def _path(session, path):
        state.asked.append(path)
        if isinstance(state.path, Exception):
            raise state.path
        return state.path

    monkeypatch.setattr(youtube, "fetch_feed", _feed)
    monkeypatch.setattr(youtube, "resolve_path", _path)
    monkeypatch.setattr(youtube, "get_session", lambda bot: None)
    monkeypatch.setattr(
        premium,
        "resolve_guild_limits",
        lambda bot, gid: types.SimpleNamespace(max_youtube_follows=1),
    )
    return state


def _run(kind, bot, payload):
    return ca.EXECUTORS[kind](bot, GID, payload, object())


def test_the_kinds_are_in_the_queue_and_need_manage_server():
    for kind, executor in ca.EXECUTORS.items():
        assert dashboard_actions._EXECUTORS[kind] is executor
        assert dashboard_actions._REQUIRED_PERMISSIONS[kind] == ("manage_guild",)


# -- shared refusals ---------------------------------------------------------------
def _with_channel(kind, value):
    if kind == "ticket_panel_post":
        return {"channel_id": value}
    return {"channel": UC_A, "post_channel_id": value}


CHANNEL_KINDS = ("ticket_panel_post", "youtube_follow_add")


@pytest.mark.parametrize("kind", CHANNEL_KINDS)
async def test_a_wrong_channel_is_refused_before_anything_happens(kind, network, locale):
    channel = _Channel()
    pool = _Pool()
    bot = _Bot(_Guild(channel), pool)
    for value in BAD_IDS:
        result = await _run(kind, bot, _with_channel(kind, value))
        assert result == {"ok": False, "error": "bad_channel_id"}, repr(value)[:40]
    for value, code in ((str(CID + 9), "channel_not_found"), (str(VOICE), "not_text_channel")):
        assert await _run(kind, bot, _with_channel(kind, value)) == {"ok": False, "error": code}
    assert channel.sent == [] and network.asked == []
    assert pool.blob == {} and pool.follows == {}


@pytest.mark.parametrize("kind", sorted(set(ca.EXECUTORS) - {"ticket_disable"}))
async def test_a_missing_guild_or_cog_has_its_code(kind, network):
    payload = {"channel": UC_A, "post_channel_id": str(CID), "channel_id": str(CID)}
    assert await _run(kind, _Bot(None, _Pool()), payload) == {
        "ok": False,
        "error": "guild_unavailable",
    }
    assert await _run(kind, _Bot(_Guild(_Channel()), _Pool(), loaded=False), payload) == {
        "ok": False,
        "error": "engine_unavailable",
    }
    assert network.asked == []


# -- ticket_panel_post -------------------------------------------------------------
async def test_the_panel_is_the_one_of_ticket_setup_and_turns_tickets_on(monkeypatch):
    seen = []

    async def _locale(bot, guild):
        return "fr"

    monkeypatch.setattr(i18n, "resolve_guild_locale", _locale)
    pool = _Pool()
    bot = _Bot(None, pool)
    # Cache a stale blob: the message saved a moment ago must be the one posted.
    await settings.get_guild(pool, GID, "anything")
    pool.blob = {guild_config.KEY_PANEL_MESSAGE: "  Ask away  "}
    channel = _Channel(on_send=lambda: seen.append(dict(pool.blob)))
    bot.guild = _Guild(channel)

    result = await _run("ticket_panel_post", bot, {"channel_id": str(CID)})

    assert result == {"ok": True, "channel_id": str(CID), "message_id": str(CID + 50)}
    [sent] = channel.sent
    assert isinstance(sent["view"], TicketPanelView)
    assert sent["embed"].description == "Ask away"
    with i18n.locale("fr"):
        assert sent["embed"].title == i18n._("Support tickets") != "Support tickets"
    # Not on yet when the panel goes out, on once it is there.
    assert guild_config.KEY_PANEL_CHANNEL not in seen[0]
    assert pool.blob[guild_config.KEY_PANEL_CHANNEL] == CID


async def test_no_panel_where_the_person_may_not_write():
    actor = object()
    channel, pool = _Channel(silent=[actor]), _Pool()
    result = await ca.EXECUTORS["ticket_panel_post"](
        _Bot(_Guild(channel), pool), GID, {"channel_id": str(CID)}, actor
    )
    assert result == {"ok": False, "error": "actor_cannot_post"}
    assert channel.sent == [] and guild_config.KEY_PANEL_CHANNEL not in pool.blob


async def test_no_youtube_follow_where_the_person_may_not_write():
    actor = object()
    result = await ca.EXECUTORS["youtube_follow_add"](
        _Bot(_Guild(_Channel(silent=[actor])), _Pool()), GID, _follow(), actor
    )
    assert result == {"ok": False, "error": "actor_cannot_post"}


@pytest.mark.parametrize("name", preflight.SETUP_PERMISSIONS)
async def test_every_permission_of_ticket_setup_is_needed(name, locale):
    channel, pool = _Channel(denied=[name]), _Pool()
    result = await _run(
        "ticket_panel_post", _Bot(_Guild(channel), pool), {"channel_id": str(CID)}
    )
    assert result == {"ok": False, "error": "missing_permissions"}
    assert channel.sent == [] and pool.blob == {}


async def test_a_panel_discord_refuses_leaves_the_config_alone(locale):
    channel, pool = _Channel(error=_http(discord.Forbidden, 403)), _Pool()
    result = await _run(
        "ticket_panel_post", _Bot(_Guild(channel), pool), {"channel_id": str(CID)}
    )
    assert result == {"ok": False, "error": "send_failed"}
    assert pool.blob == {}


@pytest.mark.parametrize("delete_error", [None, _http(discord.NotFound, 404), OSError()])
async def test_a_panel_whose_channel_cannot_be_stored_is_taken_down(locale, delete_error):
    channel, pool = _Channel(delete_error=delete_error), _Pool()
    pool.write_error = RuntimeError("db down")
    # The queue turns the exception into internal_error.
    with pytest.raises(RuntimeError, match="db down"):
        await _run("ticket_panel_post", _Bot(_Guild(channel), pool), {"channel_id": str(CID)})
    assert len(channel.sent) == 1 and channel.message.deleted == 1


# -- ticket_disable ----------------------------------------------------------------
@pytest.mark.parametrize("loaded", [True, False])
async def test_tickets_go_off_and_every_other_choice_is_kept(loaded):
    kept = {
        guild_config.KEY_SUPPORT_ROLE: str(ROLE),
        guild_config.KEY_PANEL_MESSAGE: "Ask away",
    }
    pool = _Pool({guild_config.KEY_PANEL_CHANNEL: CID, **kept})
    bot = _Bot(_Guild(_Channel()), pool, loaded=loaded)
    assert await guild_config.panel_channel_id(pool, GID) == CID  # cached from here

    # The second run is the replay, or a click while tickets are already off.
    for _run_no in range(2):
        assert await _run("ticket_disable", bot, {}) == {"ok": True}
        assert pool.blob == kept
        assert await guild_config.panel_channel_id(pool, GID) is None


# -- youtube_follow_add ------------------------------------------------------------
def _follow(channel=UC_A):
    return {"channel": channel, "post_channel_id": str(CID)}


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        7,
        True,
        [UC_A],
        {"id": UC_A},
        "not a channel",
        "http://169.254.169.254/latest",
        "https://evil.example/@handle",
        "https://www.youtube.com@evil.example/@handle",
        "https://www.youtube.com:8080/@handle",
        "https://user:pw@www.youtube.com/@handle",
        "file://www.youtube.com/@handle",
        "https://www.youtube.com/redirect?q=http://evil.example",
        "https://[::1",
        "x" * 100_000,
    ],
)
async def test_only_a_youtube_channel_reaches_the_network(network, text):
    result = await _run("youtube_follow_add", _Bot(_Guild(_Channel()), _Pool()), _follow(text))
    assert result == {"ok": False, "error": "bad_youtube_channel"}
    assert network.asked == []


async def test_a_follow_is_added_then_a_replay_updates_it(network):
    pool = _Pool()
    guild = _Guild(_Channel())
    assert await _run("youtube_follow_add", _Bot(guild, pool), _follow("@chan")) == {
        "ok": True,
        "status": "new",
        "yt_channel_id": UC_A,
        "title": "Chan",
    }
    assert network.asked == ["/@chan", UC_A]
    # Title and baseline come from the feed: a video posted next is announced.
    assert pool.follows == {UC_A: (CID, "Chan", True, [])}
    # A replay comes from a new process: a new cog, so no cooldown left.
    network.answer = yt.FeedError("503")
    assert await _run("youtube_follow_add", _Bot(guild, pool), _follow()) == {
        "ok": True,
        "status": "updated",
        "yt_channel_id": UC_A,
        "title": "",
    }
    assert pool.follows == {UC_A: (CID,)}  # only the post channel is rewritten


async def test_a_channel_yasuho_cannot_write_in_costs_no_request_and_no_cooldown(network):
    channel = _Channel(denied=["send_messages"])
    bot = _Bot(_Guild(channel), _Pool())
    assert await _run("youtube_follow_add", bot, _follow()) == {
        "ok": False,
        "error": "missing_permissions",
    }
    assert network.asked == []
    channel.denied.clear()
    assert (await _run("youtube_follow_add", bot, _follow()))["ok"] is True


async def test_the_cooldown_is_the_one_of_the_command(network):
    bot = _Bot(_Guild(_Channel()), _Pool())
    bot.cogs["YouTubeAlerts"]._add_cooldown.touch(GID)
    assert await _run("youtube_follow_add", bot, _follow()) == {"ok": False, "error": "cooldown"}
    assert network.asked == []


async def test_the_answers_of_youtube_have_their_codes(network):
    guild = _Guild(_Channel())
    network.answer = yt.FeedGone(UC_A)
    assert await _run("youtube_follow_add", _Bot(guild, _Pool()), _follow()) == {
        "ok": False,
        "error": "youtube_channel_not_found",
    }
    network.path = yt.FeedError("503")
    assert await _run("youtube_follow_add", _Bot(guild, _Pool()), _follow("@chan")) == {
        "ok": False,
        "error": "youtube_unreachable",
    }


async def test_the_limit_of_the_plan_holds(network):
    pool = _Pool()
    pool.follows = {"UC" + "b" * 22: (CID,)}
    assert await _run("youtube_follow_add", _Bot(_Guild(_Channel()), pool), _follow()) == {
        "ok": False,
        "error": "limit_reached",
    }
    assert len(pool.follows) == 1


# -- birthday_role_strip -----------------------------------------------------------
SAVED = {"enabled": True, "channel_id": str(CID), "role_id": str(ROLE)}


async def test_the_saved_role_is_taken_from_every_holder():
    role = _Role()
    kept = _Member(1, role, error=_http(discord.Forbidden, 403))
    members = [_Member(2, role), _Member(3, role)]
    pool = _Pool()
    bot = _Bot(_Guild(roles=[role]), pool)
    await settings.get_guild(pool, GID, "anything")  # a stale cached blob
    pool.blob = {"birthdays": SAVED}

    result = await _run("birthday_role_strip", bot, {})

    assert result == {"ok": True, "role_id": str(ROLE), "failed": 1}
    assert [m.roles for m in members] == [[], []] and kept.roles == [role]


async def test_a_role_in_the_payload_is_ignored():
    role, other = _Role(), _Role(OTHER_ROLE)
    holder, bystander = _Member(1, role), _Member(2, other)
    guild = _Guild(roles=[role, other])
    hostile = {"role_id": str(OTHER_ROLE), "role": str(OTHER_ROLE), "enabled": True}

    result = await _run("birthday_role_strip", _Bot(guild, _Pool({"birthdays": SAVED})), hostile)
    assert result == {"ok": True, "role_id": str(ROLE), "failed": 0}
    assert holder.roles == [] and bystander.roles == [other]

    settings.invalidate_all()
    result = await _run("birthday_role_strip", _Bot(guild, _Pool()), hostile)
    assert result == {"ok": True, "role_id": None, "failed": 0}
    assert bystander.roles == [other]


@pytest.mark.parametrize(
    "saved",
    [None, {**SAVED, "enabled": False}, {**SAVED, "role_id": None}, {**SAVED, "role_id": "42"}],
    ids=["never set", "off", "no role", "role deleted"],
)
async def test_nothing_to_strip_answers_null(saved):
    role = _Role()
    holder = _Member(1, role)
    pool = _Pool({"birthdays": saved})
    result = await _run("birthday_role_strip", _Bot(_Guild(roles=[role]), pool), {})
    assert result == {"ok": True, "role_id": None, "failed": 0}
    assert holder.roles == [role]
