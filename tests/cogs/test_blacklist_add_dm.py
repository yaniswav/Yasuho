"""blacklist add DMs the user once, before the bans, in their own language.

After the bans the user usually shares no guild with the bot, so Discord would
refuse the DM. It goes first, only when at least one guild can really ban them,
and is taken back when no ban landed in a guild they are in.

Pure fakes only - no Discord, DB or network.
"""

import asyncio
import types

import discord
import pytest

from cogs.moderation import blacklist
from tools import i18n, settings

NOTICE = (
    "You are blacklisted from bot. You can ask to be unblacklisted by send a "
    "message to <@228895251576782858>"
)


def _http_error(cls, status):
    return cls(types.SimpleNamespace(status=status, reason="x"), "x")


class _Dm:
    def __init__(self, log, delete_error):
        self.log = log
        self.delete_error = delete_error

    async def delete(self):
        self.log.append("dm_delete")
        if self.delete_error is not None:
            raise self.delete_error


class _User:
    id = 20

    def __init__(self, log, *, bot=False, dm_error=None, delete_error=None):
        self.log = log
        self.bot = bot
        self.dm_error = dm_error
        self.delete_error = delete_error
        self.texts = []

    def __str__(self):
        return "target"

    async def send(self, text):
        self.log.append("dm")
        self.texts.append(text)
        if self.dm_error is not None:
            raise self.dm_error
        return _Dm(self.log, self.delete_error)


class _Guild:
    """``where`` is "cached", "uncached" (only a fetch finds them) or "absent"."""

    owner_id = 1

    def __init__(
        self, log, gid, *, where="cached", can_ban=True, ban_error=None,
        fetch_error=None, chunked=False,
    ):
        self.log = log
        self.id = gid
        self.where = where
        self.ban_error = ban_error
        self.fetch_error = fetch_error
        self.chunked = chunked
        self.fetches = 0
        self.me = types.SimpleNamespace(
            guild_permissions=discord.Permissions(ban_members=can_ban), top_role=10
        )

    def _member(self, user_id):
        return types.SimpleNamespace(id=user_id, guild=self, top_role=5)

    def get_member(self, user_id):
        return self._member(user_id) if self.where == "cached" else None

    async def fetch_member(self, user_id):
        self.fetches += 1
        if self.fetch_error is not None:
            raise self.fetch_error
        if self.where == "absent":
            raise _http_error(discord.NotFound, 404)
        return self._member(user_id)

    async def ban(self, _user, *, reason=None):
        self.log.append(f"ban{self.id}")
        if self.ban_error is not None:
            raise self.ban_error


class _Pool:
    async def execute(self, *_args):
        return "INSERT 0 1"


class _Context:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


@pytest.fixture(autouse=True)
def user_locales(monkeypatch):
    """Saved per-user languages, read through the real resolve_locale."""
    saved = {}

    async def get_user(_pool, user_id, _key, default=None):
        return saved.get(user_id, default)

    monkeypatch.setattr(settings, "get_user", get_user)
    return saved


async def _add(guilds, user, *, blacklisted=()):
    ctx = _Context()
    bot = types.SimpleNamespace(
        db_pool=_Pool(),
        blacklist=set(blacklisted),
        eager_cache_lock=asyncio.Lock(),
        guilds=guilds,
    )
    cog = blacklist.Blacklist(bot)
    await blacklist.Blacklist.blacklist_add.callback(cog, ctx, user)
    assert bot.blacklist == {*blacklisted, user.id}
    return ctx


async def test_one_dm_goes_out_before_the_first_ban():
    log = []
    user = _User(log)
    await _add([_Guild(log, 1), _Guild(log, 2), _Guild(log, 3, where="absent")], user)

    assert log == ["dm", "ban1", "ban2", "ban3"]
    assert user.texts == [NOTICE]


async def test_no_second_dm_when_already_blacklisted():
    log = []
    guild = _Guild(log, 1, where="uncached")
    await _add([guild], _User(log), blacklisted={20})

    assert log == ["ban1"]
    assert guild.fetches == 0


async def test_no_dm_when_no_server_can_ban_them():
    log = []
    guilds = [_Guild(log, 1, can_ban=False), _Guild(log, 2, where="absent")]
    await _add(guilds, _User(log))

    # The bans are still attempted everywhere.
    assert log == ["ban1", "ban2"]


async def test_a_member_missing_from_the_cache_is_still_told():
    log = []
    await _add([_Guild(log, 1, where="uncached")], _User(log))

    assert log == ["dm", "ban1"]


async def test_a_fully_cached_server_is_not_asked_again():
    log = []
    guild = _Guild(log, 1, where="absent", chunked=True)
    await _add([guild], _User(log))

    assert guild.fetches == 0
    assert log == ["ban1"]


async def test_a_failed_member_lookup_does_not_stop_the_bans():
    log = []
    broken = _Guild(
        log, 1, where="uncached", fetch_error=_http_error(discord.HTTPException, 500)
    )
    await _add([broken, _Guild(log, 2)], _User(log))

    assert log == ["dm", "ban1", "ban2"]


async def test_dm_is_taken_back_when_every_ban_fails():
    log = []
    error = _http_error(discord.Forbidden, 403)
    await _add(
        [_Guild(log, 1, ban_error=error), _Guild(log, 2, ban_error=error)], _User(log)
    )

    assert log == ["dm", "ban1", "ban2", "dm_delete"]


async def test_a_ban_where_they_are_not_a_member_does_not_keep_the_dm():
    log = []
    guilds = [
        _Guild(log, 1, ban_error=_http_error(discord.Forbidden, 403)),
        _Guild(log, 2, where="absent"),
    ]
    await _add(guilds, _User(log))

    assert log == ["dm", "ban1", "ban2", "dm_delete"]


async def test_dm_stays_when_one_member_ban_lands():
    log = []
    guilds = [
        _Guild(log, 1, ban_error=_http_error(discord.Forbidden, 403)),
        _Guild(log, 2),
    ]
    await _add(guilds, _User(log))

    assert log == ["dm", "ban1", "ban2"]


@pytest.mark.parametrize(
    "error", [_http_error(discord.Forbidden, 403), discord.RateLimited(60.0)]
)
async def test_a_refused_dm_still_bans_everywhere(error):
    log = []
    await _add([_Guild(log, 1), _Guild(log, 2)], _User(log, dm_error=error))

    assert log == ["dm", "ban1", "ban2"]


@pytest.mark.parametrize(
    "error", [_http_error(discord.NotFound, 404), discord.RateLimited(60.0)]
)
async def test_a_failed_take_back_is_swallowed(error):
    log = []
    guild = _Guild(log, 1, ban_error=_http_error(discord.Forbidden, 403))
    await _add([guild], _User(log, delete_error=error))

    assert log == ["dm", "ban1", "dm_delete"]


async def test_dm_uses_the_targets_language_and_the_reply_the_owners(user_locales):
    user_locales[20] = "fr"
    log = []
    user = _User(log)
    with i18n.locale("es"):  # the owner's own language
        ctx = await _add([_Guild(log, 1)], user)
        assert i18n.current_locale.get() == "es"

    french = i18n.translations["fr"].gettext(NOTICE)
    assert french != NOTICE
    assert user.texts == [french]
    spanish = i18n.translations["es"].gettext("{user} blacklisted.")
    assert ctx.sent == [spanish.format(user=user)]


async def test_dm_is_english_when_the_target_has_no_saved_language():
    log = []
    user = _User(log)
    with i18n.locale("fr"):
        await _add([_Guild(log, 1)], user)

    assert user.texts == [NOTICE]


async def test_dm_is_english_when_the_language_lookup_fails(monkeypatch):
    async def broken(*_args, **_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(settings, "get_user", broken)
    log = []
    user = _User(log)
    with i18n.locale("fr"):
        await _add([_Guild(log, 1)], user)

    assert log == ["dm", "ban1"]
    assert user.texts == [NOTICE]


async def test_a_bot_account_is_banned_without_a_dm():
    log = []
    guild = _Guild(log, 1, where="uncached")
    await _add([guild], _User(log, bot=True))

    assert log == ["ban1"]
    assert guild.fetches == 0
