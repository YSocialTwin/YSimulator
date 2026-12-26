"""
The client's local answers are the ones the server would give.
"""

from unittest.mock import MagicMock, patch

from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YClient import server_reads
from YSimulator.YServer.classes.models import Mention
from YSimulator.YServer.repositories.sql_repository import SQLPostRepository


def _server(**answers):
    server = MagicMock()
    for name, answer in answers.items():
        getattr(server, name).remote.side_effect = answer
    return server


def _ask(function, *args, **kwargs):
    with patch("ray.get", side_effect=lambda value: value):
        return function(*args, **kwargs)


def test_answers_are_asked_once_and_copies_returned():
    server = _server(
        get_post=lambda post, client_id=None: {"id": post, "tweet": "hello"},
        get_post_topics=lambda post, client_id=None: ["t1"],
        get_topic_name_from_id=lambda topic, client_id=None: f"name of {topic}",
        get_topic_id_by_name=lambda name: f"id of {name}",
    )
    for _ in range(3):
        post = _ask(server_reads.get_post, server, "p", "c")
        assert post == {"id": "p", "tweet": "hello"}
        post["tweet"] = "changed by the caller"
        topics = _ask(server_reads.get_post_topics, server, "p", "c")
        assert topics == ["t1"]
        topics.append("changed by the caller")
        assert _ask(server_reads.get_topic_name_from_id, server, "t1", "c") == "name of t1"
        assert _ask(server_reads.get_topic_id_by_name, server, "news") == "id of news"
    server.get_post.remote.assert_called_once_with("p", client_id="c")
    server.get_post_topics.remote.assert_called_once_with("p", client_id="c")
    server.get_topic_name_from_id.remote.assert_called_once_with("t1", client_id="c")
    server.get_topic_id_by_name.remote.assert_called_once_with("news")


def test_what_was_not_found_is_asked_again():
    posts, topics, ids = [None, {"id": "p"}], [[], ["t"]], [None, "i"]
    server = _server(
        get_post=lambda *_: posts.pop(0),
        get_post_topics=lambda *_: topics.pop(0),
        get_topic_id_by_name=lambda *_: ids.pop(0),
    )
    assert [_ask(server_reads.get_post, server, "p") for _ in range(2)] == [None, {"id": "p"}]
    assert [_ask(server_reads.get_post_topics, server, "p") for _ in range(2)] == [[], ["t"]]
    assert [_ask(server_reads.get_topic_id_by_name, server, "x") for _ in range(2)] == [None, "i"]


def test_each_server_has_its_own_memory_and_the_posts_are_limited(monkeypatch):
    monkeypatch.setattr(server_reads, "MAX_POSTS", 2)
    first = _server(get_post=lambda post: {"server": 1, "id": post})
    second = _server(get_post=lambda post: {"server": 2, "id": post})
    assert _ask(server_reads.get_post, first, "a")["server"] == 1
    assert _ask(server_reads.get_post, second, "a")["server"] == 2
    for post in ("b", "c", "a"):
        _ask(server_reads.get_post, first, post)
    assert first.get_post.remote.call_count == 4  # "a" had made room for "c"


def test_only_agents_known_to_have_no_mention_are_skipped():
    server = MagicMock()
    assert server_reads.may_have_mentions(server, "a")  # nothing known yet
    server_reads.set_pending_mentions(server, ["a", "b"], ["b"])
    assert not server_reads.may_have_mentions(server, "a")
    assert server_reads.may_have_mentions(server, "b")
    assert server_reads.may_have_mentions(server, "joined later")
    server_reads.set_pending_mentions(server)
    assert server_reads.may_have_mentions(server, "a")


def test_the_agents_with_mentions_are_those_with_an_unreplied_one(tmp_path):
    world = World(tmp_path / "w.db")
    with Session(world.engine) as session:
        post = next(iter(world.rounds))
        for number, user in enumerate(world.users[:6]):
            session.add(Mention(id=f"m{number}", user_id=user, post_id=post, answered=number % 2))
        session.commit()
    repository = SQLPostRepository(world.engine)

    together = repository.get_users_with_unreplied_mentions(world.users)
    one_by_one = [user for user in world.users if repository.get_unreplied_mentions(user)]
    assert sorted(together) == sorted(one_by_one) and together

    many = [f"nobody-{number}" for number in range(40_000)] + world.users
    assert sorted(repository.get_users_with_unreplied_mentions(many)) == sorted(together)


def test_a_failed_query_is_unknown_and_not_nobody(tmp_path):
    world = World(tmp_path / "w.db")
    Mention.__table__.drop(world.engine)
    assert SQLPostRepository(world.engine).get_users_with_unreplied_mentions(world.users) is None
