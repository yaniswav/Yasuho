"""Unit tests for the ``/welcome status`` read-only card (Lot BL3).

Covers ``WelcomeStatusView`` in both states (configured / unconfigured) and
the ``welcome status`` subcommand wiring, including the truncated embed
description preview (via ``embed_creator.summarise``). Drives against the
conftest fakes: ``fake_pool`` (records every DB call).
"""

import types

import discord
import pytest

import cogs.config.welcome as welcome_module
from cogs.config.twitch import Twitch
from cogs.config.welcome import Welcome, WelcomeStatusView, _default_config
from tools import card_themes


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
    bot = types.SimpleNamespace(db_pool=fake_pool)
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
