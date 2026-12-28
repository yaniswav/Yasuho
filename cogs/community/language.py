"""Per-user and per-guild language selection for Yasuho's replies.

This is the user-facing half of the i18n system (see tools/i18n.py). The locale
is stored as a "locale" key in the JSONB user/guild settings and read back by
i18n.resolve_locale on every command.
"""

import logging

import discord
from discord.ext import commands

from tools import i18n, interactions, settings, timezones
from tools.formats import fold
from tools.i18n import _
from tools.views import AuthorView

log = logging.getLogger(__name__)

# Friendly names for the locale codes we may ship. Only codes with a compiled
# catalog (plus English) are actually offered.
LANGUAGE_NAMES = {
    "en": "English",
    "es": "Español",
    "pt": "Português",
    "pt_BR": "Português (BR)",
    "fr": "Français",
    "de": "Deutsch",
    "ru": "Русский",
    "ja": "日本語",
    "ko": "한국어",
    "zh_CN": "简体中文",
    "zh_TW": "繁體中文",
    "tr": "Türkçe",
    "bg": "Български",
    "cs": "Čeština",
    "da": "Dansk",
    "el": "Ελληνικά",
    "fi": "Suomi",
    "hi": "हिन्दी",
    "hr": "Hrvatski",
    "hu": "Magyar",
    "id": "Bahasa Indonesia",
    "it": "Italiano",
    "lt": "Lietuvių",
    "nl": "Nederlands",
    "no": "Norsk",
    "pl": "Polski",
    "ro": "Română",
    "sv": "Svenska",
    "th": "ไทย",
    "uk": "Українська",
    "vi": "Tiếng Việt",
    "iw": "עברית",
}


def language_name(code):
    """``Français`` for "fr" or "fr-CA"; the code itself when it has no name here."""
    code = code.replace("-", "_")
    return LANGUAGE_NAMES.get(code) or LANGUAGE_NAMES.get(code.split("_")[0], code)


# Typed instead of a zone to go back to the one guessed from the language.
AUTO = "auto"


def _offered():
    """The (code, name) pairs we can actually serve, default first."""
    codes = sorted(i18n.LOCALES, key=lambda c: (c != i18n.DEFAULT_LOCALE, c))
    return [(code, LANGUAGE_NAMES.get(code, code)) for code in codes]


def _named(text):
    """The catalog a code ("fr") or a name ("français") stands for, or None."""
    wanted = fold(text.strip().strip("\"'"))
    for code, name in _offered():
        if wanted == fold(name):
            return code
    return i18n.normalize(wanted)


class LanguageSelect(discord.ui.Select):
    def __init__(self, current):
        options = [
            discord.SelectOption(label=name, value=code, default=(code == current))
            for code, name in _offered()
        ]
        options.append(
            discord.SelectOption(
                label=_("Automatic"),
                value=AUTO,
                description=_("The server's language, or your Discord one."),
                default=current is None,
            )
        )
        super().__init__(placeholder=_("Choose your language..."), options=options)

    async def callback(self, interaction):
        try:
            code = self.values[0]
            await settings.set_user(
                interaction.client.db_pool,
                interaction.user.id,
                "locale",
                None if code == AUTO else code,
            )
            # Switch this very task so the confirmation is already localized.
            await i18n.apply_interaction_locale(interaction)
            code = i18n.current_locale.get()
            await interaction.response.edit_message(
                content=_("Your language is now **{lang}**.").format(
                    lang=LANGUAGE_NAMES.get(code, code)
                ),
                view=None,
            )
            # Or the timeout edit would bring the menu back, greyed out.
            self.view.stop()
        except Exception:
            log.exception("Language select failed")
            await interactions.notify_failure(
                interaction, _("Sorry, I couldn't change your language.")
            )


class LanguageView(AuthorView):
    def __init__(self, author_id, current):
        super().__init__(author_id, timeout=120, deny_message="This menu isn't for you.")
        self.add_item(LanguageSelect(current))


class Language(commands.Cog):
    """Choose the language Yasuho replies to you in."""

    def __init__(self, bot):
        self.bot = bot

    # Discord cannot run a bare group: on slash the picker is `/language panel`.
    @commands.hybrid_group(name="language", aliases=["lang", "locale"], fallback="panel")
    async def language(self, ctx):
        """Pick the language I answer you in."""
        if ctx.invoked_subcommand is not None:
            return
        current = await settings.get_user(
            self.bot.db_pool, ctx.author.id, "locale", None
        )
        view = LanguageView(ctx.author.id, current)
        # A personal choice: private on slash (a text reply ignores the flag).
        view.message = await ctx.send(
            _("Pick your language:"), view=view, ephemeral=True
        )

    @language.command(name="timezone", aliases=["tz"])
    @discord.app_commands.describe(
        zone="A city or zone, e.g. Europe/Paris; auto to follow your language."
    )
    async def language_timezone(self, ctx, *, zone=None):
        """Set the time zone your reminder times are read in."""
        pool = self.bot.db_pool
        if zone is not None:
            if zone.strip().casefold() == AUTO:
                name = None
            else:
                name = timezones.find(zone)
                if name is None:
                    return await ctx.send(
                        _(
                            "I don't know the time zone `{tz}`. Use a name like "
                            "`Europe/Paris` or `UTC`."
                        ).format(tz=zone[:64].replace("`", "'")),
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            await settings.set_user(pool, ctx.author.id, timezones.TIMEZONE_KEY, name)
        chosen = await timezones.chosen(pool, ctx.author.id)
        tzinfo = await timezones.resolve(
            pool, ctx.author.id, ctx.interaction.locale if ctx.interaction else None
        )
        now = discord.utils.utcnow().astimezone(tzinfo)
        # A text reply is read by the whole channel: no zone name there.
        shown = tzinfo.key if ctx.interaction else timezones.offset(now)
        text = (
            _("Your time zone: **{zone}**. It is {time} there.")
            if chosen
            else _(
                "Your time zone follows your language: **{zone}**. It is {time} "
                "there. If that is wrong, pick yours with `/language timezone`."
            )
        )
        await ctx.send(
            text.format(zone=shown, time=f"{now:%H:%M}"),
            ephemeral=True,
        )

    @language_timezone.autocomplete("zone")
    async def timezone_autocomplete(self, interaction, current):
        names = timezones.suggest(current)
        if AUTO.startswith(current.strip().casefold()):
            names = [AUTO, *names[:24]]
        return [discord.app_commands.Choice(name=name, value=name) for name in names]

    @language.command(name="server", aliases=["guild", "default"])
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    @discord.app_commands.describe(
        code="The language I speak to members who have not picked one."
    )
    @discord.app_commands.choices(
        code=[
            discord.app_commands.Choice(name=name, value=code)
            for code, name in _offered()
        ]
    )
    async def language_server(self, ctx, *, code: str):
        """Set the server's default language."""
        resolved = _named(code)
        if resolved is None:
            available = ", ".join(f"`{c}` ({name})" for c, name in _offered())
            return await ctx.send(
                _("Unknown language. Available: {options}").format(options=available)
            )
        await settings.set_guild(self.bot.db_pool, ctx.guild.id, "locale", resolved)
        await ctx.send(
            _("Server default language set to **{lang}**.").format(
                lang=LANGUAGE_NAMES.get(resolved, resolved)
            )
        )


async def setup(bot):
    await bot.add_cog(Language(bot))
