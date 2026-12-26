"""
The daily recomputation of the interests gives with one query what it gave agent by agent.
"""

import random

import pytest
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.classes.models import Interest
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
            self.compute_interest_counts_at_rounds = self.repo.get_interest_counts_at_rounds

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


def _snapshot(interests):
    return {agent: sorted(zip(data["topics"], data["counts"])) for agent, data in interests.items()}


@pytest.mark.parametrize("batched", [True, False])
@pytest.mark.parametrize("window", [3, 30, 336])
def test_recomputing_when_read_gives_what_recomputing_at_each_action_gave(
    tmp_path, window, batched
):
    world = World(tmp_path / "w.db")
    repository = SQLInterestRepository(world.engine)
    interest_ids = [f"topic-{number}" for number in range(4)]
    with Session(world.engine) as session:
        for interest_id in interest_ids:
            session.add(Interest(iid=interest_id, interest=f"name of {interest_id}"))
        session.commit()
    eager = InterestManager(_Database(world.engine, False), attention_window=window)
    lazy = InterestManager(_Database(world.engine, batched), attention_window=window)

    chance = random.Random(window)
    reads = 0
    for step, round_id in enumerate(sorted(world.rounds, key=world.rounds.get)):
        eager.set_current_round(round_id)
        lazy.set_current_round(round_id)
        for user in chance.sample(world.users, 3):
            repository.add_user_interest(user, chance.choice(interest_ids), round_id)
            eager.recompute_agent_interests_from_window(user)  # what each action did
            lazy.update_agent_interest_counter(user, "a topic")
        if step % 7 == 6:
            assert _snapshot(lazy.get_agent_interests()) == _snapshot(eager.get_agent_interests())
            reads += 1
        if step % 24 == 23:
            eager.recompute_all_agent_interests(world.users)
            lazy.recompute_all_agent_interests(world.users)
    assert reads
    assert _snapshot(lazy.get_agent_interests()) == _snapshot(eager.get_agent_interests())
    assert eager.agent_interests
