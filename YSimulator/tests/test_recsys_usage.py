"""Daily use of the content recommenders, written where log rotation does not reach."""

import csv

from YSimulator.YServer.recommendation.usage import RecsysUsage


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
        ("1", "collaborative_user_user-Random", "1", "5", "25.0"),
        ("1", "rchrono", "3", "13", "75.0"),
        ("2", "rchrono", "1", "4", "100.0"),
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
        ("1", "random", "1", "2", "100.0"),
        ("2", "random", "2", "5", "100.0"),
    ]

    again = RecsysUsage(tmp_path, 1, 1)
    again.record(1, "random", 1)
    again.flush()
    assert _rows(again.path) == [("1", "random", "1", "1", "100.0")]
