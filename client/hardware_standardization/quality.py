"""Hardware validity gate: baseline bad-point assessment, repair, and V1 force output."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import numpy as np

from client.device.protocol import RawFrame

from .defect_repair import (
    SensorDefectRepairPolicy,
    fill_from_nearest_donors,
    repair_sensor_defects,
)
from .dynamic_defect_mask import (
    DeviceHealthStatus,
    DynamicDefectMask,
    DynamicDefectPolicy,
)
from .do_p4864 import DoP4864StandardizationAdapter
from .models import BaselineReference, PhysicalArraySession, StandardizationStatus


class HardwareDataValidity(StrEnum):
    VALID = "VALID"
    INVALID = "INVALID"


@dataclass(frozen=True, slots=True)
class BadPointPolicy:
    """DO-P4864 binding of the generic pre-interpolation repair policy."""

    version: str = "quality-policy/do-p4864-mvp/4"
    maximum_baseline_mad_count: float = 1.0
    known_bad_source_indices: frozenset[int] = frozenset()
    median_window: int = 3
    line_minimum_supported_cells: int = 8
    line_missing_ratio: float = 0.85
    line_support_relative_threshold: float = 0.08
    line_minimum_persistent_frames: int = 3

    def __post_init__(self) -> None:
        if self.maximum_baseline_mad_count < 0:
            raise ValueError("maximum_baseline_mad_count must not be negative")
        if any(not 0 <= value < 48 * 64 for value in self.known_bad_source_indices):
            raise ValueError("known bad source indexes must fit the 48x64 matrix")

    def sensor_defect_repair_policy(self) -> SensorDefectRepairPolicy:
        return SensorDefectRepairPolicy(
            version=self.version,
            median_window=self.median_window,
            line_minimum_supported_cells=self.line_minimum_supported_cells,
            line_missing_ratio=self.line_missing_ratio,
            line_support_relative_threshold=self.line_support_relative_threshold,
            line_minimum_persistent_frames=self.line_minimum_persistent_frames,
        )


@dataclass(frozen=True, slots=True)
class HardwareQualityEvaluation:
    validity: HardwareDataValidity
    reasons: tuple[str, ...]
    repaired_source_indices: tuple[int, ...] = ()
    physical_session: PhysicalArraySession | None = None
    processing_metadata: dict[str, object] | None = None
    failure_diagnostic: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.validity is HardwareDataValidity.VALID and self.physical_session is None:
            raise ValueError("valid hardware quality requires a physical observation session")
        if self.validity is HardwareDataValidity.INVALID and self.physical_session is not None:
            raise ValueError("invalid hardware quality must not emit derived data")


class DoP4864HardwareQualityGate:
    """Repair captures and emit board-local estimated-force observations.

    The raw immutable frames remain untouched.  The separate processing matrix is
    repaired before zero correction and V1 force conversion by the layout-neutral
    policy (isolated-cell spatial median, or a single-frame robust directional
    interpolation of a detected line).
    """

    def __init__(
        self,
        *,
        baseline_reference: BaselineReference,
        policy: BadPointPolicy = BadPointPolicy(),
        adapter: DoP4864StandardizationAdapter | None = None,
        dynamic_defect_mask: DynamicDefectMask | None = None,
        dynamic_defect_policy: DynamicDefectPolicy = DynamicDefectPolicy(),
    ) -> None:
        self._adapter = adapter or DoP4864StandardizationAdapter.observed_compact_8bit()
        if baseline_reference.layout_digest != self._adapter.layout.digest:
            raise ValueError("baseline reference does not match the DO-P4864 layout")
        if len(baseline_reference.zero_offset_count) != 48 * 64:
            raise ValueError("baseline reference must contain 48x64 values")
        self._baseline_reference = baseline_reference
        self._policy = policy
        self._dynamic_defect_mask = dynamic_defect_mask
        self._dynamic_defect_policy = dynamic_defect_policy
        if dynamic_defect_mask is not None and dynamic_defect_mask.shape != (48, 64):
            raise ValueError("dynamic defect mask must use the DO-P4864 48x64 shape")

    def evaluate(
        self, *, session_id: str, frames: tuple[RawFrame, ...]
    ) -> HardwareQualityEvaluation:
        if not frames:
            return self._invalid("NO_CAPTURED_FRAMES")
        if (
            self._dynamic_defect_mask is not None
            and self._dynamic_defect_mask.health_status(self._dynamic_defect_policy)
            is DeviceHealthStatus.HEALTH_UNAVAILABLE
        ):
            return self._invalid("DEVICE_DYNAMIC_DEFECT_MASK_UNUSABLE")
        if any(frame.values.shape != (48, 64) or frame.values.dtype != np.uint8 for frame in frames):
            return self._invalid("UNSUPPORTED_RAW_FRAME_FORMAT")

        bad = set(self._policy.known_bad_source_indices)
        if self._dynamic_defect_mask is not None:
            bad.update(self._dynamic_defect_mask.repairable_source_indices)
        bad.update(
            index
            for index, mad in enumerate(self._baseline_reference.noise_mad_count)
            if mad > self._policy.maximum_baseline_mad_count
        )
        known_bad_cells = frozenset(self._row_column(source_index) for source_index in bad)
        repair = repair_sensor_defects(
            tuple(frame.values for frame in frames),
            known_bad_cells=known_bad_cells,
            policy=self._policy.sensor_defect_repair_policy(),
        )
        if not repair.valid:
            return self._invalid(*repair.reasons)
        processing = (
            tuple(frame.values for frame in repair.frames) if repair.any_repairs else None
        )
        processing = self._processing_matrices(frames, repair, known_bad_cells, processing)
        outcome = self._adapter.standardize(
            session_id,
            frames,
            baseline_reference=self._baseline_reference,
            processing_matrices=processing,
        )
        if outcome.status is StandardizationStatus.INVALID or outcome.session is None:
            return self._invalid("STANDARDIZATION_FAILED")
        for source, frame in zip(frames, outcome.session.frames, strict=True):
            if (
                frame.estimated_force_n is None
                or any(value is None for value in frame.estimated_force_n)
                or "ADC_OR_FORCE_MODEL_SATURATED" in frame.quality_flags
            ):
                diagnostic: dict[str, object] = {
                    "frame_source_index": source.source_index,
                    "frame_timestamp_s": frame.timestamp_s,
                    "frame_flags": sorted(frame.quality_flags),
                    "condition": "FORCE_VALUES_UNAVAILABLE",
                }
                model = self._adapter.specification.force_model
                voltages = frame.zero_corrected_voltage_v
                if model is not None and voltages is not None:
                    for index, voltage in enumerate(voltages):
                        if model.force_from_voltage(max(voltage, 0.0)) is not None:
                            continue
                        row, column = self._row_column(index)
                        diagnostic.update(
                            condition=(
                                "REFERENCE_VOLTAGE_REACHED"
                                if voltage >= model.adc_reference_voltage_v
                                else "FORCE_MODEL_RETURNED_NO_VALUE"
                            ),
                            sensor_row=row,
                            sensor_column=column,
                            raw_count=float(frame.raw_count[index]),
                            baseline_count=self._baseline_reference.zero_offset_count[index],
                            processing_count=float(
                                (frame.repaired_count or frame.raw_count)[index]
                            ),
                            corrected_voltage_v=voltage,
                            reference_voltage_v=model.adc_reference_voltage_v,
                        )
                        break
                return HardwareQualityEvaluation(
                    HardwareDataValidity.INVALID,
                    ("FORCE_CONVERSION_OR_SATURATION_FAILED",),
                    failure_diagnostic=diagnostic,
                )
        return HardwareQualityEvaluation(
            validity=HardwareDataValidity.VALID,
            reasons=(),
            repaired_source_indices=self._repaired_source_indices(repair),
            physical_session=outcome.session,
            processing_metadata={
                "baseline_window_id": self._baseline_reference.baseline_window_id,
                "baseline_rules_version": self._baseline_reference.rules_version,
                "baseline_threshold_version": self._baseline_reference.threshold_version,
                "bad_point_policy_version": self._policy.version,
                "saturation_repair": "do-p4864-saturation-spatial-median/2",
                "sensor_defect_repair": {
                    "policy_version": self._policy.version,
                    "median_window": self._policy.median_window,
                    "line_support_relative_threshold": (
                        self._policy.line_support_relative_threshold
                    ),
                    "detected_missing_rows_per_frame": [
                        list(rows) for rows in repair.detected_missing_rows_per_frame
                    ],
                    "detected_missing_columns_per_frame": [
                        list(columns)
                        for columns in repair.detected_missing_columns_per_frame
                    ],
                    "persistent_missing_rows": list(repair.persistent_missing_rows),
                    "persistent_missing_columns": list(repair.persistent_missing_columns),
                    "method_counts": dict(repair.method_counts),
                    "repaired_cell_counts_per_frame": [
                        int(np.count_nonzero(frame.repair_mask)) for frame in repair.frames
                    ],
                },
                "repaired_source_indices": list(self._repaired_source_indices(repair)),
            },
        )

    def _processing_matrices(self, frames, repair, known_bad_cells, processing):
        """Interpolate full-scale readings; the basic report never rejects them.

        Saturation is judged when the online report is generated (RAY-1041 R7).
        A full-scale cell with no healthy donor on the whole board keeps its
        reading, converted one code below full scale because the force model is
        unbounded at the reference voltage.
        """

        model = self._adapter.specification.force_model
        full_scale = 255 if model is None else model.max_code
        matrices: list[np.ndarray | None] = []
        changed = processing is not None
        for source, repaired in zip(frames, repair.frames, strict=True):
            matrix = repaired.values if np.any(repaired.repair_mask) else None
            saturated = (source.values >= full_scale) | (repaired.values > full_scale - 0.5)
            if np.any(saturated):
                donors = ~(saturated | repaired.repair_mask)
                for row, column in known_bad_cells:
                    donors[row, column] = False
                filled, _ = fill_from_nearest_donors(
                    np.array(repaired.values, dtype=np.float64),
                    targets=saturated,
                    donors=donors,
                )
                matrix = np.minimum(filled, full_scale - 1)
                changed = True
            matrices.append(matrix)
        return tuple(matrices) if changed else None

    def frozen_configuration_versions(self) -> dict[str, str]:
        """Expose the complete V1 quality/physical conversion selection for storage."""

        versions = {
            **self._adapter.frozen_configuration_versions,
            "bad_point_policy": self._policy.version,
            "baseline_window_id": self._baseline_reference.baseline_window_id,
            "baseline_rules": self._baseline_reference.rules_version,
            "baseline_threshold": self._baseline_reference.threshold_version,
        }
        if self._dynamic_defect_mask is not None:
            versions["dynamic_defect_mask_policy"] = (
                self._dynamic_defect_mask.policy_version
            )
            versions["dynamic_defect_mask_version"] = str(
                self._dynamic_defect_mask.mask_version
            )
        return versions

    @staticmethod
    def _row_column(source_index: int) -> tuple[int, int]:
        return source_index % 48, source_index // 48

    @staticmethod
    def _source_index(row: int, column: int) -> int:
        return int(row) + 48 * int(column)

    @classmethod
    def _repaired_source_indices(cls, repair) -> tuple[int, ...]:
        return tuple(
            sorted(
                {
                    cls._source_index(row, column)
                    for frame in repair.frames
                    for row, column in zip(*np.nonzero(frame.repair_mask), strict=True)
                }
            )
        )

    @staticmethod
    def _invalid(*reasons: str) -> HardwareQualityEvaluation:
        return HardwareQualityEvaluation(HardwareDataValidity.INVALID, tuple(reasons))
