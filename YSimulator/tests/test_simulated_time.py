"""The server numbers slots 1..N: one end of day per day, and no slot without activity."""

import logging
from unittest.mock import MagicMock, patch

import pytest

import YSimulator.YClient.simulation.simulator as simulator_module
from YSimulator.YClient.classes.ray_models import AgentProfile
from YSimulator.YClient.simulation.agent_scheduler import AgentScheduler
from YSimulator.YClient.simulation.simulator import Simulator

SLOTS = 4


def run_loop(rounds, num_days=3):
    """Run the real loop over ``rounds`` of (day, slot); return the end-of-day calls."""
    loop = Simulator.__new__(Simulator)
    loop.__dict__.update(
        client_id="c",
        num_days=num_days,
        num_slots_per_day=SLOTS,
        heartbeat_interval=1e9,
        attention_window=1,
        agent_profiles=[],
        logger=logging.getLogger("test"),
        barrier_poll_seconds=0,
        memory_after_submit_fn=None,
        server=MagicMock(),
        secondary_follow_processor=MagicMock(),
        lifecycle_manager=MagicMock(),
        log_hourly_summary_fn=lambda *a: None,
        log_daily_summary_fn=lambda *a: None,
    )
    loop._load_network_if_available = lambda: None
    loop._send_startup_heartbeat = lambda: None
    loop._log_actions = lambda *a: None
    loop._simulate_round = lambda day, slot, posts, fn: ([], {f"d{day}s{slot}"})
    calls = []
    loop._handle_end_of_day = lambda day, _, active, last: calls.append((day, set(active))) or []
    instructions = iter(
        MagicMock(status="PROCEED", day=d, slot=s, recent_post_ids=[]) for d, s in rounds
    )
    loop.server.register_client.remote = lambda *a, **k: {
        "registered": True,
        "start_day": rounds[0][0],
        "start_slot": rounds[0][1],
        "first_day": 1,
    }
    loop.server.register_agents.remote = lambda *a, **k: {}
    loop.server.get_instruction.remote = lambda *a: next(instructions)
    with patch.object(simulator_module.ray, "get", lambda value, **k: value), patch.object(
        simulator_module._federation, "adopt_provisioned", lambda *a: None
    ), patch.object(simulator_module._federation, "mark_posts", lambda *a, **k: None):
        loop.run(None)
    return calls


def test_end_of_day_runs_once_a_day_with_the_agents_of_that_day():
    calls = run_loop([(d, s) for d in (1, 2, 3, 4) for s in range(1, SLOTS + 1)])

    assert calls == [(d, {f"d{d}s{s}" for s in range(1, SLOTS + 1)}) for d in (1, 2, 3)]


def test_a_missed_last_slot_is_made_up_at_the_next_day():
    calls = run_loop([(1, 1), (1, 2), (2, 1), (2, 4), (3, 1), (3, 2), (4, 4), (5, 1)], num_days=4)

    assert calls == [
        (1, {"d1s1", "d1s2"}),
        (2, {"d2s1", "d2s4"}),
        (3, {"d3s1", "d3s2"}),
        (4, {"d4s4"}),
    ]


@pytest.mark.parametrize("slot,hour", [(1, 1), (23, 23), (24, 0)])
def test_every_slot_has_the_activity_of_an_hour(slot, hour):
    agent = AgentProfile(id="a", username="a", activity_profile="one hour")
    scheduler = AgentScheduler(
        [agent],
        {hour: 1.0},
        {"one hour": [hour]},
        False,
        {},
        False,
        MagicMock(),
        logging.getLogger("test"),
    )
    with patch.object(scheduler, "_promote_agents_with_pending_mentions", lambda a, c: a):
        regular, _ = scheduler.select_active_agents(slot)

    assert regular == [agent]
