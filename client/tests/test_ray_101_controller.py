from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QInputDialog, QTableWidget

from client.app.controller import ApplicationController
from client.app.pages import PageId
from client.app.ui_models import DashboardSnapshot, ScreeningRecordRow, SupportSnapshot
from client.device.session_ui import (
    HardwareRecoveryAction,
    HardwareUiFailure,
    HardwareUiFailureCode,
)
from client.workflow.models import ClientError, WorkflowState
from client.workflow.state_machine import ScreeningStep


def test_screening_enters_position_guidance_without_board_label_prompt(
    qtbot, monkeypatch
) -> None:
    coordinator = _Coordinator()
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)

    def unexpected_prompt(*_args):
        raise AssertionError("screening must not prompt for a board label")

    monkeypatch.setattr(QInputDialog, "getText", unexpected_prompt)

    for _ in range(2):
        coordinator.run_preflight()
        controller.dispatch("ENTER_POSITION")
        assert coordinator.state.step is ScreeningStep.POSITION_GUIDANCE

    controller.on_device_disconnected("test disconnect")
    coordinator.run_preflight()
    controller.dispatch("ENTER_POSITION")
    assert coordinator.state.step is ScreeningStep.POSITION_GUIDANCE


class _Coordinator:
    def __init__(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.HOME)
        self.exports: list[Path] = []
        self.print_count = 0
        self.stage_capture_failures: list[str] = []
        self.hardware_failures: list[ClientError] = []

    @property
    def state(self) -> WorkflowState:
        return self._state

    def start_new_screening(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.SUBJECT_IDENTIFICATION)

    def confirm_subject(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.PROFILE_DETAILS)

    def complete_profile(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.CONSENT_CONFIRMATION)

    def confirm_consent(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.PREFLIGHT)

    def run_preflight(self) -> bool:
        self._state = WorkflowState(
            step=ScreeningStep.PREFLIGHT,
            preflight_ready=True,
        )
        return True

    def enter_position_guidance(self) -> bool:
        self._state = WorkflowState(step=ScreeningStep.POSITION_GUIDANCE)
        return True

    def cancel_position_guidance(self) -> bool:
        self._state = WorkflowState(step=ScreeningStep.PREFLIGHT)
        return True

    def start_acquisition(self) -> bool:
        self._state = WorkflowState(step=ScreeningStep.ACQUIRING)
        return True

    def stop_acquisition(self) -> bool:
        self._state = WorkflowState(step=ScreeningStep.INCOMPLETE)
        return True

    def retry_screening(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.PREFLIGHT)

    def export_current_report(self, destination: Path) -> None:
        self.exports.append(destination)

    def print_current_report(self) -> None:
        self.print_count += 1

    def complete_acquisition(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.BASIC_REPORT)

    def handle_device_disconnect(self, *, technical_detail: str) -> None:
        _ = technical_detail
        self._state = WorkflowState(step=ScreeningStep.INCOMPLETE)

    def handle_stage_capture_failure(self, *, technical_detail: str) -> None:
        self.stage_capture_failures.append(technical_detail)
        self._state = WorkflowState(step=ScreeningStep.POSITION_GUIDANCE)

    def handle_hardware_failure(self, *, error: ClientError) -> None:
        self.hardware_failures.append(error)
        self._state = WorkflowState(step=ScreeningStep.INCOMPLETE)

    def start_next_screening(self) -> None:
        self._state = WorkflowState(step=ScreeningStep.SUBJECT_IDENTIFICATION)


class _ReadModels:
    def dashboard_snapshot(self) -> DashboardSnapshot:
        return DashboardSnapshot(
            organization_name="验收机构",
            device_status="设备已就绪",
            sync_status="数据已同步",
            pending_summary="待同步数据：0 次",
            recent_records=(
                ScreeningRecordRow("**9999", "07-21 11:00", "静态筛查", "完整报告"),
            ),
        )

    def recent_records(self, *, query: str = "") -> tuple[ScreeningRecordRow, ...]:
        records = self.dashboard_snapshot().recent_records
        return tuple(row for row in records if query in row.subject_display_id)

    def support_snapshot(self) -> SupportSnapshot:
        return SupportSnapshot("已连接", "正常", "待同步数据：0 次", "1.0-test")


def test_primary_button_dispatches_to_coordinator_and_refreshes_page(qtbot) -> None:
    controller = ApplicationController(_Coordinator())
    qtbot.addWidget(controller.window)
    button = controller.window.page_widget(PageId.WORKBENCH).findChild(
        QPushButton,
        "START_NEW_SCREENING",
    )

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    assert controller.window.current_page_id == PageId.SUBJECT_IDENTIFICATION


def test_controller_routes_engineering_maintenance_to_packaged_login(
    qtbot, monkeypatch
) -> None:
    def login(_name: str, _password: str) -> None:
        return None

    controller = ApplicationController(_Coordinator(), engineering_login=login)
    qtbot.addWidget(controller.window)
    opened: list[object] = []
    monkeypatch.setattr(
        controller.window,
        "show_engineering_login",
        lambda callback: opened.append(callback),
    )

    controller.dispatch("OPEN_ENGINEERING_MAINTENANCE")

    assert opened == [login]


def test_controller_drives_the_operator_path_and_deferred_preflight(qtbot) -> None:
    controller = ApplicationController(_Coordinator())
    qtbot.addWidget(controller.window)

    controller.dispatch("START_NEW_SCREENING")
    controller.dispatch("CONFIRM_SUBJECT")
    controller.dispatch("SKIP_PROFILE")
    controller.dispatch("CONFIRM_CONSENT")

    assert controller.window.current_page_id == PageId.PREFLIGHT
    qtbot.waitUntil(
        lambda: controller._coordinator.state.preflight_ready
    )
    assert controller.window.current_page_id == PageId.PREFLIGHT
    controller.dispatch("ENTER_POSITION")
    assert controller.window.current_page_id == PageId.POSITION_GUIDANCE
    controller.dispatch("START_ACQUISITION")
    assert controller.window.current_page_id == PageId.ACQUIRING
    controller.dispatch("STOP_SCREENING")
    assert controller.window.current_page_id == PageId.RESULT
    controller.dispatch("RETRY_SCREENING")
    assert controller.window.current_page_id == PageId.PREFLIGHT
    qtbot.waitUntil(lambda: controller._coordinator.state.preflight_ready)
    assert controller.window.current_page_id == PageId.PREFLIGHT


def test_position_guidance_cancel_returns_to_preflight(qtbot) -> None:
    controller = ApplicationController(_Coordinator())
    qtbot.addWidget(controller.window)

    controller.dispatch("START_NEW_SCREENING")
    controller.dispatch("CONFIRM_SUBJECT")
    controller.dispatch("SKIP_PROFILE")
    controller.dispatch("CONFIRM_CONSENT")
    qtbot.waitUntil(lambda: controller._coordinator.state.preflight_ready)
    controller.dispatch("ENTER_POSITION")
    controller.dispatch("CANCEL_POSITION_GUIDANCE")

    assert controller.window.current_page_id == PageId.PREFLIGHT


def test_report_actions_use_the_selected_version_through_coordinator(qtbot) -> None:
    coordinator = _Coordinator()
    destination = Path("/tmp/masked-basic-v1.pdf")
    controller = ApplicationController(
        coordinator,
        export_destination=lambda: destination,
    )
    qtbot.addWidget(controller.window)
    coordinator._state = WorkflowState(step=ScreeningStep.BASIC_REPORT)
    controller.refresh()

    controller.dispatch("VIEW_BASIC_REPORT")
    controller.dispatch("EXPORT_PDF")
    controller.dispatch("PRINT_REPORT")

    assert controller.window.current_page_id == PageId.REPORT_PREVIEW
    assert coordinator.exports == [destination]
    assert coordinator.print_count == 1


def test_device_events_refresh_result_and_recovery_pages(qtbot) -> None:
    coordinator = _Coordinator()
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    coordinator._state = WorkflowState(step=ScreeningStep.ACQUIRING)
    controller.refresh()

    controller.on_acquisition_completed()
    assert controller.window.current_page_id == PageId.RESULT

    coordinator._state = WorkflowState(step=ScreeningStep.ACQUIRING)
    controller.refresh()
    controller.on_device_disconnected("technical stack")
    assert controller.window.current_page_id == PageId.RESULT


def test_live_capture_forwards_captured_windows_to_analysis_attestations(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.FINALIZING,
        session_id="physical-session-1",
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    captured_windows = ("window-1", "window-2", "window-3", "window-4")
    recorded = []
    controller.window.request_live_stage_attestations = (
        lambda *, on_confirm, on_decline: on_confirm((True, True, True, True))
    )

    def record_attestations(session_id, completed, *, captured_windows):
        recorded.append((session_id, completed, captured_windows))

    controller.on_live_hardware_capture_completed(
        SimpleNamespace(committed=True, stage_windows=captured_windows),
        record_attestations=record_attestations,
    )

    assert recorded == [
        (
            "physical-session-1",
            (True, True, True, True),
            captured_windows,
        )
    ]
    assert coordinator.state.step is ScreeningStep.BASIC_REPORT


def test_closing_the_live_confirmation_records_invalid_and_skips_report(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.FINALIZING, session_id="physical-session-1",
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    decisions = []

    controller.on_live_hardware_capture_completed(
        SimpleNamespace(committed=True, awaiting_local_decision=True, stage_windows=()),
        record_attestations=lambda *args, **kwargs: None,
        finalize_local_decision=lambda session_id, outcome: decisions.append(
            (session_id, outcome.value)
        ),
    )
    assert not decisions
    controller.window._live_stage_attestation_dialog.reject()
    assert decisions == [("physical-session-1", "INVALID")]
    assert coordinator.hardware_failures[-1].code == "E-OPR-001"
    assert coordinator.state.step is not ScreeningStep.BASIC_REPORT


def test_live_capture_preserves_the_hardware_quality_failure_category(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.FINALIZING,
        session_id="physical-session-1",
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    failure = HardwareUiFailure(
        code=HardwareUiFailureCode.FORCE_CONVERSION_FAILED,
        recovery_action=HardwareRecoveryAction.CHECK_SENSOR_AND_RETRY,
        retry_allowed=True,
        operator_message_key="hardware.failure.force_conversion_failed",
    )

    controller.on_live_hardware_capture_completed(
        SimpleNamespace(committed=False, stage_windows=(), ui_failure=failure),
        record_attestations=lambda *_args, **_kwargs: None,
    )

    assert len(coordinator.hardware_failures) == 1
    assert coordinator.hardware_failures[0].code == "E-DEV-109"
    assert coordinator.hardware_failures[0].operator_message == (
        "压力换算未完成，请检查压力垫后重新检测。"
    )


def test_pending_receipt_routes_stage_confirmation_away_from_local_report(qtbot) -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from techflex_cloud_foundation.contracts.cloud import ManifestCompletionResponse

    session_id = uuid4()
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.FINALIZING, session_id=str(session_id),
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    receipt = ManifestCompletionResponse(
        session_id=session_id,
        ingest_status="INGESTED",
        manifest_sha256="a" * 64,
        manifest_object_key="test-object",
        eligibility_reason="pending quality review",
        eligibility_policy_version="ffp-pending-completion-eligibility/1",
        completed_at=datetime.now(UTC),
    )
    attended = []
    review = []

    controller.on_live_hardware_capture_completed(
        SimpleNamespace(committed=False, pending_receipt=receipt, stage_windows=()),
        record_attestations=lambda *args, **kwargs: attended.append(args),
        submit_pending_review=lambda receipt, completed: review.append((receipt, completed)),
    )
    dialog = controller.window._live_stage_attestation_dialog
    from PySide6.QtWidgets import QCheckBox, QLabel, QPushButton

    assert dialog.findChild(QLabel, "pendingCaptureReviewStatus").text() == "待处理"
    for checkbox in dialog.findChildren(QCheckBox):
        checkbox.setChecked(True)
    dialog.findChild(QPushButton, "CONFIRM_LIVE_STAGE_ATTESTATIONS").click()

    assert review == [(receipt, (True, True, True, True))]
    assert attended == []
    assert coordinator.state.step is ScreeningStep.FINALIZING


def test_retryable_live_stage_worker_error_returns_to_stage_guidance(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.ACQUIRING,
        session_id="physical-session-1",
        stage_index=2,
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)

    controller.on_live_hardware_capture_failed("RetryableStageCaptureError: disconnected")

    assert coordinator.stage_capture_failures == [
        "RetryableStageCaptureError: disconnected"
    ]
    assert coordinator.state.step is ScreeningStep.POSITION_GUIDANCE
    assert controller.window.current_page_id is PageId.POSITION_GUIDANCE


def test_final_session_storage_error_remains_fail_closed(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.ACQUIRING,
        session_id="physical-session-1",
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)

    controller.on_live_hardware_capture_failed(
        "FinalSessionStorageError: final stager is poisoned"
    )

    assert coordinator.stage_capture_failures == []
    assert len(coordinator.hardware_failures) == 1
    assert coordinator.hardware_failures[0].code == "E-DAT-101"
    assert coordinator.state.step is ScreeningStep.INCOMPLETE


def test_worker_error_after_final_stage_completion_remains_fail_closed(qtbot) -> None:
    coordinator = _Coordinator()
    coordinator._state = WorkflowState(
        step=ScreeningStep.FINALIZING,
        session_id="physical-session-1",
    )
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)

    controller.on_live_hardware_capture_failed("RuntimeError: disconnected after commit")

    assert coordinator.stage_capture_failures == []
    assert len(coordinator.hardware_failures) == 1
    assert coordinator.hardware_failures[0].code == "E-DAT-101"
    assert coordinator.state.step is ScreeningStep.INCOMPLETE
    assert controller.window.current_page_id is PageId.RESULT


def test_start_next_action_returns_to_subject_identification(qtbot) -> None:
    coordinator = _Coordinator()
    controller = ApplicationController(coordinator)
    qtbot.addWidget(controller.window)
    coordinator._state = WorkflowState(step=ScreeningStep.BASIC_REPORT)
    controller.refresh()

    controller.dispatch("START_NEXT_SCREENING")

    assert controller.window.current_page_id == PageId.SUBJECT_IDENTIFICATION


def test_controller_refreshes_optional_ui_read_models(qtbot) -> None:
    controller = ApplicationController(_Coordinator(), read_models=_ReadModels())
    qtbot.addWidget(controller.window)

    assert controller.window.findChild(QPushButton, "START_NEW_SCREENING") is not None
    assert controller.window.findChild(QPushButton, "START_NEW_SCREENING").isEnabled()
    assert controller.window.findChild(QLabel, "organizationName").text() == "验收机构"
    assert controller.window.findChild(QTableWidget, "recentScreenings").rowCount() == 1


def test_device_support_actions_do_not_raise_when_adapter_is_not_configured(qtbot) -> None:
    controller = ApplicationController(_Coordinator())
    qtbot.addWidget(controller.window)

    controller.dispatch("RECHECK_SYSTEM")
    controller.dispatch("EXPORT_DIAGNOSTIC")

    assert "设备支持" in controller.window.error_text
