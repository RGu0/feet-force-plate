"""Durable client upload queue for immutable valid-session handoffs."""

from __future__ import annotations

from dataclasses import dataclass, field
import base64
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Protocol
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import ValidationError
from techflex_cloud_foundation import RetryPolicy, SecureTransport

from client.cloud.foundation_compat import foundation_verify

from client.spool.segments import SegmentIntegrityError, read_segment
from client.spool.state_store import (
    KeyProvider,
    KeyProviderUnavailable,
    StateStore,
    SyncHandoff,
)
from techflex_cloud_foundation.contracts.client_sync import (
    FormalUploadEnvelope,
    canonical_sha256,
    encode_segment_metadata,
)
from techflex_cloud_foundation.contracts.capture_grants import SessionAuthorization
from techflex_cloud_foundation.contracts.cloud import (
    ConsentCreateRequest,
    ConsentResponse,
    ErrorResponse,
    IngestStatus,
    ManifestCompletionResponse,
    ManifestSegment,
    SegmentAcknowledgement,
    SegmentListResponse,
    SegmentMetadata,
    SegmentReceiptStatus,
    SessionCreateRequest,
    SessionCreateResponse,
    SessionManifest,
    SessionStatusResponse,
    SessionVersions,
    SubjectCreateRequest,
    SubjectResolveRequest,
    SubjectSummary,
    TestProtocol,
    ValidityStatus,
)
from techflex_cloud_foundation.contracts.identity_recovery import (
    RecoveryCaseCreateRequest, RecoveryCaseSummary,
    RecoveryRegistrationRequest, RecoveryRegistrationResult,
)


_SAFE_ERROR_CODE = re.compile(r"^E-[A-Z]{3}-[0-9]{3}$")
_UPLOAD_RETRY_POLICY = RetryPolicy(
    base_delay=timedelta(seconds=5),
    cap_delay=timedelta(seconds=900),
)


def upload_retry_delay_seconds(
    attempt_count: int, *, retry_after_seconds: float | None,
) -> float:
    """Use Foundation's shared upload retry rule for raw and report handoffs."""

    # A fixed origin avoids a lossy datetime round trip for the stored ns clock.
    origin = datetime(1970, 1, 1, tzinfo=UTC)
    next_attempt = _UPLOAD_RETRY_POLICY.next_attempt_at(
        now=origin,
        attempt_count=attempt_count,
        retry_after=(
            timedelta(seconds=retry_after_seconds)
            if retry_after_seconds is not None
            else None
        ),
    )
    return (next_attempt - origin).total_seconds()


class UploadError(RuntimeError):
    """Safe upload failure carrying only a diagnostic code and generic message."""

    def __init__(self, message: str, *, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


class UploadRetryable(UploadError):
    """A transport or temporary service failure that keeps the handoff retryable."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
        error_code: str = "E-SYN-001",
    ) -> None:
        if retry_after_seconds is not None and retry_after_seconds < 0:
            raise ValueError("retry_after_seconds cannot be negative")
        super().__init__(message, error_code=error_code)
        self.retry_after_seconds = retry_after_seconds


class UploadAuthenticationRequired(UploadError):
    """The current access token must be refreshed before one safe retry."""

    def __init__(self, message: str, *, error_code: str = "E-AUT-001") -> None:
        super().__init__(message, error_code=error_code)


class UploadConflict(UploadError):
    """A non-retryable immutable server/local disagreement."""

    def __init__(self, message: str, *, error_code: str = "E-SYN-409") -> None:
        super().__init__(message, error_code=error_code)


class UploadBlocked(UploadError):
    """A non-retryable contract or authorization rejection."""

    def __init__(self, message: str, *, error_code: str = "E-SYN-400") -> None:
        super().__init__(message, error_code=error_code)


class UploadCycleOutcome(StrEnum):
    IDLE = "IDLE"
    CONFIRMED = "CONFIRMED"
    DEFERRED = "DEFERRED"
    CONFLICT = "CONFLICT"
    BLOCKED = "BLOCKED"


class UploadTokenProvider(Protocol):
    def current_access_token(self) -> str: ...

    def refresh(self) -> object: ...


class IngestionClient(Protocol):
    def create_recovery_case(
        self, access_token: str, request: RecoveryCaseCreateRequest, idempotency_key: str,
    ) -> RecoveryCaseSummary: ...

    def get_recovery_case(self, access_token: str, case_id: UUID) -> RecoveryCaseSummary: ...

    def register_recovery(
        self, access_token: str, case_id: UUID,
        request: RecoveryRegistrationRequest, idempotency_key: str,
        authorization: SessionAuthorization | None = None,
    ) -> RecoveryRegistrationResult: ...

    def get_status(
        self, access_token: str, session_id: UUID
    ) -> SessionStatusResponse | None: ...

    def create_subject(
        self,
        access_token: str,
        request: SubjectCreateRequest,
        idempotency_key: str,
    ) -> SubjectSummary: ...

    def resolve_subject(
        self, access_token: str, request: SubjectResolveRequest
    ) -> SubjectSummary | None: ...

    def create_consent(
        self,
        access_token: str,
        request: ConsentCreateRequest,
        idempotency_key: str,
    ) -> ConsentResponse: ...

    def create_session(
        self, access_token: str, request: SessionCreateRequest, idempotency_key: str,
        authorization: SessionAuthorization | None = None,
    ) -> SessionCreateResponse: ...

    def list_segments(
        self, access_token: str, session_id: UUID
    ) -> SegmentListResponse: ...

    def put_segment(
        self,
        access_token: str,
        session_id: UUID,
        metadata: SegmentMetadata,
        payload: bytes,
    ) -> SegmentAcknowledgement: ...

    def complete_session(
        self,
        access_token: str,
        session_id: UUID,
        manifest: SessionManifest,
        idempotency_key: str,
    ) -> ManifestCompletionResponse: ...


@dataclass(frozen=True, slots=True)
class SessionUploadContext:
    """Legacy construction contract retained until packaged composition migrates."""

    site_id: UUID | None
    terminal_id: UUID
    device_id: UUID
    test_protocol: TestProtocol
    app_version: str
    protocol_profile: str
    payload_schema: str
    calibration: str
    config_snapshot: dict[str, Any] = field(default_factory=dict)

    def request_for(self, handoff: SyncHandoff) -> SessionCreateRequest:
        if handoff.consent_id is None:
            raise UploadConflict("valid upload handoff has no consent reference")
        try:
            session_id = UUID(handoff.session_id)
            subject_uuid = UUID(handoff.subject_uuid)
            consent_id = UUID(handoff.consent_id)
        except ValueError as exc:
            raise UploadConflict("upload handoff identifiers are not UUIDs") from exc
        return SessionCreateRequest(
            session_id=session_id,
            subject_uuid=subject_uuid,
            consent_record_id=consent_id,
            site_id=self.site_id,
            terminal_id=self.terminal_id,
            client_installation_id=self.terminal_id,
            device_id=self.device_id,
            test_protocol=self.test_protocol,
            versions=SessionVersions(
                app=self.app_version,
                protocol_profile=self.protocol_profile,
                payload_schema=self.payload_schema,
                calibration=self.calibration,
            ),
            started_at=datetime.fromtimestamp(
                handoff.started_at_ns / 1_000_000_000, UTC
            ),
            config_snapshot=self.config_snapshot,
        )


def subject_key(envelope: FormalUploadEnvelope) -> str:
    return f"subject:{canonical_sha256(envelope.subject)}"


def consent_key(envelope: FormalUploadEnvelope) -> str:
    return f"consent:{canonical_sha256(envelope.consent)}"


def session_key(envelope: FormalUploadEnvelope) -> str:
    return f"session:{canonical_sha256(envelope.session_request())}"


def completion_key(manifest: SessionManifest) -> str:
    return f"complete:{canonical_sha256(manifest)}"


class PersistentUploadQueue:
    """Uploads one SQLite-leased handoff without ever deleting local raw bytes."""

    def __init__(
        self,
        store: StateStore,
        repository_root: str | Path,
        key_provider: KeyProvider,
        client: IngestionClient,
        *,
        now_ns=time.time_ns,
    ) -> None:
        self._store = store
        self._root = Path(repository_root).resolve()
        self._keys = key_provider
        self._client = client
        self._now_ns = now_ns

    def upload_next(
        self, token_provider: UploadTokenProvider
    ) -> UploadCycleOutcome:
        handoff = self._store.lease_sync_handoff(now_ns=self._now_ns())
        if handoff is None:
            return UploadCycleOutcome.IDLE
        try:
            access_token = token_provider.current_access_token()
        except Exception:
            return self._defer(
                handoff,
                UploadRetryable(
                    "upload authentication is temporarily unavailable",
                    error_code="E-AUT-001",
                ),
            )
        try:
            return self._upload_handoff(handoff, access_token)
        except UploadAuthenticationRequired:
            try:
                token_provider.refresh()
                access_token = token_provider.current_access_token()
            except Exception:
                return self._defer(
                    handoff,
                    UploadRetryable(
                        "upload authentication refresh failed",
                        error_code="E-AUT-001",
                    ),
                )
            try:
                return self._upload_handoff(handoff, access_token)
            except UploadAuthenticationRequired:
                return self._defer(
                    handoff,
                    UploadRetryable(
                        "upload authentication remains unavailable",
                        error_code="E-AUT-001",
                    ),
                )
            except UploadError as exc:
                return self._transition_failure(handoff, exc)
            except Exception:
                return self._block_unexpected(handoff)
        except UploadError as exc:
            return self._transition_failure(handoff, exc)
        except Exception:
            return self._block_unexpected(handoff)

    def _upload_handoff(
        self, handoff: SyncHandoff, access_token: str
    ) -> UploadCycleOutcome:
        try:
            envelope = self._store.sync_handoff_envelope(handoff.session_id)
            recovery = self._store.subject_recovery_authorization(handoff.session_id)
            migration_binding = self._store.legacy_migration_binding(handoff.session_id)
        except KeyProviderUnavailable as exc:
            raise UploadRetryable(
                "local upload key is temporarily unavailable",
                error_code="E-SYN-503",
            ) from exc
        except Exception as exc:
            raise UploadConflict("formal upload envelope is unavailable") from exc

        try:
            credential = self._store.sync_handoff_credential(handoff.session_id)
            local = self._local_segments(
                handoff, envelope, require_manifest=credential is not None
            )
        except KeyProviderUnavailable as exc:
            raise UploadRetryable(
                "local upload key is temporarily unavailable", error_code="E-SYN-503"
            ) from exc
        manifest = self._manifest_for(handoff, local)
        digest = canonical_sha256(manifest)
        try:
            self._store.record_expected_cloud_manifest_sha256(handoff.session_id, digest)
        except ValueError as exc:
            raise UploadConflict("immutable cloud manifest changed") from exc
        session_request = envelope.session_request()
        if recovery is not None:
            if (
                recovery.schema_version != "subject-recovery/2"
                or recovery.case_id is None or recovery.receipt_id is None
                or recovery.original_envelope_sha256 != canonical_sha256(envelope)
                or recovery.session_id != envelope.session_id
                or recovery.original_subject_uuid != envelope.subject.subject_uuid
            ):
                raise UploadBlocked("recovery lacks a server-issued match receipt")
            consent = recovery.replacement_consent
            session_request = session_request.model_copy(update={
                "subject_uuid": recovery.cloud_subject_uuid,
                "consent_record_id": consent.consent_record_id,
            })
        if migration_binding is not None:
            expected_consent = recovery.replacement_consent if recovery is not None else envelope.consent
            if (
                migration_binding.session_id != envelope.session_id
                or migration_binding.original_envelope_sha256 != canonical_sha256(envelope)
                or migration_binding.reconciliation_case_id != (recovery.case_id if recovery else None)
                or migration_binding.original_subject_uuid != envelope.subject.subject_uuid
                or migration_binding.final_subject_uuid != session_request.subject_uuid
                or migration_binding.final_consent_id != session_request.consent_record_id
                or migration_binding.final_consent_sha256 != canonical_sha256(expected_consent)
                or migration_binding.request_sha256 != canonical_sha256(session_request)
                or migration_binding.manifest_sha256 != digest
            ):
                raise UploadBlocked("legacy migration approval no longer matches this handoff", error_code="E-SYN-428")
            credential = migration_binding.permit
        authorization = (
            SessionAuthorization(**credential.model_dump(), manifest_sha256=digest)
            if credential is not None else None
        )
        if recovery is not None:
            try:
                registration = self._client.register_recovery(
                    access_token, recovery.case_id,
                    RecoveryRegistrationRequest(
                        receipt_id=recovery.receipt_id,
                        original_subject_uuid=recovery.original_subject_uuid,
                        original_envelope_sha256=recovery.original_envelope_sha256,
                        consent=consent, session=session_request,
                    ),
                    f"recovery:{recovery.case_id}:{recovery.original_envelope_sha256}",
                    authorization=authorization,
                )
            except UploadConflict as exc:
                # The server first checks idempotent replay. A 409 here means
                # there is no committed registration to resume. Keep raw data
                # blocked and require a new platform comparison/receipt.
                raise UploadBlocked(
                    "recovery receipt was rejected; new verification is required",
                    error_code="E-AUT-403",
                ) from exc
            except UploadBlocked as exc:
                if authorization is None and exc.error_code == "E-AUT-403":
                    raise UploadBlocked(
                        "legacy session requires manual migration approval",
                        error_code="E-SYN-428",
                    ) from exc
                raise
            if (
                registration.case_id != recovery.case_id
                or registration.receipt_id != recovery.receipt_id
                or registration.session_id != envelope.session_id
                or registration.consent_record_id != consent.consent_record_id
            ):
                raise UploadConflict("cloud recovery registration does not match local authorization")

        status = self._client.get_status(access_token, envelope.session_id)
        if status is not None:
            self._require_status_session(status, envelope.session_id)
            if status.ingest_status is IngestStatus.INGESTED:
                self._require_matching_quality(status, handoff.local_quality_outcome)
                return self._confirm(handoff)
            self._require_continuable(status, handoff.local_quality_outcome)

        if recovery is None:
            subject = self._client.create_subject(
                access_token, envelope.subject, subject_key(envelope),
            )
            if subject.subject_uuid != envelope.subject.subject_uuid:
                raise UploadConflict(
                    "cloud subject differs from the immutable local consent subject",
                    error_code="E-SUB-409",
                )
            consent = envelope.consent
            consent_response = self._client.create_consent(
                access_token, consent, f"consent:{canonical_sha256(consent)}",
            )
            if (
                consent_response.consent_record_id != consent.consent_record_id
                or consent_response.subject_uuid != consent.subject_uuid
                or consent_response.policy_version != consent.policy_version
                or consent_response.revoked_at is not None
            ):
                raise UploadConflict("cloud consent does not match upload authorization")
            try:
                self._client.create_session(
                    access_token, session_request,
                    f"session:{canonical_sha256(session_request)}",
                    **({"authorization": authorization} if authorization is not None else {}),
                )
            except UploadBlocked as exc:
                if status is None and credential is None and exc.error_code == "E-AUT-403":
                    raise UploadBlocked(
                        "legacy session requires manual migration approval",
                        error_code="E-SYN-428",
                    ) from exc
                raise
        remote = self._client.list_segments(access_token, envelope.session_id)
        self._require_segment_list(remote, envelope.session_id, local)
        remote_by_index = {item.index: item.sha256 for item in remote.received}
        if set(remote_by_index) - set(local):
            raise UploadConflict("server has a segment outside the local manifest")
        for index, segment in local.items():
            accepted = remote_by_index.get(index)
            if accepted is not None:
                if accepted != segment.metadata.sha256:
                    raise UploadConflict(
                        "server segment digest differs from local immutable file"
                    )
                continue
            acknowledgement = self._client.put_segment(
                access_token,
                envelope.session_id,
                segment.metadata,
                segment.payload,
            )
            self._require_acknowledgement(
                acknowledgement,
                session_id=envelope.session_id,
                segment=segment.metadata,
            )

        trace = {}
        if (isinstance(self._client, HttpIngestionClient)
                and self._client.rollback_target and handoff.operation_id is not None
                and handoff.local_quality_outcome in (ValidityStatus.INVALID, ValidityStatus.INCOMPLETE)):
            trace["attempt"] = (handoff.operation_id, handoff.attempt_count)
        completion = self._client.complete_session(
            access_token,
            envelope.session_id,
            manifest,
            completion_key(manifest),
            **trace,
        )
        self._require_completion(
            completion,
            session_id=envelope.session_id,
            manifest_sha256=canonical_sha256(manifest),
        )
        final_status = self._client.get_status(access_token, envelope.session_id)
        if final_status is None:
            raise UploadRetryable("server status is not yet available")
        self._require_status_session(final_status, envelope.session_id)
        if final_status.ingest_status is not IngestStatus.INGESTED:
            self._require_continuable(final_status, handoff.local_quality_outcome)
            raise UploadRetryable(
                "server has not completed manifest ingestion",
                retry_after_seconds=final_status.retry_after_seconds,
            )
        self._require_matching_quality(final_status, handoff.local_quality_outcome)
        return self._confirm(handoff)

    @staticmethod
    def _manifest_for(handoff: SyncHandoff, local: dict[int, _LocalSegment]) -> SessionManifest:
        return SessionManifest(
            segment_count=len(local),
            total_frames=sum(item.metadata.frame_count for item in local.values()),
            total_bytes=sum(item.metadata.size_bytes for item in local.values()),
            segments=tuple(
                ManifestSegment(index=index, sha256=item.metadata.sha256,
                                size_bytes=item.metadata.size_bytes,
                                frame_count=item.metadata.frame_count)
                for index, item in sorted(local.items())
            ),
            ended_at=datetime.fromtimestamp(handoff.ended_at_ns / 1_000_000_000, UTC),
            local_quality_outcome=handoff.local_quality_outcome,
        )

    def _confirm(self, handoff: SyncHandoff) -> UploadCycleOutcome:
        now_ns = self._now_ns()
        self._store.mark_cloud_confirmed(handoff.session_id, confirmed_at_ns=now_ns)
        self._store.record_successful_online(now_ns)
        return UploadCycleOutcome.CONFIRMED

    @staticmethod
    def _require_matching_quality(
        status: SessionStatusResponse, expected: ValidityStatus,
    ) -> None:
        if status.validity_status is not expected:
            raise UploadConflict("ingested session quality differs from local capture")

    @staticmethod
    def _require_status_session(
        status: SessionStatusResponse, session_id: UUID
    ) -> None:
        if status.session_id != session_id:
            raise UploadConflict("server status belongs to another session")

    @staticmethod
    def _require_segment_list(
        response: SegmentListResponse,
        session_id: UUID,
        local: dict[int, _LocalSegment],
    ) -> None:
        if response.session_id != session_id:
            raise UploadConflict("server segment list belongs to another session")
        received_indices: set[int] = set()
        for receipt in response.received:
            if receipt.index in received_indices or receipt.index not in local:
                raise UploadConflict("server segment list has an invalid received index")
            if receipt.status is not SegmentReceiptStatus.ACKNOWLEDGED:
                raise UploadConflict("server segment list has a non-acknowledged receipt")
            received_indices.add(receipt.index)
        missing_indices = set(response.missing)
        if (
            len(missing_indices) != len(response.missing)
            or not missing_indices.issubset(local)
            or received_indices & missing_indices
        ):
            raise UploadConflict("server segment list has an invalid missing index")

    @staticmethod
    def _require_acknowledgement(
        acknowledgement: SegmentAcknowledgement,
        *,
        session_id: UUID,
        segment: SegmentMetadata,
    ) -> None:
        if acknowledgement.session_id != session_id:
            raise UploadConflict("server segment acknowledgement belongs to another session")
        if acknowledgement.index != segment.segment_index:
            raise UploadConflict("server acknowledged another segment index")
        if acknowledgement.status is not SegmentReceiptStatus.ACKNOWLEDGED:
            raise UploadConflict("server did not acknowledge the immutable segment")
        if acknowledgement.sha256 != segment.sha256:
            raise UploadConflict(
                "server acknowledgement digest differs from local immutable file"
            )

    @staticmethod
    def _require_completion(
        completion: ManifestCompletionResponse,
        *,
        session_id: UUID,
        manifest_sha256: str,
    ) -> None:
        if completion.session_id != session_id:
            raise UploadConflict("server completion belongs to another session")
        if completion.manifest_sha256 != manifest_sha256:
            raise UploadConflict("server completed a different immutable manifest")
        if completion.ingest_status is not IngestStatus.INGESTED:
            raise UploadConflict("server completion has an unexpected ingest status")

    @staticmethod
    def _require_continuable(
        status: SessionStatusResponse, expected: ValidityStatus,
    ) -> None:
        if status.ingest_status in {IngestStatus.CONFLICT, IngestStatus.QUARANTINED}:
            raise UploadConflict("server session is not continuable")
        if status.validity_status in {
            ValidityStatus.INVALID,
            ValidityStatus.INCOMPLETE,
            ValidityStatus.FAILED,
        } and status.validity_status is not expected:
            raise UploadConflict("server validity conflicts with local capture")

    def _transition_failure(
        self, handoff: SyncHandoff, exc: UploadError
    ) -> UploadCycleOutcome:
        if isinstance(exc, UploadRetryable):
            return self._defer(handoff, exc)
        if isinstance(exc, UploadConflict):
            self._store.mark_sync_handoff_conflict(
                handoff.session_id, error_code=exc.error_code
            )
            return UploadCycleOutcome.CONFLICT
        if isinstance(exc, UploadBlocked):
            self._store.mark_sync_handoff_blocked(
                handoff.session_id,
                error_code=exc.error_code,
            )
            return UploadCycleOutcome.BLOCKED
        return self._block_unexpected(handoff)

    def _defer(
        self, handoff: SyncHandoff, exc: UploadRetryable
    ) -> UploadCycleOutcome:
        delay_seconds = self._retry_delay_seconds(
            handoff.attempt_count,
            retry_after_seconds=exc.retry_after_seconds,
        )
        self._store.defer_sync_handoff(
            handoff.session_id,
            error_code=exc.error_code,
            next_attempt_at_ns=self._now_ns() + int(delay_seconds * 1_000_000_000),
        )
        return UploadCycleOutcome.DEFERRED

    def _retry_delay_seconds(
        self,
        attempt_count: int,
        *,
        retry_after_seconds: float | None,
    ) -> float:
        return upload_retry_delay_seconds(
            attempt_count, retry_after_seconds=retry_after_seconds,
        )

    def _block_unexpected(self, handoff: SyncHandoff) -> UploadCycleOutcome:
        self._store.mark_sync_handoff_blocked(
            handoff.session_id,
            error_code="E-SYN-500",
        )
        return UploadCycleOutcome.BLOCKED

    def _local_segments(
        self,
        handoff: SyncHandoff,
        envelope: FormalUploadEnvelope,
        *,
        require_manifest: bool = False,
    ) -> dict[int, _LocalSegment]:
        local: dict[int, _LocalSegment] = {}
        # The promoted-file manifest binds original ciphertext before the first
        # cloud digest is frozen. Its digest is distinct from the cloud manifest.
        promoted_segments = None
        manifest_path = self._root / "sessions" / handoff.session_id / "manifest.json"
        if require_manifest and not manifest_path.is_file():
            raise UploadConflict("promoted manifest is unavailable")
        if manifest_path.exists():
            try:
                promoted = json.loads(manifest_path.read_bytes())
                recorded_digest = promoted.pop("manifest_sha256")
                digest = hashlib.sha256(json.dumps(promoted, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                if recorded_digest != handoff.manifest_sha256 or digest != recorded_digest:
                    raise ValueError("promoted manifest digest mismatch")
                promoted_segments = {item["segment_id"]: item["ciphertext_sha256"] for item in promoted["segments"]}
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise UploadConflict("promoted manifest integrity verification failed") from exc
        try:
            records = self._store.sync_handoff_segments(handoff.session_id)
        except KeyError as exc:
            raise UploadConflict("valid handoff has no local segments") from exc
        for record in records:
            path = (self._root / record.relative_path).resolve()
            if path != self._root and self._root not in path.parents:
                raise UploadConflict("sealed segment path escapes the local repository")
            try:
                payload = path.read_bytes()
            except OSError as exc:
                raise UploadConflict("sealed segment file is unavailable") from exc
            if len(payload) != record.byte_count:
                raise UploadConflict("sealed segment length differs from SQLite record")
            try:
                restored = read_segment(path, self._keys)
            except (OSError, SegmentIntegrityError) as exc:
                raise UploadConflict("sealed segment integrity verification failed") from exc
            try:
                same_session = UUID(restored.session_id) == UUID(handoff.session_id)
            except ValueError:
                same_session = False
            if not same_session or restored.segment_index in local:
                raise UploadConflict(
                    "sealed segments do not form one unambiguous session"
                )
            if restored.segment_id != record.segment_id or (
                promoted_segments is not None
                and promoted_segments.get(record.segment_id) != restored.ciphertext_sha256
            ):
                raise UploadConflict("sealed segment differs from promoted manifest")
            if (
                restored.versions.get("payload_schema")
                != envelope.versions.payload_schema
            ):
                raise UploadConflict(
                    "sealed segment payload schema differs from upload envelope"
                )
            metadata = SegmentMetadata(
                segment_index=restored.segment_index,
                start_frame_index=restored.frames[0].source_index,
                frame_count=len(restored.frames),
                start_monotonic_ns=restored.frames[0].host_monotonic_ns,
                end_monotonic_ns=restored.frames[-1].host_monotonic_ns,
                compression="none",
                cipher="aes-256-gcm",
                size_bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                payload_schema_version=envelope.versions.payload_schema,
            )
            local[metadata.segment_index] = _LocalSegment(metadata, payload)
        if sorted(local) != list(range(len(local))):
            raise UploadConflict("local segments are not contiguous from index zero")
        if promoted_segments is not None and len(promoted_segments) != len(local):
            raise UploadConflict("promoted manifest segment count differs")
        return local


@dataclass(frozen=True, slots=True)
class _LocalSegment:
    metadata: SegmentMetadata
    payload: bytes


class HttpIngestionClient:
    """Synchronous production adapter for the cloud ingestion HTTP contract."""

    def __init__(
        self,
        base_url: str,
        *,
        terminal_id: UUID,
        verify: bool | str = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = SecureTransport(
            base_url,
            verify=foundation_verify(verify),
            transport=transport,
        )
        self._terminal_id = terminal_id
        target = urlsplit(base_url)
        self.rollback_target = (
            base_url.rstrip("/") if target.scheme == "https" and target.port == 7443
            and target.path in ("", "/") and not target.query and not target.fragment
            and target.username is None else None
        )

    def rollback_evidence(self, access_token, record, digest):
        """One authenticated read, without token refresh, retries or upload."""
        if self.rollback_target is None:
            return None
        response = self._client.request(
            "GET", f"/v1/sessions/{UUID(record.session_id)}/rollback-evidence",
            params={"operation_id": str(record.operation_id),
                    "attempt_count": record.attempt_count, "manifest_sha256": digest},
            headers={"Authorization": f"Bearer {access_token}",
                     "X-Terminal-ID": str(self._terminal_id), "Cache-Control": "no-store"},
        )
        return response.content if response.status_code == 200 else None

    def close(self) -> None:
        self._client.close()

    def get_status(
        self, access_token: str, session_id: UUID
    ) -> SessionStatusResponse | None:
        return self._model_request(
            "GET",
            f"/v1/sessions/{session_id}/status",
            SessionStatusResponse,
            access_token,
            not_found_none=True,
        )

    def create_recovery_case(
        self, access_token: str, request: RecoveryCaseCreateRequest, idempotency_key: str,
    ) -> RecoveryCaseSummary:
        return self._model_request(
            "POST", "/v1/identity-recovery/cases", RecoveryCaseSummary, access_token,
            headers={"Idempotency-Key": idempotency_key}, json=request.model_dump(mode="json"),
        )

    def get_recovery_case(self, access_token: str, case_id: UUID) -> RecoveryCaseSummary:
        return self._model_request(
            "GET", f"/v1/identity-recovery/cases/{case_id}",
            RecoveryCaseSummary, access_token,
        )

    def register_recovery(
        self, access_token: str, case_id: UUID,
        request: RecoveryRegistrationRequest, idempotency_key: str,
        authorization: SessionAuthorization | None = None,
    ) -> RecoveryRegistrationResult:
        headers = {"Idempotency-Key": idempotency_key}
        if authorization is not None:
            if authorization.session_id != request.session.session_id:
                raise UploadBlocked("capture authorization session mismatch")
            headers.update(authorization.headers())
        return self._model_request(
            "POST", f"/v1/identity-recovery/cases/{case_id}/register",
            RecoveryRegistrationResult, access_token,
            headers=headers,
            json=request.model_dump(mode="json"),
        )

    def create_subject(
        self,
        access_token: str,
        request: SubjectCreateRequest,
        idempotency_key: str,
    ) -> SubjectSummary:
        return self._model_request(
            "POST",
            "/v1/subjects",
            SubjectSummary,
            access_token,
            headers={"Idempotency-Key": idempotency_key},
            json=request.model_dump(mode="json"),
        )

    def resolve_subject(
        self, access_token: str, request: SubjectResolveRequest
    ) -> SubjectSummary | None:
        return self._model_request(
            "POST", "/v1/subjects/resolve", SubjectSummary, access_token,
            json=request.model_dump(mode="json"), not_found_none=True,
        )

    def create_consent(
        self,
        access_token: str,
        request: ConsentCreateRequest,
        idempotency_key: str,
    ) -> ConsentResponse:
        return self._model_request(
            "POST",
            "/v1/consents",
            ConsentResponse,
            access_token,
            headers={"Idempotency-Key": idempotency_key},
            json=request.model_dump(mode="json"),
        )

    def create_session(
        self, access_token: str, request: SessionCreateRequest, idempotency_key: str,
        authorization: SessionAuthorization | None = None,
    ) -> SessionCreateResponse:
        payload = request.model_dump(mode="json")
        headers = {"Idempotency-Key": idempotency_key}
        if authorization is not None:
            if authorization.session_id != request.session_id:
                raise UploadBlocked("capture authorization session mismatch")
            headers.update(authorization.headers())
        try:
            return self._model_request(
                "POST",
                "/v1/sessions",
                SessionCreateResponse,
                access_token,
                headers=headers,
                json=payload,
            )
        except UploadBlocked as exc:
            if exc.error_code != "E-API-422" or authorization is not None:
                raise
            legacy_payload = dict(payload)
            legacy_payload.pop("client_installation_id", None)
            return self._model_request(
                "POST",
                "/v1/sessions",
                SessionCreateResponse,
                access_token,
                headers=headers,
                json=legacy_payload,
            )

    def list_segments(
        self, access_token: str, session_id: UUID
    ) -> SegmentListResponse:
        return self._model_request(
            "GET",
            f"/v1/sessions/{session_id}/segments",
            SegmentListResponse,
            access_token,
        )

    def put_segment(
        self,
        access_token: str,
        session_id: UUID,
        metadata: SegmentMetadata,
        payload: bytes,
    ) -> SegmentAcknowledgement:
        return self._model_request(
            "PUT",
            f"/v1/sessions/{session_id}/segments/{metadata.segment_index}",
            SegmentAcknowledgement,
            access_token,
            headers={
                "X-Content-SHA256": metadata.sha256,
                "X-Schema-Version": metadata.payload_schema_version,
                "X-Segment-Metadata": encode_segment_metadata(metadata),
                "Content-Type": "application/vnd.feetforceplate.segment.v1+octet-stream",
            },
            content=payload,
        )

    def complete_session(
        self,
        access_token: str,
        session_id: UUID,
        manifest: SessionManifest,
        idempotency_key: str,
        *,
        attempt: tuple[UUID, int] | None = None,
    ) -> ManifestCompletionResponse:
        trace = {}
        if attempt is not None and self.rollback_target:
            trace = {"X-Upload-Operation-ID": str(attempt[0]),
                     "X-Upload-Attempt-Count": str(attempt[1])}
        return self._model_request(
            "POST",
            f"/v1/sessions/{session_id}/complete",
            ManifestCompletionResponse,
            access_token,
            headers={
                **trace,
                "Idempotency-Key": idempotency_key,
                "X-Content-SHA256": canonical_sha256(manifest),
                "X-Schema-Version": manifest.schema_version,
            },
            json=manifest.model_dump(mode="json"),
        )

    def upload_basic_report_copy(
        self, access_token: str, *, session_id: UUID, report_id: str,
        version: int, source: str, document_json: str, pdf_bytes: bytes,
        document_sha256: str, pdf_sha256: str, consent_record_id: UUID,
        idempotency_key: str,
    ) -> dict:
        body = {
            "report_id": report_id, "version": version, "source": source,
            "document_json": document_json,
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "document_sha256": document_sha256, "pdf_sha256": pdf_sha256,
            "consent_record_id": str(consent_record_id),
        }
        try:
            response = self._client.request(
                "POST", f"/v1/sessions/{session_id}/basic-report-copy",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "X-Terminal-ID": str(self._terminal_id),
                    "Idempotency-Key": idempotency_key,
                },
                json=body,
            )
        except httpx.HTTPError as exc:
            raise UploadRetryable("report copy service is unavailable") from exc
        if response.status_code == 423 and self._safe_error_code(response) == "E-RPT-423":
            raise UploadRetryable(
                "report copy is paused by a platform hold",
                retry_after_seconds=300.0,
                error_code="E-RPT-423",
            )
        self._raise_for_response(response)
        try:
            receipt = response.json()["data"]
            if not isinstance(receipt, dict):
                raise TypeError("receipt")
            return receipt
        except (KeyError, TypeError, ValueError) as exc:
            raise UploadRetryable("report copy service returned an invalid receipt") from exc

    def _model_request(
        self,
        method: str,
        path: str,
        model,
        access_token: str,
        *,
        headers: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        content: bytes | None = None,
        not_found_none: bool = False,
    ):
        request_headers = {
            "Authorization": f"Bearer {access_token}",
            "X-Terminal-ID": str(self._terminal_id),
        }
        request_headers.update(headers or {})
        try:
            response = self._client.request(
                method,
                path,
                headers=request_headers,
                json=json,
                content=content,
            )
        except httpx.HTTPError as exc:
            raise UploadRetryable("upload service is unavailable") from exc
        if response.status_code == 404 and not_found_none:
            return None
        self._raise_for_response(response)
        try:
            return model.model_validate(response.json()["data"])
        except (KeyError, TypeError, ValueError, ValidationError) as exc:
            raise UploadRetryable(
                "upload service returned an invalid response",
                error_code="E-SYN-502",
            ) from exc

    def _raise_for_response(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        error_code = self._safe_error_code(response)
        if response.status_code == 401:
            raise UploadAuthenticationRequired(
                "upload authentication is required",
                error_code=error_code,
            )
        if response.status_code == 409:
            raise UploadConflict(
                "server rejected immutable upload as conflicting",
                error_code=error_code,
            )
        if response.status_code == 429 or response.status_code >= 500:
            raise UploadRetryable(
                "upload service is temporarily unavailable",
                retry_after_seconds=self._retry_after_seconds(response),
                error_code=error_code,
            )
        raise UploadBlocked(
            "server rejected upload contract",
            error_code=error_code,
        )

    @staticmethod
    def _safe_error_code(response: httpx.Response) -> str:
        try:
            payload = response.json()
            parsed = ErrorResponse.model_validate({"error": payload["error"]})
        except (KeyError, TypeError, ValueError, ValidationError):
            parsed = None
        if parsed is not None and _SAFE_ERROR_CODE.fullmatch(parsed.error.code):
            return parsed.error.code
        family = "AUT" if response.status_code in {401, 403} else "SYN"
        return f"E-{family}-{min(response.status_code, 999):03d}"

    @staticmethod
    def _retry_after_seconds(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        if raw is None:
            return None
        try:
            seconds = float(raw)
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(raw)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                seconds = (retry_at - datetime.now(UTC)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                return None
        return max(0.0, seconds)


__all__ = [
    "HttpIngestionClient",
    "PersistentUploadQueue",
    "SessionUploadContext",
    "UploadAuthenticationRequired",
    "UploadBlocked",
    "UploadConflict",
    "UploadCycleOutcome",
    "UploadRetryable",
    "UploadTokenProvider",
    "completion_key",
    "consent_key",
    "session_key",
    "subject_key",
]
