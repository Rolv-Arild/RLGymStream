"""Channel-point match requests: parsing, the request slot, the main
process's side and the chatbot's redemption handling."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from rlgymstream.chat.chatbot import MODE_ALIASES, RLGymStreamBot, find_bot
from rlgymstream.chat.overlay_proxy import OverlayStateProxy
from rlgymstream.config import AppConfig, MatchMode
from rlgymstream.main import _requested_setup
from rlgymstream.match_requests import MatchRequest, MatchRequestSlot, describe, parse_match_request
from rlgymstream.overlay.server import create_overlay_app
from rlgymstream.overlay.state import OverlayState

ALL = ["1v1", "2v2", "3v3", "solo_2v2", "solo_3v3"]


def _parse(db, text, modes=ALL):
    return parse_match_request(text, lambda n: find_bot(db, n), modes,
                               lambda w: MODE_ALIASES.get(w.lower()))


def _names(result):
    mode, blue, orange, _ = result
    return mode, [b.name for b in blue], [b.name for b in orange]


# ── Parsing ──────────────────────────────────────────────────────────

def test_parse_fills_standard_teams_with_one_bot(db, make_bots):
    make_bots("Nexto", "Necto")
    assert _names(_parse(db, "Nexto vs Necto")) == ("1v1", ["Nexto"], ["Necto"])
    assert _names(_parse(db, "nexto VS necto 2v2")) == ("2v2", ["Nexto"] * 2, ["Necto"] * 2)
    assert _names(_parse(db, "Nexto vs. Necto 3s")) == ("3v3", ["Nexto"] * 3, ["Necto"] * 3)


def test_parse_solo_teams(db, make_bots):
    make_bots("A", "B", "C", "D", "E", "F")
    assert _names(_parse(db, "A, B vs C, D")) == ("solo_2v2", ["A", "B"], ["C", "D"])
    assert _names(_parse(db, "A,B,C vs D,E,F solo3v3")) == ("solo_3v3", ["A", "B", "C"], ["D", "E", "F"])


def test_parse_uneven_teams(db, make_bots):
    make_bots("Ripple", "Nexto", "Necto", "Seer")
    assert _names(_parse(db, "Ripple vs Nexto 1v2")) == ("1v2", ["Ripple"], ["Nexto", "Nexto"])
    assert _names(_parse(db, "Nexto vs Ripple 3V1")) == ("3v1", ["Nexto"] * 3, ["Ripple"])
    assert _names(_parse(db, "Ripple vs Nexto, Necto")) == ("1v2", ["Ripple"], ["Nexto", "Necto"])
    assert _names(_parse(db, "Ripple, Seer vs Nexto, Necto, Nexto")) == (
        "2v3", ["Ripple", "Seer"], ["Nexto", "Necto", "Nexto"])
    # Uneven matches don't need to be in the rotation
    assert _parse(db, "Ripple vs Nexto 1v2", modes=["1v1"])[0] == "1v2"


@pytest.mark.parametrize("text, error", [
    ("Ripple vs Nexto, Necto 1v3", "name one bot per team"),
    ("Duelist vs Nexto 1v2", "doesn't play 2v2, so it can't play 1v2"),
    ("Ripple vs Nexto 1v4", "1 to 3 bots"),
])
def test_parse_uneven_errors(db, make_bots, text, error):
    make_bots("Ripple", "Nexto", "Necto")
    make_bots("Duelist", supported_modes="1v1")
    result = _parse(db, text)
    assert isinstance(result, str) and error in result, result


@pytest.mark.parametrize("text, error", [
    ("Nexto", "Use"),
    ("Nexto vs", "Use"),
    ("A, B, C, A vs C", "Use"),
    ("A vs B, C 1v1", "one bot per team"),
    ("A, B vs C 2v2", "one bot per team"),
    ("A vs B solo2v2", "needs 2 bots per team"),
    ("A vs Nobody", 'Bot "Nobody" not found'),
    ("A vs Off", "is not playing"),
    ("A vs Duelist 2v2", "doesn't play 2v2"),
    ("A vs B 3v3", "isn't played on stream"),
])
def test_parse_errors(db, make_bots, text, error):
    make_bots("A", "B", "C")
    make_bots("Duelist", supported_modes="1v1")
    off = make_bots("Off")[0]
    off.enabled = False
    db.upsert_bot(off)
    result = _parse(db, text, modes=["1v1", "2v2", "solo_2v2"])
    assert isinstance(result, str) and error in result


def test_describe():
    assert describe("2v2", ["A", "A"], ["B", "B"]) == "A vs B (2v2)"
    assert describe("1v2", ["A"], ["B", "B"]) == "A vs B (1v2)"
    assert describe("1v2", ["A"], ["B", "C"]) == "A vs B, C (1v2)"
    assert describe("solo_2v2", ["A", "B"], ["C", "C"]) == "A, B vs C, C (Solo 2v2)"


# ── The slot: one waiting request, never two requested matches in a row ──

def _request(rid="r1", mode="1v1", blue=(1,), orange=(2,)):
    return MatchRequest(redemption_id=rid, reward_id="rw", user="viewer", mode=mode,
                        blue_ids=list(blue), orange_ids=list(orange))


def test_slot_takes_one_request_and_skips_a_match_after_it():
    slot = MatchRequestSlot()
    assert slot.is_open
    assert slot.submit(_request("r1"))
    assert not slot.submit(_request("r2"))            # one waiting at a time
    assert slot.to_dict() == {"open": False, "pending_id": "r1"}

    assert slot.take().redemption_id == "r1"          # requested match starts
    assert not slot.is_open and not slot.submit(_request("r3"))
    assert slot.take() is None                        # a normal match follows
    assert slot.is_open and slot.submit(_request("r4"))


def test_endpoint_queues_into_the_slot():
    state = OverlayState()
    app = create_overlay_app(state)
    endpoint = next(r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/match_request")

    class _Req:
        def __init__(self, body):
            self.body = body

        async def json(self):
            return self.body

    assert asyncio.run(endpoint(_Req(_request("r1").to_dict()))) == {"accepted": True}
    assert asyncio.run(endpoint(_Req(_request("r2").to_dict()))) == {"accepted": False}
    assert asyncio.run(endpoint(_Req({"nonsense": 1}))) == {"accepted": False}
    assert '"match_request": {"open": false, "pending_id": "r1"}' in state.to_json()


# ── Main process ─────────────────────────────────────────────────────

def test_requested_setup(db, make_bots):
    a, b = make_bots("A", "B")
    setup = _requested_setup(db, _request(mode="2v2", blue=(a.id, a.id), orange=(b.id, b.id)),
                             list(MatchMode), last_map="DFHStadium")
    assert setup is not None and setup.mode.value == "2v2"
    assert [x.name for x in setup.team_blue] == ["A", "A"] and setup.map_name != "DFHStadium"

    # Wrong team size, unknown bot, disabled bot, or a mode the stream doesn't play
    assert _requested_setup(db, _request(mode="2v2", blue=(a.id,), orange=(b.id, b.id)),
                            list(MatchMode), None) is None
    assert _requested_setup(db, _request(blue=(999,), orange=(b.id,)), list(MatchMode), None) is None
    assert _requested_setup(db, _request(blue=(a.id,), orange=(b.id,)),
                            [MatchMode("2v2")], None) is None
    b.enabled = False
    db.upsert_bot(b)
    assert _requested_setup(db, _request(blue=(a.id,), orange=(b.id,)), list(MatchMode), None) is None


def test_requested_setup_uneven(db, make_bots):
    a, b, c = make_bots("A", "B", "C")
    duelist = make_bots("Duelist", supported_modes="1v1")[0]
    only_1v1 = [MatchMode("1v1")]
    setup = _requested_setup(db, _request(mode="1v2", blue=(a.id,), orange=(b.id, b.id)), only_1v1, None)
    assert setup.mode.value == "2v2"               # ratings shown from 2v2
    assert len(setup.team_blue) == 1 and len(setup.team_orange) == 2
    setup = _requested_setup(db, _request(mode="1v2", blue=(a.id,), orange=(b.id, c.id)), only_1v1, None)
    assert setup.mode.value == "solo_2v2"          # a mixed team: solo ratings
    assert _requested_setup(db, _request(mode="1v2", blue=(duelist.id,), orange=(b.id, b.id)),
                            only_1v1, None) is None
    assert _requested_setup(db, _request(mode="1v2", blue=(a.id,), orange=(b.id,)), only_1v1, None) is None


# ── Chatbot ──────────────────────────────────────────────────────────

class _Reward:
    def __init__(self, paused=False):
        self.id = "rw"
        self.paused = paused
        self.updates = []

    async def update(self, **kwargs):
        self.updates.append(kwargs)
        self.paused = kwargs.get("paused", self.paused)
        return self


def _fake_bot(db, submit_result=True, modes=ALL):
    proxy = OverlayStateProxy()
    submitted = []

    async def submit(req):
        submitted.append(req)
        return submit_result
    proxy.submit_match_request = submit

    fake = SimpleNamespace(
        _db=db, _overlay=proxy, _reward=_Reward(), _reward_paused=False, _requests={},
        _requests_recovered=True, statuses=[], said=[], submitted=submitted,
        _config=SimpleNamespace(mode_rotation=[MatchMode(m) for m in modes]),
    )

    async def set_status(rid, status):
        fake.statuses.append((rid, status))

    async def say(msg):
        fake.said.append(msg)
    fake._set_redemption_status = set_status
    fake._say = say
    return fake


def _redeem(fake, text, rid="r1"):
    payload = SimpleNamespace(id=rid, user_input=text, reward=SimpleNamespace(id="rw"),
                              user=SimpleNamespace(display_name="Viewer", name="viewer"))
    asyncio.run(RLGymStreamBot.event_custom_redemption_add(fake, payload))


def test_redemption_is_queued(db, make_bots):
    make_bots("Nexto", "Necto")
    fake = _fake_bot(db)
    _redeem(fake, "Nexto vs Necto 2v2")
    assert fake.submitted[0]["mode"] == "2v2" and len(fake.submitted[0]["blue_ids"]) == 2
    assert "r1" in fake._requests and fake.statuses == []
    assert fake.said == ["🎟️ @Viewer requested Nexto vs Necto (2v2) — it plays after this match (unrated)."]


def test_bad_redemption_is_refunded(db, make_bots):
    make_bots("Nexto")
    fake = _fake_bot(db)
    _redeem(fake, "Nexto vs Nobody")
    assert fake.statuses == [("r1", "CANCELED")] and not fake.submitted
    assert fake.said[0].startswith('@Viewer Bot "Nobody" not found') and fake.said[0].endswith("Points refunded.")


def test_redemption_is_refunded_when_the_slot_is_taken(db, make_bots):
    make_bots("Nexto", "Necto")
    fake = _fake_bot(db, submit_result=False)
    _redeem(fake, "Nexto vs Necto")
    assert fake.statuses == [("r1", "CANCELED")] and not fake._requests
    assert "Points refunded" in fake.said[0]


def _sync(fake, *, is_open, pending="", playing="", fetched_at=None):
    p = fake._overlay
    p.match_request_open, p.pending_request_id, p.match.request_id = is_open, pending, playing
    p.fetched_at = time.monotonic() if fetched_at is None else fetched_at
    asyncio.run(RLGymStreamBot._sync_match_requests(fake))


def test_sync_fulfils_refunds_and_pauses(db):
    fake = _fake_bot(db)
    queued_at = time.monotonic() - 5
    fake._requests = {"r1": ("A", queued_at), "r2": ("B", queued_at)}

    # Data fetched before r1/r2 were queued says nothing about them
    _sync(fake, is_open=True, fetched_at=queued_at - 1)
    assert fake.statuses == [] and fake._reward.updates == []

    _sync(fake, is_open=False, pending="r1")      # r1 waits; r2 was dropped
    assert fake.statuses == [("r2", "CANCELED")]
    assert fake.said == ["@B Your requested match couldn't be played. Points refunded."]
    assert fake._reward.updates == [{"paused": True}]

    _sync(fake, is_open=False, playing="r1")      # r1 starts
    assert fake.statuses[-1] == ("r1", "FULFILLED") and not fake._requests
    assert len(fake._reward.updates) == 1          # still paused, no extra call

    _sync(fake, is_open=True)                     # the next normal match
    assert fake._reward.updates[-1] == {"paused": False}


def test_sync_waits_for_fresh_state(db):
    fake = _fake_bot(db)
    fake._requests = {"r1": ("A", 0.0)}
    _sync(fake, is_open=True, fetched_at=0.0)                    # nothing fetched yet
    _sync(fake, is_open=True, fetched_at=time.monotonic() - 60)  # overlay unreachable
    assert fake.statuses == [] and fake._reward.updates == []


def test_sync_recovers_redemptions_after_a_restart(db):
    fake = _fake_bot(db)
    fake._requests_recovered = False

    async def redemptions():
        for rid in ("kept", "stale"):
            yield SimpleNamespace(id=rid, user=SimpleNamespace(name="viewer"))
    fake._reward.fetch_redemptions = lambda **kw: redemptions()

    _sync(fake, is_open=False, pending="kept")
    assert fake.statuses == [("stale", "CANCELED")]
    assert list(fake._requests) == ["kept"]


def test_config_match_request_name(tmp_path):
    from rlgymstream.config import AppConfig
    cfg_file = tmp_path / "rlgymstream.toml"
    cfg_file.write_text('[twitch]\nchannel = "x"\n', encoding="utf-8")
    assert AppConfig.from_toml(cfg_file).match_request_name == "Exhibition"
    cfg_file.write_text('[twitch]\nchannel = "x"\nmatch_request_name = "Viewer Pick"\n', encoding="utf-8")
    assert AppConfig.from_toml(cfg_file).match_request_name == "Viewer Pick"


# ── Mutators ─────────────────────────────────────────────────────────

def test_every_mutator_exists_in_rlbot():
    from rlbot import flat
    from rlgymstream.match_requests import MUTATORS
    settings = flat.MutatorSettings()
    for name, value, label, _ in MUTATORS:
        assert hasattr(type(getattr(settings, name)), value), (name, value)


def test_mutator_help_fits_in_chat_messages():
    from rlgymstream.match_requests import MUTATOR_HELP
    assert all(len(m) <= 500 for m in MUTATOR_HELP)


def test_parse_mutators(db, make_bots):
    make_bots("Nexto", "Necto")
    mode, blue, orange, mutators = _parse(db, "Nexto vs Necto 2v2 with Cube, low-gravity + 2X Boost")
    assert mode == "2v2" and len(blue) == 2
    assert mutators == {"ball_type": "Cube", "gravity": "Low", "boost_strength": "Two"}
    assert _parse(db, "Nexto vs Necto WITH no demos and first to 3")[3] == {
        "demolish": "Disabled", "max_score": "ThreeGoals"}
    assert _parse(db, "Nexto vs Necto")[3] == {}


@pytest.mark.parametrize("text, error", [
    ("Nexto vs Necto with", 'Name mutators after "with"'),
    ("Nexto vs Necto with moon ball", 'Unknown mutator "moon ball"'),
    ("Nexto vs Necto with cube, puck", "Cube ball and Puck both set the ball type"),
    ("Nexto vs Necto with cube, puck, light ball, no boost, low gravity", "up to 4"),
])
def test_parse_mutator_errors(db, make_bots, text, error):
    make_bots("Nexto", "Necto")
    result = _parse(db, text)
    assert isinstance(result, str) and error in result, result


def test_describe_with_mutators():
    assert describe("1v1", ["A"], ["B"], {"gravity": "Low", "ball_type": "Cube"}) == \
        "A vs B (1v1) with Cube ball, Low gravity"


def test_requested_setup_keeps_valid_mutators(db, make_bots, monkeypatch):
    from rlgymstream.match.launcher import MatchLauncher
    a, b = make_bots("A", "B")
    req = _request(blue=(a.id,), orange=(b.id,))
    req.mutators = {"ball_type": "Cube", "jump": "NoJumps"}
    req = MatchRequest.from_dict(req.to_dict())  # through the API's JSON
    setup = _requested_setup(db, req, list(MatchMode), None)
    assert setup.mutators == {"ball_type": "Cube", "jump": "NoJumps"}

    # The match configuration carries them (and a normal match has none)
    launcher = MatchLauncher(AppConfig())
    monkeypatch.setattr("rlgymstream.match.launcher.load_player_config", lambda *a, **k: None)
    config = launcher._build_match_config(setup)
    assert str(config.mutators.ball_type).endswith("Cube") and str(config.mutators.jump).endswith("NoJumps")
    setup.mutators = {}
    assert launcher._build_match_config(setup).mutators is None

    # Anything outside the list (or too many) doesn't play
    req.mutators = {"game_speed": "SloMo"}
    assert _requested_setup(db, req, list(MatchMode), None) is None


def test_redemption_with_mutators(db, make_bots):
    make_bots("Nexto", "Necto")
    fake = _fake_bot(db)
    _redeem(fake, "Nexto vs Necto with cube")
    assert fake.submitted[0]["mutators"] == {"ball_type": "Cube"}
    assert "Nexto vs Necto (1v1) with Cube ball" in fake.said[0]
