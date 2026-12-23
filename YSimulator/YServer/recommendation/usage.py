"""
How much each content recommender was used, day by day.

The database keeps what was recommended, not how, and the server logs that say it are
rotated away on long runs. This keeps one row per simulated day and recommender in
``logs/recsys_usage.csv``, which is never rotated: the answers that had something
(``requests``), the posts they recommended (``posts``) and the percentage of the day's
answers they are (``share``). ``followed_posts`` and ``followed_share`` count how many of those
posts are by accounts the reader follows, for every recommender.

A mode with a suffix had nothing of its own to propose yet, and says what answered instead:
``-Random`` (random posts) or, for the recommenders that read from followed authors, the global
ordering they fill the page with (``-ReverseChrono``, ``-ReverseChronoPopularity``). The
recommendations themselves do not depend on any of this.
"""

import csv
import logging
import os
import threading
from pathlib import Path
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import Follow, Post, Round

FILE_NAME = "recsys_usage.csv"
COLUMNS = ["day", "recommender", "requests", "posts", "share", "followed_posts", "followed_share"]

# The global ordering behind each recommender that reads from followed authors.
GLOBAL_OF = {
    "ReverseChronoFollowers": "ReverseChrono",
    "ReverseChronoFollowersPopularity": "ReverseChronoPopularity",
}


def followed_posts(engine, agent_id: str, post_ids: List[str]) -> Optional[int]:
    """
    How many of ``post_ids`` are by accounts that ``agent_id`` follows now.

    Returns None when it cannot be told. Never raises: this is bookkeeping.
    """
    try:
        with Session(engine) as session:
            rows = (
                session.query(Follow.user_id, Follow.action)
                .outerjoin(Round, Follow.round == Round.id)
                .filter(Follow.follower_id == agent_id)
                # The initial network has no round: it comes first.
                .order_by(Round.day.asc().nulls_first(), Round.hour.asc().nulls_first())
                .all()
            )
            latest = dict((user_id, action) for user_id, action in rows)
            followed = {user_id for user_id, action in latest.items() if action == "follow"}
            if not followed:
                return 0
            authors = dict(session.query(Post.id, Post.user_id).filter(Post.id.in_(post_ids)).all())
        return sum(authors.get(post_id) in followed for post_id in post_ids)
    except Exception:
        return None


def recorded_mode(mode: str, followed: Optional[int]) -> str:
    """The name an answer is counted under: a page with no followed post came from the global one."""
    if followed == 0 and mode in GLOBAL_OF:
        return f"{mode}-{GLOBAL_OF[mode]}"
    return mode


def _add(total: Optional[int], more: Optional[int]) -> Optional[int]:
    """A sum with an unknown term is unknown."""
    return None if total is None or more is None else total + more


def _share(part: int, whole: int) -> float:
    return round(100 * part / whole, 2) if whole else 0.0


class RecsysUsage:
    """Counters per (day, recommender), written out as one small CSV file."""

    def __init__(self, folder: Path, day: int, slot: int, logger: Optional[logging.Logger] = None):
        """
        Args:
            folder: Folder of the file
            day: Day the simulation starts or resumes from
            slot: Slot the simulation starts or resumes from
            logger: Logger instance
        """
        self.path = Path(folder) / FILE_NAME
        self.logger = logger or logging.getLogger(__name__)
        self._lock = threading.Lock()
        self._counts: Dict[tuple, List[Optional[int]]] = {}
        self._changed = False
        # A simulation that starts from the beginning has no history: an older file belongs to
        # a run whose database was emptied. A resumed one keeps what precedes the day it resumes.
        if (day, slot) != (1, 1):
            self._load(day)

    def _load(self, day: int) -> None:
        try:
            with open(self.path, newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    if int(row["day"]) <= day:
                        self._counts[(int(row["day"]), row["recommender"])] = [
                            int(row["requests"]),
                            int(row["posts"]),
                            # Older files did not count it.
                            int(row["followed_posts"]) if row.get("followed_posts") else None,
                        ]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.logger.warning(f"Could not read {self.path}: {error}")

    def record(
        self, day: int, recommender: str, posts: int, followed: Optional[int] = None
    ) -> None:
        """Count one answer of ``posts`` recommendations, ``followed`` of them by followed authors."""
        with self._lock:
            counts = self._counts.setdefault((day, recommender), [0, 0, 0])
            counts[0] += 1
            counts[1] += posts
            counts[2] = _add(counts[2], followed)
            self._changed = True

    def flush(self) -> None:
        """Rewrite the file if something was counted since the last time. Never raises."""
        with self._lock:
            if not self._changed:
                return
            totals: Dict[int, int] = {}
            for (day, _), (requests, _, _) in self._counts.items():
                totals[day] = totals.get(day, 0) + requests
            temporary = self.path.with_name(self.path.name + ".tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(temporary, "w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle, lineterminator="\n")
                    writer.writerow(COLUMNS)
                    for (day, name), (requests, posts, followed) in sorted(self._counts.items()):
                        known = followed is not None
                        writer.writerow(
                            [day, name, requests, posts, _share(requests, totals[day])]
                            + ([followed, _share(followed, posts)] if known else ["", ""])
                        )
                os.replace(temporary, self.path)
                self._changed = False
            except OSError as error:
                self.logger.warning(f"Could not write {self.path}: {error}")
