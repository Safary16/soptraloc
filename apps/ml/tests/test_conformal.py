from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from apps.ml.conformal import (
    RecencyOptions,
    select_recency_options,
    weighted_conformal_offset,
)


def test_recency_weighting_reacts_to_recent_tail() -> None:
    start = datetime(2026, 1, 1)
    times = [start + timedelta(days=idx) for idx in range(100)]
    actual = [1.0] * 94 + [20.0] * 6
    predicted = [0.0] * 100
    plain, _ = weighted_conformal_offset(
        actual, predicted, times, RecencyOptions(half_life_days=None, window_days=None, min_samples=2)
    )
    recent, info = weighted_conformal_offset(
        actual, predicted, times, RecencyOptions(half_life_days=1.0, window_days=None, min_samples=2)
    )
    assert recent > plain
    assert recent == 20.0
    assert info["n_used"] == 100
    assert float(info["effective_n"]) < 20.0


def test_window_falls_back_when_it_has_too_few_samples() -> None:
    times = [datetime(2026, 1, 1) + timedelta(days=idx) for idx in range(40)]
    actual = np.arange(40.0)
    _, info = weighted_conformal_offset(
        actual, np.zeros(40), times, RecencyOptions(half_life_days=2.0, window_days=1.0, min_samples=30)
    )
    assert info["n_used"] == 40


def test_selection_uses_only_expanding_validation_blocks() -> None:
    rng = np.random.default_rng(20261219)
    times = [datetime(2026, 1, 1) + timedelta(hours=6 * idx) for idx in range(240)]
    residual = np.linspace(1.0, 20.0, 240) + rng.normal(0.0, 0.2, 240)
    selected, report = select_recency_options(residual, np.zeros(240), times)
    assert report["selection"] == "expanding_blocked_validation_only"
    assert report["folds"] >= 1
    assert report["candidates"]
    offset, info = weighted_conformal_offset(residual, np.zeros(240), times, selected)
    assert np.isfinite(offset)
    assert int(info["n_used"]) >= 30
    assert all("test" not in str(candidate).lower() for candidate in report["candidates"])
