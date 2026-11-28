"""Application-level configuration."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from enum import Enum


class MatchMode(str, Enum):
    ONES = "1v1"
    TWOS = "2v2"
    THREES = "3v3"
    SOLO_TWOS = "solo_2v2"
    SOLO_THREES = "solo_3v3"

    @property
    def team_size(self) -> int:
        return {"1v1": 1, "2v2": 2, "3v3": 3, "solo_2v2": 2, "solo_3v3": 3}[self.value]

    @property
    def is_solo_queue(self) -> bool:
        return self.value.startswith("solo_")

    @property
    def display_name(self) -> str:
        labels = {
            "1v1": "1v1",
            "2v2": "2v2",
            "3v3": "3v3",
            "solo_2v2": "Solo Queue 2v2",
            "solo_3v3": "Solo Queue 3v3",
        }
        return labels[self.value]

    @property
    def min_bots_required(self) -> int:
        """Minimum distinct bots needed.

        All modes need at least 2 distinct bots — standard modes use one
        bot per team, and solo-queue rejects identical team compositions.
        """
        return 2


@dataclass
class BotSource:
    """A directory containing bot.toml files.

    *bots* lists relative paths to specific bot.toml files (or their parent
    directories — ``bot.toml`` is appended automatically).  If *bots* is
    empty **every** ``bot.toml`` found recursively under *path* is used.

    *exclude* lists relative paths (or simple ``fnmatch`` patterns) to skip.

    *rlbot_botpack* marks every bot from this source as part of the public
    RLBot botpack (playable locally by viewers); the overlay shows the
    RLBot icon next to them.
    """
    path: Path
    bots: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    rlbot_botpack: bool = False


@dataclass
class AnchoredRating:
    """A fixed mu/sigma for a bot that should never change.

    If *modes* is empty, the anchor applies to every mode.
    Otherwise it only applies to the listed modes (e.g. ["1v1", "2v2"]).
    """
    bot_name: str = ""
    mu: float = 25.0
    sigma: float = 8.333333333333334
    modes: list[str] = field(default_factory=list)


@dataclass
class BotOverride:
    """Per-bot overrides for metadata normally read from bot.toml.

    *tags* replaces ``[details].tags`` (same vocabulary: "1v1", "2v2",
    "3v3", "teamplay").  ``None`` keeps the bot.toml tags.
    """
    tags: list[str] | None = None


@dataclass
class AppConfig:
    bot_sources: list[BotSource] = field(default_factory=list)
    anchored_ratings: list[AnchoredRating] = field(default_factory=list)
    bot_overrides: dict[str, BotOverride] = field(default_factory=dict)  # bot name → override
    db_path: Path = field(default_factory=lambda: Path("data/rlgymstream.db"))
    overlay_host: str = "127.0.0.1"
    overlay_port: int = 8080
    mode_rotation: list[MatchMode] = field(
        default_factory=lambda: list(MatchMode)
    )
    post_match_delay: float = 15.0  # seconds to show full-screen scoreboard
    celebration_delay: float = 5.0  # seconds to wait for in-game celebration before showing scoreboard
    pre_match_delay: float = 15.0   # seconds to show pre-match screen
    leaderboard_delay: float = 15.0 # seconds to show leaderboard between matches
    sigma_priority_chance: float = 0.1  # chance to force highest-sigma bot into a match
    settled_botpack_weight: float = 1.0  # featured-bot weight factor for RLBot botpack bots at minimum sigma (1 = off)
    mercy_goal_diff: int = 8            # end match early if goal diff reaches this
    matchmaker_n_prior: float = 1.0     # Beta prior weight for h2h matchmaking (standard modes)
    matchmaker_temperature: float = 1.0 # exploration/exploitation dial (lower = greedier)
    solo_matchmaker_temperature: float = 0.25  # solo queue: lower = closer, less varied matchups
    solo_matchmaker_candidates: int = 3000     # solo queue: random matchups scored per pick
    default_mu: dict[str, float] = field(default_factory=lambda: {})   # mode → starting mu (fallback: 25.0)
    default_sigma: dict[str, float] = field(default_factory=lambda: {})  # mode → starting sigma (fallback: 25/3)
    twitch_channel: str = ""      # Twitch channel name to join (empty = chatbot disabled)
    twitch_client_id: str = ""    # Twitch application client ID
    twitch_client_secret: str = ""  # Twitch application client secret
    twitch_bot_id: str = ""       # Twitch user ID of the bot account
    twitch_owner_id: str = ""     # Twitch user ID of the channel owner
    match_request_cost: int = 0   # channel points for "Request a match" (0 = no reward)
    match_request_name: str = "Exhibition"  # mode label for requested matches ("" = "2v2", "1v2", ...)
    stats_api_port: int = 49123           # Psyonix Stats API websocket port
    stats_api_rate: int = 120              # recommended PacketSendRate in DefaultStatsAPI.ini (max 120)

    def get_default_mu(self, mode: str) -> float:
        """Return the starting mu for a mode, falling back to 25.0."""
        return self.default_mu.get(mode, 25.0)

    def get_default_sigma(self, mode: str) -> float:
        """Return the starting sigma for a mode, falling back to 25/3."""
        return self.default_sigma.get(mode, 8.333333333333334)

    @classmethod
    def from_toml(cls, path: Path | str = "rlgymstream.toml") -> "AppConfig":
        """Load configuration from a TOML file.

        Example rlgymstream.toml::

            overlay_port = 8080
            mode_rotation = ["1v1", "2v2", "3v3", "solo_2v2", "solo_3v3"]

            # Per-mode starting mu (or a single number for all modes)
            default_mu = {"1v1" = 35.0, "2v2" = 60.0}

            [[bot_sources]]
            path = "C:/repos/RLGymPack"
            bots = [
                "necto",                         # folder containing bot.toml
                "nexto/bot.toml",                # explicit path to bot.toml
                "Byte/bob_build/Byte",
                "ripple/v1.1",
            ]

            [[bot_sources]]
            path = "C:/repos/my-bots"
            # empty bots list → use every bot.toml found recursively
            exclude = ["broken_bot"]

            [[bot_sources]]
            path = "C:/Users/me/AppData/Local/RLBot5/bots/bob_build_x86_64-windows"
            bots = ["Nexto/bot.toml"]
            rlbot_botpack = true             # shown with the RLBot icon

            # Anchor a bot's rating so it never changes.
            # Other bots are still rated normally against it.
            [[anchored_ratings]]
            bot_name = "Nexto"
            mu = 30.5
            sigma = 3.0
            # modes = ["1v1", "2v2"]  # optional: only anchor these modes (default: all)

            # Override bot.toml metadata, keyed by bot name.
            [bot_overrides."Dice"]
            tags = ["1v1", "2v2"]            # replaces [details].tags

            # Standard-mode matchmaking uses Temperature-Controlled
            # Active Learning.  n_prior controls how much to trust the
            # OpenSkill prior; temperature controls exploration.
            matchmaker_n_prior = 1.0
            matchmaker_temperature = 1.0

            # Solo queue picks among random candidate matchups, weighted by
            # how much the result would teach the ratings.
            solo_matchmaker_temperature = 0.25
            solo_matchmaker_candidates = 3000
        """
        path = Path(path)
        cfg = cls()

        if path.exists():
            with open(path, "rb") as f:
                data = tomllib.load(f)

            if "db_path" in data:
                cfg.db_path = Path(data["db_path"])
            if "overlay_host" in data:
                cfg.overlay_host = data["overlay_host"]
            if "overlay_port" in data:
                cfg.overlay_port = int(data["overlay_port"])
            if "post_match_delay" in data:
                cfg.post_match_delay = float(data["post_match_delay"])
            if "celebration_delay" in data:
                cfg.celebration_delay = float(data["celebration_delay"])
            if "pre_match_delay" in data:
                cfg.pre_match_delay = float(data["pre_match_delay"])
            if "leaderboard_delay" in data:
                cfg.leaderboard_delay = float(data["leaderboard_delay"])
            if "sigma_priority_chance" in data:
                cfg.sigma_priority_chance = float(data["sigma_priority_chance"])
            if "settled_botpack_weight" in data:
                cfg.settled_botpack_weight = float(data["settled_botpack_weight"])
                if cfg.settled_botpack_weight < 0:
                    raise ValueError(f"settled_botpack_weight must be >= 0 (in {path})")
            if "mercy_goal_diff" in data:
                cfg.mercy_goal_diff = int(data["mercy_goal_diff"])
            if "matchmaker_n_prior" in data:
                cfg.matchmaker_n_prior = float(data["matchmaker_n_prior"])
            if "matchmaker_temperature" in data:
                cfg.matchmaker_temperature = float(data["matchmaker_temperature"])
            if "solo_matchmaker_temperature" in data:
                cfg.solo_matchmaker_temperature = float(data["solo_matchmaker_temperature"])
            if "solo_matchmaker_candidates" in data:
                cfg.solo_matchmaker_candidates = int(data["solo_matchmaker_candidates"])
            if "stats_api_port" in data:
                cfg.stats_api_port = int(data["stats_api_port"])
            if "stats_api_rate" in data:
                cfg.stats_api_rate = int(data["stats_api_rate"])
            if "default_mu" in data:
                val = data["default_mu"]
                if isinstance(val, dict):
                    cfg.default_mu = {k: float(v) for k, v in val.items()}
                else:
                    # Single value → apply to all modes
                    cfg.default_mu = {m.value: float(val) for m in MatchMode}
            if "default_sigma" in data:
                val = data["default_sigma"]
                if isinstance(val, dict):
                    cfg.default_sigma = {k: float(v) for k, v in val.items()}
                else:
                    cfg.default_sigma = {m.value: float(val) for m in MatchMode}
            if "mode_rotation" in data:
                cfg.mode_rotation = [MatchMode(m) for m in data["mode_rotation"]]
            else:
                cfg.mode_rotation = list(MatchMode)

            for src in data.get("bot_sources", []):
                if not os.path.exists(src["path"]):
                    raise FileNotFoundError(
                        f"bot_sources path does not exist: {src['path']} (in {path})"
                    )
                cfg.bot_sources.append(BotSource(
                    path=Path(src["path"]),
                    bots=src.get("bots", []),
                    exclude=src.get("exclude", []),
                    rlbot_botpack=bool(src.get("rlbot_botpack", False)),
                ))

            for anchor in data.get("anchored_ratings", []):
                cfg.anchored_ratings.append(AnchoredRating(
                    bot_name=anchor["bot_name"],
                    mu=float(anchor["mu"]),
                    sigma=float(anchor.get("sigma", 8.333333333333334)),
                    modes=anchor.get("modes", []),
                ))

            for bot_name, override in data.get("bot_overrides", {}).items():
                tags = override.get("tags")
                if tags is not None and not (
                    isinstance(tags, list) and all(isinstance(t, str) for t in tags)
                ):
                    raise ValueError(
                        f"bot_overrides.{bot_name}.tags must be a list of strings (in {path})"
                    )
                cfg.bot_overrides[bot_name] = BotOverride(tags=tags)

            # [twitch] section
            twitch = data.get("twitch", {})
            if twitch:
                cfg.twitch_channel = twitch.get("channel", "")
                cfg.twitch_client_id = twitch.get("client_id", "")
                cfg.twitch_client_secret = twitch.get("client_secret", "")
                cfg.twitch_bot_id = twitch.get("bot_id", "")
                cfg.twitch_owner_id = twitch.get("owner_id", "")
                cfg.match_request_cost = int(twitch.get("match_request_cost", 0))
                cfg.match_request_name = str(twitch.get("match_request_name", cfg.match_request_name))
        else:
            # Fallback: use a local bots/ directory
            cfg.mode_rotation = list(MatchMode)
            cfg.bot_sources = [BotSource(path=Path("bots"))]

        # Environment variable overrides
        if p := os.environ.get("RLGYMSTREAM_DB_PATH"):
            cfg.db_path = Path(p)
        if p := os.environ.get("RLGYMSTREAM_OVERLAY_PORT"):
            cfg.overlay_port = int(p)
        if p := os.environ.get("RLGYMSTREAM_TWITCH_CHANNEL"):
            cfg.twitch_channel = p
        if p := os.environ.get("RLGYMSTREAM_TWITCH_CLIENT_ID"):
            cfg.twitch_client_id = p
        if p := os.environ.get("RLGYMSTREAM_TWITCH_CLIENT_SECRET"):
            cfg.twitch_client_secret = p
        if p := os.environ.get("RLGYMSTREAM_TWITCH_BOT_ID"):
            cfg.twitch_bot_id = p
        if p := os.environ.get("RLGYMSTREAM_TWITCH_OWNER_ID"):
            cfg.twitch_owner_id = p

        return cfg

