from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from techflex_cloud_foundation.contracts.client_sync import canonical_sha256
from techflex_cloud_foundation.contracts.cloud import ManifestSegment, SessionManifest

from client.security.key_envelope import (
    DualEnvelopeBlobCodec,
    KeyringTerminalKeyHandle,
    ServerKeyset,
)
from client.tests.test_key_envelope import _MemoryVault
from client.device.stage_windows import CapturedStageWindow
from tests.hardware_standardization.test_quality_gate import _baseline, _frame


def test_open_pending_artifact_recovers_exact_frames_and_baseline() -> None:
    from client.sync.pending_capture_artifact import open_capture_segment, seal_capture_segment

    vault = _MemoryVault()
    terminal = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="pending-terminal", credential_vault=vault,
    )
    receiver = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="pending-server", credential_vault=vault,
    )
    codec = DualEnvelopeBlobCodec(
        server_keyset=ServerKeyset(receiver.key_id, receiver.public_key_pem),
        terminal_key=terminal,
    )
    tenant_id, session_id = uuid4(), uuid4()
    values = np.full((48, 64), 255, dtype=np.uint8)
    values[40, 10] = 12
    raw = _frame(values, timestamp_ns=100, source_index=8)
    baseline = _baseline()
    windows = (CapturedStageWindow("eyes-open", 0.0, 1.0, 1),)
    artifact = seal_capture_segment(
        tenant_id, session_id, 0, (raw,), codec=codec, baseline=baseline, stage_windows=windows,
    )
    opened = open_capture_segment(tenant_id, session_id, 0, artifact, server_key=receiver)
    assert opened.baseline == baseline
    assert opened.stage_windows == windows
    assert opened.frames[0].source_index == 8
    assert opened.frames[0].host_monotonic_ns == 100
    assert opened.frames[0].host_wall_time_ns == raw.host_wall_time_ns
    assert opened.frames[0].quality_flags == raw.quality_flags
    assert opened.frames[0].values.tobytes() == values.tobytes()
    assert not opened.frames[0].values.flags.writeable
    assert values.tobytes() not in artifact
    with pytest.raises(ValueError, match="context mismatch"):
        open_capture_segment(tenant_id, session_id, 1, artifact, server_key=receiver)


def test_processing_requires_an_effective_verdict_for_the_ingested_manifest() -> None:
    from client.sync.pending_capture_artifact import seal_capture_segment
    from cloud.analysis.pending_capture_review import (
        BoundReviewVerdict,
        process_reviewed_capture,
    )

    vault = _MemoryVault()
    terminal = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="terminal", credential_vault=vault,
    )
    receiver = KeyringTerminalKeyHandle(
        service_name="FeetForcePlate.test", account_name="server", credential_vault=vault,
    )
    codec = DualEnvelopeBlobCodec(
        server_keyset=ServerKeyset(receiver.key_id, receiver.public_key_pem),
        terminal_key=terminal,
    )
    tenant_id, session_id = uuid4(), uuid4()
    values = np.full((48, 64), 24, dtype=np.uint8)
    values[40, 10] = 255
    raw = _frame(values, timestamp_ns=100, source_index=0)
    packet = seal_capture_segment(
        tenant_id, session_id, 0, (raw,), codec=codec, baseline=_baseline(),
    )
    segments = {0: packet}
    manifest = SessionManifest(
        segment_count=1, total_frames=1, total_bytes=len(packet),
        segments=(ManifestSegment(
            index=0, frame_count=1, size_bytes=len(packet),
            sha256=hashlib.sha256(packet).hexdigest(),
        ),),
        ended_at=datetime.now(UTC), local_quality_outcome="UNKNOWN",
        schema_version="ffp-pending-session-manifest/1",
    )
    manifest_sha = canonical_sha256(manifest)

    def run(verdict):
        return process_reviewed_capture(
            tenant_id, session_id, manifest_sha, manifest, segments,
            verdict=verdict, server_key=receiver,
        )

    with pytest.raises(ValueError, match="valid verdict"):
        run(None)
    with pytest.raises(ValueError, match="manifest"):
        run(BoundReviewVerdict(tenant_id, session_id, "b" * 64, True))
    with pytest.raises(ValueError, match="valid verdict"):
        run(BoundReviewVerdict(tenant_id, session_id, manifest_sha, False))

    result = run(BoundReviewVerdict(tenant_id, session_id, manifest_sha, True))
    point = 40 + 48 * 10
    assert result.observation.frames[0].raw_count[point] == 255
    assert result.observation.frames[0].repaired_count[point] == 24.0
    segments[0] = packet[:-1] + bytes([packet[-1] ^ 1])
    with pytest.raises(ValueError, match="stored segment bytes"):
        run(BoundReviewVerdict(tenant_id, session_id, manifest_sha, True))


def test_review_processor_publishes_only_the_valid_four_stage_report(monkeypatch) -> None:
    from dataclasses import replace

    from client.hardware_integration.live_hardware_demo import static_balance_stage_plan
    from client.tests.test_ray_85_physical_local import _physical_session
    from cloud.analysis import pending_capture_review as pipeline

    tenant_id, session_id = uuid4(), uuid4()
    sample = replace(_physical_session(), session_id=str(session_id))
    plan = static_balance_stage_plan(stage_seconds=20)
    windows = tuple(CapturedStageWindow(
        stage.stage_id.value, stage.start_s, stage.end_s, 400,
    ) for stage in plan)
    observation = SimpleNamespace(
        stage_windows=windows, observation=object(), captured_at=datetime.now(UTC),
    )

    def accepted(*args, verdict, **kwargs):
        if not verdict.valid:
            raise ValueError("invalid decision")
        return observation

    monkeypatch.setattr(pipeline, "process_reviewed_capture", accepted)
    monkeypatch.setattr(pipeline, "export_estimated_pressure", lambda _: sample)
    processor = pipeline.IntegrationReviewProcessor(object())
    request = SimpleNamespace(
        manifest_sha256="a" * 64, verdict="VALID", completed=(True,) * 4,
    )
    terminal = SimpleNamespace(tenant_id=tenant_id)
    artifacts = SimpleNamespace(manifest_sha256="a" * 64, manifest=object(), segments={})
    result = asyncio.run(processor(terminal, session_id, request, artifacts))
    assert result is not None
    assert result["session_id"] == str(session_id)
    assert result["status"] == "BASIC_READY"
    assert len(result["stages"]) == 4
    request.verdict = "INVALID"
    assert asyncio.run(processor(terminal, session_id, request, artifacts)) is None
