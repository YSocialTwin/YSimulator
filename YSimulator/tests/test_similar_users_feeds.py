"""The "similar users" feeds compare accounts by age band, gender and leaning."""

import logging

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.recsys import content_recsys_db as feeds
from YSimulator.YServer.recsys import content_recsys_redis as redis_feeds
from YSimulator.YServer.recsys.age_bands import age_band


@pytest.mark.parametrize(
    "age,band", [(17, 0), (18, 1), (24, 1), (25, 2), ("64", 5), (65, 6), (None, None), ("", None)]
)
def test_age_band(age, band):
    assert age_band(age) == band


@pytest.fixture()
def world(tmp_path):
    """Accounts that differ in gender and leaning: only the age can make them alike."""
    world = World(tmp_path / "w.db")
    with world.engine.begin() as conn:
        conn.execute(text("UPDATE user_mgmt SET gender = id, leaning = id, age = 40"))
        conn.execute(
            text("UPDATE user_mgmt SET age = 20 WHERE id IN (:a, :b)"),
            {"a": world.users[0], "b": world.users[1]},
        )
    return world


def test_posts_of_accounts_in_the_same_age_band(world):
    with Session(world.engine) as session:
        posts, fallback = feeds.recommend_similar_users_posts(session, world.users[0], 0, 0, 100)

    assert not fallback and posts
    assert {world.posts[p]["user"] for p in posts} == {world.users[1]}


def test_posts_liked_by_accounts_in_the_same_age_band(world):
    with world.engine.connect() as conn:
        liked = set(
            conn.execute(
                text("SELECT post_id FROM reactions WHERE user_id = :u AND type = 'LIKE'"),
                {"u": world.users[1]},
            ).scalars()
        )
    with Session(world.engine) as session:
        posts, fallback = feeds.recommend_similar_users_react(session, world.users[0], 0, 0, 100)

    assert not fallback and posts
    assert set(posts) <= liked


class _Hashes:
    """The two Redis calls the profile lookup makes."""

    def __init__(self, data):
        self.data = data

    def exists(self, key):
        return key in self.data

    def hgetall(self, key):
        return self.data[key]


def test_redis_posts_of_accounts_in_the_same_age_band():
    users = {
        name: {"age": age, "gender": name, "leaning": name}
        for name, age in [("me", "20"), ("peer", "23"), ("other", "40"), ("unknown", "")]
    }
    client = _Hashes({f"users:{name}": data for name, data in users.items()})
    ids = ["p-other", "p-peer", "p-unknown"]

    posts, fallback = redis_feeds.recommend_similar_users_posts_redis(
        valid_posts_with_data=[{"id": p, "index": i} for i, p in enumerate(ids)],
        limit=1,
        agent_id="me",
        all_post_ids=ids,
        posts_data=[{"user_id": p[2:]} for p in ids],
        redis_client=client,
        redis_key_fn=lambda kind, key: f"{kind}:{key}",
        db_engine=None,
        logger=logging.getLogger(__name__),
    )

    assert (posts, fallback) == (["p-peer"], False)
