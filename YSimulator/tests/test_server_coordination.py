"""Slow clients, Redis without social data, and server calls that always failed."""

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine

from YSimulator.YClient.simulation.simulator import Simulator
from YSimulator.YServer.classes.models import Base
from YSimulator.YServer.coordination.client_manager import ClientManager
from YSimulator.YServer.database_adapter import DatabaseServiceAdapter
from YSimulator.YServer.opinion_dynamics.opinion_handler import OpinionHandler
from YSimulator.YServer.recommendation.content_recommender import ContentRecommender
from YSimulator.YServer.recommendation.follow_recommender import FollowRecommender
from YSimulator.YServer.repositories.redis_repository import (
    RedisPostRepository,
    RedisUserRepository,
)
from YSimulator.YServer.repositories.sql_repository import SQLUserRepository
from YSimulator.YServer.server import OrchestratorServer

Server = OrchestratorServer.__ray_metadata__.modified_class


def stale(manager, client_id):
    manager.last_heartbeat[client_id] = time.time() - 1000
    manager.check_for_stale_clients()


def test_a_stale_client_that_answers_again_is_waited_for_again():
    manager = ClientManager(60)
    manager.register_client("slow", 1, 1, 1)
    stale(manager, "slow")
    assert manager.get_active_clients() == set()

    manager.heartbeat("slow")

    assert manager.get_active_clients() == {"slow"}


def test_a_client_that_finished_stays_finished():
    manager = ClientManager(60)
    manager.register_client("done", 1, 1, 1)
    stale(manager, "done")
    manager.complete_client("done")

    manager.heartbeat("done")

    assert manager.get_active_clients() == set()


def test_heartbeats_are_sent_while_a_slot_is_computed():
    simulator = Simulator.__new__(Simulator)
    sent = threading.Event()
    simulator.__dict__.update(
        client_id="c",
        heartbeat_interval=0.01,
        logger=logging.getLogger("test"),
        server=MagicMock(),
    )
    simulator.server.heartbeat.remote.side_effect = lambda *a: sent.set()

    done = simulator._start_keep_alive()
    try:
        assert sent.wait(5)
    finally:
        done.set()


def test_redis_mode_reads_the_social_data_from_sql():
    db = DatabaseServiceAdapter.__new__(DatabaseServiceAdapter)
    db.use_redis, db.redis_holds_social_data = True, False
    db.redis_client = MagicMock()
    db.user_service = MagicMock()
    content = ContentRecommender(db, visibility_rounds=10)
    content._get_recommendations_sql = MagicMock(return_value=["p"])
    follow = FollowRecommender(db)
    follow._get_suggestions_sql = MagicMock(return_value=["u"])
    opinions = OpinionHandler.__new__(OpinionHandler)
    opinions.db, opinions.logger = db, logging.getLogger("test")
    opinions._get_neighbors_opinions_sql = MagicMock(return_value=[0.5])

    assert content.get_recommended_posts("a", day=3, slot=5, limit=1) == ["p"]
    assert content._get_recommendations_sql.call_args.args[-2:] == (2, 19)
    assert follow.get_follow_suggestions("a", mode="CommonNeighbors") == ["u"]
    assert opinions.get_neighbors_opinions("a", "t") == [0.5]
    assert not db.redis_client.method_calls


def test_a_single_follow_reaches_the_repository():
    server = SimpleNamespace(db=MagicMock(), logger=logging.getLogger("test"))
    data = {"user_id": "b", "follower_id": "a", "action": "follow", "round": ""}

    assert Server.add_follow_relationship(server, data)
    server.db.add_follow.assert_called_once_with(data)


def test_health_check_of_a_working_database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    assert SQLUserRepository(engine).health_check()


def test_a_failing_action_does_not_drop_the_following_ones():
    server = MagicMock()
    server.recent_posts_cache = []
    server._federation_adapter = None
    server.action_router.route.side_effect = [
        RuntimeError("broken"),
        SimpleNamespace(success=True, new_ids=["p2"]),
    ]
    actions = [
        SimpleNamespace(agent_id=name, action_type="POST", crosspost=False) for name in ("a", "b")
    ]

    Server.submit_actions(server, "c", actions)

    assert server.recent_posts_cache == ["p2"]


@pytest.mark.parametrize("raw", [str, str.encode])
def test_redis_repositories_do_not_use_attributes_they_lack(raw):
    client = MagicMock()
    client.smembers.return_value = [raw("idle"), raw("left")]
    client.hgetall.side_effect = [
        {raw("last_active_day"): raw("1")},
        {raw("last_active_day"): raw("1"), raw("left_on"): raw("round-3")},
        {raw("user_id"): raw("u")},
    ]

    assert RedisUserRepository(client).get_inactive_agents(100, 5) == ["idle"]
    assert RedisPostRepository(client).get_mention_by_id("m")["mentioned_user_id"] == "u"
