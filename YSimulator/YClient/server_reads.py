"""
Reads the client asks the server over and over, answered locally when the answer cannot change.

Every one of these is a Ray round trip, and the client makes several per action. What is kept:

- the name of a topic and the id of a name (topics are only ever added);
- the text and the topics of a post (posts are not edited nor removed while a simulation
  runs, and topics are linked in the same request that creates the post). ``num_reactions``
  does change: a kept post has the value of the first read, and the client does not use it;
- who has mentions to answer, as the server said when the slot started, so that the others
  are not asked one by one.

Only answers found are kept: a missing post, topic or list of topics is asked again. The
memory is per server handle, and the number of posts kept is limited.
"""

import weakref
from collections import OrderedDict
from typing import Any, Iterable, Optional

import ray

MAX_POSTS = 50_000

_memories = weakref.WeakKeyDictionary()


class _Memory:
    def __init__(self):
        self.topic_names = {}
        self.topic_ids = {}
        self.posts = OrderedDict()
        self.post_topics = OrderedDict()
        self.asked_for_mentions = frozenset()
        self.with_mentions = frozenset()


def _memory(server) -> _Memory:
    try:
        memory = _memories.get(server)
        if memory is None:
            memory = _memories[server] = _Memory()
    except TypeError:  # a handle that cannot be remembered: nothing is kept
        memory = _Memory()
    return memory


def _read(server, method: str, key, client_id, kept: dict, keep: type):
    if key in kept:
        return kept[key]
    remote = getattr(server, method).remote
    answer = ray.get(remote(key) if client_id is None else remote(key, client_id=client_id))
    if isinstance(answer, keep) and answer:
        kept[key] = answer
        if isinstance(kept, OrderedDict) and len(kept) > MAX_POSTS:
            kept.popitem(last=False)
    return answer


def get_topic_name_from_id(server, topic_id: str, client_id: str = None) -> Optional[str]:
    memory = _memory(server)
    return _read(server, "get_topic_name_from_id", topic_id, client_id, memory.topic_names, str)


def get_topic_id_by_name(server, topic_name: str, client_id: str = None) -> Optional[str]:
    memory = _memory(server)
    return _read(server, "get_topic_id_by_name", topic_name, client_id, memory.topic_ids, str)


def get_post(server, post_id: str, client_id: str = None) -> Optional[dict]:
    post = _read(server, "get_post", post_id, client_id, _memory(server).posts, dict)
    return dict(post) if isinstance(post, dict) else post  # callers may change their copy


def get_post_topics(server, post_id: str, client_id: str = None) -> Any:
    memory = _memory(server)
    topics = _read(server, "get_post_topics", post_id, client_id, memory.post_topics, list)
    return list(topics) if isinstance(topics, list) else topics


def set_pending_mentions(server, asked: Iterable[str] = (), pending: Iterable[str] = ()) -> None:
    """Record which of the ``asked`` agents have mentions to answer (no arguments: unknown)."""
    memory = _memory(server)
    memory.asked_for_mentions = frozenset(map(str, asked))
    memory.with_mentions = frozenset(map(str, pending))


def may_have_mentions(server, agent_id: str) -> bool:
    """False only if the server said this agent had none when the slot started."""
    memory = _memory(server)
    agent_id = str(agent_id)
    return agent_id not in memory.asked_for_mentions or agent_id in memory.with_mentions
