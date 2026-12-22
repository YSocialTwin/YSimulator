"""A client's duration counts from the day it first joined, also after a restart."""

import pytest
from sqlalchemy import create_engine

from YSimulator.YServer.coordination.client_runs import ClientRunStore


@pytest.fixture
def engine(tmp_path):
    return create_engine(f"sqlite:///{tmp_path / 'database_server.db'}")


def test_restart_keeps_the_first_day(engine):
    assert ClientRunStore(engine, restored_day=1).first_day("exp:cl1", 1) == 1

    restarted = ClientRunStore(engine, restored_day=302)

    assert restarted.first_day("exp:cl1", 302) == 1


def test_late_client_counts_from_the_day_it_joins(engine):
    store = ClientRunStore(engine, restored_day=1)
    store.first_day("exp:cl1", 1)
    assert store.first_day("exp:cl2", 10) == 10

    assert ClientRunStore(engine, restored_day=40).first_day("exp:cl2", 40) == 10


def test_database_without_records_assumes_day_one(engine):
    store = ClientRunStore(engine, restored_day=200)

    assert store.first_day("exp:cl1", 200) == 1
