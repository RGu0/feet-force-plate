from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from client.hardware_standardization.defect_repair import (
    SensorDefectRepairPolicy,
    SensorRepairMethod,
    repair_sensor_defects,
)


def _frames(values: np.ndarray, count: int = 3) -> tuple[np.ndarray, ...]:
    return tuple(values.copy() for _ in range(count))


def test_isolated_bad_cell_uses_spatial_median_without_mutating_input() -> None:
    values = np.full((9, 11), 10.0)
    values[4, 5] = 255.0
    before = values.copy()

    result = repair_sensor_defects(
        _frames(values), known_bad_cells=frozenset({(4, 5)})
    )

    assert result.valid
    assert result.frames[0].values[4, 5] == 10.0
    assert result.frames[0].repair_mask[4, 5]
    assert result.frames[0].methods[4, 5] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN
    assert np.array_equal(values, before)


@pytest.mark.parametrize("transpose", [False, True], ids=["row", "column"])
def test_detected_low_line_is_not_a_donor_for_adjacent_known_bad_cell(
    transpose: bool,
) -> None:
    values = np.full((11, 13), 100, dtype=np.uint8)
    values[4, :] = 2
    values[5, 4:7] = [10, 255, 20]
    values[6, 4] = 30
    no_line = values.copy()
    no_line[4, :4] = no_line[4, 7:] = 100
    matrices = (values.T, no_line.T) if transpose else (values, no_line)
    before = tuple(matrix.copy() for matrix in matrices)
    target = (5, 5)
    bad = frozenset({target})

    result = repair_sensor_defects(matrices, known_bad_cells=bad)
    repeated = repair_sensor_defects(matrices, known_bad_cells=bad)

    assert result.valid
    expected_line = ((4,), ())
    no_lines = ((), ())
    assert result.detected_missing_rows_per_frame == (no_lines if transpose else expected_line)
    assert result.detected_missing_columns_per_frame == (expected_line if transpose else no_lines)
    assert result.frames[0].values[target] == 30  # Median of 10, 20, 30, 100, 100.
    assert result.frames[1].values[target] == 15  # The three low donors are healthy here.
    assert result.frames[0].repair_mask[4, 4]
    assert result.method_counts == repeated.method_counts
    for matrix, original, frame, replay in zip(
        matrices, before, result.frames, repeated.frames, strict=True
    ):
        assert frame.repair_mask[target]
        assert frame.methods[target] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN
        np.testing.assert_array_equal(matrix, original)
        np.testing.assert_array_equal(frame.values, replay.values)
        np.testing.assert_array_equal(frame.repair_mask, replay.repair_mask)
        np.testing.assert_array_equal(frame.methods, replay.methods)


def test_known_bad_cell_keeps_raw_count_when_only_donors_are_on_detected_line() -> None:
    values = np.full((11, 13), 255, dtype=np.uint8)
    values[4, :] = 2
    values[4, [4, 6]] = 100
    target = (5, 5)
    values[target] = 7

    result = repair_sensor_defects(
        (values,),
        known_bad_cells=frozenset({target}),
        known_excluded_cells=frozenset((3, column) for column in (0, 1, 2, 4, 6)),
    )

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((4,),)
    frame = result.frames[0]
    assert frame.values[target] == values[target] == 7
    assert not frame.repair_mask[target]
    assert frame.methods[target] is None
    # The original line pass has exactly eight supported positions, including
    # the one supported by the provisional median of 100 at the target.
    np.testing.assert_array_equal(np.flatnonzero(frame.repair_mask[4]), [3, 5, 7, 8, 9, 10, 11, 12])
    assert frame.values[4, 5] == 177.5


def test_corrected_known_bad_cell_does_not_change_line_missing_ratio() -> None:
    values = np.full((11, 13), 100, dtype=np.uint8)
    values[4, :] = 2
    values[4, [5, 12]] = 100
    values[5, 0] = 0
    values[5, 4:7] = [10, 255, 10]
    values[6, 4:7] = [0, 10, 0]
    target = (5, 5)

    result = repair_sensor_defects((values,), known_bad_cells=frozenset({target}))

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((4,),)
    frame = result.frames[0]
    assert frame.values[target] == 10
    assert frame.methods[target] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN
    # With the provisional median of 6, 10 of 11 supported positions are
    # missing. Rechecking with 10 would lower that ratio below the threshold.
    repaired_columns = np.flatnonzero(frame.repair_mask[4])
    np.testing.assert_array_equal(repaired_columns, [1, 2, 3, 4, 6, 7, 8, 9, 10, 11])
    np.testing.assert_array_equal(
        frame.values[4, repaired_columns], [100, 100, 100, 55, 55, 100, 100, 100, 100, 100]
    )


def test_directional_repair_keeps_full_scale_donor_off_detected_line() -> None:
    values = np.full((11, 13), 100, dtype=np.uint8)
    values[4, :] = 2
    values[np.ix_([3, 5], [4, 6])] = 2
    target = (4, 5)
    values[target] = values[3, 5] = 255

    result = repair_sensor_defects((values,), known_bad_cells=frozenset({target}))

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((4,),)
    frame = result.frames[0]
    assert frame.values[target] == 177.5
    assert frame.repair_mask[target]
    assert frame.methods[target] is SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION


@pytest.mark.parametrize("transpose", [False, True], ids=["row", "column"])
def test_known_cell_above_missing_threshold_keeps_spatial_median(transpose: bool) -> None:
    values = np.full((11, 25), 100, dtype=np.uint8)
    values[4, :] = 2
    values[4, 4:7] = 255
    values[3, 5] = 200
    matrix = values.T if transpose else values
    target = (5, 4) if transpose else (4, 5)

    result = repair_sensor_defects((matrix,), known_bad_cells=frozenset({target}))

    assert result.valid
    candidates = (
        result.detected_missing_columns_per_frame if transpose
        else result.detected_missing_rows_per_frame
    )
    assert candidates == ((4,),)
    frame = result.frames[0]
    assert frame.values[target] == 100  # Keep the median, not the directional estimate of 150.
    assert frame.repair_mask[target]
    assert frame.methods[target] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN


@pytest.mark.parametrize("transpose", [False, True], ids=["row", "column"])
def test_known_cell_directional_repair_uses_corrected_neighbor_median(transpose: bool) -> None:
    values = np.full((11, 13), 100, dtype=np.uint8)
    values[4, :] = 2
    values[3, [4, 6]] = 2
    # The provisional median falls below the directional threshold unless
    # the detected line happens to contain the higher value in `varied`.
    values[5, 4:7] = [2, 255, 6]
    values[6, 4] = 30
    values[4, 5] = 255
    varied = values.copy()
    varied[4, 6] = 100
    matrices = (values.T, varied.T) if transpose else (values, varied)
    target = (5, 4) if transpose else (4, 5)
    neighbor = (5, 5)

    result = repair_sensor_defects(matrices, known_bad_cells=frozenset({target, neighbor}))

    assert result.valid
    candidates = (
        result.detected_missing_columns_per_frame if transpose
        else result.detected_missing_rows_per_frame
    )
    assert candidates == ((4,), (4,))
    method = (
        SensorRepairMethod.VERTICAL_LINE_DIRECTIONAL_INTERPOLATION if transpose
        else SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION
    )
    for frame in result.frames:
        assert frame.values[neighbor] == 30
        assert frame.values[target] == 65  # (100 + the corrected median of 30) / 2.
        assert frame.methods[target] is method


@pytest.mark.parametrize("raw_neighbor", [200, 255])
def test_unfilled_known_neighbor_cannot_supply_the_only_directional_pair(raw_neighbor: int) -> None:
    values = np.full((11, 25), 255, dtype=np.uint8)
    values[[4, 6], :] = 2
    values[6, 4:7] = 100
    target, neighbor = (4, 5), (5, 5)
    values[target], values[neighbor] = 7, raw_neighbor

    result = repair_sensor_defects((values,), known_bad_cells=frozenset({target, neighbor}))

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((4, 6),)
    frame = result.frames[0]
    for cell in (target, neighbor):
        assert frame.values[cell] == values[cell]
        assert not frame.repair_mask[cell]
        assert frame.methods[cell] is None


def test_unfilled_known_neighbor_does_not_bias_another_directional_pair() -> None:
    values = np.full((11, 13), 255, dtype=np.uint8)
    values[4, :] = 2
    target, neighbor = (4, 5), (6, 5)
    values[target], values[neighbor] = 7, 40

    result = repair_sensor_defects(
        (values,),
        known_bad_cells=frozenset({target, neighbor}),
        policy=SensorDefectRepairPolicy(median_window=5),
    )

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((4,),)
    frame = result.frames[0]
    assert frame.values[target] == 255
    assert frame.methods[target] is SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION
    assert frame.values[neighbor] == 40
    assert not frame.repair_mask[neighbor]
    assert frame.methods[neighbor] is None


@pytest.mark.parametrize("transpose", [False, True], ids=["row", "column"])
def test_outer_pair_does_not_bypass_unsupported_off_line_neighbors(transpose: bool) -> None:
    values = np.full((15, 25), 100, dtype=np.uint8)
    values[7, :] = 2
    values[5:10, 10:15] = 2
    values[7, 12] = 255
    values[[5, 9], 12] = 100
    target = (12, 7) if transpose else (7, 12)

    result = repair_sensor_defects(
        (values.T if transpose else values,),
        known_bad_cells=frozenset({target}),
        policy=SensorDefectRepairPolicy(median_window=5),
    )

    assert result.valid
    assert result.detected_missing_rows_per_frame == (((),) if transpose else ((7,),))
    assert result.detected_missing_columns_per_frame == (((7,),) if transpose else ((),))
    frame = result.frames[0]
    assert frame.values[target] == 2
    assert frame.methods[target] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN


def test_known_cell_respects_column_recheck_after_row_repair() -> None:
    values = np.full((11, 15), 100, dtype=np.uint8)
    values[4, :] = values[1:, 7] = 2
    values[4, 7] = 100
    values[np.ix_([7, 9], [6, 8])] = 2
    target = (8, 7)
    values[target] = 255
    result = repair_sensor_defects((values,), known_bad_cells=frozenset({target}))
    assert result.detected_missing_rows_per_frame == ((4,),)
    assert result.detected_missing_columns_per_frame == ((7,),)
    frame = result.frames[0]
    # Row repair adds support at (4, 7), dropping the missing ratio from 7/8 to 7/9.
    np.testing.assert_array_equal(frame.values[4, 6:9], [100, 100, 100])
    assert frame.values[target] == 2
    assert frame.methods[target] is SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN


@pytest.mark.parametrize("transpose", [False, True], ids=["rows", "columns"])
@pytest.mark.parametrize(("window", "support"), [(3, "ok"), (5, "ok"), (5, "low"), (5, "excluded")])
def test_known_cell_directional_repair_excludes_other_detected_lines(
    transpose: bool, window: int, support: str,
) -> None:
    values = np.full((21, 21), 100, dtype=np.uint8)
    values[9, :] = [2] * 11 + [20] * 10
    values[10, :] = [20] * 11 + [2] * 10
    values[8, [4, 6]] = 10
    values[10, [4, 6]] = 2
    if window == 5:
        values[7, [3, 4, 6, 7]] = values[11, [3, 4, 6, 7]] = 2
    values[9, 5] = 255
    if support == "low":
        values[10, 5] = 2
    target = (5, 9) if transpose else (9, 5)
    adjacent = (5, 10) if transpose else (10, 5)
    result = repair_sensor_defects(
        (values.T if transpose else values,),
        known_bad_cells=frozenset({target}),
        known_excluded_cells=frozenset({adjacent}) if support == "excluded" else frozenset(),
        policy=SensorDefectRepairPolicy(median_window=window),
    )

    assert result.valid
    candidates = (
        result.detected_missing_columns_per_frame if transpose
        else result.detected_missing_rows_per_frame
    )
    assert candidates == ((9, 10),)
    frame = result.frames[0]
    assert frame.values[target] == (10 if window == 3 else 100 if support == "ok" else 2)
    assert frame.repair_mask[target]
    other_cell = (2, 9) if transpose else (9, 2)
    assert frame.values[other_cell] == (60 if window == 3 else 80)
    expected_method = SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN
    if window == 5 and support == "ok":
        expected_method = (
            SensorRepairMethod.VERTICAL_LINE_DIRECTIONAL_INTERPOLATION if transpose
            else SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION
        )
    assert frame.methods[target] is expected_method


def test_single_horizontal_drop_line_uses_pre_interpolation_directional_interpolation() -> None:
    values = np.zeros((13, 17), dtype=np.float64)
    values[3:10, 2:15] = 100.0
    values[6, 2:15] = 0.0

    result = repair_sensor_defects(
        _frames(values, count=1),
    )

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((6,),)
    assert result.detected_missing_columns_per_frame == ((),)
    assert result.persistent_missing_rows == ()
    assert np.all(result.frames[0].values[6, 2:15] == 100.0)
    assert np.all(result.frames[0].repair_mask[6, 2:15])
    assert {
        method
        for method in result.frames[0].methods[6, 2:15]
    } == {SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION}
    assert not np.any(result.frames[0].repair_mask[2])
    assert not np.any(result.frames[0].repair_mask[10])


def test_single_vertical_drop_line_uses_pre_interpolation_row_median_window_five() -> None:
    values = np.zeros((13, 17), dtype=np.float64)
    values[2:11, 4:13] = 100.0
    values[2:11, 8] = 0.0

    result = repair_sensor_defects(
        _frames(values, count=1),
        policy=SensorDefectRepairPolicy(median_window=5),
    )

    assert result.valid
    assert result.detected_missing_columns_per_frame == ((8,),)
    assert result.persistent_missing_columns == ()
    assert np.all(result.frames[0].values[2:11, 8] == 100.0)
    assert np.all(result.frames[0].repair_mask[2:11, 8])


def test_directional_interpolation_preserves_a_cross_line_gradient() -> None:
    values = np.zeros((13, 17), dtype=np.float64)
    values[3, 2:15] = 10.0
    values[4, 2:15] = 30.0
    values[5, 2:15] = 50.0
    values[6, 2:15] = 0.0
    values[7, 2:15] = 90.0
    values[8, 2:15] = 110.0
    values[9, 2:15] = 130.0

    result = repair_sensor_defects(
        _frames(values, count=1),
    )

    assert result.valid
    assert np.all(result.frames[0].values[6, 2:15] == 70.0)


def test_sparse_gap_is_not_repaired_as_a_sensor_line() -> None:
    values = np.zeros((13, 17), dtype=np.float64)
    values[3:10, 2:15] = 100.0
    values[6, 2:7] = 0.0

    result = repair_sensor_defects(_frames(values, count=1))

    assert result.valid
    assert result.persistent_missing_rows == ()
    assert not np.any(result.frames[0].repair_mask)


def test_one_sided_contact_edge_is_not_repaired_as_a_sensor_line() -> None:
    values = np.zeros((13, 17), dtype=np.float64)
    values[3:6, 2:15] = 100.0

    result = repair_sensor_defects(_frames(values, count=1))

    assert result.valid
    assert result.detected_missing_rows_per_frame == ((),)
    assert not np.any(result.frames[0].repair_mask)


def test_edge_cluster_multi_line_and_wide_coverage_are_repaired() -> None:
    values = np.full((13, 17), 100.0)
    bad = frozenset({(0, 4), (4, 4), (4, 5)})
    for cell in bad:
        values[cell] = 255.0
    known = repair_sensor_defects(_frames(values), known_bad_cells=bad)

    lines = np.full((13, 17), 100.0)
    lines[4, :] = 0.0
    lines[8, :] = 0.0
    multi_line = repair_sensor_defects(_frames(lines, count=1))

    assert known.valid
    assert all(known.frames[0].values[cell] == 100.0 for cell in bad)
    assert multi_line.valid
    assert np.all(multi_line.frames[0].values[[4, 8], :] == 100.0)


def test_only_a_mask_outside_the_layout_is_rejected() -> None:
    result = repair_sensor_defects(
        _frames(np.full((9, 11), 10.0)), known_bad_cells=frozenset({(9, 0)})
    )

    assert result.reasons == ("BAD_CELL_OUTSIDE_DECLARED_LAYOUT",)


def test_saved_tandem_reference_replays_a_persistent_horizontal_line_before_display_scaling() -> None:
    fixture_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/device/dop4864_reference_protocol_v1/reference-poses.npz"
    )
    with np.load(fixture_path, allow_pickle=False) as fixture:
        source = fixture["tandem_left_front"]
        source_before = source.copy()
        result = repair_sensor_defects(tuple(frame for frame in source))

    assert result.valid
    assert result.persistent_missing_rows == (27,)
    assert not result.persistent_missing_columns
    assert result.any_repairs
    repaired = result.frames[0]
    repaired_columns = np.flatnonzero(repaired.repair_mask[27])
    assert len(repaired_columns) >= 8
    assert np.all(repaired.values[27, repaired_columns] > 0)
    assert np.array_equal(source, source_before)
