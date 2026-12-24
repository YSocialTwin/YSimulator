"""Memory settings that MemoryConfig.from_mapping skips still reach the engine."""

import pytest

from YSimulator.YClient.memory_runtime import _apply_unmapped_settings

MemoryConfig = pytest.importorskip("yclient_memory.config").MemoryConfig


def test_configured_values_reach_the_config():
    config = MemoryConfig.from_mapping({})
    _apply_unmapped_settings(
        config,
        {
            "memory_digest_update_cadence_rounds": 5,
            "memory_reflection_cadence_rounds": 7,
            "memory_reflection_min_events": 2,
            "memory_nuance_min_score": 0.6,
            "memory_nuance_callback_probability": 0.1,
            "memory_nuance_cues_max_chars": 200,
        },
    )

    assert config.digest_update_cadence_rounds == 5
    assert config.reflection_cadence_rounds == 7
    assert config.reflection_min_events == 2
    assert config.nuance_min_score == 0.6
    assert config.nuance_callback_probability == 0.1
    assert config.nuance_cues_max_chars == 200


def test_unset_values_keep_the_package_defaults():
    config = MemoryConfig.from_mapping({})
    _apply_unmapped_settings(config, {})

    assert config == MemoryConfig.from_mapping({})
