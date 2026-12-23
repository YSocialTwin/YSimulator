"""Daily use of the content recommenders, written where log rotation does not reach."""

import csv

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import Base, Follow, Post, Round
from YSimulator.YServer.recommendation.usage import RecsysUsage, followed_posts, recorded_mode


def _rows(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return [tuple(row.values()) for row in csv.DictReader(handle)]


def test_one_row_per_day_and_recommender(tmp_path):
    usage = RecsysUsage(tmp_path, 1, 1)
    usage.record(1, "rchrono", 5)
    usage.record(1, "rchrono", 3)
    usage.record(1, "collaborative_user_user-Random", 5)
    usage.record(1, "rchrono", 5)
    usage.record(2, "rchrono", 4)
    usage.flush()
    assert _rows(usage.path) == [
        ("1", "collaborative_user_user-Random", "1", "5", "25.0", "", ""),
        ("1", "rchrono", "3", "13", "75.0", "", ""),
        ("2", "rchrono", "1", "4", "100.0", "", ""),
    ]


def test_a_resumed_simulation_keeps_its_history_and_a_new_one_does_not(tmp_path):
    first = RecsysUsage(tmp_path, 1, 1)
    first.record(1, "random", 2)
    first.record(2, "random", 2)
    first.flush()

    resumed = RecsysUsage(tmp_path, 2, 5)
    resumed.record(2, "random", 3)
    resumed.flush()
    assert _rows(resumed.path) == [
        ("1", "random", "1", "2", "100.0", "", ""),
        ("2", "random", "2", "5", "100.0", "", ""),
    ]

    again = RecsysUsage(tmp_path, 1, 1)
    again.record(1, "random", 1)
    again.flush()
    assert _rows(again.path) == [("1", "random", "1", "1", "100.0", "", "")]


def test_the_posts_by_followed_authors_are_counted_and_a_cold_page_says_what_filled_it(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([Round(id="r1", day=1, hour=1), Round(id="r2", day=1, hour=2)])
        session.add_all(
            [
                Post(id=f"p{n}", user_id=author, tweet="t", round="r1")
                for n, author in enumerate("bbcd")
            ]
        )
        session.add_all(
            [
                Follow(id="1", follower_id="a", user_id="b", action="follow", round=""),
                Follow(id="2", follower_id="a", user_id="c", action="follow", round="r1"),
                Follow(id="3", follower_id="a", user_id="c", action="unfollow", round="r2"),
            ]
        )
        session.commit()
    page = ["p0", "p1", "p2", "p3"]
    assert followed_posts(engine, "a", page) == 2  # b only: c was unfollowed
    assert followed_posts(engine, "nobody", page) == 0
    assert followed_posts(None, "a", page) is None

    assert recorded_mode("ReverseChronoFollowers", 0) == "ReverseChronoFollowers-ReverseChrono"
    assert (
        recorded_mode("ReverseChronoFollowersPopularity", 0)
        == "ReverseChronoFollowersPopularity-ReverseChronoPopularity"
    )
    assert recorded_mode("ReverseChronoFollowers", 1) == "ReverseChronoFollowers"
    assert recorded_mode("ReverseChronoFollowers", None) == "ReverseChronoFollowers"
    assert recorded_mode("random", 0) == "random"

    usage = RecsysUsage(tmp_path, 1, 1)
    usage.record(1, "random", 4, 1)
    usage.record(1, "random", 4, 2)
    usage.flush()
    assert _rows(usage.path) == [("1", "random", "2", "8", "100.0", "3", "37.5")]


def test_a_file_without_the_followed_count_stays_unknown_when_resumed(tmp_path):
    (tmp_path / "recsys_usage.csv").write_text(
        "day,recommender,requests,posts,share\n1,random,1,4,100.0\n", encoding="utf-8"
    )
    usage = RecsysUsage(tmp_path, 1, 5)
    usage.record(1, "random", 4, 2)
    usage.flush()
    assert _rows(usage.path) == [("1", "random", "2", "8", "100.0", "", "")]


def test_the_server_can_reach_what_it_calls_on_every_answer():
    from YSimulator.YServer import server

    assert server.followed_posts is followed_posts and server.recorded_mode is recorded_mode
