from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import numpy as np
import pytest

from client.app.institution_store import InstitutionLocalStore
from client.device.protocol import RawFrame
from client.device.stage_windows import CapturedStageWindow, StageRecordingGate
from client.hardware_standardization.do_p4864 import DoP4864StandardizationAdapter
from client.hardware_standardization.models import BaselineReference
from client.hardware_standardization.quality import (
    HardwareDataValidity,
    HardwareQualityEvaluation,
)
from client.hardware_standardization.dynamic_defect_mask import (
    DynamicDefectEntry,
    DynamicDefectMask,
    DynamicDefectStatus,
)
from client.hardware_integration import live_physical_workflow
from client.hardware_integration.live_physical_workflow import (
    FormalCaptureUpload,
    EngineeringLiveSessions,
    InstitutionLiveSessions,
    LivePhysicalCapture,
    LivePhysicalProcessor,
)
from client.local_analysis.models import LocalQualityStatus
from client.local_analysis.service import PhysicalLocalProcessingOutcome, ProcessingStatus
from client.spool.state_store import SensitiveBlobCodec, StateStore
from client.spool.session_commit import read_failed_capture
from client.workflow.consent import ConsentRequest
from client.workflow.models import ScreeningParticipantContext
from client.workflow.participant import AnalysisProfile, CreateSubjectRequest
from client.workflow.protocol import default_standard_protocol
from techflex_cloud_foundation.contracts.capture_grants import CaptureGrant


class _Key:
    def get_key(self) -> bytes:
        return b"l" * 32


def test_failed_lease_leaves_formal_grant_untouched() -> None:
    from client.cloud.lease_runtime import HardwareLeaseUnavailable

    store, lease = Mock(), Mock()
    lease.start_capture.side_effect = HardwareLeaseUnavailable()
    sessions = InstitutionLiveSessions(store, tenant_id="tenant", installation_id="installation",
                                       lease=lease)
    with pytest.raises(HardwareLeaseUnavailable):
        sessions.create_session(Mock(), Mock())
    store.create_session.assert_not_called()


@pytest.mark.parametrize("terminal_action", ["finalize", "mark_incomplete"])
def test_formal_session_ends_heartbeat_even_on_storage_error(terminal_action) -> None:
    store, lease = Mock(), Mock()
    getattr(store, terminal_action).side_effect = OSError("storage unavailable")
    sessions = InstitutionLiveSessions(store, tenant_id="tenant", installation_id="installation",
                                       lease=lease)
    with pytest.raises(OSError):
        getattr(sessions, terminal_action)("session")
    lease.end_capture.assert_called_once_with()


@pytest.mark.parametrize("processing_raises", [False, True])
def test_formal_live_capture_keeps_subject_and_session_identities_distinct(
    tmp_path, monkeypatch, processing_raises,
) -> None:
    key = _Key()
    institution = InstitutionLocalStore.open(
        tmp_path / "institution", key_provider=key, query_index_key=b"q" * 32
    )
    physical_store = StateStore(
        tmp_path / "physical.sqlite3", SensitiveBlobCodec(key)
    )
    installation_id = uuid4()
    hardware_asset_id = uuid4()
    try:
        subject = institution.create(
            CreateSubjectRequest(
                tenant_id="tenant-1",
                analysis_profile=AnalysisProfile.unknown(),
            )
        )
        consent = institution.create_consent(
            ConsentRequest(
                tenant_id="tenant-1",
                terminal_id="terminal-1",
                subject_uuid=subject.subject_uuid,
                policy_version="consent/1",
                purpose_codes=("SCREENING",),
                data_categories=("SCREENING",),
                evidence_type="OPERATOR_CONFIRMED",
            )
        )
        protocol = default_standard_protocol().snapshot()
        grant = CaptureGrant(session_id=uuid4(), token="formal-live-grant-token-1234567890")
        institution.add_capture_grants("tenant-1", str(installation_id), (grant,))
        sessions = InstitutionLiveSessions(
            institution, tenant_id="tenant-1", installation_id=str(installation_id)
        )
        session_id = sessions.create_session(
            ScreeningParticipantContext(
                subject.subject_uuid, consent.consent_record_id
            ),
            protocol,
        )
        assert UUID(session_id) == grant.session_id
        assert sessions.capture_credential(session_id).token == grant.token
        metadata = sessions.metadata(session_id)
        capture = LivePhysicalCapture(
            hardware=SimpleNamespace(capture_profile_version="do-p4864/1"),
            sessions=sessions,
            baseline=None,
            physical_store=physical_store,
            key_provider=key,
            spool_root=tmp_path / "spool",
            latest_frames=None,
            formal_upload=FormalCaptureUpload(
                client_installation_id=str(installation_id),
                hardware_asset_id=str(hardware_asset_id),
                site_id=None,
                app_version="9.8.7-authoritative",
                payload_schema="raw-segment/7",
                calibration_profile="calibration-authoritative/42",
            ),
            dynamic_defect_mask_loader=lambda: (
                mask_loads.append("loaded") or frozen_mask
            ),
            integration_raw_archive=True,
            wall_time_ns=lambda: 1_786_406_400_000_000_000,
        )
        adapter = DoP4864StandardizationAdapter.observed_compact_8bit()
        reference = BaselineReference(
            schema_version="baseline-reference/1",
            baseline_window_id="formal-live-test",
            layout_digest=adapter.layout.digest,
            zero_offset_count=(0.0,) * (48 * 64),
            noise_mad_count=(0.0,) * (48 * 64),
            rules_version="do-p4864-unloaded-baseline/1",
            threshold_version="do-p4864-quality/1",
            source_digest="a" * 64,
        )

        frozen_mask = DynamicDefectMask(
            device_id="FFP-001",
            mask_version=4,
            policy_version="dynamic-defect-mask/generic-grid/2",
            shape=(48, 64),
            entries=(
                DynamicDefectEntry(
                    source_index=100,
                    status=DynamicDefectStatus.REPAIRABLE,
                    confirmed_observations=2,
                    last_observed_session_id="prior-session",
                ),
            ),
        )
        mask_loads = []

        capture.prepare_session(session_id)
        capture.prepare_session(session_id)
        with ThreadPoolExecutor(max_workers=1) as executor:
            state = executor.submit(
                capture._state_for_connection,
                session_id,
                gate=StageRecordingGate(expected_stage_ids=protocol.stage_ids),
                parser=SimpleNamespace(
                    profile=SimpleNamespace(version="do-p4864/1")
                ),
                reference=reference,
            ).result()
            reconnected_state = executor.submit(
                capture._state_for_connection,
                session_id,
                gate=StageRecordingGate(expected_stage_ids=protocol.stage_ids),
                parser=SimpleNamespace(
                    profile=SimpleNamespace(version="do-p4864/1")
                ),
                reference=reference,
            ).result()

        assert state.stager.subject_uuid == metadata.subject_uuid
        assert mask_loads == ["loaded"]
        assert reconnected_state is state
        assert state.quality_gate._dynamic_defect_mask is frozen_mask
        assert state.attempt_versions["dynamic_defect_mask_version"] == "4"
        assert state.attempt_versions["dynamic_defect_mask_policy"] == (
            "dynamic-defect-mask/generic-grid/2"
        )
        assert state.stager.subject_uuid != session_id
        assert state.stager.upload_envelope.subject.subject_uuid == UUID(
            metadata.subject_uuid
        )
        assert state.stager.upload_envelope.client_installation_id == installation_id
        assert state.stager.upload_envelope.hardware_asset_id == hardware_asset_id
        assert state.stager.upload_envelope.versions.app == "9.8.7-authoritative"
        assert state.stager.upload_envelope.versions.protocol_profile == "do-p4864/1"
        assert state.stager.upload_envelope.versions.payload_schema == "raw-segment/7"
        assert (
            state.stager.upload_envelope.versions.calibration
            == "calibration-authoritative/42"
        )
        assert state.stager.upload_envelope.config_snapshot["stage_ids"] == list(
            protocol.stage_ids
        )
        for stage_id in protocol.stage_ids:
            institution.mark_stage_complete(session_id, stage_id)
        matrix = np.zeros((48, 64), dtype=np.uint8)
        matrix[3:6, 2:5] = 255
        state.stager.append(RawFrame(
            values=matrix,
            host_monotonic_ns=1_000_000_000,
            host_wall_time_ns=1_000_000_000,
            source_index=7,
            device_frame_seq=None,
            device_timestamp_ns=None,
            quality_flags=frozenset(),
        ))
        if processing_raises:
            monkeypatch.setattr(
                state.quality_gate, "evaluate", Mock(side_effect=RuntimeError("fixture error"))
            )
        else:
            # Saturation no longer invalidates (R7); inject a conversion failure
            # to keep covering retention of an invalid capture.
            monkeypatch.setattr(
                state.quality_gate, "evaluate", Mock(return_value=HardwareQualityEvaluation(
                    HardwareDataValidity.INVALID,
                    ("FORCE_CONVERSION_OR_SATURATION_FAILED",),
                    failure_diagnostic={"condition": "FIXTURE_CONVERSION_FAILURE"},
                ))
            )
        outcome = capture._finalize_session(session_id, state)
        if processing_raises:
            assert outcome.ui_failure.code.value == "HARDWARE_PROCESSING_FAILED"
            _, frames = read_failed_capture(
                tmp_path / "spool", session_id=session_id, key_provider=key
            )
            assert len(frames) == 1
            np.testing.assert_array_equal(frames[0].values, matrix)
            handoff = physical_store.lease_sync_handoff(now_ns=1_786_406_400_000_000_000)
            assert handoff.session_id == session_id
            assert handoff.local_quality_outcome.value == "INVALID"
            return
        assert outcome.ui_failure.code.value == "FORCE_CONVERSION_FAILED"
        sessions.mark_incomplete(session_id)

        institution.add_capture_grants(
            "tenant-1", str(installation_id),
            (CaptureGrant(session_id=uuid4(), token="formal-live-retry-token-1234567890"),),
        )
        retry_id = sessions.create_session(
            ScreeningParticipantContext(subject.subject_uuid, consent.consent_record_id),
            protocol,
        )
        assert retry_id != session_id
        institution.close()
        institution = InstitutionLocalStore.open(
            tmp_path / "institution", key_provider=key, query_index_key=b"q" * 32
        )
        rows = institution.recent_records(
            tenant_id="tenant-1", failed_capture_root=tmp_path / "spool"
        )
        assert len(rows) == 1
        assert rows[0].report_status_label == "未完成"
        assert "E-DEV-109" in rows[0].screening_label
        assert rows[0].report_id is None
        assert not institution.recent_records(
            tenant_id="another-tenant", failed_capture_root=tmp_path / "spool"
        )
        diagnostic, frames = read_failed_capture(
            tmp_path / "spool", session_id=session_id, key_provider=key
        )
        failure = diagnostic["failure"]
        assert isinstance(failure, dict)
        assert failure == {"condition": "FIXTURE_CONVERSION_FAILURE"}
        assert int(frames[0].values[4, 3]) == 255
        handoff = physical_store.lease_sync_handoff(now_ns=1_786_406_400_000_000_000)
        assert handoff.session_id == session_id
        assert handoff.local_quality_outcome.value == "INVALID"
    finally:
        physical_store.close()
        institution.close()


def test_capture_initialization_error_uses_a_safe_missing_record_category() -> None:
    error = live_physical_workflow._CaptureInitializationError(
        "formal-envelope", KeyError("private record")
    )

    assert error.marker == "formal-envelope/missing-local-record"


def test_live_physical_processor_refuses_to_issue_a_report_without_four_operator_attestations(tmp_path) -> None:
    key = _Key()
    institution = InstitutionLocalStore.open(
        tmp_path / "institution", key_provider=key, query_index_key=b"q" * 32
    )
    subject = institution.create(
        CreateSubjectRequest(
            tenant_id="tenant-1",
            analysis_profile=AnalysisProfile.unknown(),
        )
    )
    consent = institution.create_consent(
        ConsentRequest(
            tenant_id="tenant-1", terminal_id="terminal-1", subject_uuid=subject.subject_uuid,
            policy_version="consent/1", purpose_codes=("SCREENING",),
            data_categories=("SCREENING",), evidence_type="OPERATOR_CONFIRMED",
        )
    )
    sessions = EngineeringLiveSessions(institution)
    session_id = sessions.create_session(
        ScreeningParticipantContext(subject.subject_uuid, consent.consent_record_id),
        default_standard_protocol().snapshot(),
    )
    processor = LivePhysicalProcessor(
        sessions=sessions,
        physical_store=StateStore(tmp_path / "physical.sqlite3", SensitiveBlobCodec(key)),
        key_provider=key,
        spool_root=tmp_path / "spool",
        reports=institution,
    )

    outcome = processor.process(session_id)

    assert outcome.status is ProcessingStatus.RETRY_REQUIRED
    assert outcome.report is None


def test_live_physical_processor_requires_captured_windows_with_attestations(tmp_path) -> None:
    key = _Key()
    institution = InstitutionLocalStore.open(
        tmp_path / "institution", key_provider=key, query_index_key=b"q" * 32
    )
    subject = institution.create(
        CreateSubjectRequest(
            tenant_id="tenant-1", analysis_profile=AnalysisProfile.unknown()
        )
    )
    consent = institution.create_consent(
        ConsentRequest(
            tenant_id="tenant-1", terminal_id="terminal-1", subject_uuid=subject.subject_uuid,
            policy_version="consent/1", purpose_codes=("SCREENING",),
            data_categories=("SCREENING",), evidence_type="OPERATOR_CONFIRMED",
        )
    )
    sessions = EngineeringLiveSessions(institution)
    session_id = sessions.create_session(
        ScreeningParticipantContext(subject.subject_uuid, consent.consent_record_id),
        default_standard_protocol().snapshot(),
    )
    processor = LivePhysicalProcessor(
        sessions=sessions,
        physical_store=StateStore(tmp_path / "physical.sqlite3", SensitiveBlobCodec(key)),
        key_provider=key,
        spool_root=tmp_path / "spool",
        reports=institution,
    )

    processor.record_attestations(
        session_id,
        (True, True, True, True),
        captured_windows=(),
    )

    outcome = processor.process(session_id)

    assert outcome.status is ProcessingStatus.RETRY_REQUIRED
    assert outcome.report is None


def test_live_physical_processor_returns_retry_for_degraded_local_quality(
    tmp_path, monkeypatch
) -> None:
    key = _Key()
    institution = InstitutionLocalStore.open(
        tmp_path / "institution", key_provider=key, query_index_key=b"q" * 32
    )
    subject = institution.create(
        CreateSubjectRequest(
            tenant_id="tenant-1", analysis_profile=AnalysisProfile.unknown()
        )
    )
    consent = institution.create_consent(
        ConsentRequest(
            tenant_id="tenant-1",
            terminal_id="terminal-1",
            subject_uuid=subject.subject_uuid,
            policy_version="consent/1",
            purpose_codes=("SCREENING",),
            data_categories=("SCREENING",),
            evidence_type="OPERATOR_CONFIRMED",
        )
    )
    sessions = EngineeringLiveSessions(institution)
    session_id = sessions.create_session(
        ScreeningParticipantContext(subject.subject_uuid, consent.consent_record_id),
        default_standard_protocol().snapshot(),
    )
    physical_store = StateStore(
        tmp_path / "physical.sqlite3", SensitiveBlobCodec(key)
    )
    processor = LivePhysicalProcessor(
        sessions=sessions,
        physical_store=physical_store,
        key_provider=key,
        spool_root=tmp_path / "spool",
        reports=institution,
    )
    plan = default_standard_protocol().stages
    processor.record_attestations(
        session_id,
        (True, True, True, True),
        captured_windows=tuple(
            CapturedStageWindow(
                stage_id=stage.stage_id,
                start_s=index * 20.0,
                end_s=(index + 1) * 20.0,
                frame_count=400,
            )
            for index, stage in enumerate(plan)
        ),
    )
    degraded = SimpleNamespace(quality_status=LocalQualityStatus.DEGRADED)
    monkeypatch.setattr(
        live_physical_workflow,
        "process_committed_physical_session",
        lambda *_args, **_kwargs: PhysicalLocalProcessingOutcome(
            result=degraded,
            report=None,
            snapshot=SimpleNamespace(),
        ),
    )

    try:
        outcome = processor.process(session_id)
    finally:
        physical_store.close()
        institution.close()

    assert outcome.status is ProcessingStatus.RETRY_REQUIRED
    assert outcome.report is None
