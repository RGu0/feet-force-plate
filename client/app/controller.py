from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import time
from typing import Protocol

from PySide6.QtCore import QTimer
from techflex_cloud_foundation.contracts.cloud import (
    IngestStatus, ManifestCompletionResponse, ValidityStatus,
)

from client.hardware_standardization.ports import HardwareUiFailure
from client.workflow.consent import (
    ConsentPolicy,
    ConsentReceipt,
    ConsentResolutionStatus,
    ConsentWorkflow,
    RequiredConsentDeclined,
)
from client.workflow.models import ClientAction, ClientError, WorkflowState
from client.workflow.state_machine import ScreeningStep
from client.local_analysis.display import DisplayRefreshController
from client.workflow.participant import (
    AnalysisProfile,
    ExternalIdType,
    FieldState,
    OptionalField,
    ParticipantWorkflow,
    SubjectResolutionStatus,
)

from .pages import PageId
from .heatmap import PhysicalGridOverlay
from .engineering_maintenance import EngineeringMaintenanceService
from .session_deletion import CompletedSessionDeletionService
from .hardware_failure import resolve_hardware_ui_failure
from .live_display import LiveDisplayProjection
from .qt_shell import ScreeningWindow
from .ui_models import UiReadModelPort


class _CoordinatorPort(Protocol):
    @property
    def state(self) -> WorkflowState: ...

    def start_new_screening(self) -> None: ...

    def return_to_workbench(self) -> None: ...

    def confirm_subject(self) -> None: ...

    def bind_participant(self, *, subject_uuid: str, consent_record_id: str) -> None: ...

    def complete_profile(self) -> None: ...

    def confirm_consent(self) -> None: ...

    def run_preflight(self) -> bool: ...

    def enter_position_guidance(self) -> bool: ...

    def start_acquisition(self) -> bool: ...

    def stop_acquisition(self) -> bool: ...

    def retry_screening(self) -> None: ...

    def export_current_report(self, destination: Path) -> None: ...

    def print_current_report(self) -> None: ...

    def complete_acquisition(self) -> None: ...

    def handle_device_disconnect(self, *, technical_detail: str) -> None: ...

    def handle_stage_capture_failure(self, *, technical_detail: str) -> None: ...

    def handle_hardware_failure(self, *, error: ClientError) -> None: ...

    def observe_position(
        self,
        *,
        now_seconds: float,
        contact_ready: bool,
        in_valid_area: bool,
    ): ...

    def observe_acquisition_elapsed(self, *, elapsed_seconds: int) -> int | None: ...

    def start_next_screening(self) -> None: ...


class _DeviceSupportPort(Protocol):
    """Optional adapter boundary for privileged support operations."""

    def recheck_system(self) -> None: ...

    def export_diagnostic_bundle(self) -> None: ...


class ApplicationController:
    def __init__(
        self,
        coordinator: _CoordinatorPort,
        *,
        export_destination: Callable[[], Path | None] | None = None,
        participant: ParticipantWorkflow | None = None,
        consent: ConsentWorkflow | None = None,
        consent_policy: ConsentPolicy | None = None,
        display_refresh: DisplayRefreshController | None = None,
        live_display: LiveDisplayProjection | None = None,
        read_models: UiReadModelPort | None = None,
        device_support: _DeviceSupportPort | None = None,
        engineering_maintenance: EngineeringMaintenanceService | None = None,
        engineering_login: Callable[[str, str], EngineeringMaintenanceService | None]
        | None = None,
        session_deletion: CompletedSessionDeletionService | None = None,
        subject_recovery=None,
        physical_grid: PhysicalGridOverlay | None = None,
    ) -> None:
        self._coordinator = coordinator
        self._export_destination = export_destination or (lambda: None)
        self._participant = participant
        self._consent = consent
        self._consent_policy = consent_policy
        self._display_refresh = display_refresh
        self._live_display = live_display
        self._read_models = read_models
        self._device_support = device_support
        self._engineering_maintenance = engineering_maintenance
        self._engineering_login = engineering_login
        self._session_deletion = session_deletion
        self._subject_recovery = subject_recovery
        onboarding_dependencies = (participant, consent, consent_policy)
        if any(value is not None for value in onboarding_dependencies) and any(
            value is None for value in onboarding_dependencies
        ):
            raise ValueError(
                "participant, consent, and consent_policy must be configured together"
            )
        self.window = ScreeningWindow(
            on_action=self.dispatch,
            physical_grid=physical_grid,
        )
        self.window.set_engineering_maintenance_available(
            engineering_maintenance is not None or engineering_login is not None
        )
        self.window.set_session_deletion_available(session_deletion is not None)
        self.window.set_subject_recovery_available(subject_recovery is not None)
        self._live_display_timer = QTimer(self.window)
        refresh_interval_ms = (
            16
            if display_refresh is None
            else max(1, round(1_000 / display_refresh.maximum_refresh_hz))
        )
        self._live_display_timer.setInterval(refresh_interval_ms)
        self._live_display_timer.timeout.connect(self._on_live_display_timer)
        self.refresh()

    def attach_subject_recovery(self, service) -> None:
        self._subject_recovery = service
        self.window.set_subject_recovery_available(True)

    def dispatch(self, action: str) -> None:
        if action == "RETURN_TO_WORKBENCH":
            self._return_to_workbench()
            return
        if self._participant is not None and action in {
            "LOOKUP_SUBJECT",
            "CONFIRM_SUBJECT",
            "CREATE_ANONYMOUS_SUBJECT",
            "SAVE_PROFILE",
            "SKIP_PROFILE",
            "CONFIRM_CONSENT",
        }:
            self._dispatch_onboarding(action)
            return
        if action in {"VIEW_BASIC_REPORT", "VIEW_SELECTED_REPORT"}:
            self.window.show_page(PageId.REPORT_PREVIEW)
            return
        if action == "EXPORT_PDF":
            destination = self._export_destination()
            if destination is not None:
                state = self._coordinator.state
                if (
                    self._participant is not None
                    and state.report_id is not None
                    and state.report_version is not None
                ):
                    self._participant.record_selected_export(
                        report_id=state.report_id,
                        report_version=state.report_version,
                    )
                self._coordinator.export_current_report(destination)
            return
        if action == "PRINT_REPORT":
            self._coordinator.print_current_report()
            return
        if action in {"RECHECK_SYSTEM", "EXPORT_DIAGNOSTIC"}:
            self._dispatch_device_support(action)
            return
        if action == "OPEN_ENGINEERING_MAINTENANCE":
            if self._engineering_login is not None:
                self.window.show_engineering_login(self._engineering_login)
            elif self._engineering_maintenance is None:
                self.window.show_form_error("工程检修功能尚未接入当前运行环境")
            else:
                self.window.show_engineering_maintenance(self._engineering_maintenance)
            return
        if action == "OPEN_SESSION_DELETION":
            if self._session_deletion is None:
                self.window.show_form_error("本地会话清理功能尚未接入当前运行环境")
            else:
                self.window.show_session_deletion(self._session_deletion)
            return
        if action == "OPEN_SUBJECT_RECOVERY":
            if self._subject_recovery is None:
                self.window.show_form_error("待传档案核对尚未接入当前运行环境")
            else:
                self.window.show_subject_recovery(self._subject_recovery)
            return
        if action == "CONFIRM_CONSENT":
            self._coordinator.confirm_consent()
            self.refresh()
            QTimer.singleShot(0, self._run_preflight)
            return
        if action == "RETRY_SCREENING":
            self._coordinator.retry_screening()
            self.refresh()
            QTimer.singleShot(0, self._run_preflight)
            return
        handlers: dict[str, Callable[[], object]] = {
            "START_NEW_SCREENING": self._start_new_screening,
            "CONFIRM_SUBJECT": self._coordinator.confirm_subject,
            "SAVE_PROFILE": self._coordinator.complete_profile,
            "SKIP_PROFILE": self._coordinator.complete_profile,
            "RECHECK": self._coordinator.run_preflight,
            "ENTER_POSITION": self._coordinator.enter_position_guidance,
            "CANCEL_POSITION_GUIDANCE": (
                lambda: self._coordinator.cancel_position_guidance()
            ),
            "START_ACQUISITION": self._start_acquisition,
            "STOP_SCREENING": self._coordinator.stop_acquisition,
            "START_NEXT_SCREENING": self._start_next_screening,
        }
        try:
            handler = handlers[action]
        except KeyError as exc:
            raise KeyError(f"unsupported application action: {action}") from exc
        handler()
        self.refresh()

    def refresh(self) -> None:
        self.window.present_state(self._coordinator.state)
        self._sync_live_display_timer()
        if self._read_models is None:
            return
        self.window.present_dashboard(self._read_models.dashboard_snapshot())
        self.window.present_records(self._read_models.recent_records())
        self.window.present_support(self._read_models.support_snapshot())

    def on_acquisition_completed(self) -> None:
        self._coordinator.complete_acquisition()
        self.refresh()

    @property
    def current_session_id(self) -> str | None:
        return self._coordinator.state.session_id

    def return_from_pending_capture(self) -> None:
        retain = getattr(self._coordinator, "retain_pending_capture", None)
        if retain is not None:
            retain()
        else:
            self._coordinator.return_to_workbench()
        self.refresh()

    def on_live_hardware_capture_completed(
        self,
        result: object,
        *,
        record_attestations: Callable[..., None],
        finalize_local_decision: Callable[[str, ValidityStatus], None] | None = None,
        submit_pending_review: Callable[
            [ManifestCompletionResponse, tuple[bool, ...]], None
        ] | None = None,
    ) -> None:
        """Continue only from a committed worker result and explicit UI attestation."""

        state = self._coordinator.state
        receipt = getattr(result, "pending_receipt", None)
        if (
            isinstance(receipt, ManifestCompletionResponse)
            and receipt.ingest_status is IngestStatus.INGESTED
            and receipt.eligibility_policy_version == "ffp-pending-completion-eligibility/1"
            and state.session_id in {str(receipt.session_id), receipt.session_id.hex}
            and state.step is ScreeningStep.FINALIZING
        ):
            self.window.request_live_stage_attestations(
                on_confirm=(
                    None if submit_pending_review is None
                    else lambda completed: submit_pending_review(receipt, completed)
                ),
                on_decline=self.return_from_pending_capture,
                pending_review=True,
            )
            return
        if not bool(getattr(result, "committed", False)) or state.session_id is None:
            ui_failure = getattr(result, "ui_failure", None)
            if ui_failure is not None:
                self._coordinator.handle_hardware_failure(
                    error=resolve_hardware_ui_failure(ui_failure)
                )
                self.refresh()
                return
            self._coordinator.handle_hardware_failure(
                error=ClientError(
                    code="E-DAT-101",
                    operator_message="硬件数据未通过完整性检查，本次检测未完成",
                    action=ClientAction.RETRY_SCREENING,
                )
            )
            self.refresh()
            return

        session_id = state.session_id

        def store_local_decision(outcome: ValidityStatus) -> bool:
            if not getattr(result, "awaiting_local_decision", False):
                return True
            try:
                if finalize_local_decision is None:
                    raise RuntimeError("local capture decision storage is unavailable")
                finalize_local_decision(session_id, outcome)
            except Exception:
                self._coordinator.handle_hardware_failure(
                    error=ClientError(
                        code="E-DAT-102",
                        operator_message="原始数据已保存，但本次判定未能保存，未生成基础报告",
                        action=ClientAction.CONTACT_SUPPORT,
                    )
                )
                self.refresh()
                return False
            return True

        def accept(completed: tuple[bool, ...]) -> None:
            if len(completed) != 4 or not all(completed):
                decline()
                return
            record_attestations(
                session_id,
                completed,
                captured_windows=tuple(result.stage_windows),
            )
            if store_local_decision(ValidityStatus.VALID):
                self._coordinator.complete_acquisition()
                self.refresh()

        def decline() -> None:
            if not store_local_decision(ValidityStatus.INVALID):
                return
            self._coordinator.handle_hardware_failure(
                error=ClientError(
                    code="E-OPR-001",
                    operator_message="现场人员未确认全部动作完成，未生成基础报告",
                    action=ClientAction.RETRY_SCREENING,
                )
            )
            self.refresh()

        self.window.request_live_stage_attestations(
            on_confirm=accept,
            on_decline=decline,
        )

    def on_live_hardware_capture_failed(self, technical_detail: str) -> None:
        if (
            self._coordinator.state.step is ScreeningStep.FINALIZING
            or technical_detail.partition(":")[0] == "FinalSessionStorageError"
        ):
            self._coordinator.handle_hardware_failure(
                error=ClientError(
                    code="E-DAT-101",
                    operator_message="硬件数据未通过完整性检查，本次检测未完成",
                    action=ClientAction.RETRY_SCREENING,
                )
            )
            self.refresh()
            return
        self._coordinator.handle_stage_capture_failure(
            technical_detail=technical_detail
        )
        self.refresh()

    def on_device_disconnected(self, technical_detail: str) -> None:
        self._coordinator.handle_device_disconnect(technical_detail=technical_detail)
        self.refresh()

    def on_hardware_failure(self, failure: HardwareUiFailure) -> None:
        self._coordinator.handle_hardware_failure(
            error=resolve_hardware_ui_failure(failure)
        )
        self.refresh()

    def on_position_observation(
        self,
        *,
        now_seconds: float,
        contact_ready: bool,
        in_valid_area: bool,
    ) -> None:
        self._coordinator.observe_position(
            now_seconds=now_seconds,
            contact_ready=contact_ready,
            in_valid_area=in_valid_area,
        )
        self.refresh()

    def on_acquisition_elapsed(self, elapsed_seconds: int) -> None:
        self._coordinator.observe_acquisition_elapsed(
            elapsed_seconds=elapsed_seconds,
        )
        self.refresh()

    def on_display_tick(self, now_monotonic_seconds: float) -> bool:
        if self._display_refresh is None:
            return False
        frame = self._display_refresh.poll(
            now_monotonic_seconds=now_monotonic_seconds
        )
        if frame is None:
            return False
        self.window.present_display_frame(frame)
        return True

    def _sync_live_display_timer(self) -> None:
        should_run = (
            self._live_display is not None
            and self._display_refresh is not None
            and self._coordinator.state.step is ScreeningStep.ACQUIRING
        )
        if should_run and not self._live_display_timer.isActive():
            self._live_display_timer.start()
        elif not should_run and self._live_display_timer.isActive():
            self._live_display_timer.stop()

    def _on_live_display_timer(self) -> None:
        """Run entirely in the Qt thread; hardware reads stay behind its port."""
        if self._live_display is None:
            return
        self._live_display.poll()
        self.on_display_tick(time.monotonic())

    def _start_acquisition(self) -> bool:
        """Start an accepted stage with an empty, stage-local display pipeline."""

        started = self._coordinator.start_acquisition()
        if started:
            self._reset_live_display_for_stage()
        return started

    def _reset_live_display_for_stage(self) -> None:
        if self._live_display is not None:
            self._live_display.reset()
        if self._display_refresh is not None:
            self._display_refresh.reset()
        self.window.clear_display_frame()

    def _run_preflight(self) -> None:
        self._coordinator.run_preflight()
        self.refresh()

    def _start_new_screening(self) -> None:
        if self._participant is not None:
            self._participant.reset()
            self._consent.reset()
        self._coordinator.start_new_screening()

    def _start_next_screening(self) -> None:
        if self._participant is not None:
            self._participant.reset()
            self._consent.reset()
        self._coordinator.start_next_screening()

    def _dispatch_device_support(self, action: str) -> None:
        if self._device_support is None:
            self.window.show_form_error("设备支持功能尚未接入当前运行环境")
            return
        if action == "RECHECK_SYSTEM":
            self._device_support.recheck_system()
        else:
            self._device_support.export_diagnostic_bundle()

    def _dispatch_onboarding(self, action: str) -> None:
        try:
            if action == "LOOKUP_SUBJECT":
                self._lookup_subject()
                return
            if action == "CONFIRM_SUBJECT":
                self._confirm_selected_subject()
                return
            if action == "CREATE_ANONYMOUS_SUBJECT":
                self._participant.create_anonymous()
                self._coordinator.confirm_subject()
                self.refresh()
                return
            if action in {"SAVE_PROFILE", "SKIP_PROFILE"}:
                self._complete_profile(save=action == "SAVE_PROFILE")
                return
            if action == "CONFIRM_CONSENT":
                necessary, research = self.window.consent_choices()
                receipt = self._consent.confirm(
                    necessary_accepted=necessary,
                    research_accepted=research,
                )
                self._accept_consent(receipt)
                return
        except (ValueError, RuntimeError) as exc:
            message = (
                "请勾选必要处理授权后再继续"
                if isinstance(exc, RequiredConsentDeclined)
                else str(exc)
            )
            self.window.show_form_error(message)

    def _lookup_subject(self) -> None:
        id_type, external_id = self.window.subject_identifier()
        if not external_id.strip():
            raise ValueError("请输入机构编号")
        resolution = self._participant.resolve_external_id(
            ExternalIdType(id_type),
            external_id,
        )
        if resolution.status is SubjectResolutionStatus.CONFLICT:
            self.window.show_subject_conflict()
        elif resolution.status is SubjectResolutionStatus.FOUND:
            self.window.show_subject_found(
                resolution.candidates[0].masked_external_id or external_id
            )
        else:
            self.window.show_subject_not_found(external_id.strip())

    def _return_to_workbench(self) -> None:
        if self._participant is not None:
            self._participant.reset()
        if self._consent is not None:
            self._consent.reset()
        self.window.clear_subject_resolution()
        self._coordinator.return_to_workbench()
        self.refresh()

    def _confirm_selected_subject(self) -> None:
        participant_state = self._participant.state
        if participant_state.selected_subject is None:
            if participant_state.resolution_status is SubjectResolutionStatus.NOT_FOUND:
                self._participant.create_from_last_lookup(AnalysisProfile.unknown())
            elif participant_state.resolution_status is SubjectResolutionStatus.CONFLICT:
                raise RuntimeError("找到多个档案，不能自动合并或继续")
            else:
                raise RuntimeError("请先查找机构编号或选择快速建档")
        self._coordinator.confirm_subject()
        self.refresh()

    def _complete_profile(self, *, save: bool) -> None:
        subject = self._participant.state.selected_subject
        if subject is None:
            raise RuntimeError("请先确认受试者")
        if save:
            self._participant.update_selected_profile(self._profile_from_form())
        self._coordinator.complete_profile()
        resolution = self._consent.resolve(subject.subject_uuid, self._consent_policy)
        if resolution.status is ConsentResolutionStatus.REUSED:
            self._accept_consent(resolution.receipt)
            return
        self.refresh()

    def _profile_from_form(self) -> AnalysisProfile:
        form = self.window.profile_form_values()
        return AnalysisProfile(
            age_band=self._optional_age(*form["ageBand"]),
            sex=self._optional_text(*form["sex"], label="性别"),
            height_cm=self._optional_number(*form["height"], label="身高"),
            weight_kg=self._optional_number(*form["weight"], label="体重"),
            condition_tags=self._optional_tags(*form["conditionTags"]),
            injury_tags=self._optional_tags(*form["injuryTags"]),
        )

    @staticmethod
    def _optional_text(
        state_value: str,
        value: str,
        *,
        label: str,
    ) -> OptionalField[str]:
        state = FieldState(state_value)
        if state is not FieldState.PROVIDED:
            return OptionalField(state)
        normalized = value.strip()
        if not normalized:
            raise ValueError(f"{label}标记为已填写时必须选择或输入内容")
        return OptionalField(state, normalized)

    @staticmethod
    def _optional_age(
        state_value: str,
        value: str,
    ) -> OptionalField[str]:
        state = FieldState(state_value)
        if state is not FieldState.PROVIDED:
            return OptionalField(state)
        normalized = value.strip()
        if not normalized.isdecimal():
            raise ValueError("年龄需填写 1–120 范围内的整数")
        age = int(normalized)
        if not 1 <= age <= 120:
            raise ValueError("年龄需填写 1–120 范围内的整数")
        return OptionalField(state, str(age))

    @staticmethod
    def _optional_number(
        state_value: str,
        value: str,
        *,
        label: str,
    ) -> OptionalField[float]:
        state = FieldState(state_value)
        if state is not FieldState.PROVIDED:
            return OptionalField(state)
        try:
            number = float(value.strip())
        except ValueError as exc:
            raise ValueError(f"{label}需填写有效数字") from exc
        if number <= 0:
            raise ValueError(f"{label}必须大于 0")
        return OptionalField(state, number)

    @staticmethod
    def _optional_tags(
        state_value: str,
        value: str,
    ) -> OptionalField[tuple[str, ...]]:
        state = FieldState(state_value)
        if state is not FieldState.PROVIDED:
            return OptionalField(state)
        tags = tuple(
            item.strip()
            for item in value.replace("，", ",").split(",")
            if item.strip()
        )
        if not tags:
            raise ValueError("标签标记为已填写时必须输入内容")
        return OptionalField(state, tags)

    def _accept_consent(self, receipt: ConsentReceipt | None) -> None:
        if receipt is None:
            raise RuntimeError("未获得有效授权记录")
        subject = self._participant.state.selected_subject
        if subject is None or receipt.subject_uuid != subject.subject_uuid:
            raise RuntimeError("授权记录与当前受试者不一致")
        self._coordinator.bind_participant(
            subject_uuid=subject.subject_uuid,
            consent_record_id=receipt.consent_record_id,
        )
        self._coordinator.confirm_consent()
        self.refresh()
        QTimer.singleShot(0, self._run_preflight)
