"""New agents, the population file and churn."""

import json
import logging
import random
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import YSimulator.YClient.simulation.lifecycle_manager as lifecycle
from YSimulator.YClient.agent_management.population_file import write_json
from YSimulator.YClient.agent_management.population_loader import PopulationLoader
from YSimulator.YClient.agent_manager import add_agent_to_population_file
from YSimulator.YClient.classes.ray_models import AgentProfile
from YSimulator.YServer.classes.models import Agent_Opinion, Base, Round, User_mgmt
from YSimulator.YServer.repositories.sql_repository import SQLUserRepository, _latest_opinion

PROFILE = dict(
    age=44,
    oe="high",
    language="it",
    nationality="IT",
    profession="Teacher",
    toxicity="high",
    cluster=2,
    education_level="phd",
    recsys_type="rchrono",
    frecsys_type="jaccard",
    interests=[["art"], [3]],
    opinions={"art": 0.8},
    stubborn_topics={"art": True},
    custom_features={"pet": "cat"},
)


def test_a_new_agent_has_every_attribute_of_its_template(tmp_path):
    template = AgentProfile(id="t", username="template", gender="female", **PROFILE)
    page = AgentProfile(id="p", username="page", is_page=1, feed_url="http://example.org/rss")
    (tmp_path / "agent_population.json").write_text('{"agents": []}')
    manager = lifecycle.LifecycleManager.__new__(lifecycle.LifecycleManager)
    manager.__dict__.update(
        new_agents_enabled=True,
        percentage_new_agents=0.5,
        probability_new_agents=1.0,
        agent_profiles=[template, page],
        config_path=tmp_path,
        client_id="c",
        server=MagicMock(),
        logger=logging.getLogger("test"),
    )
    random.seed(0)
    with patch.object(lifecycle.ray, "get", lambda value, **k: value):
        assert manager.evaluate_new_agents("round-1") == 1

    new = manager.agent_profiles[-1]
    assert {name: getattr(new, name) for name in PROFILE} == PROFILE
    assert new.id != "t" and new.username != "template" and new.is_page == 0
    assert new.interests is not template.interests

    saved = json.loads((tmp_path / "agent_population.json").read_text())
    loader = PopulationLoader(tmp_path, "c", logging.getLogger("test"))
    reloaded = loader.create_agents_from_config(saved)[0]
    assert {name: getattr(reloaded, name) for name in PROFILE} == PROFILE


def test_both_writers_save_the_same_entry(tmp_path):
    agent = AgentProfile(id="a", username="a", **PROFILE)
    path = tmp_path / "agent_population.json"
    entries = []
    for write in (
        lambda: add_agent_to_population_file(agent, tmp_path, "c", logging.getLogger("test")),
        lambda: PopulationLoader(
            tmp_path, "c", logging.getLogger("test")
        ).add_agent_to_population_file(agent),
    ):
        path.write_text("{}")
        write()
        entries.append(json.loads(path.read_text())["agents"])

    assert entries[0] == entries[1] and entries[0][0]["recsys_type"] == "rchrono"


def test_an_interrupted_write_keeps_the_old_file(tmp_path):
    path = tmp_path / "agent_population.json"
    path.write_text('{"agents": [1]}')
    path.chmod(0o640)
    try:
        write_json(path, {"agents": [object()]})
    except TypeError:
        pass

    assert path.read_text() == '{"agents": [1]}'
    write_json(path, {"agents": [2]})
    assert json.loads(path.read_text()) == {"agents": [2]} and path.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [path]


def test_an_agent_that_left_is_not_churned_again():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        for name, left_on in (("stays", None), ("left", "round-10")):
            session.add(
                User_mgmt(id=name, username=name, password="p", last_active_day=1, left_on=left_on)
            )
        session.commit()

    assert SQLUserRepository(engine).get_inactive_agents(100, 5) == ["stays"]


def test_of_two_opinions_of_a_round_the_one_written_last_is_the_latest():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Round(id="r", day=1, hour=1))
        # The ids are random: here the one written last sorts first
        for row_id, value in (("z", 0.1), ("a", 0.9)):
            session.add(
                Agent_Opinion(id=row_id, agent_id="u", tid="r", topic_id="t", opinion=value)
            )
            session.flush()
        session.commit()

    with Session(engine) as session:
        assert _latest_opinion(session, "u", "t").opinion == 0.9
