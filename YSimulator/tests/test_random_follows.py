"""
Random follow suggestions: users other than the agent and the ones it already follows.
"""

from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.recsys import follow_recsys_db


def test_random_follows_picks_among_the_users_not_followed(tmp_path):
    world = World(tmp_path / "w.db")
    agent, followed = world.users[0], set(world.users[1:4])
    candidates = set(world.users) - followed - {agent}

    with Session(world.engine) as session:
        some = follow_recsys_db.recommend_random_follows(session, agent, followed, 5)
        everyone = follow_recsys_db.recommend_random_follows(session, agent, followed, 10_000)

    assert len(some) == len(set(some)) == min(5, len(candidates))
    assert set(some) <= candidates
    assert sorted(everyone) == sorted(candidates)
