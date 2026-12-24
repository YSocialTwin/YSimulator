"""Configuration values that must reach the code that acts on them."""

import logging
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from run_server import build_server_simulation_config
from YSimulator.YClient.simulation.follow_decay_manager import FollowDecayManager
from YSimulator.YServer.classes.models import Base, Round, User_mgmt
from YSimulator.YServer.repositories.sql_repository import SQLUserRepository
from YSimulator.YServer.server import OrchestratorServer

DECAY = {"enabled": True, "half_life_rounds": 24, "min_probability_ratio": 0.0}


def _manager(users, rounds):
    server = MagicMock()
    server.get_user.remote.side_effect = lambda agent_id: users.get(agent_id)
    server.get_round_info.remote.side_effect = lambda round_id: rounds.get(round_id)
    return server, FollowDecayManager(server, dict(DECAY), logging.getLogger("test"))


def test_decay_uses_the_join_round_the_server_assigned():
    server, manager = _manager({"a": {"joined_on": "r1"}}, {"r1": {"day": 1, "hour": 1}})
    with patch(
        "YSimulator.YClient.simulation.follow_decay_manager.ray.get", side_effect=lambda x: x
    ):
        assert manager.get_decay_multiplier(None, 2, 1, agent_id="a") == 0.5
        assert manager.get_decay_multiplier(None, 3, 1, agent_id="a") == 0.25
    assert server.get_user.remote.call_count == 1


def test_build_server_config_keeps_logging():
    config = {"logging": {"enable_request_log": False}}
    assert build_server_simulation_config(config)["logging"] == {"enable_request_log": False}


def test_first_client_sets_the_server_calendar():
    cls = OrchestratorServer.__ray_metadata__.modified_class
    server = cls.__new__(cls)
    server.logger = MagicMock()
    for name in ("round_manager", "content_recommender", "interest_manager", "db"):
        setattr(server, name, MagicMock())

    server._apply_client_calendar("one", 12, 48)
    server._apply_client_calendar("two", 24, None)

    assert server.num_slots_per_day == 12
    assert server.round_manager.num_slots_per_day == 12
    assert server.content_recommender.num_slots_per_day == 12
    assert server.interest_manager.attention_window == 48
    server.logger.warning.assert_called_once()


def test_sql_user_carries_the_join_round(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'users.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Round(id="r1", day=1, hour=1))
        session.add(User_mgmt(id="a", username="a", password="p", joined_on="r1"))
        session.commit()

    repository = SQLUserRepository(engine, logging.getLogger("test"))

    assert repository.get_user("a")["joined_on"] == "r1"


def test_a_join_round_of_another_run_is_replaced():
    cls = OrchestratorServer.__ray_metadata__.modified_class
    server = cls.__new__(cls)
    server.round_manager = MagicMock(current_round_id="now")
    server.get_round_info = {"known": {"day": 1, "hour": 2}}.get

    assert server._join_round_for("known") == "known"
    assert server._join_round_for("from-another-run") == "now"
    assert server._join_round_for(None) == "now"
