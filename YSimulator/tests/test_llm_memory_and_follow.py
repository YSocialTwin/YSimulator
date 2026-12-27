"""Agent memory in every prompt, and follow decisions taken with the follow prompts."""

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from langchain_core.runnables import RunnableLambda

from YSimulator.YClient.LLM_interactions.llm_service import LLMService
from YSimulator.YClient.LLM_interactions.vllm_service import VLLMService

PROMPTS = json.loads(
    (
        pathlib.Path(__file__).parents[2] / "example" / "llm_population_100" / "prompts.json"
    ).read_text()
)
MEMORY = {
    "name": "ann",
    "memory_post_style_text": "STYLE-MEMORY",
    "memory_reply_context_text": "REPLY-MEMORY",
    "memory_reply_cues_text": "CUES-MEMORY",
    "memory_browse_context_text": "BROWSE-MEMORY",
}
TARGET = {"id": "u2", "username": "bob", "archetype": "broadcaster"}


def make(cls, answer, prompts=PROMPTS):
    """A service without its model: every prompt is recorded and answered with ``answer``."""
    real = cls.__ray_metadata__.modified_class
    service = real.__new__(real)
    service.prompts_config = prompts
    service.seen = []
    if cls is VLLMService:
        service.sampling_params = None
        service.server = service.client_id = None

        def generate(batch, params):
            service.seen.extend(batch)
            return [SimpleNamespace(outputs=[SimpleNamespace(text=answer)]) for _ in batch]

        service.llm = SimpleNamespace(generate=generate)
        service._format_prompt = lambda system, user: f"{system}\n{user}"
    else:

        def invoke(prompt):
            service.seen.append(prompt.to_string())
            return answer

        service.llm = RunnableLambda(invoke)
    return service


@pytest.mark.parametrize(
    "method,request_extra,expected",
    [
        ("generate_post_batch", {"day": 1, "slot": 1}, ["STYLE-MEMORY"]),
        (
            "generate_comment_batch",
            {"post_content": "p", "author_name": "bob"},
            ["REPLY-MEMORY", "CUES-MEMORY"],
        ),
        ("generate_read_reaction_batch", {"post_content": "p"}, ["BROWSE-MEMORY"]),
        ("generate_search_action_batch", {"post_content": "p"}, ["BROWSE-MEMORY"]),
    ],
)
def test_batch_prompts_contain_the_memory(method, request_extra, expected):
    service = make(VLLMService, "IGNORE")
    request = {"cluster_id": 0, "agent_attrs": dict(MEMORY), **request_extra}
    getattr(service, method)([request])
    assert all(text in service.seen[0] for text in expected)


def test_single_search_decision_contains_the_memory():
    service = make(VLLMService, "IGNORE")
    service.decide_search_action(0, "p", dict(MEMORY))
    assert "BROWSE-MEMORY" in service.seen[0]


@pytest.mark.parametrize("cls", [LLMService, VLLMService])
@pytest.mark.parametrize("answer,expected", [("YES", "u2"), ("NO", None), ("", None)])
def test_follow_is_decided_with_the_prompt(cls, answer, expected):
    service = make(cls, answer)
    assert service.generate_follow_decision(0, ["u1", "u2"], {"name": "ann"}, TARGET) == expected
    assert "@bob" in service.seen[0] and "broadcaster" in service.seen[0]


@pytest.mark.parametrize("cls", [LLMService, VLLMService])
@pytest.mark.parametrize(
    "answer,expected",
    [("FOLLOW", "follow"), ("unfollow.", "unfollow"), ("NOCHANGE", "no_change")],
)
def test_secondary_follow_is_decided_with_the_prompt(cls, answer, expected):
    service = make(cls, answer)
    result = service.generate_secondary_follow_decision(0, "a {brace}", False, {}, "bob")
    assert result == expected
    assert "@bob" in service.seen[0] and "a {brace}" in service.seen[0]


@pytest.mark.parametrize("cls", [LLMService, VLLMService])
def test_without_the_prompts_the_configured_probability_is_used(cls):
    service = make(cls, "NO", prompts={})
    with patch("random.random", lambda: 0.0):
        assert service.generate_follow_decision(0, ["u1"], {}, TARGET) == "u1"
        assert service.generate_secondary_follow_decision(0, "p", False) == "follow"
    assert service.seen == []


@pytest.mark.parametrize(
    "answer,expected",
    [
        ("DISLIKE", "ANGRY"),
        ("REPORT TOXIC", "REPORT_TOXIC"),
        ("report_offensive.", "REPORT_OFFENSIVE"),
        ("I would LOVE it", "LOVE"),
        ("IGNORE", "IGNORE"),
        ("I like it", "LIKE"),
    ],
)
def test_batch_and_single_reads_parse_the_answer_alike(answer, expected):
    service = make(VLLMService, answer)
    request = {"cluster_id": 0, "post_content": "p", "agent_attrs": {}}
    assert service.generate_read_reaction_batch([request]) == [expected]
    assert service.generate_read_reaction(0, "p", {}) == expected


def test_unclear_read_answers_keep_their_defaults():
    service = make(VLLMService, "no idea")
    request = {"cluster_id": 0, "post_content": "p", "agent_attrs": {}}
    assert service.generate_read_reaction_batch([request]) == ["IGNORE"]
    assert service.generate_read_reaction(0, "p", {}) == "LIKE"


@pytest.mark.parametrize("cls", [LLMService, VLLMService])
def test_commentaries_and_reads_fill_the_example_prompts(cls):
    service = make(cls, "a text")
    service.prompt_logger = None
    service.generate_image_commentary("a cat", ["pets"], {"name": "ann"}, 0)
    service.generate_news_commentary({"title": "TITLE", "summary": "s"}, "SITE")
    service.generate_read_reaction(0, "p", {})
    assert len(service.seen) == 3
    assert "a cat" in service.seen[0]
    assert "SITE" in service.seen[1] and "TITLE" in service.seen[1]
