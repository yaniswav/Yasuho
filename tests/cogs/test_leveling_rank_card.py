"""The rank-card customisation seam in ``cogs.community.leveling.leveling`` (RC1).

Three things are pinned here, in ascending order of how expensive a regression
would be:

* the STYLE CACHE contract - one DB read per cold guild, none on a hit, an
  eviction hook for RC2's panel and the dashboard, and a DB failure that
  degrades to the stock card WITHOUT poisoning the cache;
* the DEFAULT RENDER - a golden hash of the stock card's pixels, so that only a
  deliberate redesign can change it;
* the CUSTOM RENDER - a real Pillow smoke test (the ``compress_for_storage``
  house pattern in tests/cogs/test_avatarhistory.py) proving a background and an
  accent actually reach the pixels, that the card's rounded corners survive, and
  that a corrupt stored blob silently falls back to the stock panel.

No network, no database, no Discord: the cog is built around a fake bot holding
a recording pool, exactly as tests/cogs/test_leveling.py does.
"""

from __future__ import annotations

import hashlib
import io
import types

import pytest
from PIL import Image

import cogs.community.leveling.leveling as leveling_module
from cogs.community.leveling import rank_card
from cogs.community.leveling.leveling import Leveling
from tools import card_themes

# ---------------------------------------------------------------------------
# Fixtures: the card's inputs, held constant so the golden hash is meaningful.
# ---------------------------------------------------------------------------

_CARD_ARGS = ("Yasuho Hirose", 12, 3, 15000, 14400, 16900, (88, 101, 242))

# SHA-256 of the stock card's decoded pixels (size, mode, RGBA bytes) rendered
# from _avatar() + _CARD_ARGS. It pins the DEFAULT path - if a future edit
# shifts the layout, recolours the panel or leaks the custom background's
# contrast scrim into the no-config path, this is what catches it. It hashes
# pixels rather than the PNG file because the encoded bytes are not part of the
# contract: a hash of them, captured elsewhere, matched no environment we could
# reproduce, while the decoded pixels were identical across Pillow 11.2.1 to
# 13.0.0, FreeType 2.13.3 to 2.14.3 and zlib 1.3.1/1.3.2 (glibc and musl). The
# font is bundled; a deliberate card redesign regenerates the value in the same
# commit that changes the render.
_STOCK_CARD_PIXELS_SHA256 = (
    "902b65bb3ace886c7e30b0a181dd7f296293e396be860cab5ac0bf0fd72c75ea"
)


def _pixel_digest(rendered):
    with Image.open(io.BytesIO(rendered)) as image:
        header = f"{image.size[0]}x{image.size[1]} {image.mode}\n".encode()
        return hashlib.sha256(header + image.convert("RGBA").tobytes()).hexdigest()


def _avatar():
    buffer = io.BytesIO()
    Image.new("RGBA", (128, 128), (200, 40, 120, 255)).save(buffer, "PNG")
    return buffer.getvalue()


def _render(background=None, accent=(88, 101, 242)):
    name, level, rank_pos, xp, cur_threshold, next_threshold, _default = _CARD_ARGS
    return Leveling._render_rank_card(
        _avatar(),
        name,
        level,
        rank_pos,
        xp,
        cur_threshold,
        next_threshold,
        accent,
        background,
    ).getvalue()


def _background(colour=(20, 200, 90)):
    """A real, stored-shaped background: card-sized WebP, as RC1 persists it."""
    encoded, stored_format = rank_card.validate_and_downscale(
        _png(Image.new("RGB", (1600, 900), colour))
    )
    assert stored_format == "webp"
    return encoded


def _png(image):
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Fake bot / pool.
# ---------------------------------------------------------------------------


class RankCardPool:
    """Fake pool serving the two rank_cards reads, counting every call."""

    def __init__(self, rows=None, backgrounds=None):
        # guild_id -> {"accent": int|None, "background_format": str|None,
        #              "has_background": bool}; absent => no row at all.
        self.rows = rows or {}
        self.backgrounds = backgrounds or {}
        self.config_reads = 0
        self.background_reads = 0
        self.fail_config = False
        self.fail_background = False
        # Recorded (query, args) for every write - the RC2 seam tests below.
        self.executes = []

    async def fetchrow(self, query, *args):
        assert "FROM rank_cards" in query
        self.config_reads += 1
        if self.fail_config:
            raise RuntimeError("db down")
        return self.rows.get(args[0])

    async def fetchval(self, query, *args):
        assert "FROM rank_cards" in query
        self.background_reads += 1
        if self.fail_background:
            raise RuntimeError("db down")
        return self.backgrounds.get(args[0])

    async def execute(self, query, *args):
        assert "rank_cards" in query
        self.executes.append((query, args))
        return "INSERT 0 1"


def _cog(pool):
    return Leveling(types.SimpleNamespace(db_pool=pool, get_cog=lambda name: None))


# ---------------------------------------------------------------------------
# Style cache.
# ---------------------------------------------------------------------------


async def test_cold_read_caches_and_a_hit_costs_no_query():
    pool = RankCardPool(
        rows={7: {"accent": 0x5865F2, "background_format": "webp", "has_background": True}}
    )
    cog = _cog(pool)

    assert await cog.ensure_rank_card_style(7) == ((0x58, 0x65, 0xF2), True)
    assert pool.config_reads == 1
    # Second call is a pure BoundedLRU read.
    assert await cog.ensure_rank_card_style(7) == ((0x58, 0x65, 0xF2), True)
    assert pool.config_reads == 1
    # The blob itself is NEVER pulled in by the style read (scale story).
    assert pool.background_reads == 0


async def test_guild_without_a_row_caches_the_stock_style():
    pool = RankCardPool()
    cog = _cog(pool)

    assert await cog.ensure_rank_card_style(7) == (None, False)
    assert await cog.ensure_rank_card_style(7) == (None, False)
    # A stock guild must not re-query on every /rank either.
    assert pool.config_reads == 1


async def test_accent_only_and_background_only_rows():
    pool = RankCardPool(
        rows={
            1: {"accent": 0xFF0000, "background_format": None, "has_background": False},
            2: {"accent": None, "background_format": "webp", "has_background": True},
        }
    )
    cog = _cog(pool)
    assert await cog.ensure_rank_card_style(1) == ((255, 0, 0), False)
    assert await cog.ensure_rank_card_style(2) == (None, True)


async def test_db_failure_degrades_to_stock_without_poisoning_the_cache():
    """A hiccup must not pin the stock style forever, nor break /rank."""
    pool = RankCardPool(
        rows={7: {"accent": 0xFF0000, "background_format": None, "has_background": False}}
    )
    pool.fail_config = True
    cog = _cog(pool)

    assert await cog.ensure_rank_card_style(7) == (None, False)
    assert 7 not in cog._rank_cards

    pool.fail_config = False
    assert await cog.ensure_rank_card_style(7) == ((255, 0, 0), False)


async def test_invalidate_forces_a_reread():
    pool = RankCardPool(
        rows={7: {"accent": None, "background_format": None, "has_background": False}}
    )
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)
    assert pool.config_reads == 1

    cog.invalidate_rank_card(7)
    pool.rows[7] = {
        "accent": 0x00FF00,
        "background_format": "webp",
        "has_background": True,
    }
    assert await cog.ensure_rank_card_style(7) == ((0, 255, 0), True)
    assert pool.config_reads == 2


async def test_invalidating_an_uncached_guild_is_a_no_op():
    cog = _cog(RankCardPool())
    cog.invalidate_rank_card(12345)  # must not raise


async def test_style_cache_is_bounded():
    """The cap is the whole point: 1000 guilds must not become 1000 entries."""
    pool = RankCardPool()
    cog = _cog(pool)
    for guild_id in range(1500):
        await cog.ensure_rank_card_style(guild_id)
    assert len(cog._rank_cards) == 512


# ---------------------------------------------------------------------------
# Default render: pixel-for-pixel unchanged.
# ---------------------------------------------------------------------------


def test_default_render_matches_the_golden_pixels():
    assert _pixel_digest(_render()) == _STOCK_CARD_PIXELS_SHA256


def test_default_render_never_touches_the_background_painter(monkeypatch):
    """No config => not one extra Pillow operation on the stock path."""

    def _boom(*args, **kwargs):  # pragma: no cover - only runs on a regression
        raise AssertionError("_paint_background must not run without a background")

    monkeypatch.setattr(Leveling, "_paint_background", staticmethod(_boom))
    assert _pixel_digest(_render()) == _STOCK_CARD_PIXELS_SHA256


def test_corrupt_stored_background_falls_back_to_the_stock_card():
    """A member's /rank must survive an undecodable row, not error out."""
    rendered = _render(background=b"this is not a webp file")
    assert _pixel_digest(rendered) == _STOCK_CARD_PIXELS_SHA256


# ---------------------------------------------------------------------------
# Custom render: real Pillow smoke.
# ---------------------------------------------------------------------------


def _open(rendered):
    with Image.open(io.BytesIO(rendered)) as image:
        return image.convert("RGBA")


def test_background_reaches_the_pixels_and_keeps_the_card_geometry():
    rendered = _render(background=_background())
    assert rendered != _render()

    card = _open(rendered)
    assert card.size == rank_card.CARD_SIZE == (880, 240)
    # A point in the empty right-hand strip, above the bar and below the stats:
    # stock card = the flat panel colour, custom card = a green-dominant tint.
    red, green, blue, alpha = card.getpixel((820, 20))
    assert alpha == 255
    assert green > red and green > blue
    # The rounded corner stays transparent: the background is masked to the
    # card's shape rather than pasted as a rectangle.
    assert card.getpixel((0, 0))[3] == 0


def test_background_is_scrimmed_so_the_layout_stays_readable():
    """A pure-white background must not be pasted at full brightness."""
    rendered = _render(background=_background(colour=(255, 255, 255)))
    card = _open(rendered)
    red, green, blue, _alpha = card.getpixel((820, 20))
    assert max(red, green, blue) < 255  # the scrim actually darkened it
    assert min(red, green, blue) > 40  # ...but the image is still visible


def test_accent_reaches_the_progress_bar():
    """The guild accent recolours the bar fill (and the ring)."""
    accent = (255, 0, 128)
    rendered = _render(accent=accent)
    assert rendered != _render()

    card = _open(rendered)
    # Inside the filled portion of the bar: bar_y = 185, bar_h = 30, and the
    # fixture's XP sits ~24% into the level, so x=250 is filled.
    assert card.getpixel((250, 200))[:3] == accent


def test_no_text_takes_the_accent():
    """A dark accent must not make the level unreadable: it is drawn like the name."""
    accent = (255, 0, 128)
    card = _open(_render(accent=accent)).convert("RGB")
    # Right of the avatar ring, above the bar: only text is drawn there.
    colours = {
        colour for _count, colour in card.crop((240, 0, 880, 180)).getcolors(1 << 20)
    }
    assert accent not in colours
    level = card.crop((700, 105, 836, 145)).getcolors(1 << 20)
    assert card_themes.DEFAULT.rank.name in {colour for _count, colour in level}


def test_background_and_accent_compose():
    both = _render(background=_background(), accent=(255, 0, 128))
    assert both != _render()
    assert both != _render(background=_background())
    assert both != _render(accent=(255, 0, 128))
    assert _open(both).size == rank_card.CARD_SIZE


def test_card_geometry_constants_are_shared_with_the_tool():
    """The renderer must not redeclare the dimensions the storage crops to."""
    card = _open(_render())
    assert card.size == rank_card.CARD_SIZE
    assert rank_card.CARD_SIZE == (rank_card.CARD_WIDTH, rank_card.CARD_HEIGHT)


@pytest.mark.parametrize("size", [(400, 400), (2400, 300)])
def test_stored_background_of_any_source_shape_renders(size):
    """Whatever the admin uploaded, the render receives a card-sized blob."""
    encoded, _ = rank_card.validate_and_downscale(
        _png(Image.new("RGB", size, (10, 80, 200)))
    )
    assert _open(_render(background=encoded)).size == rank_card.CARD_SIZE


# ---------------------------------------------------------------------------
# RC2 write seam: set_rank_background / set_rank_accent / clear_rank_card.
#
# The contract this lot exists to prove (see cogs/community/leveling/rank_card.py's
# TODO-CONTRACT): every bot-side write goes through one of these three cog
# methods, and each one invalidates the style cache in the SAME call - so
# there is never a window where the DB has the new value but a cached
# /rank style is still stale. Every writer is tested for both the happy path
# (write lands, cache evicted) and the rejection path (typed error raised,
# NOTHING written, cache left untouched).
# ---------------------------------------------------------------------------


async def _fake_run_image_job(bot, function, *args, **kwargs):
    """Deterministic stand-in for tools.rendering.run_image_job: no executor,
    no semaphore, just calls the function inline - proves the seam ROUTES
    through run_image_job without needing a real event loop/thread pool."""
    return function(*args, **kwargs)


async def test_set_rank_background_writes_through_run_image_job_and_invalidates(
    monkeypatch,
):
    pool = RankCardPool()
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)
    assert 7 in cog._rank_cards

    calls = []

    async def _recording_run_image_job(bot, function, *args, **kwargs):
        calls.append(function)
        return await _fake_run_image_job(bot, function, *args, **kwargs)

    monkeypatch.setattr(
        leveling_module.rendering, "run_image_job", _recording_run_image_job
    )

    raw = _png(Image.new("RGB", (400, 400), (10, 200, 90)))
    background_format = await cog.set_rank_background(7, raw, "image/png")

    assert background_format == rank_card.STORED_FORMAT == "webp"
    assert calls == [rank_card.validate_and_downscale]
    inserts = [c for c in pool.executes if "INSERT INTO rank_cards" in c[0]]
    assert len(inserts) == 1
    assert inserts[0][1][0] == 7  # guild_id
    # The seam invalidates in the SAME call - the contract this lot exists for.
    assert 7 not in cog._rank_cards


async def test_set_rank_background_rejection_writes_nothing_and_keeps_the_cache(
    monkeypatch,
):
    pool = RankCardPool()
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)

    monkeypatch.setattr(leveling_module.rendering, "run_image_job", _fake_run_image_job)

    with pytest.raises(rank_card.UnsupportedFormat):
        await cog.set_rank_background(7, b"not an image", "application/zip")

    assert pool.executes == []
    assert 7 in cog._rank_cards


async def test_set_rank_accent_writes_and_invalidates():
    pool = RankCardPool()
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)

    accent = await cog.set_rank_accent(7, "#5865F2")

    assert accent == 0x5865F2
    inserts = [c for c in pool.executes if "INSERT INTO rank_cards" in c[0]]
    assert len(inserts) == 1
    assert inserts[0][1] == (7, 0x5865F2)
    assert 7 not in cog._rank_cards


async def test_set_rank_accent_rejection_writes_nothing_and_keeps_the_cache():
    pool = RankCardPool()
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)

    with pytest.raises(rank_card.InvalidAccent):
        await cog.set_rank_accent(7, "not-a-colour")

    assert pool.executes == []
    assert 7 in cog._rank_cards


@pytest.mark.parametrize(
    "kwargs, expected_fragment",
    [
        ({}, "DELETE FROM rank_cards"),
        ({"target": "background"}, "SET background = NULL"),
        ({"target": "accent"}, "SET accent = NULL"),
    ],
)
async def test_clear_rank_card_writes_and_invalidates(kwargs, expected_fragment):
    pool = RankCardPool()
    cog = _cog(pool)
    await cog.ensure_rank_card_style(7)

    await cog.clear_rank_card(7, **kwargs)

    assert any(expected_fragment in query for query, _args in pool.executes)
    assert 7 not in cog._rank_cards
