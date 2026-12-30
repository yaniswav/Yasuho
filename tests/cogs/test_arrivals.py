"""The welcome DM and the pause during a burst of joins (cogs/config/arrivals.py).

The listeners run for real against a settings row in memory; only Discord's side
(the channel, the DM) and the waiting are stand-ins.
"""

import asyncio
import json
import logging
import types

import discord
import pytest

from cogs.config import arrivals, config_transfer
from cogs.config import welcome as welcome_module
from cogs.config.welcome import Welcome, WelcomePanel, WelcomeStatusView, _default_config
from cogs.system import dashboard_sync, events
from tools import settings

GID = 5151
CID = 5
ON = {"welcome_dm": True}
GREETING = {"enabled": True, "channel_id": str(CID), "mode": "text", "ping": False}


class _Pool:
    """One guild's settings row."""

    def __init__(self, blob=None):
        self.blob = dict(blob or {})

    async def fetchval(self, query, *args):
        return json.dumps(self.blob) if "guild_settings" in query else None

    async def fetchrow(self, _query, *_args):
        return None

    async def execute(self, query, _guild_id, key, value):
        assert "guild_settings" in query
        self.blob[key] = json.loads(value)


class _Role:
    """A role the bot can give: it sorts below anything."""

    name = "Member"
    managed = False
    permissions = discord.Permissions.none()

    def __init__(self, role_id):
        self.id = role_id

    def is_default(self):
        return False

    def __lt__(self, _other):
        return True


class _Guild:
    def __init__(self, guild_id=GID, name="Hub"):
        self.id = guild_id
        self.name = name
        self.member_count = 42
        self.preferred_locale = "en-US"
        self.members = {}
        self.posted = []
        self.channel = types.SimpleNamespace(send=self._post)
        self.me = types.SimpleNamespace(
            top_role=1, guild_permissions=discord.Permissions(manage_roles=True)
        )

    async def _post(self, content=None, **_kwargs):
        self.posted.append(content)

    def get_channel(self, channel_id):
        return self.channel if channel_id == CID else None

    def get_member(self, member_id):
        return self.members.get(member_id)

    def get_role(self, role_id):
        return _Role(role_id)


class _Member:
    def __init__(self, guild, member_id=9, *, bot=False, error=None):
        self.id = member_id
        self.bot = bot
        self.guild = guild
        self.error = error
        self.mention = f"<@{member_id}>"
        self.display_name = "Newbie"
        self.display_avatar = types.SimpleNamespace(url="https://cdn/a.png")
        self.dms = []
        self.roles_added = []
        guild.members[member_id] = self

    async def send(self, content, **kwargs):
        self.dms.append((content, kwargs))
        if self.error:
            raise self.error

    async def add_roles(self, role, reason=None):
        self.roles_added.append(role.id)


def _cog(blob=None, *, blacklist=()):
    return Welcome(
        types.SimpleNamespace(
            db_pool=_Pool(blob),
            blacklist=set(blacklist),
            get_guild=lambda _guild_id: None,
        )
    )


async def _join(cog, *members):
    """Members joining at the same instant: both listeners, as Discord runs them."""
    await asyncio.gather(
        *(
            listener(member)
            for member in members
            for listener in (cog.on_member_join, cog.send_welcome_dm)
        )
    )


def _crowd(guild, size):
    return [_Member(guild, 100 + i) for i in range(size)]


def _http(cls, status, code):
    response = types.SimpleNamespace(status=status, reason="x")
    return cls(response, {"code": code, "message": "x"})


@pytest.fixture(autouse=True)
def _cold_settings():
    settings.invalidate_all()
    yield
    settings.invalidate_all()


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Every wait, recorded and skipped."""
    real, seen = asyncio.sleep, []

    async def _sleep(seconds):
        seen.append(seconds)
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return seen


# ---------------------------------------------------------------------------
# The detector
# ---------------------------------------------------------------------------


def test_a_burst_is_ten_joins_within_thirty_seconds():
    assert (arrivals.BURST_SIZE, arrivals.BURST_SECONDS) == (10, 30)
    burst = arrivals.Burst()
    seen = [burst.record(1, now=second * 3) for second in range(10)]
    assert seen == [False] * 9 + [True]
    assert burst.active(1, now=30) and not burst.active(1, now=30.1)
    assert not burst.active(2, now=27), "another server"


def test_a_steady_flow_is_not_a_burst():
    burst = arrivals.Burst()
    assert not any(burst.record(1, now=second * 4) for second in range(200))


# ---------------------------------------------------------------------------
# Greetings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored, greeted", [({}, 25), ({"welcome_burst_pause": "true"}, 25), ({"welcome_burst_pause": True}, 9)]
)
async def test_the_pause_stops_greetings_once_a_burst_is_on(stored, greeted):
    guild = _Guild()
    await _join(_cog({"welcome": GREETING, **stored}), *_crowd(guild, 25))
    assert len(guild.posted) == greeted


async def test_greetings_resume_when_the_burst_is_over(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(arrivals.time, "monotonic", lambda: clock[0])
    guild = _Guild()
    cog = _cog({"welcome": GREETING, "welcome_burst_pause": True})
    await _join(cog, *_crowd(guild, 12))
    guild.posted.clear()
    clock[0] += arrivals.BURST_SECONDS + 1
    await _join(cog, _Member(guild))
    assert len(guild.posted) == 1


async def test_bots_do_not_count_and_blacklisted_members_do():
    guild = _Guild()
    crowd = _crowd(guild, 9)
    cog = _cog({"welcome": GREETING, "welcome_burst_pause": True}, blacklist={200})
    await _join(cog, *crowd, *(_Member(guild, 300 + i, bot=True) for i in range(5)))
    assert not cog.joins.active(GID)
    await _join(cog, _Member(guild, 200))
    assert cog.joins.active(GID)


async def test_the_auto_role_is_given_all_through_a_burst():
    guild = _Guild()
    cog = _cog({"welcome": GREETING, "welcome_burst_pause": True, **ON})
    autorole = object.__new__(events.Events)
    autorole.bot = types.SimpleNamespace(
        db_pool=cog.bot.db_pool, blacklist=set(), autoroles={GID: (99,)}, muteroles={}
    )
    crowd = _crowd(guild, 20)
    for member in crowd:
        await cog.on_member_join(member)
        await autorole.on_member_join(member)
    assert all(member.roles_added == [99] for member in crowd)
    assert len(guild.posted) == 9


# ---------------------------------------------------------------------------
# The DM
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [{}, {"welcome_dm": False}, {"welcome_dm": "true"}, {"welcome_dm_message": "Hi"}])
async def test_no_dm_unless_turned_on(stored):
    member = _Member(_Guild())
    await _join(_cog(stored), member)
    assert member.dms == []


async def test_the_dm_names_its_server_and_does_not_need_greetings(waits):
    guild = _Guild(name="My *Hub*")
    member = _Member(guild)
    await _join(_cog({**ON, "welcome_dm_message": " Hi {user}, {count} here "}), member)
    ((text, kwargs),) = member.dms
    assert text == "-# Message from the server My \\*Hub\\*\nHi Newbie, 42 here"
    assert kwargs["allowed_mentions"].to_dict()["parse"] == []
    assert guild.posted == []
    assert waits == [welcome_module.DM_DELAY, welcome_module.DM_INTERVAL]


@pytest.mark.parametrize(
    "name, shown",
    [
        ("Ann: a/b //c", "Ann: a/b //c"),  # an ordinary name is not touched
        ("https://evil.co", "https\\://evil.co"),
        ("HTTP://evil.co/a_b||", "HTTP\\://evil.co/a\\_b\\|\\|"),
        ("https://evil.co/||x||", "https\\://evil.co/\\|\\|x\\|\\|"),
        ("<https://evil.co>", "<https\\://evil.co>"),
    ],
)
async def test_a_name_cannot_hold_a_clickable_address(name, shown):
    member = _Member(_Guild())
    member.display_name = name
    await _join(_cog({**ON, "welcome_dm_message": "Hi {user}"}), member)
    assert member.dms[0][0].splitlines()[1] == f"Hi {shown}"


async def test_a_name_or_a_server_called_like_a_token_is_left_as_it_is():
    guild = _Guild(name="{user}{count}")
    member = _Member(guild)
    member.display_name = "{server}{avatar}"
    text = "{user} in {server}"
    greeting = {**GREETING, "embed": {"description": text}}
    await _join(_cog({**ON, "welcome_dm_message": text, "welcome": greeting}), member)
    assert guild.posted == ["{server}{avatar} in {user}{count}"]
    assert member.dms[0][0].splitlines()[1] == guild.posted[0]


@pytest.mark.parametrize("message", [None, "", "  ", 12, ["x"]])
def test_a_missing_text_is_the_default_one(message):
    text = arrivals.render_dm(message, _Guild(), lambda t: t.replace("{server}", "Hub"))
    assert text.splitlines()[1] == "Welcome to Hub, {user}!"


def test_the_dm_fits_and_nothing_can_hide_where_it_comes_from():
    guild = _Guild(name="A\nB")
    text = arrivals.render_dm("```" + "{user}" * 400, guild, lambda t: t.replace("{user}", "x" * 32))
    assert len(text) == arrivals.MAX_CONTENT
    assert text.startswith("-# Message from the server A B\n```")
    assert arrivals.clean_dm("x" * 5000) == "x" * arrivals.DM_MAX_LENGTH


async def test_no_dm_to_a_bot_or_a_blacklisted_member():
    guild = _Guild()
    robot, banned = _Member(guild, 1, bot=True), _Member(guild, 2)
    await _join(_cog(ON, blacklist={2}), robot, banned)
    assert robot.dms == banned.dms == []


@pytest.mark.parametrize("pause", [False, True])
async def test_a_burst_never_gets_a_dm_whatever_the_pause_says(pause):
    # Not even the first members of it: they are still waiting when it shows.
    guild = _Guild()
    crowd = _crowd(guild, 30)
    await _join(_cog({**ON, "welcome_burst_pause": pause}), *crowd)
    assert [m.dms for m in crowd] == [[]] * 30


async def test_a_burst_that_ended_while_the_dm_waited_still_counts(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(arrivals.time, "monotonic", lambda: clock[0])
    guild = _Guild()
    cog = _cog(ON)
    crowd = _crowd(guild, 10)
    await cog._dm_turn.acquire()  # another server's DM is taking its time
    joining = asyncio.create_task(_join(cog, *crowd))
    while not cog.joins.active(GID) or cog._dm_waiting != 9:
        await asyncio.sleep(0)
    clock[0] += arrivals.BURST_SECONDS + 1
    assert not cog.joins.active(GID)
    cog._dm_turn.release()
    await joining
    assert [m.dms for m in crowd] == [[]] * 10
    # Someone who joins after it does get one.
    late = _Member(guild)
    await _join(cog, late)
    assert len(late.dms) == 1


async def test_a_burst_elsewhere_changes_nothing():
    cog = _cog(ON)
    await _join(cog, *_crowd(_Guild(1), 12))
    member = _Member(_Guild(2))
    await _join(cog, member)
    assert len(member.dms) == 1


async def test_a_member_who_left_or_a_setting_turned_off_meanwhile_gets_no_dm(monkeypatch):
    guild = _Guild()
    cog = _cog(ON)
    member = _Member(guild)
    real = asyncio.sleep

    async def _leaves(_seconds):
        guild.members.clear()
        await real(0)

    monkeypatch.setattr(asyncio, "sleep", _leaves)
    await _join(cog, member)

    async def _turned_off(_seconds):
        await settings.set_guild(cog.bot.db_pool, GID, "welcome_dm", False)

    monkeypatch.setattr(asyncio, "sleep", _turned_off)
    other = _Member(guild, 10)
    await _join(cog, other)
    assert member.dms == other.dms == []


async def test_dms_go_out_one_at_a_time(monkeypatch):
    events_seen = []
    real = asyncio.sleep

    async def _sleep(seconds):
        await real(0)
        events_seen.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    crowd = _crowd(_Guild(), 3)
    for member in crowd:
        async def _send(_content, **_kwargs):
            events_seen.append("dm")

        member.send = _send
    await _join(_cog(ON), *crowd)
    spaced = [seen for seen in events_seen if seen != welcome_module.DM_DELAY]
    assert spaced == ["dm", welcome_module.DM_INTERVAL] * 3


async def test_a_long_queue_drops_the_newcomers(monkeypatch):
    monkeypatch.setattr(welcome_module, "DM_BACKLOG", 2)
    crowd = _crowd(_Guild(), 5)
    cog = _cog(ON)
    await _join(cog, *crowd)
    assert [len(m.dms) for m in crowd] == [1, 1, 0, 0, 0]
    late = _Member(crowd[0].guild, 50)
    await _join(cog, late)
    assert len(late.dms) == 1, "the places are given back"


async def test_closed_dms_are_quiet_and_do_not_stop_the_next_one(caplog):
    caplog.set_level(logging.DEBUG)
    guild = _Guild()
    closed = _Member(guild, 1, error=_http(discord.Forbidden, 403, 50007))
    after = _Member(guild, 2)
    await _join(_cog(ON), closed, after)
    assert len(after.dms) == 1
    assert not [r for r in caplog.records if r.name == welcome_module.__name__]


@pytest.mark.parametrize("cls, status", [(discord.HTTPException, 400), (discord.Forbidden, 403)])
async def test_dms_stop_for_a_while_when_discord_says_they_open_too_fast(cls, status, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(welcome_module.time, "monotonic", lambda: clock[0])
    guild = _Guild()
    cog = _cog(ON)
    refused = _Member(guild, 1, error=_http(cls, status, 40003))
    skipped, later = _Member(guild, 2), _Member(guild, 3)
    await _join(cog, refused, skipped)
    assert len(refused.dms) == 1 and skipped.dms == []
    clock[0] += welcome_module.DM_BACKOFF
    await _join(cog, later)
    assert len(later.dms) == 1


async def test_a_failing_greeting_does_not_cost_the_dm():
    guild = _Guild()
    guild.channel = None
    member = _Member(guild)
    await _join(_cog({"welcome": GREETING, **ON}), member)
    assert len(member.dms) == 1
    assert [name for name, _m in Welcome.__cog_listeners__] == ["on_member_join"] * 2


async def test_the_dm_is_in_the_servers_language(monkeypatch):
    seen = []
    monkeypatch.setattr(arrivals, "_", lambda s: seen.append(welcome_module.i18n.current_locale.get()) or s)
    await _join(_cog({**ON, "locale": "fr"}), _Member(_Guild()))
    assert seen and set(seen) == {"fr"}


# ---------------------------------------------------------------------------
# Saved from the dashboard, moved between servers
# ---------------------------------------------------------------------------


async def test_the_welcome_notification_applies_the_keys_at_once():
    cog = _cog()
    member = _Member(_Guild())
    await _join(cog, member)
    cog.bot.db_pool.blob.update(ON)
    payload = json.dumps({"kind": "welcome", "guildId": str(GID)})
    assert await dashboard_sync.dispatch(cog.bot, payload) == "welcome"
    await _join(cog, member)
    assert len(member.dms) == 1


def test_config_transfer_types_the_keys():
    clean = config_transfer._clean_arrivals
    assert clean({"welcome_dm": True, "welcome_dm_message": " Hi ", "welcome_burst_pause": True}) == {
        "welcome_dm": True, "welcome_dm_message": "Hi", "welcome_burst_pause": True,
    }
    assert set(clean({"welcome_dm": 1, "welcome_dm_message": {}, "welcome_burst_pause": "x"}).values()) == {None}


async def test_config_transfer_carries_the_keys():
    spec = config_transfer.SECTIONS["arrivals"]
    configured, values = await config_transfer.read_section(_Pool({"welcome_dm": False}), GID, spec)
    assert not configured
    settings.invalidate_all()
    pool = _Pool({**ON, "welcome_dm_message": "Hi"})
    configured, values = await config_transfer.read_section(pool, GID, spec)
    assert configured and values == {
        "welcome_dm": True, "welcome_dm_message": "Hi", "welcome_burst_pause": None,
    }


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _ctx(guild):
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs)

    return types.SimpleNamespace(guild=guild, author=_Member(guild), send=_send), sent


async def test_welcome_dm_sets_what_it_is_given_and_shows_the_rest():
    cog = _cog()
    ctx, sent = _ctx(_Guild())
    row = cog.bot.db_pool.blob
    run = Welcome.welcome_dm.callback
    await run(cog, ctx)
    assert row == {} and sent[-1]["embed"].fields[0].value == "Off"
    await run(cog, ctx, message=" Read the rules, {user} ")
    assert row == {"welcome_dm_message": "Read the rules, {user}"}
    await run(cog, ctx, True)
    assert row == {"welcome_dm_message": "Read the rules, {user}", "welcome_dm": True}
    assert sent[-1]["embed"].fields[0].value == "On"
    # The admin reads the exact DM.
    assert sent[-1]["embed"].description == await cog.render_dm(ctx.author)
    await run(cog, ctx, False)
    assert row["welcome_dm"] is False and row["welcome_dm_message"]
    assert all(kwargs["ephemeral"] for kwargs in sent)


async def test_welcome_burst_sets_and_shows():
    cog = _cog()
    ctx, sent = _ctx(_Guild())
    run = Welcome.welcome_burst.callback
    await run(cog, ctx)
    assert cog.bot.db_pool.blob == {} and sent[-1]["embed"].fields[0].value == "Off"
    await run(cog, ctx, True)
    assert cog.bot.db_pool.blob == {"welcome_burst_pause": True}
    assert sent[-1]["embed"].fields[0].value == "On"
    assert "10 or more members join within 30 seconds" in sent[-1]["embed"].description


def _text(view):
    return "\n".join(c.content for c in view.children[0].children if hasattr(c, "content"))


async def test_the_status_card_and_the_panel_mention_them():
    cog = _cog({**ON})
    ctx, sent = _ctx(_Guild())
    await Welcome.welcome_status.callback(cog, ctx)
    text = _text(sent[0]["view"])
    assert "**Welcome DM:** On" in text and "**Pause during a burst of joins:** Off" in text
    assert "**Welcome DM:** Off" in _text(WelcomeStatusView(_Guild(), _default_config()))
    assert "/welcome dm" in _text(WelcomePanel(cog, _Guild(), 1, _default_config()))
