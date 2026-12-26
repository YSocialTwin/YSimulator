"""
Counters written with one statement end with the values the read-then-write gave.
"""

from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.classes.models import Post, User_mgmt
from YSimulator.YServer.repositories.sql_repository import SQLPostRepository, SQLUserRepository


def _value(world, model, key, column):
    with Session(world.engine) as session:
        return getattr(session.get(model, key), column)


def _set(world, model, key, column, value):
    with Session(world.engine) as session:
        setattr(session.get(model, key), column, value)
        session.commit()


def test_reaction_count_goes_up_by_one_also_from_empty(tmp_path):
    world = World(tmp_path / "w.db")
    repository = SQLPostRepository(world.engine)
    with Session(world.engine) as session:
        post, other = [row[0] for row in session.query(Post.id).limit(2)]
    before = _value(world, Post, other, "reaction_count")
    _set(world, Post, post, "reaction_count", None)

    for expected in (1, 2, 3):
        assert repository.increment_post_reaction_count(post) is True
        assert _value(world, Post, post, "reaction_count") == expected
    assert _value(world, Post, other, "reaction_count") == before
    assert repository.increment_post_reaction_count("no such post") is False


def test_last_active_day(tmp_path):
    world = World(tmp_path / "w.db")
    repository = SQLUserRepository(world.engine)
    agent, other = world.users[:2]
    _set(world, User_mgmt, agent, "last_active_day", None)
    before = _value(world, User_mgmt, other, "last_active_day")

    for day in (4, 4, 5, 3):
        assert repository.update_agent_last_active_day(agent, day) is True
        assert _value(world, User_mgmt, agent, "last_active_day") == day
    assert _value(world, User_mgmt, other, "last_active_day") == before
    assert repository.update_agent_last_active_day("no such agent", 1) is False
