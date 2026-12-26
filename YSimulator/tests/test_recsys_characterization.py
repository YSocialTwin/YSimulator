"""
What the SQL feeds, the topic search and the opinion lookup return on a real SQLite database.

The expected answers are computed in Python from the same data (``recsys_fixture.World``), so
a rewrite of a query is checked on its results and not on the calls it makes.
"""

import uuid

import pytest
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.classes.models import Interest, Round
from YSimulator.YServer.recsys import content_recsys_db as feeds
from YSimulator.YServer.repositories.sql_repository import SQLInterestRepository, SQLPostRepository

WINDOWS = [(0, 0), (3, 2), (6, 3), (7, 0)]
LIMITS = [1, 5, 40]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("recsys") / "world.db")


def agents(world):
    return world.users[:8] + [world.loner]


def cases(world):
    for agent in agents(world):
        for window in WINDOWS:
            for limit in LIMITS:
                yield agent, window, limit


def _rest(candidates, got, first):
    """The candidates left for the second part: the first may cut through posts with equal keys."""
    taken = set(got[: len(first)])
    return [p for p in candidates if p not in taken]


def check(world, got, expected, key, agent, window):
    assert len(got) == len(set(got)) == len(expected)
    assert set(got) <= set(world.visible(agent, *window))
    assert [key(p) for p in got] == [key(p) for p in expected]


def test_rchrono(world):
    with Session(world.engine) as s:
        for agent, window, limit in cases(world):
            got = feeds.recommend_rchrono(s, agent, *window, limit)
            expected = world.top(world.visible(agent, *window), world.when, limit)
            check(world, got, expected, world.when, agent, window)


def _followers_first(world, got, visible, followed, key, limit, ratio=0.6):
    own = [p for p in visible if world.posts[p]["user"] in followed]
    first = world.top(own, key, int(limit * ratio))
    return first + world.top(_rest(visible, got, first), key, limit - len(first))


@pytest.mark.parametrize("popularity", [False, True])
def test_rchrono_followers(world, popularity):
    feed = (
        feeds.recommend_rchrono_followers_popularity
        if popularity
        else feeds.recommend_rchrono_followers
    )

    def key(p):
        return ((world.posts[p]["reaction_count"],) if popularity else ()) + world.when(p)

    with Session(world.engine) as s:
        for agent, window, limit in cases(world):
            got = feed(s, agent, *window, limit, 0.6)
            visible = world.visible(agent, *window)
            expected = _followers_first(world, got, visible, world.followed(agent), key, limit)
            check(world, got, expected, key, agent, window)


def test_rchrono_comments(world):
    comments = world.comment_count()

    def key(p):
        return (comments[p],) + world.when(p)

    with Session(world.engine) as s:
        for agent, window, limit in cases(world):
            got = feeds.recommend_rchrono_comments(s, agent, *window, limit)
            roots = [p for p in world.visible(agent, *window) if not world.posts[p]["comment_to"]]
            check(world, got, world.top(roots, key, limit), key, agent, window)


def test_common_interests(world):
    with Session(world.engine) as s:
        for agent, window, limit in cases(world):
            score = world.topic_score(agent)

            def key(p):
                return (score[p],) + world.when(p)

            got, fallback = feeds.recommend_common_interests(s, agent, *window, limit, 0.6)
            matching = [p for p in world.visible(agent, *window) if score[p]]
            own = [p for p in matching if world.posts[p]["user"] in world.followed(agent)]
            first = world.top(own, key, int(limit * 0.6))
            rest = world.top(_rest(matching, got, first), key, limit - int(limit * 0.6))
            if first + rest:
                assert not fallback
                check(world, got, first + rest, key, agent, window)
            else:
                assert fallback
                assert len(got) == min(limit, len(world.visible(agent, *window)))


def test_common_user_interests(world):
    with Session(world.engine) as s:
        for agent, window, limit in cases(world):
            score = world.reactor_score(agent)
            by_followed = world.reactor_score(agent, followed_only=True)
            visible = world.visible(agent, *window)

            got, fallback = feeds.recommend_common_user_interests(s, agent, *window, limit, 0.6)
            first = world.top(
                [p for p in visible if by_followed[p]],
                lambda p: (by_followed[p],) + world.when(p),
                int(limit * 0.6),
            )
            rest = world.top(
                _rest([p for p in visible if score[p]], got, first),
                lambda p: (score[p],) + world.when(p),
                limit - int(limit * 0.6),
            )
            # Today: posts of the other users are added only when a followed one was found.
            if not first:
                rest = []
            if first:
                assert not fallback
                assert len(got) == len(set(got)) == len(first + rest)
                assert [(by_followed[p],) + world.when(p) for p in got[: len(first)]] == [
                    (by_followed[p],) + world.when(p) for p in first
                ]
                assert [(score[p],) + world.when(p) for p in got[len(first) :]] == [
                    (score[p],) + world.when(p) for p in rest
                ]
            else:
                assert fallback
                assert len(got) == min(limit, len(visible))


def test_search_posts_by_topic(world):
    repo = SQLPostRepository(world.engine)
    for agent in agents(world):
        for topic in world.topics:
            for limit in LIMITS:
                got = repo.search_posts_by_topic(topic, agent, limit)
                matching = [
                    p
                    for _, p, t in world.post_topics
                    if t == topic and world.posts[p]["user"] != agent
                ]
                expected = world.top(matching, world.when, limit)
                assert [world.when(p) for p in got] == [world.when(p) for p in expected]
                assert set(got) <= set(matching)


def test_recent_posts_are_those_of_the_latest_rounds(world):
    got = SQLPostRepository(world.engine).get_recent_posts(40)

    expected = world.top(list(world.posts), world.when, 40)
    assert [world.when(p) for p in got] == [world.when(p) for p in expected]


def test_latest_agent_opinion(world):
    repo = SQLInterestRepository(world.engine)
    for agent in agents(world):
        for topic in world.topics:
            rows = [o for o in world.opinions if o[1] == agent and o[3] == topic]
            # Latest by day and hour of the round; rows of the same round by their id.
            expected = max(rows, key=lambda o: (world.rounds[o[2]], o[0]))[4] if rows else None
            assert repo.get_latest_agent_opinion(agent, topic) == expected


def test_empty_database(tmp_path):
    empty = World(tmp_path / "empty.db", empty=True)
    agent = empty.users[0]
    with Session(empty.engine) as s:
        assert feeds.recommend_rchrono(s, agent, 0, 0, 5) == []
        assert feeds.recommend_rchrono_comments(s, agent, 0, 0, 5) == []
        assert feeds.recommend_rchrono_followers(s, agent, 0, 0, 5, 0.6) == []
        assert feeds.recommend_rchrono_followers_popularity(s, agent, 0, 0, 5, 0.6) == []
        assert feeds.recommend_common_interests(s, agent, 0, 0, 5, 0.6) == ([], True)
        assert feeds.recommend_common_user_interests(s, agent, 0, 0, 5, 0.6) == ([], True)
    assert SQLPostRepository(empty.engine).search_posts_by_topic(empty.topics[0], agent) == []


def test_latest_opinion_follows_the_clock_not_the_round_ids(tmp_path):
    empty = World(tmp_path / "clock.db", empty=True)
    agent = empty.users[0]
    with Session(empty.engine) as session:
        topic = str(uuid.uuid4())
        session.add(Interest(iid=topic, interest="clock"))
        session.add_all([Round(id="f" * 36, day=100, hour=0), Round(id="0" * 36, day=101, hour=0)])
        session.commit()
    repo = SQLInterestRepository(empty.engine)
    assert repo.add_agent_opinion(agent, "f" * 36, topic, 0.1)
    assert repo.add_agent_opinion(agent, "0" * 36, topic, 0.9)

    assert repo.get_latest_agent_opinion(agent, topic) == 0.9
