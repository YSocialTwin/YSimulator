"""
SQL-based content recommendation strategies.

Each function implements a specific recommendation algorithm using SQLAlchemy ORM for DBMS independence.
All functions follow a consistent signature for easy integration with the server.
"""

from typing import List
from weakref import WeakKeyDictionary

from sqlalchemy import and_, case, desc, func, or_, select, tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.sql import functions

from YSimulator.YServer.classes.models import (
    Follow,
    Post,
    PostTopic,
    Reaction,
    Round,
    User_mgmt,
    UserInterest,
)
from YSimulator.YServer.recsys.age_bands import age_band_sql
from YSimulator.YServer.recsys.ordered_join import ordered_join


def _safe_numeric(value) -> int:
    """Convert DB aggregate results to an int, tolerating mocked/non-numeric values."""
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# Constants for hybrid linear ranker (shared with Redis implementation)
RECENT_AFFINITY_DISCOUNT = 0.5  # Weight for recent interactions (50% of total affinity)
SIMILAR_USERS_SAMPLE_LIMIT = 100  # Max users to consider for similarity calculation (performance)

# A like is stored as "LIKE" by the agents and as "like" by human and federated accounts
LIKE_TYPES = ("LIKE", "like")


def _from_rounds(session, *columns, then=()):
    """
    A query over the posts and their rounds, read from the rounds.

    The visible rounds are few, the posts grow with every simulated day (see ``ordered_join``).
    """
    return session.query(*columns).select_from(
        ordered_join(Round, (Post, Post.round == Round.id), *then)
    )


def recommend_random(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> List[str]:
    """
    Random post ordering (default strategy).

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        List of post UUIDs
    """
    query = (
        _from_rounds(session, Post.id)
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .order_by(func.random())
        .limit(limit)
    )

    return [row[0] for row in query.all()]


def _latest_follows(*criteria):
    """
    The follow and unfollow rows matching ``criteria``, ranked newest first for each pair of
    follower and followed account.

    Every follow and unfollow is a row of its own. The initial network has no round: it is the oldest.
    """
    newest = functions.func.row_number().over(
        partition_by=(Follow.follower_id, Follow.user_id),
        order_by=(Round.day.desc().nulls_last(), Round.hour.desc().nulls_last()),
    )
    return (
        select(Follow.follower_id, Follow.user_id, Follow.action, newest.label("newest"))
        .outerjoin(Round, Follow.round == Round.id)
        .where(*criteria)
        .subquery()
    )


def current_follows(*criteria):
    """The ``(follower_id, user_id)`` edges matching ``criteria`` that are still in place."""
    rows = _latest_follows(*criteria)
    return (
        select(rows.c.follower_id, rows.c.user_id)
        .where(rows.c.newest == 1, rows.c.action == "follow")
        .subquery()
    )


# Per engine: the number of follow rows and what ``undone_follow_rows`` found then
_UNDONE_FOLLOWS = WeakKeyDictionary()


def undone_follow_rows(session) -> dict:
    """
    For each account, how many of its ``follow`` rows do not stand for a follower it has now.

    Only the pairs with at least one unfollow are read, and only again after new rows: follows and
    unfollows are only ever added, mostly between one slot and the next.
    """
    total = session.query(func.count(Follow.id)).scalar()
    engine = session.get_bind()
    cached = _UNDONE_FOLLOWS.get(engine)
    if cached and cached[0] == total:
        return cached[1]
    undone = select(Follow.follower_id, Follow.user_id).where(Follow.action == "unfollow")
    rows = _latest_follows(tuple_(Follow.follower_id, Follow.user_id).in_(undone))
    excess = func.sum(
        case((rows.c.action == "follow", 1), else_=0)
        - case((and_(rows.c.newest == 1, rows.c.action == "follow"), 1), else_=0)
    )
    query = session.query(rows.c.user_id, excess).group_by(rows.c.user_id)
    result = {user: count for user, count in query.all() if count}
    _UNDONE_FOLLOWS[engine] = (total, result)
    return result


def currently_followed(agent_id: str):
    """The accounts that ``agent_id`` follows now, as a subquery for ``in_``."""
    rows = _latest_follows(Follow.follower_id == agent_id)
    return select(rows.c.user_id).where(rows.c.newest == 1, rows.c.action == "follow")


def followed_ids(session, agent_id: str) -> set:
    """The accounts that ``agent_id`` follows now."""
    rows = _latest_follows(Follow.follower_id == agent_id)
    query = session.query(rows.c.user_id).filter(rows.c.newest == 1, rows.c.action == "follow")
    return {row[0] for row in query.all()}


def followed_by_any(session, follower_ids) -> set:
    """The accounts that at least one of ``follower_ids`` follows now."""
    rows = _latest_follows(Follow.follower_id.in_(follower_ids))
    query = session.query(rows.c.user_id).filter(rows.c.newest == 1, rows.c.action == "follow")
    return {row[0] for row in query.distinct().all()}


def _agent_interests(agent_id: str):
    """
    The interests of the agent with the number of rows of each.

    ``user_interest`` keeps a row per interaction: grouping them first keeps the feeds from
    multiplying every post by the whole history of the agent.
    """
    return (
        select(UserInterest.interest_id, functions.count().label("times"))
        .where(UserInterest.user_id == agent_id)
        .group_by(UserInterest.interest_id)
        .subquery()
    )


def recommend_rchrono(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> List[str]:
    """
    Reverse chronological ordering: newest posts first.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        List of post UUIDs
    """
    query = (
        _from_rounds(session, Post.id)
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .order_by(desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    return [row[0] for row in query.all()]


def recommend_rchrono_popularity(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> List[str]:
    """
    Reverse chronological with popularity boost (reaction count).

    Now ensures that the full `limit` of posts is returned by including posts
    with 0 popularity if needed, and falling back to reverse chrono if still insufficient.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        List of post UUIDs (always `limit` items or all available posts if fewer exist)
    """
    # Primary query: Get posts ordered by popularity (including 0)
    query = (
        _from_rounds(session, Post.id)
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .order_by(
            desc(Post.reaction_count),
            desc(Round.day),
            desc(Round.hour),
        )
        .limit(limit)
    )

    post_ids = [row[0] for row in query.all()]

    # If we got fewer than requested, fill with reverse chrono fallback
    if len(post_ids) < limit:
        remaining = limit - len(post_ids)
        fallback_query = (
            _from_rounds(session, Post.id)
            .filter(
                or_(
                    Round.day > visibility_day,
                    and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                ),
                Post.user_id != agent_id,
                Post.id.notin_(post_ids) if post_ids else True,
            )
            .order_by(
                desc(Round.day),
                desc(Round.hour),
            )
            .limit(remaining)
        )
        post_ids.extend([row[0] for row in fallback_query.all()])

    return post_ids


def recommend_rchrono_followers(
    session,
    agent_id: str,
    visibility_day: int,
    visibility_hour: int,
    limit: int,
    followers_ratio: float,
) -> List[str]:
    """
    Prioritize posts from followed users, then fill with other posts.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend
        followers_ratio: Ratio of posts from followers (e.g., 0.6 = 60%)

    Returns:
        List of post UUIDs
    """
    follower_posts_limit = int(limit * followers_ratio)

    # Get posts from followed users
    query_followers = (
        _from_rounds(session, Post.id)
        .filter(
            Post.user_id.in_(currently_followed(agent_id)),
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .order_by(desc(Round.day), desc(Round.hour))
        .limit(follower_posts_limit)
    )

    post_ids = [row[0] for row in query_followers.all()]

    # If we need more posts, get additional ones
    if len(post_ids) < limit:
        remaining = limit - len(post_ids)
        if post_ids:
            query_additional = (
                _from_rounds(session, Post.id)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                    Post.id.notin_(post_ids),
                )
                .order_by(desc(Round.day), desc(Round.hour))
                .limit(remaining)
            )
        else:
            # No existing posts, skip the NOT IN clause
            query_additional = (
                _from_rounds(session, Post.id)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                )
                .order_by(desc(Round.day), desc(Round.hour))
                .limit(remaining)
            )

        post_ids.extend([row[0] for row in query_additional.all()])

    return post_ids


def recommend_rchrono_followers_popularity(
    session,
    agent_id: str,
    visibility_day: int,
    visibility_hour: int,
    limit: int,
    followers_ratio: float,
) -> List[str]:
    """
    Followers with popularity boost (combines following and reaction count).

    Now ensures that the full `limit` of posts is returned by:
    1. Getting follower posts (prioritized by popularity)
    2. Filling remaining slots with non-follower posts (by popularity)
    3. Final fallback to reverse chrono if still insufficient

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend
        followers_ratio: Ratio of posts from followers

    Returns:
        List of post UUIDs (always `limit` items or all available posts if fewer exist)
    """
    follower_posts_limit = int(limit * followers_ratio)

    # Query 1: Get posts from followers (ordered by popularity)
    query_followers = (
        _from_rounds(session, Post.id)
        .filter(
            Post.user_id.in_(currently_followed(agent_id)),
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .order_by(
            desc(Post.reaction_count),
            desc(Round.day),
            desc(Round.hour),
        )
        .limit(follower_posts_limit)
    )

    post_ids = [row[0] for row in query_followers.all()]

    # Query 2: Fill remaining slots with non-follower posts (ordered by popularity)
    if len(post_ids) < limit:
        remaining = limit - len(post_ids)

        if post_ids:
            query_additional = (
                _from_rounds(session, Post.id)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                    Post.id.notin_(post_ids),
                )
                .order_by(
                    desc(Post.reaction_count),
                    desc(Round.day),
                    desc(Round.hour),
                )
                .limit(remaining)
            )
        else:
            query_additional = (
                _from_rounds(session, Post.id)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                )
                .order_by(
                    desc(Post.reaction_count),
                    desc(Round.day),
                    desc(Round.hour),
                )
                .limit(remaining)
            )

        post_ids.extend([row[0] for row in query_additional.all()])

    # Query 3: Final fallback to reverse chrono if still not enough
    if len(post_ids) < limit:
        remaining = limit - len(post_ids)
        fallback_query = (
            _from_rounds(session, Post.id)
            .filter(
                or_(
                    Round.day > visibility_day,
                    and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                ),
                Post.user_id != agent_id,
                Post.id.notin_(post_ids) if post_ids else True,
            )
            .order_by(
                desc(Round.day),
                desc(Round.hour),
            )
            .limit(remaining)
        )
        post_ids.extend([row[0] for row in fallback_query.all()])

    return post_ids


def recommend_rchrono_comments(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> List[str]:
    """
    Prioritize posts with more comments (thread activity).

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        List of post UUIDs
    """
    # Alias for comment posts
    CommentPost = aliased(Post)

    query = (
        _from_rounds(session, Post.id)
        .outerjoin(CommentPost, Post.id == CommentPost.comment_to)
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            or_(Post.comment_to.is_(None), Post.comment_to == "-1"),
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc(func.count(CommentPost.id)), desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    return [row[0] for row in query.all()]


def recommend_common_interests(
    session,
    agent_id: str,
    visibility_day: int,
    visibility_hour: int,
    limit: int,
    followers_ratio: float,
) -> tuple[List[str], bool]:
    """
    Posts with common topic interests (based on user_interest and post_topics).
    Prioritizes posts from followed users, then fills with other posts.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend
        followers_ratio: Ratio of posts from followers

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    follower_posts_limit = int(limit * followers_ratio)
    additional_posts_limit = limit - follower_posts_limit

    interests = _agent_interests(agent_id)
    matching = (
        (PostTopic, PostTopic.post_id == Post.id),
        (interests, interests.c.interest_id == PostTopic.topic_id),
    )

    # Get posts matching user's interests from followers
    query = (
        _from_rounds(session, Post.id, then=matching)
        .filter(
            Post.user_id.in_(currently_followed(agent_id)),
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc(func.sum(interests.c.times)), desc(Round.day), desc(Round.hour))
        .limit(follower_posts_limit)
    )

    post_ids = [row[0] for row in query.all()]

    # Get additional posts with common interests
    if len(post_ids) < limit and additional_posts_limit > 0:
        if post_ids:
            query_additional = (
                _from_rounds(session, Post.id, then=matching)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                    Post.id.notin_(post_ids),
                )
                .group_by(Post.id, Round.day, Round.hour)
                .order_by(desc(func.sum(interests.c.times)), desc(Round.day), desc(Round.hour))
                .limit(additional_posts_limit)
            )
        else:
            query_additional = (
                _from_rounds(session, Post.id, then=matching)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                )
                .group_by(Post.id, Round.day, Round.hour)
                .order_by(desc(func.sum(interests.c.times)), desc(Round.day), desc(Round.hour))
                .limit(additional_posts_limit)
            )

        post_ids.extend([row[0] for row in query_additional.all()])

    # Cold start fallback: if no results, return random posts
    if not post_ids:
        post_ids = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return post_ids, True

    return post_ids, False


def recommend_common_user_interests(
    session,
    agent_id: str,
    visibility_day: int,
    visibility_hour: int,
    limit: int,
    followers_ratio: float,
) -> tuple[List[str], bool]:
    """
    Posts by users with common interests (most interacted).
    Prioritizes posts from followed users with common interests.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend
        followers_ratio: Ratio of posts from followers

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    follower_posts_limit = int(limit * followers_ratio)
    additional_posts_limit = limit - follower_posts_limit

    # A reaction counts once for every interest row of its author on a topic of the agent,
    # times the rows of the agent on that topic.
    interests = _agent_interests(agent_id)
    score = func.sum(interests.c.times).label("reaction_count")
    matching = (
        (Reaction, Reaction.post_id == Post.id),
        (User_mgmt, User_mgmt.id == Reaction.user_id),
        (UserInterest, UserInterest.user_id == User_mgmt.id),
        (interests, interests.c.interest_id == UserInterest.interest_id),
    )

    # Get posts reacted to by users with common interests who are followers
    query = (
        _from_rounds(session, Post.id, score, then=matching)
        .filter(
            User_mgmt.id.in_(currently_followed(agent_id)),
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc("reaction_count"), desc(Round.day), desc(Round.hour))
        .limit(follower_posts_limit)
    )

    post_ids = [row[0] for row in query.all()]

    # Get additional from non-followers with common interests
    if len(post_ids) < limit and additional_posts_limit > 0:
        if post_ids:
            query_additional = (
                _from_rounds(session, Post.id, score, then=matching)
                .filter(
                    or_(
                        Round.day > visibility_day,
                        and_(Round.day == visibility_day, Round.hour >= visibility_hour),
                    ),
                    Post.user_id != agent_id,
                    Post.id.notin_(post_ids),
                )
                .group_by(Post.id, Round.day, Round.hour)
                .order_by(desc("reaction_count"), desc(Round.day), desc(Round.hour))
                .limit(additional_posts_limit)
            )

            post_ids.extend([row[0] for row in query_additional.all()])

    # Cold start fallback: if no results, return random posts
    if not post_ids:
        post_ids = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return post_ids, True

    return post_ids, False


def recommend_similar_users_react(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Posts from similar users (based on demographics/personality) that they reacted to.
    Similarity defined by age band, gender, or political leaning.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Alias for user_mgmt to differentiate between reactor and target
    ReactorUser = aliased(User_mgmt)
    TargetUser = aliased(User_mgmt)

    query = (
        _from_rounds(
            session,
            Post.id,
            then=(
                (Reaction, Reaction.post_id == Post.id),
                (ReactorUser, ReactorUser.id == Reaction.user_id),
                (TargetUser, TargetUser.id == agent_id),
            ),
        )
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            ReactorUser.id != agent_id,
            Reaction.type.in_(LIKE_TYPES),
            or_(
                age_band_sql(ReactorUser.age) == age_band_sql(TargetUser.age),
                ReactorUser.gender == TargetUser.gender,
                ReactorUser.leaning == TargetUser.leaning,
            ),
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_similar_users_posts(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Posts created by similar users (based on demographics/personality).
    Similarity defined by age band, gender, or political leaning.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Alias for user_mgmt to differentiate between post author and target
    PostAuthor = aliased(User_mgmt)
    TargetUser = aliased(User_mgmt)

    query = (
        _from_rounds(
            session,
            Post.id,
            then=(
                (PostAuthor, PostAuthor.id == Post.user_id),
                (TargetUser, TargetUser.id == agent_id),
            ),
        )
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            or_(
                age_band_sql(PostAuthor.age) == age_band_sql(TargetUser.age),
                PostAuthor.gender == TargetUser.gender,
                PostAuthor.leaning == TargetUser.leaning,
            ),
        )
        .order_by(desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_collaborative_user_user(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Collaborative Filtering - User-User.
    Finds users with a high overlap in liked posts and recommends posts they liked.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Get posts liked by the agent
    agent_likes_subq = (
        session.query(Reaction.post_id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .subquery()
    )

    # Find users who liked similar posts (high overlap)
    # Count how many posts each user has in common with the agent
    similar_users_subq = (
        session.query(Reaction.user_id, func.count(Reaction.post_id).label("common_likes_count"))
        .filter(
            Reaction.post_id.in_(agent_likes_subq),
            Reaction.user_id != agent_id,
            Reaction.type.in_(LIKE_TYPES),
        )
        .group_by(Reaction.user_id)
        .order_by(desc("common_likes_count"))
        .limit(50)  # Top 50 similar users
        .subquery()
    )

    # Get posts liked by similar users (but not by agent)
    query = (
        session.query(Post.id, func.count(Reaction.id).label("recommendation_score"))
        .join(Round, Post.round == Round.id)
        .join(Reaction, Post.id == Reaction.post_id)
        .join(similar_users_subq, Reaction.user_id == similar_users_subq.c.user_id)
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            Reaction.type.in_(LIKE_TYPES),
            Post.id.notin_(agent_likes_subq),
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc("recommendation_score"), desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_collaborative_item_item(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Collaborative Filtering - Item-Item.
    Finds posts that are often liked together by the same groups.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Get posts liked by the agent
    agent_likes_subq = (
        session.query(Reaction.post_id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .subquery()
    )

    # For each post the agent liked, find other posts liked by the same users
    # Alias for the second reaction
    Reaction2 = aliased(Reaction)

    query = (
        session.query(Post.id, func.count(Reaction2.user_id).label("co_occurrence_score"))
        .join(Round, Post.round == Round.id)
        .join(Reaction2, Post.id == Reaction2.post_id)
        .join(
            Reaction,
            and_(
                Reaction.user_id == Reaction2.user_id,
                Reaction.post_id.in_(agent_likes_subq),
            ),
        )
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            Reaction2.type.in_(LIKE_TYPES),
            Reaction.type.in_(LIKE_TYPES),
            Post.id.notin_(agent_likes_subq),
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc("co_occurrence_score"), desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_content_based_features(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Content Based Filtering - Feature Extraction.
    Analyzes attributes of content the user has interacted with (hashtags, topics).

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Get topics from posts the agent has liked
    liked_topics_subq = (
        session.query(PostTopic.topic_id, func.count(PostTopic.topic_id).label("topic_freq"))
        .join(Reaction, PostTopic.post_id == Reaction.post_id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .group_by(PostTopic.topic_id)
        .subquery()
    )

    # Find new posts with matching topics
    query = (
        session.query(Post.id, func.count(PostTopic.topic_id).label("feature_match_score"))
        .join(Round, Post.round == Round.id)
        .join(PostTopic, Post.id == PostTopic.post_id)
        .join(liked_topics_subq, PostTopic.topic_id == liked_topics_subq.c.topic_id)
        .outerjoin(Reaction, and_(Reaction.post_id == Post.id, Reaction.user_id == agent_id))
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            Reaction.id.is_(None),  # Not already reacted to
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc("feature_match_score"), desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_content_based_vector(
    session, agent_id: str, visibility_day: int, visibility_hour: int, limit: int
) -> tuple[List[str], bool]:
    """
    Content Based Filtering - Vector Space Similarity.
    Recommends new posts mathematically close to the user's "preference vector".
    Uses topic distribution as a simple vector representation.

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    # Build user preference vector from liked posts' topics
    # Get all topics from posts the agent has liked, weighted by frequency
    user_topics_subq = (
        session.query(PostTopic.topic_id, func.count(PostTopic.topic_id).label("weight"))
        .join(Reaction, PostTopic.post_id == Reaction.post_id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .group_by(PostTopic.topic_id)
        .subquery()
    )

    # Calculate similarity score for each candidate post
    # Similarity = sum of weights for matching topics
    query = (
        session.query(Post.id, func.sum(user_topics_subq.c.weight).label("similarity_score"))
        .join(Round, Post.round == Round.id)
        .join(PostTopic, Post.id == PostTopic.post_id)
        .join(user_topics_subq, PostTopic.topic_id == user_topics_subq.c.topic_id)
        .outerjoin(Reaction, and_(Reaction.post_id == Post.id, Reaction.user_id == agent_id))
        .filter(
            or_(
                Round.day > visibility_day,
                and_(Round.day == visibility_day, Round.hour >= visibility_hour),
            ),
            Post.user_id != agent_id,
            Reaction.id.is_(None),  # Not already reacted to
        )
        .group_by(Post.id, Round.day, Round.hour)
        .order_by(desc("similarity_score"), desc(Round.day), desc(Round.hour))
        .limit(limit)
    )

    results = [row[0] for row in query.all()]

    # Cold start fallback: if no results, return random posts
    if not results:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    return results, False


def recommend_hybrid_linear_ranker(
    session,
    agent_id: str,
    visibility_day: int,
    visibility_hour: int,
    limit: int,
    followers_ratio: float = 0.6,
) -> tuple[List[str], bool]:
    """
    Hybrid content recommendation system with two-stage process (SQL backend).

    Stage 1: Candidate Generation (SQL)
      - Combines rchrono_followers, rchrono_popularity, and collaborative_user_user
      - Union and deduplicate results

    Stage 2: Linear Ranker (Python)
      - Fetches post metadata from SQL
      - Computes features in Python
      - Scores with weighted linear combination:
        score = 0.28 * recency_score +
                0.25 * is_followed_author +
                0.15 * user_author_affinity +
                0.08 * recent_user_author_affinity +
                0.16 * content_topic_similarity +
                0.08 * similar_user_author

    Args:
        session: SQLAlchemy session object
        agent_id: UUID of the agent requesting recommendations
        visibility_day: Day threshold for post visibility
        visibility_hour: Hour threshold for post visibility
        limit: Number of posts to recommend

    Returns:
        Tuple of (List of post UUIDs, bool indicating if fallback was used)
    """
    import math

    used_fallback = False

    # ==========================================
    # STAGE 1: CANDIDATE GENERATION (SQL)
    # ==========================================

    # Ensure limit has a valid value (defensive check)
    limit = 5 if limit is None else limit  # Default to 5 if None

    candidate_limit = min(limit * 10, 100)
    candidates_set = set()

    # 1. rchrono_followers
    try:
        cand1_result = recommend_rchrono_followers(
            session, agent_id, visibility_day, visibility_hour, candidate_limit, followers_ratio
        )
        if isinstance(cand1_result, tuple):
            cand1, fb1 = cand1_result
        else:
            cand1, fb1 = cand1_result, False
        candidates_set.update(cand1)
        used_fallback = used_fallback or fb1
    except Exception:
        pass

    # 2. rchrono_popularity
    try:
        cand2 = recommend_rchrono_popularity(
            session, agent_id, visibility_day, visibility_hour, candidate_limit
        )
        candidates_set.update(cand2)
    except Exception:
        pass

    # 3. collaborative_user_user
    try:
        cand3, fb3 = recommend_collaborative_user_user(
            session, agent_id, visibility_day, visibility_hour, candidate_limit
        )
        candidates_set.update(cand3)
        used_fallback = used_fallback or fb3
    except Exception:
        pass

    # If no candidates, fall back to random
    if not candidates_set:
        results = recommend_random(session, agent_id, visibility_day, visibility_hour, limit)
        return results, True

    # ==========================================
    # STAGE 2: FEATURE EXTRACTION & RANKING (PYTHON)
    # ==========================================

    # Get current round for recency calculation
    current_round_query = session.query(Round).order_by(desc(Round.day), desc(Round.hour)).first()
    if current_round_query:
        current_day = current_round_query.day
        current_hour = current_round_query.hour
        current_round = current_day * 24 + current_hour  # Approximate round number
    else:
        current_round = 0

    tau = 10.0  # Decay parameter for recency

    # Get followed users
    followed_users = followed_ids(session, agent_id)

    # Get user's topic interests
    user_interests = set(
        row[0]
        for row in session.query(UserInterest.interest_id)
        .filter(UserInterest.user_id == agent_id)
        .all()
    )

    # Fetch post metadata for all candidates
    posts_query = (
        session.query(Post.id, Post.user_id, Post.round, Post.reaction_count, Round.day, Round.hour)
        .join(Round, Post.round == Round.id)
        .filter(Post.id.in_(candidates_set))
        .all()
    )

    # What the features need, read once for all the candidates
    authors = {row[1] for row in posts_query if row[1] != agent_id}
    likes_by_author, follows_by_author, topics_by_post = {}, {}, {}
    if authors:
        likes_by_author = _likes_by_author_sql(session, agent_id)
        follows_by_author = _similar_user_follows_sql(session, agent_id, authors)
        if user_interests:
            topics_by_post = _topics_by_post_sql(session, [row[0] for row in posts_query])

    # Score each candidate in Python
    post_scores = []
    for post_id, author_id, round_id, reaction_count, post_day, post_hour in posts_query:
        if author_id == agent_id:  # Skip own posts
            continue

        # Feature 1: Recency score (exponential decay)
        post_round_num = post_day * 24 + post_hour
        age_rounds = max(0, current_round - post_round_num)
        recency_score = math.exp(-age_rounds / tau)

        # Feature 2: Is followed author
        is_followed_author = 1.0 if author_id in followed_users else 0.0

        # Feature 3: User-author affinity (engagement count, log scale)
        user_author_affinity = math.log(1 + likes_by_author.get(author_id, 0))

        # Feature 4: Recent user-author affinity (simplified)
        recent_user_author_affinity = user_author_affinity * RECENT_AFFINITY_DISCOUNT

        # Feature 5: Content topic similarity
        content_topic_similarity = _topic_similarity(
            user_interests, topics_by_post.get(post_id, set())
        )

        # Feature 6: Similar user author score (log scale)
        similar_user_author = math.log(1 + follows_by_author.get(author_id, 0))

        # Calculate composite score with weights
        composite_score = (
            0.28 * recency_score
            + 0.25 * is_followed_author
            + 0.15 * user_author_affinity
            + 0.08 * recent_user_author_affinity
            + 0.16 * content_topic_similarity
            + 0.08 * similar_user_author
        )

        post_scores.append((post_id, composite_score))

    # Sort by score descending
    post_scores.sort(key=lambda x: -x[1])

    # Return top N
    results = [post_id for post_id, score in post_scores[:limit]]

    # If not enough results, fill with random
    if len(results) < limit:
        additional = recommend_random(
            session, agent_id, visibility_day, visibility_hour, limit - len(results)
        )
        results.extend([p for p in additional if p not in results])
        used_fallback = True

    return results, used_fallback


# ==========================================
# HELPER FUNCTIONS FOR HYBRID RECOMMENDER (SQL)
# ==========================================


def _likes_by_author_sql(session, agent_id: str) -> dict:
    """How many likes ``agent_id`` gave to the posts of each author."""
    rows = (
        session.query(Post.user_id, func.count(Reaction.id))
        .join(Reaction, Reaction.post_id == Post.id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .group_by(Post.user_id)
        .all()
    )
    return {author: _safe_numeric(count) for author, count in rows}


def _topics_by_post_sql(session, post_ids: list) -> dict:
    """The topics of each of ``post_ids`` that has any."""
    topics = {}
    rows = (
        session.query(PostTopic.post_id, PostTopic.topic_id)
        .filter(PostTopic.post_id.in_(post_ids))
        .all()
    )
    for post_id, topic_id in rows:
        topics.setdefault(post_id, set()).add(topic_id)
    return topics


def _topic_similarity(user_interests: set, post_topics: set) -> float:
    """Jaccard similarity between the interests of a user and the topics of a post."""
    if not user_interests or not post_topics:
        return 0.0
    return len(user_interests & post_topics) / len(user_interests | post_topics)


def _similar_user_follows_sql(session, agent_id: str, authors: set) -> dict:
    """
    How many similar users follow each of ``authors``.
    Similar users = users with overlapping liked posts.
    """
    agent_likes = set(
        row[0]
        for row in session.query(Reaction.post_id)
        .filter(Reaction.user_id == agent_id, Reaction.type.in_(LIKE_TYPES))
        .all()
    )
    if not agent_likes:
        return {}

    # Find similar users (users who liked similar posts) - limit for performance
    similar_users_query = (
        session.query(Reaction.user_id, func.count(Reaction.post_id).label("overlap"))
        .filter(
            Reaction.post_id.in_(agent_likes),
            Reaction.user_id != agent_id,
            Reaction.type.in_(LIKE_TYPES),
        )
        .group_by(Reaction.user_id)
        .having(func.count(Reaction.post_id) > 0)
        .limit(SIMILAR_USERS_SAMPLE_LIMIT)
    )
    similar_users = set(row[0] for row in similar_users_query.all())
    if not similar_users:
        return {}

    latest = _latest_follows(Follow.follower_id.in_(similar_users), Follow.user_id.in_(authors))
    rows = (
        session.query(latest.c.user_id, func.count())
        .filter(latest.c.newest == 1, latest.c.action == "follow")
        .group_by(latest.c.user_id)
        .all()
    )
    return {author: _safe_numeric(count) for author, count in rows}
