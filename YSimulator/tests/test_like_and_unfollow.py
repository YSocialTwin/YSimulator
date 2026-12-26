"""Likes of every account count in the feeds, and follows that were undone do not."""

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.classes.models import Reaction
from YSimulator.YServer.recsys import content_recsys_db as C
from YSimulator.YServer.recsys import content_recsys_redis as R


@pytest.fixture
def world(tmp_path):
    return World(tmp_path / "w.db")


def test_lowercase_likes_count(world):
    agent = world.users[0]
    liked = {p for _, p, u, _ in world.reactions if u == agent}
    author = world.posts[sorted(liked)[0]]["user"]
    with Session(world.engine) as session:
        before = C._likes_by_author_sql(session, agent)
        follows = C._similar_user_follows_sql(session, agent, set(world.users))
        collaborative = C.recommend_collaborative_user_user(session, agent, 1, 0, 50)
        session.execute(update(Reaction).values(type="like"))  # as humans.py stores them
        assert C._likes_by_author_sql(session, agent) == before
        assert before[author] >= 1
        assert C._similar_user_follows_sql(session, agent, set(world.users)) == follows
        assert C.recommend_collaborative_user_user(session, agent, 1, 0, 50) == collaborative
    assert R._get_user_likes(agent, _NoKeys(), lambda *k: ":".join(k), world.engine) == liked


class _NoKeys:
    """A Redis with nothing in it, so the SQL fallbacks answer."""

    def exists(self, key):
        return False


def test_undone_follows_are_not_followed(world):
    changed = 0
    with Session(world.engine) as session:
        for user in world.users:
            now = world.followed(user)
            ever = {o for _, o, f, action, _ in world.follows if f == user and action == "follow"}
            changed += now != ever
            key = lambda *k: ":".join(k)
            assert C.followed_ids(session, user) == now
            assert R._get_user_follows(user, _NoKeys(), key, world.engine) == now
            assert R._get_followed_users_redis(user, _NoKeys(), key, world.engine) == now
        some = set(world.users[:5])
        assert C.followed_by_any(session, some) == set().union(*(world.followed(u) for u in some))
    assert changed  # the world does contain unfollows
