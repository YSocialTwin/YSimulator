"""The share of a page kept for followed authors: from the configuration to the query."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import Base, Follow, Post, Round
from YSimulator.YServer.recsys import content_recsys_db as recsys

CLIENT = Path(__file__).resolve().parents[1] / "YClient"


@pytest.fixture
def session():
    """Ten older posts by "friend" and "former", ten newer ones by a stranger."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add_all([Round(id=f"r{d}", day=d, hour=0) for d in (1, 2, 3)])
        for author, day in (("friend", 1), ("former", 1), ("stranger", 2)):
            s.add_all(
                Post(
                    id=f"{author}{i}", user_id=author, round=f"r{day}", reaction_count=0, tweet="x"
                )
                for i in range(10)
            )
        s.add_all(
            [
                Follow(id="1", follower_id="me", user_id="friend", action="follow"),
                Follow(id="2", follower_id="me", user_id="former", action="follow"),
                Follow(id="3", follower_id="me", user_id="former", action="unfollow", round="r3"),
            ]
        )
        s.commit()
        yield s


def test_an_unfollowed_account_is_no_longer_followed(session):
    assert recsys.followed_ids(session, "me") == {"friend"}


@pytest.mark.parametrize(
    "name", ["recommend_rchrono_followers", "recommend_rchrono_followers_popularity"]
)
@pytest.mark.parametrize("ratio, kept", [(0.2, 2), (0.5, 5), (1.0, 10)])
def test_the_ratio_sets_how_many_posts_of_a_page_are_reserved(session, name, ratio, kept):
    page = getattr(recsys, name)(session, "me", 0, 0, 10, ratio)
    assert sum(post.startswith("friend") for post in page[:kept]) == kept
    assert not any(post.startswith("former") for post in page[:kept])
    assert len(page) == 10


@pytest.mark.parametrize("generator", ["read_generator.py", "comment_generator.py"])
def test_the_generators_hand_the_configured_ratio_to_the_recommender(generator):
    source = (CLIENT / "action_generators" / generator).read_text(encoding="utf-8")
    assert 'recsys.followers_ratio = self.context.recsys_settings.get("followers_ratio"' in source


def test_the_client_reads_the_ratio_from_the_agents_section():
    source = (CLIENT / "client.py").read_text(encoding="utf-8")
    assert 'agents_config.get("reading_from_follower_ratio", 0.6)' in source
    assert '"followers_ratio": self.reading_from_follower_ratio' in source
