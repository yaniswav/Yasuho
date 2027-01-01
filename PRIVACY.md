# Yasuho - Privacy Policy

_Last updated: January 1, 2027_

Yasuho ("the bot") is a Discord community bot. This document explains what data
the bot processes, what it stores, for how long, and how you can see or delete
it. We collect the minimum needed for each feature, and several features are
strictly opt-in.

## Who is responsible

The data controller is **Horizon Vista**, the trade name of Yanis, a sole
proprietor (entrepreneur individuel) in France. Contact for any privacy
question or request: **azellaxmc@gmail.com**.

## What we store

**Server configuration** (per server, controlled by server managers): prefixes,
welcome/goodbye/autorole/automod/starboard/leveling/music settings, custom
commands and their responses, role menus, and the configuration templates a server saves
(copies of these settings, including the channel and role IDs and names they
point to). This data belongs to the server, not to a user.

**Welcome and goodbye messages** (per server, off by default): if a server
manager turns them on, the bot posts a message in a channel of that server when
you join or leave, which can show your display name and your avatar. It can also
send you one direct message when you join, which says which server it comes from.
The bot stores the text the manager wrote, not who joined, who left or who
received a message. The posted messages stay in that Discord channel, under that
server's control.

**Moderation records** (per server): warnings and moderation cases created by
that server's moderators (user ID, moderator ID, reason, timestamp, and the end
of a temporary mute or ban). These exist so that server moderation works. When a
moderator warns you with `/warn`, the bot sends you a direct message with the
server's name, the reason if they gave one, your number of warnings there and,
when one follows, the sanction. AutoMod sends none. There is no automatic
expiry: a warning is kept until a moderator removes it (`/delwarn`, or the
remove button on the warn list), and every moderation record is kept until the
server removes the bot, after which that server's data is purged on the schedule
below.

**Twitch alerts and AniList feeds** (per server): when a server manager adds you
to the server's Twitch watch list, we store your user ID and the channel where
your streams are announced. When you add an AniList account or a title to a
server's feed, we store your user ID with it. Both are kept until they are taken
off the list or the server's data is purged, and are part of your data export.

**Dashboard change log** (per server): if a server manager uses the web
dashboard, each configuration change made there is recorded - which setting was
changed, the acting manager's user ID, and when. This is the server's audit
trail of who changed what, not the manager's own record: like moderation
records, the manager who made a change can see it in their own data export but
cannot erase it, and the whole log dies with the server when the bot is removed
(it is also aged out on the schedule below meanwhile).

**Support tickets** (per server): metadata only - the ticket number, the private
thread's ID, who opened it, which staff member claimed it and when, who closed
it, when it was opened and closed, and whether it is still open. The bot never stores the
conversation: it has no database column for it, and none of it is written
anywhere the bot keeps.

Transcripts. If - and only if - a server manager has set a ticket log channel,
the bot uploads a plain-text transcript of the thread to **that server's own
channel** when the ticket closes, so the staff team keeps a record of what was
agreed. The file is built in memory, sent once, and never stored by the bot;
from then on it lives in that Discord channel, under that server's control, and
it outlives the thread. Because it contains what was said in the ticket, the bot
only ever uploads it to a channel reserved for the **ticket team**: the support
role, and the roles that can manage threads where tickets open. If another role
can read the ticket log channel (or the bot cannot check), the ticket is logged
there without its transcript, and the bot says so. The check compares roles: it
leaves out the roles of bots, and does not see a person let into that channel by
name. A server with no ticket log channel gets no transcript at all. The closing
message in the thread tells you which of the two happened: that no transcript was
saved, or that one was just saved to that server's ticket log. A ticket that
Discord archived after inactivity gets no closing message.

Ratings. If a server manager turns ticket ratings on (they are off by default),
the member who opened a ticket is sent one prompt by direct message when it
closes: a rating from 1 to 5 stars and, optionally, a comment of up to 300
characters. Only the opener can answer, once, within 7 days of the close.
Ratings are not anonymous: the rating and the comment are stored with the ticket
row under your user ID, the prompt says that staff can see your rating, and a
server's managers can see which rating each ticket got. The ticket statistics
show averages and counts, never the comment. If the server has a ticket log
channel reserved for the ticket team, the bot also posts the rating and your
comment there, by the same rule as the transcript: that copy lives in that Discord channel,
under that server's control, and `/mydata deleteprofile` cannot erase it. What
the bot stores is included in your data export, and `/mydata deleteprofile`
erases it (the ticket's own record, kept by the server, stays). The ticket
statistics and their CSV export (the last 30 days, or up to 365 days with
Yasuho+) list tickets by number with their times, the claiming staff member's ID
and the rating - never the opener, the comment or the conversation.

**Leveling**: your user ID with XP totals, levels, and monthly season results
per server. If you customise your own rank card (`/rankcard`), the accent colour
you chose and the background image you uploaded are stored under your user ID -
the image re-encoded and cropped to the card, never the original file. Servers
can refuse personal card styles on their own cards; that setting displays
nothing and deletes nothing. Clearing it (`/rankcard clear`) or erasing your data
removes both.

**Server statistics**: aggregate counters only (messages per day, joins/leaves
per day). No message content and no per-user activity is stored. They are shown
over up to 90 days, or up to 365 days on a server with Yasuho+.

**Music playback** (per server): during a music session, the bot stores the
current track (including its title and author), the queue, the voice and text
channels, the playback settings and the user ID of the member who controls the
session, so that playback can resume after a restart. This is deleted when the
bot leaves the voice channel, or when the server's data is purged.

**Voice channel player** (the page you can open inside Discord to see and control
the music): when you open it, the page signs you in through Discord. Discord
gives the bot your basic profile (such as your username and avatar); the bot uses
only your user ID and your Discord language, and discards the rest and the login
token at once. A random sign-in ticket, tied to your user ID and language, stays
in memory for one hour at most. While the page is open, the bot checks which
voice channel you are in, to show you the music of that channel and nothing else.
What you do there works like the commands and buttons: others in the server can
see it, for example your last action and the songs you asked for on the music
panel, or the message of a vote you start to skip a song. To prevent abuse, the
bot also counts recent requests by user ID and by the network address they come
from; these counters stay in memory only and are gone at the latest when the bot
restarts. The page sets no cookie. Apart from the music session described above
and the songs you put in your favorites with the heart, nothing you do there is
written to our database. Our web server keeps no access log for this page. Server
managers can turn the player off with `/music player`.

**User preferences**: language, time zone (only if you choose one with
`/language timezone`; `/language timezone auto` removes it), privacy toggles, and similar settings you set yourself.
With them we keep the time the bot last suggested that you vote for it, so that
it does so at most once a day. `/preferences` turns these suggestions off.

**Social profile** (entirely user-created): bio, pronouns, gaming IDs and
external account usernames (AniList, Steam, osu!, Last.fm, Backloggd) that you
explicitly link, with per-field visibility you control. AniList OAuth tokens are
stored encrypted at rest. Public data fetched from those services is cached
briefly to render your profile card.

**AniList / MangaDex alerts** (strictly OPT-IN): if you turn on new-episode
alerts (`/anilist airing`) or new-chapter alerts (`/anilist chapters`), we store
your Discord user ID, your AniList numeric user ID and the date you opted in,
which is what lets the alert poller read your PUBLIC list without using your
token. Turning an alert off stops the DMs and keeps the row so you can turn it
back on later; `/mydata deleteprofile` deletes the row itself.

**Presence / "recently played"** (strictly OPT-IN): if - and only if - you
enable it (`/profile presence gaming on`), the bot stores aggregate play data:
game name, total minutes, last-played timestamp (top games, 30-day window - see
Retention below). Never a minute-by-minute timeline. Users who have not opted
in are discarded at the event level: nothing is recorded. Spotify listening status is
displayed live from Discord and never stored. Turning the feature off deletes
the collected aggregates immediately.

**Avatar history** (opt-out): past avatars can be listed by an avatar-history
command; `/mydata deleteavatars` permanently deletes yours and disables future
tracking for you.

**Top.gg votes**: if you vote for the bot on top.gg, top.gg tells us that you
did. We store your user ID with the time of your latest vote, your consecutive
vote streak and your lifetime vote count, which is what lets a vote grant a
temporary XP bonus. If you turn the vote reminder on, your user ID and the time of
your vote are also kept until it is sent, 12 hours after the vote at the latest,
or until you use `/mydata deleteprofile`.
Nothing else about the vote is stored. When you open `/vote`
and we know of no vote from you in the last 12 hours, we ask top.gg, with your
user ID, whether you have voted. We never ask it for a list of voters.

**Premium purchases**: premium perks (Yasuho+ for a server, Pack Confort for
you) are bought through Discord, which tells us about each purchase. We keep a
copy of what Discord reports: which offer, the server ID or your user ID it
belongs to, when it starts and ends, and whether it was cancelled or refunded.
Payment details never reach us: Discord handles billing. If the bot owner gives
premium as a gift, we record who received it, the note the owner wrote, and
when it starts, ends or is revoked.

**Limit notes**: when you reach a limit that a premium offer would raise, the
bot may add one line about it to its reply, at most once every 7 days per kind
of limit. To keep that promise we store your user ID, which limit, and when the
line was last shown.

**Content you ask us to keep**: reminder texts (a reminder repeated every day or
week also keeps the time zone its hour was given in), music favorites and playlists,
kept until you delete them; and your AFK status message, deleted as soon as you
are back. Scheduled announcements written by server managers (the text, the
channel, an optional role to mention, the timezone and the schedule) are kept
until a manager deletes them or the server's data is purged, and are erased with
the data of the manager who created them.

**Suggestions** (per server, only where a server enables the suggestion box):
the suggestions you post with `/suggest` (title, details, number, status and the
reason the server's staff may give, and the IDs of the posted message and its
discussion thread) and your up or down votes. Other members see vote counts,
never who voted. They are kept until the server's data is purged, or until you
delete them with `/mydata deleteprofile`.

**Birthdays** (per server, only where a server enables birthdays): if you use
`/birthday set`, we store the day and month of your birthday - never the year -
for that server only, so it can be celebrated there (a message mentioning you
and, if the server set one, a role for the day). Other members of that server
can see it in `/birthday list`. It is deleted with `/birthday remove`, when you
leave the server, when the server's data is purged, or with
`/mydata deleteprofile`. Once your birthday has been celebrated in a server, we
also keep the date of that celebration, so that it happens only once a year
there. That date is deleted after about 300 days, when you leave the server,
when the server's data is purged, or with `/mydata deleteprofile`, but not with
`/birthday remove`.

**Temporary roles** (per server): when a moderator gives you a role for a set
time with `/temprole`, we store the server, the role and when it ends, until it
ends (at most 90 days), when the server's data is purged, or with
`/mydata deleteprofile`. That deletes the record, but the scheduled removal
(server, your user ID, the role and the end time) is kept until it runs, at most
90 days, so the role still comes off when it expires. The bot does not keep who
gave it or why.

**Voice room settings** (per server): when you change your temporary voice room
(its name, user limit, locked or hidden state) with the room controls, we remember
that choice so your next room from the same voice hub in the same server starts the
same way. We store the server, the hub, those settings and when they last changed,
and a marker if you turned this off. You can see them with `/autoroom mine`, clear
them with `/autoroom forget`, or stop them being saved with `/autoroom remember`.
They are deleted when the server's data is purged or with `/mydata deleteprofile`;
if you had turned saving off, that on/off marker (it holds no settings) is kept so
the erasure does not turn saving back on.

**Command usage**: anonymous aggregate counters (command name x day). No user
ID, no server ID. Unexpected command errors are counted the same way (command
name x error type x day).
Music starts are counted as daily totals too: asked for, heard, or why it
failed, with no user ID, no server ID and nothing you typed.

**Bot joins and leaves**: when the bot is added to or removed from a server, it
logs the hour, the server's member count and, on removal, how long it stayed.
No server ID, no server name, no user ID.

## What we do NOT do

- We do not store your conversations. The bot reads message text only where
  it is needed: commands addressed to it (a slash command, or a message that
  starts with its prefix or mentions the bot) and moderation. Moderation means the mod log, which, when a
  server enables it, copies the text of edited and deleted messages into the
  log channel that server chose - only if that channel is staff-only, and only
  if the roles that can read it can also read the channel the message was
  written in (the same check as for transcripts) - and the
  moderator-only snipe command, which keeps the last deleted message of a
  channel in memory for at most 15 minutes and never writes it to disk. Link
  and invite filtering is done by Discord's own AutoMod rules, which the bot
  configures without reading messages. The only text we keep is text
  explicitly given to a command for that purpose, all listed above: reminder
  texts, AFK status messages, moderation case reasons, and custom command
  replies and scheduled announcements written by server managers,
  suggestions, and ticket rating comments. Our own technical logs never contain message text; mod-log and
  ticket-log channels are Discord channels that belong to the server, not logs
  we keep.
- We do not use any data to train machine learning or AI models.
- We do not sell or share data with third parties. External services are only
  contacted to render a feature you asked for, and only with what that feature
  needs:
  - **AniList, MangaDex, Steam, osu!, Last.fm, Backloggd, top.gg** receive the
    identifiers you gave us (a username, a numeric id) so we can fetch what
    they publish about you.
  - **Music sources.** When you use a music command or search from the player
    page, the words you type - your search terms, or the link you paste - are
    sent to our audio backend and on to the service that can answer them:
    **YouTube**, **Spotify**, **SoundCloud**, **Bandcamp**, **Twitch**,
    **Vimeo**, and any direct URL you ask us to play. Those searches are what
    makes music work; they are not stored by the bot and are not tied to your
    identity at those services (we hold no account of yours there), but the
    search itself does leave the bot. Lyrics, when you ask for them, are
    fetched the same way. If you would rather a query never leave, do not run
    the command.
  - **YouTube upload alerts.** When a moderator follows a YouTube channel with
    `/youtube add` or from the web dashboard, the bot asks YouTube for that
    public channel's list of videos (the channel link, handle or id is the only
    thing sent). The server stores the channel id, its title and the ids of the
    latest videos already handled; no member is involved or stored.

## Where data lives

All data is stored in a private PostgreSQL database on a privately owned
server in France, housed by Planet Service SARL (Paris), with no cloud hosting
provider. Access to the data is limited to the bot process and its operator. The web
dashboard runs on the same server; it has no database of its own, does
not keep your Discord login token (it is used once to sign you in, then
discarded), and keeps your session only in a signed cookie in your browser.
After you log in, a second small cookie remembers for 30 days that this browser
has already logged in, so that Discord does not ask you to authorize the
dashboard again. It holds no information about you, and logging out deletes it.
When you log out of the dashboard, the time is kept with your Discord user ID for
two days at most, so that no copy of that session can be used again. This logs you
out on all your devices.
If you pick a language in the dashboard's language menu, another cookie
remembers that choice, English included, for one year. It holds only the
language. Until you pick one there is no such cookie, and the dashboard uses
the languages your browser asks for. If the dashboard has none of those
languages, it guesses one from the country of your IP address. The country is
looked up in a file on our own server: your address is sent to nobody for this,
and the country is not kept.
The database itself is not encrypted at rest (the server's disk is not encrypted);
database backups are encrypted (GPG), and OAuth tokens are additionally
encrypted at the application level. An encrypted copy of the backups is also kept
on a second server run by the operator, hosted by Hostup AB in Sweden. Backups
are kept for disaster recovery and are subject to the same deletion schedule on
restore.

## Why we use it (legal bases)

- **To provide the features you or your server ask for** (commands, music,
  reminders, leveling, profiles, tickets, premium perks you bought): necessary
  to provide the service described in our Terms of Service.
- **Server configuration and moderation records**: the legitimate interest of
  each server's managers in running and moderating their community, and ours
  in operating the bot.
- **Opt-in features** (presence / "recently played", AniList and MangaDex
  alerts): your consent, which you can withdraw at any time with the commands
  listed below; withdrawing does not affect what was done before.
- **Security and abuse prevention** (rate limits, anti-abuse checks, technical
  logs without message text): our legitimate interest in keeping the service
  safe and available.
- **Choosing the dashboard's language** from the country of your IP address:
  our legitimate interest in showing you a page you can read. The language menu
  at the top of every page overrides it.

## Who receives data

We do not sell data. Apart from the operator, data only reaches:

- **Discord** (Discord Inc., United States), which runs the platform the bot
  lives on: everything the bot shows you goes through Discord, and premium
  purchases are processed by Discord. Discord acts under its own privacy policy.
- **The external services you use through a feature**, listed in "What we do
  NOT do" above (AniList, MangaDex, Steam, osu!, Last.fm, Backloggd, top.gg,
  music sources): each receives only what that feature needs and acts under its
  own privacy policy.

Several of these services are based outside the European Union, mostly in the
United States. Data sent to them is transferred there under their own
safeguards (for example the EU-US Data Privacy Framework or standard
contractual clauses, depending on the service). The bot, its database and the
dashboard all stay in France. The encrypted copy of the backups stays in the
European Union, in Sweden.

## Retention

- Server statistics aggregates: 90 days. On a server with Yasuho+, 365 days,
  and the 90-to-365-day part is still kept for up to 365 days after Yasuho+
  ends (shown again if it comes back, never shown while it is off). Nothing is
  kept past 365 days.
- Premium purchase records and premium gifts: kept while they are active, then
  deleted 400 days after they end (the statistics rule above needs to know when
  a server's Yasuho+ ended).
- Limit notes: 14 days.
- Presence aggregates: 30 days. A game you have not played for 30 days drops
  off your profile, and a whole aggregate nothing has added to for 30 days is
  emptied by the daily cleanup - so the 30 days is what we keep, not only what
  we show. Opting out deletes it immediately and entirely.
- Dashboard request logs (your own actions on the web dashboard, and the ones
  you ask Yasuho to carry out in a server you manage): 30 days after completion.
  If a scheduled announcement you wrote there is refused, its text stays in that
  log for the same 30 days so the form can be filled in again. Requests made for
  a server belong to that server and are not in your personal export.
- Dashboard change log (server configuration changes made on the web
  dashboard): 90 days, and purged in full when the bot is removed from the
  server.
- Time of your last dashboard logout: two days at most. `/mydata deleteprofile`
  does not delete it sooner, because an old session would work again.
- Anonymous command-usage aggregates: 400 days.
- Anonymous command-error counters: 30 days.
- Anonymous music-start counters: 400 days.
- Anonymous bot join/leave log: 400 days.
- Voice channel player sign-in tickets: one hour at most, in memory only.
- Technical logs: the bot's logs and the dashboard's service logs, 30 days; the
  dashboard's web access logs (IP address, browser user-agent, requested page,
  date), 15 days. Logs never contain message text, and Discord IDs appear in
  them only to trace an error.
- Top.gg vote record: kept until you delete it. There is no automatic window,
  because the record IS the streak and the lifetime count it exists to show;
  ageing it out would quietly take a reward away. One row per voter, deleted in
  full by `/mydata deleteprofile`.
- Server-scoped data (configuration, moderation records, leveling) is purged on
  a retention schedule after the bot is removed from a server.

## Your rights

Under the GDPR you have the right to access your data, to have it corrected or
erased, to restrict or object to its use, to receive it in a portable format,
and to withdraw a consent you gave. Most of this is available directly through
the commands below; for anything else, write to azellaxmc@gmail.com. We answer
within one month. If you think your rights are not respected, you can lodge a
complaint with the French data protection authority, the CNIL
(https://www.cnil.fr).

The commands are written here in their slash form. Most of them can also be typed
in a channel with the prefix `y!`, or the one your server chose:
`y!mydata export`, or `y!profile presence off` to stop presence collection.

- `/mydata export` - receive a complete machine-readable export of everything
  the bot holds about you (rate-limited to once per hour). Also available from
  the web dashboard. Records that involve someone else are limited to your own
  half of them: if you moderated a member, the export states which server, which
  case number, what action you took and when, never who the member was or what
  reason was written about them. The same goes for the tickets you took or closed
  as staff: the server, the ticket number and what you did, never who opened it.
- `/mydata deleteprofile` - permanently delete your profile, gaming IDs, linked
  accounts, visibility choices, collected presence data, your top.gg vote
  record, your personal rank card, your AniList link (the stored OAuth token),
  your AniList / MangaDex alert opt-ins, your limit notes, your suggestions and
  votes (with the votes cast on your suggestions), your shared birthdays in
  every server, your temporary-role records (the scheduled removal itself is
  kept until it runs, at most 90 days), your remembered voice room settings and our copy of your own premium
  purchases. The posted suggestion messages are removed where the bot can; their discussion threads
  hold other members' replies, so they stay, renamed to the suggestion number
  and locked. A purchase that is still active on Discord is copied again at the
  next check, because the perk depends on it.
  A gift the bot owner gave you stays in the owner's record of gifts until it is
  deleted on the schedule above.
- `/mydata deleteavatars` - permanently delete your avatar history and disable
  future tracking.
- `/connections unlink` - unlink an external account (removes its data and
  visibility immediately).
- `/anilist logout` - unlink your AniList account on its own: the stored OAuth
  token is deleted immediately.
- `/profile presence gaming off` - stop and forget presence collection.

## Contact

Privacy questions or requests: **azellaxmc@gmail.com**. Do not post personal
data in a public issue. For anything else, open an issue at
https://github.com/yaniswav/Yasuho/issues or reach the owner through the bot's
support server listed on its Discord profile.

Changes to this policy will be published at this same address.
