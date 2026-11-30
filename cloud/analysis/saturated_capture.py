"""Convert integration's original 8-bit captures using derived sensor repairs."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
from numpy.typing import NDArray

from client.device.protocol import RawFrame
from client.hardware_standardization.do_p4864 import DoP4864StandardizationAdapter
from client.hardware_standardization.models import (
    BaselineReference,
    PhysicalArraySession,
    StandardizationStatus,
)
from client.hardware_standardization.quality import BadPointPolicy

SATURATION_REPAIR_VERSION = "do-p4864-saturation-spatial-median/1"
_SATURATED_COUNT = 255


class SaturatedCaptureUnrepairable(ValueError):
    """The capture cannot supply a complete estimated-force result."""


def standardize_saturated_capture(
    session_id: str,
    frames: tuple[RawFrame, ...],
    *,
    baseline_reference: BaselineReference,
    known_bad_cells: frozenset[tuple[int, int]] = frozenset(),
) -> PhysicalArraySession:
    """Apply per-frame 3×3 medians, using original healthy samples as donors."""
    adapter = DoP4864StandardizationAdapter.observed_compact_8bit()
    shape = adapter.specification.matrix_shape
    if not frames or any(
        frame.values.shape != shape or frame.values.dtype != np.uint8 for frame in frames
    ):
        raise SaturatedCaptureUnrepairable("complete DO-P4864 uint8 frames are required")
    cell_count = shape[0] * shape[1]
    noise = np.asarray(baseline_reference.noise_mad_count)
    offset = np.asarray(baseline_reference.zero_offset_count)
    if (
        baseline_reference.layout_digest != adapter.layout.digest
        or noise.shape != (cell_count,)
        or offset.shape != (cell_count,)
        or not np.all(np.isfinite(noise) & (noise >= 0))
        or not np.all(np.isfinite(offset) & (offset >= 0) & (offset <= _SATURATED_COUNT))
    ):
        raise SaturatedCaptureUnrepairable("baseline does not match the DO-P4864 layout")
    threshold = BadPointPolicy().maximum_baseline_mad_count
    unstable = noise.reshape(shape, order="F") > threshold
    for row, column in known_bad_cells:
        if not (0 <= row < shape[0] and 0 <= column < shape[1]):
            raise SaturatedCaptureUnrepairable("known bad point outside the DO-P4864 layout")
        unstable[row, column] = True

    matrices = tuple(_repair_frame(frame, unstable) for frame in frames)
    outcome = adapter.standardize(
        session_id, frames, baseline_reference=baseline_reference, processing_matrices=matrices,
    )
    session = outcome.session
    if (
        outcome.status is StandardizationStatus.INVALID
        or session is None
        or any(frame.estimated_force_n is None for frame in session.frames)
    ):
        raise SaturatedCaptureUnrepairable("capture is missing complete calibrated force values")
    return replace(session, frames=tuple(
        replace(frame, quality_flags=frame.quality_flags | {SATURATION_REPAIR_VERSION})
        if matrix is not None else frame
        for frame, matrix in zip(session.frames, matrices, strict=True)
    ))


def _repair_frame(
    frame: RawFrame, unstable: NDArray[np.bool_],
) -> NDArray[np.float64] | None:
    original = frame.values
    saturated = original == _SATURATED_COUNT
    if not np.any(saturated):
        return None
    donors = ~(saturated | unstable)
    derived = original.astype(np.float64)
    for row, column in np.argwhere(saturated):
        rows = slice(max(row - 1, 0), row + 2)
        columns = slice(max(column - 1, 0), column + 2)
        neighbours = original[rows, columns][donors[rows, columns]]
        if not neighbours.size:
            raise SaturatedCaptureUnrepairable(
                f"no healthy neighbour at frame={frame.source_index}, row={row}, column={column}"
            )
        derived[row, column] = np.median(neighbours)
    return derived
