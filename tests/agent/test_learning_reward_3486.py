"""#3486 pins — realtime_learning reward validation + bounded experience store.

The audit found record_experience stored a non-numeric reward verbatim
BEFORE validating: every statistics.mean over the store then raised
TypeError ("error" status) until restart, while record_experience kept
appending and the experience list grew without limit.
"""

import math

import agent_app.ai.realtime_learning as rl
from agent_app.ai.realtime_learning import RealTimeLearningSystem


def _record(system: RealTimeLearningSystem, reward=1.0, **extra):
    data = {"context": {"env": "test"}, "action": "act", "outcome": "success", "reward": reward}
    data.update(extra)
    return system.record_experience(data)


def test_string_reward_rejected_before_append():
    system = RealTimeLearningSystem()
    result = _record(system, reward="not-a-number")
    assert result["status"] == "error"
    assert result["message"] == "reward must be a finite number"
    assert len(system.experiences) == 0
    assert len(system.performance_history) == 0


def test_null_reward_rejected():
    system = RealTimeLearningSystem()
    result = _record(system, reward=None)
    assert result["status"] == "error"
    assert len(system.experiences) == 0


def test_non_finite_rewards_rejected():
    system = RealTimeLearningSystem()
    for bad in (math.nan, math.inf, -math.inf):
        assert _record(system, reward=bad)["status"] == "error"
    assert len(system.experiences) == 0


def test_bool_reward_rejected():
    system = RealTimeLearningSystem()
    assert _record(system, reward=True)["status"] == "error"
    assert len(system.experiences) == 0


def test_valid_rewards_still_record():
    system = RealTimeLearningSystem()
    assert _record(system, reward=1)["status"] == "success"  # int accepted
    assert _record(system, reward=0.5)["status"] == "success"
    assert _record(system)["status"] == "success"  # default 0.0
    assert len(system.experiences) == 3
    assert all(isinstance(e.reward, float) for e in system.experiences)


def test_statistics_survive_bad_reward_attempts():
    """The poison-pill shape from the audit: bad rewards must not break
    statistics, and rejected records must not append."""
    system = RealTimeLearningSystem()
    _record(system, reward=1.0)
    for bad in ("x", None, math.nan):
        _record(system, reward=bad)
    stats = system.get_learning_statistics()
    assert stats["status"] == "success"
    assert stats["total_experiences"] == 1
    assert stats["average_reward"] == 1.0


def test_experience_store_is_bounded(monkeypatch):
    monkeypatch.setattr(rl, "MAX_EXPERIENCES", 50)
    system = RealTimeLearningSystem()
    for i in range(60):
        assert _record(system, reward=float(i))["status"] == "success"
    assert len(system.experiences) == 50
    # Oldest evicted — window holds the most recent 50.
    assert system.experiences[0].reward == 10.0
    assert system.experiences[-1].reward == 59.0


def test_statistics_computed_over_bounded_window(monkeypatch):
    monkeypatch.setattr(rl, "MAX_EXPERIENCES", 10)
    system = RealTimeLearningSystem()
    for _i in range(10):
        _record(system, reward=0.0)
    for _i in range(10):
        _record(system, reward=1.0)
    stats = system.get_learning_statistics()
    assert stats["status"] == "success"
    assert stats["total_experiences"] == 10
    assert stats["average_reward"] == 1.0  # only the retained window
