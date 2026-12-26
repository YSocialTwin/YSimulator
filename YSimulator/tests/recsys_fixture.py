"""
A small, seeded SQLite world for the tests of the SQL feeds, plus the data needed to compute
in plain Python what each feed has to return.

Feeds order by a key (score, day, hour); posts with the same key may come in any order, so the
tests compare sequences of keys, not of ids.
"""

import random
import uuid
from collections import Counter

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from YSimulator.YServer.classes.models import (
    Agent_Opinion,
    Base,
    Follow,
    Interest,
    Post,
    PostTopic,
    Reaction,
    Round,
    User_mgmt,
    UserInterest,
)

DAYS, HOURS = 6, 4


class World:
    def __init__(self, path, seed=1, users=30, posts=500, empty=False):
        rnd = random.Random(seed)

        def uid():
            return str(uuid.UUID(int=rnd.getrandbits(128), version=4))

        self.engine = create_engine(f"sqlite:///{path}")
        Base.metadata.create_all(self.engine)
        self.users = [uid() for _ in range(users)]
        self.loner = self.users[-1]  # no follows, no interests, no reactions
        active = self.users[:-1]
        self.topics = [uid() for _ in range(6)]
        self.rounds = {uid(): (d, h) for d in range(1, DAYS + 1) for h in range(HOURS)}
        round_ids = list(self.rounds)
        self.posts, self.post_topics, self.reactions = {}, [], []
        self.interests, self.follows, self.opinions = [], [], []
        if not empty:
            for _ in range(posts):
                pid = uid()
                roots = [p for p, v in self.posts.items() if v["comment_to"] is None]
                parent = rnd.choice(roots) if roots and rnd.random() < 0.35 else None
                self.posts[pid] = {
                    "user": rnd.choice(active),
                    "round": rnd.choice(round_ids),
                    "comment_to": parent,
                    "reaction_count": rnd.randint(0, 4),
                }
                for topic in rnd.sample(self.topics, rnd.choice([0, 1, 1, 2])):
                    self.post_topics.append((uid(), pid, topic))
            for _ in range(posts):
                self.reactions.append(
                    (uid(), rnd.choice(list(self.posts)), rnd.choice(active), rnd.choice(round_ids))
                )
            for user in active:
                for _ in range(rnd.randint(1, 8)):  # repeated rows: the interest history
                    self.interests.append(
                        (uid(), user, rnd.choice(self.topics[:5]), rnd.choice(round_ids))
                    )
                for other in rnd.sample(active, 8):
                    first = rnd.choice(round_ids + [None])
                    self.follows.append((uid(), other, user, "follow", first))
                    if first is not None and rnd.random() < 0.25:
                        later = [r for r in round_ids if self.rounds[r] > self.rounds[first]]
                        if later:
                            self.follows.append((uid(), other, user, "unfollow", rnd.choice(later)))
                for topic in self.topics[:4]:
                    for _ in range(rnd.randint(0, 4)):
                        self.opinions.append(
                            (uid(), user, rnd.choice(round_ids), topic, round(rnd.random(), 6))
                        )
        self._store()

    def _store(self):
        with Session(self.engine) as s:
            s.add_all(
                User_mgmt(id=u, username=u, password="x", age=20 + i, gender="f", leaning="l")
                for i, u in enumerate(self.users)
            )
            s.add_all(Interest(iid=t, interest=t) for t in self.topics)
            s.add_all(Round(id=r, day=d, hour=h) for r, (d, h) in self.rounds.items())
            s.add_all(
                Post(
                    id=p,
                    tweet="t",
                    user_id=v["user"],
                    round=v["round"],
                    comment_to=v["comment_to"],
                    reaction_count=v["reaction_count"],
                )
                for p, v in self.posts.items()
            )
            s.add_all(PostTopic(id=i, post_id=p, topic_id=t) for i, p, t in self.post_topics)
            s.add_all(
                Reaction(id=i, post_id=p, user_id=u, type="LIKE", round=r)
                for i, p, u, r in self.reactions
            )
            s.add_all(
                UserInterest(id=i, user_id=u, interest_id=t, round_id=r)
                for i, u, t, r in self.interests
            )
            s.add_all(
                Follow(id=i, user_id=o, follower_id=u, action=a, round=r)
                for i, o, u, a, r in self.follows
            )
            s.add_all(
                Agent_Opinion(id=i, agent_id=u, tid=r, topic_id=t, opinion=v)
                for i, u, r, t, v in self.opinions
            )
            s.commit()

    # ---- what the feeds have to return -------------------------------------------------

    def when(self, post):
        return self.rounds[self.posts[post]["round"]]

    def visible(self, agent, day, hour):
        return [
            p for p, v in self.posts.items() if v["user"] != agent and self.when(p) >= (day, hour)
        ]

    def followed(self, agent):
        latest = {}
        for _, other, follower, action, rid in self.follows:
            if follower != agent:
                continue
            at = self.rounds[rid] if rid else (-1, -1)
            if other not in latest or at > latest[other][0]:
                latest[other] = (at, action)
        return {o for o, (_, a) in latest.items() if a == "follow"}

    def interest_counts(self, user):
        return Counter(t for _, u, t, _ in self.interests if u == user)

    def topic_score(self, agent):
        mine = self.interest_counts(agent)
        score = Counter()
        for _, post, topic in self.post_topics:
            if mine[topic]:
                score[post] += mine[topic]
        return score

    def reactor_score(self, agent, followed_only=False):
        mine = self.interest_counts(agent)
        weight = {
            u: sum(n * mine[t] for t, n in self.interest_counts(u).items()) for u in self.users
        }
        followed = self.followed(agent)
        score = Counter()
        for _, post, user, _ in self.reactions:
            if weight[user] and (not followed_only or user in followed):
                score[post] += weight[user]
        return score

    def comment_count(self):
        return Counter(v["comment_to"] for v in self.posts.values() if v["comment_to"])

    def top(self, posts, key, limit):
        return sorted(posts, key=key, reverse=True)[:limit]
