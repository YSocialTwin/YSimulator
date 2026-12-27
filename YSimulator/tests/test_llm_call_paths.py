"""LLM call paths that failed without being seen: each one is run with the real code."""

import logging
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.runnables import RunnableLambda

import YSimulator.YClient.simulation.batch_processor as bp
from YSimulator.YClient import client as client_module
from YSimulator.YClient.LLM_interactions import llm_service, vllm_service


def test_reciprocal_follow_asks_the_model_in_sequential_mode():
    cls = llm_service.LLMService.__ray_metadata__.modified_class
    service = cls.__new__(cls)
    seen = []
    service.llm = RunnableLambda(lambda value: seen.append(value.to_string()) or "FOLLOW")
    service.prompts_config = {}
    with patch.object(service, "_build_persona", lambda *a: "You are {braces}."):
        decision = service.generate_reciprocal_follow_decision(0, {"username": "bob"}, "follow")

    assert decision == "follow"
    assert "You are {braces}." in seen[0] and "bob" in seen[0]


def test_vllm_single_request_path_can_log_its_prompt():
    cls = vllm_service.VLLMService.__ray_metadata__.modified_class
    with patch.object(
        cls, "_get_candidate_gpus_static", staticmethod(lambda config: [(0, 1, 1)])
    ), patch.object(
        cls, "_set_gpu_env_for_attempt_static", staticmethod(lambda *a: None)
    ), patch.object(
        cls, "_initialize", lambda *a: None
    ):
        service = cls()

    service._log_prompt("generate_post", "system", "user", {})


def test_search_texts_pass_through_the_real_batch_resolver():
    processor = bp.BatchProcessor(
        MagicMock(), "c1", MagicMock(), False, False, False, None, logging.getLogger("test")
    )
    with patch.object(processor, "_get_llm_actor") as actor, patch.object(
        processor, "_resolve_batch_future", lambda future, *a, **k: ["a text"]
    ), patch.object(processor, "_search_text_request", lambda *a: {"agent_id": "a1"}), patch.object(
        processor, "_usable_search_text", lambda text: text
    ):
        texts = processor._write_search_texts_batch([("a1", 0, "p1", None, {})], ["COMMENT"])

    assert actor.called and texts == {0: "a text"}


@pytest.mark.parametrize("balanced", [False, True])
def test_gpu_selection_is_logged(balanced):
    actor = MagicMock(spec=["get_gpu_selection_info"])
    actor.get_gpu_selection_info.remote.return_value = {"gpu_id": 1}
    balancer = MagicMock(spec=["get_all_actors"])
    balancer.get_all_actors.return_value = [actor, actor]
    client = MagicMock()
    client.llm_manager = MagicMock(spec=["llm"], llm=balancer if balanced else actor)
    client.simulation_config = {"llm": {"model": "m"}}
    cls = client_module.SimulationClient.__ray_metadata__.modified_class
    with patch.object(client_module.ray, "get", lambda value, **k: value):
        cls._log_gpu_selection_info(client)

    expected = {"gpu_id": 1, "num_actors": 2} if balanced else {"gpu_id": 1}
    client.cost_tracker.log_gpu_selection.assert_called_once_with(expected, "m", "vllm")
