"""Follow suggestions and opinion neighbours see the follows in place, not the undone ones."""

import math
from collections import Counter
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.recsys import follow_recsys_db as F
from YSimulator.YServer.recsys import follow_recsys_redis as FR


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "w.db", users=40)


def graph(world):
    return {u: world.followed(u) for u in world.users}


def candidates(follows, agent):
    """Friend-of-friend candidates with their common neighbours."""
    out = {}
    for middle in follows[agent]:
        for other in follows[middle]:
            if other != agent and other not in follows[agent]:
                out.setdefault(other, []).append(middle)
    return out


def check(got, scores, n=5):
    """The best ``n`` of ``scores`` come first; what is past them is the random fill."""
    best = sorted(scores.values(), reverse=True)[:n]
    assert [scores[u] for u in got[: len(best)]] == pytest.approx(best)


def test_suggestions_use_the_follows_in_place(world):
    follows = graph(world)
    followers = Counter(o for theirs in follows.values() for o in theirs)
    out_degree = {u: len(theirs) for u, theirs in follows.items()}
    with Session(world.engine) as session:
        for agent in world.users[:-1]:
            mine = follows[agent]
            if not mine:
                continue
            fof = candidates(follows, agent)
            check(
                F.recommend_common_neighbors(session, agent, mine, 5),
                {u: len(m) for u, m in fof.items()},
            )
            check(
                F.recommend_jaccard(session, agent, mine, 5),
                {u: len(m) / (len(mine) + out_degree[u] - len(m)) for u, m in fof.items()},
            )
            check(
                F.recommend_adamic_adar(session, agent, mine, 5),
                {
                    u: sum(1 / math.log(out_degree[x]) for x in m if out_degree[x] > 1)
                    for u, m in fof.items()
                },
            )
            check(
                F.recommend_resource_allocation(session, agent, mine, 5),
                {u: sum(1 / out_degree[x] for x in m) for u, m in fof.items()},
            )
            popular = {u: c for u, c in followers.items() if u != agent and u not in mine}
            check(F.recommend_preferential_attachment(session, agent, mine, 5), popular)


class _Redis:
    """The follow hashes and ``user:<id>:follows`` sets the repository writes."""

    def __init__(self, rows):
        self.hashes, self.sets = {}, {}
        for i, (follower, user, action) in enumerate(rows):
            self.hashes[f"follow:{i}"] = {
                "follower_id": follower,
                "user_id": user,
                "action": action,
            }
            theirs = self.sets.setdefault(f"user:{follower}:follows", set())
            (theirs.add if action == "follow" else theirs.discard)(user)

    def smembers(self, key):
        if key in self.sets:
            return self.sets[key]
        return {h[f] for h in self.hashes.values() for f in ("follower_id", "user_id")}

    def keys(self, pattern):
        return list(self.hashes)

    def hgetall(self, key):
        return self.hashes[key]

    def sismember(self, key, value):
        return value in self.sets.get(key, set())


def test_redis_rows_of_undone_follows_are_dropped():
    from YSimulator.YServer.recsys.redis_follows import current_follow_rows

    redis = _Redis(
        [
            ("a", "b", "follow"),
            ("a", "c", "follow"),
            ("a", "c", "unfollow"),
            ("a", "d", "follow"),
            ("a", "d", "unfollow"),
            ("a", "d", "follow"),
        ]
    )
    key = lambda table, i=None: f"{table}:{i}"
    rows = current_follow_rows(redis, key, redis.keys("*"))
    assert [(r["user_id"], r["action"]) for r in rows] == [("b", "follow"), ("d", "follow")]


def test_redis_common_neighbors_skip_an_undone_follow():
    redis = _Redis(
        [
            ("a", "b", "follow"),
            ("b", "c", "follow"),
            ("b", "c", "unfollow"),
            ("b", "d", "follow"),
        ]
    )
    key = lambda table, i=None: f"{table}:{i}"
    # "d" has a common neighbour, "c" no longer: it comes first
    assert FR.recommend_common_neighbors_redis(redis, key, "a", 1, Mock()) == ["d"]


def test_popularity_follows_new_unfollows(world):
    """The undone follows are read again once new rows are in."""
    from YSimulator.YServer.classes.models import Follow, Round
    from YSimulator.YServer.recsys.content_recsys_db import undone_follow_rows

    with Session(world.engine) as session:
        before = undone_follow_rows(session)
        follower, user = next((f, o) for f in world.users for o in sorted(world.followed(f)))
        session.add(Round(id="later", day=99, hour=0))
        session.add(
            Follow(id="x", follower_id=follower, user_id=user, action="unfollow", round="later")
        )
        session.commit()
        assert undone_follow_rows(session)[user] == before.get(user, 0) + 1


def test_sql_neighbors_of_opinion_dynamics(world):
    from YSimulator.YServer.opinion_dynamics.opinion_handler import OpinionHandler

    db = Mock(use_redis=False, engine=world.engine)
    db.get_latest_agent_opinion = lambda followee, topic: followee
    handler = OpinionHandler(db, {}, {}, lambda: "r")
    follows = graph(world)
    for agent in world.users:
        assert set(handler.get_neighbors_opinions(agent, world.topics[0])) == follows[agent]
