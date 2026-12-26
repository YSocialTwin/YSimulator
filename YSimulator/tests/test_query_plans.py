"""
The queries of a long run must not read whole tables that grow with the simulated days, and
databases made by an earlier version must get the indexes.
"""

import re
from contextlib import contextmanager

import pytest
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.recsys import content_recsys_db as feeds
from YSimulator.YServer.repositories import sql_repository
from YSimulator.YServer.repositories.sql_repository import SQLInterestRepository, SQLPostRepository
from YSimulator.YServer.schema_migrations import ensure_moderation_schema


@contextmanager
def plans(engine):
    """The SQLite plan of every SELECT run inside the block, one string per statement."""
    statements, found = [], []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield found
    finally:
        event.remove(engine, "before_cursor_execute", record)
    with engine.connect() as conn:
        for statement, parameters in statements:
            rows = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
            found.append(" | ".join(row[-1] for row in rows))


@pytest.mark.parametrize(
    "table,index",
    [("agent_opinion", "idx_agent_opinion_agent_topic"), ("post", "idx_post_comment_to")],
)
def test_index_is_added_to_an_existing_database(tmp_path, table, index):
    world = World(tmp_path / "old.db")
    with world.engine.begin() as conn:
        conn.execute(text(f"DROP INDEX {index}"))
    ensure_moderation_schema(world.engine)
    ensure_moderation_schema(world.engine)  # a second start changes nothing
    names = [i["name"] for i in inspect(world.engine).get_indexes(table)]
    assert names.count(index) == 1


def test_latest_opinion_uses_the_index(tmp_path):
    world = World(tmp_path / "w.db")
    with plans(world.engine) as found:
        SQLInterestRepository(world.engine).get_latest_agent_opinion(
            world.users[0], world.topics[0]
        )
    assert found and all("idx_agent_opinion_agent_topic" in plan for plan in found), found


def test_search_of_a_frequent_topic_starts_from_the_rounds(tmp_path, monkeypatch):
    monkeypatch.setattr(sql_repository, "TOPIC_SORT_LIMIT", 1)
    world = World(tmp_path / "w.db")
    with plans(world.engine) as found:
        SQLPostRepository(world.engine).search_posts_by_topic(world.topics[0], world.users[0], 10)
    assert len(found) == 3  # how frequent the topic is, the last day, the search
    assert "SCAN post " not in found[-1] + " " and "TEMP B-TREE" not in found[-1], found[-1]


def test_both_ways_of_searching_a_topic_agree(tmp_path, monkeypatch):
    world = World(tmp_path / "w.db")
    repo = SQLPostRepository(world.engine)
    rounds = dict(_post_rounds(world.engine))

    def found(limit, days=7):
        monkeypatch.setattr(sql_repository, "TOPIC_SORT_LIMIT", limit)
        monkeypatch.setattr(sql_repository, "TOPIC_SCAN_DAYS", days)
        return [
            [rounds[p] for p in repo.search_posts_by_topic(topic, user, 40)]
            for topic in world.topics
            for user in world.users[:5]
        ]

    assert found(1) == found(10**9)
    assert found(1, days=1) == found(10**9)  # one day has not enough posts: the rest too


def _post_rounds(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT id, round FROM post")).all()


@pytest.mark.parametrize(
    "feed",
    [
        "random",
        "rchrono",
        "rchrono_popularity",
        "rchrono_followers",
        "rchrono_followers_popularity",
        "rchrono_comments",
        "common_interests",
        "common_user_interests",
        "similar_users_react",
        "similar_users_posts",
    ],
)
def test_feeds_start_from_the_visible_rounds(tmp_path, feed):
    world = World(tmp_path / "w.db")
    args = [world.users[0], 5, 0, 10]
    if "followers" in feed or "interests" in feed:
        args.append(0.6)
    with plans(world.engine) as found, Session(world.engine) as session:
        assert getattr(feeds, f"recommend_{feed}")(session, *args)
    assert found
    for plan in found:
        for step in plan.replace("TABLE ", "").split(" | "):
            # "post" or its alias of the comments, read whole or indexed on the fly
            assert not re.match(
                r"(SCAN post(_\d)?\b|SEARCH post(_\d)? USING AUTOMATIC)", step
            ), plan
