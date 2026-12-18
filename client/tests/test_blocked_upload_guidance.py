from dataclasses import asdict, replace
import json
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from techflex_cloud_foundation import OperationState
from techflex_cloud_foundation.contracts.cloud import ValidityStatus

from client.spool.operation_queue import QUEUE_KIND
from client.sync.blocked_upload_disposition import (
    BlockedUploadRecord,
    ContractCompatibility,
    ExistingUploadChecks,
    RollbackIncident,
    VerifiedRollbackBlock,
)
from client.sync.blocked_upload_guidance import main
from client.workflow.coordinator import ScreeningCoordinator
from client.workflow.models import PreflightSummary, UploadStatus


@pytest.fixture(params=[ValidityStatus.INVALID, ValidityStatus.INCOMPLETE])
def record(request):
    return BlockedUploadRecord(uuid4(), QUEUE_KIND, str(uuid4()), OperationState.BLOCKED, 2, request.param)


@pytest.fixture
def coordinator(record):
    ports = Mock()
    ports.preflight.run_preflight.return_value = PreflightSummary(())
    ports.sessions.create_session.return_value = record.session_id
    coordinator = ScreeningCoordinator(
        preflight=ports.preflight, sessions=ports.sessions, acquisition=ports.acquisition,
        analysis=ports.analysis, reports=ports.reports, telemetry=ports.telemetry,
    )
    coordinator.start_new_screening()
    coordinator.bind_participant(subject_uuid="synthetic", consent_record_id="synthetic-consent")
    coordinator.confirm_subject()
    coordinator.complete_profile()
    coordinator.confirm_consent()
    assert coordinator.run_preflight()
    assert coordinator.enter_position_guidance()
    coordinator.observe_position(now_seconds=0, contact_ready=True, in_valid_area=True)
    coordinator.observe_position(now_seconds=10, contact_ready=True, in_valid_area=True)
    assert coordinator.start_acquisition()
    assert coordinator.stop_acquisition()
    ports.reset_mock()
    yield coordinator
    assert ports.mock_calls == []


@pytest.mark.parametrize(("compatibility", "cause", "checks", "message", "next_step"), [
    (ContractCompatibility.INCOMPATIBLE, "matching", "pass", "仍不兼容", "联调运维"),
    (ContractCompatibility.UNKNOWN, "matching", "pass", "无法确认", "联系技术支持"),
    (ContractCompatibility.RESTORED, "missing", "pass", "无法确认", "联系技术支持"),
    (ContractCompatibility.RESTORED, "other_attempt", "pass", "无法确认", "联系技术支持"),
    (ContractCompatibility.RESTORED, "matching", "missing", "受阻原因已核实", "身份或授权尚未核验通过"),
    (ContractCompatibility.RESTORED, "matching", "identity", "受阻原因已核实", "身份或授权尚未核验通过"),
    (ContractCompatibility.RESTORED, "matching", "authorization", "受阻原因已核实", "身份或授权尚未核验通过"),
    (ContractCompatibility.RESTORED, "matching", "other_snapshot", "受阻原因已核实", "身份或授权尚未核验通过"),
    (ContractCompatibility.RESTORED, "matching", "pass", "受阻原因已核实", "现场操作员确认是否需要补传"),
])
def test_existing_notice_and_offline_diagnostic_agree(
    record, coordinator, compatibility, cause, checks, message, next_step, tmp_path, monkeypatch, capsys,
):
    incident = RollbackIncident(uuid4(), compatibility)
    evidence = None if cause == "missing" else VerifiedRollbackBlock(
        incident.incident_id, record.operation_id, record.session_id,
        record.attempt_count + (cause == "other_attempt"),
    )
    current_checks = None if checks == "missing" else ExistingUploadChecks(
        replace(record, attempt_count=1) if checks == "other_snapshot" else record,
        identity_matches=checks != "identity", authorized=checks != "authorization",
    )
    snapshot = tmp_path / "snapshot.json"
    original = json.dumps({
        "record": asdict(record), "incident": asdict(incident),
        "evidence": asdict(evidence) if evidence else None,
        "checks": asdict(current_checks) if current_checks else None,
    }, default=str)
    snapshot.write_text(original, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["blocked_upload_guidance", str(snapshot)])
    before = coordinator.state
    for _ in range(2):
        coordinator.record_blocked_upload(record, incident=incident, evidence=evidence, checks=current_checks)
        state = coordinator.state
        assert state == coordinator.state
        assert state.upload_status is UploadStatus.BLOCKED
        assert state.notice is not None and state.notice.startswith("上传受阻：")
        assert message in state.notice and next_step in state.notice
        assert ("确认是否需要补传" in state.notice) is (checks == "pass" and next_step.startswith("现场"))
        assert replace(state, upload_status=before.upload_status, notice=before.notice) == before
        main()
        assert capsys.readouterr().out.strip() == state.notice
        assert snapshot.read_text(encoding="utf-8") == original
        assert list(tmp_path.iterdir()) == [snapshot]


def test_unrelated_snapshots_leave_status_unchanged_and_notice_does_not_leak(record, coordinator):
    incident = RollbackIncident(uuid4(), ContractCompatibility.INCOMPATIBLE)
    before = coordinator.state
    for unrelated in (
        replace(record, state=OperationState.CONFIRMED),
        replace(record, validity=ValidityStatus.VALID),
        replace(record, kind="unrelated-queue"),
        replace(record, session_id="another-session"),
    ):
        coordinator.record_blocked_upload(unrelated, incident=incident)
        assert coordinator.state == before

    coordinator.record_blocked_upload(record, incident=incident)
    assert coordinator.state.upload_status is UploadStatus.BLOCKED
    coordinator.retry_screening()
    assert coordinator.state.upload_status is UploadStatus.LOCAL_ONLY
    assert coordinator.state.notice is None


def test_diagnostic_does_not_coerce_unverified_check_to_true(record, tmp_path, monkeypatch, capsys):
    incident = RollbackIncident(uuid4(), ContractCompatibility.RESTORED)
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps({
        "record": asdict(record), "incident": asdict(incident),
        "checks": {"record": asdict(record), "identity_matches": "true", "authorized": True},
    }, default=str), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["blocked_upload_guidance", str(path)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert capsys.readouterr().out == ""
