"""Master Chef Showdown — formal best-of-7 series across 1v1, 3v3, 2v2.

Usage:
    python scripts/showdown.py <bot_a_toml> <bot_b_toml> [--overlay-port 8090]

Runs three best-of-7 series (1v1, 3v3, 2v2 in that order).
First bot to win 2 of the 3 series crowns their maker Master Chef.
A 10-goal lead ends a game (the mercy rule; the 24/7 stream's is 8).

No database or rating updates — purely an exhibition match.

The overlay (one OBS browser source, http://127.0.0.1:8090) shows the
showdown's own full-screen screens (opening, series intro, pre-game, series
result, final) and, during the games, the 24/7 stream's overlay: the score and
clock, the bots' badges with live stats, and the post-game scoreboard with
the series score under it.  That overlay is served on the next port (8091)
and shown in an iframe.  The screen timings are in TIMINGS.

After the opening countdown the matchup screen stays up until the showdown is
started: press Enter in this console, or Start on http://127.0.0.1:8090/control
(which also works as an OBS custom browser dock).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import faulthandler
import json
import logging
import random
import signal
import sys
import time
import threading
import tomllib
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from rlbot import flat
from rlbot.config import load_player_config
from rlbot.managers.match import MatchManager
from rlbot.utils.maps import STANDARD_MAPS, GAME_MAP_TO_UPK

# Add src to path so we can reuse some utilities
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from rlgymstream.matchmaking.matchmaker import format_map_name
from rlgymstream.overlay.server import create_overlay_app
from rlgymstream.overlay.state import OverlayBotInfo, OverlayMatchState, OverlayState
from rlgymstream.stats_api.client import StatsApiClient, send_stats_command

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Our own handler: rlbot's get_logger() empties the root logger's handlers
# (also when MatchManager is created), which would silence this logger
logger = logging.getLogger("showdown")
logger.setLevel(logging.INFO)
logger.propagate = False
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(_handler)


# ── Data models ──────────────────────────────────────────────────────


@dataclass
class BotInfo:
    name: str = ""
    author: str = ""
    description: str = ""
    fun_fact: str = ""
    logo_path: str | None = None
    config_path: str = ""

    @classmethod
    def from_toml(cls, path: Path) -> "BotInfo":
        path = path.resolve()
        with open(path, "rb") as f:
            data = tomllib.load(f)
        settings = data.get("settings", {})
        details = data.get("details", {})
        # RLBot v5 keeps logo_file under [settings]
        logo = settings.get("logo_file") or details.get("logo_file", "")
        logo_path = str(path.parent / logo) if logo else None
        return cls(
            name=settings.get("name", path.parent.name),
            author=details.get("developer", ""),
            description=details.get("description", ""),
            fun_fact=details.get("fun_fact", ""),
            logo_path=logo_path if logo_path and Path(logo_path).is_file() else None,
            config_path=str(path),
        )


def _bot_dict(bot: BotInfo) -> dict[str, Any]:
    """A bot's details for the overlay."""
    return {"name": bot.name, "author": bot.author, "description": bot.description,
            "fun_fact": bot.fun_fact, "logo_path": bot.logo_path}


@dataclass
class GameResult:
    score_blue: int = 0
    score_orange: int = 0
    winner: str = ""  # "blue" or "orange"
    map_name: str = ""
    mercy: bool = False  # ended early by the mercy rule
    stopped: bool = False  # ended by this script (the mercy rule or --first-to)


@dataclass
class SeriesState:
    mode: str = ""              # "1v1", "3v3", "2v2"
    team_size: int = 1
    games: list[GameResult] = field(default_factory=list)
    wins_a: int = 0             # bot A wins in this series
    wins_b: int = 0             # bot B wins in this series
    current_game: int = 0       # 1-based
    series_winner: str = ""     # "" | "a" | "b"
    in_progress: bool = False
    best_of: int = 7

    @property
    def wins_needed(self) -> int:
        return self.best_of // 2 + 1


@dataclass
class ShowdownState:
    """Full overlay state for the showdown."""
    # idle (the opening countdown), matchup (until started), series_intro,
    # pregame, live, postgame, scorecard, series_result, final_result
    phase: str = "idle"
    bot_a: dict[str, Any] = field(default_factory=dict)
    bot_b: dict[str, Any] = field(default_factory=dict)
    series_order: list[str] = field(default_factory=lambda: ["1v1", "3v3", "2v2"])
    series_states: dict[str, dict] = field(default_factory=dict)  # mode → SeriesState as dict
    current_series: str = ""     # current mode being played
    overall_wins_a: int = 0      # series wins
    overall_wins_b: int = 0
    showdown_winner: str = ""    # "" | "a" | "b"
    map_name: str = ""
    score_blue: int = 0
    score_orange: int = 0
    # For pregame / live: which side is bot_a on
    a_is_blue: bool = True
    countdown_end: float = 0.0  # Unix timestamp when the opening countdown ends
    _version: int = 0

    def bump(self):
        self._version += 1

    def to_json(self) -> str:
        d = {
            "phase": self.phase,
            "bot_a": self.bot_a,
            "bot_b": self.bot_b,
            "series_order": self.series_order,
            "series_states": self.series_states,
            "current_series": self.current_series,
            "overall_wins_a": self.overall_wins_a,
            "overall_wins_b": self.overall_wins_b,
            "showdown_winner": self.showdown_winner,
            "map_name": self.map_name,
            "score_blue": self.score_blue,
            "score_orange": self.score_orange,
            "a_is_blue": self.a_is_blue,
            "countdown_end": self.countdown_end,
            "version": self._version,
        }
        return json.dumps(d)


# ── Overlay server ───────────────────────────────────────────────────

OVERLAY_DIR = Path(__file__).resolve().parent.parent / "src" / "rlgymstream" / "overlay"
STATIC_DIR = OVERLAY_DIR / "static"


def create_showdown_app(state: ShowdownState, on_start: Any = None) -> FastAPI:
    """The overlay server.  *on_start* starts the showdown from the matchup
    screen; it returns whether it did."""
    app = FastAPI(title="Master Chef Showdown")
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def no_cache(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response

    @app.get("/", response_class=HTMLResponse)
    async def overlay():
        return SHOWDOWN_HTML

    @app.get("/api/state")
    async def api_state():
        return json.loads(state.to_json())

    @app.get("/control", response_class=HTMLResponse)
    async def control():
        return CONTROL_HTML

    @app.post("/api/start")
    async def api_start():
        started = bool(on_start and on_start())
        return {"started": started, "phase": state.phase}

    @app.get("/api/logo/{side}")
    async def bot_logo(side: str):
        info = state.bot_a if side == "a" else state.bot_b
        logo = info.get("logo_path")
        if logo and Path(logo).is_file():
            return FileResponse(logo)
        return HTMLResponse("", status_code=404)

    @app.get("/api/events")
    async def events(request: Request):
        async def gen():
            last_v = -1
            while True:
                if await request.is_disconnected():
                    break
                if state._version != last_v:
                    last_v = state._version
                    yield {"event": "state", "data": state.to_json()}
                await asyncio.sleep(0.3)
        return EventSourceResponse(gen())

    return app


# ── The 24/7 stream's in-game overlay ───────────────────────────────


class GameOverlay:
    """The 24/7 stream's overlay for a game: the score and clock, the bots'
    badges with live stats, goal banners, boost, and the full-screen
    post-game scoreboard.  It runs on its own port; the showdown page shows
    it in an iframe under its own screens.

    Its phase is "hidden" (an unknown phase: it shows nothing) while a
    full-screen showdown screen is up.
    """

    def __init__(self, bot_a: BotInfo, bot_b: BotInfo):
        self.state = OverlayState()
        # No MMR in the showdown: the badges leave it out when it's None
        self._bots = {
            "a": OverlayBotInfo(id=1, name=bot_a.name, author=bot_a.author,
                                mmr=None, logo_path=bot_a.logo_path),
            "b": OverlayBotInfo(id=2, name=bot_b.name, author=bot_b.author,
                                mmr=None, logo_path=bot_b.logo_path),
        }
        self.match = OverlayMatchState(phase="hidden")
        self.state.update_match(self.match)

    def new_game(self, mode: str, team_size: int, game_number: int, map_name: str,
                 a_is_blue: bool, series_line: str) -> None:
        """Set up the next game, still hidden (the showdown's pre-game
        screen is up)."""
        blue, orange = ("a", "b") if a_is_blue else ("b", "a")
        self.match = OverlayMatchState(
            phase="hidden",
            mode=mode,
            mode_display=f"Master Chef · {mode}",
            match_label=f"Game {game_number}",
            map_name=map_name,
            team_blue=[self._bots[blue]] * team_size,
            team_orange=[self._bots[orange]] * team_size,
            # The line under the mode label (live and on the scoreboard)
            mutators=[series_line],
        )
        self.state.set_post_match_stats(None)
        self.state.update_match(self.match)

    def set_phase(self, phase: str, score_blue: int | None = None,
                  score_orange: int | None = None) -> None:
        self.match.phase = phase
        if score_blue is not None:
            self.match.score_blue = score_blue
            self.match.score_orange = score_orange
        self.state.update_match(self.match)

    def game_over(self, result: GameResult, series_line: str) -> None:
        """Badges with the final score, while the game celebrates."""
        self.match.score_blue = result.score_blue
        self.match.score_orange = result.score_orange
        self.match.winner = result.winner
        self.match.mutators = [series_line]
        self.set_phase("postgame")

    def show_scoreboard(self, stats: dict | None) -> None:
        self.match.post_match_stats = stats
        self.state.set_post_match_stats(stats)
        self.set_phase("scoreboard")

    def hide(self) -> None:
        self.set_phase("hidden")

    def stats_keys(self) -> set[str]:
        """The Stats API's keys ("team:name") for this game's players.  RLBot
        numbers duplicate names across both teams, blue first: "Bot",
        "Bot (2)", ..."""
        counts: dict[str, int] = {}
        keys = set()
        for team_num, team in ((0, self.match.team_blue), (1, self.match.team_orange)):
            for bot in team:
                counts[bot.name] = counts.get(bot.name, 0) + 1
                n = counts[bot.name]
                keys.add(f"{team_num}:{bot.name if n == 1 else f'{bot.name} ({n})'}")
        return keys


def _postgame_stats(stats_client: StatsApiClient, keys: set[str]) -> dict | None:
    """This game's players' post-game stats from the Stats API, or None."""
    live = stats_client.live_stats
    if not live.players:
        return None
    stats = live.postgame_to_dict()
    players = {k: v for k, v in stats["players"].items() if k in keys}
    if not players:
        logger.warning("Stats API players %s aren't this game's %s; no stats on the score card",
                       set(stats["players"]), keys)
        return None
    return {**stats, "players": players}


# ── Match launcher (simplified, no database) ────────────────────────

_PHASE_MAP = {
    flat.MatchPhase.Countdown: "countdown",
    flat.MatchPhase.Kickoff: "live",
    flat.MatchPhase.Active: "live",
    flat.MatchPhase.Replay: "replay",
    flat.MatchPhase.Ended: "postgame",
}


async def run_game(
    manager: MatchManager,
    bot_a: BotInfo,
    bot_b: BotInfo,
    team_size: int,
    map_name: str,
    a_is_blue: bool,
    on_phase: Any = None,
    mercy_diff: int = 0,
    first_to_one: bool = False,
    launcher: flat.Launcher = flat.Launcher.Epic,
    stats_client: StatsApiClient | None = None,
    first_to: int = 0,
) -> GameResult:
    """Launch a single game and return the result.  *first_to_one* ends
    it at the first goal (the game's own max-score mutator); *first_to* stops
    it when a team reaches that many goals (for tests: the game has no
    first-to-2 setting)."""
    blue_bot = bot_a if a_is_blue else bot_b
    orange_bot = bot_b if a_is_blue else bot_a

    players: list[flat.PlayerConfiguration] = []
    for _ in range(team_size):
        players.append(load_player_config(blue_bot.config_path, team=0))
    for _ in range(team_size):
        players.append(load_player_config(orange_bot.config_path, team=1))

    game_map_upk = GAME_MAP_TO_UPK.get(map_name, map_name)
    match_config = flat.MatchConfiguration(
        launcher=launcher,
        player_configurations=players,
        game_map_upk=game_map_upk,
        game_mode=flat.GameMode.Soccar,
        skip_replays=False,
        instant_start=False,
        auto_start_agents=True,
        existing_match_behavior=flat.ExistingMatchBehavior.Restart,
        enable_rendering=flat.DebugRendering.AlwaysOff,
        enable_state_setting=True,
        wait_for_agents=True,
        auto_save_replay=True,
        performance_monitor=flat.PerformanceMonitor.NeverShow,
        mutators=flat.MutatorSettings(max_score=flat.MaxScoreMutator.OneGoal) if first_to_one else None,
    )

    loop = asyncio.get_running_loop()
    game_finished = asyncio.Event()
    result = GameResult(map_name=map_name)

    def _run():
        last_phase = ""
        hud_hidden = False
        match_started = False
        try:
            manager.start_match(match_config, wait_for_start=True)
            time.sleep(1.0)
            while True:
                packet = manager.packet
                if packet is None:
                    time.sleep(0.1)
                    continue
                phase = packet.match_info.match_phase
                if not match_started:
                    if phase == flat.MatchPhase.Countdown:
                        match_started = True
                    else:
                        time.sleep(0.1)
                        continue
                if not hud_hidden and phase in (
                    flat.MatchPhase.Countdown, flat.MatchPhase.Kickoff, flat.MatchPhase.Active
                ):
                    # The game only acts on it over an open connection; the
                    # client also re-hides it at every kickoff
                    try:
                        if not (stats_client and stats_client.set_hud_visibility(False)):
                            send_stats_command(command="SetHUDVisibility", data={"bVisible": False})
                    except Exception:
                        pass
                    try:
                        manager.set_game_state(commands=["QueSaveReplay"])
                    except Exception:
                        pass
                    hud_hidden = True

                score_blue = score_orange = 0
                for t in packet.teams:
                    if t.team_index == 0:
                        score_blue = t.score
                    elif t.team_index == 1:
                        score_orange = t.score

                # Mercy rule, or a team at --first-to: stop the game
                mercy = mercy_diff > 0 and abs(score_blue - score_orange) >= mercy_diff
                reached = first_to > 0 and max(score_blue, score_orange) >= first_to
                if (mercy or reached) and phase in (
                    flat.MatchPhase.Active, flat.MatchPhase.Kickoff, flat.MatchPhase.GoalScored,
                ):
                    logger.info("%s: %d-%d", "Mercy" if mercy else f"First to {first_to}",
                                score_blue, score_orange)
                    result.mercy = mercy
                    result.stopped = True
                    result.score_blue = score_blue
                    result.score_orange = score_orange
                    result.winner = "blue" if score_blue > score_orange else "orange"
                    try:
                        manager.stop_match()
                    except Exception:
                        pass
                    loop.call_soon_threadsafe(game_finished.set)
                    return

                overlay_phase = _PHASE_MAP.get(phase, "")
                if overlay_phase and overlay_phase != last_phase:
                    last_phase = overlay_phase
                    if on_phase:
                        loop.call_soon_threadsafe(on_phase, overlay_phase, score_blue, score_orange)

                if phase == flat.MatchPhase.Ended:
                    result.score_blue = score_blue
                    result.score_orange = score_orange
                    if score_blue > score_orange:
                        result.winner = "blue"
                    elif score_orange > score_blue:
                        result.winner = "orange"
                    else:
                        result.winner = "draw"
                    loop.call_soon_threadsafe(game_finished.set)
                    return
                time.sleep(0.1)
        except Exception:
            logger.exception("Error in match thread")
            result.winner = "draw"
            loop.call_soon_threadsafe(game_finished.set)

    task = loop.run_in_executor(None, _run)
    await game_finished.wait()
    try:
        await asyncio.wait_for(task, timeout=15)
    except asyncio.TimeoutError:
        pass
    return result


# ── Main orchestration ───────────────────────────────────────────────

SERIES_MODES = [
    ("1v1", 1),
    ("3v3", 3),
    ("2v2", 2),
]

# Seconds on each screen.  The 24/7 stream shows the pre-game screen for 15 s,
# lets the game celebrate for 5 s and shows the scoreboard for 15 s; a cast
# showdown leaves more room to talk.  The pre-game screen stays up while the
# map loads, until the kickoff countdown.
TIMINGS = {
    "opening": 180,        # countdown to the matchup screen (which waits to be started)
    "series_intro": 30,
    "pregame": 30,
    "celebration": 8,      # the in-game "WINNER", with the bots' badges
    "scorecard": 40,       # the post-game scoreboard with the series score
    "series_result": 45,
}
# A lead of this many goals ends a game (not in a dry run, whose games end at
# the first goal)
MERCY_GOAL_DIFF = 10

QUICK_TIMINGS = {
    "opening": 10, "matchup": 5, "series_intro": 5, "pregame": 5,
    "celebration": 4, "scorecard": 8, "series_result": 5,
}


async def run_showdown(bot_a: BotInfo, bot_b: BotInfo, port: int, quick: bool = False,
                       resume: dict[str, tuple[int, int]] | None = None,
                       skip_opening: bool = False,
                       launcher: flat.Launcher = flat.Launcher.Epic,
                       best_of: int | None = None, first_to: int = 0,
                       opening_seconds: float | None = None) -> None:
    """Run the showdown.  *best_of*, *first_to* (stop each game when a team
    reaches that many goals) and *opening_seconds* are for rehearsals."""
    # Quick mode (a dry run): one game per mode, each ending at the first
    # goal, short delays, and exit shortly after the final screen
    best_of = best_of or (1 if quick else 7)
    t = dict(QUICK_TIMINGS if quick else TIMINGS)
    if opening_seconds is not None:
        t["opening"] = opening_seconds

    if quick:
        logger.info("⚡ Quick mode: Bo%d series, short delays", best_of)

    resume = resume or {}

    state = ShowdownState()
    state.bot_a = _bot_dict(bot_a)
    state.bot_b = _bot_dict(bot_b)
    for mode, _ in SERIES_MODES:
        state.series_states[mode] = asdict(SeriesState(mode=mode, best_of=best_of))

    # Starting the showdown from the matchup screen: Enter in this console,
    # or Start on the control page
    start_requested = asyncio.Event()

    def _request_start() -> bool:
        if state.phase != "matchup" or start_requested.is_set():
            return False
        start_requested.set()
        return True

    # Start overlay server
    app = create_showdown_app(state, on_start=_request_start)
    # Open overlay connections (event streams) hold a shutdown up for at most 3 s
    server_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                timeout_graceful_shutdown=3)
    server = uvicorn.Server(server_cfg)
    server_task = asyncio.create_task(server.serve())
    logger.info("Showdown overlay at http://127.0.0.1:%d", port)

    # The 24/7 overlay for the games, shown in an iframe on the next port
    game_overlay = GameOverlay(bot_a, bot_b)
    game_server = uvicorn.Server(uvicorn.Config(
        create_overlay_app(game_overlay.state), host="127.0.0.1", port=port + 1,
        log_level="warning", timeout_graceful_shutdown=3,
    ))
    game_server_task = asyncio.create_task(game_server.serve())

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    def _console_start() -> None:
        if _request_start():
            logger.info("Starting the showdown")
        elif state.phase != "matchup":
            logger.info("Enter starts the showdown from the matchup screen (now on: %s)", state.phase)

    def _read_console() -> None:
        for _ in sys.stdin:
            loop.call_soon_threadsafe(_console_start)

    if sys.stdin is not None and sys.stdin.isatty():
        threading.Thread(target=_read_console, daemon=True).start()

    manager = MatchManager()

    # The Stats API feeds the game overlay's live stats and the score card,
    # and hides the in-game HUD (when it connects, when a match is created
    # and at every kickoff countdown)
    stats_client = StatsApiClient(
        port=49123,
        on_update=lambda: game_overlay.state.update_live_stats(stats_client.live_stats),
    )
    stats_task = asyncio.create_task(stats_client.run())

    async def _cover(phase: str) -> None:
        """Show a full-screen showdown screen, then clear the game overlay
        under it (once the screen has faded in, so the game never shows
        through)."""
        state.phase = phase
        state.bump()
        await _sleep(1.0, stop)
        game_overlay.hide()

    def _series_line(series: SeriesState) -> str:
        return f"{bot_a.name} {series.wins_a} – {series.wins_b} {bot_b.name}"

    try:
        # ── Opening screen ───────────────────────────────────────────
        if not skip_opening and not resume:
            state.phase = "idle"
            state.countdown_end = time.time() + t["opening"]
            state.bump()
            await _sleep(t["opening"], stop)

            # ── Matchup: up until the showdown is started ────────────
            state.phase = "matchup"
            state.bump()
            if quick:
                await _sleep(t["matchup"], stop)  # a dry run starts itself
            else:
                logger.info("Matchup screen up. Start the showdown with Enter here, "
                            "or Start on http://127.0.0.1:%d/control", port)
                await _wait_any(start_requested, stop)

        for mode, team_size in SERIES_MODES:
            if stop.is_set():
                break

            series = SeriesState(mode=mode, team_size=team_size, in_progress=True, best_of=best_of)

            # Apply resume scores if provided
            if mode in resume:
                ra, rb = resume[mode]
                series.wins_a = ra
                series.wins_b = rb
                series.current_game = ra + rb
                logger.info("Resuming %s at %d-%d", mode, ra, rb)
                # If this series is already decided, mark it and skip
                if ra >= series.wins_needed:
                    series.series_winner = "a"
                    state.overall_wins_a += 1
                    series.in_progress = False
                    state.series_states[mode] = asdict(series)
                    state.current_series = mode
                    logger.info("  %s already won by %s (%d-%d)", mode, bot_a.name, ra, rb)
                    continue
                elif rb >= series.wins_needed:
                    series.series_winner = "b"
                    state.overall_wins_b += 1
                    series.in_progress = False
                    state.series_states[mode] = asdict(series)
                    state.current_series = mode
                    logger.info("  %s already won by %s (%d-%d)", mode, bot_b.name, ra, rb)
                    continue

            # ── Series intro ─────────────────────────────────────────
            state.current_series = mode
            state.series_states[mode] = asdict(series)
            logger.info("=" * 60)
            logger.info("SERIES: %s (Best of %d)", mode, series.best_of)
            await _cover("series_intro")
            await _sleep(t["series_intro"] - 1, stop)
            if stop.is_set():
                break

            used_maps: list[str] = []

            while series.wins_a < series.wins_needed and series.wins_b < series.wins_needed:
                if stop.is_set():
                    break
                series.current_game = len(series.games) + 1

                # Bot A is always blue, bot B is always orange
                a_is_blue = True
                state.a_is_blue = True

                # Pick map (avoid repeat)
                candidates = [m for m in STANDARD_MAPS if m not in used_maps[-2:]] or STANDARD_MAPS
                chosen_map = random.choice(candidates)
                used_maps.append(chosen_map)
                state.map_name = format_map_name(chosen_map)

                # ── Pregame ──────────────────────────────────────────
                state.score_blue = 0
                state.score_orange = 0
                state.series_states[mode] = asdict(series)
                logger.info(
                    "  Game %d: %s (blue) vs %s (orange) on %s",
                    series.current_game,
                    bot_a.name if a_is_blue else bot_b.name,
                    bot_b.name if a_is_blue else bot_a.name,
                    format_map_name(chosen_map),
                )
                await _cover("pregame")
                game_overlay.new_game(mode, team_size, series.current_game,
                                      state.map_name, a_is_blue, _series_line(series))
                stats_client.reset()
                await _sleep(t["pregame"] - 1, stop)
                if stop.is_set():
                    break

                # ── Play ─────────────────────────────────────────────
                # The pre-game screen stays up while the map loads, until
                # the game's first phase (the kickoff countdown)
                def _on_phase(phase, sb, so):
                    state.phase = "live"
                    state.score_blue = sb
                    state.score_orange = so
                    state.bump()
                    game_overlay.set_phase(phase, sb, so)

                game_result = await run_game(
                    manager, bot_a, bot_b, team_size, chosen_map, a_is_blue,
                    on_phase=_on_phase, first_to_one=quick, launcher=launcher,
                    stats_client=stats_client, mercy_diff=0 if quick else MERCY_GOAL_DIFF,
                    first_to=first_to,
                )
                # The players' stats as the game ended, for the score card
                postgame_stats = _postgame_stats(stats_client, game_overlay.stats_keys())

                # Determine who won in terms of A/B
                if game_result.winner == "draw":
                    logger.info("  Draw — replaying game")
                    continue

                if (game_result.winner == "blue" and a_is_blue) or \
                   (game_result.winner == "orange" and not a_is_blue):
                    game_winner_ab = "a"
                    series.wins_a += 1
                else:
                    game_winner_ab = "b"
                    series.wins_b += 1

                game_result_dict = asdict(game_result)
                game_result_dict["winner_ab"] = game_winner_ab
                series.games.append(game_result)

                logger.info(
                    "  Result: %d-%d → %s wins (series: %d-%d)%s",
                    game_result.score_blue, game_result.score_orange,
                    bot_a.name if game_winner_ab == "a" else bot_b.name,
                    series.wins_a, series.wins_b,
                    " (mercy rule)" if game_result.mercy else "",
                )

                # ── Postgame: the game's celebration, then the score card
                state.phase = "postgame"
                state.score_blue = game_result.score_blue
                state.score_orange = game_result.score_orange
                state.series_states[mode] = asdict(series)
                state.bump()
                game_overlay.game_over(game_result, _series_line(series))
                if game_result.stopped:
                    # Stopped, so there's no in-game celebration: straight to the score card
                    if game_result.mercy:
                        game_overlay.match.match_label = f"Game {series.current_game} · Mercy rule"
                else:
                    await _sleep(t["celebration"], stop)

                game_overlay.show_scoreboard(postgame_stats)
                state.phase = "scorecard"
                state.bump()
                await _sleep(t["scorecard"], stop)

            # ── Series result ────────────────────────────────────────
            if series.wins_a >= series.wins_needed:
                series.series_winner = "a"
                state.overall_wins_a += 1
            elif series.wins_b >= series.wins_needed:
                series.series_winner = "b"
                state.overall_wins_b += 1

            series.in_progress = False
            state.series_states[mode] = asdict(series)
            await _cover("series_result")
            logger.info(
                "  Series %s winner: %s (%d-%d). Overall: %d-%d",
                mode,
                bot_a.name if series.series_winner == "a" else bot_b.name,
                series.wins_a, series.wins_b,
                state.overall_wins_a, state.overall_wins_b,
            )
            await _sleep(t["series_result"] - 1, stop)

        # ── Final result ─────────────────────────────────────────────
        if state.overall_wins_a >= 2:
            state.showdown_winner = "a"
        elif state.overall_wins_b >= 2:
            state.showdown_winner = "b"
        await _cover("final_result")
        winner_bot = bot_a if state.showdown_winner == "a" else bot_b
        logger.info("=" * 60)
        logger.info("🏆 MASTER CHEF: %s (with %s)", winner_bot.author, winner_bot.name)
        logger.info("=" * 60)

        # Keep final screen up until manually stopped (a dry run ends itself)
        if quick:
            await _sleep(10, stop)
        else:
            await stop.wait()

    except Exception:
        logger.exception("Fatal error in showdown")
    finally:
        # Should anything hold the process up once it's done, print every
        # thread's stack (to see what) and exit
        faulthandler.dump_traceback_later(30, exit=True)
        stats_client.stop()
        stats_task.cancel()
        try:
            manager.shut_down()
        except Exception:
            pass
        server.should_exit = True
        game_server.should_exit = True
        await server_task
        await game_server_task
        logger.info("Showdown shut down")


async def _wait_any(*events: asyncio.Event) -> None:
    """Wait until any of *events* is set."""
    waits = [asyncio.create_task(e.wait()) for e in events]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for w in waits:
            w.cancel()


async def _sleep(seconds: float, stop: asyncio.Event):
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


# ── Showdown overlay HTML ────────────────────────────────────────────

SHOWDOWN_HTML = r"""<!DOCTYPE html>
<html lang="en" class="theme-showdown">
<head>
<meta charset="UTF-8">
<title>Master Chef Showdown</title>
<link rel="stylesheet" href="/static/styles.css?v=showdown">
<link rel="stylesheet" href="/static/theme-showdown.css">
<style>
body {
    background: transparent;
    font-family: 'Poppins', sans-serif;
    color: #f0f0f0;
    width: 1920px;
    height: 1080px;
    overflow: hidden;
    margin: 0;
}
#overlay {
    width: 1920px;
    height: 1080px;
    position: relative;
}
.sd-layer {
    position: absolute;
    inset: 0;
    display: none;
    align-items: center;
    justify-content: center;
    transition: opacity 0.4s ease;
    opacity: 0;
}
.sd-layer.active {
    display: flex;
    opacity: 1;
}

/* Full-screen showdown screens */
.sd-opening, .sd-matchup, .sd-series-intro, .sd-pregame, .sd-series-result, .sd-final {
    background: var(--sd-screen-bg);
}

/* ── Idle / Opening ─────────────────────── */
.sd-opening {
    flex-direction: column;
    gap: 24px;
}
.sd-opening-vs {
    font-size: 30px;
    font-weight: 600;
    letter-spacing: 1px;
}
.sd-opening-vs .vs { color: var(--text-dim); font-weight: 400; margin: 0 14px; }

/* ── Matchup (until the showdown is started) ── */
.sd-matchup {
    flex-direction: column;
    gap: 36px;
}
.sd-title.small { font-size: 34px; letter-spacing: 6px; }
.sd-mu-cards {
    display: flex;
    align-items: stretch;
    gap: 48px;
}
.sd-mu-card {
    width: 600px;
    display: flex;
    flex-direction: column;
    align-items: center;
    text-align: center;
    padding: 32px 36px 28px;
    background: var(--sd-panel);
    border: 1px solid var(--sd-rim);
    border-radius: 20px;
}
.sd-mu-card.blue   { border-top: 4px solid var(--blue); }
.sd-mu-card.orange { border-top: 4px solid var(--orange); }
.sd-mu-logo {
    width: 150px;
    height: 150px;
    border-radius: 18px;
    object-fit: contain;
    margin-bottom: 16px;
}
.sd-mu-name { font-size: 46px; font-weight: 700; line-height: 1.1; }
.sd-mu-card.blue .sd-mu-name   { color: #60a5fa; }
.sd-mu-card.orange .sd-mu-name { color: #fb923c; }
.sd-mu-author { font-size: 19px; color: var(--accent-light); margin-top: 6px; }
.sd-mu-desc {
    font-size: 17px;
    color: var(--text);
    line-height: 1.5;
    margin-top: 18px;
}
.sd-mu-fact {
    font-size: 15px;
    color: var(--text-dim);
    font-style: italic;
    margin-top: auto;
    padding-top: 16px;
}
.sd-mu-vs {
    align-self: center;
    font-family: 'Orbitron', sans-serif;
    font-size: 44px;
    color: var(--accent);
    opacity: 0.8;
}
.sd-mu-format { display: flex; gap: 20px; }
.sd-mu-series {
    width: 200px;
    padding: 14px 0;
    text-align: center;
    background: var(--sd-panel);
    border: 1px solid var(--sd-rim);
    border-radius: 14px;
}
.sd-mu-series-num { font-size: 12px; color: var(--text-dim); letter-spacing: 3px; }
.sd-mu-series-mode {
    font-family: 'Orbitron', sans-serif;
    font-size: 34px;
    color: var(--accent);
    margin: 2px 0;
}
.sd-mu-series-bo { font-size: 13px; color: var(--text-dim); }
.sd-mu-crown { font-size: 20px; color: var(--text-dim); }
.sd-title {
    font-family: 'Orbitron', sans-serif;
    font-size: 52px;
    color: var(--accent);
    letter-spacing: 8px;
    text-transform: uppercase;
    text-shadow: 0 0 30px var(--sd-glow);
}
.sd-subtitle {
    font-size: 22px;
    color: var(--text-dim);
    letter-spacing: 2px;
}
.sd-vs-block {
    display: flex;
    align-items: center;
    gap: 60px;
    margin-top: 20px;
}
.sd-bot-card {
    text-align: center;
    max-width: 400px;
}
.sd-bot-logo {
    width: 120px;
    height: 120px;
    border-radius: 16px;
    object-fit: contain;
    background: rgba(255,255,255,0.05);
    margin: 0 auto 12px;
}
.sd-bot-name {
    font-size: 32px;
    font-weight: 700;
}
.sd-bot-author {
    font-size: 14px;
    color: var(--text-dim);
}
.sd-bot-desc {
    font-size: 14px;
    color: var(--text-dim);
    margin-top: 8px;
    line-height: 1.4;
}
.sd-vs-text {
    font-family: 'Orbitron', sans-serif;
    font-size: 40px;
    color: var(--text-dim);
    opacity: 0.5;
}
.sd-format {
    font-size: 16px;
    color: var(--text-dim);
    margin-top: 20px;
    text-align: center;
    line-height: 1.6;
}
.sd-countdown {
    font-family: 'Orbitron', sans-serif;
    font-size: 44px;
    color: var(--accent-light);
    margin-top: 28px;
    letter-spacing: 4px;
}

/* ── Series Intro ───────────────────────── */
.sd-series-intro {
    flex-direction: column;
    gap: 24px;
}
.sd-series-mode {
    font-family: 'Orbitron', sans-serif;
    font-size: 60px;
    color: var(--accent);
    letter-spacing: 8px;
}
.sd-series-label {
    font-size: 24px;
    color: var(--text-dim);
    letter-spacing: 3px;
}
.sd-overall-score {
    font-family: 'Orbitron', sans-serif;
    font-size: 36px;
    margin-top: 12px;
}
.sd-overall-a { color: var(--blue); }
.sd-overall-b { color: var(--orange); }

/* ── Pregame ────────────────────────────── */
.sd-pregame {
    flex-direction: column;
    padding: 40px 80px;
}
.sd-pre-header {
    text-align: center;
    margin-bottom: 20px;
}
.sd-pre-mode {
    font-family: 'Orbitron', sans-serif;
    font-size: 28px;
    color: var(--accent);
    letter-spacing: 4px;
}
.sd-pre-map { font-size: 14px; color: var(--text-dim); margin-top: 4px; }
.sd-pre-game-num { font-size: 13px; color: var(--text-dim); }
.sd-pre-teams {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 48px;
    flex: 1;
}
.sd-pre-side {
    text-align: center;
    max-width: 500px;
}
.sd-pre-side-label {
    font-family: 'Orbitron', sans-serif;
    font-size: 14px;
    letter-spacing: 4px;
    margin-bottom: 12px;
}
.sd-pre-side.blue .sd-pre-side-label { color: var(--blue); }
.sd-pre-side.orange .sd-pre-side-label { color: var(--orange); }
.sd-pre-bot-logo {
    width: 96px;
    height: 96px;
    border-radius: 12px;
    object-fit: contain;
    background: rgba(255,255,255,0.05);
    margin: 0 auto 8px;
}
.sd-pre-bot-name { font-size: 28px; font-weight: 700; }
.sd-pre-vs {
    font-family: 'Orbitron', sans-serif;
    font-size: 28px;
    color: var(--text-dim);
    opacity: 0.5;
}
.sd-series-score-bar {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 16px;
    margin-top: 20px;
}
.sd-score-dot {
    width: 20px; height: 20px;
    border-radius: 50%;
    background: rgba(255,255,255,0.1);
    border: 2px solid rgba(255,255,255,0.2);
}
.sd-score-dot.won-a { background: var(--blue); border-color: var(--blue); }
.sd-score-dot.won-b { background: var(--orange); border-color: var(--orange); }

/* ── The 24/7 overlay for the games (live, scoreboard) ── */
#game-overlay {
    position: absolute;
    inset: 0;
    width: 1920px;
    height: 1080px;
    border: 0;
    background: transparent;
}
.sd-layer { z-index: 1; }

/* ── Score card: the series under the 24/7 scoreboard ── */
.sd-scorecard {
    align-items: flex-end;
    justify-content: center;
    padding-bottom: 56px;
    pointer-events: none;
}
.sd-sc-strip {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    background: var(--sd-panel);
    border: 1px solid var(--sd-rim);
    border-radius: 16px;
    padding: 14px 40px;
}
.sd-sc-label {
    font-family: 'Orbitron', sans-serif;
    font-size: 13px;
    color: var(--accent-light);
    letter-spacing: 3px;
}
.sd-sc-row {
    display: flex;
    align-items: center;
    gap: 16px;
    font-size: 22px;
    font-weight: 600;
}
.sd-sc-num {
    font-family: 'Orbitron', sans-serif;
    font-size: 28px;
    color: #f0f0f0;
    min-width: 28px;
    text-align: center;
}
.sd-sc-dots { display: flex; gap: 8px; }
.sd-sc-note {
    font-size: 15px;
    color: var(--gold);
    letter-spacing: 1px;
}

/* ── Series result ──────────────────────── */
.sd-series-result {
    flex-direction: column;
    gap: 20px;
}
.sd-result-winner {
    font-family: 'Orbitron', sans-serif;
    font-size: 42px;
    color: var(--gold);
}
.sd-result-score {
    font-size: 24px;
    color: var(--text-dim);
}

/* ── Final result ───────────────────────── */
.sd-final {
    flex-direction: column;
    gap: 24px;
}
.sd-crown { font-size: 80px; }
.sd-final-title {
    font-family: 'Orbitron', sans-serif;
    font-size: 48px;
    color: var(--gold);
    letter-spacing: 6px;
    text-shadow: 0 0 30px rgba(251, 191, 36, 0.4);
}
.sd-final-name {
    font-size: 36px;
    font-weight: 700;
}
.sd-final-scores {
    display: flex;
    gap: 40px;
    margin-top: 12px;
}
.sd-final-series-score {
    text-align: center;
}
.sd-final-series-mode {
    font-family: 'Orbitron', sans-serif;
    font-size: 14px;
    color: var(--accent-light);
    letter-spacing: 2px;
}
.sd-final-series-val {
    font-size: 22px;
    margin-top: 4px;
}
</style>
</head>
<body>
<div id="overlay">
    <iframe id="game-overlay" title="game overlay"></iframe>
    <div id="layer-idle" class="sd-layer sd-opening"></div>
    <div id="layer-matchup" class="sd-layer sd-matchup"></div>
    <div id="layer-series_intro" class="sd-layer sd-series-intro"></div>
    <div id="layer-pregame" class="sd-layer sd-pregame"></div>
    <div id="layer-scorecard" class="sd-layer sd-scorecard"></div>
    <div id="layer-series_result" class="sd-layer sd-series-result"></div>
    <div id="layer-final_result" class="sd-layer sd-final"></div>
</div>
<script src="/static/overlay.js?v=showdown"></script>
<script>
const FADE = 300;
let _curPhase = null;

function escHtml(s) {
    const d = document.createElement("div");
    d.textContent = s || "";
    return d.innerHTML;
}

function logoUrl(side) { return `/api/logo/${side}`; }

function _allLayers() {
    return [
        document.getElementById("layer-idle"),
        document.getElementById("layer-matchup"),
        document.getElementById("layer-series_intro"),
        document.getElementById("layer-pregame"),
        document.getElementById("layer-scorecard"),
        document.getElementById("layer-series_result"),
        document.getElementById("layer-final_result"),
    ];
}

function _hide(el) {
    el.style.opacity = "0";
    el.style.display = "none";
    el.style.zIndex = "";
    el.classList.remove("active");
}

function _hideAll(except) {
    for (const el of _allLayers()) {
        if (el !== except) _hide(el);
    }
}

// The opaque full-screen screens.  Going from one to another crossfades: the
// new screen shows at once underneath while the old one fades out on top, so
// the game never shows through (as on the 24/7 stream).
const FULL_SCREEN = new Set(["idle", "matchup", "series_intro", "pregame", "series_result", "final_result"]);
let _fadingOut = null;  // the old screen of a crossfade, until the new one shows

function _show(el, display) {
    display = display || "flex";
    const old = _fadingOut;
    _fadingOut = null;
    if (old && old !== el) {
        el.style.transition = "none";
        el.style.display = display;
        el.style.opacity = "1";
        el.style.zIndex = "1";
        el.classList.add("active");
        old.style.zIndex = "2";
        void el.offsetHeight;
        el.style.transition = "";
        old.style.opacity = "0";
        setTimeout(() => {
            if (old !== _currentLayer()) _hide(old);
            el.style.zIndex = "";
        }, FADE + 150);
        return;
    }
    el.style.display = display;
    void el.offsetHeight;
    el.style.opacity = "1";
    el.classList.add("active");
}

function _layerFor(group) {
    return document.getElementById("layer-" + group);  // null for the games
}

function _currentLayer() { return _layerFor(_curPhase); }

// The games themselves show the 24/7 overlay (in the iframe) only
function phaseGroup(p) {
    if (p === "countdown" || p === "live" || p === "replay" || p === "postgame") return "game";
    return p;
}

// The 24/7 overlay is served on the next port
document.getElementById("game-overlay").src =
    `${location.protocol}//${location.hostname}:${Number(location.port) + 1}/?theme=showdown`;

// Series score dots: filled for each game won, of the wins needed
function scoreDots(wins, needed, cls) {
    let html = "";
    for (let i = 0; i < needed; i++) html += `<div class="sd-score-dot ${i < wins ? cls : ''}"></div>`;
    return html;
}

window.renderState = function(state) {
    const pg = phaseGroup(state.phase);
    const a = state.bot_a;
    const b = state.bot_b;
    const curSeries = state.series_states[state.current_series] || {};

    if (pg !== _curPhase) {
        const oldEl = _layerFor(_curPhase);
        const crossfade = oldEl && FULL_SCREEN.has(_curPhase) && FULL_SCREEN.has(pg);
        _fadingOut = crossfade ? oldEl : null;
        _hideAll(_fadingOut);
        _curPhase = pg;
    }

    if (pg === "idle") {
        const el = document.getElementById("layer-idle");
        // Countdown timer
        let countdownHtml = "";
        if (state.countdown_end > 0) {
            countdownHtml = `<div id="sd-countdown" class="sd-countdown"></div>
                <div class="sd-subtitle" style="letter-spacing:6px;">STARTING SOON</div>`;
        }
        el.innerHTML = `
            <img class="sd-bot-logo" src="/static/rlgym.png" alt="" style="width:72px;height:72px;background:none;">
            <div class="sd-title">MASTER CHEF SHOWDOWN</div>
            <div class="sd-opening-vs">
                <span style="color:#60a5fa;">${escHtml(a.name)}</span><span class="vs">vs</span><span style="color:#fb923c;">${escHtml(b.name)}</span>
            </div>
            ${countdownHtml}`;
        _show(el);
        // Start countdown ticker
        if (state.countdown_end > 0) _startCountdown(state.countdown_end);

    } else if (pg === "matchup") {
        // Up while the casters introduce the match, until it's started
        const el = document.getElementById("layer-matchup");
        const card = (bot, side, team) => `
            <div class="sd-mu-card ${team}">
                ${bot.logo_path ? `<img class="sd-mu-logo" src="${logoUrl(side)}" alt="">` : ""}
                <div class="sd-mu-name">${escHtml(bot.name)}</div>
                ${bot.author ? `<div class="sd-mu-author">by ${escHtml(bot.author)}</div>` : ""}
                ${bot.description ? `<div class="sd-mu-desc">${escHtml(bot.description)}</div>` : ""}
                ${bot.fun_fact ? `<div class="sd-mu-fact">${escHtml(bot.fun_fact)}</div>` : ""}
            </div>`;
        const bestOf = curSeries.best_of || 7;
        const series = state.series_order.map((mode, i) => `
            <div class="sd-mu-series">
                <div class="sd-mu-series-num">SERIES ${i + 1}</div>
                <div class="sd-mu-series-mode">${escHtml(mode.toUpperCase())}</div>
                <div class="sd-mu-series-bo">Best of ${bestOf}</div>
            </div>`).join("");
        el.innerHTML = `
            <div class="sd-title small">MASTER CHEF SHOWDOWN</div>
            <div class="sd-mu-cards">
                ${card(a, "a", "blue")}
                <div class="sd-mu-vs">VS</div>
                ${card(b, "b", "orange")}
            </div>
            <div class="sd-mu-format">${series}</div>
            <div class="sd-mu-crown">First to win 2 series crowns their maker <span style="color:var(--accent-light);">Master Chef</span> 👨‍🍳</div>`;
        _show(el);

    } else if (pg === "series_intro") {
        const el = document.getElementById("layer-series_intro");
        const modeLabel = state.current_series.toUpperCase();
        const seriesIdx = state.series_order.indexOf(state.current_series) + 1;
        el.innerHTML = `
            <img src="/static/rlgym.png" alt="" style="width:48px;height:48px;opacity:0.7;">
            <div class="sd-series-label">SERIES ${seriesIdx} OF 3</div>
            <div class="sd-series-mode">${escHtml(modeLabel)}</div>
            <div class="sd-series-label">BEST OF ${curSeries.best_of || 7}</div>
            <div class="sd-overall-score">
                <span class="sd-overall-a">${escHtml(a.name)}</span>
                <span style="color:var(--text-dim);"> ${state.overall_wins_a} - ${state.overall_wins_b} </span>
                <span class="sd-overall-b">${escHtml(b.name)}</span>
            </div>`;
        _show(el);

    } else if (pg === "pregame") {
        const el = document.getElementById("layer-pregame");
        const aIsBlue = state.a_is_blue;
        const blueBot = aIsBlue ? a : b;
        const orangeBot = aIsBlue ? b : a;
        const blueSide = aIsBlue ? "a" : "b";
        const orangeSide = aIsBlue ? "b" : "a";

        // Series score dots
        const wa = curSeries.wins_a || 0;
        const wb = curSeries.wins_b || 0;
        const winsNeeded = Math.floor((curSeries.best_of || 7) / 2) + 1;
        let dots = "";
        for (let i = 0; i < winsNeeded; i++) {
            dots += `<div class="sd-score-dot ${i < wa ? 'won-a' : ''}"></div>`;
        }
        dots += `<span style="font-size:14px;color:var(--text-dim);margin:0 4px;">—</span>`;
        for (let i = 0; i < winsNeeded; i++) {
            dots += `<div class="sd-score-dot ${i < wb ? 'won-b' : ''}"></div>`;
        }

        el.innerHTML = `
            <div class="sd-pre-header">
                <div class="sd-pre-mode">${escHtml(state.current_series.toUpperCase())} — GAME ${curSeries.current_game || 1}</div>
                <div class="sd-pre-map">${escHtml(state.map_name)}</div>
            </div>
            <div class="sd-pre-teams">
                <div class="sd-pre-side blue">
                    <div class="sd-pre-side-label">BLUE</div>
                    ${blueBot.logo_path ? `<img class="sd-pre-bot-logo" src="${logoUrl(blueSide)}" alt="">` : ""}
                    <div class="sd-pre-bot-name">${escHtml(blueBot.name)}</div>
                </div>
                <div class="sd-pre-vs">VS</div>
                <div class="sd-pre-side orange">
                    <div class="sd-pre-side-label">ORANGE</div>
                    ${orangeBot.logo_path ? `<img class="sd-pre-bot-logo" src="${logoUrl(orangeSide)}" alt="">` : ""}
                    <div class="sd-pre-bot-name">${escHtml(orangeBot.name)}</div>
                </div>
            </div>
            <div class="sd-series-score-bar">${dots}</div>
            <div style="text-align:center;margin-top:12px;">
                <span style="color:var(--blue);">${escHtml(a.name)}</span>
                <span style="color:var(--text-dim);font-family:'Orbitron',sans-serif;font-size:20px;"> ${wa} - ${wb} </span>
                <span style="color:var(--orange);">${escHtml(b.name)}</span>
            </div>`;
        _show(el);

    } else if (pg === "scorecard") {
        // The series under the 24/7 scoreboard (which the iframe shows)
        const el = document.getElementById("layer-scorecard");
        const wa = curSeries.wins_a || 0;
        const wb = curSeries.wins_b || 0;
        const needed = Math.floor((curSeries.best_of || 7) / 2) + 1;
        const seriesIdx = state.series_order.indexOf(state.current_series) + 1;
        let note = "";
        if (wa >= needed || wb >= needed) {
            note = `${escHtml(wa >= needed ? a.name : b.name)} wins the ${escHtml(state.current_series)} series`;
        } else if (wa === needed - 1 || wb === needed - 1) {
            const both = wa === needed - 1 && wb === needed - 1;
            note = both ? "Next game decides the series"
                        : `Series point for ${escHtml(wa === needed - 1 ? a.name : b.name)}`;
        }
        el.innerHTML = `
            <div class="sd-sc-strip">
                <div class="sd-sc-label">${escHtml(state.current_series.toUpperCase())} SERIES · BEST OF ${curSeries.best_of || 7} · SERIES ${seriesIdx} OF 3</div>
                <div class="sd-sc-row">
                    <span style="color:var(--blue);">${escHtml(a.name)}</span>
                    <div class="sd-sc-dots">${scoreDots(wa, needed, "won-a")}</div>
                    <span class="sd-sc-num">${wa}</span>
                    <span style="color:var(--text-dim);">–</span>
                    <span class="sd-sc-num">${wb}</span>
                    <div class="sd-sc-dots">${scoreDots(wb, needed, "won-b")}</div>
                    <span style="color:var(--orange);">${escHtml(b.name)}</span>
                </div>
                ${note ? `<div class="sd-sc-note">${note}</div>` : ""}
            </div>`;
        _show(el);

    } else if (pg === "series_result") {
        const el = document.getElementById("layer-series_result");
        const wa = curSeries.wins_a || 0;
        const wb = curSeries.wins_b || 0;
        const winner = curSeries.series_winner === "a" ? a.name : b.name;
        el.innerHTML = `
            <div class="sd-pre-mode">${escHtml(state.current_series.toUpperCase())} SERIES</div>
            <div class="sd-result-winner">${escHtml(winner)} wins!</div>
            <div class="sd-result-score">${wa} - ${wb}</div>
            <div class="sd-overall-score" style="margin-top:24px;">
                <span style="font-size:16px;color:var(--text-dim);letter-spacing:2px;">OVERALL</span><br>
                <span class="sd-overall-a">${escHtml(a.name)}</span>
                <span style="color:var(--text-dim);"> ${state.overall_wins_a} - ${state.overall_wins_b} </span>
                <span class="sd-overall-b">${escHtml(b.name)}</span>
            </div>`;
        _show(el);

    } else if (pg === "final_result") {
        const el = document.getElementById("layer-final_result");
        const winner = state.showdown_winner === "a" ? a : b;
        // Build per-series scores
        let scoresHtml = "";
        for (const mode of state.series_order) {
            const s = state.series_states[mode] || {};
            if (!s.series_winner) continue;
            const wa = s.wins_a || 0;
            const wb = s.wins_b || 0;
            const sw = s.series_winner === "a" ? a.name : b.name;
            scoresHtml += `<div class="sd-final-series-score">
                <div class="sd-final-series-mode">${escHtml(mode.toUpperCase())}</div>
                <div class="sd-final-series-val">${wa} - ${wb}</div>
            </div>`;
        }
        el.innerHTML = `
            <div class="sd-crown">👨‍🍳</div>
            <div class="sd-final-title">MASTER CHEF</div>
            ${winner.logo_path ? `<img class="sd-bot-logo" src="${logoUrl(state.showdown_winner)}" alt="" style="width:100px;height:100px;">` : ""}
            <div class="sd-final-name">${escHtml(winner.author)}</div>
            <div style="font-size:16px;color:var(--text-dim);">with ${escHtml(winner.name)}</div>
            <div style="font-size:22px;margin-top:8px;">
                <span class="sd-overall-a">${state.overall_wins_a}</span>
                <span style="color:var(--text-dim);"> — </span>
                <span class="sd-overall-b">${state.overall_wins_b}</span>
                <span style="color:var(--text-dim);font-size:14px;"> series</span>
            </div>
            <div class="sd-final-scores">${scoresHtml}</div>`;
        _show(el);
    }
};

/* ── Utilities ─── */
let _countdownInterval = null;
function _startCountdown(endTimestamp) {
    if (_countdownInterval) clearInterval(_countdownInterval);
    function tick() {
        const el = document.getElementById("sd-countdown");
        if (!el) { clearInterval(_countdownInterval); return; }
        const remaining = Math.max(0, Math.ceil(endTimestamp - Date.now() / 1000));
        const m = Math.floor(remaining / 60);
        const s = remaining % 60;
        el.textContent = m + ":" + String(s).padStart(2, "0");
        if (remaining <= 0) {
            el.textContent = "";
            clearInterval(_countdownInterval);
        }
    }
    tick();
    _countdownInterval = setInterval(tick, 500);
}
</script>
</body>
</html>"""


# ── Control page (a browser tab or an OBS custom browser dock) ───────

CONTROL_HTML = r"""<!DOCTYPE html>
<html lang="en" class="theme-showdown">
<head>
<meta charset="UTF-8">
<title>Showdown control</title>
<link rel="stylesheet" href="/static/styles.css?v=showdown">
<link rel="stylesheet" href="/static/theme-showdown.css">
<style>
body { width: auto; height: auto; min-height: 100vh; overflow: auto;
       background: var(--bg); padding: 16px; font-size: 15px; }
h1 { font-family: 'Orbitron', sans-serif; font-size: 15px; letter-spacing: 3px; color: var(--accent); }
#phase { margin-top: 12px; font-size: 18px; font-weight: 600; }
#detail { margin-top: 4px; color: var(--text-dim); }
#start { margin-top: 16px; width: 100%; padding: 16px; font-size: 20px; font-weight: 700;
         font-family: 'Poppins', sans-serif; border: 0; border-radius: 10px; cursor: pointer;
         background: var(--accent); color: #1a1205; }
#start:disabled { background: #3a3326; color: #7d7462; cursor: default; }
#note { margin-top: 8px; font-size: 13px; color: var(--text-dim); }
</style>
</head>
<body>
<h1>MASTER CHEF SHOWDOWN</h1>
<div id="phase">Connecting…</div>
<div id="detail"></div>
<button id="start" disabled>Start the showdown</button>
<div id="note">Starts the first series from the matchup screen (the screen after the opening countdown).</div>
<script>
const PHASES = {
    idle: "Opening countdown", matchup: "Matchup: waiting for the start",
    series_intro: "Series intro", pregame: "Pre-game", countdown: "Kickoff countdown",
    live: "Playing", replay: "Replay", postgame: "Game over", scorecard: "Score card",
    series_result: "Series result", final_result: "Final result",
};
const btn = document.getElementById("start");
async function refresh() {
    try {
        const s = await (await fetch("/api/state")).json();
        document.getElementById("phase").textContent = PHASES[s.phase] || s.phase;
        const cur = s.series_states[s.current_series];
        document.getElementById("detail").textContent = cur && s.current_series
            ? `${s.current_series} series: ${s.bot_a.name} ${cur.wins_a} – ${cur.wins_b} ${s.bot_b.name}`
              + ` · series won ${s.overall_wins_a} – ${s.overall_wins_b}`
            : `${s.bot_a.name} vs ${s.bot_b.name}`;
        btn.disabled = s.phase !== "matchup";
    } catch (e) {
        document.getElementById("phase").textContent = "Not connected to the showdown";
        btn.disabled = true;
    }
}
btn.addEventListener("click", async () => {
    btn.disabled = true;
    await fetch("/api/start", {method: "POST"});
    refresh();
});
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>"""


# ── CLI ──────────────────────────────────────────────────────────────

async def run_preview(port: int, bot_a: BotInfo | None, bot_b: BotInfo | None) -> None:
    """Start the overlay with mock data and cycle through every phase."""
    a = bot_a or BotInfo(name="AlphaBot", author="Alice", description="A very smart bot that uses deep reinforcement learning.")
    b = bot_b or BotInfo(name="BetaBot", author="Bob", description="A classic rule-based bot with excellent mechanics.")

    state = ShowdownState()
    state.bot_a = _bot_dict(a)
    state.bot_b = _bot_dict(b)
    for mode, _ in SERIES_MODES:
        state.series_states[mode] = asdict(SeriesState(mode=mode))

    app = create_showdown_app(state)
    server_cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(server_cfg)
    server_task = asyncio.create_task(server.serve())
    logger.info("Preview overlay at http://127.0.0.1:%d — cycling through phases…", port)
    game_overlay = GameOverlay(a, b)
    game_server = uvicorn.Server(uvicorn.Config(
        create_overlay_app(game_overlay.state), host="127.0.0.1", port=port + 1,
        log_level="warning", timeout_graceful_shutdown=3,
    ))
    game_server_task = asyncio.create_task(game_server.serve())

    stop = asyncio.Event()

    try:
        while not stop.is_set():
            # 1. Opening
            state.phase = "idle"
            state.countdown_end = time.time() + 8
            state.bump()
            logger.info("Phase: idle (opening)")
            await _sleep(8, stop)

            state.phase = "matchup"
            state.bump()
            logger.info("Phase: matchup")
            await _sleep(8, stop)

            # 2. Series intro — 1v1
            state.current_series = "1v1"
            state.phase = "series_intro"
            state.bump()
            logger.info("Phase: series_intro (1v1)")
            await _sleep(6, stop)

            # 3. Pregame
            state.a_is_blue = True
            state.map_name = "DFH Stadium"
            ss = SeriesState(mode="1v1", team_size=1, current_game=1, in_progress=True)
            state.series_states["1v1"] = asdict(ss)
            state.phase = "pregame"
            state.score_blue = 0
            state.score_orange = 0
            state.bump()
            logger.info("Phase: pregame")
            ss.wins_a, ss.wins_b = 2, 1
            game_overlay.new_game("1v1", 1, 4, state.map_name, True,
                                  f"{a.name} 2 – 1 {b.name}")
            await _sleep(8, stop)

            # 4. Live (the 24/7 overlay; without the Stats API only the badges show)
            state.phase = "live"
            state.bump()
            game_overlay.set_phase("live", 2, 1)
            logger.info("Phase: live")
            await _sleep(6, stop)

            # 5. Postgame badges, then the score card
            ss.wins_a = 3
            state.series_states["1v1"] = asdict(ss)
            state.phase = "postgame"
            state.bump()
            game_overlay.game_over(GameResult(3, 1, "blue", state.map_name),
                                   f"{a.name} 3 – 1 {b.name}")
            logger.info("Phase: postgame")
            await _sleep(4, stop)
            game_overlay.show_scoreboard(_mock_postgame_stats(a.name, b.name))
            state.phase = "scorecard"
            state.bump()
            logger.info("Phase: scorecard")
            await _sleep(10, stop)

            # 6. Series result
            game_overlay.hide()
            ss.wins_a = 4
            ss.wins_b = 2
            ss.series_winner = "a"
            ss.in_progress = False
            state.series_states["1v1"] = asdict(ss)
            state.overall_wins_a = 1
            state.phase = "series_result"
            state.bump()
            logger.info("Phase: series_result")
            await _sleep(8, stop)

            # 7. Final result
            state.overall_wins_a = 2
            state.overall_wins_b = 1
            state.showdown_winner = "a"
            ss3 = SeriesState(mode="3v3", wins_a=2, wins_b=4, series_winner="b")
            ss2 = SeriesState(mode="2v2", wins_a=4, wins_b=3, series_winner="a")
            state.series_states["3v3"] = asdict(ss3)
            state.series_states["2v2"] = asdict(ss2)
            state.phase = "final_result"
            state.bump()
            logger.info("Phase: final_result")
            await _sleep(10, stop)

            # Reset for next loop
            state.overall_wins_a = 0
            state.overall_wins_b = 0
            state.showdown_winner = ""
            for mode, _ in SERIES_MODES:
                state.series_states[mode] = asdict(SeriesState(mode=mode))
            logger.info("Cycling again…")

    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        server.should_exit = True
        game_server.should_exit = True
        await server_task
        await game_server_task


def _mock_postgame_stats(name_a: str, name_b: str) -> dict:
    """Made-up post-game stats for the preview's score card."""
    def player(name, team, score, goals, shots, saves, touches):
        return {"name": name, "team_num": team, "score": score, "goals": goals,
                "shots": shots, "assists": 0, "saves": saves, "demos": 1,
                "touches": touches, "avg_boost": 41.2, "bpm": 512.0,
                "avg_speed": 1480.0, "pct_supersonic": 18.5, "pct_ground": 61.0,
                "pct_wall": 9.0, "pct_air": 30.0}
    return {"players": {f"0:{name_a}": player(name_a, 0, 612, 3, 6, 2, 41),
                        f"1:{name_b}": player(name_b, 1, 388, 1, 4, 3, 37)},
            "events": []}


def main():
    parser = argparse.ArgumentParser(description="Master Chef Showdown")
    parser.add_argument("bot_a", nargs="?", help="Path to bot A's .toml config")
    parser.add_argument("bot_b", nargs="?", help="Path to bot B's .toml config")
    parser.add_argument("--overlay-port", type=int, default=8090,
                        help="Port for the showdown overlay (default: 8090)")
    parser.add_argument("--preview", action="store_true",
                        help="Preview the overlay with mock data (no games launched)")
    parser.add_argument("--quick", action="store_true",
                        help="Dry run: one game per mode, each ending at the first goal, "
                             "short delays, exits after the final screen")
    parser.add_argument("--1v1", dest="score_1v1", metavar="A-B",
                        help="Resume 1v1 series at this score (e.g. 3-2)")
    parser.add_argument("--3v3", dest="score_3v3", metavar="A-B",
                        help="Resume 3v3 series at this score (e.g. 4-1)")
    parser.add_argument("--2v2", dest="score_2v2", metavar="A-B",
                        help="Resume 2v2 series at this score (e.g. 0-0)")
    parser.add_argument("--launcher", choices=["epic", "steam"], default="epic",
                        help="Which Rocket League install to start (default: epic)")
    parser.add_argument("--skip-opening", action="store_true",
                        help="Skip the opening countdown screen")
    # For rehearsals
    parser.add_argument("--best-of", type=int, metavar="N",
                        help="Rehearsal: best-of-N series (default: 7)")
    parser.add_argument("--first-to", type=int, default=0, metavar="N",
                        help="Rehearsal: stop each game when a team reaches N goals")
    parser.add_argument("--opening-seconds", type=float, metavar="S",
                        help="Length of the opening countdown (default: 180)")
    parser.add_argument("--start-at", metavar="HH:MM",
                        help="End the opening countdown at this time of day (e.g. 20:00)")
    args = parser.parse_args()

    bot_a = BotInfo.from_toml(Path(args.bot_a)) if args.bot_a else None
    bot_b = BotInfo.from_toml(Path(args.bot_b)) if args.bot_b else None

    if args.preview:
        logger.info("Starting overlay preview…")
        asyncio.run(run_preview(args.overlay_port, bot_a, bot_b))
    else:
        if not bot_a or not bot_b:
            parser.error("bot_a and bot_b are required (unless using --preview)")

        # Parse resume scores
        resume: dict[str, tuple[int, int]] = {}
        for mode_key, attr in [("1v1", "score_1v1"), ("3v3", "score_3v3"), ("2v2", "score_2v2")]:
            val = getattr(args, attr)
            if val:
                try:
                    a_w, b_w = val.split("-")
                    resume[mode_key] = (int(a_w), int(b_w))
                except ValueError:
                    parser.error(f"Invalid score format for --{mode_key}: '{val}' (expected A-B, e.g. 3-2)")

        opening_seconds = args.opening_seconds
        if args.start_at:
            try:
                at = datetime.datetime.strptime(args.start_at, "%H:%M").time()
            except ValueError:
                parser.error(f"Invalid time for --start-at: '{args.start_at}' (expected HH:MM, e.g. 20:00)")
            now = datetime.datetime.now()
            end = datetime.datetime.combine(now.date(), at)
            if end <= now:
                parser.error(f"--start-at {args.start_at} has already passed")
            opening_seconds = (end - now).total_seconds()
            logger.info("Opening countdown ends at %s (in %d:%02d)", args.start_at,
                        *divmod(int(opening_seconds), 60))

        logger.info("Master Chef Showdown: %s vs %s", bot_a.name, bot_b.name)
        launcher = flat.Launcher.Steam if args.launcher == "steam" else flat.Launcher.Epic
        asyncio.run(run_showdown(bot_a, bot_b, args.overlay_port, quick=args.quick,
                                 resume=resume, skip_opening=args.skip_opening,
                                 launcher=launcher, best_of=args.best_of,
                                 first_to=args.first_to,
                                 opening_seconds=opening_seconds))


if __name__ == "__main__":
    main()
