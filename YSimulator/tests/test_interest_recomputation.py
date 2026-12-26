"""
The daily recomputation of the interests gives with one query what it gave agent by agent.
"""

import pytest

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.interests_modeling.interest_manager import InterestManager
from YSimulator.YServer.repositories.sql_repository import SQLInterestRepository


class _Database:
    """What the interest manager uses of the database adapter."""

    def __init__(self, engine, batched):
        self.engine = engine
        self.repo = SQLInterestRepository(engine)
        if batched:
            self.compute_all_interest_counts_in_window = (
                self.repo.get_interest_counts_in_window_by_user
            )

    def compute_interest_counts_in_window(self, user_id, round_id, window):
        counts = {}
        for row in self.repo.get_user_interests_in_window_old(user_id, round_id, window):
            counts[row["interest_id"]] = counts.get(row["interest_id"], 0) + 1
        return counts


def _recompute(world, round_id, window, batched):
    manager = InterestManager(_Database(world.engine, batched), attention_window=window)
    manager.current_round_id = round_id
    # Interests of an earlier day: dropped unless the window still has them.
    manager.agent_interests = {user: {"topics": ["old"], "counts": [1]} for user in world.users}
    manager.recompute_all_agent_interests(world.users)
    return {
        agent: sorted(zip(data["topics"], data["counts"]))
        for agent, data in manager.agent_interests.items()
    }


@pytest.mark.parametrize("window", [1, 5, 30, 336])
def test_one_query_gives_the_interests_of_every_agent(tmp_path, window):
    world = World(tmp_path / "w.db")
    for round_id in sorted(world.rounds, key=world.rounds.get)[::5]:
        expected = _recompute(world, round_id, window, batched=False)
        assert _recompute(world, round_id, window, batched=True) == expected
