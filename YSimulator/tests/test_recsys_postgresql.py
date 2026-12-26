"""
The SQL feeds on PostgreSQL return what they return on SQLite.

Runs only with a database that may be emptied:
``YSIM_TEST_POSTGRES_URL=postgresql://user:password@host/name pytest ...``
"""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.classes.models import Base
from YSimulator.YServer.recsys import content_recsys_db as feeds
from YSimulator.YServer.schema_migrations import ensure_moderation_schema

URL = os.environ.get("YSIM_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="YSIM_TEST_POSTGRES_URL is not set")


@pytest.fixture(scope="module")
def engines(tmp_path_factory):
    world = World(tmp_path_factory.mktemp("pg") / "w.db")
    postgres = create_engine(URL)
    Base.metadata.drop_all(postgres)
    Base.metadata.create_all(postgres)
    ensure_moderation_schema(postgres)
    with world.engine.connect() as source, postgres.begin() as target:
        target.execute(text("SET session_replication_role = replica"))  # any insertion order
        for table in Base.metadata.sorted_tables:
            rows = [dict(row._mapping) for row in source.execute(table.select())]
            if rows:
                target.execute(table.insert(), rows)
    yield world, postgres
    Base.metadata.drop_all(postgres)
    postgres.dispose()


@pytest.mark.parametrize(
    "feed",
    [
        "rchrono",
        "rchrono_popularity",
        "rchrono_followers",
        "rchrono_followers_popularity",
        "rchrono_comments",
        "common_interests",
        "common_user_interests",
        "collaborative_user_user",
        "collaborative_item_item",
        "content_based_features",
        "content_based_vector",
        "similar_users_react",
        "similar_users_posts",
    ],
)
def test_feed_on_postgresql(engines, feed):
    world, postgres = engines
    args = [world.users[0], 3, 0, 10]
    if "followers" in feed or "interests" in feed:
        args.append(0.6)
    found = []
    for engine in (world.engine, postgres):
        with Session(engine) as session:
            result = getattr(feeds, f"recommend_{feed}")(session, *args)
        posts, fallback = result if isinstance(result, tuple) else (result, False)
        found.append(fallback or [world.when(post) for post in posts])
    assert found[0] == found[1]
