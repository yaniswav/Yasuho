"""The look of the player panel: its cover, its progress bar and /music cover."""

import json
import types

import discord
import pytest

from tests.cogs.test_music_panel_actions import panel  # noqa: F401 - fixture
from tests.cogs.test_music_panels import room  # noqa: F401 - fixture

from cogs.config import config_transfer
from cogs.music import bar, guild_config, music, views
from cogs.system import dashboard_sync
from tools import settings

WIDE = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
SQUARE = "https://i.scdn.co/image/abc"


@pytest.fixture(autouse=True)
def _plain_bar():
    bar._emojis.clear()
    yield
    bar._emojis.clear()


class _App:
    """The application's emojis, as Discord keeps them."""

    def __init__(self, *names, refuses=False):
        self.emojis = [_Emoji(name) for name in names]
        self.refuses, self.made = refuses, []

    async def fetch_application_emojis(self):
        return self.emojis

    async def create_application_emoji(self, *, name, image):
        assert image.startswith(b"\x89PNG") and len(image) < 256 * 1024
        assert 2 <= len(name) <= 32
        if self.refuses:
            raise discord.HTTPException(types.SimpleNamespace(status=400, reason=""), "no")
        self.made.append(name)
        return _Emoji(name)


class _Emoji:
    def __init__(self, name):
        self.name = name

    def __str__(self):
        return f"<:{self.name}:1>"


def _pieces(filled):
    drawn = bar.draw(filled).replace("<:" + bar.PREFIX, "").split(":1>")
    assert drawn.pop() == "" and len(drawn) == bar.SEGMENTS
    return drawn


async def test_only_the_missing_emojis_are_added():
    app = _App("other", bar.PREFIX + "left_full")
    await bar.load(app)
    assert app.made == [bar.PREFIX + p for p in bar.PIECES if p != "left_full"]
    middle = bar.SEGMENTS - 2
    assert _pieces(0) == ["left_dot"] + ["middle_empty"] * middle + ["right_empty"]
    assert _pieces(1)[:3] == ["left_full", "middle_dot", "middle_empty"]
    for end in (bar.SEGMENTS - 1, bar.SEGMENTS, 99):
        assert _pieces(end) == ["left_full"] + ["middle_full"] * middle + ["right_dot"]


async def test_without_the_emojis_the_bar_is_plain(caplog):
    await bar.load(_App(refuses=True))
    assert "plain characters" in caplog.text
    assert bar.draw(2) == "▬▬🔘" + "▬" * (bar.SEGMENTS - 3)


def _shown(view):
    items = list(view.walk_children())
    large = [i for i in items if isinstance(i, discord.ui.MediaGallery)]
    small = [i for i in items if isinstance(i, discord.ui.Thumbnail)]
    return len(large), len(small)


@pytest.mark.parametrize(
    "cover, large, shown",
    [
        (WIDE, True, (1, 0)),
        (WIDE, False, (0, 1)),
        (SQUARE, True, (0, 1)),
        (None, True, (0, 0)),
    ],
)
def test_a_cover_is_large_when_it_is_wide_and_wanted(
    panel, monkeypatch, cover, large, shown  # noqa: F811
):
    monkeypatch.setattr(views, "_cover_url", lambda player, track: cover)
    panel.player.large_cover = large
    panel.view._build()
    assert _shown(panel.view) == shown
    assert panel.view.to_components()
    if cover:
        track = panel.player.current
        assert f'"description": "{track.title} - {track.author}"' in json.dumps(
            panel.view.to_components()
        )


@pytest.mark.parametrize("playing", [True, False])
@pytest.mark.parametrize("size, large", [("large", True), ("small", False)])
async def test_the_command_changes_the_panel_at_once(
    panel, monkeypatch, playing, size, large  # noqa: F811
):
    saved, sent = [], []

    async def save(_pool, *args):
        saved.append(args)

    async def send(text, **kwargs):
        sent.append((text, kwargs))

    monkeypatch.setattr(settings, "set_guild", save)
    monkeypatch.setattr(views, "_cover_url", lambda player, track: WIDE)
    panel.player.controller = panel.view
    panel.player.large_cover = not large
    ctx = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=7),
        voice_client=panel.player if playing else None,
        send=send,
    )
    cog = types.SimpleNamespace(bot=types.SimpleNamespace(db_pool=None))
    await music.Music.cover_cmd.callback(cog, ctx, size)
    assert saved == [(7, guild_config.KEY_LARGE_COVER, large)]
    assert size in sent[0][0] and sent[0][1] == {"ephemeral": True}
    assert panel.view.message.edits == playing
    if playing:
        assert _shown(panel.view) == ((1, 0) if large else (0, 1))


async def test_the_choice_is_read_strictly_and_copied(monkeypatch):
    stored = {}

    async def read(_pool, _guild_id, key):
        return stored.get(key)

    monkeypatch.setattr(settings, "get_guild", read)
    for value, large in ((None, True), (False, False), (True, True), ("junk", True)):
        stored[guild_config.KEY_LARGE_COVER] = value
        assert await guild_config.large_cover_enabled(object(), 7) is large
    cleaned = config_transfer._clean_music({guild_config.KEY_LARGE_COVER: False})
    assert cleaned[guild_config.KEY_LARGE_COVER] is False


# -- the button and the server's switch for the voice-channel player ----------------
def _page_button(view):
    return [item for item in view.walk_children() if getattr(item, "label", "") == "Player"]


async def test_the_player_button_opens_the_page(panel, make_interaction):  # noqa: F811
    assert _page_button(panel.view) == []  # never where the page can't open
    panel.player.player_page = True
    panel.view._build()
    assert panel.view.to_components()
    [button] = _page_button(panel.view)
    opened = []

    async def launch():
        opened.append(True)

    interaction = make_interaction(user_id=7)
    interaction.response.launch_activity = launch
    await button.callback(interaction)
    assert opened == [True]


@pytest.mark.parametrize(
    "opens, slash, said",
    [(True, True, None), (True, False, "/music open"), (False, True, "can't be reached")],
)
async def test_the_open_command_opens_the_page(make_interaction, opens, slash, said):
    done = []

    async def launch():
        done.append(None)

    async def send(text, *, ephemeral):
        assert ephemeral
        done.append(text)

    interaction = make_interaction(user_id=7) if slash else None
    if slash:
        interaction.response.launch_activity = launch
    ctx = types.SimpleNamespace(interaction=interaction, send=send)
    cog = types.SimpleNamespace(_page_opens=lambda: opens)
    await music.Music.open_cmd.callback(cog, ctx)
    [told] = done
    assert told is None if said is None else said in told


@pytest.mark.parametrize("opens", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_server_turns_the_player_on_or_off(
    panel, monkeypatch, enabled, opens  # noqa: F811
):
    saved, sent = [], []

    async def save(_pool, *args):
        saved.append(args)

    async def send(text, **_kwargs):
        sent.append(text)

    monkeypatch.setattr(settings, "set_guild", save)
    panel.player.controller = panel.view
    panel.player.player_page = not enabled
    ctx = types.SimpleNamespace(
        guild=types.SimpleNamespace(id=7), voice_client=panel.player, send=send
    )
    cog = types.SimpleNamespace(
        bot=types.SimpleNamespace(db_pool=None), _page_opens=lambda: opens
    )
    await music.Music.player_cmd.callback(cog, ctx, enabled)
    assert saved == [(7, guild_config.KEY_PLAYER_PAGE, enabled)]
    assert ("is on" if enabled else "is off") in sent[0]
    assert ("available" in sent[0]) == (enabled and not opens)
    assert len(_page_button(panel.view)) == (enabled and opens)
    cleaned = config_transfer._clean_music({guild_config.KEY_PLAYER_PAGE: False})
    assert cleaned[guild_config.KEY_PLAYER_PAGE] is False


async def test_a_change_on_the_dashboard_shows_on_the_panel(panel, monkeypatch):  # noqa: F811
    stored, page = {}, types.SimpleNamespace(opens=True)
    panel.player.large_cover, panel.player.player_page = True, False

    async def read(_pool, _guild_id, key):
        return stored.get(key)

    monkeypatch.setattr(settings, "get_guild", read)
    panel.player.controller = panel.view
    cog = object.__new__(music.Music)
    guild = types.SimpleNamespace(voice_client=panel.player)
    cog.bot = types.SimpleNamespace(
        db_pool=object(), get_guild={7: guild}.get, get_cog={"Activity": page, "Music": cog}.get
    )
    changed = dashboard_sync._INVALIDATORS["music_config"]
    await changed(cog.bot, 7)
    assert len(_page_button(panel.view)) == 1 and panel.view.message.edits == 1
    await changed(cog.bot, 7)  # another music setting: nothing to draw
    assert panel.view.message.edits == 1
    stored["music_player_page"] = False
    await changed(cog.bot, 7)
    assert _page_button(panel.view) == [] and panel.view.message.edits == 2
    stored.clear()
    page.opens = False
    await changed(cog.bot, 7)
    assert _page_button(panel.view) == []
    await changed(cog.bot, 8)  # a server the bot has left
