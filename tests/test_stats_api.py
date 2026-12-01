"""Stats API client: how incoming events are stored for the overlay."""

from __future__ import annotations

from rlgymstream.stats_api.client import StatsApiClient


def test_statfeed_event_keeps_the_internal_stat_name():
    # The overlay tells goals from shots by EventName: the localized Type of
    # a shot, "Shot on Goal", also ends in "Goal"
    client = StatsApiClient()
    client._handle_statfeed_event({
        "EventName": "Shot", "Type": "Shot on Goal",
        "MainTarget": {"Name": "Nexto", "TeamNum": 0},
    })
    event = client.live_stats.events[-1]
    assert event.event_name == "Shot on Goal"
    assert event.details == {"stat": "Shot"}
