"""Which of the follow rows kept in Redis still stand."""


def _field(row, name: str) -> str:
    value = row.get(name)
    if value is None:
        value = row.get(name.encode())
    return value.decode() if isinstance(value, bytes) else value


def current_follow_rows(redis_client, redis_key_func, follow_keys: list) -> list:
    """
    The follow hashes of ``follow_keys``, without the follows that were undone.

    Every follow and unfollow is a hash of its own, with no order among them: for a pair that has
    an unfollow, the ``user:<id>:follows`` set says whether the follow is in place, and one row of
    it is kept.
    """
    rows = [redis_client.hgetall(key) for key in follow_keys]

    def pair(row):
        return _field(row, "follower_id"), _field(row, "user_id")

    undone = {pair(row) for row in rows if _field(row, "action") == "unfollow"}
    if not undone:
        return rows

    kept, seen = [], set()
    for row in rows:
        follower, user = edge = pair(row)
        if edge not in undone:
            kept.append(row)
        elif _field(row, "action") == "follow" and edge not in seen:
            if redis_client.sismember(redis_key_func("user", follower) + ":follows", user):
                kept.append(row)
                seen.add(edge)
    return kept
