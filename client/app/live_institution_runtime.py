"""Composition root for the authenticated, real-hardware institution UI."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox
from techflex_cloud_foundation.contracts.access_control import PlatformLoginRequest

from client.app.heatmap import PhysicalGridOverlay
from client.app.institution_read_models import InstitutionUiReadModels
from client.app.report_index_recovery import recover_missing_screening_records
from client.hardware_integration.live_baseline import LiveBaselinePreflight
from client.app.live_display import LiveDisplayProjection
from client.hardware_integration.live_hardware_acquisition import QtLiveHardwareAcquisition
from client.hardware_integration.live_hardware_demo import (
    LIVE_STATIC_BALANCE_PROTOCOL_ID,
    LIVE_STATIC_BALANCE_PROTOCOL_VERSION,
)
from client.hardware_integration.live_physical_workflow import (
    FormalCaptureUpload,
    InstitutionLiveSessions,
    LivePhysicalCapture,
    LivePhysicalProcessor,
)
from client.hardware_standardization.dynamic_defect_mask import (
    DynamicDefectMask,
    DynamicDefectMaskStore,
)
from client.app.preflight import HardwareLeasePreflight, build_production_preflight
from client.app.ui_integration import build_connected_ui
from client.cloud.runtime import AuthenticatedInstitutionSession, ClientAccessRuntime
from client.reporting.models import BasicReportDocument
from client.hardware_standardization.live_processing import DoP4864LiveProcessingProfile
from client.hardware_standardization.runtime import active_hardware_runtime
from client.local_analysis.display import DisplayRefreshController, LatestDisplayFrameMailbox
from client.reporting.delivery import ReportDeliveryService
from client.reporting.pdf import BasicReportPdfRenderer
from client.support import SafeClientEventName, SafeClientEventOutcome
from client.workflow.consent import ConsentPolicy, ConsentWorkflow
from client.workflow.participant import ParticipantWorkflow
from client.workflow.protocol import default_standard_protocol


class _Telemetry:
    """Record only allow-listed live-capture failure metadata."""

    _LIVE_CAPTURE_CODES = frozenset({"E-ACQ-001", "E-ACQ-004", "E-DEV-002"})

    def __init__(self, recorder=None) -> None:
        self._recorder = recorder

    def record_error(self, *, code: str, **_event) -> None:
        if self._recorder is None:
            return
        if code == "E-RPT-001":
            self._recorder.record(
                SafeClientEventName.REPORT_GENERATION_FAILED,
                SafeClientEventOutcome.FAILED,
                error_code=code,
            )
            return
        if code not in self._LIVE_CAPTURE_CODES:
            return
        technical_detail = str(_event.get("technical_detail", ""))
        event_name = SafeClientEventName.LIVE_CAPTURE_FAILED
        if code == "E-ACQ-004":
            if "capture connection failed:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_CONNECTION_FAILED
            elif "capture initialization failed: metadata" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_METADATA_FAILED
            elif "capture initialization failed: local-identity" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_LOCAL_IDENTITY_FAILED
            elif "capture initialization failed: formal-envelope/missing-local-record" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_FORMAL_ENVELOPE_LOCAL_RECORD_MISSING
            elif "capture initialization failed: formal-envelope/invalid-contract-value" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_FORMAL_ENVELOPE_CONTRACT_VALUE_INVALID
            elif "capture initialization failed: formal-envelope/invalid-contract-type" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_FORMAL_ENVELOPE_CONTRACT_TYPE_INVALID
            elif "capture initialization failed: formal-envelope/unexpected" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_FORMAL_ENVELOPE_UNEXPECTED
            elif "capture initialization failed: formal-envelope" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_FORMAL_ENVELOPE_FAILED
            elif "capture initialization failed: session-stager" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_SESSION_STAGER_FAILED
            elif "capture initialization failed:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_INITIALIZATION_FAILED
            elif "transport disconnected:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_TRANSPORT_DISCONNECTED
            elif "no valid decoded signal" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_SIGNAL_TIMEOUT
            elif "stage capture failed at DECODE:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_DECODE_FAILED
            elif "stage capture failed at GATE:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_GATE_FAILED
            elif "stage capture failed at DISPLAY:" in technical_detail:
                event_name = SafeClientEventName.LIVE_CAPTURE_DISPLAY_HANDOFF_FAILED
            elif (
                "storage handoff failed:" in technical_detail
                or "stage capture failed at STAGE_" in technical_detail
            ):
                event_name = SafeClientEventName.LIVE_CAPTURE_STAGE_STORAGE_FAILED
            elif technical_detail.startswith("RetryableStageCaptureError:"):
                event_name = SafeClientEventName.LIVE_CAPTURE_STREAM_FAILED
        self._recorder.record(
            event_name,
            SafeClientEventOutcome.FAILED,
            error_code=code,
        )


class _Print:
    def print_pdf(self, _pdf_path, *, job_name):
        _ = job_name


class _DeferredBaselineStandardizer:
    """The P-07 display can start only after P-05 produced this session's reference."""

    def __init__(self, hardware, baseline: LiveBaselinePreflight) -> None:
        self._hardware = hardware
        self._baseline = baseline

    def standardize(self, frame):
        reference = self._baseline.reference
        if reference is None:
            raise RuntimeError("live display requires the P-05 empty-board baseline")
        return self._hardware.make_live_standardizer(
            DoP4864LiveProcessingProfile(
                version="do-p4864/institution-live-display/1",
                baseline_reference=reference,
            )
        ).standardize(frame)


def build_live_institution_runtime(
    *,
    session: AuthenticatedInstitutionSession,
    access_runtime: ClientAccessRuntime,
    key_provider,
    institution,
    physical_store,
    startup_run,
    data_root: Path,
    export_destination,
    app_version: str,
    payload_schema: str,
    event_recorder=None,
    engineering_login: Callable[[str, str], object] | None = None,
    pending_outbox=None,
    pending_http_client=None,
    pending_platform_client_factory=None,
):
    """Build the P-01–P-10 UI after P-00 authentication and startup pass."""

    hardware = active_hardware_runtime()
    client_installation_id = getattr(session, "client_installation_id", None)
    if not isinstance(client_installation_id, str) or not client_installation_id.strip():
        raise ValueError("client_installation_id is required for formal runtime")
    hardware_asset_id = getattr(session, "hardware_asset_id", None)
    if not isinstance(hardware_asset_id, str) or not hardware_asset_id.strip():
        raise ValueError("hardware_asset_id is required for formal runtime")
    asset_serial = getattr(session, "hardware_id", None)
    if not isinstance(asset_serial, str) or not asset_serial.strip():
        raise ValueError("hardware_id is required for formal runtime")
    calibration = hardware.calibration_metadata
    formal_upload = FormalCaptureUpload(
        client_installation_id=client_installation_id,
        hardware_asset_id=hardware_asset_id,
        site_id=getattr(session, "site_id", None),
        app_version=app_version,
        payload_schema=payload_schema,
        calibration_profile=calibration.profile_version,
    )
    lifecycle = access_runtime.hardware_lease_lifecycle(session)
    sessions = InstitutionLiveSessions(
        institution, tenant_id=session.tenant_id,
        installation_id=client_installation_id,
        lease=lifecycle,
        replenish=lambda: access_runtime.replenish_capture_grants(institution, session),
    )

    def load_authorized_device_dynamic_mask() -> DynamicDefectMask:
        return DynamicDefectMaskStore(
            data_root, asset_serial, shape=(48, 64)
        ).load_for_session()

    baseline = LiveBaselinePreflight(hardware)
    lease = HardwareLeasePreflight(lifecycle)
    preflight = build_production_preflight(
        startup_run=startup_run,
        new_test_gate=physical_store,
        storage_root=data_root,
        hardware=hardware,
        hardware_lease=lease,
        live_baseline=baseline,
    )
    raw_mailbox = hardware.make_latest_frame_mailbox()
    display_mailbox = LatestDisplayFrameMailbox()
    capture = LivePhysicalCapture(
        hardware=hardware,
        sessions=sessions,
        baseline=baseline,
        physical_store=physical_store,
        key_provider=key_provider,
        spool_root=data_root / "spool",
        latest_frames=raw_mailbox,
        formal_upload=formal_upload,
        dynamic_defect_mask_loader=load_authorized_device_dynamic_mask,
        pending_outbox=pending_outbox,
        access_token=access_runtime.current_access_token if pending_outbox else None,
    )
    acquisition = QtLiveHardwareAcquisition(
        capture.capture,
        prepare_session=capture.prepare_session,
    )
    processor = LivePhysicalProcessor(
        sessions=sessions,
        physical_store=physical_store,
        key_provider=key_provider,
        spool_root=data_root / "spool",
        reports=institution,
    )
    recover_missing_screening_records(
        institution=institution,
        physical_store=physical_store,
        tenant_id=session.tenant_id,
    )
    participant = ParticipantWorkflow(
        tenant_id=session.tenant_id,
        issuer="institution-ui",
        subjects=institution,
        audit=institution,
    )
    consent = ConsentWorkflow(
        tenant_id=session.tenant_id,
        terminal_id=session.client_installation_id,
        consents=institution.consent_port(),
    )
    runtime = build_connected_ui(
        preflight=preflight,
        sessions=sessions,
        acquisition=acquisition,
        processor=processor,
        delivery=ReportDeliveryService(BasicReportPdfRenderer()),
        spooler=_Print(),
        telemetry=_Telemetry(event_recorder),
        display_refresh=DisplayRefreshController(
            display_mailbox,
            maximum_refresh_hz=hardware.display_geometry.maximum_refresh_hz,
        ),
        live_display=LiveDisplayProjection(
            source=raw_mailbox,
            destination=display_mailbox,
            standardizer=_DeferredBaselineStandardizer(hardware, baseline),
        ),
        export_destination=export_destination,
        protocol=replace(
            default_standard_protocol(),
            protocol_id=LIVE_STATIC_BALANCE_PROTOCOL_ID,
            version=LIVE_STATIC_BALANCE_PROTOCOL_VERSION,
        ),
        persisted_reports=institution,
        data_source_mode="LIVE",
        controller_options={
            "participant": participant,
            "consent": consent,
            "read_models": InstitutionUiReadModels(
                institution=institution,
                tenant_id=session.tenant_id,
                physical_store=physical_store,
                app_version=app_version,
                failed_capture_root=data_root / "spool",
            ),
            "consent_policy": ConsentPolicy("institution-screening/1", ("SCREENING",), ("SCREENING",)),
            "physical_grid": PhysicalGridOverlay.from_hardware_geometry(
                hardware.display_geometry, specification_id=hardware.specification_id
            ),
            "engineering_login": engineering_login,
        },
    )
    def on_complete(result) -> None:
        if pending_outbox is not None and result.pending_queued and result.pending_receipt is None:
            local_id = runtime.controller.current_session_id
            if local_id is None or UUID(local_id) != UUID(result.acquisition.session_id):
                return
            receipt = pending_outbox.receipt(UUID(local_id))
            if receipt is None:
                QTimer.singleShot(2000, runtime.controller.window, lambda: on_complete(result))
                return
            result = replace(result, pending_receipt=receipt)

        def submit_review(receipt, completed) -> None:
            controller = runtime.controller
            window = controller.window
            prompt = QMessageBox.question(
                window, "人工判定", "本次采集是否判定为有效？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if prompt == QMessageBox.StandardButton.Cancel:
                on_complete(result)
                return
            login, accepted = QInputDialog.getText(window, "审核身份", "平台审核账号")
            if not accepted or not login:
                on_complete(result)
                return
            password, accepted = QInputDialog.getText(
                window, "审核身份", "平台审核密码", QLineEdit.EchoMode.Password,
            )
            if not accepted or not password:
                on_complete(result)
                return
            try:
                platform = pending_platform_client_factory()
                try:
                    reviewer = platform.platform_login(
                        PlatformLoginRequest(login_name=login, password=password),
                    )
                finally:
                    platform.close()
                reviewed = pending_http_client.submit_pending_review(
                    access_runtime.current_access_token(), reviewer.access_token, receipt, completed,
                    valid=prompt == QMessageBox.StandardButton.Yes,
                )
                if reviewed.report_status != "READY":
                    QMessageBox.information(
                        window, "审核结果",
                        "判定已记录。当前没有可发布的报告。",
                    )
                    controller.return_from_pending_capture()
                    return
                document = BasicReportDocument.from_json(json.dumps(reviewed.report))
                local_id = controller.current_session_id
                if local_id is None or UUID(document.session_id) != UUID(local_id):
                    raise ValueError("reviewed report is not for this capture")
                sessions.finalize(local_id)
                institution.save_report(replace(document, session_id=local_id), cloud_published=True)
                controller.on_acquisition_completed()
            except Exception:
                QMessageBox.warning(window, "人工判定", "审核未完成，请检查审核权限或网络后重试。")
                on_complete(result)

        runtime.controller.on_live_hardware_capture_completed(
            result, record_attestations=processor.record_attestations,
            **(
                {"submit_pending_review": submit_review}
                if pending_http_client is not None and pending_platform_client_factory is not None else {}
            ),
        )

    acquisition.set_callbacks(
        on_progress=runtime.controller.on_acquisition_elapsed,
        on_complete=on_complete,
        on_failure=runtime.controller.on_live_hardware_capture_failed,
    )
    # Keep owned resources reachable for the lifetime of the visible workbench.
    runtime.controller.window.setProperty(
        "institutionLiveResources",
        (institution, physical_store, acquisition, capture, baseline),
    )
    return runtime
