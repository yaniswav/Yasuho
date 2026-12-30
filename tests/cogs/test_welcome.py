"""Unit tests for the ``/welcome status`` read-only card (Lot BL3).

Covers ``WelcomeStatusView`` in both states (configured / unconfigured) and
the ``welcome status`` subcommand wiring, including the truncated embed
description preview (via ``embed_creator.summarise``). Drives against the
conftest fakes: ``fake_pool`` (records every DB call).
"""

import asyncio
import json
import types

import discord
import pytest

import cogs.config.welcome as welcome_module
from cogs.config import config_transfer
from cogs.config.twitch import Twitch
from cogs.config.welcome import (
    ManageGifsView,
    RemoveGifSelect,
    Welcome,
    WelcomePanel,
    WelcomeStatusView,
    _default_config,
)
from tools import card_themes, settings


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _FakeGuild:
    def __init__(self, guild_id=1, name="guild"):
        self.id = guild_id
        self.name = name


class _Ctx:
    def __init__(self, guild, author_id=1):
        self.guild = guild
        self.author = types.SimpleNamespace(id=author_id, mention=f"<@{author_id}>")
        self.sends = []

    async def send(self, *args, **kwargs):
        self.sends.append((args, kwargs))
        return types.SimpleNamespace()


def _make_cog(fake_pool):
    bot = types.SimpleNamespace(db_pool=fake_pool, get_guild=lambda _guild_id: None)
    return Welcome(bot)


def _text_chars(view):
    total = 0

    def walk(item):
        nonlocal total
        content = getattr(item, "content", None)
        if isinstance(content, str):
            total += len(content)
        for child in getattr(item, "children", None) or []:
            walk(child)

    for child in view.children:
        walk(child)
    return total


def _card_text(view):
    return "\n".join(
        c.content for c in view.children[0].children if hasattr(c, "content")
    )


# ---------------------------------------------------------------------------
# Slash entry point to the builders
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("group", [Welcome.welcome, Twitch.twitch])
def test_builder_panel_is_reachable_from_slash(group):
    # A hybrid group's own body (the builder panel) only becomes a slash
    # subcommand through ``fallback``; without it the hints pointing slash
    # users at the builder lead nowhere.
    assert group.app_command.get_command("panel") is not None


# ---------------------------------------------------------------------------
# WelcomeStatusView rendering
# ---------------------------------------------------------------------------
def test_status_card_unconfigured_shows_disabled_and_hint():
    guild = _FakeGuild()
    config = _default_config()  # channel_id=None, enabled=False
    view = WelcomeStatusView(guild, config)
    assert len(view.children) == 1  # a single Container
    text = _card_text(view)
    assert "Disabled" in text
    assert "Not set" in text
    assert "/welcome panel" in text


def test_status_card_configured_shows_channel_and_toggles():
    guild = _FakeGuild()
    config = _default_config()
    config["channel_id"] = 321
    config["enabled"] = True
    config["card"] = True
    config["random_gif"] = True
    config["ping"] = False
    config["gifs"] = ["https://a", "https://b"]
    view = WelcomeStatusView(guild, config)
    text = _card_text(view)
    assert "Enabled" in text
    assert "<#321>" in text
    assert "2 saved" in text
    assert _text_chars(view) < 4000


def test_status_card_truncates_long_message_template():
    guild = _FakeGuild()
    config = _default_config()
    config["channel_id"] = 1
    config["enabled"] = True
    long_message = "x" * 500
    config["embed"]["description"] = long_message
    view = WelcomeStatusView(guild, config)
    text = _card_text(view)
    assert long_message not in text  # never leaks the untruncated template
    assert "x" * 117 + "..." in text
    assert _text_chars(view) < 4000


# ---------------------------------------------------------------------------
# Subcommand wiring
# ---------------------------------------------------------------------------
async def test_welcome_status_command_sends_the_card(fake_pool):
    cog = _make_cog(fake_pool)
    ctx = _Ctx(_FakeGuild(guild_id=701))
    await cog.welcome_status.callback(cog, ctx)
    assert len(ctx.sends) == 1
    args, kwargs = ctx.sends[0]
    assert isinstance(kwargs["view"], WelcomeStatusView)
    assert isinstance(kwargs["allowed_mentions"], discord.AllowedMentions)


async def test_welcome_status_command_is_pure_read(fake_pool):
    """A ``status`` call must never write (unlike ``set``/``disable``/``test``)."""

    cog = _make_cog(fake_pool)
    ctx = _Ctx(_FakeGuild(guild_id=702))
    await cog.welcome_status.callback(cog, ctx)
    execs = [c for c in fake_pool.calls if c[0] == "execute"]
    assert execs == []


# ---------------------------------------------------------------------------
# Welcome card rendering: must go through the shared image-render gate
# (tools.rendering.run_image_job), not a raw run_in_executor, so a join burst
# can't spawn unbounded concurrent Pillow renders.
# ---------------------------------------------------------------------------
class _FakeAvatar:
    def replace(self, size):
        return self

    async def read(self):
        return b"avatar-bytes"


class _FakeJoiningMember:
    def __init__(self):
        self.display_avatar = _FakeAvatar()
        self.display_name = "Newbie"
        self.guild = types.SimpleNamespace(id=1, member_count=42)


async def test_get_config_caches_no_legacy_row_so_it_queries_at_most_once(
    monkeypatch, fake_pool
):
    """A guild that never had a legacy ``welcome`` row must not pay that
    fetchrow on every single call to get_config (one per member join,
    forever) - the "no legacy row" outcome must become terminal, same as a
    found-and-migrated row already is.
    """

    async def _no_blob(pool, guild_id, key, default=None):
        return default

    monkeypatch.setattr(welcome_module.settings, "get_guild", _no_blob)
    fake_pool.fetchrow_return = None  # no legacy row for this guild

    cog = _make_cog(fake_pool)

    await cog.get_config(1)
    await cog.get_config(1)

    legacy_queries = [
        c for c in fake_pool.calls
        if c[0] == "fetchrow" and "FROM welcome WHERE guild_id" in c[1]
    ]
    assert len(legacy_queries) <= 1


async def test_get_config_still_migrates_a_real_legacy_row(monkeypatch, fake_pool):
    """Unchanged behaviour for a guild that DOES have a legacy row."""

    async def _no_blob(pool, guild_id, key, default=None):
        return default

    monkeypatch.setattr(welcome_module.settings, "get_guild", _no_blob)
    fake_pool.fetchrow_return = {"channel_id": 123, "message": "Hi!"}

    saved = {}

    async def _fake_save(guild_id, config):
        saved["guild_id"] = guild_id
        saved["config"] = config

    cog = _make_cog(fake_pool)
    monkeypatch.setattr(cog, "save", _fake_save)

    config = await cog.get_config(1)

    assert config["channel_id"] == 123
    assert config["enabled"] is True
    assert config["embed"]["description"] == "Hi!"
    assert saved["guild_id"] == 1


async def test_render_welcome_card_routes_through_run_image_job(monkeypatch):
    calls = []

    async def _fake_run_image_job(bot, function, *args, **kwargs):
        calls.append((bot, function, args, kwargs))
        return "rendered-buf"

    monkeypatch.setattr(welcome_module.rendering, "run_image_job", _fake_run_image_job)

    async def _for_guild(bot, guild_id):
        return card_themes.DEFAULT

    monkeypatch.setattr(card_themes, "for_guild", _for_guild)

    bot = types.SimpleNamespace()
    cog = Welcome(bot)
    result = await cog.render_welcome_card(_FakeJoiningMember())

    assert result == "rendered-buf"
    assert len(calls) == 1
    bot_arg, function, args, kwargs = calls[0]
    assert bot_arg is bot
    assert function is welcome_module.welcome_card.render_card
    assert args[0] == b"avatar-bytes"
    assert args[1] == "Newbie"
    assert args[2] == 42
    assert args[4] is card_themes.DEFAULT.welcome


# ---------------------------------------------------------------------------
# Saving over a blob the web dashboard may have changed in the meantime
# ---------------------------------------------------------------------------


class _Stored:
    """The guild's row, behind the real ``tools.settings`` cache."""

    def __init__(self, welcome):
        self.settings = {} if welcome is None else {"welcome": welcome}

    async def fetchval(self, _query, _guild_id):
        return json.dumps(self.settings)

    async def fetchrow(self, _query, _guild_id):
        return None

    async def execute(self, _query, _guild_id, key, value):
        self.settings[key] = json.loads(value)

    def web_save(self, **changes):
        """A dashboard save the bot has not been told about yet."""
        self.settings["welcome"] = {**self.settings["welcome"], **changes}

    @property
    def welcome(self):
        return self.settings["welcome"]


@pytest.fixture
def _cold_settings():
    settings.invalidate_guild(1)
    yield
    settings.invalidate_guild(1)


async def _open_panel(stored):
    cog = _make_cog(stored)
    guild = _FakeGuild()
    guild.get_channel = lambda _cid: None
    return cog, WelcomePanel(cog, guild, 1, await cog.get_config(1))


async def test_a_panel_save_keeps_what_the_dashboard_saved_meanwhile(_cold_settings):
    stored = _Stored({"enabled": True, "gifs": ["https://a/1.gif"], "ping": True})
    _cog, panel = await _open_panel(stored)
    embed = {**stored.welcome.get("embed", {}), "title": "From the web"}
    stored.web_save(
        channel_id="877293049194057728",
        embed=embed,
        gifs=["https://a/1.gif", "https://a/web.gif"],
    )

    panel.config["ping"] = False
    panel.config["gifs"].append("https://a/panel.gif")
    panel.embed_config["description"] = "From the panel"
    await panel.save()

    assert stored.welcome["ping"] is False
    assert stored.welcome["channel_id"] == 877293049194057728
    assert stored.welcome["embed"]["title"] == "From the web"
    assert stored.welcome["embed"]["description"] == "From the panel"
    assert stored.welcome["gifs"] == [
        "https://a/1.gif", "https://a/web.gif", "https://a/panel.gif",
    ]
    # The panel now shows what is stored, and its next save starts from it.
    assert panel.config == panel.base == stored.welcome
    stored.web_save(card=False)
    panel.config["ping"] = True
    await panel.save()
    assert stored.welcome["card"] is False and stored.welcome["ping"] is True


async def test_a_save_keeps_the_keys_it_does_not_know(_cold_settings):
    stored = _Stored(
        {
            "enabled": True,
            "later": {"a": [1]},
            "embed": {"title": "T", "url": "https://x", "footer": {"text": "f", "x": 1}},
        }
    )
    cog, panel = await _open_panel(stored)
    panel.config["enabled"] = False
    await panel.save()
    assert stored.welcome["later"] == {"a": [1]}
    assert stored.welcome["embed"]["url"] == "https://x"
    assert stored.welcome["embed"]["footer"] == {"text": "f", "icon": "", "x": 1}

    # A key the dashboard dropped meanwhile does not come back.
    del stored.settings["welcome"]["later"]
    panel.config["enabled"] = True
    await panel.save()
    assert "later" not in stored.welcome


async def test_the_commands_keep_a_dashboard_save_and_unknown_keys(
    _cold_settings, monkeypatch
):
    stored = _Stored({"enabled": True, "later": 1})
    cog = _make_cog(stored)
    real = cog.get_config
    reads = []

    async def _get_config(guild_id):
        config = await real(guild_id)
        if not reads:
            stored.web_save(card=False)  # lands right after the command's read
        reads.append(guild_id)
        return config

    monkeypatch.setattr(cog, "get_config", _get_config)
    await Welcome.welcome_disable.callback(cog, _Ctx(_FakeGuild()))
    assert stored.welcome["enabled"] is False
    assert stored.welcome["card"] is False
    assert stored.welcome["later"] == 1


@pytest.mark.parametrize("stored, told", [(None, False), (False, False), (True, True)])
async def test_disable_says_when_the_dm_still_goes_out(_cold_settings, stored, told):
    row = _Stored({"enabled": True})
    if stored is not None:
        row.settings["welcome_dm"] = stored
    ctx = _Ctx(_FakeGuild())
    await Welcome.welcome_disable.callback(_make_cog(row), ctx)
    text = ctx.sends[0][1]["embed"].fields[0].value
    assert text.startswith("Welcome messages have been turned off.")
    assert ("`/welcome dm`" in text) is told
    assert row.settings.get("welcome_dm") is stored  # its own switch


async def test_two_controls_at_once_both_land(_cold_settings):
    stored = _Stored({"enabled": True, "ping": True, "card": True})
    _cog, panel = await _open_panel(stored)

    async def _change(key):
        panel.config[key] = False
        await panel.save()

    await asyncio.gather(_change("ping"), _change("card"))
    assert stored.welcome["ping"] is False and stored.welcome["card"] is False
    assert panel.config == panel.base == stored.welcome


async def test_a_first_save_writes_the_full_config(_cold_settings):
    stored = _Stored(None)
    _cog, panel = await _open_panel(stored)
    panel.config["enabled"] = True
    await panel.save()
    assert stored.welcome == {**_default_config(), "enabled": True}


async def test_removing_a_gif_removes_the_one_that_was_listed(_cold_settings):
    stored = _Stored({"gifs": ["https://a/1.gif", "https://a/2.gif"]})
    _cog, panel = await _open_panel(stored)
    view = ManageGifsView(panel)
    (select,) = [
        item for item in view.walk_children() if isinstance(item, RemoveGifSelect)
    ]
    # The dashboard removed the first one, and another control saved since.
    stored.web_save(gifs=["https://a/2.gif", "https://a/3.gif"])
    panel.config["ping"] = False
    await panel.save()

    async def _refresh(_interaction):
        return None

    view.refresh = _refresh
    select._values = ["1"]
    await select.callback(None)
    assert stored.welcome["gifs"] == ["https://a/3.gif"]


def test_an_import_cannot_bring_unknown_keys():
    cleaned = config_transfer._clean_welcome({"later": 1, "embed": {"url": "x"}})
    assert "later" not in cleaned and "url" not in cleaned["embed"]
