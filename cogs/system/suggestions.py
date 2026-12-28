""""Did you mean" suggestions for an unknown prefix command.

When a prefix command name matches nothing, the error handler asks this module
for the commands the member most likely meant: names AND aliases, and, when the
mistyped word points at a group, that group's subcommands matched against the
next word (``?muisc sek 30`` offers ``music seek``). At most
:data:`MAX_SUGGESTIONS` are offered, only commands that are not hidden and that
the member can actually run, each with a **Run** button (except the few that
act on somebody at once, see :data:`NO_RUN_BUTTON`) that re-invokes the
suggested command with the rest of the original line through the full
``bot.invoke`` - so every check, converter and cooldown applies exactly as if
the member had typed it right. The re-invoked run is billed like any other
invocation: the failed attempt matched no command and so charged nothing, which
means there is no cooldown to refund here (unlike :mod:`.arg_completion`).

A correctly typed group followed by a mistyped subcommand (``?music sekk
1:30``) never raises CommandNotFound: discord.py runs the group body with the
word as leftover text. ``Yasuho.invoke`` asks :func:`mistyped_subcommand`
first and, when :func:`unknown_subcommand` finds a close subcommand, raises the
same suggestion reply instead of the group's help or panel.
"""

from __future__ import annotations

import logging
import typing

import discord
from discord.ext import commands

from .arg_completion import UsageCounter
from tools.formats import fold
from tools.i18n import _
from tools.views import AuthorView

log = logging.getLogger(__name__)

MAX_SUGGESTIONS = 3
# Commands that punish or delete at once, without asking first. They are named
# in the reply but get no Run button: "?nick @bob Bobby", meant for another bot,
# must not be one click away from kicking bob.
NO_RUN_BUTTON = frozenset(
    {
        "anilist logout", "clean", "clearqueue", "delwarn", "disconnect", "kick",
        "music clearqueue", "music disconnect", "mute", "purge", "stop", "tempban",
        "twitch removerole", "voicekick", "warn",
    }
)  # fmt: skip
# Words of other languages, and of other bots, that are no typo of a command. A
# server's own custom command of that name still wins: it is tried first.
_WORDS = {
    "help": "aide ayuda ajuda hilfe aiuto commandes comandos commands cmds βοήθεια ヘルプ 助けて",
    "play": "jouer joue lecture musique reproducir tocar musica παίξε 再生",
    "skip": "passer passe suivant suivante saltar siguiente fs スキップ",
    "previous": "précédent anterior",
    "queue": "file cola lista ουρά キュー",
    "pause": "pausa 一時停止",
    "resume": "reprendre reprise continuar unpause",
    "stop": "arrêter arrêt parar detener",
    "disconnect": "quitter salir",
    "volume": "volumen 音量",
    "lyrics": "paroles letra letras 歌詞",
    "shuffle": "mélanger mezclar aleatorio",
    "loop": "boucle bucle repeat",
    "music alwayson": "247 24/7",
    "remind": "rappel rappelle recordar recordatorio",
    "rank": "niveau niveaux nivel xp ランク",
    "leaderboard": "classement clasificación lb",
    "profile": "profil perfil",
    "poll": "sondage encuesta",
    "translate": "traduire traduction traducir",
    "weather": "météo clima tiempo",
    "language": "langue idioma γλώσσα 言語",
    "birthday": "anniversaire cumpleaños bday",
    "ticket": "support soporte",
    "suggest": "suggérer proposer sugerir",
    "ban": "bannir banear",
    "unban": "débannir desbanear",
    "kick": "expulser expulsar",
    "mute": "silencier silenciar timeout",
    "warn": "avertir advertir",
    "purge": "supprimer nettoyer borrar limpiar",
    "serverinfo": "serveur servidor server",
    "userinfo": "membre",
}
_TARGETS = {fold(word): name for name, words in _WORDS.items() for word in words.split()}

# What the word after these groups is for: "?profile @bob", "?prefix !".
_DEFAULT_SUBCOMMANDS = {"prefix": "set", "profile": "view"}

# A button label holds at most 80 characters.
_LABEL_LIMIT = 80

# shown: a suggestion reply was sent; run: a Run button re-invoked a command.
counters = UsageCounter("shown", "run")

# Message ids already re-invoked from a Run button, so a rebuilt line that
# somehow still names no command (unloaded between the suggestion and the
# click) cannot offer another button and loop.
_inflight: typing.Set[int] = set()


def _remember(message_id: int) -> None:
    """Track a message id, clearing the set if it grows unreasonably large."""
    if len(_inflight) > 500:
        _inflight.clear()
    _inflight.add(message_id)


def max_distance(word: str) -> int:
    """How many edits a typed word may be from a name and still be a typo of it.

    The old flat ``distance < 4`` was meaningless on short words: any three
    letter name is at most 3 edits from any other three letter word, so "?hug"
    suggested half the command list. It was also no looser on a long word,
    where a couple of slips are normal. Roughly one slip per four characters
    reads as a typo of the same word: 1 up to 4 characters, 2 up to 8, 3
    beyond. A one-character name still gets 1, so "?4" can still mean "?42"
    (see _distance for why other one-letter names are left out).
    """
    length = len(word)
    if length <= 4:
        return 1
    if length <= 8:
        return 2
    return 3


def split_word(text: str) -> typing.Tuple[str, str]:
    """First whitespace-delimited word of ``text`` and the VERBATIM rest.

    Splits the way discord.py's ``StringView.get_word`` reads a command name.
    The rest keeps its leading whitespace, quotes and newlines untouched, so it
    can be glued back after another command name without altering a single
    argument.
    """
    stripped = text.lstrip()
    for index, char in enumerate(stripped):
        if char.isspace():
            return stripped[:index], stripped[index:]
    return stripped, ""


def edit_distance(a: str, b: str) -> int:
    """Optimal string alignment distance: Levenshtein plus adjacent swaps.

    The commonest typo, two swapped letters ("plya" for "play"), costs ONE
    edit here instead of Levenshtein's two, so it fits the tight budget
    :func:`max_distance` gives a short word.
    """
    previous2 = None
    previous = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        current = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            current[j] = min(
                previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost
            )
            if (
                i > 1
                and j > 1
                and a[i - 1] == b[j - 2]
                and a[i - 2] == b[j - 1]
            ):
                current[j] = min(current[j], previous2[j - 2] + 1)
        previous2, previous = previous, current
    return previous[len(b)]


def _closest(word: str, command):
    """How far ``word`` is from the command: ``(distance, via alias, other letter)``.

    The distance is the edit distance to the closest name. The two flags only break
    ties: the real name goes before an alias, and a name starting with the same letter
    before the others, since a slip rarely hits the first one.

    A name whose length differs from the word by more than the word's budget
    cannot match (the distance is at least the length difference), so it is
    skipped before the quadratic comparison: a member typing a 2000-character
    "command" must not cost millions of steps on the event loop. Such a name
    reports a distance just past the budget.
    """
    word = word.lower()
    limit = max_distance(word)
    names = [command.name.lower(), *(alias.lower() for alias in command.aliases)]
    ranks = [(limit + 1, False, False)]
    for position, name in enumerate(names):
        # One edit turns any letter into any other one-letter alias ("b" for
        # ban, "k" for kick...): that is noise, not a typo. Longer names stay,
        # and so does the same letter in the other case ("?P" means "?p").
        if len(word) == len(name) == 1 and name != word:
            continue
        if abs(len(word) - len(name)) <= limit:
            ranks.append((edit_distance(word, name), position > 0, name[:1] != word[:1]))
    return min(ranks)


def match(candidates, first: str, rest: str):
    """Rank the commands ``first`` (then the next word of ``rest``) may mean.

    Returns ``(distance, command, remainder)`` tuples, closest first, one per
    ``qualified_name``. ``remainder`` is the verbatim text that follows the
    words the match consumed. A top-level command matches on the first word;
    when it is a group, the next word is tried against its subcommands too, and
    a matching subcommand replaces the bare group (running the group with the
    subcommand typed as its argument would be the same thing, offered twice).
    Hidden commands never match.
    """
    found = {}

    def consider(rank, command, remainder):
        known = found.get(command.qualified_name)
        if known is None or rank < known[0]:
            found[command.qualified_name] = (rank, command, remainder)

    second, after_second = split_word(rest)
    for command in candidates:
        if command.hidden:
            continue
        rank = _closest(first, command)
        if rank[0] > max_distance(first):
            continue
        matched_child = False
        if second and isinstance(command, commands.GroupMixin):
            for child in command.commands:
                if child.hidden:
                    continue
                child_rank = _closest(second, child)
                if child_rank[0] <= max_distance(second):
                    total = (rank[0] + child_rank[0], *child_rank[1:])
                    consider(total, child, after_second)
                    matched_child = True
        if not matched_child:
            consider(rank, command, rest)

    ranked = sorted(found.values(), key=lambda item: (item[0], item[1].qualified_name))
    return [(rank[0], command, remainder) for rank, command, remainder in ranked]


def meant_by(bot, word):
    """The command a word of another language stands for, or None."""
    name = _TARGETS.get(fold(word))
    return bot.get_command(name) if name else None


def _subcommands_named(bot, word):
    """The subcommands called exactly ``word``: "timezone" for "language timezone".

    Nothing when there are more than can be offered: "add" or "list" name a dozen of
    them and say nothing of which one is meant.
    """
    word = word.lower()
    named = {
        command.qualified_name: command
        for command in bot.walk_commands()
        if command.parent is not None
        and word in (command.name, *command.aliases)
        and not any(each.hidden for each in (command, *command.parents))
    }
    return list(named.values()) if len(named) <= MAX_SUGGESTIONS else []


async def _runnable(ctx, command) -> bool:
    """Whether the invoker passes every check of ``command`` and its parents.

    ``Command.can_run`` points ``ctx.command`` at the command it checks for the
    duration of the call, but does not run a parent group's checks, so those are
    checked too. A check that refuses by raising is just a "no"; whatever it
    raised is never surfaced to the member nor logged with its message.
    """
    try:
        for each in (*reversed(command.parents), command):
            if not await each.can_run(ctx):
                return False
    except commands.CommandError:
        return False
    except Exception as exc:
        log.debug(
            "suggestions: check for %s raised %s",
            command.qualified_name,
            type(exc).__name__,
        )
        return False
    return True


async def _pick_runnable(ctx, matches):
    """Up to :data:`MAX_SUGGESTIONS` ``(command, remainder)`` the invoker can run.

    Checks run lazily, closest match first, so a typo costs at most a handful
    of ``can_run`` calls rather than one per command in the bot.
    """
    picked = []
    for _dist, command, remainder in matches:
        if await _runnable(ctx, command):
            picked.append((command, remainder))
            if len(picked) == MAX_SUGGESTIONS:
                break
    return picked


async def pick(ctx):
    """The commands an unknown prefix command most likely meant."""
    view, word = ctx.view, ctx.invoked_with
    rest = view.buffer[view.index :]
    meant = meant_by(ctx.bot, word)
    return (
        (meant and await _pick_runnable(ctx, [(0, meant, rest)]))
        or await _pick_runnable(ctx, match(ctx.bot.commands, word, rest))
        or await _pick_runnable(
            ctx, [(0, command, rest) for command in _subcommands_named(ctx.bot, word)]
        )
    )


class UnknownSubcommand(commands.CommandError):
    """A prefix call named a real group, then no subcommand of it.

    Dispatched by ``Yasuho.invoke`` straight to the global error handler,
    which answers with the same suggestion reply as CommandNotFound.
    ``picked`` is what :func:`unknown_subcommand` found, never empty.
    """

    def __init__(self, group, word, picked):
        super().__init__(
            f'Subcommand "{word}" of "{group.qualified_name}" is not found'
        )
        self.group = group
        self.word = word
        self.picked = picked


def takes_subcommand_typos(group) -> bool:
    """Whether a word no subcommand of ``group`` matches may be a typo.

    Only when the group body runs INSTEAD of a subcommand
    (``invoke_without_command``; otherwise it already ran before the lookup)
    and takes no argument of its own: the word after ``?poll`` is the
    question, not a misspelt subcommand. Hidden groups are left alone.
    """
    return (
        group.invoke_without_command
        and not group.clean_params
        and not group.hidden
    )


def mistyped_subcommand(ctx):
    """``(group, word, rest)`` when a prefix call mistypes a subcommand.

    Walks the words after the invoked group the way ``Group.invoke`` will,
    descending through exact subgroup names, and stops at the first word that
    names no subcommand of the deepest group reached. ``rest`` is the verbatim
    text after that word. None when there is no such word, it names a
    subcommand exactly, or that group does not take typos
    (:func:`takes_subcommand_typos`). A peek: the view is left exactly where
    it was, so the normal invocation parses the same line.
    """
    group = ctx.command
    if ctx.interaction is not None or not isinstance(group, commands.Group):
        return None
    view = ctx.view
    index, previous = view.index, view.previous
    try:
        while True:
            if not group.invoke_without_command:
                return None
            view.skip_ws()
            word = view.get_word()
            if not word:
                return None
            child = group.all_commands.get(word)
            if child is None:
                break
            if not isinstance(child, commands.Group):
                return None
            group = child
        if not takes_subcommand_typos(group):
            return None
        return group, word, view.buffer[view.index :]
    finally:
        view.index, view.previous = index, previous


async def unknown_subcommand(ctx, group, word, rest):
    """An :class:`UnknownSubcommand` when it is clear what ``word`` was for.

    In order: a subcommand it is close to, a command of its own ("?music play x"), or
    the argument of the group's usual subcommand ("?profile @bob"). None when the
    invoker can run none of them: the group body then runs as it always did.
    """
    picked = await _pick_runnable(ctx, match(group.commands, word, rest))
    if not picked and len(word) > 1:
        other = ctx.bot.get_command(word.lower()) or meant_by(ctx.bot, word)
        if other is not None and other.qualified_name == "help":
            # "?ticket help": the group body is its help.
            return None
        if other is not None and other is not group and not other.hidden:
            picked = await _pick_runnable(ctx, [(0, other, rest)])
    if not picked and group.qualified_name in _DEFAULT_SUBCOMMANDS:
        usual = group.get_command(_DEFAULT_SUBCOMMANDS[group.qualified_name])
        picked = await _pick_runnable(ctx, [(0, usual, f" {word}{rest}")])
    return UnknownSubcommand(group, word, picked) if picked else None


def with_button(ctx, picked):
    """The suggestions that may be run in one click.

    Not a subcommand found by its own name alone: "?delete-role @Members", meant for
    another bot, must not be one click away from deleting the Twitch role.
    """
    word = ctx.invoked_with.lower()
    return [
        (command, remainder)
        for command, remainder in picked
        if command.qualified_name not in NO_RUN_BUTTON
        and not (command.parent and word in (command.name, *command.aliases))
    ]


class SuggestionView(AuthorView):
    """One Run button per suggestion. Author-only, usable once."""

    def __init__(self, ctx, picked, timeout=60.0):
        super().__init__(
            ctx.author.id, timeout=timeout, deny_message="This prompt isn't for you."
        )
        self.ctx = ctx
        self.used = False
        for command, remainder in picked:
            self.add_item(
                _RunButton(
                    self,
                    command.qualified_name,
                    f"{ctx.prefix}{command.qualified_name}{remainder}",
                )
            )

    async def run(self, interaction, qualified_name, content):
        # Single-run guard: two clicks can be dispatched concurrently. Nothing
        # is awaited before the set, so the loser stops here.
        if self.used:
            try:
                await interaction.response.defer()
            except discord.HTTPException:
                pass
            return
        self.used = True
        self.stop()
        counters.bump("run")
        for child in self.children:
            child.disabled = True
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            log.debug("suggestions: disabling the buttons failed", exc_info=True)
            # Still acknowledge the click, or the member sees "This
            # interaction failed" while the command runs anyway.
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
            except discord.HTTPException:
                pass
        await self._reinvoke(qualified_name, content)

    async def _reinvoke(self, qualified_name, content):
        _remember(self.ctx.message.id)
        message = self.ctx.message
        original = message.content
        try:
            message.content = content
            new_ctx = await self.ctx.bot.get_context(message)
            await self.ctx.bot.invoke(new_ctx)
        except Exception:
            # The command name only: ``content`` carries whatever the member
            # typed after it, and the bot does not store message content.
            log.exception("suggestions: re-invoke failed for %s", qualified_name)
        finally:
            # Leave the shared cached Message object exactly as we found it.
            message.content = original


class _RunButton(discord.ui.Button):
    def __init__(self, parent, qualified_name, content):
        label = _("Run {command}").format(command=qualified_name)
        if len(label) > _LABEL_LIMIT:
            label = label[: _LABEL_LIMIT - 3] + "..."
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self._owner = parent
        self.qualified_name = qualified_name
        self.content = content

    async def callback(self, interaction):
        await self._owner.run(interaction, self.qualified_name, self.content)
