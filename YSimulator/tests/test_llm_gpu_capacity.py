"""A vLLM pool that could never be placed is refused instead of hanging the run."""

import pytest

from YSimulator.YClient.llm_utils import load_balancer as lb


def _cluster(monkeypatch, total, available=None, existing=()):
    monkeypatch.setattr(lb.ray, "cluster_resources", lambda: {"GPU": total})
    monkeypatch.setattr(
        lb.ray, "available_resources", lambda: {"GPU": total if available is None else available}
    )

    def get_actor(name, namespace=None):
        if name not in existing:
            raise ValueError(name)
        return name

    monkeypatch.setattr(lb.ray, "get_actor", get_actor)


def _check(config, num_actors, reuse=False):
    lb._check_gpu_capacity(config, num_actors, reuse, "vllm", "p", None, None)


def test_more_gpus_than_the_cluster_has_is_an_error(monkeypatch):
    _cluster(monkeypatch, total=1)
    with pytest.raises(RuntimeError, match="num_actors=2"):
        _check({}, 2)


@pytest.mark.parametrize("config,num_actors", [({}, 1), ({"gpu_per_actor": 0.25}, 4)])
def test_configurations_that_fit_are_accepted(monkeypatch, config, num_actors):
    _cluster(monkeypatch, total=1)
    _check(config, num_actors)


def test_busy_gpus_are_not_an_error(monkeypatch):
    _cluster(monkeypatch, total=1, available=0)
    _check({}, 1)


def test_an_existing_shared_pool_needs_no_free_gpu(monkeypatch):
    _cluster(monkeypatch, total=1, existing={"p_vllm_0", "p_vllm_1"})
    _check({}, 2, reuse=True)


def test_a_cluster_without_gpus_is_only_reported(monkeypatch):
    _cluster(monkeypatch, total=0)
    _check({}, 1)
