"""
Time the SQL feeds on a synthetic database of a long run, and compare them with another version.

    python scripts/recsys_benchmark.py build bench.db --days 180
    python scripts/recsys_benchmark.py time bench.db [--feeds rchrono,search]
    python scripts/recsys_benchmark.py compare bench.db --ref b69e460 --agents 200

``compare`` runs each feed of the working tree and of the given git revision for the same
agents and checks that the sequences of ordering keys are the same (posts with equal keys may
come in any order). The topic search differs from revisions that ordered it by the round id.
"""

import argparse
import importlib.util
import os
import random
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

AGENTS, TOPICS, HOURS, VISIBILITY = 5000, 20, 24, 36
FEEDS_PATH = "YSimulator/YServer/recsys/content_recsys_db.py"
REPO_PATH = "YSimulator/YServer/repositories/sql_repository.py"


def build(path, days, posts_per_day, seed):
    from YSimulator.YServer.classes.models import Base

    rnd = random.Random(seed)

    def uid():
        return str(uuid.UUID(int=rnd.getrandbits(128), version=4))

    if os.path.exists(path):
        raise SystemExit(f"{path} exists")
    Base.metadata.create_all(create_engine(f"sqlite:///{path}"))
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=OFF")
    users = [uid() for _ in range(AGENTS)]
    topics = [uid() for _ in range(TOPICS)]
    db.executemany(
        "insert into user_mgmt(id,username,password,age,gender,leaning,is_page,round_actions,"
        "cover_image) values(?,?,'x',?,?,?,0,3,'')",
        [(u, u, rnd.randint(18, 80), rnd.choice("mf"), rnd.choice("lcr")) for u in users],
    )
    db.executemany("insert into interests(iid,interest) values(?,?)", [(t, t) for t in topics])
    for u in users:
        for other in rnd.sample(users, 5):
            db.execute(
                "insert into follow(id,user_id,follower_id,action) values(?,?,?,'follow')",
                (uid(), other, u),
            )
    recent = []
    for day in range(1, days + 1):
        rounds = [uid() for _ in range(HOURS)]
        db.executemany(
            "insert into rounds(id,day,hour) values(?,?,?)",
            [(r, day, h) for h, r in enumerate(rounds)],
        )
        posts, post_topics, reactions = [], [], []
        for _ in range(posts_per_day):
            pid = uid()
            parent = rnd.choice(recent) if recent and rnd.random() < 0.3 else None
            posts.append((pid, rnd.choice(users), rnd.choice(rounds), parent, rnd.randint(0, 5)))
            post_topics.append((uid(), pid, rnd.choice(topics)))
            recent.append(pid)
        recent = recent[-posts_per_day:]
        for _ in range(700):
            reactions.append((uid(), rnd.choice(recent), rnd.choice(users), rnd.choice(rounds)))
        db.executemany(
            "insert into post(id,tweet,user_id,round,comment_to,reaction_count,moderated,"
            "is_moderation_comment) values(?,'text of a post',?,?,?,?,0,0)",
            posts,
        )
        db.executemany("insert into post_topics(id,post_id,topic_id) values(?,?,?)", post_topics)
        db.executemany(
            "insert into reactions(id,post_id,user_id,type,round) values(?,?,?,'LIKE',?)", reactions
        )
        db.executemany(
            "insert into user_interest(id,user_id,interest_id,round_id) values(?,?,?,?)",
            [
                (uid(), rnd.choice(users), rnd.choice(topics), rnd.choice(rounds))
                for _ in range(1500)
            ],
        )
        db.executemany(
            "insert into agent_opinion(id,agent_id,tid,topic_id,opinion,stubborn) "
            "values(?,?,?,?,?,0)",
            [
                (uid(), rnd.choice(users), rnd.choice(rounds), rnd.choice(topics), rnd.random())
                for _ in range(1500)
            ],
        )
        db.commit()
    db.close()


def load(path, ref, name):
    """The module at ``path``: from the working tree, or as it was at ``ref``."""
    # Inside the package of the file, so that its relative imports work.
    name = f"{os.path.dirname(path).replace('/', '.')}._bench_{name}"
    if ref:
        source = subprocess.run(
            ["git", "show", f"{ref}:{path}"], check=True, capture_output=True, text=True
        ).stdout
        handle = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
        handle.write(source)
        handle.close()
        path = handle.name
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class World:
    def __init__(self, path):
        self.engine = create_engine(f"sqlite:///{path}")
        with self.engine.connect() as conn:
            conn.execute(text("PRAGMA cache_size=-64000"))
            self.users = [r[0] for r in conn.execute(text("select id from user_mgmt order by id"))]
            self.topics = [r[0] for r in conn.execute(text("select iid from interests order by 1"))]
            day, hour = conn.execute(
                text("select day,hour from rounds order by day desc,hour desc limit 1")
            ).one()
            flat = day * HOURS + hour - VISIBILITY
            self.window = (flat // HOURS, flat % HOURS)

    def keys(self, feed, session, agent, posts):
        """The ordering key of each recommended post, as the feed defines it."""
        if posts is None:
            return ["random fallback"]
        out = []
        for post in posts:
            day, hour, count = session.execute(
                text(
                    "select r.day,r.hour,p.reaction_count from post p "
                    "join rounds r on r.id=p.round where p.id=:p"
                ),
                {"p": post},
            ).one()
            score = 0
            if feed == "rchrono_followers_popularity":
                score = count
            elif feed == "rchrono_comments":
                score = session.execute(
                    text("select count(*) from post where comment_to=:p"), {"p": post}
                ).scalar()
            elif feed == "common_interests":
                score = session.execute(
                    text(
                        "select count(*) from post_topics t join user_interest u "
                        "on u.interest_id=t.topic_id where t.post_id=:p and u.user_id=:a"
                    ),
                    {"p": post, "a": agent},
                ).scalar()
            elif feed == "common_user_interests":
                score = session.execute(
                    text(
                        "select count(*) from reactions r join user_interest a "
                        "on a.user_id=r.user_id join user_interest b on b.interest_id="
                        "a.interest_id where r.post_id=:p and b.user_id=:a"
                    ),
                    {"p": post, "a": agent},
                ).scalar()
            out.append((score, day, hour))
        return out


def calls(world, module, repo):
    window = world.window

    def plain(name):
        return lambda s, a: getattr(module, f"recommend_{name}")(s, a, *window, 5)

    def ratio(name):
        return lambda s, a: getattr(module, f"recommend_{name}")(s, a, *window, 5, 0.6)

    def first(call):
        # The random fallback differs at every call: only that it was used can be compared.
        def run(session, agent):
            posts, fallback = call(session, agent)
            return None if fallback else posts

        return run

    posts = repo.SQLPostRepository(world.engine)
    return {
        "rchrono": plain("rchrono"),
        "rchrono_popularity": plain("rchrono_popularity"),
        "rchrono_followers": ratio("rchrono_followers"),
        "rchrono_followers_popularity": ratio("rchrono_followers_popularity"),
        "rchrono_comments": plain("rchrono_comments"),
        "common_interests": first(ratio("common_interests")),
        "common_user_interests": first(ratio("common_user_interests")),
        "hybrid": first(ratio("hybrid_linear_ranker")),
        "search": lambda s, a: posts.search_posts_by_topic(
            world.topics[int(a[:4], 16) % len(world.topics)], a, 10
        ),
    }


def current_calls(world, ref=None, tag="new"):
    feeds = load(FEEDS_PATH, ref, f"feeds_{tag}")
    repo = load(REPO_PATH, ref, f"repo_{tag}")
    return calls(world, feeds, repo)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("db")
    b.add_argument("--days", type=int, default=30)
    b.add_argument("--posts-per-day", type=int, default=2500)
    b.add_argument("--seed", type=int, default=1)
    for name in ("time", "compare"):
        p = sub.add_parser(name)
        p.add_argument("db")
        p.add_argument("--feeds", default="")
        p.add_argument("--agents", type=int, default=20 if name == "time" else 200)
        p.add_argument("--ref", default="b69e460" if name == "compare" else None)
    args = parser.parse_args()

    if args.command == "build":
        build(args.db, args.days, args.posts_per_day, args.seed)
        return
    world = World(args.db)
    new = current_calls(world, args.ref if args.command == "time" else None)
    old = current_calls(world, args.ref, "old") if args.command == "compare" else None
    wanted = args.feeds.split(",") if args.feeds else list(new)
    agents = random.Random(0).sample(world.users, args.agents)
    failed = False
    for feed in wanted:
        with Session(world.engine) as session:
            if args.command == "time":
                times = []
                for agent in agents:
                    start = time.perf_counter()
                    new[feed](session, agent)
                    times.append((time.perf_counter() - start) * 1000)
                    if sum(times) > 20000:
                        break
                print(
                    f"{feed:30} median {statistics.median(times):8.1f} ms "
                    f"max {max(times):8.1f} ms ({len(times)} calls)"
                )
                continue
            different, done, start = 0, 0, time.time()
            for agent in agents:
                before = world.keys(feed, session, agent, old[feed](session, agent))
                after = world.keys(feed, session, agent, new[feed](session, agent))
                different += before != after
                done += 1
                if time.time() - start > 60:
                    break
            failed |= different > 0
            print(f"{feed:30} {done - different}/{done} identical")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
