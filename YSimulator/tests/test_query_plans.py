"""
The queries of a long run must not read whole tables that grow with the simulated days, and
databases made by an earlier version must get the indexes.
"""

from contextlib import contextmanager

from sqlalchemy import event, inspect, text

from YSimulator.tests.recsys_fixture import World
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


def test_opinion_index_is_added_to_an_existing_database(tmp_path):
    world = World(tmp_path / "old.db")
    with world.engine.begin() as conn:
        conn.execute(text("DROP INDEX idx_agent_opinion_agent_topic"))
    ensure_moderation_schema(world.engine)
    ensure_moderation_schema(world.engine)  # a second start changes nothing
    names = [i["name"] for i in inspect(world.engine).get_indexes("agent_opinion")]
    assert names.count("idx_agent_opinion_agent_topic") == 1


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
    assert len(found) == 2  # how frequent the topic is, then the search
    for plan in found:
        assert "SCAN post " not in plan + " " and "TEMP B-TREE" not in plan, plan


def test_both_ways_of_searching_a_topic_agree(tmp_path, monkeypatch):
    world = World(tmp_path / "w.db")
    repo = SQLPostRepository(world.engine)
    rounds = dict(_post_rounds(world.engine))

    def found(limit):
        monkeypatch.setattr(sql_repository, "TOPIC_SORT_LIMIT", limit)
        return [
            [rounds[p] for p in repo.search_posts_by_topic(topic, user, 10)]
            for topic in world.topics
            for user in world.users[:5]
        ]

    assert found(1) == found(10**9)


def _post_rounds(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT id, round FROM post")).all()
