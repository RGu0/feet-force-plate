from __future__ import annotations

import numpy as np
import pytest

from cloud.analysis.saturated_capture import (
    SATURATION_REPAIR_VERSION,
    SaturatedCaptureUnrepairable,
    standardize_saturated_capture,
)
from tests.hardware_standardization.test_quality_gate import _baseline, _frame


def test_repair_uses_only_normal_neighbours_and_preserves_the_original() -> None:
    values = np.full((48, 64), 20, dtype=np.uint8)
    values[43, 15:17] = 255
    values[42, 14] = 200
    values[42, 15:17] = 80
    values[43, 14] = 80
    original = _frame(values, timestamp_ns=100, source_index=0)
    result = standardize_saturated_capture(
        "test-saturated", (original,), baseline_reference=_baseline(),
        known_bad_cells=frozenset({(42, 14)}),
    )

    assert original.values.tobytes() == values.tobytes()
    observation = result.frames[0]
    assert observation.estimated_force_n is not None
    assert observation.repaired_count is not None
    for column, expected in ((15, 50.0), (16, 20.0)):
        index = 43 + 48 * column
        assert observation.raw_count[index] == 255
        assert observation.repaired_count[index] == expected
    assert observation.repaired_count[42 + 48 * 14] == 200
    assert observation.estimated_force_n[43 + 48 * 15] > observation.estimated_force_n[0]
    assert SATURATION_REPAIR_VERSION in observation.quality_flags


def test_repair_rejects_a_point_without_normal_neighbours() -> None:
    values = np.full((48, 64), 20, dtype=np.uint8)
    values[40:43, 10:13] = 255
    original = _frame(values, timestamp_ns=100, source_index=0)
    with pytest.raises(SaturatedCaptureUnrepairable, match="row=41, column=11"):
        standardize_saturated_capture(
            "test-saturated", (original,), baseline_reference=_baseline(),
        )
    assert original.values.tobytes() == values.tobytes()


def test_repair_handles_observed_rows_and_leaves_clean_frame_unmodified() -> None:
    values = np.full((48, 64), 30, dtype=np.uint8)
    saturated_rows = (40, 43, 45, 46)
    values[list(saturated_rows)] = 255
    raw = _frame(values, timestamp_ns=100, source_index=0)
    clean = _frame(np.full_like(values, 40), timestamp_ns=200, source_index=1)

    result = standardize_saturated_capture(
        "test-saturated", (raw, clean), baseline_reference=_baseline(),
    )

    repaired, untouched = result.frames
    assert repaired.repaired_count is not None
    for row in saturated_rows:
        for column in (0, 32, 63):
            index = row + 48 * column
            assert repaired.raw_count[index] == 255
            assert repaired.repaired_count[index] == 30.0
    assert raw.values.tobytes() == values.tobytes()
    assert untouched.repaired_count is None
    assert SATURATION_REPAIR_VERSION not in untouched.quality_flags
