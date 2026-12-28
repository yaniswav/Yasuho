import logging
import types
import unicodedata

import discord
from discord import app_commands
from discord.ext import commands

from . import help_card, suggestions
from tools import i18n, interactions, settings
from tools.formats import random_colour
from tools.i18n import N_, _, ngettext
from tools.views import AuthorLayoutView, LocaleLayoutView

log = logging.getLogger(__name__)

NO_CATEGORY = "No Category"

# Components V2 caps the combined text of a message's TextDisplay blocks at 4000
# characters (the classic embed description limit was 4096). A category page now
# renders three text blocks - the ``###`` heading, the command body and the
# ``-#`` footer - into a single Container, so they share this one budget instead
# of the embed's separate description / footer allowances. The body is fitted
# against what remains once the heading, footer, truncation notice and a fixed
# control reserve are subtracted (see :meth:`HelpView._build_category`), which
# ports the old 4096-budget, stop-cleanly-before-the-limit line truncation.
CV2_TEXT_BUDGET = 4000

# Slack held back from the text budget for the non-TextDisplay chrome that shares
# the message (the category select's placeholder + option labels, the nav
# buttons). Discord budgets TextDisplay content, but reserving a fixed margin
# keeps a maximal page clear of the 4000 ceiling even if some control text counts.
CV2_CONTROL_RESERVE = 400

# Once this many messages have been posted after the help menu, navigating to a
# new category re-posts the menu at the bottom of the channel instead of editing
# it in place (otherwise it would update far up where the user can no longer see
# it). Self-correcting: right after a re-post nothing is below it, so subsequent
# navigation edits in place again until the channel buries it once more.
REPOST_AFTER_MESSAGES = 4

# Curated, top-level help taxonomy: one entry per line the home page shows.
# Each entry is ``(emoji, display name, home-page description, member cogs)``:
#
#   * ``emoji`` / ``name`` - the dropdown option and page heading. The English name
#     is the key (build_categories, STAFF_CATEGORIES, tests); like the description it
#     is marked with ``N_`` here and translated with ``_(...)`` where it is shown.
#   * ``description`` - a one-line blurb under the entry on the home page.
#   * the trailing list holds one or more cog *class names* (what ``bot.get_cog``
#     expects) grouped under this single, human-friendly category.
#
# The order is positioning first (Yasuho is the bot for anime and manga
# servers), then what a fresh member opens help for - music, games, levels - and
# the admin-facing categories last. Every cog
# with visible commands MUST live in exactly one category (or in EXCLUDED_COGS);
# anything unclaimed is swept into the "Other" catch-all (see
# ``build_categories``) and, redundantly, flagged by the guard test - so "Other"
# should now always be empty.
CATEGORIES = [
    (
        "🎬",
        N_("Anime & Manga"),
        N_("Search AniList, track your list and get airing alerts."),
        ["AniList", "AniListFeed"],
    ),
    (
        "🎵",
        N_("Music"),
        N_("Play music, queue tracks, tune filters and see lyrics."),
        ["Music"],
    ),
    (
        "🎮",
        N_("Fun & Games"),
        N_("Memes, dice, minigames and quick laughs."),
        ["Fun", "Games"],
    ),
    (
        "✨",
        N_("Levels & XP"),
        N_("Earn XP, climb the leaderboard and set up rewards."),
        ["Leveling", "LevelRewards", "LevelConfigUI", "LevelAdmin", "Seasons"],
    ),
    (
        "👤",
        N_("Profile & Personal"),
        N_("Your profile, reminders, AFK and personal preferences."),
        [
            "Profiles",
            "ProfileConnectors",
            "AFK",
            "Reminder",
            "AvatarHistory",
            "UserSettings",
            "Language",
            "Votes",
        ],
    ),
    (
        "🧰",
        N_("Tools & Info"),
        N_("Server info, polls, translations and handy utilities."),
        [
            "Info",
            "Meta",
            "Utility",
            "Extras",
            "SearchWeb",
            "ServerStats",
            "PremiumInfo",
        ],
    ),
    (
        "🛡️",
        N_("Moderation"),
        N_("Kicks, bans, warnings, automod and mod logs."),
        ["Moderation", "Warns", "TempRole", "AutoMod", "ModLog"],
    ),
    (
        "⚙️",
        N_("Server Setup"),
        N_("Welcome messages, starboard, custom commands and more."),
        [
            "Settings",
            "Welcome",
            "Announcements",
            "Milestones",
            "EventReminders",
            "Suggestions",
            "Birthdays",
            "CustomCommands",
            "Starboard",
            "TemporaryRooms",
            "Tickets",
            "Twitch",
            "YouTubeAlerts",
        ],
    ),
    (
        "🎭",
        N_("Roles & Access"),
        N_("Reaction roles, role menus, button roles and verification."),
        ["ReactionRoles", "RoleMenus", "ButtonRoles", "Verification"],
    ),
]
# Pages mostly for the server team: said on the home page, never hidden.
STAFF_CATEGORIES = {"Moderation", "Server Setup", "Roles & Access"}

# The heading a cog's commands get inside a page that has several. Cogs sharing a
# heading are listed together.
GROUP_LABELS = {
    "AniList": N_("Search and lists"),
    "AniListFeed": N_("Alerts for the server"),
    "Fun": N_("Quick laughs"),
    "Games": N_("Games"),
    "Leveling": N_("Ranks"),
    "LevelRewards": N_("Level settings"),
    "LevelConfigUI": N_("Level settings"),
    "LevelAdmin": N_("Level settings"),
    "Seasons": N_("Ranks"),
    "Profiles": N_("Your profile"),
    "ProfileConnectors": N_("Your profile"),
    "AvatarHistory": N_("Your profile"),
    "AFK": N_("Reminders and AFK"),
    "Reminder": N_("Reminders and AFK"),
    "UserSettings": N_("Your settings"),
    "Language": N_("Your settings"),
    "Votes": N_("Your settings"),
    "Info": N_("Server, members and bot"),
    "ServerStats": N_("Server, members and bot"),
    "PremiumInfo": N_("Server, members and bot"),
    "Meta": N_("Look something up"),
    "SearchWeb": N_("Look something up"),
    "Utility": N_("Handy tools"),
    "Extras": N_("Handy tools"),
    "Moderation": N_("Members and messages"),
    "TempRole": N_("Members and messages"),
    "Warns": N_("Warnings"),
    "AutoMod": N_("AutoMod and log"),
    "ModLog": N_("AutoMod and log"),
    "Settings": N_("General"),
    "Welcome": N_("Welcome and events"),
    "Milestones": N_("Welcome and events"),
    "EventReminders": N_("Welcome and events"),
    "Birthdays": N_("Welcome and events"),
    "Announcements": N_("Announcements and alerts"),
    "Twitch": N_("Announcements and alerts"),
    "YouTubeAlerts": N_("Announcements and alerts"),
    "Suggestions": N_("Community"),
    "CustomCommands": N_("Community"),
    "Starboard": N_("Community"),
    "TemporaryRooms": N_("Community"),
    "Tickets": N_("Community"),
    "ReactionRoles": N_("Roles members pick"),
    "RoleMenus": N_("Roles members pick"),
    "ButtonRoles": N_("Roles members pick"),
    "Verification": N_("Verification"),
}

OTHER_EMOJI = "🧩"
OTHER_NAME = N_("Other")
# The catch-all's blurb. It should never render (nothing is unclaimed), but the
# code path stays as a safety net, so it carries a description like any category.
OTHER_DESCRIPTION = N_("Anything not yet sorted into a category.")

# Cogs never surfaced as a category: the help cog wires itself in separately, and
# Admin / BotStats are owner-only (all their commands are hidden, so they never
# surface anyway - listing them here states the intent and lets the guard test
# treat them as claimed).
EXCLUDED_COGS = {"Help", "Admin", "BotStats"}


def build_categories(bot):
    """Resolve :data:`CATEGORIES` against the bot's currently loaded cogs.

    Returns an ordered list of dicts::

        {"emoji": str, "name": str, "description": str,
         "groups": [(cog_label, [commands]), ...], "total": int}

    Only the visible (non-hidden) commands of cogs that actually exist are
    included; a member cog that is unloaded or has no visible commands is
    skipped, and a category with zero visible commands is omitted entirely.

    Any cog with visible commands that is not listed in the taxonomy (and is
    not excluded, e.g. the help cog) is collected into a final "Other"
    category so nothing silently disappears.
    """
    resolved = []
    claimed = set(EXCLUDED_COGS)

    for emoji, name, description, cog_names in CATEGORIES:
        groups = []
        total = 0
        for cog_name in cog_names:
            claimed.add(cog_name)
            cog = bot.get_cog(cog_name)
            if cog is None:
                continue
            cmds = help_card.visible(cog.get_commands())
            if not cmds:
                continue
            groups.append((cog_name, cmds))
            total += len(cmds)
        if total:
            resolved.append(
                {
                    "emoji": emoji,
                    "name": name,
                    "description": description,
                    "groups": groups,
                    "total": total,
                }
            )

    # Catch-all: cogs (and cog-less commands) not claimed by the taxonomy.
    other_groups = []
    other_total = 0
    for cog_name, cog in bot.cogs.items():
        if cog_name in claimed:
            continue
        cmds = help_card.visible(cog.get_commands())
        if not cmds:
            continue
        other_groups.append((cog_name, cmds))
        other_total += len(cmds)

    cogless = help_card.visible([c for c in bot.commands if c.cog is None])
    if cogless:
        other_groups.append((NO_CATEGORY, cogless))
        other_total += len(cogless)

    if other_total:
        resolved.append(
            {
                "emoji": OTHER_EMOJI,
                "name": OTHER_NAME,
                "description": OTHER_DESCRIPTION,
                "groups": other_groups,
                "total": other_total,
            }
        )

    return resolved


def _category_lines(groups, prefix):
    """Render a category's cogs to display lines (pure, no truncation).

    One line per command, under a bold heading per :data:`GROUP_LABELS` label with a
    blank spacer between them. A page with a single heading does not show it.
    """
    headings = {}
    for cog_name, commands_list in groups:
        label = _(GROUP_LABELS.get(cog_name, cog_name))
        headings.setdefault(label, []).extend(commands_list)
    rendered = []
    for label, commands_list in headings.items():
        if len(headings) > 1:
            if rendered:
                rendered.append("")
            rendered.append(f"**{label}**")
        for command in sorted(commands_list, key=lambda c: c.name):
            rendered.append(help_card.line(command, prefix))
    return rendered


def _fold(text):
    """``text`` as people type it: no capitals, no accents."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in folded if not unicodedata.combining(char))


def find_category(categories, text, *, whole=False):
    """The position of the category ``text`` names, or None.

    By its name, the name of one of its cogs or a heading of its page, in English or
    in the current language; else, unless ``whole``, by how its name starts ("roles").
    """
    wanted = _fold(text)
    for position, category in enumerate(categories):
        names = [category["name"]]
        for cog_name, _commands in category["groups"]:
            names += [cog_name, GROUP_LABELS.get(cog_name, cog_name)]
        if any(wanted in (_fold(name), _fold(_(name))) for name in names):
            return position
    if whole:
        return None
    for position, category in enumerate(categories):
        name = category["name"]
        if any(_fold(each).startswith(wanted + " ") for each in (name, _(name))):
            return position
    return None


def find_command(bot, text):
    """``(command, left)``: the command ``text`` starts with, and the words after it."""
    words = text.split()
    command, holder = None, bot
    while words and isinstance(holder, commands.GroupMixin):
        found = holder.all_commands.get(words[0])
        if found is None:
            break
        command = holder = found
        words = words[1:]
    return command, words


def _is_hidden(command):
    """True when ``command``, or a group it is in, is kept off the help pages."""
    return any(each.hidden for each in (command, *command.parents))


def _fit_lines(rendered, budget, notice, empty_text):
    """Join ``rendered`` lines that fit in ``budget``, returning ``(text, truncated)``.

    ``budget`` is the room for the body BEFORE the truncation ``notice`` (the
    caller reserves ``len(notice) + 1`` when computing it). Accumulates lines
    (each costs its length plus one newline once the block is non-empty) until the
    next line would overflow, then stops cleanly. When nothing was rendered the
    body is ``empty_text``; when truncation happened the ``notice`` is appended on
    its own line. This is the verbatim port of the old 4096-budget loop, so the
    biggest category still stops before the limit exactly as before.
    """
    lines = []
    length = 0
    truncated = False
    for line in rendered:
        extra = len(line) + (1 if lines else 0)
        if length + extra > budget:
            truncated = True
            break
        lines.append(line)
        length += extra

    text = "\n".join(lines) if lines else empty_text
    if truncated:
        text = text + "\n" + notice
    return text, truncated


class _HelpCard(LocaleLayoutView):
    """A one-shot Components V2 card: a coloured Container of text blocks.

    Command and group detail, the "I don't know that command" notice and the
    no-categories fallback. Purely
    presentational (no interactive components), so it is a plain LayoutView with
    no author gate, and it is a fresh send that is never edited afterwards (no CV2
    transition trap).
    """

    def __init__(self, blocks, *, timeout=180):
        super().__init__(timeout=timeout)
        container = discord.ui.Container(accent_colour=random_colour())
        for block in blocks:
            container.add_item(discord.ui.TextDisplay(block))
        self.add_item(container)


class CategorySelect(discord.ui.Select):
    """Dropdown of help categories; selecting one jumps to that category."""

    def __init__(self, owner, options):
        self._owner = owner
        super().__init__(
            placeholder=_("Jump to a category..."),
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction):
        try:
            await self._owner.show_category(interaction, self.values[0])
        except Exception:
            log.exception("Failed to render help category")
            await self._owner.report_error(interaction)


class _NavButton(discord.ui.Button):
    """A help navigation button (previous / home / forward).

    Holds the bound view coroutine to run on click; the view methods keep their
    own try/except + logging so each navigation path fails independently exactly
    as the old button callbacks did.
    """

    def __init__(self, on_click, **kwargs):
        self._on_click = on_click
        super().__init__(**kwargs)

    async def callback(self, interaction):
        await self._on_click(interaction)


class HelpView(AuthorLayoutView):
    """Author-restricted, navigable overview of every command category.

    A single Components V2 :class:`~discord.ui.Container` renders the current page
    - the Home welcome page (bot intro + category overview) or one category page
    (bold cog sub-headers + terse command lines) - as TextDisplay blocks, with the
    category dropdown (jump anywhere) and the previous / home / forward buttons
    (step through categories, return home) in trailing ActionRows. State is a
    single index: ``None`` means the Home page, otherwise the position within
    ``self.categories``. Every re-render rebuilds the container in place and edits
    the message ``view=``-only (a CV2 message rejects ``embed=``/``content=``).
    """

    def __init__(self, help_command, categories, timeout=180):
        # Keep the classic help menu's exact deny wording (this surface used
        # AuthorView's default before the Components V2 migration).
        super().__init__(
            help_command.context.author.id,
            timeout=timeout,
            deny_message="This menu isn't for you.",
        )
        self.help_command = help_command
        self.bot = help_command.context.bot
        self.prefix = help_command.context.clean_prefix
        # ``categories`` is a list of resolved category dicts (see
        # ``build_categories``); the index into it is the only navigation state.
        self.categories = categories
        self.index = None
        # An ephemeral copy (open_help_home) must never be re-posted publicly
        # by the "buried" re-post below.
        self.ephemeral = False

    # -- data helpers -----------------------------------------------------

    def _select_options(self):
        options = []
        for position, category in enumerate(self.categories):
            name = category["name"]
            options.append(
                discord.SelectOption(
                    label=_(name),
                    value=str(position),
                    description=ngettext(
                        "{n} command", "{n} commands", category["total"]
                    ).format(n=category["total"]),
                    emoji=category["emoji"],
                )
            )
        return options

    # -- layout -----------------------------------------------------------

    async def rebuild(self):
        """(Re)assemble the layout for the current page, freshly each render.

        Fresh component instances every time (mirroring the house CV2 panels), so
        the same view object can be re-serialised on the next ``view=``-only edit
        or re-post without any stale-item reuse.
        """
        self.clear_items()
        container = discord.ui.Container(accent_colour=random_colour())
        if self.index is None:
            await self._build_home(container)
        else:
            self._build_category(container, self.index)

        container.add_item(discord.ui.Separator())
        container.add_item(
            discord.ui.ActionRow(CategorySelect(self, self._select_options()))
        )

        container.add_item(
            discord.ui.ActionRow(
                _NavButton(
                    self.previous,
                    emoji="◀",
                    style=discord.ButtonStyle.secondary,
                    disabled=not self.index,
                ),
                _NavButton(
                    self.home,
                    emoji="🏠",
                    label=_("Home"),
                    style=discord.ButtonStyle.primary,
                    disabled=self.index is None,
                ),
                _NavButton(
                    self.forward,
                    emoji="▶",
                    style=discord.ButtonStyle.secondary,
                    disabled=self.index == len(self.categories) - 1,
                ),
            )
        )
        self.add_item(container)

    async def _anime_alerts_line(self, guild):
        """One status line on the guild's anime alerts, or None for no line.

        "Set up" means an ENABLED, non-archived feed that tracks at least one
        ANIME title. Cost: the feed cog's own bounded feed read (at most
        ``max_feeds_per_guild`` rows, primary-key prefix) plus one query over
        those channel ids. Only a member with Manage Server is pointed at the
        setup command; everyone else sees no line while nothing is set up. Any
        failure shows nothing: the status line must never break /help.
        """

        try:
            feed_cog = self.bot.get_cog("AniListFeed")
            if feed_cog is None:
                return None
            feeds = await feed_cog._feeds_for_guild(guild.id)
            archival = await feed_cog._feed_archival(guild.id, feeds=feeds)
            live = [
                feed["channel_id"]
                for feed in feeds
                if feed["enabled"] and archival.is_active(feed["channel_id"])
            ]
            rows = (
                await self.bot.db_pool.fetch(
                    "SELECT DISTINCT channel_id FROM anilist_channel_subs "
                    "WHERE guild_id = $1 AND channel_id = ANY($2::bigint[]) "
                    "AND media_type = 'ANIME';",
                    guild.id,
                    live,
                )
                if live
                else []
            )
        except Exception:
            log.exception("Failed to read the anime alerts state for guild %s", guild.id)
            return None
        count = len(rows)
        if count:
            return ngettext(
                "Anime alerts: set up in {count} channel",
                "Anime alerts: set up in {count} channels",
                count,
            ).format(count=count)
        perms = getattr(self.help_command.context.author, "guild_permissions", None)
        if perms is not None and perms.manage_guild:
            return _("Anime alerts: not set up - `/anilistfeed quicksetup`")
        return None

    async def _build_home(self, container):
        """The friendly welcome page shown by the bot-wide help menu."""
        bot = self.bot
        prefix = self.prefix
        guild = self.help_command.context.guild

        # Title + intro beside the bot avatar (the old embed thumbnail, now a
        # Section accessory).
        title = _("{bot} • Help").format(bot=bot.user.name)
        intro = _(
            "Hey there! I'm **{bot}**, glad to help. 💫\n\n"
            "Use the menu to jump to a category, the arrows to browse, "
            "or `{prefix}help <command>` for a specific command."
        ).format(bot=bot.user.name, prefix=prefix)
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay("### " + title),
                discord.ui.TextDisplay(intro),
                accessory=discord.ui.Thumbnail(bot.user.display_avatar.url),
            )
        )
        container.add_item(discord.ui.Separator())

        # Server basics (or DM fallback).
        if guild is not None:
            try:
                # Prefer the Leveling cog's in-memory read-through (level_config
                # with the legacy JSONB fallback resolved at load); fall back to the
                # raw JSONB bool only if that cog is not loaded.
                leveling_cog = bot.get_cog("Leveling")
                if leveling_cog is not None:
                    enabled = leveling_cog.is_enabled(guild.id)
                else:
                    enabled = await settings.get_guild(
                        bot.db_pool, guild.id, "leveling_enabled", False
                    )
                # Off is the default, not a fault: no red mark.
                leveling = _("on") if enabled else _("off")
            except Exception:
                log.exception(
                    "Failed to read leveling state for guild %s", guild.id
                )
                leveling = _("Unknown")
            lines = [
                _("Prefix: `{prefix}`").format(prefix=prefix),
                _("Members: **{members}**").format(members=f"{guild.member_count:,}"),
            ]
            anime_line = await self._anime_alerts_line(guild)
            if anime_line:
                lines.append(anime_line)
            lines.append(_("Leveling: {leveling}").format(leveling=leveling))
            server_block = "**" + _("🏠 Server") + "**\n" + "\n".join(lines)
        else:
            server_block = (
                "**"
                + _("🏠 Direct Messages")
                + "**\n"
                + _("Default prefix: `{prefix}`").format(prefix=prefix)
            )
        container.add_item(discord.ui.TextDisplay(server_block))

        # Curated categories. A CV2 TextDisplay has no per-field 1024-char cap
        # (unlike the old embed fields), so every line goes in one block: per
        # category the emoji + name + visible-command count, then a one-line
        # ``-#`` subtext blurb (translated here from the ``N_`` source stored in
        # CATEGORIES) so the home reads like a phone home screen, not a list.
        categories = self.categories
        lines = []
        total = 0
        for category in categories:
            total += category["total"]
            count = ngettext(
                "{n} command", "{n} commands", category["total"]
            ).format(n=category["total"])
            # Bind before translating: babel's token-based extractor would
            # otherwise capture the literal "name" as a bogus msgid.
            name, blurb = category["name"], category["description"]
            entry = f"{category['emoji']} **{_(name)}** - {count}"
            if name in STAFF_CATEGORIES:
                entry += " " + _("(for the server team)")
            lines.append(entry)
            lines.append("-# " + _(blurb))
        container.add_item(
            discord.ui.TextDisplay(
                "**" + _("📚 Categories") + "**\n" + "\n".join(lines)
            )
        )

        container.add_item(discord.ui.Separator())
        footer = _(
            "{commands} across {categories} • Use the menu or arrows to explore"
        ).format(
            commands=ngettext("{n} command", "{n} commands", total).format(
                n=total
            ),
            categories=ngettext(
                "{n} category", "{n} categories", len(categories)
            ).format(n=len(categories)),
        )
        container.add_item(discord.ui.TextDisplay("-# " + footer))

    def _build_category(self, container, index):
        category = self.categories[index]
        name = category["name"]
        heading = f"### {category['emoji']} {_(name)}"
        footer = "-# " + _(
            "Category {current}/{total} • "
            "{prefix}help <command> for details"
        ).format(
            current=index + 1, total=len(self.categories), prefix=self.prefix
        )
        notice = _(
            "...more commands available. Use "
            "`{prefix}help <command>` to see them."
        ).format(prefix=self.prefix)

        # The heading, body and footer share one CV2 text budget, so fit the body
        # against what remains once the heading, footer, control reserve and the
        # truncation notice are subtracted - the old stop-cleanly-before-the-limit
        # behaviour, ported from the 4096 embed-description budget.
        budget = (
            CV2_TEXT_BUDGET
            - len(heading)
            - len(footer)
            - CV2_CONTROL_RESERVE
            - (len(notice) + 1)
        )
        rendered = _category_lines(category["groups"], self.prefix)
        body, _truncated = _fit_lines(
            rendered, budget, notice, _("No commands available.")
        )

        container.add_item(discord.ui.TextDisplay(heading))
        container.add_item(discord.ui.TextDisplay(body))
        container.add_item(discord.ui.TextDisplay(footer))

    # -- navigation -------------------------------------------------------

    async def _is_buried(self, interaction):
        """True when enough messages piled up after the menu to re-post it."""
        channel = interaction.channel
        if channel is None or self.message is None or self.ephemeral:
            return False
        try:
            count = 0
            async for _msg in channel.history(
                limit=REPOST_AFTER_MESSAGES, after=self.message
            ):
                count += 1
            return count >= REPOST_AFTER_MESSAGES
        except discord.HTTPException:
            return False

    async def _repost(self, interaction):
        """Re-post the menu at the bottom of the channel, dropping the old one.

        Mirrors the old embed path exactly: send a fresh message carrying the SAME
        view (already rebuilt for the target page), rebind ``self.message`` to it,
        then delete the previous message. The view object lives on - it is not
        stopped - now bound to the new message. A CV2 message carries its content
        inside the view, so this sends ``view=`` only (no embed).
        """
        await interaction.response.defer()
        old = self.message
        self.message = await interaction.channel.send(view=self)
        if old is not None:
            try:
                await old.delete()
            except discord.HTTPException:
                pass

    async def _render(self, interaction):
        await self.rebuild()
        # If later messages have buried the menu, re-post it at the bottom rather
        # than editing in place (which would strand the user scrolled up).
        if await self._is_buried(interaction):
            await self._repost(interaction)
        else:
            await interaction.response.edit_message(view=self)

    async def show_category(self, interaction, value):
        try:
            index = int(value)
        except (TypeError, ValueError):
            index = None
        if index is not None and 0 <= index < len(self.categories):
            self.index = index
        else:
            self.index = None
        await self._render(interaction)

    async def report_error(self, interaction):
        """Best-effort, ephemeral error notice that never raises."""
        await interactions.notify_failure(
            interaction, _("Something went wrong opening the help menu.")
        )

    async def previous(self, interaction):
        try:
            self.index = 0 if self.index is None else max(0, self.index - 1)
            await self._render(interaction)
        except Exception:
            log.exception("Failed to page to the previous help category")
            await self.report_error(interaction)

    async def home(self, interaction):
        try:
            self.index = None
            await self._render(interaction)
        except Exception:
            log.exception("Failed to return to help home")
            await self.report_error(interaction)

    async def forward(self, interaction):
        try:
            last = len(self.categories) - 1
            self.index = 0 if self.index is None else min(last, self.index + 1)
            await self._render(interaction)
        except Exception:
            log.exception("Failed to page to the next help category")
            await self.report_error(interaction)


class YasuhoHelp(commands.HelpCommand):
    """Custom help command for Yasuho (replaces the default help_command)."""

    def __init__(self):
        super().__init__(
            command_attrs={"help": N_("Browse every command by category.")}
        )

    async def command_callback(self, ctx, /, *, command=None):
        """Lead somewhere whatever was typed after ``?help``.

        In order: a command, a category, then the closest names. discord.py's own
        lookup tries cog names first and answers nothing at all for them.
        """
        typed = " ".join((command or "").lower().split())
        prefix = self.context.clean_prefix.lower().strip()
        bare = typed.removeprefix(prefix).removeprefix("/").strip()
        if not bare:
            return await self.send_bot_help(None)
        # A prefix can be a letter, and "music" starts with "m": as typed first.
        readings = (typed, bare) if prefix[-1:].isalnum() else (bare,)
        categories = build_categories(ctx.bot)
        owner = await ctx.bot.is_owner(ctx.author)

        def find(text):
            found, left = find_command(ctx.bot, text)
            if found and not owner and _is_hidden(found):
                return None, text.split()
            return found, left

        for text in readings:
            found, left = find(text)
            # "Levels & XP" is a category, though "levels" is also a command.
            position = find_category(categories, text, whole=True) if left else None
            # "?help ban @bob" asks about ban.
            if (
                found
                and position is None
                and not (left and isinstance(found, commands.Group))
            ):
                return await self.send_command_help(found)
            if position is None:
                position = find_category(categories, text)
            if position is not None:
                return await self.send_bot_help(None, position)
        found, left = find(readings[0])
        first, rest = suggestions.split_word(" ".join(left))
        candidates = found.commands if found else ctx.bot.commands
        close = [each for _far, each, _rest in suggestions.match(candidates, first, rest)]
        if found and not close:
            return await self.send_command_help(found)
        await self.send_unknown(readings[0], close[: suggestions.MAX_SUGGESTIONS])

    async def _send(self, view):
        """Send a help card; privately when it answers a slash command.

        The library's ``get_destination()`` is the bare channel: on a slash
        command that leaves the interaction unanswered ("The application did
        not respond"). A card can quote what was typed, so it never pings.
        """
        kwargs = {"view": view, "allowed_mentions": discord.AllowedMentions.none()}
        if self.context.interaction is not None:
            return await self.context.send(ephemeral=True, **kwargs)
        return await self.get_destination().send(**kwargs)

    async def send_bot_help(self, mapping, position=None):
        """The menu, on its home page or on the category at ``position``."""
        prefix = self.context.clean_prefix
        categories = build_categories(self.context.bot)

        if not categories:
            view = _HelpCard(
                [
                    "### " + _("Help"),
                    _(
                        "Use `{prefix}help <command>` for more info on a command."
                    ).format(prefix=prefix),
                ]
            )
            await self._send(view=view)
            return

        view = HelpView(self, categories)
        view.index = position
        view.ephemeral = self.context.interaction is not None
        await view.rebuild()
        view.message = await self._send(view=view)

    async def send_command_help(self, command):
        await self._send(
            view=_HelpCard(help_card.blocks(command, self.context.clean_prefix))
        )

    async def send_group_help(self, group):
        await self.send_command_help(group)

    async def send_unknown(self, text, close):
        """Say the text names nothing, with the closest commands if there are any."""
        prefix = self.context.clean_prefix
        lines = [
            _("I don't know `{command}`.").format(
                command=text.replace("`", "'")[:60]
            )
        ]
        if close:
            lines.append("**" + _("Did you mean:") + "**")
            lines += [help_card.line(command, prefix) for command in close]
        lines.append(
            "-# " + _("`{prefix}help` shows every command.").format(prefix=prefix)
        )
        await self._send(view=_HelpCard(["### " + _("Help"), "\n".join(lines)]))


async def open_help_home(interaction):
    """Open the help home as an EPHEMERAL message answering ``interaction``.

    For the slash ``/help`` and the onboarding card's button, which cannot go
    through the prefix ``help`` command. The view only reads
    ``help_command.context`` for the clicker, the bot, the guild and the prefix,
    so a small stand-in carries those. Safe on a fresh or an already deferred
    interaction.
    """

    bot = interaction.client
    guild = interaction.guild
    categories = build_categories(bot)
    if not interaction.response.is_done():
        await interactions.defer(
            interaction, ephemeral=True, thinking=True, surface="help home"
        )
    prefix = (bot.prefixes.get(guild.id) if guild else None) or bot.default_prefix
    if not categories:
        return await interactions.reply(
            interaction,
            _("Use `{prefix}help <command>` for more info on a command.").format(
                prefix=prefix
            ),
        )
    context = types.SimpleNamespace(
        author=interaction.user, bot=bot, clean_prefix=prefix, guild=guild
    )
    view = HelpView(types.SimpleNamespace(context=context), categories)
    view.ephemeral = True
    await view.rebuild()
    view.message = await interaction.followup.send(view=view, ephemeral=True, wait=True)


class Help(commands.Cog):
    """Installs the custom help command and restores the original on unload."""

    def __init__(self, bot):
        self.bot = bot
        self._original = bot.help_command
        bot.help_command = YasuhoHelp()
        bot.help_command.cog = self

    async def cog_unload(self):
        self.bot.help_command = self._original

    @app_commands.command(name="help")
    async def slash_help(self, interaction):
        """Browse every command by category."""
        # A plain app command skips Yasuho.get_context, which is what installs
        # the invoker's locale for prefix and hybrid commands.
        await i18n.apply_interaction_locale(interaction)
        await open_help_home(interaction)


async def setup(bot):
    await bot.add_cog(Help(bot))
