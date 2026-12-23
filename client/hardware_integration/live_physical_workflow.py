"""Institution-owned real-hardware capture and local BASIC report boundary."""

from __future__ import annotations

import logging

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
import threading
import time
from uuid import UUID, uuid4

from cloud.analysis.feature_parameters import FeatureParameters
from client.app.institution_store import InstitutionLocalStore
from client.cloud.lease_runtime import HardwareLeaseLifecycle
from client.hardware_integration.live_baseline import LiveBaselinePreflight
from client.hardware_integration.live_hardware_demo import (
    build_operator_attested_protocol,
    is_basic_report_eligible,
    operator_attestations_from_completion_flags,
    static_balance_stage_plan,
)
from client.device.stage_windows import (
    CapturedStageWindow,
    StageRecordingGate,
    validate_captured_stage_windows,
)
from client.device.acquisition import (
    AcquisitionIntegrityEvent,
    AcquisitionOutcome,
    AcquisitionResult,
    AcquisitionRunner,
    default_maximum_no_valid_signal_ns,
)
from client.device.protocol import FRAME_LENGTH, ProtocolIntegrityEvent, RawFrame
from client.device.session_runtime import HardwareSessionResult, SessionValidity
from client.device.session_ui import (
    finalization_failed,
    from_quality_reasons,
    processing_failed,
)
from client.device.transport import TransportDisconnected
from client.hardware_standardization.dynamic_defect_mask import (
    DeviceHealthStatus,
    DynamicDefectMask,
    DynamicDefectPolicy,
)
from client.hardware_standardization.quality import DoP4864HardwareQualityGate
from client.hardware_standardization.models import BaselineReference
from client.local_analysis.service import (
    ProcessingOutcome,
    ProcessingStatus,
    process_committed_physical_session,
)
from client.local_analysis.models import LocalQualityStatus
from client.spool.session_commit import FinalSessionStorageError, ValidSessionStager
from client.spool.stage_attempt import StageAttemptSpool
from client.spool.state_store import KeyProvider, StateStore
from techflex_cloud_foundation.contracts.capture_grants import CaptureCredential
from client.workflow.models import ScreeningParticipantContext
from client.workflow.protocol import ProtocolSnapshot
from techflex_cloud_foundation.contracts.client_sync import (
    RAW_SEGMENT_PAYLOAD_SCHEMA,
    FormalUploadEnvelope,
)
from techflex_cloud_foundation.contracts.cloud import SessionVersions, TestProtocol, ValidityStatus

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LiveSessionMetadata:
    subject_uuid: str
    consent_record_id: str
    captured_at: datetime
    protocol: ProtocolSnapshot | None = None


@dataclass(frozen=True, slots=True)
class FormalCaptureUpload:
    """Authenticated identity and authoritative versions frozen for capture."""

    client_installation_id: str
    hardware_asset_id: str
    site_id: str | None
    app_version: str
    payload_schema: str
    calibration_profile: str

    def __post_init__(self) -> None:
        required = (
            "client_installation_id",
            "hardware_asset_id",
            "app_version",
            "payload_schema",
            "calibration_profile",
        )
        for field_name in required:
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} is required for formal upload")
        for field_name in ("client_installation_id", "hardware_asset_id"):
            try:
                UUID(getattr(self, field_name))
            except ValueError as exc:
                raise ValueError(f"{field_name} must be a UUID") from exc
        if self.site_id is not None:
            try:
                UUID(self.site_id)
            except ValueError as exc:
                raise ValueError("site_id must be a UUID when provided") from exc


@dataclass(frozen=True, slots=True)
class LiveAnalysisInputs:
    completed: tuple[bool, ...]
    captured_windows: tuple[CapturedStageWindow, ...]


@dataclass(frozen=True, slots=True)
class LiveHardwareSessionResult(HardwareSessionResult):
    stage_windows: tuple[CapturedStageWindow, ...] = ()
    awaiting_local_decision: bool = False
    original_frames_preserved: bool = False


class RetryableStageCaptureError(RuntimeError):
    """The current stage was discarded while earlier verified stages remain."""


class _CaptureInitializationError(RuntimeError):
    """Marks one safe, fixed initialization boundary without retaining its cause text."""

    def __init__(self, boundary: str, cause: Exception) -> None:
        category = _safe_initialization_failure_category(cause)
        super().__init__(f"{boundary}/{category}")
        self.boundary = boundary
        self.marker = f"{boundary}/{category}"


def _safe_initialization_failure_category(cause: Exception) -> str:
    """Return a fixed category without retaining private exception text."""

    if isinstance(cause, KeyError):
        return "missing-local-record"
    if isinstance(cause, ValueError):
        return "invalid-contract-value"
    if isinstance(cause, TypeError):
        return "invalid-contract-type"
    return "unexpected"


@dataclass(slots=True)
class _LiveCaptureState:
    gate: StageRecordingGate
    stager: ValidSessionStager
    quality_gate: DoP4864HardwareQualityGate
    baseline_reference: BaselineReference
    attempt_versions: dict[str, str]
    integrity_events: list[AcquisitionIntegrityEvent]
    reconstructed_frames: list[RawFrame]


@dataclass(frozen=True, slots=True)
class _PreparedCaptureSession:
    metadata: LiveSessionMetadata
    started_at_ns: int
    protocol_profile: str | None
    upload_envelope: FormalUploadEnvelope | None
    upload_credential: CaptureCredential | None
    dynamic_defect_mask: DynamicDefectMask | None
    dynamic_defect_mask_load_failed: bool


class InstitutionLiveSessions:
    """One local workflow session maps to one physical encrypted capture."""

    def __init__(self, store: InstitutionLocalStore, *, tenant_id: str,
                 installation_id: str, replenish=None,
                 lease: HardwareLeaseLifecycle | None = None) -> None:
        self._store = store
        self._tenant_id = tenant_id
        self._installation_id = installation_id
        self._replenish = replenish
        self._lease = lease
        self._metadata: dict[str, LiveSessionMetadata] = {}

    def create_session(
        self, context: ScreeningParticipantContext, protocol: ProtocolSnapshot
    ) -> str:
        if self._lease is not None:
            self._lease.start_capture()
        try:
            if self._replenish is not None:
                self._replenish()
            session_id = self._store.create_session(
                context, protocol, self._tenant_id, self._installation_id
            )
        except Exception:
            self._release_lease()
            raise
        self._remember_metadata(session_id, context, protocol)
        return session_id

    def _remember_metadata(self, session_id, context, protocol) -> None:
        self._metadata[session_id] = LiveSessionMetadata(
            context.subject_uuid,
            context.consent_record_id,
            datetime.now(UTC),
            protocol,
        )

    def capture_credential(self, session_id: str):
        return self._store.capture_credential(session_id)

    def metadata(self, session_id: str) -> LiveSessionMetadata:
        try:
            return self._metadata[session_id]
        except KeyError as exc:
            raise KeyError("institution session metadata is unavailable") from exc

    def mark_incomplete(self, session_id: str) -> None:
        try:
            self._store.mark_incomplete(session_id)
        finally:
            self._release_lease()

    def mark_stage_complete(self, session_id: str, stage_id: str) -> None:
        self._store.mark_stage_complete(session_id, stage_id)

    def finalize(self, session_id: str) -> None:
        try:
            self._store.finalize(session_id)
        finally:
            self._release_lease()

    def _release_lease(self) -> None:
        if self._lease is not None:
            self._lease.end_capture()

    def subject_upload_request(self, subject_uuid: str):
        return self._store.subject_upload_request(subject_uuid)

    def consent_upload_request(self, consent_record_id: str):
        return self._store.consent_upload_request(consent_record_id)


class EngineeringLiveSessions(InstitutionLiveSessions):
    """Explicit nonformal test/engineering path, never used by packaged composition."""

    def __init__(self, store: InstitutionLocalStore) -> None:
        self._store = store
        self._lease = None
        self._metadata = {}

    def create_session(self, context, protocol) -> str:
        session_id = self._store.create_engineering_session(context, protocol)
        self._remember_metadata(session_id, context, protocol)
        return session_id


class LivePhysicalCapture:
    """Create one encrypted physical session using the P-05 empty-board reference."""

    def __init__(
        self,
        *,
        hardware,
        sessions: InstitutionLiveSessions,
        baseline: LiveBaselinePreflight,
        physical_store: StateStore,
        key_provider: KeyProvider,
        spool_root: Path,
        latest_frames,
        stage_seconds: int = 20,
        maximum_no_valid_signal_ns: int | None = None,
        storage_append_timeout_s: float | None = None,
        read_size: int = FRAME_LENGTH,
        formal_upload: FormalCaptureUpload | None,
        dynamic_defect_mask_loader: Callable[[], DynamicDefectMask] | None = None,
        integration_raw_archive: bool = False,
        monotonic_ns=time.monotonic_ns,
        wall_time_ns=time.time_ns,
    ) -> None:
        if stage_seconds <= 0:
            raise ValueError("stage_seconds must be positive")
        if formal_upload is not None and isinstance(sessions, EngineeringLiveSessions):
            raise ValueError("formal capture requires grant-bound institution sessions")
        if read_size <= 0:
            raise ValueError("read_size must be positive")
        if storage_append_timeout_s is not None and storage_append_timeout_s < 0:
            raise ValueError("storage append timeout must not be negative")
        self._hardware = hardware
        self._sessions = sessions
        self._baseline = baseline
        self._physical_store = physical_store
        self._key_provider = key_provider
        self._spool_root = spool_root
        self._latest_frames = latest_frames
        self._stage_seconds = stage_seconds
        self._maximum_no_valid_signal_ns = (
            default_maximum_no_valid_signal_ns()
            if maximum_no_valid_signal_ns is None
            else maximum_no_valid_signal_ns
        )
        if self._maximum_no_valid_signal_ns <= 0:
            raise ValueError("maximum no-valid-signal interval must be positive")
        self._storage_append_timeout_s = storage_append_timeout_s
        self._read_size = read_size
        self._integration_raw_archive = integration_raw_archive
        self._formal_upload = formal_upload
        self._dynamic_defect_mask_loader = dynamic_defect_mask_loader
        self._dynamic_defect_policy = DynamicDefectPolicy()
        self._prepared_sessions: dict[str, _PreparedCaptureSession] = {}
        self._monotonic_ns = monotonic_ns
        self._wall_time_ns = wall_time_ns
        self._states: dict[str, _LiveCaptureState] = {}
        self._active_workers: set[str] = set()
        self._state_lock = threading.Lock()

    def prepare_session(self, session_id: str) -> LiveHardwareSessionResult | None:
        """Freeze upload metadata on the caller thread before device I/O starts."""

        with self._state_lock:
            if session_id in self._states:
                return None
            prepared = self._prepared_sessions.get(session_id)
            if prepared is not None:
                return self._unusable_mask_result(session_id, prepared)
            try:
                metadata = self._sessions.metadata(session_id)
            except Exception as exc:
                raise _CaptureInitializationError("metadata", exc) from exc
            started_at_ns = self._wall_time_ns()
            protocol_profile = getattr(self._hardware, "capture_profile_version", None)
            if self._formal_upload is not None and protocol_profile is None:
                raise RuntimeError("formal upload requires the hardware capture profile")
            upload_envelope = self._formal_upload_envelope(
                session_id=session_id,
                metadata=metadata,
                protocol_profile=protocol_profile,
                started_at_ns=started_at_ns,
            )
            dynamic_defect_mask_load_failed = False
            try:
                dynamic_defect_mask = self._load_dynamic_defect_mask()
            except Exception:
                # Fail closed with the fixed sensor-health result; never expose
                # local paths or exception details in the operator boundary.
                dynamic_defect_mask = None
                dynamic_defect_mask_load_failed = True
            self._prepared_sessions[session_id] = _PreparedCaptureSession(
                metadata=metadata,
                started_at_ns=started_at_ns,
                protocol_profile=protocol_profile,
                upload_envelope=upload_envelope,
                upload_credential=(
                    self._sessions.capture_credential(session_id)
                    if self._formal_upload is not None else None
                ),
                dynamic_defect_mask=dynamic_defect_mask,
                dynamic_defect_mask_load_failed=dynamic_defect_mask_load_failed,
            )
            return self._unusable_mask_result(
                session_id, self._prepared_sessions[session_id]
            )

    def _unusable_mask_result(
        self, session_id: str, prepared: _PreparedCaptureSession
    ) -> LiveHardwareSessionResult | None:
        mask_unusable = prepared.dynamic_defect_mask_load_failed or (
            prepared.dynamic_defect_mask is not None
            and prepared.dynamic_defect_mask.health_status(self._dynamic_defect_policy)
            is DeviceHealthStatus.HEALTH_UNAVAILABLE
        )
        if not mask_unusable:
            return None
        reason = "DEVICE_DYNAMIC_DEFECT_MASK_UNUSABLE"
        return LiveHardwareSessionResult(
            AcquisitionResult(
                session_id=session_id,
                outcome=AcquisitionOutcome.INVALID,
                frames_stored=0,
                reason=reason,
            ),
            SessionValidity.INVALID,
            reason,
            False,
            from_quality_reasons((reason,)),
        )

    def capture(
        self, session_id: str, gate: StageRecordingGate
    ) -> HardwareSessionResult:
        try:
            preflight_result = self.prepare_session(session_id)
        except _CaptureInitializationError as exc:
            gate.cancel_current_stage()
            raise RetryableStageCaptureError(
                f"capture initialization failed: {exc.boundary}"
            ) from exc
        if preflight_result is not None:
            return preflight_result
        reference = self._baseline.reference
        if reference is None:
            raise RuntimeError("P-05 empty-board baseline is required before capture")
        gate.bind_session(session_id)
        self._claim_worker(session_id, gate)
        try:
            first_connection = True
            while True:
                if not first_connection:
                    self._wait_for_open_stage(gate)
                first_connection = False
                connection = None
                try:
                    try:
                        connect_capture = getattr(
                            self._hardware,
                            "connect_capture",
                            self._hardware.connect_startup,
                        )
                        connection = connect_capture()
                    except Exception as exc:
                        gate.cancel_current_stage()
                        raise RetryableStageCaptureError(
                            f"capture connection failed: {type(exc).__name__}"
                        ) from exc
                    try:
                        state = self._state_for_connection(
                            session_id,
                            gate=gate,
                            parser=connection.parser,
                            reference=reference,
                        )
                    except Exception as exc:
                        gate.cancel_current_stage()
                        boundary = (
                            (
                                exc.marker
                                if exc.boundary == "formal-envelope"
                                else exc.boundary
                            )
                            if isinstance(exc, _CaptureInitializationError)
                            else type(exc).__name__
                        )
                        raise RetryableStageCaptureError(
                            f"capture initialization failed: {boundary}"
                        ) from exc
                    result = self._capture_connection(
                        session_id,
                        gate=gate,
                        state=state,
                        transport=connection.transport,
                        parser=connection.parser,
                    )
                    if result is not None:
                        return result
                finally:
                    if connection is not None:
                        try:
                            connection.transport.close()
                        except Exception:
                            pass
        except RetryableStageCaptureError:
            if gate.snapshot().abandoned:
                with self._state_lock:
                    abandoned_state = self._states.get(session_id)
                if abandoned_state is not None:
                    return self._archive_abandoned_capture(session_id, abandoned_state)
            raise
        finally:
            with self._state_lock:
                self._active_workers.discard(session_id)
                if gate.snapshot().abandoned:
                    self._prepared_sessions.pop(session_id, None)

    @staticmethod
    def _wait_for_open_stage(gate: StageRecordingGate) -> None:
        """Release the CH340 while the operator prepares the next position."""

        while True:
            snapshot = gate.snapshot()
            if snapshot.cancelled or snapshot.abandoned:
                raise RetryableStageCaptureError("current stage capture was cancelled")
            if snapshot.stage_id is not None and not snapshot.stage_complete:
                return
            time.sleep(0.01)

    def _claim_worker(self, session_id: str, gate: StageRecordingGate) -> None:
        with self._state_lock:
            state = self._states.get(session_id)
            if state is not None and state.gate is not gate:
                raise RuntimeError("a live session cannot replace its recording gate")
            if session_id in self._active_workers:
                raise RuntimeError("a live session already has an active device worker")
            self._active_workers.add(session_id)

    def _state_for_connection(
        self,
        session_id: str,
        *,
        gate: StageRecordingGate,
        parser,
        reference,
    ) -> _LiveCaptureState:
        def initialize(boundary: str, operation):
            try:
                return operation()
            except Exception as exc:
                raise _CaptureInitializationError(boundary, exc) from exc

        with self._state_lock:
            existing = self._states.get(session_id)
            if existing is not None:
                expected_profile = existing.attempt_versions["protocol_profile"]
                if parser.profile.version != expected_profile:
                    raise RuntimeError("reconnected parser profile changed during the session")
                return existing

            prepared = self._prepared_sessions.get(session_id)
            if self._formal_upload is not None and prepared is None:
                raise _CaptureInitializationError(
                    "formal-envelope",
                    RuntimeError("formal upload session was not prepared"),
                )
            if prepared is None:
                metadata = initialize(
                    "metadata", lambda: self._sessions.metadata(session_id)
                )
                started_at_ns = self._wall_time_ns()
                dynamic_defect_mask = initialize(
                    "device-health-mask", self._load_dynamic_defect_mask
                )
            else:
                metadata = prepared.metadata
                started_at_ns = prepared.started_at_ns
                if (
                    prepared.protocol_profile is not None
                    and parser.profile.version != prepared.protocol_profile
                ):
                    raise RuntimeError("prepared parser profile changed before capture")
                dynamic_defect_mask = prepared.dynamic_defect_mask
                if prepared.dynamic_defect_mask_load_failed:
                    raise _CaptureInitializationError(
                        "device-health-mask", ValueError("mask snapshot unavailable")
                    )

            def store_local_identity() -> None:
                self._physical_store.put_subject_ref(
                    metadata.subject_uuid, metadata.subject_uuid.encode()
                )
                self._physical_store.put_consent_record(
                    metadata.consent_record_id,
                    metadata.subject_uuid,
                    metadata.consent_record_id.encode(),
                    recorded_at_ns=started_at_ns,
                )

            initialize("local-identity", store_local_identity)
            quality_gate = DoP4864HardwareQualityGate(
                baseline_reference=reference,
                dynamic_defect_mask=dynamic_defect_mask,
                dynamic_defect_policy=self._dynamic_defect_policy,
            )
            versions = {
                "institution_live": "institution-live-ui/1",
                "protocol": "static-balance/live-ui/1",
                "protocol_profile": parser.profile.version,
                "maximum_no_valid_signal_ns": str(
                    self._maximum_no_valid_signal_ns
                ),
                "reconstruction_policy": "interpolate-adjacent-valid-frames/1",
                "storage_append_timeout_ms": str(
                    None
                    if self._storage_append_timeout_s is None
                    else round(self._storage_append_timeout_s * 1_000)
                ),
                **quality_gate.frozen_configuration_versions(),
            }
            payload_schema = (
                RAW_SEGMENT_PAYLOAD_SCHEMA
                if self._formal_upload is None
                else self._formal_upload.payload_schema
            )
            versions["payload_schema"] = payload_schema
            upload_envelope = (
                prepared.upload_envelope
                if prepared is not None
                else initialize(
                    "formal-envelope",
                    lambda: self._formal_upload_envelope(
                        session_id=session_id,
                        metadata=metadata,
                        protocol_profile=parser.profile.version,
                        started_at_ns=started_at_ns,
                    ),
                )
            )
            stager_versions = {
                "institution_live": versions["institution_live"],
                "protocol": versions["protocol"],
                "payload_schema": payload_schema,
            }
            stager = initialize(
                "session-stager",
                lambda: ValidSessionStager(
                    self._spool_root,
                    session_id=session_id,
                    key_provider=self._key_provider,
                    store=self._physical_store,
                    subject_uuid=metadata.subject_uuid,
                    consent_id=metadata.consent_record_id,
                    versions=stager_versions,
                    started_at_ns=started_at_ns,
                    upload_envelope=upload_envelope,
                    upload_credential=(
                        prepared.upload_credential if prepared is not None else None
                    ),
                    expected_stage_ids=gate.expected_stage_ids,
                ),
            )
            initialize(
                "session-stager",
                lambda: stager.freeze_versions(
                    {
                        key: value
                        for key, value in versions.items()
                        if key not in stager_versions
                    }
                ),
            )
            state = _LiveCaptureState(
                gate=gate,
                stager=stager,
                quality_gate=quality_gate,
                baseline_reference=reference,
                attempt_versions=versions,
                integrity_events=[],
                reconstructed_frames=[],
            )
            self._states[session_id] = state
            return state

    def _load_dynamic_defect_mask(self) -> DynamicDefectMask | None:
        loader = self._dynamic_defect_mask_loader
        if loader is None:
            return None
        mask = loader()
        if not isinstance(mask, DynamicDefectMask):
            raise TypeError("dynamic defect mask loader returned an invalid value")
        if mask.shape != (48, 64):
            raise ValueError("dynamic defect mask must use the DO-P4864 48x64 shape")
        return mask

    def _formal_upload_envelope(
        self,
        *,
        session_id: str,
        metadata: LiveSessionMetadata,
        protocol_profile: str,
        started_at_ns: int,
    ) -> FormalUploadEnvelope | None:
        formal_upload = self._formal_upload
        if formal_upload is None:
            return None
        if metadata.protocol is None:
            raise RuntimeError("formal upload requires the frozen protocol snapshot")
        subject = self._sessions.subject_upload_request(metadata.subject_uuid)
        consent = self._sessions.consent_upload_request(metadata.consent_record_id)
        config_snapshot = asdict(metadata.protocol)
        config_snapshot["stage_ids"] = list(metadata.protocol.stage_ids)
        return FormalUploadEnvelope(
            session_id=UUID(session_id),
            subject=subject,
            consent=consent,
            client_installation_id=UUID(formal_upload.client_installation_id),
            hardware_asset_id=UUID(formal_upload.hardware_asset_id),
            site_id=(
                None if formal_upload.site_id is None else UUID(formal_upload.site_id)
            ),
            test_protocol=TestProtocol(
                id=metadata.protocol.protocol_id,
                version=metadata.protocol.protocol_version,
            ),
            versions=SessionVersions(
                app=formal_upload.app_version,
                protocol_profile=protocol_profile,
                payload_schema=formal_upload.payload_schema,
                calibration=formal_upload.calibration_profile,
            ),
            config_snapshot=config_snapshot,
            started_at=datetime.fromtimestamp(started_at_ns / 1_000_000_000, UTC),
        )

    def _capture_connection(
        self,
        session_id: str,
        *,
        gate: StageRecordingGate,
        state: _LiveCaptureState,
        transport,
        parser,
    ) -> LiveHardwareSessionResult | None:
        attempt: StageAttemptSpool | None = None
        current_stage_id: str | None = None
        previous_frame: RawFrame | None = None
        last_valid_observed_ns: int | None = None
        pending_events: list[ProtocolIntegrityEvent] = []
        stage_integrity_events: list[AcquisitionIntegrityEvent] = []
        stage_reconstructed_frames: list[RawFrame] = []
        operation = "WAITING_FOR_STAGE"

        def reset_stage_continuity_state() -> None:
            nonlocal previous_frame, last_valid_observed_ns, pending_events
            previous_frame = None
            last_valid_observed_ns = None
            pending_events = []

        try:
            while True:
                snapshot = gate.snapshot()
                if snapshot.cancelled:
                    raise RetryableStageCaptureError("current stage capture was cancelled")
                active = (
                    snapshot.stage_id is not None
                    and not snapshot.stage_complete
                    and not snapshot.cancelled
                    and not snapshot.session_complete
                )
                if active and current_stage_id is None:
                    current_stage_id = snapshot.stage_id
                    last_valid_observed_ns = self._monotonic_ns()
                elif not active and current_stage_id is None:
                    reset_stage_continuity_state()

                operation = "READ"
                chunk = transport.read(self._read_size)
                now_ns = self._monotonic_ns()
                if not chunk:
                    if (
                        current_stage_id is not None
                        and last_valid_observed_ns is not None
                        and now_ns - last_valid_observed_ns
                        >= self._maximum_no_valid_signal_ns
                    ):
                        raise RetryableStageCaptureError(
                            "no valid decoded signal for five seconds"
                        )
                    continue
                if (
                    current_stage_id is not None
                    and last_valid_observed_ns is not None
                    and now_ns - last_valid_observed_ns
                    >= self._maximum_no_valid_signal_ns
                ):
                    raise RetryableStageCaptureError(
                        "no valid decoded signal for five seconds"
                    )

                operation = "DECODE"
                decoded = parser.feed(chunk)
                pending_events.extend(parser.take_integrity_events())
                if not decoded and current_stage_id is None:
                    pending_events = []
                for frame in decoded:
                    operation = "GATE"
                    decision = gate.observe(frame)
                    operation = "DISPLAY"
                    self._latest_frames.publish(frame)
                    if not decision.record:
                        if gate.snapshot().cancelled:
                            raise RetryableStageCaptureError(
                                "current stage capture was cancelled"
                            )
                        current_stage_id = None
                        reset_stage_continuity_state()
                        continue
                    if decision.stage_id is None:
                        raise RuntimeError("recorded frame is missing its stage identity")
                    if current_stage_id is None:
                        current_stage_id = decision.stage_id
                        last_valid_observed_ns = now_ns
                    if current_stage_id != decision.stage_id:
                        raise RuntimeError("recording gate changed stages mid-frame")
                    if attempt is None:
                        operation = "STAGE_SPOOL"
                        attempt = StageAttemptSpool(
                            self._spool_root,
                            session_id=session_id,
                            stage_id=decision.stage_id,
                            key_provider=self._key_provider,
                            versions=state.attempt_versions,
                        )
                    if previous_frame is not None and (
                        frame.host_monotonic_ns - previous_frame.host_monotonic_ns
                        >= self._maximum_no_valid_signal_ns
                    ):
                        raise RetryableStageCaptureError(
                            "no valid decoded signal for five seconds"
                        )
                    resolved, reconstructed = AcquisitionRunner._resolve_events_before_frame(
                        pending_events, previous_frame, frame
                    )
                    stage_integrity_events.extend(resolved)
                    stage_reconstructed_frames.extend(reconstructed)
                    pending_events = [
                        event
                        for event in pending_events
                        if event.valid_frames_before > frame.source_index
                    ]
                    try:
                        operation = "STAGE_APPEND"
                        attempt.append(frame)
                    except Exception as exc:
                        raise RetryableStageCaptureError(
                            "stage capture failed at STAGE_APPEND: "
                            f"{type(exc).__name__}: {exc}"
                        ) from exc
                    previous_frame = frame
                    last_valid_observed_ns = self._monotonic_ns()
                    if not decision.stage_complete:
                        continue
                    if decision.window is None:
                        raise RuntimeError("completed stage is missing its captured window")
                    operation = "STAGE_SEAL"
                    sealed_attempt = attempt.seal()
                    if not gate.begin_stage_commit(decision.window):
                        raise RetryableStageCaptureError(
                            "current stage was cancelled before durable merge"
                        )
                    operation = "STAGE_MERGE"
                    state.stager.append_verified_stage(
                        sealed_attempt, decision.window
                    )
                    gate.complete_stage_commit(decision.window)
                    # Only a merged attempt is redundant; keep it until then.
                    merged, attempt = attempt, None
                    try:
                        merged.discard(reason="sealed for final session merge")
                    except Exception:
                        # The stage is already merged; a leftover copy must
                        # not turn it into a retry the stager would refuse.
                        _LOGGER.exception("merged stage attempt could not be removed")
                    state.integrity_events.extend(stage_integrity_events)
                    state.reconstructed_frames.extend(stage_reconstructed_frames)
                    stage_integrity_events = []
                    stage_reconstructed_frames = []
                    current_stage_id = None
                    reset_stage_continuity_state()
                    if gate.snapshot().abandoned:
                        return self._archive_abandoned_capture(session_id, state)
                    if decision.session_complete:
                        operation = "FINALIZE"
                        return self._finalize_session(session_id, state)
                    return None
        except TransportDisconnected as exc:
            if gate.snapshot().abandoned:
                return self._archive_abandoned_capture(session_id, state, attempt=attempt)
            reason = f"transport disconnected: {exc}"
            self._discard_retryable_attempt(
                gate,
                attempt=attempt,
                current_stage_id=current_stage_id,
                reason=reason,
            )
            raise RetryableStageCaptureError(reason) from exc
        except RetryableStageCaptureError as exc:
            if gate.snapshot().abandoned:
                return self._archive_abandoned_capture(session_id, state, attempt=attempt)
            self._discard_retryable_attempt(
                gate,
                attempt=attempt,
                current_stage_id=current_stage_id,
                reason=str(exc),
            )
            raise
        except FinalSessionStorageError as exc:
            reason = f"non-retryable final-session storage failure: {exc}"
            if attempt is not None:
                self._retain_interrupted_attempt(attempt, reason=reason)
            gate.fail_session()
            try:
                state.stager.retain_poisoned()
            except Exception as retention_error:
                # The frames stay in staging; the next client start parks them.
                _LOGGER.exception("failed session could not be set aside")
                exc.add_note(
                    "captured stages were left in staging after "
                    f"{type(retention_error).__name__}"
                )
            with self._state_lock:
                self._states.pop(session_id, None)
            raise
        except Exception as exc:
            if gate.snapshot().abandoned:
                return self._archive_abandoned_capture(session_id, state, attempt=attempt)
            reason = (
                f"stage capture failed at {operation}: "
                f"{type(exc).__name__}: {exc}"
            )
            self._discard_retryable_attempt(
                gate,
                attempt=attempt,
                current_stage_id=current_stage_id,
                reason=reason,
            )
            raise RetryableStageCaptureError(reason) from exc

    def _archive_abandoned_capture(
        self, session_id: str, state: _LiveCaptureState,
        *, attempt: StageAttemptSpool | None = None,
    ) -> LiveHardwareSessionResult:
        diagnostic: dict[str, object] = {}
        complete_frame_count = sum(window.frame_count for window in state.stager.stage_windows)
        partial_frame_count = 0
        if attempt is not None and attempt.has_frames:
            partial = attempt.seal()
            for frame in partial.frames:
                state.stager.append(frame)
            partial_frame_count = len(partial.frames)
            diagnostic["partial_stage"] = {
                "stage_id": partial.stage_id,
                "frame_count": partial_frame_count,
                "first_monotonic_ns": partial.frames[0].host_monotonic_ns,
                "last_monotonic_ns": partial.frames[-1].host_monotonic_ns,
            }
        reason = "operator stopped acquisition"
        result = self._preserve_final_session_failure(
            session_id,
            state,
            AcquisitionResult(
                session_id=session_id,
                outcome=AcquisitionOutcome.INCOMPLETE,
                frames_stored=complete_frame_count + partial_frame_count,
                reason=reason,
            ),
            reason=reason,
            ui_failure=processing_failed(),
            diagnostic=diagnostic,
            local_quality_outcome=ValidityStatus.INCOMPLETE,
        )
        if attempt is not None and result.original_frames_preserved:
            attempt.discard(reason="archived as an incomplete capture")
        return result

    @staticmethod
    def _discard_retryable_attempt(
        gate: StageRecordingGate,
        *,
        attempt: StageAttemptSpool | None,
        current_stage_id: str | None,
        reason: str,
    ) -> None:
        if attempt is not None:
            LivePhysicalCapture._retain_interrupted_attempt(attempt, reason=reason)
        if current_stage_id is not None:
            gate.cancel_current_stage()

    @staticmethod
    def _retain_interrupted_attempt(
        attempt: StageAttemptSpool, *, reason: str
    ) -> None:
        try:
            attempt.retain_interrupted(reason=reason)
        except Exception:
            # Whatever could not be archived stays in the attempt directory;
            # nothing removes it, and the capture error must still surface.
            _LOGGER.exception("interrupted stage attempt could not be archived")

    def _finalize_session(
        self, session_id: str, state: _LiveCaptureState
    ) -> LiveHardwareSessionResult:
        acquisition = AcquisitionResult(
            session_id=session_id,
            outcome=AcquisitionOutcome.COMPLETED,
            frames_stored=sum(
                window.frame_count for window in state.stager.stage_windows
            ),
            integrity_events=tuple(state.integrity_events),
            reconstructed_frames=tuple(state.reconstructed_frames),
        )
        try:
            raw_segments = state.stager.staged_segment_frames()
            raw_frames = tuple(frame for segment in raw_segments for frame in segment)
            processing_frames = tuple(
                sorted(
                    (*raw_frames, *state.reconstructed_frames),
                    key=lambda frame: frame.host_monotonic_ns,
                )
            )
        except Exception as exc:
            return self._preserve_final_session_failure(
                session_id,
                state,
                acquisition,
                reason=f"staged session read failed: {type(exc).__name__}",
                ui_failure=processing_failed(),
            )
        try:
            decision = state.quality_gate.evaluate(
                session_id=session_id, frames=processing_frames
            )
        except Exception as exc:
            return self._preserve_final_session_failure(
                session_id,
                state,
                acquisition,
                reason=f"hardware quality evaluation failed: {type(exc).__name__}",
                ui_failure=processing_failed(),
            )
        decision_value = getattr(decision.validity, "value", decision.validity)
        reason_codes = tuple(getattr(decision, "reasons", ()))
        reason = "; ".join(reason_codes) or None
        if decision_value == SessionValidity.INVALID.value:
            return self._preserve_final_session_failure(
                session_id,
                state,
                acquisition,
                reason=reason or "hardware quality gate failed",
                ui_failure=from_quality_reasons(reason_codes, fallback_reason=reason),
                diagnostic={
                    "reason_codes": reason_codes,
                    "failure": getattr(decision, "failure_diagnostic", None) or {},
                },
            )
        try:
            physical_session = getattr(decision, "physical_session", None)
            if physical_session is not None:
                processing_metadata = dict(
                    getattr(decision, "processing_metadata", None) or {}
                )
                processing_metadata["communication_integrity"] = {
                    "policy_version": "do-p4864-valid-signal-continuity/1",
                    "maximum_no_valid_signal_ns": self._maximum_no_valid_signal_ns,
                    "reconstructed_frame_count": len(
                        state.reconstructed_frames
                    ),
                    "events": [
                        {
                            "event_index": event.event_index,
                            "failure_kind": event.failure_kind,
                            "invalid_frame_count": event.invalid_frame_count,
                            "discarded_bytes": event.discarded_bytes,
                            "preceding_source_index": event.preceding_source_index,
                            "following_source_index": event.following_source_index,
                            "valid_signal_gap_ns": event.valid_signal_gap_ns,
                            "reconstructed_frame_count": event.reconstructed_frame_count,
                            "resolution": event.resolution,
                        }
                        for event in state.integrity_events
                    ],
                }
                state.stager.stage_derived_observation(
                    physical_session, processing_metadata=processing_metadata
                )
            ended_at_ns = self._wall_time_ns()
            if self._integration_raw_archive:
                state.stager.commit_awaiting_local_decision(ended_at_ns=ended_at_ns)
            else:
                state.stager.commit_valid(ended_at_ns=ended_at_ns)
        except Exception as exc:
            return self._preserve_final_session_failure(
                session_id,
                state,
                acquisition,
                reason=f"valid-session finalization failed: {type(exc).__name__}",
                ui_failure=finalization_failed(),
            )
        with self._state_lock:
            self._states.pop(session_id, None)
        return LiveHardwareSessionResult(
            acquisition,
            SessionValidity.VALID,
            None,
            True,
            None,
            state.stager.stage_windows,
            awaiting_local_decision=self._integration_raw_archive,
        )

    def _preserve_final_session_failure(
        self,
        session_id: str,
        state: _LiveCaptureState,
        acquisition: AcquisitionResult,
        *,
        reason: str,
        ui_failure,
        diagnostic: dict[str, object] | None = None,
        local_quality_outcome: ValidityStatus = ValidityStatus.INVALID,
    ) -> LiveHardwareSessionResult:
        ended_at_ns = self._wall_time_ns()
        diagnostic = {
            "reason_codes": (reason,),
            "hardware_failure_code": ui_failure.code.value,
            **(diagnostic or {}),
        }
        original_frames_preserved = False
        try:
            if self._formal_upload is None or not self._integration_raw_archive:
                state.stager.preserve_quality_failure(
                    ended_at_ns=ended_at_ns, diagnostic=diagnostic,
                )
            else:
                try:
                    state.stager.archive_nonvalid(
                        ended_at_ns=ended_at_ns, diagnostic=diagnostic,
                        local_quality_outcome=local_quality_outcome,
                    )
                except Exception as upload_registration_error:
                    state.stager.preserve_quality_failure(
                        ended_at_ns=ended_at_ns, diagnostic=diagnostic,
                    )
                    reason = (
                        f"{reason}; upload registration failed: "
                        f"{type(upload_registration_error).__name__}"
                    )
            original_frames_preserved = True
        except Exception as preservation_error:
            reason = (
                f"{reason}; raw capture preservation failed: "
                f"{type(preservation_error).__name__}"
            )
        with self._state_lock:
            self._states.pop(session_id, None)
        return LiveHardwareSessionResult(
            acquisition,
            SessionValidity.INVALID,
            reason,
            False,
            ui_failure,
            state.stager.stage_windows,
            original_frames_preserved=original_frames_preserved,
        )


class LivePhysicalProcessor:
    """Generate a local BASIC report only after explicit four-stage attestation."""

    def __init__(
        self,
        *,
        sessions: InstitutionLiveSessions,
        physical_store: StateStore,
        key_provider: KeyProvider,
        spool_root: Path,
        reports: InstitutionLocalStore,
        stage_seconds: int = 20,
    ) -> None:
        self._sessions = sessions
        self._physical_store = physical_store
        self._key_provider = key_provider
        self._spool_root = spool_root
        self._reports = reports
        self._stage_seconds = stage_seconds
        self._attestations: dict[str, LiveAnalysisInputs] = {}

    def record_attestations(
        self,
        session_id: str,
        completed: tuple[bool, ...],
        *,
        captured_windows: tuple[CapturedStageWindow, ...] = (),
    ) -> None:
        if len(completed) != 4:
            raise ValueError("all four live stages require an operator attestation")
        plan = static_balance_stage_plan(stage_seconds=self._stage_seconds)
        if captured_windows:
            captured_windows = validate_captured_stage_windows(
                captured_windows,
                expected_stage_ids=tuple(stage.stage_id.value for stage in plan),
                minimum_duration_s=self._stage_seconds,
            )
        self._attestations[session_id] = LiveAnalysisInputs(completed, captured_windows)

    def process(self, session_id: str) -> ProcessingOutcome:
        saved = self._reports.load_basic_report_for_session(session_id)
        if saved is not None:
            return ProcessingOutcome(ProcessingStatus.BASIC_READY, None, saved)
        inputs = self._attestations.get(session_id)
        if (
            inputs is None
            or len(inputs.completed) != 4
            or len(inputs.captured_windows) != 4
        ):
            return ProcessingOutcome(ProcessingStatus.RETRY_REQUIRED, None, None)
        plan = static_balance_stage_plan(stage_seconds=self._stage_seconds)
        try:
            captured_windows = validate_captured_stage_windows(
                inputs.captured_windows,
                expected_stage_ids=tuple(stage.stage_id.value for stage in plan),
                minimum_duration_s=self._stage_seconds,
            )
        except ValueError:
            return ProcessingOutcome(ProcessingStatus.RETRY_REQUIRED, None, None)
        context = build_operator_attested_protocol(
            session_id=session_id,
            stage_seconds=self._stage_seconds,
            attestations=operator_attestations_from_completion_flags(
                plan, inputs.completed
            ),
            captured_windows=captured_windows,
        )
        if not is_basic_report_eligible(context):
            return ProcessingOutcome(ProcessingStatus.RETRY_REQUIRED, None, None)
        metadata = self._sessions.metadata(session_id)
        outcome = process_committed_physical_session(
            self._spool_root,
            session_id=session_id,
            store=self._physical_store,
            key_provider=self._key_provider,
            protocol_context=context,
            delivered_frame_counts=tuple(
                window.frame_count for window in captured_windows
            ),
            parameters=FeatureParameters(version="physical-features/institution-live-ui/1"),
            report_id=f"basic-{uuid4().hex[:12]}",
            report_version=1,
            analysis_result_id=f"local-{uuid4().hex[:12]}",
            subject_display_id=f"匿名 {metadata.subject_uuid[-6:]}",
            captured_at=metadata.captured_at,
            generated_at=datetime.now(UTC),
        )
        if outcome.result.quality_status is not LocalQualityStatus.VALID:
            if outcome.report is not None:
                raise RuntimeError("degraded local analysis cannot carry a report")
            return ProcessingOutcome(ProcessingStatus.RETRY_REQUIRED, None, None)
        if outcome.report is None:
            raise RuntimeError("valid local analysis requires a report")
        self._reports.save_report(outcome.report)
        return ProcessingOutcome(ProcessingStatus.BASIC_READY, None, outcome.report)
