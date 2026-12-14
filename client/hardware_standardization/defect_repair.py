"""Device-layout-neutral, pre-interpolation sensor-defect repair.

Raw hardware samples are never modified.  This module produces a separate
matrix and repair mask suitable for the standardized hardware-derived stream
consumed by both algorithms and display.  It intentionally does not know
about COP, reports, Qt, serial transport, or a particular sensor size.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

import numpy as np
from numpy.typing import NDArray


# The device reports 8-bit counts; a full-scale reading is not a healthy donor.
_FULL_SCALE_COUNT = 255


class SensorRepairMethod(StrEnum):
    ISOLATED_SPATIAL_MEDIAN = "ISOLATED_SPATIAL_MEDIAN"
    HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION = (
        "HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION"
    )
    VERTICAL_LINE_DIRECTIONAL_INTERPOLATION = (
        "VERTICAL_LINE_DIRECTIONAL_INTERPOLATION"
    )
    EXCLUDED_KNOWN_BAD_CELL = "EXCLUDED_KNOWN_BAD_CELL"


@dataclass(frozen=True, slots=True)
class SensorDefectRepairPolicy:
    """Versioned rules for repairing board-local defects without rejecting frames."""

    version: str = "sensor-defect-repair/generic-grid/4"
    median_window: int = 3
    line_minimum_supported_cells: int = 8
    line_missing_ratio: float = 0.85
    line_support_relative_threshold: float = 0.08
    # Audit only: repairs do not wait for this many matching frames.
    line_minimum_persistent_frames: int = 3

    def __post_init__(self) -> None:
        if not self.version:
            raise ValueError("repair policy version is required")
        if self.median_window not in (3, 5):
            raise ValueError("median_window must be 3 or 5")
        if self.line_minimum_supported_cells < 1:
            raise ValueError("line_minimum_supported_cells must be positive")
        if not 0 < self.line_missing_ratio <= 1:
            raise ValueError("line_missing_ratio must be within (0, 1]")
        if not 0 < self.line_support_relative_threshold <= 1:
            raise ValueError("line_support_relative_threshold must be within (0, 1]")
        if self.line_minimum_persistent_frames < 1:
            raise ValueError("line_minimum_persistent_frames must be positive")


@dataclass(frozen=True, slots=True)
class RepairedSensorFrame:
    """Derived one-frame data; all arrays are immutable display/algorithm input."""

    values: NDArray[np.float64]
    repair_mask: NDArray[np.bool_]
    methods: NDArray[np.object_]


@dataclass(frozen=True, slots=True)
class SensorDefectRepairResult:
    """A complete session-level repair decision with audit-friendly summaries."""

    frames: tuple[RepairedSensorFrame, ...]
    detected_missing_rows_per_frame: tuple[tuple[int, ...], ...]
    detected_missing_columns_per_frame: tuple[tuple[int, ...], ...]
    persistent_missing_rows: tuple[int, ...]
    persistent_missing_columns: tuple[int, ...]
    method_counts: tuple[tuple[str, int], ...]
    reasons: tuple[str, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.reasons

    @property
    def any_repairs(self) -> bool:
        return any(np.any(frame.repair_mask) for frame in self.frames)


def repair_sensor_defects(
    matrices: tuple[NDArray[np.number], ...],
    *,
    known_bad_cells: frozenset[tuple[int, int]] = frozenset(),
    known_excluded_cells: frozenset[tuple[int, int]] = frozenset(),
    policy: SensorDefectRepairPolicy = SensorDefectRepairPolicy(),
) -> SensorDefectRepairResult:
    """Repair defects before baseline/analysis/display without judging validity.

    ``known_bad_cells`` is supplied by baseline/diagnostic evidence.  Each one
    takes the median of the nearest healthy cells, searching outwards when the
    immediate neighbours are bad too. Detected bad rows and columns in the
    same frame cannot donate; a cell with no healthy donor anywhere keeps its
    reading.  ``known_excluded_cells`` is an explicit, versioned
    device/fixture calibration mask: it is set to zero in a separate processing
    matrix rather than interpolated or silently treated as anatomical contact.
    Each incoming frame independently detects a line when a large fraction of an
    interior row (or column) is low while immediate opposite sides are
    supported, and restores those cells by pairwise directional interpolation.
    At a known bad cell on a detected line, a below-threshold reading after
    the spatial pass may be interpolated using pairs outside all detected lines.
    The number, adjacency or extent of defects never invalidates a frame
    (RAY-1041 R7); only a mask that does not fit the layout does.
    """
    source = _validate_matrices(matrices)
    shape = source[0].shape
    if any(
        not 0 <= row < shape[0] or not 0 <= column < shape[1]
        for row, column in known_bad_cells
    ):
        return _invalid(source, "BAD_CELL_OUTSIDE_DECLARED_LAYOUT")
    exclusion_error = _exclusion_layout_error(known_excluded_cells, shape)
    if exclusion_error is not None:
        return _invalid(source, exclusion_error)
    if known_bad_cells & known_excluded_cells:
        return _invalid(source, "BAD_CELL_REPAIR_AND_EXCLUSION_OVERLAP")

    # Preserve the line detector's input: apply the existing static repairs
    # provisionally before deciding which rows and columns are defective.
    static_frames = tuple(
        _exclude_and_repair_known_cells(
            matrix,
            known_excluded_cells=known_excluded_cells,
            known_bad_cells=known_bad_cells,
            policy=policy,
        )
        for matrix in source
    )
    rows_per_frame = tuple(
        _line_candidates(frame.values, axis=0, policy=policy)
        for frame in static_frames
    )
    columns_per_frame = tuple(
        _line_candidates(frame.values, axis=1, policy=policy)
        for frame in static_frames
    )
    repaired_frames = tuple(
        _finish_frame_repair(
            matrix,
            frame,
            rows=rows,
            columns=columns,
            known_excluded_cells=known_excluded_cells,
            known_bad_cells=known_bad_cells,
            policy=policy,
        )
        for matrix, frame, rows, columns in zip(
            source, static_frames, rows_per_frame, columns_per_frame, strict=True
        )
    )
    counts = Counter(
        str(method)
        for frame in repaired_frames
        for method in frame.methods[frame.repair_mask]
    )
    return SensorDefectRepairResult(
        frames=repaired_frames,
        detected_missing_rows_per_frame=rows_per_frame,
        detected_missing_columns_per_frame=columns_per_frame,
        persistent_missing_rows=_persistent_line_indices(rows_per_frame, policy),
        persistent_missing_columns=_persistent_line_indices(columns_per_frame, policy),
        method_counts=tuple(sorted(counts.items())),
    )


def _validate_matrices(
    matrices: tuple[NDArray[np.number], ...]
) -> tuple[NDArray[np.float64], ...]:
    if not matrices:
        raise ValueError("at least one matrix is required")
    copied = tuple(np.array(matrix, dtype=np.float64, copy=True) for matrix in matrices)
    shape = copied[0].shape
    if len(shape) != 2 or min(shape) < 3:
        raise ValueError("sensor matrices must be two-dimensional and at least 3x3")
    if any(matrix.shape != shape for matrix in copied):
        raise ValueError("sensor matrices must share a shape")
    if any(not np.all(np.isfinite(matrix)) or np.any(matrix < 0) for matrix in copied):
        raise ValueError("sensor matrices must be finite and non-negative")
    return copied


def fill_from_nearest_donors(
    values: NDArray[np.float64],
    *,
    targets: NDArray[np.bool_],
    donors: NDArray[np.bool_],
    radius: int = 1,
) -> tuple[NDArray[np.float64], NDArray[np.bool_]]:
    """Replace each target with the median of the closest square of donors.

    The square starts at ``radius`` and grows until it holds a donor.  Donors
    are read from the input, never from already filled targets.  Targets that
    cannot be filled keep their value and are absent from the returned mask.
    """
    result = values.copy()
    filled = np.zeros(values.shape, dtype=bool)
    if not np.any(donors):
        return result, filled
    for row, column in np.argwhere(targets):
        for distance in range(radius, max(values.shape)):
            window = (
                slice(max(row - distance, 0), row + distance + 1),
                slice(max(column - distance, 0), column + distance + 1),
            )
            neighbours = values[window][donors[window]]
            if neighbours.size:
                result[row, column] = float(np.median(neighbours))
                filled[row, column] = True
                break
    return result, filled


def _exclusion_layout_error(
    excluded: frozenset[tuple[int, int]], shape: tuple[int, int]
) -> str | None:
    for row, column in excluded:
        if not 0 <= row < shape[0] or not 0 <= column < shape[1]:
            return "EXCLUDED_BAD_CELL_OUTSIDE_DECLARED_LAYOUT"
    return None


def _empty_frame(values: NDArray[np.float64]) -> RepairedSensorFrame:
    methods = np.full(values.shape, None, dtype=object)
    copied_values = values.copy()
    mask = np.zeros(values.shape, dtype=bool)
    copied_values.setflags(write=False)
    mask.setflags(write=False)
    methods.setflags(write=False)
    return RepairedSensorFrame(
        values=copied_values,
        repair_mask=mask,
        methods=methods,
    )


def _exclude_and_repair_known_cells(
    values: NDArray[np.float64],
    *,
    known_excluded_cells: frozenset[tuple[int, int]],
    known_bad_cells: frozenset[tuple[int, int]],
    policy: SensorDefectRepairPolicy,
) -> RepairedSensorFrame:
    result = _empty_frame(values)
    repaired_values = result.values.copy()
    repair_mask = result.repair_mask.copy()
    methods = result.methods.copy()
    for row, column in known_excluded_cells:
        repaired_values[row, column] = 0.0
        repair_mask[row, column] = True
        methods[row, column] = SensorRepairMethod.EXCLUDED_KNOWN_BAD_CELL
    if known_bad_cells:
        targets, donors = _known_cell_masks(values, known_bad_cells, known_excluded_cells)
        filled_values, filled = fill_from_nearest_donors(
            repaired_values,
            targets=targets,
            donors=donors,
            radius=policy.median_window // 2,
        )
        repaired_values = filled_values
        repair_mask |= filled
        methods[filled] = SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN
    repaired_values.setflags(write=False)
    repair_mask.setflags(write=False)
    methods.setflags(write=False)
    return RepairedSensorFrame(repaired_values, repair_mask, methods)


def _known_cell_masks(
    source: NDArray[np.float64],
    known_bad_cells: frozenset[tuple[int, int]],
    known_excluded_cells: frozenset[tuple[int, int]],
) -> tuple[NDArray[np.bool_], NDArray[np.bool_]]:
    targets = np.zeros(source.shape, dtype=bool)
    for cell in known_bad_cells:
        targets[cell] = True
    donors = ~(targets | (source >= _FULL_SCALE_COUNT))
    for cell in known_excluded_cells:
        donors[cell] = False
    return targets, donors


def _finish_frame_repair(
    source: NDArray[np.float64],
    static_frame: RepairedSensorFrame,
    *,
    rows: tuple[int, ...],
    columns: tuple[int, ...],
    known_excluded_cells: frozenset[tuple[int, int]],
    known_bad_cells: frozenset[tuple[int, int]],
    policy: SensorDefectRepairPolicy,
) -> RepairedSensorFrame:
    # Preserve the legacy line pass for other cells.
    confirmed: tuple[set[int], set[int]] = (set(), set())
    line_frame = _repair_detected_lines(
        static_frame, rows=rows, columns=columns, policy=policy, confirmed=confirmed
    )
    if not known_bad_cells or not (rows or columns):
        return line_frame

    on_detected_line = np.zeros(source.shape, dtype=bool)
    on_detected_line[list(rows), :] = True
    on_detected_line[:, list(columns)] = True
    targets, donors = _known_cell_masks(source, known_bad_cells, known_excluded_cells)
    donors &= ~on_detected_line
    radius = policy.median_window // 2
    corrected, filled = fill_from_nearest_donors(
        source, targets=targets, donors=donors, radius=radius
    )
    # Keep the threshold-only directional rule (including full-scale values).
    # A known bad cell can donate only if the clean spatial pass filled it.
    # Do not use provisional medians, unfilled readings, or final line fills.
    support_values = np.where(targets, corrected, static_frame.values)
    support_values[targets & ~filled] = -np.inf
    directional_donors = np.where(on_detected_line, -np.inf, support_values)
    threshold = _nonzero_p99(static_frame.values) * policy.line_support_relative_threshold
    values = line_frame.values.copy()
    mask = line_frame.repair_mask.copy()
    methods = line_frame.methods.copy()
    for row, column in known_bad_cells:
        cell = (row, column)
        window = None
        # At a row/column intersection all directional pairs are blocked.
        if row in confirmed[0] and column not in columns:
            window = directional_donors[row - radius : row + radius + 1, column]
            adjacent = ((row - 1, column), (row + 1, column))
            method = SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION
        elif column in confirmed[1] and row not in rows:
            window = directional_donors[row, column - radius : column + radius + 1]
            adjacent = ((row, column - 1), (row, column + 1))
            method = SensorRepairMethod.VERTICAL_LINE_DIRECTIONAL_INTERPOLATION
        # Check immediate support before masking line donors, as in the line pass.
        if window is not None and corrected[cell] < threshold and all(
            support_values[point] >= threshold for point in adjacent
        ):
            interpolated = _robust_directional_interpolation(
                window, centre=radius, threshold=threshold
            )
            if interpolated is not None:
                values[cell] = interpolated
                mask[cell] = True
                methods[cell] = method
                continue
        values[cell] = corrected[cell]
        mask[cell] = filled[cell]
        methods[cell] = SensorRepairMethod.ISOLATED_SPATIAL_MEDIAN if filled[cell] else None
    values.setflags(write=False)
    mask.setflags(write=False)
    methods.setflags(write=False)
    return RepairedSensorFrame(values, mask, methods)


def _persistent_line_indices(
    candidates_per_frame: tuple[tuple[int, ...], ...],
    policy: SensorDefectRepairPolicy,
) -> tuple[int, ...]:
    candidates = Counter()
    for frame_candidates in candidates_per_frame:
        for index in frame_candidates:
            candidates[index] += 1
    return tuple(
        sorted(
            index
            for index, count in candidates.items()
            if count >= policy.line_minimum_persistent_frames
        )
    )


def _line_candidates(
    values: NDArray[np.float64], *, axis: int, policy: SensorDefectRepairPolicy
) -> tuple[int, ...]:
    threshold = _nonzero_p99(values) * policy.line_support_relative_threshold
    if threshold <= 0:
        return ()
    limit = values.shape[axis]
    candidates: list[int] = []
    for index in range(1, limit - 1):
        if axis == 0:
            supported = (values[index - 1] >= threshold) & (values[index + 1] >= threshold)
            missing = supported & (values[index] < threshold)
        else:
            supported = (
                (values[:, index - 1] >= threshold)
                & (values[:, index + 1] >= threshold)
            )
            missing = supported & (values[:, index] < threshold)
        supported_count = int(np.count_nonzero(supported))
        if (
            supported_count >= policy.line_minimum_supported_cells
            and np.count_nonzero(missing) / supported_count >= policy.line_missing_ratio
        ):
            candidates.append(index)
    return tuple(candidates)


def _repair_detected_lines(
    frame: RepairedSensorFrame,
    *,
    rows: tuple[int, ...],
    columns: tuple[int, ...],
    policy: SensorDefectRepairPolicy,
    confirmed: tuple[set[int], set[int]],
) -> RepairedSensorFrame:
    values = frame.values.copy()
    mask = frame.repair_mask.copy()
    methods = frame.methods.copy()
    threshold = _nonzero_p99(values) * policy.line_support_relative_threshold
    if threshold <= 0:
        return RepairedSensorFrame(values, mask, methods)
    radius = policy.median_window // 2
    for row in rows:
        if row < radius or row >= values.shape[0] - radius:
            continue
        supported = (values[row - 1] >= threshold) & (values[row + 1] >= threshold)
        missing = supported & (values[row] < threshold)
        if not _is_current_line_defect(supported, missing, policy):
            continue
        confirmed[0].add(row)
        for column in np.flatnonzero(missing):
            interpolated = _robust_directional_interpolation(
                values[row - radius : row + radius + 1, column],
                centre=radius,
                threshold=threshold,
            )
            if interpolated is None:
                continue
            values[row, column] = interpolated
            mask[row, column] = True
            methods[row, column] = (
                SensorRepairMethod.HORIZONTAL_LINE_DIRECTIONAL_INTERPOLATION
            )
    for column in columns:
        if column < radius or column >= values.shape[1] - radius:
            continue
        supported = (values[:, column - 1] >= threshold) & (values[:, column + 1] >= threshold)
        missing = supported & (values[:, column] < threshold)
        if not _is_current_line_defect(supported, missing, policy):
            continue
        confirmed[1].add(column)
        for row in np.flatnonzero(missing):
            interpolated = _robust_directional_interpolation(
                values[row, column - radius : column + radius + 1],
                centre=radius,
                threshold=threshold,
            )
            if interpolated is None:
                continue
            values[row, column] = interpolated
            mask[row, column] = True
            methods[row, column] = (
                SensorRepairMethod.VERTICAL_LINE_DIRECTIONAL_INTERPOLATION
            )
    values.setflags(write=False)
    mask.setflags(write=False)
    methods.setflags(write=False)
    return RepairedSensorFrame(values, mask, methods)


def _is_current_line_defect(
    supported: NDArray[np.bool_], missing: NDArray[np.bool_], policy: SensorDefectRepairPolicy
) -> bool:
    supported_count = int(np.count_nonzero(supported))
    return (
        supported_count >= policy.line_minimum_supported_cells
        and np.count_nonzero(missing) / supported_count >= policy.line_missing_ratio
    )


def _robust_directional_interpolation(
    window: NDArray[np.float64], *, centre: int, threshold: float
) -> float | None:
    """Interpolate across a one-cell defect, robustly when a 5-wide window is used.

    Each opposite-side pair provides a linear estimate at the missing cell.
    The median of these estimates keeps a single noisy neighbour from skewing
    the result.  We deliberately never interpolate from a one-sided window:
    that would extend a true contact edge into an unmeasured area.
    """
    estimates = [
        (float(window[centre - distance]) + float(window[centre + distance])) / 2.0
        for distance in range(1, min(centre, len(window) - centre - 1) + 1)
        if window[centre - distance] >= threshold
        and window[centre + distance] >= threshold
    ]
    return None if not estimates else float(np.median(estimates))


def _nonzero_p99(values: NDArray[np.float64]) -> float:
    nonzero = values[values > 0]
    return 0.0 if not len(nonzero) else float(np.percentile(nonzero, 99))


def _invalid(
    source: tuple[NDArray[np.float64], ...], reason: str
) -> SensorDefectRepairResult:
    frames = tuple(_empty_frame(matrix) for matrix in source)
    return SensorDefectRepairResult(
        frames=frames,
        detected_missing_rows_per_frame=(),
        detected_missing_columns_per_frame=(),
        persistent_missing_rows=(),
        persistent_missing_columns=(),
        method_counts=(),
        reasons=(reason,),
    )
