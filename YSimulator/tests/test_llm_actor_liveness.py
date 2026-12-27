"""The liveness check of the LLM pool must not wait behind the queued work, and must still find dead actors."""

import logging
import time

import pytest
import ray

from YSimulator.YClient.llm_utils.load_balancer import LLMLoadBalancer, LoadBalancingStrategy


@ray.remote
class _Worker:
    def work(self, seconds):
        time.sleep(seconds)
        return "done"


@pytest.fixture(scope="module")
def ray_session():
    started = not ray.is_initialized()
    if started:
        ray.init(num_cpus=2, include_dashboard=False)
    yield
    if started:
        ray.shutdown()


def _pool():
    pool = LLMLoadBalancer.__new__(LLMLoadBalancer)
    pool.logger = logging.getLogger("test")
    pool.num_actors = 1
    pool.strategy = LoadBalancingStrategy.HASH
    pool.actors = [_Worker.remote()]

    def recreate(idx):
        pool.actors[idx] = _Worker.remote()
        return pool.actors[idx]

    pool._create_actor_at_index = recreate
    return pool


def test_check_does_not_wait_for_queued_work(ray_session):
    pool = _pool()
    pool.begin_round()
    actor = pool.get_live_actor_for_agent("a")
    ray.get(actor.work.remote(0))
    busy = actor.work.remote(3)
    start = time.monotonic()
    for _ in range(5):
        assert pool.get_live_actor_for_agent("a") is actor
    assert time.monotonic() - start < 1.5
    ray.get(busy)


def test_dead_actor_is_replaced_at_the_next_round(ray_session):
    pool = _pool()
    pool.begin_round()
    actor = pool.get_live_actor_for_agent("a")
    ray.kill(actor)
    time.sleep(1)
    pool.begin_round()
    assert pool.get_live_actor_for_agent("a") is not actor


def test_dead_actor_is_replaced_within_the_round(ray_session):
    pool = _pool()
    pool.begin_round()
    actor = pool.get_live_actor_for_agent("a")
    ray.get(actor.work.remote(0))
    ray.kill(actor)
    time.sleep(1)
    replacement = actor
    for _ in range(3):
        replacement = pool.get_live_actor_for_agent("a")
        time.sleep(0.5)
    assert replacement is not actor
    assert ray.get(replacement.work.remote(0)) == "done"
