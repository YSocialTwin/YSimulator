"""
Profiles found by id are the ones a scan of the list would find.
"""

from types import SimpleNamespace

from YSimulator.YClient.profile_lookup import find_profile


def _scan(profiles, agent_id):
    return next((a for a in profiles if a.id == agent_id), None)


def _agent(number):
    return SimpleNamespace(id=f"a{number}")


def test_same_answer_as_a_scan_while_the_population_changes():
    profiles = [_agent(number) for number in range(50)]
    ids = [f"a{number}" for number in range(60)]

    def check():
        for agent_id in ids:
            assert find_profile(profiles, agent_id) is _scan(profiles, agent_id)

    check()
    profiles.append(_agent(55))  # joins
    check()
    del profiles[10]  # leaves, the others move
    check()
    profiles[0] = _agent(57)  # replaced in place
    check()
    profiles[5] = SimpleNamespace(id=profiles[5].id)  # new object, same id
    check()
    profiles.clear()
    check()


def test_two_populations_are_kept_apart():
    first, second = [_agent(1)], [_agent(1)]
    assert find_profile(first, "a1") is first[0]
    assert find_profile(second, "a1") is second[0]
    assert find_profile(first, "a1") is first[0]
