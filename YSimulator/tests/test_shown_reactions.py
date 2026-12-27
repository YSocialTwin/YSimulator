"""The reactions of the agents, as the frontend shows them."""

import pytest

from ysocial_platform.reactions import DISLIKE_TYPES, LIKE_TYPES, shown_reaction


@pytest.mark.parametrize(
    "stored,shown",
    [
        ("LIKE", "like"),
        ("LOVE", "like"),
        ("LAUGH", "like"),
        ("like", "like"),
        ("ANGRY", "dislike"),
        ("SAD", "dislike"),
        ("dislike", "dislike"),
        ("IGNORE", None),
        (None, None),
    ],
)
def test_stored_reaction_is_shown_as_like_or_dislike(stored, shown):
    assert shown_reaction(stored) == shown


def test_the_two_groups_do_not_overlap():
    assert not set(LIKE_TYPES) & set(DISLIKE_TYPES)
