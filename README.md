# RLGymStream

A Twitch stream platform that automatically runs Rocket League bot competitions
using **RLBot v5**, tracks match results with **OpenSkill** (Plackett-Luce)
ratings, and serves real-time OBS-compatible overlays.

🔴 **Live at [twitch.tv/rlgym](https://www.twitch.tv/rlgym)**

## Features

- **Automated match loop** — matchmake → launch → collect results → update ratings → repeat
- **5 competition modes** — 1v1, 2v2, 3v3, Solo Queue 2v2, Solo Queue 3v3
  - Standard modes use the same bot duplicated to fill each team
  - Solo Queue allows different bots on the same team (duplicates permitted)
- **Smart matchmaking** — favours competitive matchups based on current ratings
- **OpenSkill ratings** — separate Plackett-Luce rating (μ/σ) per bot per mode
- **Head-to-head tracking** — win/loss/draw records between any two bots, per mode
- **OBS overlay** — a single 1920×1080 browser source with pre-match showcases, live badges, and all-modes leaderboard
- **Multi-source bot discovery** — point at multiple directories/repos with include/exclude filters
- **RLBot validation** — every `bot.toml` is validated with `rlbot.config.load_player_config` at discovery
- **Mercy rule** — matches end early if the goal difference reaches a configurable threshold (default 8)
- **Sigma priority** — configurable chance to prioritize matchups involving the most uncertain bot, helping new bots calibrate faster
- **SQLite persistence** — all results, ratings, and match counter survive restarts

## Prerequisites

- **Python 3.12+**
- **Rocket League** (running via Epic/Steam)
- **RLBot v5** — the RLBotServer executable must be installed
  ([instructions](https://github.com/RLBot/RLBot/wiki))
- **OBS Studio** (for streaming) with Browser Source support

## Setup

```bash
# Clone the repo
git clone <repo-url> RLGymStream
cd RLGymStream

# Install with uv (recommended)
uv sync

# Or with pip
pip install -e .
```

## Configuration

Copy the example config and edit it:

```bash
cp rlgymstream.example.toml rlgymstream.toml
```

All settings live in **`rlgymstream.toml`** in the project root:

```toml
overlay_port = 8080
post_match_delay = 15       # seconds to show in-game scoreboard after match
pre_match_delay = 15        # seconds to show pre-match screen
leaderboard_delay = 15      # seconds to show leaderboard between matches
sigma_priority_chance = 0.1 # chance to require the most uncertain bot in a match (0.0–1.0)
settled_botpack_weight = 1.0 # featured-bot weight factor for RLBot botpack bots at minimum σ (0 = never featured)
mercy_goal_diff = 8         # end match early if goal difference reaches this
mode_rotation = ["1v1", "2v2", "3v3", "solo_2v2", "solo_3v3"]

# List specific bot config files by path:
[[bot_sources]]
path = "/path/to/your/bots"
bots = [
    "necto/bot.toml",
    "nexto/bot.toml",
    "ripple/v1.bot.toml",           # prefixed config names are supported
]

# Or discover all *bot.toml files recursively, excluding some folders:
[[bot_sources]]
path = "/path/to/community-bots"
exclude = ["broken_bot", "deprecated"]
```

### Bot sources

Each `[[bot_sources]]` entry points at a directory (typically a cloned repo).

- **`bots`** (recommended) — list relative paths to bot config `.toml` files.
  Files can be named `bot.toml` or use a prefix like `v1.bot.toml`.
- If **`bots` is omitted**, every file matching `*bot.toml` under `path` is
  discovered recursively.
  Use **`exclude`** to skip folder names (matched with `fnmatch` against the relative path).
- Set **`rlbot_botpack = true`** on a source that is the public
  [RLBot botpack](https://github.com/RLBot/botpack) (the RLBot app installs it
  in `%LOCALAPPDATA%\RLBot5\bots\bob_build_x86_64-windows`). Its bots get an
  RLBot icon next to their name on the overlay, so viewers know they can play
  them locally.

Every discovered config is validated with `rlbot.config.load_player_config`.
Invalid configs are skipped with a warning.

### Mode tags

Bots declare which modes they support via `[details].tags` in their `bot.toml`:

```toml
[details]
tags = ["1v1", "teamplay"]   # teamplay → 2v2 + 3v3
```

Recognised tags: `1v1`, `2v2`, `3v3`, `teamplay` (implies 2v2 + 3v3).
The stream refuses to start if a bot has no mode tags (it then lists the
bots to fix).
Bots only appear on leaderboards for modes they support.

To change the tags of a bot you don't control, add an override to
`rlgymstream.toml` (keyed by bot name; it replaces `[details].tags`):

```toml
[bot_overrides."Dice"]
tags = ["1v1", "2v2"]
```

### Environment variable overrides

| Variable | Description |
|---|---|
| `RLGYMSTREAM_DB_PATH` | Override SQLite database path |
| `RLGYMSTREAM_OVERLAY_PORT` | Override overlay server port |
| `RLGYMSTREAM_TWITCH_CHANNEL` | Twitch channel to join |
| `RLGYMSTREAM_TWITCH_CLIENT_ID` | Twitch application client ID |
| `RLGYMSTREAM_TWITCH_CLIENT_SECRET` | Twitch application client secret |
| `RLGYMSTREAM_TWITCH_BOT_ID` | *(optional)* Twitch user ID of bot account — defaults to channel |
| `RLGYMSTREAM_TWITCH_OWNER_ID` | *(optional)* Twitch user ID of channel owner — defaults to channel |

### Twitch Chatbot

Add a `[twitch]` section to enable the chatbot:

```toml
[twitch]
channel = "rlgym"
client_id = ""       # from Twitch Developer Console
client_secret = ""   # from Twitch Developer Console
# bot_id = ""        # optional — defaults to channel's user ID
# owner_id = ""      # optional — defaults to channel's user ID
# match_request_cost = 1000  # optional — "Request a match" channel-point reward (0 = off)
# match_request_name = "Exhibition"  # optional — mode label for requested matches ("" = "2v2", ...)
```

**Setup steps:**
1. Register an application at https://dev.twitch.tv/console — note the **Client ID** and **Client Secret**. Set the OAuth redirect URL to `http://localhost:4343/oauth/callback`.
2. Add `channel`, `client_id`, and `client_secret` to your config (or set as env vars). If the bot account is the same as the channel, you're done with config.
3. Start the app, then authorize **once** in your browser:
   - **Bot account**: `http://localhost:4343/oauth?scopes=user:read:chat+user:write:chat+user:bot&force_verify=true`
   - **Channel owner**: `http://localhost:4343/oauth?scopes=channel:bot+channel:manage:redemptions&force_verify=true`
   - If the bot IS the channel account, use one URL with every scope instead (authorizing again replaces the account's token): `http://localhost:4343/oauth?scopes=user:read:chat+user:write:chat+user:bot+channel:bot+channel:manage:redemptions&force_verify=true`
4. Tokens are saved to `.tio.tokens.json` and refreshed automatically — you only need to authorize once.

The chatbot is disabled when `channel`, `client_id`, or `client_secret` are missing.

**Match requests (channel points).** With `match_request_cost` set (Affiliate or
Partner channels only), the bot creates a "Request a match" reward. Viewers type
`Nexto vs Necto 2v2`, `A, B vs C, D` for solo queue, or uneven teams like
`Ripple vs Nexto 1v2` (up to 3 a side; every bot must support the bigger team's
size). Without a mode, the number of names per team decides it: `A vs B` is 1v1,
`A, B vs C, D` is solo 2v2 and `A vs B, C` is 1v2. Up to 4 mutators can follow
`with`: `Nexto vs Necto 2v2 with cube, low gravity` (`!mutators` lists them; the
list is `MUTATORS` in `src/rlgymstream/match_requests.py`). Matches stay 5
minutes, and mutators that could stall a match, confuse the bots or the overlay
(series, overtime and scoring rules, reverse gravity, multiple balls, game
speed, rumble items) aren't offered. The
match plays after the
current one, shows "Requested by …" on the overlay with "Exhibition" (or your
`match_request_name`) in place of the mode, and is not recorded or rated.
Only one request waits at a time and never two requested matches in a row: the
reward is paused until the slot opens. Requests that can't be played are
refunded. Twitch only lets the app that created a reward refund it, so let the
bot create it rather than making one in the dashboard. The owner's token needs
`channel:manage:redemptions` (see the URLs above); to add it to existing tokens,
delete `.tio.tokens.json` and authorize again.

When enabled, the chatbot runs as a **separate subprocess** (automatically launched
and monitored by the main process). If it crashes, it restarts after 5 seconds.
You can also run it standalone for debugging:

```bash
python -m rlgymstream.chat
```

This reads the same `rlgymstream.toml` and database, but gets live match state
by polling the overlay HTTP API. The overlay server must be running (i.e. the
main process must be up).

**Available commands** — see [CHAT_COMMANDS.md](CHAT_COMMANDS.md) for full details:

| Command | Description |
|---|---|
| `!help` | List available commands |
| `!mmr <bot>` | Show a bot's MMR across all modes |
| `!lb <mode>` | Top 5 leaderboard for a mode. Modes: `1v1`, `2s`, `3v3`, `solo2v2`, etc. |
| `!match` | Current match info (teams, score, phase) |
| `!h2h <botA> vs <botB>` | Head-to-head win/loss record |
| `!bot <name>` | Bot info — author, description, overall record |
| `!stats top <stat> <mode>` | Top 5 bots by an average stat in a mode |
| `!info` | Total matches played, number of active bots |
| `!mutators` | Mutators a "Request a match" redemption can add |
| `!winrate <bot>` | Win rate per mode |

Bot names are matched case-insensitively with fuzzy "did you mean?" suggestions.

## Running

```bash
# Start the orchestrator + overlay server
rlgymstream

# Or run directly
python -m rlgymstream.main
```

This will:
1. Read `rlgymstream.toml` for bot sources and settings
2. Scan all sources, validate each config with RLBot, register valid bots
3. Start the overlay web server on `http://127.0.0.1:8080`
4. Begin the automatic match loop (cycling randomly through configured modes)

The stream starts the Twitch chatbot itself (and restarts it if it exits),
so no separate chatbot process is needed.

`python scripts/backup_db.py` copies the database to `data/backups/` with a
timestamp, keeping the newest 30 (`--keep N` to change).  It's safe to run
while the stream is writing.

## OBS Overlay Setup

Add a single **Browser Source** in OBS:

| URL | Size |
|---|---|
| `http://127.0.0.1:8080/` | **1920×1080** |

The overlay is phase-aware and avoids in-game UI
(bottom-left scoreboard, bottom-right boost, top-centre timer):

| Phase | What's shown |
|---|---|
| **Pre-match** | Full-screen showcase — bot names, authors, descriptions, fun facts, MMR, win/loss record, head-to-head (standard modes), and estimated win probabilities |
| **Live** | Minimal badges in top-left (blue) and top-right (orange) showing bot names + MMR. Under the scoreboard, a goal banner (scorer, 🤝 assist, speed) stays up until the kickoff countdown (3 · 2 · 1 · GO!) replaces it |
| **Post-match** | Badges remain visible with MMR gain/loss deltas (game shows its own scoreboard) |
| **Idle** | Full-screen all-modes leaderboard (one column per mode) |

Transitions between phases use smooth crossfades.

### MMR display

MMR is displayed as **20 × μ + 100** (the exact formula Rocket League uses) with a
disclaimer that it does not reflect actual in-game rank. New bots start at
600 MMR (with default μ=25).

## API Endpoints

| Endpoint | Description |
|---|---|
| `GET /` | The overlay page |
| `GET /api/state` | Full JSON snapshot (match, leaderboards, recent results, H2H) |
| `GET /api/events` | SSE stream — pushes a `state` event on every update |

## Architecture

```
rlgymstream.example.toml          # example config (copy to rlgymstream.toml)
src/rlgymstream/
├── config.py                     # MatchMode enum, BotSource, AppConfig (TOML loader)
├── main.py                       # Orchestration loop entry point
├── db/
│   ├── models.py                 # Bot, Rating, Match dataclasses
│   └── database.py               # SQLite layer with upsert/query helpers
├── match/
│   ├── bot_discovery.py          # Multi-source scanning + RLBot validation + tag parsing
│   └── launcher.py               # Reusable MatchManager, packet polling, mercy rule
├── matchmaking/
│   ├── matchmaker.py             # Active-learning matchmaking, sigma priority, map rotation
│   └── ratings.py                # OpenSkill PlackettLuce wrapper, cross-team duplicate handling
├── chat/
│   ├── __main__.py               # Standalone chatbot entry point (python -m rlgymstream.chat)
│   ├── chatbot.py                # TwitchIO chatbot with viewer commands
│   └── overlay_proxy.py          # HTTP-polling mirror of OverlayState for subprocess use
└── overlay/
    ├── server.py                 # FastAPI app with SSE + JSON API
    ├── state.py                  # Thread-safe shared state
    ├── static/styles.css         # RLGym purple theme, 1920×1080 overlay styles
    ├── static/overlay.js         # SSE client + helper utilities
    ├── static/rlgym.png          # RLGym logo
    └── templates/overlay.html    # Single page: pregame → live badges → leaderboard
```

## Rating System

Uses [OpenSkill](https://openskill.me/en/stable/) with the
**Plackett-Luce** model:

- Each bot starts at **μ=25, σ=8.33** per mode
- MMR = **20 × μ + 100** (the exact formula Rocket League uses, does not reflect in-game rank)
- Minimum σ floor of **2.5** (matches Rocket League)
- Supports team-based rating updates (2v2, 3v3)
- In standard modes, teams are deduplicated for rating (same bot × N → one update)
- Bots appearing on both teams in solo queue have their posteriors consolidated
  using **precision-based merging** (sum μ deltas, sum 1/σ² deltas from the prior)
- **Only completed matches count** — if a match errors out or ends tied
  (which can't happen in normal Rocket League play), it is discarded: not
  saved, not rated
- Win probability prediction via `model.predict_win()`
- **Anchored ratings** — bots can be fixed at a known μ/σ (e.g. from
  human calibration) via `[[anchored_ratings]]` in the config.  They still
  participate in matches (opponents are rated normally), but their own
  μ/σ never change.  Anchors can be global or per-mode.  They bypass
  the minimum σ floor.  Anchored bots are marked with 📌 in the overlay.
- **Settling ratings** — on the leaderboard, a small raised `?` after the
  MMR marks a bot whose σ is still above the 2.5 floor (within 0.01 counts
  as settled).  Anchored bots never get one.

## Matchmaking

Every match is built around one **featured bot**.  Usually it is drawn at
random with weight `1 + matches since it last played in this mode`, so no
bot sits out for long, even the top and bottom bots whose matches are hard
to make even.  RLBot botpack bots whose σ has reached the 2.5 floor have
that weight multiplied by `settled_botpack_weight` (default 1, no effect;
at 0 they are never featured, though they still fill other slots).  With `sigma_priority_chance` probability it is instead the
non-anchored bot with the highest σ (most uncertain rating; ties go to the
bot with the fewest games in the mode), which calibrates new bots and
slowly evens out game counts.  The rest of the match is chosen as follows.

**Standard modes** (1v1, 2v2, 3v3) use temperature-controlled active
learning.  For every pair of the featured bot and a possible opponent, a
Beta distribution is built from the OpenSkill win prediction (weighted by
`matchmaker_n_prior`) plus their head-to-head record.  Each pair is picked with probability proportional to
`variance ^ (1 / matchmaker_temperature)`, so matchups whose outcome is
still uncertain are favoured.  Lower temperature = greedier.

**Solo queue** draws `solo_matchmaker_candidates` (3000) random matchups:
the featured bot goes in a random slot and every other slot gets a random
bot (the same bot may appear more than once).  A draw is rejected if both
teams are identical, or if two different teammates are too far apart in
skill: a teammate threshold is rolled once per match and squared every 1000
rejected draws.  Each candidate is scored
by the expected information its result gives about the ratings (highest
for close matches between bots with uncertain ratings), and one is picked
with probability proportional to `score ^ (1 / solo_matchmaker_temperature)`
(0.25).  A bot on both teams cancels out of the score, so mirror-like
matchups are rare without being forbidden.

