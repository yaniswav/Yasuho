import logging
import random
import time

import discord
from discord.ext import commands

from tools import interactions
from tools.config_loader import config_loader
from tools.formats import random_colour
from tools.i18n import N_, _
from tools.views import AuthorView, LocaleModal, LocaleView

log = logging.getLogger(__name__)

# All winning index combinations on a flat 3x3 board (index = row * 3 + col).
WIN_LINES = (
    (0, 1, 2),
    (3, 4, 5),
    (6, 7, 8),
    (0, 3, 6),
    (1, 4, 7),
    (2, 5, 8),
    (0, 4, 8),
    (2, 4, 6),
)


class TicTacToeButton(discord.ui.Button):
    """A single cell of the Tic-Tac-Toe grid."""

    def __init__(self, x: int, y: int):
        # Empty cells use a zero-width label so the button keeps a square shape.
        super().__init__(style=discord.ButtonStyle.secondary, label="​", row=y)
        self.x = x
        self.y = y
        self.index = y * 3 + x

    async def callback(self, interaction: discord.Interaction):
        view: "TicTacToeView" = self.view

        try:
            # Safety: ignore clicks on already-filled cells or finished games.
            if view.board[self.index] is not None or view.is_finished():
                return await interaction.response.defer()

            # 1) Human plays X on the clicked cell.
            view.mark(self.index, view.X, self)
            result = view.check_state()

            # 2) If the game is still going, the bot (O) answers.
            if result is None:
                move = view.best_move()
                if move is not None:
                    view.mark(move, view.BOT_MARK, view.button_at(move))
                result = view.check_state()

            # 3) Resolve the outcome and update the board in a single edit.
            content = _(view.PROMPT)
            if result is not None:
                view.disable_all()
                view.stop()
                if result == view.X:
                    content = _("Tic-Tac-Toe: you win! ❌")
                elif result == view.BOT_MARK:
                    content = _("Tic-Tac-Toe: I win! ⭕ Better luck next time.")
                else:
                    content = _("Tic-Tac-Toe: it's a draw!")

            await interaction.response.edit_message(content=content, view=view)
        except Exception:
            log.exception("tic-tac-toe move failed")
            await interactions.notify_failure(
                interaction, _("Something went wrong with that move.")
            )


class TicTacToeView(AuthorView):
    """A 3x3 Tic-Tac-Toe board: the command author (X) versus a simple bot AI (O)."""

    X = "X"
    BOT_MARK = "O"
    DRAW = "draw"
    PROMPT = N_("Tic-Tac-Toe: you are X")

    def __init__(self, player: discord.abc.User):
        super().__init__(
            player.id,
            timeout=180,
            deny_message="This isn't your game, start your own with the command!",
        )
        self.player = player
        self.board = [None] * 9
        for y in range(3):
            for x in range(3):
                self.add_item(TicTacToeButton(x, y))

    def button_at(self, index: int) -> TicTacToeButton:
        for child in self.children:
            if isinstance(child, TicTacToeButton) and child.index == index:
                return child
        return None

    def mark(self, index: int, player: str, button: TicTacToeButton):
        """Place a mark on the board and update the matching button's look."""
        self.board[index] = player
        if button is not None:
            button.disabled = True
            if player == self.X:
                button.style = discord.ButtonStyle.success
                button.label = "X"
                button.emoji = "❌"
            else:
                button.style = discord.ButtonStyle.danger
                button.label = "O"
                button.emoji = "⭕"

    @staticmethod
    def _winner(board) -> str | None:
        for a, b, c in WIN_LINES:
            if board[a] is not None and board[a] == board[b] == board[c]:
                return board[a]
        return None

    def check_state(self) -> str | None:
        """Return 'X'/'O' for a winner, 'draw' if full, otherwise None."""
        winner = self._winner(self.board)
        if winner is not None:
            return winner
        if all(cell is not None for cell in self.board):
            return self.DRAW
        return None

    def best_move(self) -> int | None:
        """Bot AI: take a winning move, else block the human, else play random."""
        empty = [i for i, cell in enumerate(self.board) if cell is None]
        if not empty:
            return None

        # Win if a winning move exists.
        for i in empty:
            self.board[i] = self.BOT_MARK
            if self._winner(self.board) == self.BOT_MARK:
                self.board[i] = None
                return i
            self.board[i] = None

        # Otherwise block the human's winning move.
        for i in empty:
            self.board[i] = self.X
            if self._winner(self.board) == self.X:
                self.board[i] = None
                return i
            self.board[i] = None

        # Fallback: a random empty cell.
        return random.choice(empty)

    def disable_all(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    async def on_timeout(self):
        self.disable_all()
        if self.message is not None:
            try:
                await self.message.edit(
                    content=_("Tic-Tac-Toe: time's up, game over!"), view=self
                )
            except discord.HTTPException:
                log.exception("failed to edit timed-out tic-tac-toe message")
            except Exception:
                log.exception("unexpected error editing timed-out tic-tac-toe message")


class _RaceAnswer(LocaleModal):
    """The answer box: a modal submission is delivered with its text, unlike
    a plain chat message (the Message Content intent is for moderation only)."""

    def __init__(self, race):
        super().__init__(title=_("Sentence Race"))
        self.race = race
        self.answer = discord.ui.TextInput(
            label=_("Type the sentence"),
            style=discord.TextStyle.paragraph,
            max_length=min(4000, len(race.sentence) + 50),
        )
        self.add_item(self.answer)

    async def on_submit(self, interaction):
        await self.race.submit(interaction, self.answer.value)


class SentenceRaceView(LocaleView):
    """One race: anyone may answer, the first exact answer wins."""

    def __init__(self, sentence, *, timeout=60):
        super().__init__(timeout=timeout)
        self.sentence = sentence
        self.start = time.monotonic()
        self.winner = None
        self.message = None
        button = discord.ui.Button(
            label=_("Type it"), style=discord.ButtonStyle.primary, emoji="\u2328\ufe0f"
        )
        button.callback = self._open
        self.add_item(button)

    async def _open(self, interaction):
        if self.winner is not None:
            return await interaction.response.send_message(
                _("Too late, this race is already won."), ephemeral=True
            )
        await interaction.response.send_modal(_RaceAnswer(self))

    async def submit(self, interaction, text):
        if self.winner is not None:
            return await interaction.response.send_message(
                _("Too late, this race is already won."), ephemeral=True
            )
        if self.is_finished():
            # The form can stay open after the 60 seconds are up.
            return await interaction.response.send_message(
                _("Too late, the race is over."), ephemeral=True
            )
        if text.strip() != self.sentence:
            return await interaction.response.send_message(
                _("Not quite - check it and try again."), ephemeral=True
            )
        # No await between the check above and this line: the first exact
        # submission processed wins, the rest see winner set.
        self.winner = interaction.user
        elapsed = time.monotonic() - self.start
        await interaction.response.send_message(
            embed=_race_result(self.sentence, interaction.user, elapsed)
        )
        self.stop()


def _race_result(sentence, winner, elapsed):
    word_count = len(sentence.split())
    wpm = word_count / (elapsed / 60) if elapsed > 0 else 0
    result = discord.Embed(
        title=_("We have a winner!"),
        description=_("{winner} finished the sentence first!").format(
            winner=winner.mention
        ),
        colour=random_colour(),
    )
    result.add_field(
        name=_("Time"),
        value=_("{seconds:.2f} seconds").format(seconds=elapsed),
        inline=True,
    )
    result.add_field(
        name=_("Speed"), value=_("~{wpm:.0f} WPM").format(wpm=wpm), inline=True
    )
    result.set_thumbnail(url=winner.display_avatar.url)
    return result


class Games(commands.Cog):
    """Mini-games to play in chat, such as Tic-Tac-Toe and Sentence Race."""

    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(aliases=["ttt"])
    @commands.guild_only()
    @commands.cooldown(1, 10, commands.BucketType.user)
    async def tictactoe(self, ctx):
        """Play a game of Tic-Tac-Toe against the bot. You are X."""
        view = TicTacToeView(ctx.author)
        view.message = await ctx.send(_(TicTacToeView.PROMPT), view=view)

    @commands.hybrid_command(aliases=["typerace"])
    @commands.guild_only()
    @commands.cooldown(1, 15, commands.BucketType.channel)
    async def sentencerace(self, ctx):
        """Be the first to retype the given sentence as fast as you can."""
        try:
            sentences = config_loader.getlist("SentenceRace", "minigames_sentences")
        except Exception:
            log.exception("failed to load sentence-race sentences")
            return await ctx.send(_("The sentence list is unavailable right now."))

        if not sentences:
            return await ctx.send(_("There are no sentences configured to race with."))

        sentence = random.choice(sentences)

        embed = discord.Embed(
            title=_("Sentence Race!"),
            description=_("Be the first to type out the following sentence:\n\n{sentence}").format(
                sentence=sentence
            ),
            colour=random_colour(),
        )
        embed.set_footer(text=_("You have 60 seconds. Press the button and type it out!"))
        view = SentenceRaceView(sentence)
        view.message = await ctx.send(embed=embed, view=view)

        timed_out = await view.wait()
        try:
            await view.message.edit(view=None)
        except discord.HTTPException:
            pass
        if timed_out and view.winner is None:
            await ctx.send(
                _("Time's up! Nobody managed to finish the sentence in time.")
            )


async def setup(bot):
    await bot.add_cog(Games(bot))
