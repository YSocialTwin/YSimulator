"""Chunking and dispatch of the batch LLM requests."""

import logging

from YSimulator.YClient.simulation import batch_processor as bp


class _Method:
    def __init__(self, log, actor):
        self.log, self.actor = log, actor

    def remote(self, chunk):
        self.log.append(("send", self.actor, list(chunk)))
        return (self.actor, list(chunk))


class _Actor:
    def __init__(self, log, name):
        self.work = _Method(log, name)


class LLMActorPool:  # the name is what the processor looks at
    def __init__(self, log, num_actors):
        self.num_actors = num_actors
        self.actors = [_Actor(log, i) for i in range(num_actors)]

    def get_live_actor_at(self, idx):
        return self.actors[idx % self.num_actors]

    def get_live_actor_for_agent(self, agent_id):
        return self.actors[0]


def _processor(llm, log, fail=(), chunk_size=None):
    processor = bp.BatchProcessor(
        server=None,
        client_id="c",
        llm=llm,
        enable_sentiment=False,
        enable_toxicity=False,
        enable_emotions=False,
        perspective_api_key=None,
        logger=logging.getLogger("test"),
        batch_chunk_size=chunk_size,
    )

    def resolve(future, message, timeout_seconds=0):
        actor, chunk = future
        log.append(("wait", actor, chunk))
        if set(chunk) & set(fail):
            raise RuntimeError("boom")
        return [f"r{x}" for x in chunk]

    processor._resolve_batch_future = resolve
    return processor


def _run(processor, items, **kwargs):
    return processor._resolve_vllm_request_batches(
        batch_requests=items,
        batch_call_fn=lambda chunk: processor._get_llm_actor("a").work.remote(chunk),
        single_call_fn=None,
        error_message="test",
        timeout_seconds=1,
        **kwargs,
    )


def test_single_actor_keeps_chunks_of_eight_one_after_the_other():
    log = []
    processor = _processor(_Actor(log, 0), log)
    assert _run(processor, list(range(20))) == [f"r{x}" for x in range(20)]
    assert [(e[0], len(e[2])) for e in log] == [
        ("send", 8),
        ("wait", 8),
        ("send", 8),
        ("wait", 8),
        ("send", 4),
        ("wait", 4),
    ]


def test_chunk_size_is_configurable():
    log = []
    processor = _processor(_Actor(log, 0), log, chunk_size=16)
    _run(processor, list(range(20)))
    assert [len(e[2]) for e in log if e[0] == "send"] == [16, 4]


def test_pool_divides_the_list_and_sends_before_waiting():
    log = []
    processor = _processor(LLMActorPool(log, 4), log)
    assert _run(processor, list(range(10))) == [f"r{x}" for x in range(10)]
    assert [e[0] for e in log] == ["send"] * 4 + ["wait"] * 4
    assert [e[1] for e in log if e[0] == "send"] == [0, 1, 2, 3]
    assert processor._actor_slot is None


def test_failing_chunk_uses_the_fallback_only_for_its_requests(monkeypatch):
    monkeypatch.setattr(bp.time, "sleep", lambda s: None)
    log = []
    processor = _processor(_Actor(log, 0), log, fail=[3])
    out = _run(processor, list(range(6)), max_chunk_size=2, fallback=list)
    assert out == ["r0", "r1", [], [], "r4", "r5"]


def test_batched_secondary_follow_sends_the_prompts_of_the_single_calls():
    """Same prompts and same decisions, in one generate call."""
    from types import SimpleNamespace

    from YSimulator.YClient.LLM_interactions.remote_batch_service import _VLLMServiceBase

    calls = []

    def generate(prompts, params):
        calls.append(list(prompts))
        return [
            SimpleNamespace(outputs=[SimpleNamespace(text="UNFOLLOW" if "bob" in p else "FOLLOW")])
            for p in prompts
        ]

    service = _VLLMServiceBase.__new__(_VLLMServiceBase)
    service.llm = SimpleNamespace(generate=generate)
    service.sampling_params = None
    service.prompts_config = {
        "decide_secondary_follow": {
            "system_template": "{persona}",
            "user_template": "{author_username}: {post_content}",
        }
    }
    service._build_persona = lambda cluster_id, attrs=None: f"persona{cluster_id}"
    service._format_prompt = lambda system, user: f"{system}|{user}"

    requests = [
        {
            "cluster_id": i,
            "post_content": "hello",
            "is_currently_following": False,
            "agent_attrs": None,
            "author_username": name,
        }
        for i, name in enumerate(["alice", "bob"])
    ]
    single = [service.generate_secondary_follow_decision(**r) for r in requests]
    single_prompts = [c[0] for c in calls]
    calls.clear()

    assert service.generate_secondary_follow_decision_batch(requests) == single
    assert calls == [single_prompts]
