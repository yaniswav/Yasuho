"""``/play <query>`` typed out of voice keeps the song until the member joins.

The real cog methods and the real card run here, on the fakes of
test_music_room_gates: no node, no gateway.
"""

import asyncio
import re
import time
import types

import discord
import pytest

from tests.cogs.test_music_room_gates import (
    _Channel,
    _cog,
    _member,
    _Player,
    _SLClient,
)

from cogs.music import music, search, vibes, views
from tools import i18n

GUILD_ID = 99


class _Message:
    def __init__(self):
        self.views = []
        self.deleted = False

    async def edit(self, *, view, allowed_mentions):
        assert allowed_mentions.to_dict() == {"parse": []}
        self.views.append(_text(view))

    async def delete(self):
        self.deleted = True


def _text(view):
    return "\n".join(
        item.content
        for item in view.walk_children()
        if isinstance(item, discord.ui.TextDisplay)
    )


@pytest.fixture
def world(monkeypatch):
    """A cog, a guild with no session, and a member who is not in voice."""
    monkeypatch.setattr(music.urlguard, "check_query", _public)
    monkeypatch.setattr(vibes, "VOICE_SETTLE", 0)
    cog = _cog(sl_client=_SLClient())
    cog._pending_watches = vibes.PendingVoiceWatches()
    cog._kept_song_tasks = set()
    cog.bot.user = None
    guild = types.SimpleNamespace(id=GUILD_ID, voice_channels=[], voice_client=None)
    member = _member(9)
    member.guild = guild
    member.bot = False
    return types.SimpleNamespace(cog=cog, guild=guild, member=member)


async def _public(_query):
    return None


def _play_ctx(world, channel=None):
    ctx = types.SimpleNamespace(
        author=world.member,
        channel=channel or _Channel(1),
        guild=world.guild,
        interaction=None,
        cards=[],
        texts=[],
    )

    async def send(content=None, *, view=None, **kwargs):
        if view is None:
            ctx.texts.append(content)
            return None
        assert kwargs["allowed_mentions"].to_dict() == {"parse": []}
        view.posted = _text(view)
        ctx.cards.append(view)
        return _Message()

    async def defer(**_kw):
        return None

    ctx.send, ctx.defer = send, defer
    ctx.voice_client = world.guild.voice_client
    return ctx


async def _play(world, query, **kwargs):
    ctx = _play_ctx(world, **kwargs)
    await music.Music.play.callback(world.cog, ctx, query=query)
    return ctx


def _room(world, *, connect=None):
    room = _Channel(3)
    room.guild = world.guild
    room.members = [world.member]

    async def default(cls=None, timeout=None):
        world.guild.voice_client = _Player(voice_channel=room)
        return world.guild.voice_client

    room.connect = connect or default
    return room


async def _join(world, room):
    """The member's voice event, then whatever it left running."""
    world.member.voice = types.SimpleNamespace(channel=room)
    await world.cog._fire_voice_watch(world.member)
    await asyncio.gather(*world.cog._kept_song_tasks)


async def test_the_song_is_kept_and_starts_on_join_where_it_was_asked(world):
    home = _Channel(1)
    ctx = await _play(world, "my song", channel=home)

    (card,) = ctx.cards
    assert ctx.texts == []
    assert "**my song** will start when you join" in card.posted
    until = int(re.search(r"<t:(\d+):t>", card.posted).group(1))
    assert until == pytest.approx(time.time() + vibes.WATCH_TTL, abs=5)
    assert world.cog.bot.sl_client.searches == []

    await _join(world, _room(world))

    started = world.guild.voice_client
    assert world.cog.bot.sl_client.searches == ["my song"]
    assert started.current.title == "New"
    assert started.home is home and started.dj is world.member
    first, last = card.message.views
    assert first == "Starting **my song**..."
    assert last == "Added **New** by `Artist` to the queue."
    assert home.sends == [] and len(ctx.cards) == 1  # no second card anywhere


async def test_a_member_moved_right_after_the_join_is_followed(world, monkeypatch):
    """A join-to-create hub: the bot must not stay behind in the hub."""
    monkeypatch.setattr(vibes, "VOICE_SETTLE", 0.05)
    ctx = await _play(world, "my song")
    hub, own_room = _room(world), _room(world)

    world.member.voice = types.SimpleNamespace(channel=hub)
    await world.cog._fire_voice_watch(world.member)
    await asyncio.sleep(0.01)
    assert ctx.cards[0].message.views == ["Starting **my song**..."]
    world.member.voice = types.SimpleNamespace(channel=own_room)
    await asyncio.gather(*world.cog._kept_song_tasks)

    assert world.guild.voice_client.channel is own_room


async def test_the_voice_listener_does_not_wait_for_the_song(world):
    release = asyncio.Event()

    async def slow(cls=None, timeout=None):
        await release.wait()
        raise discord.ClientException("too late")

    ctx = await _play(world, "my song")
    room = _room(world, connect=slow)
    world.member.voice = types.SimpleNamespace(channel=room)

    await asyncio.wait_for(
        world.cog.on_voice_state_update(
            world.member,
            types.SimpleNamespace(channel=None),
            types.SimpleNamespace(channel=room),
        ),
        1,
    )

    (task,) = world.cog._kept_song_tasks
    assert not task.done()
    release.set()
    await task
    await asyncio.sleep(0)
    assert world.cog._kept_song_tasks == set()
    assert "unable to join" in ctx.cards[0].message.views[-1]


async def test_an_unsafe_url_is_refused_and_never_kept(world, monkeypatch):
    async def private(_query):
        return "private-address"

    monkeypatch.setattr(music.urlguard, "check_query", private)
    ctx = await _play(world, "http://127.0.0.1:2333/")

    assert ctx.cards == [] and len(world.cog._pending_watches) == 0
    assert "public links" in ctx.texts[0]


async def test_the_query_is_shown_as_inert_clipped_text(world):
    ctx = await _play(world, "**a** [x](https://evil.example) <@5>\n# " + "z" * 500)

    line = next(x for x in ctx.cards[0].posted.splitlines() if "will start" in x)
    assert "\\*\\*a" in line
    assert "://evil" not in line.replace("\\://", "")
    assert "](" not in line
    assert "..." in line and "z" * 100 not in line


async def test_a_second_play_replaces_the_first(world):
    first = (await _play(world, "one")).cards[0]
    second = (await _play(world, "two")).cards[0]
    assert first.message.deleted and not second.message.deleted

    await _join(world, _room(world))

    assert world.cog.bot.sl_client.searches == ["two"]
    assert first.message.views == []


async def test_a_first_card_already_deleted_does_not_stop_the_second(world):
    first = (await _play(world, "one")).cards[0]

    async def gone():
        raise discord.NotFound(types.SimpleNamespace(status=404, reason=""), "gone")

    first.message.delete = gone
    await _play(world, "two")
    await _join(world, _room(world))

    assert world.cog.bot.sl_client.searches == ["two"]


async def test_a_member_who_left_again_gets_the_refusal_not_another_card(world):
    ctx = await _play(world, "my song")
    await world.cog._fire_voice_watch(world.member)  # joined, and gone already
    await asyncio.gather(*world.cog._kept_song_tasks)

    assert len(ctx.cards) == 1 and len(world.cog._pending_watches) == 0
    assert ctx.cards[0].message.views[-1] == "You must be in a voice channel first."


async def test_a_session_started_meanwhile_answers_as_usual(world):
    ctx = await _play(world, "my song")
    world.guild.voice_client = _Player(voice_channel=_Channel(4), home=_Channel(1))

    await _join(world, _room(world))

    assert ctx.cards[0].message.views[-1] == (
        "You must be in my voice channel to do that."
    )
    assert world.guild.voice_client.queue.tracks == []


async def test_an_error_ends_on_the_card_and_goes_no_further(world):
    async def broken(cls=None, timeout=None):
        raise ValueError("boom")

    ctx = await _play(world, "my song")
    await _join(world, _room(world, connect=broken))

    assert "Something went wrong" in ctx.cards[0].message.views[-1]


async def test_a_deleted_card_does_not_stop_the_song(world):
    ctx = await _play(world, "my song")

    async def gone(**_kw):
        raise discord.NotFound(types.SimpleNamespace(status=404, reason=""), "gone")

    ctx.cards[0].message.edit = gone
    await _join(world, _room(world))

    assert world.guild.voice_client.current.title == "New"


async def test_joining_while_the_card_is_being_posted_still_plays(world):
    ctx = _play_ctx(world)
    send = ctx.send

    async def slow_send(*args, **kwargs):
        world.member.voice = types.SimpleNamespace(channel=_room(world))
        await world.cog._fire_voice_watch(world.member)  # no watch yet
        return await send(*args, **kwargs)

    ctx.send = slow_send
    await music.Music.play.callback(world.cog, ctx, query="my song")
    await asyncio.gather(*world.cog._kept_song_tasks)

    assert world.cog.bot.sl_client.searches == ["my song"]


async def test_unloading_the_cog_cancels_the_start_and_says_so(world):
    joining = asyncio.Event()

    async def stuck(cls=None, timeout=None):
        joining.set()
        await asyncio.Event().wait()

    ctx = await _play(world, "my song")
    world.member.voice = types.SimpleNamespace(channel=_room(world, connect=stuck))
    await world.cog._fire_voice_watch(world.member)
    (task,) = world.cog._kept_song_tasks
    await asyncio.wait_for(joining.wait(), 1)

    quiet = types.SimpleNamespace(cancel=lambda: None, shutdown=lambda: None)
    world.cog.bot.remove_dynamic_items = lambda *_items: None
    world.cog._idle_check = world.cog.lyrics_sessions = world.cog._bar_task = quiet
    world.cog.track_failures = quiet
    world.cog.cog_unload()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)  # a missing cancel fails, not hangs
    assert "Something went wrong" in ctx.cards[0].message.views[-1]


async def test_the_answers_speak_the_language_of_the_card(world, monkeypatch):
    spoken = []

    def spy(message):
        spoken.append((i18n.current_locale.get(), message))
        return message

    monkeypatch.setattr(music, "_", spy)
    with i18n.locale("fr"):
        await _play(world, "my song")
    spoken.clear()

    await _join(world, _room(world))

    assert spoken and {locale for locale, _message in spoken} == {"fr"}


async def test_bare_play_still_opens_the_vibe_card(world):
    ctx = _play_ctx(world)
    await world.cog._play_no_query(ctx)
    (card,) = ctx.cards
    assert "will start" not in card.posted

    await _join(world, _room(world))

    assert world.cog.bot.sl_client.searches == []
    assert "Choose your vibe" in card.message.views[-1]


async def test_a_second_bare_play_leaves_the_first_card_alone(world):
    ctx = _play_ctx(world)
    await world.cog._play_no_query(ctx)
    await world.cog._play_no_query(ctx)

    assert [card.message.deleted for card in ctx.cards] == [False, False]


def _click(world):
    """A component or modal click whose followups are recorded."""
    sent = []

    async def followup(content=None, **kwargs):
        sent.append((content, kwargs))
        return _Message()

    async def answer(**_kw):
        return None

    return types.SimpleNamespace(
        user=world.member,
        guild=world.guild,
        channel=_Channel(1),
        response=types.SimpleNamespace(edit_message=answer, defer=answer),
        followup=types.SimpleNamespace(send=followup),
        sent=sent,
    )


async def test_the_play_picker_keeps_the_picked_song_under_its_title(world):
    entry = types.SimpleNamespace(
        title="Picked", subtitle="", uri="https://youtu.be/x", duration_ms=1000
    )
    picker = types.SimpleNamespace(cog=world.cog, entries=(entry,))
    click = _click(world)

    await search.PlayPickerView.choose(picker, click, 0)

    ((_content, kwargs),) = click.sent
    assert kwargs["ephemeral"] is True
    assert "**Picked** will start" in _text(kwargs["view"])
    await _join(world, _room(world))
    assert world.cog.bot.sl_client.searches == ["https://youtu.be/x"]


async def test_a_music_search_pick_keeps_the_plain_sentence(world):
    entry = types.SimpleNamespace(title="Picked", subtitle="", uri="https://youtu.be/x")
    browser = types.SimpleNamespace(
        cog=world.cog,
        active_tab=search.TAB_TRACKS,
        results=types.SimpleNamespace(entries_for=lambda _tab: (entry,)),
    )
    click = _click(world)

    await search.SearchBrowser.pick(browser, click, 0)

    assert [content for content, _kw in click.sent] == [
        "You must be in a voice channel first."
    ]
    assert len(world.cog._pending_watches) == 0


async def test_the_search_modal_keeps_the_plain_sentence(world):
    modal = views._VibeSearchModal(world.cog, world.member.id)
    modal.query_field._value = "my song"
    click = _click(world)

    await modal.on_submit(click)

    assert [content for content, _kw in click.sent] == [
        "You must be in a voice channel first."
    ]
    assert len(world.cog._pending_watches) == 0
