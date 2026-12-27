"""The texts and annotations of the LLM agents, on the sequential and the batch path."""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from YSimulator.YClient.LLM_interactions.vllm_service import VLLMService
from YSimulator.YClient.simulation import batch_processor as bp
from YSimulator.YClient.text_support.text_annotator import annotate_text


class Remote:
    """A remote method: ``ray.get`` of its result is the result itself (patched below)."""

    def __init__(self, fn):
        self.remote = fn


class Actor:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def call(*args):
            self.calls.append((name, args))
            if name.endswith("_batch"):
                return [f"{name} {i}" for i in range(len(args[0]))]
            return f"{name} text"

        return Remote(call)


class Server:
    get_user = Remote(lambda *a, **k: {"username": "bob"})
    get_thread_context = Remote(lambda *a, **k: [])
    get_post = Remote(lambda *a, **k: {"user_id": "u2", "tweet": "hello"})


@pytest.fixture
def processor():
    proc = bp.BatchProcessor(
        Server(), "c1", Actor(), False, False, False, None, logging.getLogger()
    )
    with patch("ray.get", lambda value, **k: value), patch.object(
        bp.server_reads, "get_post", lambda *a, **k: {"user_id": "u2", "tweet": "hello"}
    ), patch.object(proc, "_strip_invalid_mentions", lambda text: text), patch.object(
        proc.retry_handler, "retry_with_backoff", lambda fn, futures, **k: list(futures)
    ), patch.object(
        proc,
        "_resolve_vllm_request_batches",
        lambda batch_requests, batch_call_fn, **k: batch_call_fn(batch_requests),
    ):
        yield proc


def search_item(decision):
    context = {
        "post_content": "hello",
        "agent_attrs": {"name": "a"},
        "comment_attrs": {"name": "a"},
        "post_data": {"user_id": "u2", "tweet": "hello"},
    }
    if decision is not None:
        context["type"] = "search_decision"
    return ("a1", 0, "p1", decision, context)


@pytest.mark.parametrize(
    "decision,method", [("COMMENT", "generate_comment"), ("SHARE", "generate_share_commentary")]
)
def test_sequential_search_decision_publishes_generated_text(processor, decision, method):
    actions = []
    processor._gather_reactions_standard([search_item(decision)], actions, lambda *a: None)
    assert [(a.action_type, a.content) for a in actions] == [(decision, f"{method} text")]


def test_sequential_share_is_saved_as_a_share(processor):
    actions = []
    item = ("a1", 0, "p1", "my view", {"type": "share", "action_type": "SHARE"})
    processor._gather_reactions_standard([item], actions, lambda *a: None)
    assert [(a.action_type, a.content) for a in actions] == [("SHARE", "my view")]


def test_sequential_reaction_after_search_is_unchanged(processor):
    actions = []
    processor._gather_reactions_standard([search_item("LOVE")], actions, lambda *a: None)
    assert [(a.action_type, a.content) for a in actions] == [("LOVE", None)]
    assert processor.llm.calls == []


@pytest.mark.parametrize(
    "decision,method",
    [("COMMENT", "generate_comment_batch"), ("SHARE", "generate_share_commentary_batch")],
)
def test_batch_search_decision_publishes_generated_text(processor, decision, method):
    actions = []
    item = search_item(None)
    with patch.object(processor, "llm", Actor()) as actor:
        actor.generate_search_action_batch = Remote(lambda requests: [decision])
        processor._process_vllm_search_batch([item], actions, lambda *a: None)
    assert [(a.action_type, a.content) for a in actions] == [(decision, f"{method} 0")]


@pytest.mark.parametrize("answer", ["COMMENT", "SHARE"])
def test_batch_read_never_publishes_an_action_name(processor, answer):
    actions = []
    item = ("a1", 0, "p1", None, {"type": "read", "post_content": "hello", "agent_attrs": {}})
    with patch.object(processor, "llm", Actor()) as actor:
        actor.generate_read_reaction_batch = Remote(lambda requests: [answer])
        processor._process_vllm_read_batch([item], actions, lambda *a: None)
    assert actions == []


def test_emotions_are_extracted_with_a_pool_of_actors():
    actor = SimpleNamespace(extract_emotions=Remote(lambda text: ["joy"]))

    class LLMActorPool:  # the helper recognises a pool by its class name
        def get_live_actor_for_agent(self, key):
            return actor

    with patch("ray.get", lambda value: value):
        result = annotate_text("hi", False, False, None, True, llm_handle=LLMActorPool())
    assert result["emotions"] == ["joy"]


def vllm_service(prompts_config, answers):
    cls = VLLMService.__ray_metadata__.modified_class  # the class behind the Ray actor
    service = cls.__new__(cls)
    service.prompts_config = prompts_config
    service.sampling_params = None
    service.seen = []

    def generate(prompts, params):
        service.seen.extend(prompts)
        return [SimpleNamespace(outputs=[SimpleNamespace(text=a)]) for a in answers]

    service.llm = SimpleNamespace(generate=generate)
    service._build_persona = lambda *a, **k: "PERSONA"
    return service


def test_batch_search_uses_the_configured_prompt_and_whole_words():
    config = {
        "decide_search_action": {"system_template": "", "user_template": "CUSTOM {post_content}"}
    }
    service = vllm_service(config, ["DISLIKE", "Share."])
    requests = [{"cluster_id": 0, "post_content": "x"}] * 2
    assert service.generate_search_action_batch(requests) == ["IGNORE", "SHARE"]
    assert all("CUSTOM x" in prompt for prompt in service.seen)


def test_batch_service_offers_the_crosspost_calls():
    service = vllm_service({}, [" answer "])
    assert service.decide_crosspost("n", "p", "publish", "text", "mastodon") == "answer"
    assert service.adapt_crosspost("forum", "text", "microblogging") in ("answer", "")
