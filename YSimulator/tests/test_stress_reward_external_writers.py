"""Stress/reward variations written by external plugin agents count exactly once."""

import uuid
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import Base, Round, StressReward, User_mgmt
from YSimulator.YServer.server import OrchestratorServer

USER = "u1"


@pytest.fixture
def server(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(User_mgmt(id=USER, username="alice", password="x"))
        for hour in range(4):
            session.add(Round(id=f"r{hour}", day=0, hour=hour))
        session.commit()

    cls = OrchestratorServer.__ray_metadata__.modified_class
    instance = cls.__new__(cls)
    instance.db = MagicMock(engine=engine)
    instance.logger = MagicMock()
    instance.simulation_config = {"stress_reward": {"enabled": True}}
    return instance


def _vary(server, round_id, value):
    with Session(server.db.engine) as session:
        session.add(
            StressReward(
                id=str(uuid.uuid4()),
                uid=USER,
                variable="stress",
                value=value,
                type="variation",
                action="moderation:sanctioned",
                tid=round_id,
            )
        )
        session.commit()


@pytest.mark.parametrize("written_before_read", [True, False])
def test_variation_of_a_round_counts_once(server, written_before_read):
    if written_before_read:
        _vary(server, "r1", 0.2)
        assert server.get_stress_reward(USER, "r1")["stress"] == pytest.approx(0.2)
    else:
        assert server.get_stress_reward(USER, "r1")["stress"] == 0.0
        _vary(server, "r1", 0.2)

    assert server.get_stress_reward(USER, "r2")["stress"] == pytest.approx(0.2)
    assert server.get_stress_reward(USER, "r3")["stress"] == pytest.approx(0.2)
