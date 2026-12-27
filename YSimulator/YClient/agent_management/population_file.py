"""Reading and writing of agent_population.json."""

import json
import os
from pathlib import Path

from YSimulator.YClient.classes.ray_models import AgentProfile

_FIELDS = ["id", "username", "email", "password", "leaning", "user_type", "age", "oe", "co", "ex", "ag", "ne", "recsys_type", "frecsys_type", "language", "education_level", "joined_on", "gender", "nationality", "profession", "activity_profile", "archetype", "cover_image", "cluster", "llm", "toxicity", "daily_activity_level", "round_actions", "is_page"]
# Written only when the agent has a value
_OPTIONAL_FIELDS = ("feed_url", "interests", "opinions", "stubborn_topics", "custom_features")


def agent_to_dict(agent: AgentProfile) -> dict:
    """The entry of an agent in the population file, with what is needed to load it again."""
    entry = {name: getattr(agent, name) for name in _FIELDS}
    for name in _OPTIONAL_FIELDS:
        value = getattr(agent, name, None)
        if value:
            entry[name] = value
    return entry


def write_json(path: Path, data) -> None:
    """Replace a JSON file in one step: an interrupted write leaves the old content."""
    path = Path(path).resolve()  # a link stays a link, its target is replaced
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(temporary, "w") as f:
            json.dump(data, f, indent=2)
        if path.exists():
            os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()
