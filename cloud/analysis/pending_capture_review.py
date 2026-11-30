"""Data-side processing of an ingested capture after an authorized verdict."""

from __future__ import annotations

import hashlib
import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from techflex_cloud_foundation.contracts.client_sync import canonical_sha256
from techflex_cloud_foundation.contracts.cloud import SessionManifest, ValidityStatus

from client.device.protocol import RawFrame
from client.device.stage_windows import CapturedStageWindow
from client.hardware_integration.live_hardware_demo import (
    build_operator_attested_protocol,
    is_basic_report_eligible,
    operator_attestations_from_completion_flags,
    static_balance_stage_plan,
)
from client.hardware_standardization.models import BaselineReference, PhysicalArraySession
from client.hardware_standardization.public_export import export_estimated_pressure
from client.local_analysis.models import LocalQualityStatus
from client.local_analysis.physical import analyze_physical_session
from client.local_analysis.service import build_basic_report_document
from client.security.key_envelope import TerminalKeyHandle
from client.sync.pending_capture_artifact import open_capture_segment
from cloud.analysis.saturated_capture import standardize_saturated_capture
from cloud.analysis.feature_parameters import FeatureParameters

_PENDING_MANIFEST_SCHEMA = "ffp-pending-session-manifest/1"


@dataclass(frozen=True, slots=True)
class BoundReviewVerdict:
    """Verdict read by the worker from the authorized review service."""

    tenant_id: UUID
    session_id: UUID
    manifest_sha256: str
    valid: bool


@dataclass(frozen=True, slots=True)
class ReviewedCaptureObservation:
    tenant_id: UUID
    session_id: UUID
    manifest_sha256: str
    observation: PhysicalArraySession
    stage_windows: tuple[CapturedStageWindow, ...]
    captured_at: datetime


def process_reviewed_capture(
    tenant_id: UUID,
    session_id: UUID,
    receipt_manifest_sha256: str,
    manifest: SessionManifest,
    received_segments: Mapping[int, bytes],
    *,
    verdict: BoundReviewVerdict | None,
    server_key: TerminalKeyHandle,
    known_bad_cells: frozenset[tuple[int, int]] = frozenset(),
) -> ReviewedCaptureObservation:
    """Verify stored bytes and authorize derivation before opening any raw frames."""
    if verdict is None or not verdict.valid:
        raise ValueError("the capture requires a valid verdict")
    if (
        verdict.tenant_id != tenant_id
        or verdict.session_id != session_id
        or verdict.manifest_sha256 != receipt_manifest_sha256
    ):
        raise ValueError("review verdict does not match the ingested session manifest")
    if (
        manifest.schema_version != _PENDING_MANIFEST_SCHEMA
        or manifest.local_quality_outcome is not ValidityStatus.UNKNOWN
        or canonical_sha256(manifest) != receipt_manifest_sha256
    ):
        raise ValueError("manifest does not match the pending capture receipt")
    if set(received_segments) != {segment.index for segment in manifest.segments}:
        raise ValueError("received segments do not match the pending manifest")

    frames: list[RawFrame] = []
    baseline: BaselineReference | None = None
    windows: tuple[CapturedStageWindow, ...] = ()
    for segment in manifest.segments:
        envelope = received_segments[segment.index]
        if len(envelope) != segment.size_bytes or hashlib.sha256(envelope).hexdigest() != segment.sha256:
            raise ValueError("stored segment bytes do not match the pending manifest")
        opened = open_capture_segment(
            tenant_id, session_id, segment.index, envelope, server_key=server_key,
        )
        if len(opened.frames) != segment.frame_count:
            raise ValueError("opened frames do not match the pending manifest")
        if segment.index == 0:
            baseline, windows = opened.baseline, opened.stage_windows
        frames.extend(opened.frames)
    if baseline is None or any(
        previous.source_index >= current.source_index
        or previous.host_monotonic_ns >= current.host_monotonic_ns
        for previous, current in zip(frames, frames[1:])
    ):
        raise ValueError("pending capture baseline or frame order is invalid")

    observation = standardize_saturated_capture(
        str(session_id), tuple(frames), baseline_reference=baseline,
        known_bad_cells=known_bad_cells,
    )
    return ReviewedCaptureObservation(
        tenant_id, session_id, receipt_manifest_sha256, observation, windows,
        datetime.fromtimestamp(frames[0].host_wall_time_ns / 1_000_000_000, UTC),
    )


class IntegrationReviewProcessor:
    """Build a BASIC document from the receipt, audited decision and derived force."""

    def __init__(self, server_key: TerminalKeyHandle) -> None:
        self._server_key = server_key

    async def __call__(
        self, terminal: Any, session_id: UUID, request: Any, artifacts: Any,
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._process, terminal, session_id, request, artifacts)

    def _process(
        self, terminal: Any, session_id: UUID, request: Any, artifacts: Any,
    ) -> dict[str, Any] | None:
        try:
            reviewed = process_reviewed_capture(
                terminal.tenant_id, session_id, artifacts.manifest_sha256, artifacts.manifest,
                artifacts.segments,
                verdict=BoundReviewVerdict(
                    terminal.tenant_id, session_id, request.manifest_sha256,
                    request.verdict == "VALID",
                ),
                server_key=self._server_key,
            )
            if len(reviewed.stage_windows) != 4:
                return None
            plan = static_balance_stage_plan(stage_seconds=20)
            context = build_operator_attested_protocol(
                session_id=str(session_id), stage_seconds=20,
                attestations=operator_attestations_from_completion_flags(plan, request.completed),
                captured_windows=reviewed.stage_windows,
            )
            if not is_basic_report_eligible(context):
                return None
            result = analyze_physical_session(
                export_estimated_pressure(reviewed.observation), context,
                FeatureParameters(version="physical-features/institution-live-ui/1"),
            )
            if result.quality_status is not LocalQualityStatus.VALID:
                return None
            return build_basic_report_document(
                result, report_id=f"basic-{session_id.hex}", version=1,
                session_id=str(session_id), analysis_result_id=f"integration-{session_id.hex}",
                subject_display_id="匿名", captured_at=reviewed.captured_at,
                generated_at=datetime.now(UTC),
            ).to_dict()
        except (ValueError, OverflowError):
            return None
