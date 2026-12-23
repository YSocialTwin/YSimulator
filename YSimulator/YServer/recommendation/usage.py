"""
How much each content recommender was used, day by day.

The database keeps what was recommended, not how, and the server logs that say it are
rotated away on long runs. This keeps one row per simulated day and recommender in
``logs/recsys_usage.csv``, which is never rotated: the answers that had something
(``requests``), the posts they recommended (``posts``) and the percentage of the day's
answers they are (``share``). A mode ending in ``-Random`` is the random fallback of a
recommender that had nothing of its own to propose yet.
"""

import csv
import logging
import os
import threading
from pathlib import Path
from typing import Dict, List, Optional

FILE_NAME = "recsys_usage.csv"
COLUMNS = ["day", "recommender", "requests", "posts", "share"]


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
        self._counts: Dict[tuple, List[int]] = {}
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
                        ]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.logger.warning(f"Could not read {self.path}: {error}")

    def record(self, day: int, recommender: str, posts: int) -> None:
        """Count one answer of ``posts`` recommendations."""
        with self._lock:
            counts = self._counts.setdefault((day, recommender), [0, 0])
            counts[0] += 1
            counts[1] += posts
            self._changed = True

    def flush(self) -> None:
        """Rewrite the file if something was counted since the last time. Never raises."""
        with self._lock:
            if not self._changed:
                return
            totals: Dict[int, int] = {}
            for (day, _), (requests, _) in self._counts.items():
                totals[day] = totals.get(day, 0) + requests
            temporary = self.path.with_name(self.path.name + ".tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(temporary, "w", newline="", encoding="utf-8") as handle:
                    writer = csv.writer(handle, lineterminator="\n")
                    writer.writerow(COLUMNS)
                    for (day, name), (requests, posts) in sorted(self._counts.items()):
                        share = round(100 * requests / totals[day], 2)
                        writer.writerow([day, name, requests, posts, share])
                os.replace(temporary, self.path)
                self._changed = False
            except OSError as error:
                self.logger.warning(f"Could not write {self.path}: {error}")
