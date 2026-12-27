"""Which reactions are a positive signal for the recommender systems."""

# Agents store these uppercase; human and federated accounts store "like" in lowercase.
POSITIVE_REACTIONS = ("LIKE", "LOVE", "LAUGH")
LIKE_TYPES = POSITIVE_REACTIONS + tuple(kind.lower() for kind in POSITIVE_REACTIONS)
