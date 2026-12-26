"""The SQL hybrid linear ranker scores as its formula says, with a fixed number of queries."""

import math
from collections import Counter
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from YSimulator.tests.recsys_fixture import World
from YSimulator.YServer.recsys import content_recsys_db as C

MODULE = "YSimulator.YServer.recsys.content_recsys_db"


def expected_scores(world, agent):
    """The score of every post of the others, computed in plain Python from the data."""
    now = max(d * 24 + h for d, h in world.rounds.values())
    followed = {o for _, o, f, action, _ in world.follows if f == agent and action == "follow"}
    interests = {t for _, u, t, _ in world.interests if u == agent}
    liked = [p for _, p, u, _ in world.reactions if u == agent]
    likes = Counter(world.posts[p]["user"] for p in liked)
    similar = {u for _, p, u, _ in world.reactions if p in liked and u != agent}
    follows = Counter(
        o for _, o, f, action, _ in world.follows if f in similar and action == "follow"
    )
    scores = {}
    for post, data in world.posts.items():
        author = data["user"]
        if author == agent:
            continue
        day, hour = world.rounds[data["round"]]
        topics = {t for _, p, t in world.post_topics if p == post}
        jaccard = len(interests & topics) / len(interests | topics) if interests and topics else 0
        affinity = math.log(1 + likes[author])
        scores[post] = (
            0.28 * math.exp(-(now - (day * 24 + hour)) / 10.0)
            + 0.25 * (author in followed)
            + 0.15 * affinity
            + 0.08 * affinity * C.RECENT_AFFINITY_DISCOUNT
            + 0.16 * jaccard
            + 0.08 * math.log(1 + follows[author])
        )
    return scores


def rank(session, world, agent, candidates, limit=10):
    """Run the ranker on a chosen set of candidates."""
    with patch(f"{MODULE}.recommend_rchrono_followers", return_value=candidates), patch(
        f"{MODULE}.recommend_rchrono_popularity", return_value=[]
    ), patch(f"{MODULE}.recommend_collaborative_user_user", return_value=([], False)):
        return C.recommend_hybrid_linear_ranker(session, agent, 1, 0, limit)[0]


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_ranking_matches_the_formula(tmp_path, seed):
    world = World(tmp_path / "w.db", seed=seed, posts=200)
    with Session(world.engine) as session:
        for agent in world.users:  # the last one has no follows, interests or reactions
            scores = expected_scores(world, agent)
            got = rank(session, world, agent, list(world.posts))
            assert [scores[p] for p in got] == pytest.approx(
                sorted(scores.values(), reverse=True)[:10]
            )


def test_queries_do_not_grow_with_the_candidates(tmp_path):
    world = World(tmp_path / "w.db", posts=300)
    statements = []
    event.listen(world.engine, "before_cursor_execute", lambda *args: statements.append(1))
    counts = []
    with Session(world.engine) as session:
        for size in (20, 300):
            statements.clear()
            rank(session, world, world.users[0], list(world.posts)[:size])
            counts.append(len(statements))
    assert counts[0] == counts[1] <= 9
