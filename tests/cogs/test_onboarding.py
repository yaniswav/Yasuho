"""Unit tests for the onboarding promo card (Lot O1).

Covers channel selection (``_pick_channel``: priority order, and BOTH
permissions - ``send_messages`` and ``view_channel``), the 30-day repost guard
(``_marker_is_recent`` via ``_maybe_post_card``), the "marker only after a
successful send" idempotence invariant, the guild-locale wrapping of the card
build+send, the Components V2 ceilings, and the DM/no-op fallbacks. Drives
against local fakes following the ``tests/cogs/test_events_retention.py``
pattern (bare ``object.__new__`` cog + ``types.SimpleNamespace`` bot/guild).
"""

import asyncio
import datetime
import types
from unittest.mock import AsyncMock

import discord
import pytest

import cogs.system.onboarding as onboarding
from cogs.system.onboarding import OnboardingCardView, _marker_is_recent, _pick_channel
from tools.quotas import QuotaRegistry


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class _Perms:
    def __init__(self, send_messages, view_channel):
        self.send_messages = send_messages
        self.view_channel = view_channel


class _FakeChannel:
    def __init__(self, name, *, writable=True, send_messages=None, view_channel=None):
        self.name = name
        # ``writable`` sets both flags; the two explicit kwargs let a test flip
        # exactly one of them, which is how view_channel gets its own coverage.
        self._send_messages = writable if send_messages is None else send_messages
        self._view_channel = writable if view_channel is None else view_channel
        self.sent = []
        self.raises = None

    def permissions_for(self, _member):
        return _Perms(self._send_messages, self._view_channel)

    async def send(self, *args, **kwargs):
        if self.raises is not None:
            raise self.raises
        self.sent.append((args, kwargs))


class _FakeOwner:
    def __init__(self, *, raises=None):
        self.sent = []
        self.raises = raises

    async def send(self, *args, **kwargs):
        if self.raises is not None:
            raise self.raises
        self.sent.append((args, kwargs))


def _http_error(status=403):
    """A discord.HTTPException with no network involved."""

    response = types.SimpleNamespace(status=status, reason="nope")
    return discord.HTTPException(response, "boom")


class _FakeGuild:
    def __init__(
        self,
        *,
        guild_id=1,
        name="Guild",
        system_channel=None,
        text_channels=None,
        owner=None,
        me="ME",
    ):
        self.id = guild_id
        self.name = name
        self.system_channel = system_channel
        self.text_channels = text_channels or []
        self.owner = owner
        self.me = me


def _cog(bot):
    cog = object.__new__(onboarding.Onboarding)
    cog.bot = bot
    return cog


def _bot(*, get_guild=None, set_guild=None, resolve_locale=None, monkeypatch=None):
    async def _default_get_guild(_pool, _guild_id, _key, default=None):
        return default

    async def _default_set_guild(_pool, _guild_id, _key, _value):
        pass

    async def _default_resolve(_bot, _guild):
        return "en"

    monkeypatch.setattr(
        onboarding.settings, "get_guild", get_guild or _default_get_guild
    )
    monkeypatch.setattr(
        onboarding.settings, "set_guild", set_guild or _default_set_guild
    )
    monkeypatch.setattr(
        onboarding.i18n, "resolve_guild_locale", resolve_locale or _default_resolve
    )
    return types.SimpleNamespace(db_pool=object())


# ---------------------------------------------------------------------------
# Channel selection
# ---------------------------------------------------------------------------
def test_pick_channel_prefers_system_channel():
    system = _FakeChannel("random-name")
    named = _FakeChannel("general")
    guild = _FakeGuild(system_channel=system, text_channels=[named])
    assert _pick_channel(guild) is system


def test_pick_channel_falls_back_to_named_candidate():
    system = _FakeChannel("random-name", writable=False)
    named = _FakeChannel("bienvenue")
    other = _FakeChannel("random-2")
    guild = _FakeGuild(system_channel=system, text_channels=[other, named])
    assert _pick_channel(guild) is named


def test_pick_channel_falls_back_to_first_writable_text_channel():
    unwritable = _FakeChannel("random-1", writable=False)
    writable = _FakeChannel("random-2")
    guild = _FakeGuild(system_channel=None, text_channels=[unwritable, writable])
    assert _pick_channel(guild) is writable


def test_pick_channel_none_when_nothing_writable():
    unwritable = _FakeChannel("random-1", writable=False)
    guild = _FakeGuild(system_channel=None, text_channels=[unwritable])
    assert _pick_channel(guild) is None


def test_pick_channel_none_when_me_is_none():
    named = _FakeChannel("general")
    guild = _FakeGuild(text_channels=[named], me=None)
    assert _pick_channel(guild) is None


def test_pick_channel_honours_candidate_priority_not_sidebar_order():
    # "chat" sits above "general" in the sidebar, but the candidate list ranks
    # "general" first: the pick follows the list, not the channel positions.
    chat = _FakeChannel("chat")
    general = _FakeChannel("general")
    guild = _FakeGuild(system_channel=None, text_channels=[chat, general])
    assert _pick_channel(guild) is general


def test_pick_channel_skips_an_unwritable_named_candidate():
    # A locked-down #general must not abort the search: the next candidate name
    # wins, and only then the first-writable fallback.
    general = _FakeChannel("general", writable=False)
    lobby = _FakeChannel("lobby")
    other = _FakeChannel("random")
    guild = _FakeGuild(system_channel=None, text_channels=[other, general, lobby])
    assert _pick_channel(guild) is lobby


def test_pick_channel_requires_view_channel_not_just_send_messages():
    # send_messages alone is a trap: a channel we cannot see would 403 (or post
    # a card nobody reads), so it is skipped for one we can actually see.
    blind = _FakeChannel("general", send_messages=True, view_channel=False)
    visible = _FakeChannel("random", send_messages=True, view_channel=True)
    guild = _FakeGuild(system_channel=None, text_channels=[blind, visible])
    assert _pick_channel(guild) is visible


def test_pick_channel_skips_a_system_channel_we_cannot_see():
    system = _FakeChannel("announcements", send_messages=True, view_channel=False)
    lobby = _FakeChannel("lobby")
    guild = _FakeGuild(system_channel=system, text_channels=[lobby])
    assert _pick_channel(guild) is lobby


# ---------------------------------------------------------------------------
# _marker_is_recent
# ---------------------------------------------------------------------------
def test_marker_is_recent_true_within_30_days():
    now = datetime.datetime(2026, 7, 24, tzinfo=datetime.timezone.utc)
    marker = (now - datetime.timedelta(days=10)).isoformat()
    assert _marker_is_recent(marker, now=now) is True


def test_marker_is_recent_false_after_30_days():
    now = datetime.datetime(2026, 7, 24, tzinfo=datetime.timezone.utc)
    marker = (now - datetime.timedelta(days=31)).isoformat()
    assert _marker_is_recent(marker, now=now) is False


def test_marker_is_recent_false_when_unreadable():
    assert _marker_is_recent("not-a-timestamp") is False


def test_marker_is_recent_false_when_missing():
    assert _marker_is_recent(None) is False


def test_marker_is_recent_true_for_a_future_marker():
    # Clock skew must not turn into a double post: when in doubt, stay quiet.
    now = datetime.datetime(2026, 7, 24, tzinfo=datetime.timezone.utc)
    marker = (now + datetime.timedelta(days=2)).isoformat()
    assert _marker_is_recent(marker, now=now) is True


def test_marker_is_recent_reads_a_naive_marker_as_utc():
    # A naive value must never raise the naive-vs-aware TypeError.
    now = datetime.datetime(2026, 7, 24, tzinfo=datetime.timezone.utc)
    naive = datetime.datetime(2026, 7, 20).isoformat()
    assert _marker_is_recent(naive, now=now) is True


@pytest.mark.parametrize("junk", [12345, {"a": 1}, [], "2026-13-45T99:99"])
def test_marker_is_recent_never_raises_on_a_corrupt_value(junk):
    assert _marker_is_recent(junk) is False


# ---------------------------------------------------------------------------
# _maybe_post_card: idempotence
# ---------------------------------------------------------------------------
async def test_fresh_marker_skips_repost(monkeypatch):
    recent = datetime.datetime.now(datetime.timezone.utc).isoformat()

    async def get_guild(_pool, _guild_id, _key, default=None):
        return recent

    set_calls = []

    async def set_guild(_pool, guild_id, key, value):
        set_calls.append((guild_id, key, value))

    bot = _bot(get_guild=get_guild, set_guild=set_guild, monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert channel.sent == []
    assert set_calls == []


async def test_old_marker_reposts(monkeypatch):
    old = (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=45)
    ).isoformat()

    async def get_guild(_pool, _guild_id, _key, default=None):
        return old

    set_calls = []

    async def set_guild(_pool, guild_id, key, value):
        set_calls.append((guild_id, key, value))

    bot = _bot(get_guild=get_guild, set_guild=set_guild, monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert len(channel.sent) == 1
    assert len(set_calls) == 1
    assert set_calls[0][1] == "onboarding_card_posted_at"


async def test_unreadable_marker_reposts(monkeypatch):
    async def get_guild(_pool, _guild_id, _key, default=None):
        return "garbage"

    bot = _bot(get_guild=get_guild, monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert len(channel.sent) == 1


async def test_no_marker_posts(monkeypatch):
    bot = _bot(monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert len(channel.sent) == 1
    kwargs = channel.sent[0][1]
    assert isinstance(kwargs["view"], OnboardingCardView)
    assert [b.kind for b in _buttons(kwargs["view"])] == [
        "alerts", "music", "settings", "help",
    ]


# ---------------------------------------------------------------------------
# DM / no-op fallbacks
# ---------------------------------------------------------------------------
async def test_dm_owner_when_no_writable_channel(monkeypatch):
    owner = _FakeOwner()
    bot = _bot(monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=None, text_channels=[], owner=owner)

    await _cog(bot).on_guild_join(guild)

    assert len(owner.sent) == 1


async def test_no_channel_no_owner_is_a_silent_noop(monkeypatch):
    bot = _bot(monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=None, text_channels=[], owner=None)

    # Must not raise.
    await _cog(bot).on_guild_join(guild)


# ---------------------------------------------------------------------------
# The idempotence invariant: the marker is written ONLY after a send that
# actually landed. A failed send must not burn the one greeting a guild gets.
# ---------------------------------------------------------------------------
async def test_failed_channel_send_does_not_burn_the_marker(monkeypatch):
    set_calls = []

    async def set_guild(_pool, guild_id, key, value):
        set_calls.append((guild_id, key, value))

    bot = _bot(set_guild=set_guild, monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    channel.raises = _http_error(403)
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert channel.sent == []
    assert set_calls == []  # a later join retries


async def test_forbidden_owner_dm_does_not_burn_the_marker(monkeypatch):
    set_calls = []

    async def set_guild(_pool, guild_id, key, value):
        set_calls.append((guild_id, key, value))

    bot = _bot(set_guild=set_guild, monkeypatch=monkeypatch)
    owner = _FakeOwner(raises=_http_error(403))
    guild = _FakeGuild(system_channel=None, text_channels=[], owner=owner)

    await _cog(bot).on_guild_join(guild)

    assert owner.sent == []
    assert set_calls == []


async def test_marker_is_written_after_the_send_never_before(monkeypatch):
    order = []

    async def set_guild(_pool, _guild_id, _key, _value):
        order.append("marker")

    class _OrderedChannel(_FakeChannel):
        async def send(self, *args, **kwargs):
            order.append("send")
            await super().send(*args, **kwargs)

    bot = _bot(set_guild=set_guild, monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=_OrderedChannel("general"))

    await _cog(bot).on_guild_join(guild)

    assert order == ["send", "marker"]


async def test_marker_value_is_timezone_aware_and_reads_back_as_recent(
    monkeypatch,
):
    set_calls = []

    async def set_guild(_pool, guild_id, key, value):
        set_calls.append((guild_id, key, value))

    bot = _bot(set_guild=set_guild, monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=_FakeChannel("general"))

    await _cog(bot).on_guild_join(guild)

    written = set_calls[0][2]
    assert datetime.datetime.fromisoformat(written).tzinfo is not None
    # The value it writes is exactly what the guard must accept next time.
    assert _marker_is_recent(written) is True


async def test_listener_never_raises_on_unexpected_failure(monkeypatch):
    async def boom(_pool, _guild_id, _key, default=None):
        raise RuntimeError("db down")

    bot = _bot(get_guild=boom, monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=_FakeChannel("general"))

    # Must not raise: on_guild_join wraps everything.
    await _cog(bot).on_guild_join(guild)


# ---------------------------------------------------------------------------
# Locale wrapping
# ---------------------------------------------------------------------------
async def test_card_builds_and_sends_under_guild_locale(monkeypatch):
    seen_locale = {}

    async def resolve_locale(_bot, _guild):
        return "fr"

    class _SpyChannel(_FakeChannel):
        async def send(self, *args, **kwargs):
            seen_locale["at_send"] = onboarding.i18n.current_locale.get()
            await super().send(*args, **kwargs)

    channel = _SpyChannel("general")
    bot = _bot(resolve_locale=resolve_locale, monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    assert seen_locale["at_send"] == "fr"
    # The autouse reset_locale fixture (conftest) confirms no leakage; here we
    # confirm the context manager already restored the default before return.
    assert onboarding.i18n.current_locale.get() == onboarding.i18n.DEFAULT_LOCALE


async def test_card_content_is_short_and_pitches_anime_first(monkeypatch):
    bot = _bot(monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(name="My Cool Server", system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    text = _card_text(channel.sent[0][1]["view"])
    assert "My Cool Server" in text
    assert "anime and manga servers" in text
    assert text.index("Anime & manga") < text.index("Music") < text.index("Plus")
    assert "/language server" in text
    # The long getting-started list is gone.
    assert "Getting started" not in text and "Quote" not in text
    assert len([line for line in text.splitlines() if line.strip()]) <= 9


# ---------------------------------------------------------------------------
# Components V2 shape + injection safety
# ---------------------------------------------------------------------------
def _card_text(view):
    return "\n".join(
        c.content for c in view.children[0].children if hasattr(c, "content")
    )


def test_card_stays_well_inside_the_components_v2_ceilings():
    view = OnboardingCardView(_FakeGuild(name="Guild"))
    container = view.children[0]

    # 40 children max per view, 4000 display characters max: keep a wide margin
    # so a long translation can never make a card unsendable in production.
    assert len(list(view.walk_children())) <= 20
    assert len(container.children) <= 10
    assert len(_card_text(view)) < 2000
    assert container.accent_colour is not None


def _buttons(view):
    return [i for i in view.walk_children() if isinstance(i, onboarding.OnboardingButton)]


def test_card_has_four_persistent_buttons_and_no_expiry():
    view = OnboardingCardView(_FakeGuild(name="Guild"))
    buttons = _buttons(view)
    assert [b.kind for b in buttons] == ["alerts", "music", "settings", "help"]
    assert [b.item.style for b in buttons] == [
        discord.ButtonStyle.primary,
        discord.ButtonStyle.primary,
        discord.ButtonStyle.secondary,
        discord.ButtonStyle.secondary,
    ]
    # No timeout, so nothing can disable them; all four are dispatchable.
    assert view.timeout is None
    assert all(b.is_dispatchable() for b in buttons)
    # Ids are permanent: the cards already posted keep dispatching on them.
    assert {b.item.custom_id for b in buttons} == {
        "onb:alerts", "onb:music", "onb:settings", "onb:help"
    }


def test_owner_dm_card_has_no_buttons():
    view = OnboardingCardView(_FakeGuild(name="Guild"), kinds=())
    assert _buttons(view) == []
    assert "buttons below" not in _card_text(view)


async def test_dm_fallback_sends_the_card_without_buttons(monkeypatch):
    owner = _FakeOwner()
    bot = _bot(monkeypatch=monkeypatch)
    guild = _FakeGuild(system_channel=None, text_channels=[], owner=owner)

    await _cog(bot).on_guild_join(guild)

    assert _buttons(owner.sent[0][1]["view"]) == []


@pytest.mark.parametrize("kind", ["alerts", "music", "settings", "help"])
async def test_custom_id_round_trips_through_from_custom_id(kind):
    import re

    button = onboarding.OnboardingButton(kind)
    custom_id = button.item.custom_id
    match = re.fullmatch(onboarding.BUTTON_TEMPLATE, custom_id)
    assert match is not None
    rebuilt = await onboarding.OnboardingButton.from_custom_id(None, None, match)
    assert rebuilt.kind == kind and rebuilt.item.custom_id == custom_id
    # The id carries only the kind: no guild or user id can ride in it.
    assert not any(ch.isdigit() for ch in custom_id)


def test_unknown_kind_does_not_match_the_template():
    import re

    assert re.fullmatch(onboarding.BUTTON_TEMPLATE, "onb:evil") is None


async def test_cog_registers_and_removes_the_dynamic_items():
    calls = []
    bot = types.SimpleNamespace(
        add_dynamic_items=lambda *a: calls.append(("add", a)),
        remove_dynamic_items=lambda *a: calls.append(("remove", a)),
    )
    cog = _cog(bot)
    await cog.cog_load()
    cog.cog_unload()
    assert calls == [
        ("add", (onboarding.OnboardingButton,)),
        ("remove", (onboarding.OnboardingButton,)),
    ]


# --- a message that is only a mention of the bot ----------------------------
BOT_ID = 999


@pytest.fixture
def mention_cog(monkeypatch):
    """The real cog, plus the locale lookups it made. The marker is off limits."""

    async def resolve_locale(_bot, *, user_id, guild_id=None, interaction=None):
        cog.resolved.append((user_id, guild_id))
        return "fr"

    async def no_marker(*_args):
        raise AssertionError("the mention card must not touch the marker")

    monkeypatch.setattr(onboarding.i18n, "resolve_locale", resolve_locale)
    monkeypatch.setattr(onboarding.settings, "get_guild", no_marker)
    monkeypatch.setattr(onboarding.settings, "set_guild", no_marker)
    cog = onboarding.Onboarding(
        types.SimpleNamespace(user=types.SimpleNamespace(id=BOT_ID))
    )
    cog.resolved = []
    return cog


def _mention(content=f"<@{BOT_ID}>", *, manage=False, channel=None, dm=False, **over):
    if channel is None:
        channel = _FakeChannel("general")
    if not hasattr(channel, "id"):
        channel.id = 77
    fields = {
        "content": content,
        "author": types.SimpleNamespace(
            id=2, bot=False, guild_permissions=discord.Permissions(manage_guild=manage)
        ),
        "channel": channel,
        "guild": None if dm else _FakeGuild(guild_id=5),
        "webhook_id": None,
        "reference": None,
    }
    return types.SimpleNamespace(**{**fields, **over})


@pytest.mark.parametrize("content", [f"<@{BOT_ID}>", f"<@!{BOT_ID}>", f"  <@{BOT_ID}>\n"])
async def test_a_bare_mention_gets_one_card_in_the_authors_language(content, mention_cog):
    message = _mention(content)
    await mention_cog.on_message(message)

    (_args, kwargs), = message.channel.sent
    with onboarding.i18n.locale("fr"):
        pitch = onboarding._("I'm the bot for anime and manga servers.")
    assert pitch != "I'm the bot for anime and manga servers."
    text = _card_text(kwargs["view"])
    assert pitch in text and "/help" in text
    assert mention_cog.resolved == [(2, 5)]
    assert kwargs["allowed_mentions"].to_dict() == {"parse": []}


@pytest.mark.parametrize(
    "manage, kinds",
    [(False, ["music", "help"]), (True, ["alerts", "music", "settings", "help"])],
)
async def test_mention_card_shows_the_buttons_the_author_can_use(manage, kinds, mention_cog):
    message = _mention(manage=manage)
    await mention_cog.on_message(message)
    assert [b.kind for b in _buttons(message.channel.sent[0][1]["view"])] == kinds


async def test_mention_card_in_a_dm_has_no_buttons(mention_cog):
    message = _mention(dm=True)
    await mention_cog.on_message(message)
    view = message.channel.sent[0][1]["view"]
    assert _buttons(view) == [] and "/help" in _card_text(view)
    assert mention_cog.resolved == [(2, None)]


@pytest.mark.parametrize(
    "content",
    [
        "", "hello", "@everyone", "@here", f"<@&{BOT_ID}>", "<@12345>",
        f"<@{BOT_ID}> help", f"hi <@{BOT_ID}>", f"<@{BOT_ID}> <@{BOT_ID}>",
    ],
)
async def test_any_other_content_is_dropped_before_anything_is_read(content, mention_cog):
    # Only the content exists: reading any other field would raise.
    await mention_cog.on_message(types.SimpleNamespace(content=content))
    assert mention_cog.resolved == []


@pytest.mark.parametrize(
    "over",
    [
        {"author": types.SimpleNamespace(id=3, bot=True)},
        {"webhook_id": 4},
        {"reference": object()},
        {"channel": _FakeChannel("locked", send_messages=False)},
        {"channel": _FakeChannel("hidden", view_channel=False)},
        {"guild": _FakeGuild(me=None)},
    ],
)
async def test_no_mention_card_for_bots_webhooks_replies_or_closed_channels(over, mention_cog):
    message = _mention(**over)
    await mention_cog.on_message(message)
    assert message.channel.sent == [] and mention_cog.resolved == []


def test_a_thread_needs_its_own_send_permission(monkeypatch):
    perms = discord.Permissions(view_channel=True, send_messages=True)
    monkeypatch.setattr(discord.Thread, "permissions_for", lambda self, me: perms)
    thread = object.__new__(discord.Thread)
    assert onboarding._is_writable(thread, "ME") is False
    perms.update(send_messages=False, send_messages_in_threads=True)
    assert onboarding._is_writable(thread, "ME") is True


async def test_no_mention_card_for_somebody_who_is_blacklisted(mention_cog):
    mention_cog.bot.blacklist = {2}
    mention_cog.bot.is_owner = AsyncMock(return_value=False)
    message = _mention()
    await mention_cog.on_message(message)
    assert message.channel.sent == []
    mention_cog.bot.blacklist = set()
    await mention_cog.on_message(message)  # and the channel's turn was not used up
    assert len(message.channel.sent) == 1


async def test_one_mention_card_per_channel_per_minute(mention_cog, monkeypatch):
    clock = types.SimpleNamespace(now=1000.0)
    monkeypatch.setattr("tools.cooldowns.time.monotonic", lambda: clock.now)
    first, other = _FakeChannel("a"), _FakeChannel("b")
    first.id, other.id = 1, 2

    for _i in range(3):
        await mention_cog.on_message(_mention(channel=first))
    await mention_cog.on_message(_mention(channel=other))
    assert (len(first.sent), len(other.sent)) == (1, 1)
    assert len(mention_cog.resolved) == 2  # a refused mention reads nothing

    clock.now += 59
    await mention_cog.on_message(_mention(channel=first))
    assert len(first.sent) == 1
    clock.now += 2
    await mention_cog.on_message(_mention(channel=first))
    assert len(first.sent) == 2


async def test_two_mentions_at_once_get_one_card(mention_cog, monkeypatch):
    """The channel is taken before the first await, not after the send."""

    async def slow_locale(_bot, **_kwargs):
        await asyncio.sleep(0)
        return "en"

    class _SlowChannel(_FakeChannel):
        async def send(self, *args, **kwargs):
            await asyncio.sleep(0)
            await super().send(*args, **kwargs)

    monkeypatch.setattr(onboarding.i18n, "resolve_locale", slow_locale)
    channel = _SlowChannel("general")
    await asyncio.gather(
        *(mention_cog.on_message(_mention(channel=channel)) for _i in range(2))
    )
    assert len(channel.sent) == 1


async def test_mention_card_falls_back_to_the_default_language(mention_cog, monkeypatch):
    async def no_database(_bot, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(onboarding.i18n, "resolve_locale", no_database)
    message = _mention()
    # A French context: the card must set English itself, not inherit it.
    with onboarding.i18n.locale("fr"):
        await mention_cog.on_message(message)
    (_args, kwargs), = message.channel.sent
    assert "I'm the bot for anime and manga servers." in _card_text(kwargs["view"])


async def test_a_failed_mention_card_is_not_raised(mention_cog):
    channel = _FakeChannel("general")
    channel.raises = _http_error(403)
    await mention_cog.on_message(_mention(channel=channel))
    assert channel.sent == []


def test_the_mention_listener_is_registered():
    assert ("on_message", "on_message") in onboarding.Onboarding.__cog_listeners__


# --- button callbacks -------------------------------------------------------
class _Resp:
    def __init__(self):
        self.sent = []

    def is_done(self):
        return False

    async def send_message(self, content=None, **kwargs):
        self.sent.append((content, kwargs))


def _click(*, manage, guild=True):
    return types.SimpleNamespace(
        guild=types.SimpleNamespace(id=1) if guild else None,
        user=types.SimpleNamespace(
            id=2, guild_permissions=discord.Permissions(manage_guild=manage)
        ),
        response=_Resp(),
        followup=types.SimpleNamespace(),
    )


@pytest.fixture
def openers(monkeypatch):
    calls = []

    def fake(name):
        async def _open(interaction, **kwargs):
            calls.append(name)
            if name == "alerts":
                # The card's channel says nothing about where alerts belong.
                assert kwargs == {"preselect_channel": False}

        return _open

    monkeypatch.setattr("cogs.anilist.alerts_wizard.open_anime_alerts_wizard", fake("alerts"))
    monkeypatch.setattr("cogs.config.settings.open_config_panel", fake("settings"))
    monkeypatch.setattr("cogs.system.help.open_help_home", fake("help"))
    monkeypatch.setitem(onboarding._OPENERS, "music", fake("music"))
    return calls


@pytest.mark.parametrize("kind", ["alerts", "music", "settings", "help"])
async def test_each_button_calls_its_entry_point_for_a_manager(kind, openers):
    inter = _click(manage=True)
    await onboarding.OnboardingButton(kind).callback(inter)
    assert openers == [kind]
    assert inter.response.sent == []


@pytest.mark.parametrize("kind", ["alerts", "settings"])
async def test_manager_buttons_refuse_everyone_else_ephemerally(kind, openers):
    inter = _click(manage=False)
    await onboarding.OnboardingButton(kind).callback(inter)
    assert openers == []
    (text, kwargs), = inter.response.sent
    assert "Manage Server" in text and kwargs["ephemeral"] is True


@pytest.mark.parametrize("kind", ["music", "help"])
async def test_music_and_help_buttons_are_open_to_everyone(kind, openers):
    await onboarding.OnboardingButton(kind).callback(_click(manage=False))
    assert openers == [kind]


async def test_buttons_refuse_outside_a_server(openers):
    inter = _click(manage=True, guild=False)
    await onboarding.OnboardingButton("alerts").callback(inter)
    assert openers == [] and inter.response.sent


# --- the music button --------------------------------------------------------
class _ZeroLengthTrack:
    """A playing track sonolink reports as falsy (``__len__`` is its length)."""

    def __len__(self):
        return 0


def _channel(name):
    return types.SimpleNamespace(mention="#" + name)


def _player(monkeypatch, *, current=None, home=None, channel=None):
    import sonolink

    # Imported before the patch: cogs.music.player subclasses sonolink.Player,
    # and must never be defined on top of the fake.
    import cogs.music.music  # noqa: F401

    class _FakePlayer:
        pass

    monkeypatch.setattr(sonolink, "Player", _FakePlayer)
    player = _FakePlayer()
    player.current, player.home, player.channel = current, home, channel
    return player


def _music_click(*, cog=True, connected=True, player=None, in_voice=True):
    """A click by a member WITHOUT Manage Server, recording every answer."""

    inter = _click(manage=False)
    music = types.SimpleNamespace(_nodes_connected=lambda: connected)
    inter.client = types.SimpleNamespace(
        get_cog=lambda name: music if cog and name == "Music" else None
    )
    inter.guild.voice_client = player
    inter.user.voice = (
        types.SimpleNamespace(channel=_channel("voice")) if in_voice else None
    )
    inter.music = music
    inter.deferred = []
    inter.followups = []

    async def defer(**kwargs):
        inter.deferred.append(kwargs)

    async def followup_send(content=None, **kwargs):
        inter.followups.append((content, kwargs))
        return "MESSAGE"

    inter.response.defer = defer
    inter.response.is_done = lambda: bool(inter.deferred)
    inter.followup.send = followup_send
    return inter


async def _press_music(inter):
    await onboarding.OnboardingButton("music").callback(inter)


def _only_refusal(inter):
    (text, kwargs), = inter.response.sent
    assert kwargs == {"ephemeral": True}
    assert inter.deferred == [] and inter.followups == []
    return text


def _only_card(inter):
    from cogs.music.music import VibeCard

    assert inter.response.sent == []
    assert [d["ephemeral"] for d in inter.deferred] == [True]
    (_text, kwargs), = inter.followups
    assert kwargs["ephemeral"] is True
    assert isinstance(kwargs["view"], VibeCard)
    return kwargs["view"]


@pytest.mark.parametrize("state", [{"cog": False}, {"connected": False}])
async def test_music_button_says_when_music_is_unavailable(state, monkeypatch):
    # Checked first: a live session and a member out of voice change nothing.
    player = _player(monkeypatch, current=object(), home=_channel("music"))
    inter = _music_click(player=player, in_voice=False, **state)
    await _press_music(inter)
    assert _only_refusal(inter) == (
        "Music is unavailable right now. Try again in a few minutes."
    )


@pytest.mark.parametrize("home, expected", [("music", "#music"), (None, "#lounge")])
async def test_music_button_points_at_the_live_session(home, expected, monkeypatch):
    # The track is falsy, and the member is not in voice: neither may matter.
    player = _player(
        monkeypatch,
        current=_ZeroLengthTrack(),
        home=_channel(home) if home else None,
        channel=_channel("lounge"),
    )
    inter = _music_click(player=player, in_voice=False)
    await _press_music(inter)
    assert _only_refusal(inter) == f"The player is already active in {expected}."


async def test_music_button_goes_on_when_the_session_has_no_known_channel(monkeypatch):
    inter = _music_click(player=_player(monkeypatch, current=_ZeroLengthTrack()))
    await _press_music(inter)
    _only_card(inter)


async def test_music_button_asks_a_member_out_of_voice_to_join():
    inter = _music_click(in_voice=False)
    await _press_music(inter)
    assert _only_refusal(inter) == "Join a voice channel, then press this button again."


async def test_music_button_opens_a_private_vibe_card_bound_for_its_timeout():
    inter = _music_click()
    await _press_music(inter)
    view = _only_card(inter)
    assert view.author_id == inter.user.id and view.cog is inter.music
    assert view.message == "MESSAGE"


async def test_music_button_opens_the_card_beside_an_idle_player(monkeypatch):
    player = _player(monkeypatch, home=_channel("music"), channel=_channel("lounge"))
    inter = _music_click(player=player)
    await _press_music(inter)
    _only_card(inter)


async def test_music_card_speaks_the_clickers_locale(monkeypatch):
    async def resolve(_interaction):
        onboarding.i18n.current_locale.set("fr")

    monkeypatch.setattr(onboarding.i18n, "apply_interaction_locale", resolve)
    inter = _music_click()
    button = onboarding.OnboardingButton("music")
    # The order discord.py dispatches a dynamic item in: check, then callback.
    assert await button.interaction_check(inter)
    await button.callback(inter)
    text = _card_text(_only_card(inter))
    assert onboarding.i18n._("## \N{HEADPHONE} Choose your vibe") in text
    assert "Choose your vibe" not in text


@pytest.mark.parametrize("path", ["genre", "search"])
@pytest.mark.parametrize(
    "error, answer",
    [
        (ConnectionError("exceeded the 15.00 seconds timeout"), "problem is on my side"),
        (ValueError("a bug"), "Something went wrong"),
    ],
)
async def test_a_failed_join_from_the_private_card_still_answers(
    path, error, answer, monkeypatch
):
    # sonolink's connect timeout is a bare ConnectionError; the REAL cog methods
    # and connect_player run here, from the card the button opened.
    from cogs.music import music as music_module
    from cogs.music import views as music_views
    from tools import music_health

    inter = _music_click()
    await _press_music(inter)
    card = _only_card(inter)

    async def connect(cls=None, timeout=None):
        raise error

    async def guard(_ctx, _query):
        return True

    monkeypatch.setattr(
        music_health, "health", music_health.MusicHealth()
    )
    monkeypatch.setattr(music_module.discord, "Member", types.SimpleNamespace)
    cog = card.cog
    cog.bot = types.SimpleNamespace()
    cog._nodes_available = lambda: True
    cog._guard_query = guard
    cog.quotas = QuotaRegistry()
    cog._start_genre = types.MethodType(music_module.Music._start_genre, cog)
    cog._play_query = types.MethodType(music_module.Music._play_query, cog)

    pick = _music_click()
    pick.channel = _channel("general")
    pick.user.voice.channel.connect = connect
    if path == "genre":
        select = next(
            c for c in card.walk_children() if isinstance(c, music_views._GenreSelect)
        )
        select._values = [select.options[0].value]
        await select.callback(pick)
    else:
        modal = music_views._VibeSearchModal(cog, pick.user.id)
        modal.query_field._value = "a song"
        await modal.on_submit(pick)

    # A visible "thinking" state, which this one followup then fills.
    assert pick.deferred == [{"ephemeral": True, "thinking": True}]
    (text, kwargs), = pick.followups
    assert answer in text and kwargs["ephemeral"] is True


def test_onboarding_module_has_no_fstring_prose():
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(onboarding.__file__).read_text())
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.JoinedStr)]


async def test_send_disables_every_mention(monkeypatch):
    # A guild name is attacker-controlled text that lands inside a TextDisplay;
    # the bot's default allowed_mentions still permits user pings, so the card
    # pins them off explicitly.
    bot = _bot(monkeypatch=monkeypatch)
    channel = _FakeChannel("general")
    guild = _FakeGuild(name="<@1234567890> @everyone", system_channel=channel)

    await _cog(bot).on_guild_join(guild)

    mentions = channel.sent[0][1]["allowed_mentions"]
    assert mentions.everyone is False
    assert mentions.users is False
    assert mentions.roles is False


# --- the entry points the buttons reuse ------------------------------------
async def test_open_config_panel_refuses_a_non_manager_before_any_read():
    from cogs.config import settings as config_settings

    class _Cog:
        async def _config_state(self, guild):
            raise AssertionError("must not read state for a non-manager")

    inter = _click(manage=False)
    inter.client = types.SimpleNamespace(get_cog=lambda name: _Cog())
    await config_settings.open_config_panel(inter)
    (text, kwargs), = inter.response.sent
    assert "Manage Server" in text and kwargs["ephemeral"] is True


async def test_open_help_home_is_ephemeral_and_never_reposted(monkeypatch):
    from cogs.system import help as help_module

    sent = {}

    async def followup_send(**kwargs):
        sent.update(kwargs)
        return "MESSAGE"

    async def defer(**kwargs):
        sent["deferred"] = kwargs

    leveling = types.SimpleNamespace(is_enabled=lambda gid: True)
    bot = types.SimpleNamespace(
        prefixes={}, default_prefix="?",
        user=types.SimpleNamespace(
            name="Yasuho", display_avatar=types.SimpleNamespace(url="https://x/a.png")
        ),
        get_cog=lambda name: leveling,
    )
    category = {
        "emoji": "x", "name": "Music", "description": "d", "groups": [], "total": 3,
    }
    monkeypatch.setattr(help_module, "build_categories", lambda b: [category])
    inter = _click(manage=False)
    inter.client = bot
    inter.guild = types.SimpleNamespace(id=1, member_count=3)
    inter.response.defer = defer
    inter.followup = types.SimpleNamespace(send=followup_send)
    done = []
    inter.response.is_done = lambda: bool(done)

    await help_module.open_help_home(inter)

    assert sent["ephemeral"] is True and sent["deferred"]["ephemeral"] is True
    view = sent["view"]
    assert view.ephemeral is True and view.message == "MESSAGE"
    # Buried-menu re-posting is a public channel.send: never for this copy.
    view.message = object()
    inter.channel = object()
    assert await view._is_buried(inter) is False
