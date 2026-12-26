"""
Age bands of the "similar users" feeds: two accounts are alike in age when their ages fall in
the same band (below 18, 18-24, 25-34, 35-44, 45-54, 55-64, 65 and over).

An account without an age is in no band, so it is not alike in age to anyone.
"""

from bisect import bisect_right
from typing import Optional

from sqlalchemy import case

# The lowest age of each band after the first.
AGE_BAND_STARTS = (18, 25, 35, 45, 55, 65)


def age_band(age) -> Optional[int]:
    """The band of an age, given as a number or as the string that Redis keeps."""
    try:
        return bisect_right(AGE_BAND_STARTS, int(age))
    except (TypeError, ValueError):
        return None


def age_band_sql(column):
    """``age_band`` of a column, NULL without an age."""
    return case(
        (column.is_(None), None),
        *[(column < start, band) for band, start in enumerate(AGE_BAND_STARTS)],
        else_=len(AGE_BAND_STARTS),
    )
