# Yasuho

**New anime episodes announced in your Discord server, and music to go with them.**

[Add Yasuho to your server](https://invite.yasuho.xyz) (no Administrator permission
needed) | [Website](https://yasuho.xyz) | [Dashboard (beta)](https://dashboard.yasuho.xyz) |
[Support server](https://discord.com/invite/Qqsc7Aa)

## Get started

1. Add the bot, then run `/anilistfeed quicksetup`: pick a channel and the shows
   airing right now, press **Create**. Yasuho posts there each time a new episode
   airs.
2. Join a voice channel and run `/play` with a song, or alone to pick a genre.
3. Everything else (moderation, levels, tickets, welcome messages...) is there when
   you need it: `y!help` lists it, `/config panel` shows the server settings.

Free and open source, in English, French, Japanese, Greek, Spanish and
Chinese (Simplified and Traditional). Built on
discord.py 2.7 with menus, buttons and forms.

## Features

- **AniList 🍥** - new episode and manga chapter alerts, a feed of what your
  members watch, watch-alongs, the airing schedule, anime / manga / character /
  studio lookup, trending and seasonal browse, OAuth account linking and list
  editing - a fully interactive package (result pickers, section buttons, edit
  modals, your stats).
- **Music 🎶** - full playback with a Components V2 now-playing controller
  (pause / skip / volume / loop / shuffle / queue / add), per-user favourites and
  playlists, and idle auto-disconnect, via [sonolink](https://github.com/sonolink/sonolink)
  + a Lavalink v4 server (set it up with `./setup-lavalink.sh`).
- **Moderation 🛡️** - kick / ban / mute (timed or durable), `massban` for raid cleanup, a
  numbered case system with warns, purge / clean, a hybrid AutoMod (anti-link /
  anti-invite / anti-spam, native + custom), an interactive mod-log panel, and a
  blacklist.
- **Leveling 📈** - message XP, generated rank cards, and a paginated leaderboard
  (off by default, toggled per server).
- **Engagement 🎭** - a starboard (with a `top` leaderboard of the most-starred
  messages), reaction roles, customizable **button roles**, a full **welcome
  embed builder** with goodbye messages and an optional welcome DM, a **Twitch
  live-alert builder** (embed or plain message),
  AFK, temporary voice rooms, and avatar / banner history.
- **Fun & tools 🎲** - games, **native Discord polls**, image commands, snipe,
  translate, wiki / lyrics, gaming profiles, reminders, and more.
- **Guided commands 💬** - run a command without its arguments and Yasuho opens a
  small form (role / channel / member menus + a modal) to fill them in, instead
  of just printing a usage line.

Commands work as **prefix** (`y!`), **slash** (`/`) or by mentioning the bot
(`@Yasuho help`). Type `y!help` or `/help` to browse.

## Localization 🌍

Yasuho replies in the user's language. Pick yours with `/language panel` (or
set a server default with `/language server <code>`); it also follows your
Discord client language automatically. Reminder times are read in the zone
set with `/language timezone`, or guessed from the language. Translations use GNU gettext (one shared
catalog compiled per locale), with English as the source and automatic fallback for
anything not yet translated.

Shipped languages: **English, French, Japanese, Greek, Spanish, Chinese
(Simplified and Traditional)**. Adding another is
zero-code - translate a catalog and compile it (see the i18n notes in
`tools/i18n.py` and `locales/build.py`). Slash command descriptions are localized
too via an `app_commands.Translator` (`tools/translator.py`).

## Setup (no Docker)

Yasuho ships a one-command bootstrap. On a fresh Linux host:

```bash
git clone https://github.com/yaniswav/Yasuho.git
cd Yasuho
./setup.sh        # idempotent, safe to re-run
./run.sh          # starts the bot (auto-restart loop)
```

`setup.sh` creates a virtualenv + installs dependencies, copies
`config/*.template.ini` -> `config/*.ini`, **auto-generates the Fernet encryption
key**, creates the local PostgreSQL role/database and wires the DSN into
`config/bot.ini`, and prompts for your Discord bot token. The **database schema is
created automatically** on first start (`schema.sql`).

> PostgreSQL must be installed on the host first: `sudo apt install postgresql`.
> Run it on **localhost** (same host as the bot).

> Music is optional: run `./setup-lavalink.sh` for a Lavalink v4 server, then
> uncomment the `[Lavalink]` section in `config/bot.ini`. Without it the bot runs
> fine, just without music.

### Manual configuration

The real `config/bot.ini` and `config/tokens.ini` are **gitignored** (they hold
secrets) - copy them from the `*.template.ini` files and fill in:

- `bot.ini` -> `[Bot_Token] Token`, `[Database] PostgreSQL`, and optionally
  `[Lavalink]` for music. Cogs are **auto-discovered** from the `cogs/` folders -
  there is no extension list to maintain.
- `tokens.ini` -> optional feature keys: AniList (`clientId` / `clientSecret`),
  Genius lyrics, OpenWeather, NASA, top.gg...
- `bot.ini` -> optional `[Webhook] host` for the top.gg vote webhook (default
  `0.0.0.0`). Set it to `127.0.0.1` once a reverse proxy (e.g. Apache with
  mod_proxy_http) terminates HTTPS and forwards to it locally, so the port
  is no longer reachable from the internet in plain HTTP.
- `bot.ini` -> optional `[Activity]` for the player page opened from a voice channel
  (off without it, see `bot.template.ini`)
- `tokens.ini` -> optional `[WebsiteTokens] topGGWebhookSecret` for top.gg's
  v1 webhooks (the `whs_...` secret its dashboard's Webhooks section shows);
  the older `topGGPassword` (static `Authorization` header) still works too.

## Built With

* [discord.py](https://github.com/Rapptz/discord.py) 2.7
* [asyncpg](https://github.com/MagicStack/asyncpg) + PostgreSQL
* [sonolink](https://github.com/sonolink/sonolink) + Lavalink v4 (music)
* [Babel](https://babel.pocoo.org/) / gettext (localization)
* [Pillow](https://python-pillow.org/), [cryptography](https://github.com/pyca/cryptography), and the [AniList GraphQL API](https://anilist.gitbook.io/anilist-apiv2-docs/)

## Author

* **yaniswav** - _Development and Hosting_ - [yaniswav](https://github.com/yaniswav)

[![Yasuho on top.gg](https://top.gg/api/widget/498580306773934081.svg)](https://top.gg/bot/498580306773934081)

## Legal

- [Terms of Service](TERMS.md)
- [Privacy Policy](PRIVACY.md)

## License

Copyright (C) 2024-2026 Yanis (Horizon Vista).

Yasuho is free software, licensed under the **GNU Affero General Public License
v3.0** (see [LICENSE](LICENSE)): you may use, study, modify and share it, and if
you run a modified version as a service for others, you must publish its source
code under the same license. Versions up to commit `0ebd80f` were released under
the MIT License and remain available under it. Third-party code is listed in
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
