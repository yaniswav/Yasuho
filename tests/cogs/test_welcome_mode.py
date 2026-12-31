"""The welcome greeting's mode: embed (the default), plain text or card alone.

Each mode is checked on what ``build_greeting`` hands to ``send``, the one builder a
real join, both previews and the dashboard's test share.
"""

import types

import discord
import pytest

from tests.cogs.test_channel_access import channel as open_channel

from cogs.config import config_transfer
from cogs.config.welcome import (
    MAX_CONTENT,
    Welcome,
    WelcomeModeSelect,
    WelcomePanel,
    WelcomeStatusView,
    _default_config,
    _merge_defaults,
    wants_card,
)
from tools import settings

CARD = object()


class _Channel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append({**({"content": content} if content else {}), **kwargs})


class _Guild:
    def __init__(self, guild_id=77):
        self.id = guild_id
        self.name = "Hub"
        self.member_count = 42
        self.channel = _Channel()

    def get_channel(self, channel_id):
        return self.channel if channel_id == 5 else None


class _Member:
    def __init__(self, guild=None):
        self.id = 9
        self.bot = False
        self.mention = "<@9>"
        self.display_name = "Newbie"
        self.display_avatar = types.SimpleNamespace(url="https://cdn/a.png")
        self.guild = guild or _Guild()


def _cog(pool=None, *, card=CARD):
    bot = types.SimpleNamespace(
        db_pool=pool, blacklist=set(), get_guild=lambda _guild_id: None
    )
    cog = Welcome(bot)
    cog.renders = 0

    async def _render(member, config=None):
        cog.renders += 1
        return card

    cog._render_card_file = _render
    return cog


def _config(**changes):
    return _merge_defaults({**_default_config(), **changes})


def _pings(kwargs):
    pings = kwargs["allowed_mentions"].to_dict()
    pings.pop("replied_user")  # a greeting replies to nobody
    return pings


# ---------------------------------------------------------------------------
# What each mode sends
# ---------------------------------------------------------------------------


async def test_embed_mode_sends_what_it_always_did():
    cog = _cog()
    kwargs = await cog.build_greeting(_config(), _Member())
    assert set(kwargs) == {"content", "embed", "file", "allowed_mentions"}
    assert kwargs["content"] == "<@9>" and kwargs["file"] is CARD
    assert kwargs["embed"].title == "Welcome Newbie!"

    kwargs = await cog.build_greeting(_config(ping=False, card=False), _Member())
    assert set(kwargs) == {"embed", "allowed_mentions"}
    assert cog.renders == 1


async def test_embed_mode_with_a_failed_card_still_sends_the_embed():
    kwargs = await _cog(card=None).build_greeting(_config(), _Member())
    assert "file" not in kwargs and kwargs["embed"].title == "Welcome Newbie!"


async def test_text_mode_sends_the_description_and_nothing_else():
    cog = _cog()
    config = _config(
        mode="text", random_gif=True, gifs=["https://a/1.gif"], ping=False
    )
    kwargs = await cog.build_greeting(config, _Member())
    assert set(kwargs) == {"content", "allowed_mentions"}
    assert kwargs["content"] == "Welcome to Hub, <@9>! You are member #42."
    assert cog.renders == 0, "no card is drawn for a text greeting"


async def test_text_mode_adds_the_mention_once():
    embed = {"description": "Hi {user}"}
    kwargs = await _cog().build_greeting(_config(mode="text", embed=embed), _Member())
    assert kwargs["content"] == "<@9> Hi Newbie"
    embed = {"description": "Hi {mention}"}
    kwargs = await _cog().build_greeting(_config(mode="text", embed=embed), _Member())
    assert kwargs["content"] == "Hi <@9>"


@pytest.mark.parametrize("mode", ["embed", "text"])
async def test_a_joiner_cannot_post_a_link_through_their_name(mode):
    member = _Member()
    member.display_name = "[Free Nitro](https://evil.co)"
    embed = {"description": "Welcome {user}", "footer": {"text": "{user}"}}
    kwargs = await _cog().build_greeting(
        _config(mode=mode, embed=embed, ping=False), member
    )
    text = kwargs["content"] if mode == "text" else kwargs["embed"].description
    assert text == "Welcome \\[Free Nitro]\\(https\\://evil.co)"
    if mode == "embed":  # a footer shows its text as is, backslashes included
        assert kwargs["embed"].footer.text == member.display_name


@pytest.mark.parametrize("ping", [True, False])
async def test_text_mode_stays_within_the_message_limit(ping):
    # The mention sits past the limit, so it is cut out and has to be put back.
    embed = {"description": "x" * 3000 + "{mention}"}
    kwargs = await _cog().build_greeting(
        _config(mode="text", embed=embed, ping=ping), _Member()
    )
    assert len(kwargs["content"]) == MAX_CONTENT
    assert kwargs["content"].startswith("<@9> ") is ping


@pytest.mark.parametrize("description", ["", "   "])
async def test_text_mode_is_never_empty(description):
    kwargs = await _cog().build_greeting(
        _config(mode="text", embed={"description": description}, ping=False), _Member()
    )
    assert kwargs["content"] == "Welcome <@9>!"


async def test_card_mode_sends_the_card_alone_whatever_the_card_switch():
    kwargs = await _cog().build_greeting(
        _config(mode="card", card=False, ping=False), _Member()
    )
    assert set(kwargs) == {"file", "allowed_mentions"}
    kwargs = await _cog().build_greeting(_config(mode="card"), _Member())
    assert kwargs["content"] == "<@9>" and "embed" not in kwargs


async def test_card_mode_falls_back_to_text_when_the_card_fails():
    kwargs = await _cog(card=None).build_greeting(_config(mode="card"), _Member())
    assert set(kwargs) == {"content", "allowed_mentions"}
    assert kwargs["content"] == "Welcome <@9>!"


@pytest.mark.parametrize("mode", ["embed", "text", "card"])
async def test_only_the_new_member_can_ever_be_pinged(mode):
    embed = {"description": "@everyone <@&55> <@66> {mention}"}
    member = _Member()
    kwargs = await _cog().build_greeting(_config(mode=mode, embed=embed), member)
    assert _pings(kwargs) == {"parse": [], "users": [9]}
    kwargs = await _cog().build_greeting(
        _config(mode=mode, embed=embed, ping=False), member
    )
    assert _pings(kwargs) == {"parse": []}


def test_wants_card():
    assert wants_card(_config()) and not wants_card(_config(card=False))
    assert not wants_card(_config(mode="text"))
    assert wants_card(_config(mode="card", card=False))


async def test_a_real_join_follows_the_mode(monkeypatch):
    async def _get_guild(pool, guild_id, key, default=None):
        return {"enabled": True, "channel_id": "5", "mode": "text", "ping": False}

    monkeypatch.setattr(settings, "get_guild", _get_guild)
    member = _Member()
    await _cog().on_member_join(member)
    (sent,) = member.guild.channel.sent
    assert "embed" not in sent and "file" not in sent and sent["content"]


# ---------------------------------------------------------------------------
# The key itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [None, "", "EMBED", "nope", 1, True, ["text"], {}])
def test_an_absent_or_unknown_mode_is_the_embed(stored):
    assert _merge_defaults({})["mode"] == "embed"
    assert _merge_defaults({"mode": stored})["mode"] == "embed"


def test_config_transfer_carries_the_mode():
    assert config_transfer._clean_welcome({"mode": "card"})["mode"] == "card"
    assert config_transfer._clean_welcome({"mode": "nope"})["mode"] == "embed"
    assert config_transfer._clean_welcome({})["mode"] == "embed"


# ---------------------------------------------------------------------------
# Discord surfaces
# ---------------------------------------------------------------------------


def _text(view):
    return "\n".join(
        c.content for c in view.children[0].children if hasattr(c, "content")
    )


def _panel(config):
    saves = []

    async def _save_changes(guild_id, base, mine):
        saves.append(dict(mine))

    cog = types.SimpleNamespace(save_changes=_save_changes)
    return WelcomePanel(cog, _Guild(), 1, config), saves


async def test_the_panel_shows_and_changes_the_mode():
    panel, saves = _panel(_config(mode="text"))
    assert "Text only" in _text(panel)
    (select,) = [i for i in panel.walk_children() if isinstance(i, WelcomeModeSelect)]
    assert [o.value for o in select.options if o.default] == ["text"]

    async def _rerender(_interaction):
        return None

    panel._rerender = _rerender
    select._values = ["card"]
    await select.callback(None)
    assert [saved["mode"] for saved in saves] == ["card"]


@pytest.mark.parametrize("mode, disabled", [("embed", False), ("text", True), ("card", True)])
async def test_the_switches_a_mode_ignores_are_greyed_out(mode, disabled):
    panel, _saves = _panel(_config(mode=mode))
    states = {
        item.key: item.disabled
        for item in panel.walk_children()
        if isinstance(item, discord.ui.Button) and hasattr(item, "key")
    }
    assert states == {"card": disabled, "random_gif": disabled, "ping": False}


async def test_the_status_card_names_the_mode():
    assert "Card only" in _text(WelcomeStatusView(_Guild(), _config(mode="card")))


@pytest.mark.parametrize("mode, after", [("card", "embed"), ("text", "text")])
async def test_welcome_set_never_leaves_its_message_unseen(mode, after):
    cog = _cog()
    saved = []

    async def _get_config(guild_id):
        return _config(mode=mode)

    async def _save_changes(guild_id, base, config):
        saved.append(config)

    cog.get_config, cog.save_changes = _get_config, _save_changes

    async def _send(**kwargs):
        return None

    guild = _Guild()
    guild.me = object()
    ctx = types.SimpleNamespace(guild=guild, send=_send, author=object())
    await Welcome.welcome_set.callback(cog, ctx, open_channel(5), message="Hello")
    assert saved[0]["mode"] == after and saved[0]["embed"]["description"] == "Hello"


async def test_the_preview_shows_the_greeting_to_the_admin_only():
    sent = []

    async def _send(**kwargs):
        sent.append(kwargs)

    interaction = types.SimpleNamespace(
        user=_Member(), followup=types.SimpleNamespace(send=_send)
    )
    await _cog().send_preview(interaction, _config(mode="card"))
    (kwargs,) = sent
    assert kwargs["ephemeral"] is True and kwargs["file"] is CARD
    assert "embed" not in kwargs
