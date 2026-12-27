"""LOVE and LAUGH are positive signals for the recommenders, like LIKE."""

from unittest.mock import MagicMock

import pytest

from YSimulator.YServer.reaction_types import LIKE_TYPES
from YSimulator.YServer.repositories.redis_repository import RedisPostRepository


def test_like_types_cover_both_casings():
    assert set(LIKE_TYPES) == {"LIKE", "LOVE", "LAUGH", "like", "love", "laugh"}


@pytest.mark.parametrize(
    "kind,indexed",
    [
        ("LIKE", True),
        ("LOVE", True),
        ("LAUGH", True),
        ("like", True),
        ("ANGRY", False),
        ("SAD", False),
        ("dislike", False),
    ],
)
def test_redis_indexes_only_positive_reactions(kind, indexed):
    repo = RedisPostRepository.__new__(RedisPostRepository)
    repo.redis_client = MagicMock()
    repo._redis_key = lambda prefix, key: f"{prefix}:{key}"
    repo.logger = MagicMock()

    assert repo.add_interaction({"id": "r1", "type": kind, "post_id": "p", "user_id": "u"})

    assert repo.redis_client.sadd.called is indexed
