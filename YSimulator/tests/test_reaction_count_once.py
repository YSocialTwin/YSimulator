"""A reaction raises the reaction count of its post by one."""

import logging
from unittest.mock import Mock

from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.action_processors.reaction_processor import ReactionProcessor
from YSimulator.YServer.classes.models import Post
from YSimulator.YServer.repositories.sql_repository import SQLPostRepository
from YSimulator.YServer.services.post_service import PostService


def test_one_reaction_counts_once(tmp_path):
    world = World(tmp_path / "w.db")
    post = next(iter(world.posts))
    service = PostService(SQLPostRepository(world.engine), logger=logging.getLogger(__name__))
    processor = ReactionProcessor.__new__(ReactionProcessor)
    processor.services = Mock(post_service=service)
    processor.logger = logging.getLogger(__name__)
    processor._save_reaction_sentiment = Mock()

    def count():
        with Session(world.engine) as session:
            return session.get(Post, post).reaction_count

    before = count()
    action = Mock(agent_id=world.users[0], target_post_id=post, action_type="LIKE")
    assert processor.process(action, Mock(current_round_id=next(iter(world.rounds)))).success
    assert count() == before + 1
