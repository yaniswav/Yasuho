"""The now-playing panel: its buttons, its song picker and its last-action line.

A real ``MusicController`` over a real sonolink queue; only Lavalink and Discord
are stand-ins.
"""

import types
from unittest.mock import AsyncMock

import discord
import msgspec
import pytest
import sonolink
from sonolink.rest.schemas.track import Track

from tests.cogs.test_music_panels import (  # noqa: F401 - fixtures
    _inside,
    _said,
    _track,
    room,
)

from cogs.music import actions, controls, music, views
from tools import i18n
from tools.quotas import QuotaRegistry


class _Message:
    def __init__(self):
        self.edits = 0

    async def edit(self, **kwargs):
        self.edits += 1


class _Cog(types.SimpleNamespace):
    def __init__(self, allowed=True):
        super().__init__(allowed=allowed, snapshots=0, bot=None, lyrics_sessions={})
        self.always_on = types.SimpleNamespace(suspend=lambda _guild_id: False)
        self.quotas = QuotaRegistry()

    async def _can_control(self, player, actor):
        return self.allowed

    async def _snapshot(self, player):
        self.snapshots += 1

    _execute_skip = music.Music._execute_skip

    def _is_247_active(self, _guild_id):
        return False

    async def _show_ended(self, player):
        await player.controller.show_ended()


@pytest.fixture
def panel(room, make_interaction):  # noqa: F811
    guild, player = room
    player.last_action = None
    player._last_position, player._last_update = 60_000, 0

    async def pause(value=True):
        player._paused = value

    async def resume():
        player._paused = False

    async def set_volume(value):
        player._volume = value

    async def seek(position):
        player.seeks.append(position)

    player.pause, player.resume, player.set_volume = pause, resume, set_volume
    player.seek, player.seeks = seek, []
    view = views.MusicController(_Cog(), player)
    view.message = _Message()
    player.controller = view

    async def click(handler_name, *args):
        interaction = _inside(make_interaction, guild, player)
        await getattr(view, handler_name)(interaction, *args)
        return interaction

    return types.SimpleNamespace(
        view=view,
        player=player,
        click=click,
        cog=view.cog,
        guild=guild,
        make_interaction=make_interaction,
    )


def _buttons(view):
    return {
        c._handler.__name__: c
        for c in view.walk_children()
        if isinstance(c, discord.ui.Button)
    }


def _picker(view):
    return next(
        (c for c in view.walk_children() if isinstance(c, views._QueueTrackSelect)), None
    )


def _text(view):
    return "\n".join(
        c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay)
    )


async def test_the_pause_button_says_what_it_will_do(panel):
    assert _buttons(panel.view)["_pause"].emoji.name == "⏸️"
    said = await panel.click("_pause")
    assert _buttons(panel.view)["_resume"].emoji.name == "▶️"
    assert _said(said) == []  # the panel tells the whole room, nobody gets a message
    assert " paused the music <t:" in _text(panel.view)
    await panel.click("_resume")
    assert _buttons(panel.view)["_pause"].emoji.name == "⏸️"
    assert " resumed the music <t:" in _text(panel.view)
    assert panel.cog.snapshots == 2 and panel.view.message.edits == 2


async def test_two_people_pressing_pause_leave_the_music_paused(panel):
    await panel.click("_pause")
    first = panel.player.last_action
    await panel.click("_pause")
    assert panel.player.paused and panel.player.last_action is first


async def test_the_position_goes_away_with_its_song(panel):
    await panel.click("_forward")
    assert " moved to " in _text(panel.view)
    panel.player._queue._current_track = _track("Another")
    panel.view._build()
    assert " moved to " not in _text(panel.view)


@pytest.mark.parametrize("after", [["A"], []])
def test_skipping_a_song_on_loop_moves_on_or_changes_nothing(panel, after):
    music._set_autoplay(panel.player, False)
    queue = panel.player.queue
    queue.put([_track(n) for n in after])
    queue.mode = sonolink.QueueMode.LOOP
    assert music.ready_to_skip(panel.player) is bool(after)
    assert queue.mode == (
        sonolink.QueueMode.NORMAL if after else sonolink.QueueMode.LOOP
    )


async def test_an_action_that_failed_is_not_shown(panel):
    panel.player.queue.put(_track("A"))
    before = panel.player.last_action = ("shuffle", 9, {}, 0)

    async def play(*_args, **_kwargs):
        raise RuntimeError("Lavalink is away")

    panel.player.play = play
    await panel.click("_jump", 0, panel.player.queue.tracks[0])
    assert panel.player.last_action is before


async def test_a_panel_that_cannot_be_drawn_does_not_break_the_command(panel):
    async def broken():
        raise RuntimeError("no")

    panel.view._rerender = broken
    await music.refresh_panel(panel.player)


async def test_the_arrows_move_by_fifteen_seconds_and_stay_inside_the_song(panel):
    length = views.track_duration_ms(panel.player.current)
    await panel.click("_forward")
    await panel.click("_rewind")
    panel.player._last_position = 5_000
    await panel.click("_rewind")
    panel.player._last_position = length - 1
    await panel.click("_forward")
    assert panel.player.seeks == [min(75_000, length), min(45_000, length), 0, length]
    assert " moved to " in _text(panel.view)


async def test_the_arrows_are_grey_on_a_live_stream(panel):
    panel.player.current._data.info.is_stream = True
    panel.view._build()
    buttons = _buttons(panel.view)
    assert buttons["_rewind"].disabled and buttons["_forward"].disabled
    assert not buttons["_skip"].disabled
    said = await panel.click("_forward")
    assert _said(said) == ["I can't seek within a live stream."] and panel.player.seeks == []


async def test_loop_goes_through_the_three_modes(panel):
    seen = []
    for _ in range(3):
        await panel.click("_loop_cycle")
        seen.append(panel.player.queue.mode)
    mode = sonolink.QueueMode
    assert seen == [mode.LOOP_ALL, mode.LOOP, mode.NORMAL]


async def test_picking_a_song_plays_it_even_during_a_pause(panel):
    songs = [_track(n) for n in "ABC"]
    panel.player.queue.put(songs)
    panel.player._paused = True
    panel.view._build()
    picker = _picker(panel.view)
    assert [o.value.partition(":")[0] for o in picker.options] == ["0", "1", "2"]
    await panel.click("_jump", 1, songs[1])
    assert panel.player.plays == [(songs[1], False)]
    assert [t.title for t in panel.player.queue.tracks] == ["A", "C"]
    panel.view._build()
    assert "picked B from the queue" in _text(panel.view)


async def test_a_song_that_moved_is_not_replaced_by_another(panel):
    panel.player.queue.put([_track(n) for n in "ABC"])
    panel.view._build()
    asked = list(_picker(panel.view)._tracks.values())[1]
    panel.player.queue.pop_at(0)
    said = await panel.click("_jump", 1, asked)
    assert _said(said) == ["That track is no longer in the queue."]
    assert panel.player.plays == [] and panel.player.last_action is None


@pytest.mark.parametrize(
    "name, args",
    [("_forward", ()), ("_rewind", ()), ("_loop_cycle", ()), ("_jump", (0, None))],
)
async def test_someone_without_the_right_changes_nothing(panel, name, args):
    panel.player.queue.put(_track("A"))
    panel.cog.allowed = False
    said = await panel.click(name, *args)
    assert _said(said) == ["Only a DJ or a moderator can control playback."]
    assert panel.player.last_action is None and panel.view.message.edits == 0
    assert panel.player.plays == [] and panel.player.seeks == []
    assert panel.player.queue.mode == sonolink.QueueMode.NORMAL


async def test_the_fullest_panel_still_fits_in_a_message(panel, monkeypatch):
    """Discord refuses a message of more than 40 components or 4000 characters."""
    player = panel.player
    player.queue.put([_track("T" * 300) for _ in range(40)])
    player.radio_genre = next(iter(views.vibes.GENRES_BY_KEY))
    player.effect_preset = "nightcore"
    player.dj = types.SimpleNamespace(mention="<@123456789012345678>")
    monkeypatch.setattr(views, "is_autoplay_track", lambda track: True)
    monkeypatch.setattr(views, "_cover_url", lambda p, t: "https://i.ytimg.com/a.jpg")
    actions.note(player, types.SimpleNamespace(id=1), "jump", title="T" * 300)
    panel.view._build()
    assert panel.view.cover is not None
    assert len(_picker(panel.view).options) == 25
    assert panel.view.total_children_count <= 40
    assert panel.view.content_length() <= 4000 and panel.view.to_components()
    assert all(len(r.children) <= 5 for r in panel.view.walk_children()
               if isinstance(r, discord.ui.ActionRow))


def test_the_last_action_follows_the_panels_language_and_keeps_titles_harmless():
    player = types.SimpleNamespace(current=object())
    assert actions.last_line(player) is None
    actions.note(player, types.SimpleNamespace(id=5), "jump", title="**@everyone** [x](y)")
    line = actions.last_line(player)
    assert line.startswith("-# <@5> picked ") and "**@everyone**" not in line
    actions.note(player, None, "vote")
    assert "<@" not in actions.last_line(player)
    with i18n.locale("fr"):
        french = actions.last_line(player)
    assert french != actions.last_line(player)


def test_every_action_has_its_sentence():
    playing = types.SimpleNamespace(identifier="x")
    values = {
        "title": "a", "position": "1:00", "volume": 50, "song": "x", "effect": "b",
        "count": 2,
    }
    for what in actions.TEXTS:
        player = types.SimpleNamespace(
            current=None if what in actions.ENDINGS else playing
        )
        actions.note(player, types.SimpleNamespace(id=5), what, **values)
        assert "{" not in actions.last_line(player)


async def test_a_song_picked_during_a_pause_ends_with_a_panel_that_plays(panel):
    """The song's start can draw the panel before the library drops its pause."""
    songs = [_track("A")]
    panel.player.queue.put(songs)
    panel.player._paused = True
    drawn = []
    play = panel.player.play

    async def slow_play(track, *, paused):
        panel.player._paused = True
        await panel.view._rerender()  # track_start, ahead of play()
        drawn.append(set(_buttons(panel.view)) & {"_pause", "_resume"})
        await play(track, paused=paused)
        panel.player._paused = paused

    panel.player.play = slow_play
    await panel.click("_jump", 0, songs[0])
    assert drawn == [{"_resume"}]
    assert set(_buttons(panel.view)) & {"_pause", "_resume"} == {"_pause"}


async def test_disconnecting_says_that_nothing_plays_and_who_did_it(panel):
    edits = []

    async def disconnect():
        panel.player._queue._current_track = None

    async def clear(_guild_id):
        return None

    panel.player.disconnect, panel.cog._clear = disconnect, clear
    stopped = []
    panel.view.stop = lambda: stopped.append(len(edits))
    interaction = _inside(panel.make_interaction, panel.guild, panel.player)

    async def edit_original_response(**kwargs):
        edits.append(kwargs)

    interaction.edit_original_response = edit_original_response
    await panel.view._disconnect(interaction)

    text = _text(panel.view)
    assert "Nothing is playing right now." in text and "Now Playing" not in text
    assert f"<@{interaction.user.id}> disconnected me <t:" in text
    assert [kwargs["view"] for kwargs in edits] == [panel.view]
    assert stopped == [0], "stopped before the edit, which would listen again"
    assert "/play" in text and not _buttons(panel.view)


@pytest.mark.parametrize("answer", ["_confirm", "_cancel"])
async def test_disconnecting_asks_before_it_clears_a_queue(panel, answer):
    left = []

    async def disconnect():
        left.append(True)
        panel.player._queue._current_track = None

    async def clear(_guild_id):
        return None

    panel.player.disconnect, panel.cog._clear = disconnect, clear
    panel.player.queue.put([_track("A"), _track("B")])
    asked = await panel.click("_disconnect")
    (question,), sent = asked.sent[-1]
    assert not left and sent["ephemeral"]
    assert question == "Disconnect and clear 2 songs from the queue?"

    interaction = _inside(panel.make_interaction, panel.guild, panel.player)
    said = []

    async def say(**kwargs):
        said.append(kwargs)

    interaction.edit_original_response = interaction.response.edit_message = say
    await getattr(sent["view"], answer)(interaction)
    assert sent["view"].is_finished()
    assert said[-1]["view"] is None
    if answer == "_cancel":
        assert not left and _buttons(panel.view)
    else:
        assert left and panel.view.message.edits == 1
        assert "disconnected me <t:" in _text(panel.view)


async def test_a_confirmation_left_open_is_checked_again(panel):
    panel.player.queue.put([_track("A")])
    asked = await panel.click("_disconnect")
    ask = asked.sent[-1][1]["view"]
    interaction = _inside(panel.make_interaction, panel.guild, panel.player)
    panel.guild.voice_client = None  # the session ended meanwhile
    await ask._confirm(interaction)
    assert "no longer active" in str(interaction.sent)
    assert _buttons(panel.view)


def test_a_button_that_can_do_nothing_is_greyed_out(panel):
    def off():
        panel.view._build()
        return {name for name, b in _buttons(panel.view).items() if b.disabled}

    panel.player._volume = 100
    assert off() == {"_back", "_shuffle"}
    panel.player._volume = views.VOLUME_BUTTON_MAX
    panel.player.queue.put([_track("A"), _track("B")])
    assert off() == {"_back", "_volume_up"}
    panel.player._volume = 0
    panel.view._track = panel.player.starting = _track("C")  # found by Autoplay: the last song comes back
    assert off() == {"_volume_down"}


def test_the_panel_says_who_has_the_controls_and_what_comes_next(panel):
    panel.player.dj = types.SimpleNamespace(id=5, mention="<@5>")
    panel.player.autoplay = sonolink.AutoPlayMode.DISABLED
    panel.view._build()
    text = _text(panel.view)
    assert "**Controls:** <@5> (DJ)" in text and "Add a song to keep" in text
    panel.player.autoplay = sonolink.AutoPlayMode.ENABLED
    panel.view._build()
    text = _text(panel.view)
    assert "Autoplay picks the next song." in text and "Add a song to keep" not in text
    panel.player.queue.mode = sonolink.QueueMode.LOOP  # the same song comes back
    panel.view._build()
    assert "Autoplay picks" not in _text(panel.view)


def test_who_stopped_the_music_is_forgotten_when_a_song_starts():
    player = types.SimpleNamespace(current=None)
    actions.note(player, types.SimpleNamespace(id=5), "stop")
    assert "<@5> stopped the music" in actions.last_line(player)
    player.current = object()
    assert actions.last_line(player) is None
    actions.forget_ending(player)  # what the start of a song does
    player.current = None
    assert actions.last_line(player) is None
    actions.note(player, types.SimpleNamespace(id=5), "pause")
    actions.forget_ending(player)
    assert player.last_action[0] == "pause"
    assert actions.last_line(player) is None


async def test_a_disconnect_whose_click_expired_still_corrects_the_panel(panel):
    """Otherwise the message keeps the song and buttons that no longer answer."""
    async def disconnect():
        panel.player._queue._current_track = None

    async def clear(_guild_id):
        return None

    panel.player.disconnect, panel.cog._clear = disconnect, clear
    panel.view.stop = lambda: None
    edits = []

    async def edit(**kwargs):
        edits.append(kwargs["view"])

    panel.view.message = types.SimpleNamespace(edit=edit)
    interaction = _inside(panel.make_interaction, panel.guild, panel.player)

    async def expired(**_kwargs):
        response = types.SimpleNamespace(status=404, reason="Not Found")
        raise discord.NotFound(response, "Unknown interaction")

    interaction.edit_original_response = expired
    await panel.view._disconnect(interaction)
    assert edits == [panel.view]


def test_the_panel_says_who_added_what():
    player = types.SimpleNamespace(current=object())
    member = types.SimpleNamespace(id=5)
    actions.note_added(player, member, [])
    assert actions.last_line(player) is None
    actions.note_added(player, member, [_track("A")])
    assert "<@5> added A <t:" in actions.last_line(player)
    actions.note_added(player, member, [_track("A"), _track("B")])
    assert "<@5> added 2 songs <t:" in actions.last_line(player)


async def test_a_panel_deleted_by_hand_no_longer_counts_as_shown(panel):
    channel = types.SimpleNamespace(id=1)

    async def edit(**_kwargs):
        response = types.SimpleNamespace(status=404, reason="Not Found")
        raise discord.NotFound(response, "Unknown Message")

    panel.view.message = types.SimpleNamespace(edit=edit, channel=channel)
    panel.player.controller = panel.view
    assert music.brief_if_shown(panel.player, channel)
    await panel.view._rerender()
    assert music.brief_if_shown(panel.player, channel) == {}
    # Nothing plays yet: the song just added is about to bring its own panel.
    panel.player.queue._current_track = None
    allowed = discord.Permissions(view_channel=True, send_messages=True)
    channel.guild = types.SimpleNamespace(me=None)
    channel.permissions_for = lambda _me: allowed
    assert music.brief_if_shown(panel.player, channel)
    allowed.send_messages = False  # it will not: the answer is all there is
    assert music.brief_if_shown(panel.player, channel) == {}


async def test_removing_a_song_says_who_and_saves_the_queue(panel):
    songs = [_track("A"), _track("B")]
    panel.player.queue.put(songs)
    member = types.SimpleNamespace(id=5)
    gone = await controls.remove(panel.cog, panel.player, member, 1, songs[0])
    assert gone is None and panel.cog.snapshots == 0  # the queue moved on
    gone = await controls.remove(panel.cog, panel.player, member, 0, songs[0])
    assert gone is songs[0] and panel.cog.snapshots == 1
    assert "<@5> removed A from the queue <t:" in actions.last_line(panel.player)


async def test_mixing_the_queue_is_saved_whoever_asks(panel):
    member = types.SimpleNamespace(id=5)
    assert not await controls.shuffle(panel.cog, panel.player, member)
    assert panel.cog.snapshots == 0 and panel.player.last_action is None
    panel.player.queue.put([_track("A"), _track("B")])
    assert await controls.shuffle(panel.cog, panel.player, member)
    assert panel.cog.snapshots == 1


def _lavalink_track(name):
    info = {
        "identifier": "id-" + name,
        "title": name,
        "author": "a",
        "length": 180_000,
        "position": 0,
        "isSeekable": True,
        "isStream": False,
        "sourceName": "youtube",
    }
    return {"encoded": "enc-" + name, "info": info, "pluginInfo": {}, "userData": {}}


async def test_a_song_autoplay_just_found_is_shown_at_its_start(room):  # noqa: F811
    """The real library, fed in Lavalink's order: the old song's end, the new one's
    start, and only then the answer to play() that makes it the current one."""
    old, found = (
        sonolink.models.Playable(
            client=None,
            data=msgspec.convert(_lavalink_track(name), Track),
        )
        for name in ("Old", "Found")
    )
    seen = []

    def dispatch(name, _player, event):
        if name == "track_start":
            seen.append(music.queued_track(event))

    async def update_player(**_kwargs):
        for kind, track, extra in (
            ("TrackEndEvent", old, {"reason": "replaced"}),
            ("TrackStartEvent", found, {}),
        ):
            await player._events_handler._dispatch_event(
                {"type": kind, "track": _lavalink_track(track.title), **extra}
            )
        await view._rerender_for_track(seen[0])
        shown.append(_text(view))

    async def search_track(_query):
        return types.SimpleNamespace(
            result=[found], is_error=lambda: False, is_empty=lambda: False
        )

    node = types.SimpleNamespace(
        _resume_session="session",
        _manager=types.SimpleNamespace(update_player=update_player),
        _client=types.SimpleNamespace(_dispatch=dispatch),
        search_track=search_track,
    )
    player = music.Player(
        node=node,
        autoplay_settings=sonolink.models.AutoPlaySettings(
            mode=sonolink.AutoPlayMode.ENABLED
        ),
    )
    assert player.start_endings == ()  # the constructor ran to its end
    player._guild, player.channel = room[0], room[1].channel
    player._check_inactivity = player._stop_inactivity_timer = lambda: None
    player._queue.current_track = player._original_track = old
    player._last_position = 60_000
    view, shown = views.MusicController(_Cog(), player), []
    view.message = _Message()
    assert "Old" in _text(view) and "01:00" in _text(view)

    assert await player.skip() is found

    assert "Found" in shown[0] and "00:00" in shown[0] and "Old" not in shown[0]
    assert "Autoplay" in shown[0]  # it says where the song comes from
    assert view._rendered_id == found.identifier
    assert player.current is found and player.starting is None


async def test_a_control_seen_before_a_redraw_still_works(panel, monkeypatch):
    """The real store of discord.py: what a click on an older screen still finds."""
    view, player = panel.view, panel.player
    store = discord.ui.view.ViewStore(types.SimpleNamespace())
    first, second, third = (_track(name) for name in "abc")
    player.queue.put([first, second, third])
    view._build()
    store.add_view(view, 7)
    seen = {
        item.custom_id: item for item in view.walk_children() if item.is_dispatchable()
    }
    assert len(seen) == sum(item.is_dispatchable() for item in view.walk_children())
    old = seen["panel:list"].options[1].value  # "b"

    playing = player.queue.current_track
    player.queue.pop_at(0)
    player.queue.current_track = playing  # "a" was removed, not played
    view._build()
    store.add_view(view, 7)
    known = {name for _kind, name in store._views[7]}
    assert {"panel:list", "panel:_pause", "panel:_loop_cycle"} <= known
    skip = _buttons(view)["_skip"].custom_id
    assert skip in seen and skip in known

    # Pressed as the song changes, that one must not skip the next.
    player.queue.current_track = _track("d")
    view._build()
    assert _buttons(view)["_skip"].custom_id != skip
    assert _buttons(view)["_pause"].custom_id == "panel:_pause"

    picked = []
    menu = _picker(view)
    menu._values, menu._picked = [old], AsyncMock(side_effect=lambda *a: picked.append(a))
    await menu.callback(None)
    assert picked == [(None, 0, second)]
    menu._values = [seen["panel:list"].options[0].value]  # "a" is gone
    await menu.callback(None)
    assert picked[1][2] is None
