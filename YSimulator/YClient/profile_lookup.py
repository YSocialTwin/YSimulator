"""
Find an agent profile by id without reading the whole population each time.

The list of profiles changes while the simulation runs (agents join and leave), so the
position kept for an id is checked against the list and the index rebuilt when it is wrong.
"""

from collections import OrderedDict
from typing import Optional

_MAX_LISTS = 4  # populations indexed at the same time

_indexes = OrderedDict()  # id(list) -> (list, {agent id: position})


def _index(profiles: list) -> dict:
    positions = {}
    for position, profile in enumerate(profiles):
        positions.setdefault(profile.id, position)
    _indexes[id(profiles)] = (profiles, positions)  # the list is kept, so its id stays its own
    _indexes.move_to_end(id(profiles))
    if len(_indexes) > _MAX_LISTS:
        _indexes.popitem(last=False)
    return positions


def find_profile(profiles: list, agent_id) -> Optional[object]:
    """The first profile of ``profiles`` with this id, or None."""
    kept = _indexes.get(id(profiles))
    positions = kept[1] if kept and kept[0] is profiles else None
    if positions is not None:
        position = positions.get(agent_id)
        if position is not None and position < len(profiles):
            if profiles[position].id == agent_id:
                return profiles[position]
    position = _index(profiles).get(agent_id)
    return None if position is None else profiles[position]
