from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import numpy as np

from client.device.protocol import RawFrame
from client.spool.segments import ImmutableSegmentWriter, SealedSegment, write_session_manifest
from client.spool.state_store import SCHEMA_VERSION, SensitiveBlobCodec, StateStore, ValidSegmentRecord
from client.sync.persistent_upload import (
    HttpIngestionClient,
    PersistentUploadQueue,
    UploadAuthenticationRequired,
    UploadBlocked,
    UploadConflict,
    UploadCycleOutcome,
    UploadRetryable,
)
from techflex_cloud_foundation.contracts.client_sync import (
    FormalUploadEnvelope,
    SubjectRecoveryAuthorization,
    canonical_sha256,
)
from techflex_cloud_foundation.contracts.capture_grants import CaptureCredential, SessionAuthorization
from techflex_cloud_foundation.contracts.cloud import (
    ConsentCreateRequest,
    ConsentResponse,
    ExternalIdentifierInput,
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
    TestProtocol as CloudTestProtocol,
    ValidityStatus,
)
from techflex_cloud_foundation.contracts.identity_recovery import RecoveryRegistrationResult


class _Key:
    def get_key(self) -> bytes:
        return b"p" * 32


def _frame(source_index: int, monotonic_ns: int) -> RawFrame:
    values = np.full((48, 64), source_index % 255, dtype=np.uint8)
    values.setflags(write=False)
    return RawFrame(
        values=values,
        host_monotonic_ns=monotonic_ns,
        host_wall_time_ns=1_000_000_000 + monotonic_ns,
        source_index=source_index,
        device_frame_seq=None,
        device_timestamp_ns=None,
        quality_flags=frozenset(),
    )


class _IngestionService:
    """In-memory server boundary; each accepted payload is retained by digest."""

    def __init__(self) -> None:
        self.received: dict[int, tuple[SegmentMetadata, bytes]] = {}
        self.manifests: list[SessionManifest] = []
        self.status: SessionStatusResponse | None = None
        self.calls: list[str] = []
        self.subject_keys: list[str] = []
        self.consent_keys: list[str] = []
        self.session_keys: list[str] = []
        self.authorizations: list[SessionAuthorization | None] = []
        self.session_requests: list[SessionCreateRequest] = []
        self.put_calls: list[int] = []
        self.complete_keys: list[str] = []
        self.failures: dict[str, list[Exception]] = {}
        self.lose_complete_response_once = False
        self.lose_session_response_once = False
        self.list_response: SegmentListResponse | None = None
        self.acknowledgement: SegmentAcknowledgement | None = None
        self.completion_response: ManifestCompletionResponse | None = None
        self.completion_response_factory: (
            Callable[[UUID, SessionManifest], ManifestCompletionResponse] | None
        ) = None
        self.completion_status: SessionStatusResponse | None = None
        self.subject_response: SubjectSummary | None = None
        self.recovery_keys: list[str] = []
        self.recovery_authorizations: list[SessionAuthorization | None] = []
        self.lose_recovery_response_once = False

    def register_recovery(
        self, access_token, case_id, request, idempotency_key, authorization=None,
    ):
        self.calls.append("recovery-register")
        self.recovery_keys.append(idempotency_key)
        self.recovery_authorizations.append(authorization)
        self._fail_if_requested("recovery-register")
        self.session_requests.append(request.session)
        self.status = SessionStatusResponse(
            session_id=request.session.session_id,
            validity_status=ValidityStatus.UNKNOWN,
            ingest_status=IngestStatus.RECEIVING,
        )
        if self.lose_recovery_response_once:
            self.lose_recovery_response_once = False
            raise UploadRetryable("recovery registration response lost")
        return RecoveryRegistrationResult(
            case_id=case_id, receipt_id=request.receipt_id,
            consent_record_id=request.consent.consent_record_id,
            session_id=request.session.session_id,
            registered_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def _fail_if_requested(self, operation: str) -> None:
        failures = self.failures.get(operation, [])
        if failures:
            raise failures.pop(0)

    def get_status(
        self, access_token: str, session_id: UUID
    ) -> SessionStatusResponse | None:
        self.calls.append(f"status:{access_token}")
        self._fail_if_requested("status")
        return self.status

    def create_subject(
        self,
        _access_token: str,
        request: SubjectCreateRequest,
        idempotency_key: str,
    ) -> SubjectSummary:
        self.calls.append("subject")
        self.subject_keys.append(idempotency_key)
        self._fail_if_requested("subject")
        return self.subject_response or SubjectSummary(
            subject_uuid=request.subject_uuid,
            analysis_profile=request.analysis_profile,
        )

    def resolve_subject(self, _access_token, request):
        self.calls.append("resolve-subject")
        self._fail_if_requested("resolve-subject")
        return self.subject_response

    def create_consent(
        self,
        _access_token: str,
        request: ConsentCreateRequest,
        idempotency_key: str,
    ) -> ConsentResponse:
        self.calls.append("consent")
        self.consent_keys.append(idempotency_key)
        self._fail_if_requested("consent")
        return ConsentResponse(
            consent_record_id=request.consent_record_id,
            subject_uuid=request.subject_uuid,
            policy_version=request.policy_version,
            granted_at=request.granted_at,
        )

    def create_session(
        self,
        _access_token: str,
        request: SessionCreateRequest,
        idempotency_key: str,
        authorization: SessionAuthorization | None = None,
    ) -> SessionCreateResponse:
        self.authorizations.append(authorization)
        self.calls.append("session")
        self.session_keys.append(idempotency_key)
        self.session_requests.append(request)
        self._fail_if_requested("session")
        self.status = SessionStatusResponse(
            session_id=request.session_id,
            validity_status=ValidityStatus.UNKNOWN,
            ingest_status=IngestStatus.RECEIVING,
        )
        if self.lose_session_response_once:
            self.lose_session_response_once = False
            raise UploadRetryable("registration response lost")
        return SessionCreateResponse(
            session_id=request.session_id,
            ingest_status=IngestStatus.RECEIVING,
        )

    def list_segments(
        self, _access_token: str, session_id: UUID
    ) -> SegmentListResponse:
        self.calls.append("segments")
        self._fail_if_requested("segments")
        if self.list_response is not None:
            return self.list_response
        return SegmentListResponse(
            session_id=session_id,
            received=tuple(
                {
                    "index": index,
                    "sha256": metadata.sha256,
                    "status": SegmentReceiptStatus.ACKNOWLEDGED,
                }
                for index, (metadata, _payload) in sorted(self.received.items())
            ),
            missing=(),
        )

    def put_segment(
        self,
        _access_token: str,
        session_id: UUID,
        metadata: SegmentMetadata,
        payload: bytes,
    ) -> SegmentAcknowledgement:
        self.calls.append("put")
        self.put_calls.append(metadata.segment_index)
        self._fail_if_requested("put")
        self.received[metadata.segment_index] = (metadata, payload)
        if self.acknowledgement is not None:
            return self.acknowledgement
        return SegmentAcknowledgement(
            session_id=session_id,
            index=metadata.segment_index,
            sha256=metadata.sha256,
            status=SegmentReceiptStatus.ACKNOWLEDGED,
            object_key=f"objects/{metadata.segment_index}",
        )

    def complete_session(
        self,
        _access_token: str,
        session_id: UUID,
        manifest: SessionManifest,
        idempotency_key: str,
    ) -> ManifestCompletionResponse:
        self.calls.append("complete")
        self.complete_keys.append(idempotency_key)
        self._fail_if_requested("complete")
        self.manifests.append(manifest)
        for segment in manifest.segments:
            metadata, payload = self.received[segment.index]
            if (metadata.sha256, metadata.size_bytes) != (
                segment.sha256,
                segment.size_bytes,
            ) or payload != self.received[segment.index][1]:
                raise AssertionError("manifest does not describe received immutable bytes")
        result = self.completion_response_factory(session_id, manifest) if (
            self.completion_response_factory is not None
        ) else self.completion_response or ManifestCompletionResponse(
            session_id=session_id,
            ingest_status=IngestStatus.INGESTED,
            manifest_sha256=canonical_sha256(manifest),
            manifest_object_key="test/manifest.json",
            eligibility_reason="test completion receipt",
            eligibility_policy_version="test/1",
            completed_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        self.status = self.completion_status or SessionStatusResponse(
            session_id=session_id,
            validity_status=ValidityStatus.VALID,
            ingest_status=IngestStatus.INGESTED,
        )
        if self.lose_complete_response_once:
            self.lose_complete_response_once = False
            raise UploadRetryable("completion response lost")
        return result


class _Tokens:
    def __init__(self) -> None:
        self.token = "first-access-token"
        self.current_calls = 0
        self.refresh_calls = 0

    def current_access_token(self) -> str:
        self.current_calls += 1
        return self.token

    def refresh(self) -> object:
        self.refresh_calls += 1
        self.token = "refreshed-access-token"
        return object()


class _Clock:
    def __init__(self, now_ns: int = 1_000_000_000) -> None:
        self.value = now_ns

    def __call__(self) -> int:
        return self.value


class PersistentUploadQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.keys = _Key()
        self.store = StateStore(
            self.root / "state.sqlite3", SensitiveBlobCodec(self.keys)
        )
        self.session_id = uuid4()
        self.subject_id = uuid4()
        self.consent_id = uuid4()
        self.envelope = FormalUploadEnvelope(
            session_id=self.session_id,
            subject=SubjectCreateRequest(subject_uuid=self.subject_id),
            consent=ConsentCreateRequest(
                consent_record_id=self.consent_id,
                subject_uuid=self.subject_id,
                policy_version="privacy-policy/1",
                purpose_codes=("SCREENING_SERVICE",),
                data_categories=("PRESSURE_RAW",),
                granted_at=datetime.fromtimestamp(0, UTC),
                evidence_type="OPERATOR_CONFIRMED",
                terminal_signature="signed-terminal-evidence",
            ),
            site_id=None,
            client_installation_id=uuid4(),
            hardware_asset_id=uuid4(),
            test_protocol=CloudTestProtocol(id="standard-screening", version="1.0"),
            versions=SessionVersions(
                app="0.1.0",
                protocol_profile="do-p4864/1",
                payload_schema="raw-segment/1",
                calibration="calibration/1",
            ),
            config_snapshot={},
            started_at=datetime.fromtimestamp(0, UTC),
        )
        self.store.put_subject_ref(str(self.subject_id), b"opaque")
        self.store.put_consent_record(
            str(self.consent_id),
            str(self.subject_id),
            b"operator-confirmed",
            recorded_at_ns=0,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.directory.cleanup()

    def test_pending_capture_reuses_encrypted_segments_after_lost_receipt(self) -> None:
        from client.security.key_envelope import KeyringTerminalKeyHandle
        from client.sync.pending_capture_artifact import open_capture_segment
        from client.sync.pending_capture_upload import PendingCaptureOutbox, RECEIPT_POLICY
        from client.sync.persistent_upload import PendingReviewReceiver
        from client.tests.test_key_envelope import _MemoryVault
        from tests.hardware_standardization.test_quality_gate import _baseline

        remote = _IngestionService()
        vault = _MemoryVault()
        terminal = KeyringTerminalKeyHandle(
            service_name="FeetForcePlate.test", account_name="pending-terminal", credential_vault=vault,
        )
        server = KeyringTerminalKeyHandle(
            service_name="FeetForcePlate.test", account_name="pending-server", credential_vault=vault,
        )
        remote.pending_review_receiver = lambda _token: PendingReviewReceiver(
            key_id=server.key_id, public_key_pem=server.public_key_pem.decode("ascii"),
        )
        remote.completion_response_factory = lambda session_id, manifest: ManifestCompletionResponse(
            session_id=session_id, ingest_status=IngestStatus.INGESTED,
            manifest_sha256=canonical_sha256(manifest), manifest_object_key="test/manifest.json",
            eligibility_reason="pending review", eligibility_policy_version=RECEIPT_POLICY,
            completed_at=datetime.now(UTC),
        )
        remote.lose_complete_response_once = True
        tenant = uuid4()
        root = self.root / "pending"

        def make_outbox():
            return PendingCaptureOutbox(
                root, storage_key=self.keys, client=remote, terminal_key=terminal, tenant_id=tenant,
            )

        raw = _frame(0, 100)
        raw.values.setflags(write=True)
        raw.values[40, 10] = 255
        raw.values.setflags(write=False)
        credential = CaptureCredential(
            session_id=self.session_id, kind="grant", token="pending-test-capture-grant",
        )
        with self.assertRaises(UploadRetryable):
            make_outbox().submit(
                "token", self.envelope, credential, ((raw, _frame(1, 200)),),
                ended_at=datetime.now(UTC), baseline=_baseline(), stage_windows=(),
            )
        stored_bytes = remote.received[0][1]
        reloaded = make_outbox()
        self.assertIsNone(reloaded.receipt(self.session_id))
        reloaded.retry_one(lambda: "token")
        receipt = reloaded.receipt(self.session_id)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.session_id, self.session_id)
        self.assertEqual(remote.received[0][1], stored_bytes)
        self.assertEqual(len(remote.authorizations), 1)
        restored = open_capture_segment(tenant, self.session_id, 0, stored_bytes, server_key=server)
        self.assertEqual(restored.frames[0].values.tobytes(), raw.values.tobytes())
        self.assertEqual(restored.frames[0].values[40, 10], 255)

    def _seal(self, index: int) -> SealedSegment:
        start = index * 10_000_000_000
        writer = ImmutableSegmentWriter(
            self.root / "sessions",
            session_id=str(self.session_id),
            key_provider=self.keys,
            versions={"payload_schema": "raw-segment/1"},
            segment_duration_seconds=5.0,
            starting_segment_index=index,
        )
        writer.append(_frame(index * 2, start))
        sealed = writer.append(_frame(index * 2 + 1, start + 5_000_000_000))
        assert sealed is not None
        return sealed

    def _commit(
        self, *sealed: SealedSegment, credential=None,
        stored_session_id: str | None = None,
        local_quality_outcome: ValidityStatus | None = None,
    ) -> None:
        manifest = write_session_manifest(
            self.root / "sessions", session_id=str(self.session_id),
            segment_paths=[item.path for item in sealed], key_provider=self.keys,
            local_quality_outcome=(local_quality_outcome or ValidityStatus.VALID).value,
        )
        quality = (
            {} if local_quality_outcome is None
            else {"local_quality_outcome": local_quality_outcome}
        )
        self.store.commit_valid_session(
            stored_session_id or str(self.session_id),
            subject_uuid=str(self.subject_id),
            consent_id=str(self.consent_id),
            versions_json=b"{}",
            started_at_ns=0,
            ended_at_ns=20_000_000_000,
            manifest_sha256=manifest["manifest_sha256"],
            upload_envelope=self.envelope,
            upload_credential=credential,
            segments=tuple(
                ValidSegmentRecord(
                    segment_id=item.segment_id,
                    relative_path=str(item.path.relative_to(self.root)),
                    byte_count=item.byte_count,
                    sealed_at_ns=item.first_source_index,
                )
                for item in sealed
            ),
            **quality,
        )

    def _queue(
        self,
        remote: _IngestionService,
        *,
        clock: _Clock | None = None,
    ) -> PersistentUploadQueue:
        return PersistentUploadQueue(
            self.store,
            self.root,
            self.keys,
            remote,
            now_ns=clock or _Clock(),
        )

    def test_capture_authorization_survives_reopen_and_registration_response_loss(self):
        sealed = self._seal(0)
        credential = CaptureCredential(session_id=self.session_id, kind="grant", token="secret-capture-grant-token")
        self._commit(sealed, credential=credential)
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
        self.assertEqual(self.store.sync_handoff_credential(str(self.session_id)), credential)
        remote = _IngestionService()
        remote.lose_session_response_once = True
        clock = _Clock()
        self.assertEqual(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
        clock.value += 1_000_000_000_000
        self.assertEqual(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)
        self.assertEqual(remote.authorizations[0], remote.authorizations[1])
        self.assertEqual(remote.session_keys[0], remote.session_keys[1])
        self.assertEqual(remote.authorizations[0].manifest_sha256, canonical_sha256(remote.manifests[0]))
        promoted = json.loads((sealed.path.parent / "manifest.json").read_bytes())
        self.assertNotEqual(remote.authorizations[0].manifest_sha256, promoted["manifest_sha256"])
        self.assertNotIn(b"secret-capture-grant-token", (self.root / "state.sqlite3").read_bytes())
        for path in self.root.glob("state.sqlite3*"):
            self.assertNotIn(b"secret-capture-grant-token", path.read_bytes())

    def test_capture_authorization_rejects_other_uuid_atomically(self):
        sealed = self._seal(0)
        credential = CaptureCredential(session_id=uuid4(), kind="grant", token="secret-capture-grant-token")
        with self.assertRaisesRegex(ValueError, "session mismatch"):
            self._commit(sealed, credential=credential)
        with self.assertRaises(KeyError):
            self.store.sync_handoff_state(str(self.session_id))

    def test_capture_authorization_corrupt_segment_prevents_registration(self):
        sealed = self._seal(0)
        self._commit(sealed)
        payload = sealed.path.read_bytes()
        sealed.path.write_bytes(payload[:-1] + bytes([payload[-1] ^ 1]))
        remote = _IngestionService()
        self.assertEqual(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        self.assertNotIn("session", remote.calls)

    def test_capture_authorization_expected_digest_is_immutable(self):
        self._commit(self._seal(0))
        self.store.record_expected_cloud_manifest_sha256(str(self.session_id), "a" * 64)
        self.store.record_expected_cloud_manifest_sha256(str(self.session_id), "a" * 64)
        remote = _IngestionService()
        self.assertEqual(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        self.assertNotIn("session", remote.calls)

    def test_capture_authorization_modified_promoted_manifest_blocks_registration(self):
        sealed = self._seal(0)
        self._commit(sealed)
        path = sealed.path.parent / "manifest.json"
        manifest = json.loads(path.read_bytes())
        manifest["segments"][0]["ciphertext_sha256"] = "a" * 64
        path.write_text(json.dumps(manifest))
        remote = _IngestionService()
        self.assertEqual(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        self.assertNotIn("session", remote.calls)

    def test_capture_authorization_rollback_does_not_expose_secret_or_partial_rows(self):
        sealed = self._seal(0)
        credential = CaptureCredential(session_id=self.session_id, kind="grant", token="rollback-secret-token-123456")
        self.store._connection.execute("CREATE TRIGGER reject_handoff BEFORE INSERT ON sync_handoffs BEGIN SELECT RAISE(ABORT, 'injected handoff failure'); END")
        with self.assertRaises(Exception) as caught:
            self._commit(sealed, credential=credential)
        self.assertNotIn(credential.token.get_secret_value(), str(caught.exception))
        with self.assertRaises(KeyError):
            self.store.session_status(str(self.session_id))
        self.assertEqual(self.store._connection.execute("SELECT COUNT(*) FROM segments").fetchone()[0], 0)
        self.assertEqual(self.store._connection.execute("SELECT COUNT(*) FROM sync_handoffs").fetchone()[0], 0)

    def test_capture_authorization_invalid_encrypted_value_has_safe_error(self):
        import traceback
        self._commit(self._seal(0))
        secret = "private-value-that-must-not-appear"
        malformed = json.dumps({"session_id": "bad-uuid", "kind": "invalid", "token": secret}).encode()
        encrypted = SensitiveBlobCodec(self.keys).encrypt(malformed, context=f"capture_authorization:{self.session_id}")
        with self.store._connection:
            self.store._connection.execute("UPDATE sync_handoffs SET upload_credential=?", (encrypted,))
        with self.assertRaises(ValueError) as caught:
            self.store.sync_handoff_credential(str(self.session_id))
        self.assertNotIn(secret, "".join(traceback.format_exception(caught.exception)))

    def test_schema_nine_handoff_upgrade_preserves_legacy_nullable_authorization(self):
        import sqlite3
        self._commit(self._seal(0))
        self.store.close()
        connection = sqlite3.connect(self.root / "state.sqlite3")
        with connection:
            connection.execute("ALTER TABLE sync_handoffs DROP COLUMN upload_credential")
            connection.execute("ALTER TABLE sync_handoffs DROP COLUMN expected_cloud_manifest_sha256")
            connection.execute("PRAGMA user_version=9")
        connection.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
        self.assertEqual(self.store.schema_version, SCHEMA_VERSION)
        self.assertIsNone(self.store.sync_handoff_credential(str(self.session_id)))
        self.assertEqual(self.store.sync_handoff_envelope(str(self.session_id)), self.envelope)
        self.assertEqual(self._queue(_IngestionService()).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)

    def test_legacy_suspended_first_registration_needs_manual_migration(self):
        sealed = self._seal(0)
        self._commit(sealed)
        original = sealed.path.read_bytes()
        remote = _IngestionService()
        remote.failures["session"] = [UploadBlocked("suspended", error_code="E-AUT-403")]
        self.assertEqual(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.BLOCKED)
        self.assertEqual(sealed.path.read_bytes(), original)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "BLOCKED")
        self.assertEqual(self.store.sync_handoff_retry_state(str(self.session_id))[2], "E-SYN-428")

    def test_capture_authorization_http_422_never_changes_body_or_headers(self):
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(422, json={"error": {"code": "E-API-422", "message": "contract mismatch", "retryable": False, "action": "FIX_REQUEST", "details": {}}})
        client = HttpIngestionClient("https://cloud.test", terminal_id=self.envelope.client_installation_id,
                                     transport=httpx.MockTransport(handler))
        authorization = SessionAuthorization(session_id=self.session_id, kind="grant", token="http-grant-secret-123456789", manifest_sha256="a" * 64)
        request = self.envelope.session_request()
        original_digest = canonical_sha256(request)
        try:
            for _ in range(2):
                with self.assertRaises(UploadBlocked):
                    client.create_session("access-token", request, "stable-key", authorization)
        finally:
            client.close()
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].content, seen[1].content)
        self.assertEqual(canonical_sha256(request), original_digest)
        for item in seen:
            self.assertEqual(item.headers["X-Capture-Authorization"], "grant http-grant-secret-123456789")
            self.assertEqual(item.headers["X-Expected-Manifest-SHA256"], "a" * 64)
            self.assertEqual(item.headers["Idempotency-Key"], "stable-key")
            self.assertIn("client_installation_id", json.loads(item.content))

    def test_restart_resumes_only_missing_segments_and_retains_acknowledged_files(
        self,
    ) -> None:
        first, second = self._seal(0), self._seal(1)
        self._commit(first, second)
        remote = _IngestionService()
        first_payload = first.path.read_bytes()
        remote.received[0] = (
            SegmentMetadata(
                segment_index=0,
                start_frame_index=0,
                frame_count=2,
                start_monotonic_ns=0,
                end_monotonic_ns=5_000_000_000,
                compression="none",
                cipher="aes-256-gcm",
                size_bytes=len(first_payload),
                sha256=hashlib.sha256(first_payload).hexdigest(),
                payload_schema_version="raw-segment/1",
            ),
            first_payload,
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFIRMED)
        self.assertEqual(set(remote.received), {0, 1})
        self.assertEqual(remote.received[1][1], second.path.read_bytes())
        self.assertEqual(
            self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED"
        )
        self.assertTrue(first.path.exists())
        self.assertTrue(second.path.exists())
        self.assertEqual(len(remote.manifests), 1)
        self.assertEqual(remote.session_requests, [self.envelope.session_request()])
        self.assertEqual(
            remote.manifests[0].segments,
            (
                ManifestSegment(
                    index=0,
                    sha256=hashlib.sha256(first_payload).hexdigest(),
                    size_bytes=len(first_payload),
                    frame_count=2,
                ),
                ManifestSegment(
                    index=1,
                    sha256=hashlib.sha256(second.path.read_bytes()).hexdigest(),
                    size_bytes=second.byte_count,
                    frame_count=2,
                ),
            ),
        )

    def test_ingested_valid_status_confirms_without_reuploading(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.status = SessionStatusResponse(
            session_id=self.session_id,
            validity_status=ValidityStatus.VALID,
            ingest_status=IngestStatus.INGESTED,
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFIRMED)
        self.assertEqual(remote.put_calls, [])
        self.assertEqual(remote.subject_keys, [])
        self.assertEqual(
            self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED"
        )
        self.assertTrue(sealed.path.exists())

    def test_invalid_capture_uses_original_segments_and_matching_receipt(self) -> None:
        sealed = self._seal(0)
        local_bytes = sealed.path.read_bytes()
        self._commit(sealed, local_quality_outcome=ValidityStatus.INVALID)
        remote = _IngestionService()
        remote.completion_status = SessionStatusResponse(
            session_id=self.session_id,
            validity_status=ValidityStatus.INVALID,
            ingest_status=IngestStatus.INGESTED,
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFIRMED)
        self.assertIs(remote.manifests[0].local_quality_outcome, ValidityStatus.INVALID)
        self.assertEqual(remote.received[0][1], local_bytes)
        self.assertEqual(sealed.path.read_bytes(), local_bytes)

    def test_capture_waits_for_local_decision_before_leasing(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed, local_quality_outcome=ValidityStatus.UNKNOWN)
        remote = _IngestionService()
        self.assertIsNone(self.store.lease_sync_handoff(now_ns=30_000_000_000))
        self.assertEqual(self.store.session_status(str(self.session_id))[:2], ("CLOSED", "UNKNOWN"))

        self.store.finalize_capture_decision(str(self.session_id), ValidityStatus.INVALID)
        remote.completion_status = SessionStatusResponse(
            session_id=self.session_id,
            validity_status=ValidityStatus.INVALID,
            ingest_status=IngestStatus.INGESTED,
        )
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)
        self.assertIs(remote.manifests[0].local_quality_outcome, ValidityStatus.INVALID)
        self.assertEqual(remote.received[0][1], sealed.path.read_bytes())

    def test_restart_archives_an_unanswered_capture_as_incomplete(self) -> None:
        sealed = self._seal(0)
        local_bytes = sealed.path.read_bytes()
        self._commit(sealed, local_quality_outcome=ValidityStatus.UNKNOWN)
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))

        self.assertIsNone(self.store.lease_sync_handoff(now_ns=30_000_000_000))
        recovery = self.store.recover_interrupted_state(recovered_at_ns=35_000_000_000)
        self.assertEqual(recovery.sessions_marked_incomplete, 1)
        handoff = self.store.lease_sync_handoff(now_ns=40_000_000_000)
        self.assertEqual(handoff.session_id, str(self.session_id))
        self.assertIs(handoff.local_quality_outcome, ValidityStatus.INCOMPLETE)
        self.assertEqual(sealed.path.read_bytes(), local_bytes)

    def test_wrong_status_session_identity_never_confirms_another_handoff(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.status = SessionStatusResponse(
            session_id=uuid4(),
            validity_status=ValidityStatus.VALID,
            ingest_status=IngestStatus.INGESTED,
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")

    def test_existing_cloud_subject_with_different_uuid_stops_before_consent(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.subject_response = SubjectSummary(
            subject_uuid=uuid4(),
            conflict=True,
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(remote.calls, ["status:first-access-token", "subject"])
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")
        self.assertTrue(sealed.path.exists())

    def test_failed_recovery_release_rolls_back_the_new_consent_record(self) -> None:
        self.envelope = self.envelope.model_copy(update={
            "subject": SubjectCreateRequest(
                subject_uuid=self.subject_id,
                external_identifier=ExternalIdentifierInput(
                    issuer="INSTITUTION", id_type="MEDICAL_RECORD_NUMBER",
                    external_id="test-2781",
                ),
            ),
        })
        sealed = self._seal(0)
        self._commit(sealed, stored_session_id=self.session_id.hex)
        cloud_subject = uuid4()
        new_consent = uuid4()
        remote = _IngestionService()
        remote.subject_response = SubjectSummary(subject_uuid=cloud_subject, conflict=True)
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        original_envelope = self.store.sync_handoff_envelope(str(self.session_id))
        authorization = SubjectRecoveryAuthorization(
            schema_version="subject-recovery/2",
            session_id=self.session_id,
            original_envelope_sha256=canonical_sha256(original_envelope),
            original_subject_uuid=self.subject_id,
            cloud_subject_uuid=cloud_subject,
            replacement_consent=ConsentCreateRequest(
                consent_record_id=new_consent,
                subject_uuid=cloud_subject,
                policy_version=self.envelope.consent.policy_version,
                purpose_codes=self.envelope.consent.purpose_codes,
                data_categories=self.envelope.consent.data_categories,
                granted_at=datetime.fromtimestamp(2, UTC),
                evidence_type="SUBJECT_CONFIRMED",
                terminal_signature="new-signed-evidence",
            ),
            operator_account_id=uuid4(),
            confirmed_at=datetime.fromtimestamp(1, UTC),
            cloud_external_id_masked="***2781",
            case_id=uuid4(), receipt_id=uuid4(),
            receipt_expires_at=datetime.fromtimestamp(30, UTC),
            platform_ticket_sha256="a" * 64,
        )
        # The release is the last write of the transaction that records the consent.
        self.store._queue.requeue = lambda *a, **k: False
        with self.assertRaises(ValueError):
            self.store.authorize_subject_recovery(authorization)
        self.assertIsNone(self.store.subject_recovery_authorization(str(self.session_id)))
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")

    def test_server_matched_recovery_uploads_original_raw_session_after_restart(self) -> None:
        self.envelope = self.envelope.model_copy(update={
            "subject": SubjectCreateRequest(
                subject_uuid=self.subject_id,
                external_identifier=ExternalIdentifierInput(
                    issuer="INSTITUTION", id_type="MEDICAL_RECORD_NUMBER",
                    external_id="test-2781",
                ),
            ),
        })
        sealed = self._seal(0)
        self._commit(sealed, stored_session_id=self.session_id.hex)
        cloud_subject = uuid4()
        new_consent = uuid4()
        remote = _IngestionService()
        remote.subject_response = SubjectSummary(subject_uuid=cloud_subject, conflict=True)
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        original_envelope = self.store.sync_handoff_envelope(str(self.session_id))
        authorization = SubjectRecoveryAuthorization(
            schema_version="subject-recovery/2",
            session_id=self.session_id,
            original_envelope_sha256=canonical_sha256(original_envelope),
            original_subject_uuid=self.subject_id,
            cloud_subject_uuid=cloud_subject,
            replacement_consent=ConsentCreateRequest(
                consent_record_id=new_consent,
                subject_uuid=cloud_subject,
                policy_version=self.envelope.consent.policy_version,
                purpose_codes=self.envelope.consent.purpose_codes,
                data_categories=self.envelope.consent.data_categories,
                granted_at=datetime.fromtimestamp(2, UTC),
                evidence_type="SUBJECT_CONFIRMED",
                terminal_signature="new-signed-evidence",
            ),
            operator_account_id=uuid4(),
            confirmed_at=datetime.fromtimestamp(1, UTC),
            cloud_external_id_masked="***2781",
            case_id=uuid4(), receipt_id=uuid4(),
            receipt_expires_at=datetime.fromtimestamp(30, UTC),
            platform_ticket_sha256="a" * 64,
        )
        self.store.authorize_subject_recovery(authorization)
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))

        self.assertEqual(
            self.store.subject_recovery_authorization(str(self.session_id)),
            authorization,
        )
        remote.lose_recovery_response_once = True
        clock = _Clock()
        self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
        _, retry_at_ns, _ = self.store.sync_handoff_retry_state(self.session_id.hex)
        assert retry_at_ns is not None
        clock.value = retry_at_ns
        self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED")
        self.assertEqual(remote.session_requests[0].subject_uuid, cloud_subject)
        self.assertEqual(remote.session_requests[0].consent_record_id, new_consent)
        self.assertEqual(remote.session_requests[0].session_id, self.session_id)
        self.assertEqual(len(remote.recovery_keys), 2)
        self.assertEqual(remote.recovery_keys[0], remote.recovery_keys[1])
        self.assertEqual(remote.consent_keys, [])
        self.assertEqual(remote.session_keys, [])
        self.assertEqual(remote.put_calls, [0])
        self.assertTrue(sealed.path.exists())
        self.assertEqual(self.store.sync_handoff_envelope(str(self.session_id)), original_envelope)

    def test_rejected_receipt_blocks_and_preserves_old_authorization_for_renewal(self) -> None:
        self.envelope = self.envelope.model_copy(update={
            "subject": SubjectCreateRequest(
                subject_uuid=self.subject_id,
                external_identifier=ExternalIdentifierInput(
                    issuer="INSTITUTION", id_type="MEDICAL_RECORD_NUMBER",
                    external_id="test-2781",
                ),
            ),
        })
        sealed = self._seal(0)
        self._commit(sealed)
        cloud_subject = uuid4()
        remote = _IngestionService()
        remote.subject_response = SubjectSummary(subject_uuid=cloud_subject, conflict=True)
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        envelope = self.store.sync_handoff_envelope(str(self.session_id))
        consent = self.envelope.consent.model_copy(update={
            "consent_record_id": uuid4(), "subject_uuid": cloud_subject,
            "granted_at": datetime.fromtimestamp(2, UTC),
            "evidence_type": "SUBJECT_CONFIRMED",
        })
        authorization = SubjectRecoveryAuthorization(
            schema_version="subject-recovery/2", session_id=self.session_id,
            original_envelope_sha256=canonical_sha256(envelope),
            original_subject_uuid=self.subject_id, cloud_subject_uuid=cloud_subject,
            replacement_consent=consent, operator_account_id=uuid4(),
            confirmed_at=datetime.fromtimestamp(1, UTC),
            case_id=uuid4(), receipt_id=uuid4(),
            receipt_expires_at=datetime.fromtimestamp(30, UTC),
            platform_ticket_sha256="a" * 64,
        )
        self.store.authorize_subject_recovery(authorization)
        remote.failures["recovery-register"] = [UploadConflict("expired receipt")]
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.BLOCKED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "BLOCKED")
        self.assertEqual(self.store.subject_recovery_candidates(), (str(self.session_id),))
        renewed = authorization.model_copy(update={
            "receipt_id": uuid4(), "receipt_expires_at": datetime.fromtimestamp(60, UTC),
            "confirmed_at": datetime.fromtimestamp(3, UTC),
            "replacement_consent": consent.model_copy(update={
                "consent_record_id": uuid4(), "granted_at": datetime.fromtimestamp(4, UTC),
            }),
        })
        self.store.authorize_subject_recovery(renewed)
        self.assertEqual(self.store.subject_recovery_authorization(str(self.session_id)), renewed)
        history = self.store._connection.execute(
            "SELECT encrypted_payload FROM subject_recovery_authorization_history WHERE session_id=?",
            (str(self.session_id),),
        ).fetchone()
        assert history is not None
        assert str(authorization.receipt_id).encode() not in history[0]
        self.assertEqual(
            SubjectRecoveryAuthorization.model_validate_json(self.store._codec.decrypt(
                history[0], context=f"subject_recovery:{self.session_id}",
            )), authorization,
        )
        self.assertTrue(sealed.path.exists())

    def test_subject_recovery_rejects_wrong_original_digest_without_releasing_handoff(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        cloud_subject = uuid4()
        remote.subject_response = SubjectSummary(subject_uuid=cloud_subject, conflict=True)
        self.assertIs(self._queue(remote).upload_next(_Tokens()), UploadCycleOutcome.CONFLICT)
        authorization = SubjectRecoveryAuthorization(
            session_id=self.session_id,
            original_envelope_sha256="0" * 64,
            original_subject_uuid=self.subject_id,
            cloud_subject_uuid=cloud_subject,
            replacement_consent=ConsentCreateRequest(
                consent_record_id=uuid4(), subject_uuid=cloud_subject,
                policy_version=self.envelope.consent.policy_version,
                purpose_codes=self.envelope.consent.purpose_codes,
                data_categories=self.envelope.consent.data_categories,
                granted_at=datetime.fromtimestamp(2, UTC),
                evidence_type="OPERATOR_CONFIRMED",
                terminal_signature="new-signed-evidence",
            ),
            operator_account_id=uuid4(), confirmed_at=datetime.fromtimestamp(1, UTC),
        )
        with self.assertRaises(ValueError):
            self.store.authorize_subject_recovery(authorization)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")

    def test_wrong_segment_list_session_identity_never_progresses_handoff(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.list_response = SegmentListResponse(
            session_id=uuid4(),
            received=(),
            missing=(0,),
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(remote.put_calls, [])

    def test_segment_list_requires_acknowledged_receipt_status(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        payload = sealed.path.read_bytes()
        remote = _IngestionService()
        remote.received[0] = (
            SegmentMetadata(
                segment_index=0,
                start_frame_index=0,
                frame_count=2,
                start_monotonic_ns=0,
                end_monotonic_ns=5_000_000_000,
                compression="none",
                cipher="aes-256-gcm",
                size_bytes=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
                payload_schema_version="raw-segment/1",
            ),
            payload,
        )
        remote.list_response = SegmentListResponse(
            session_id=self.session_id,
            received=(
                {
                    "index": 0,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "status": SegmentReceiptStatus.CONFLICT,
                },
            ),
            missing=(),
        )

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(remote.put_calls, [])

    def _assert_acknowledgement_conflict(
        self, acknowledgement_factory: Callable[[SealedSegment], SegmentAcknowledgement]
    ) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.acknowledgement = acknowledgement_factory(sealed)

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertNotEqual(
            self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED"
        )

    def test_segment_acknowledgement_rejects_wrong_session_only(self) -> None:
        self._assert_acknowledgement_conflict(
            lambda sealed: SegmentAcknowledgement(
                session_id=uuid4(),
                index=0,
                sha256=hashlib.sha256(sealed.path.read_bytes()).hexdigest(),
                status=SegmentReceiptStatus.ACKNOWLEDGED,
                object_key="objects/wrong-handoff",
            )
        )

    def test_segment_acknowledgement_rejects_wrong_index_only(self) -> None:
        self._assert_acknowledgement_conflict(
            lambda sealed: SegmentAcknowledgement(
                session_id=self.session_id,
                index=1,
                sha256=hashlib.sha256(sealed.path.read_bytes()).hexdigest(),
                status=SegmentReceiptStatus.ACKNOWLEDGED,
                object_key="objects/wrong-index",
            )
        )

    def test_segment_acknowledgement_rejects_non_acknowledged_status_only(self) -> None:
        self._assert_acknowledgement_conflict(
            lambda sealed: SegmentAcknowledgement(
                session_id=self.session_id,
                index=0,
                sha256=hashlib.sha256(sealed.path.read_bytes()).hexdigest(),
                status=SegmentReceiptStatus.CONFLICT,
                object_key="objects/wrong-status",
            )
        )

    def _assert_completion_conflict(
        self,
        *,
        completion_response_factory: (
            Callable[[UUID, SessionManifest], ManifestCompletionResponse] | None
        ) = None,
        completion_status: SessionStatusResponse | None = None,
    ) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.completion_response_factory = completion_response_factory
        remote.completion_status = completion_status

        outcome = self._queue(remote).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertNotEqual(
            self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED"
        )

    def test_completion_response_rejects_wrong_session_only(self) -> None:
        self._assert_completion_conflict(
            completion_response_factory=lambda _session_id, manifest: ManifestCompletionResponse(
                session_id=uuid4(),
                ingest_status=IngestStatus.INGESTED,
                manifest_sha256=canonical_sha256(manifest),
                manifest_object_key="test/manifest.json",
                eligibility_reason="test completion receipt",
                eligibility_policy_version="test/1",
                completed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )

    def test_completion_response_rejects_wrong_manifest_digest_only(self) -> None:
        self._assert_completion_conflict(
            completion_response_factory=lambda session_id, _manifest: ManifestCompletionResponse(
                session_id=session_id,
                ingest_status=IngestStatus.INGESTED,
                manifest_sha256="0" * 64,
                manifest_object_key="test/manifest.json",
                eligibility_reason="test completion receipt",
                eligibility_policy_version="test/1",
                completed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )

    def test_completion_response_rejects_wrong_ingest_status_only(self) -> None:
        self._assert_completion_conflict(
            completion_response_factory=lambda session_id, manifest: ManifestCompletionResponse(
                session_id=session_id,
                ingest_status=IngestStatus.RECEIVING,
                manifest_sha256=canonical_sha256(manifest),
                manifest_object_key="test/manifest.json",
                eligibility_reason="test completion receipt",
                eligibility_policy_version="test/1",
                completed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )

    def test_final_completion_status_rejects_wrong_session_only(self) -> None:
        self._assert_completion_conflict(
            completion_status=SessionStatusResponse(
                session_id=uuid4(),
                validity_status=ValidityStatus.VALID,
                ingest_status=IngestStatus.INGESTED,
            )
        )

    def test_lost_complete_response_reconciles_after_restart_without_duplicates(
        self,
    ) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.lose_complete_response_once = True
        clock = _Clock()

        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.DEFERRED,
        )
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")
        self.assertTrue(sealed.path.exists())
        self.store.close()
        self.store = StateStore(
            self.root / "state.sqlite3", SensitiveBlobCodec(self.keys)
        )
        self.store.recover_interrupted_state(recovered_at_ns=2_000_000_000)
        clock.value = 2_000_000_000

        _, retry_at_ns, _ = self.store.sync_handoff_retry_state(str(self.session_id))
        assert retry_at_ns is not None
        self.assertGreater(retry_at_ns, clock.value)
        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.IDLE,
        )
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")

        clock.value = retry_at_ns
        outcome = self._queue(remote, clock=clock).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFIRMED)
        self.assertEqual(remote.put_calls, [0])
        self.assertEqual(len(remote.subject_keys), 1)
        self.assertEqual(len(remote.consent_keys), 1)
        self.assertEqual(len(remote.session_keys), 1)
        self.assertEqual(len(remote.complete_keys), 1)
        self.assertTrue(sealed.path.exists())

    def test_restart_preserves_foundation_backoff_and_retry_after_deadlines(self) -> None:
        """A restart must not lease durable backoff work before its due time."""

        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [
            UploadRetryable("temporary"),
            UploadRetryable("rate limited", retry_after_seconds=60.0),
        ]
        clock = _Clock()

        self.assertIs(
            self._queue(remote, clock=clock).upload_next(
                _Tokens()
            ),
            UploadCycleOutcome.DEFERRED,
        )
        self.assertEqual(
            self.store.sync_handoff_retry_state(str(self.session_id)),
            (1, 6_000_000_000, "E-SYN-001"),
        )

        self.store.close()
        self.store = StateStore(
            self.root / "state.sqlite3", SensitiveBlobCodec(self.keys)
        )
        self.store.recover_interrupted_state(recovered_at_ns=2_000_000_000)
        clock.value = 2_000_000_000
        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.IDLE,
        )
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")

        clock.value = 6_000_000_000
        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.DEFERRED,
        )
        self.assertEqual(
            self.store.sync_handoff_retry_state(str(self.session_id)),
            (2, 66_000_000_000, "E-SYN-001"),
        )

        self.store.close()
        self.store = StateStore(
            self.root / "state.sqlite3", SensitiveBlobCodec(self.keys)
        )
        self.store.recover_interrupted_state(recovered_at_ns=4_000_000_000)
        clock.value = 4_000_000_000
        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.IDLE,
        )
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")

    def test_first_retry_uses_foundation_delay_without_jitter(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [UploadRetryable("temporary")]
        clock = _Clock()

        self.assertIs(
            self._queue(remote, clock=clock).upload_next(_Tokens()),
            UploadCycleOutcome.DEFERRED,
        )

        self.assertEqual(
            self.store.sync_handoff_retry_state(str(self.session_id)),
            (1, 6_000_000_000, "E-SYN-001"),
        )

    def test_retry_delay_uses_durable_attempt_count_without_jitter(
        self,
    ) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [
            UploadRetryable("temporary"),
            UploadRetryable("temporary"),
        ]
        clock = _Clock()
        queue = self._queue(
            remote,
            clock=clock,
        )

        self.assertIs(queue.upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
        attempt, due_ns, error_code = self.store.sync_handoff_retry_state(
            str(self.session_id)
        )
        self.assertEqual((attempt, due_ns, error_code), (1, 6_000_000_000, "E-SYN-001"))

        assert due_ns is not None
        clock.value = due_ns
        self.assertIs(queue.upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
        attempt, due_ns, error_code = self.store.sync_handoff_retry_state(
            str(self.session_id)
        )
        self.assertEqual(
            (attempt, due_ns, error_code),
            (2, 16_000_000_000, "E-SYN-001"),
        )

    def test_retry_delay_caps_and_larger_retry_after_wins(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [UploadRetryable("temporary")] * 12
        clock = _Clock()
        queue = self._queue(remote, clock=clock)

        for expected_delay in (5, 10, 20, 40, 80, 160, 320, 640, 900, 900, 900, 900):
            before = clock.value
            self.assertIs(queue.upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
            _attempt, due_ns, _error_code = self.store.sync_handoff_retry_state(
                str(self.session_id)
            )
            assert due_ns is not None
            self.assertEqual(due_ns - before, expected_delay * 1_000_000_000)
            clock.value = due_ns
        self.assertEqual(due_ns - before, 900_000_000_000)

        remote.failures["status"] = [
            UploadRetryable("rate limited", retry_after_seconds=1_200.0)
        ]
        before = clock.value
        self.assertIs(queue.upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
        _attempt, due_ns, _error_code = self.store.sync_handoff_retry_state(
            str(self.session_id)
        )
        self.assertEqual(due_ns, before + 1_200_000_000_000)

    def test_extended_offline_retry_count_stays_capped_then_recovers(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [UploadRetryable("offline")] * 100
        clock = _Clock()
        for attempt in range(1, 101):
            before = clock.value
            self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
            count, due_ns, _ = self.store.sync_handoff_retry_state(str(self.session_id))
            self.assertEqual(count, attempt)
            if attempt >= 9:
                self.assertEqual(due_ns, before + 900_000_000_000)
            clock.value = due_ns
        self.store.close()
        self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
        self.store.recover_interrupted_state(recovered_at_ns=clock.value)
        self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)
        self.assertEqual(remote.put_calls, [0])
        self.assertEqual(remote.received[0][1], sealed.path.read_bytes())

    def test_http_retry_after_unconditionally_sets_the_durable_deadline(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        clock = _Clock()
        # Preserve the nanosecond clock remainder when adapting datetime policy.
        clock.value = 1_700_000_000_123_456_789
        for header, delay in (("0", 0), ("1", 1), ("1200", 1200)):
            with self.subTest(retry_after=header):
                client = HttpIngestionClient(
                    "https://cloud.test",
                    terminal_id=uuid4(),
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(429, headers={"Retry-After": header})
                    ),
                )
                try:
                    queue = PersistentUploadQueue(
                        self.store, self.root, self.keys, client, now_ns=clock
                    )
                    self.assertIs(queue.upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
                finally:
                    client.close()
                _, due_ns, _ = self.store.sync_handoff_retry_state(str(self.session_id))
                # The queue stores the deadline as a datetime: microsecond resolution.
                self.assertEqual(due_ns, (clock.value + delay * 1_000_000_000) // 1000 * 1000)
                clock.value = due_ns
        self.assertIs(self._queue(_IngestionService(), clock=clock).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)

    def test_fault_sequence_reconciles_immutable_upload_after_restart(self) -> None:
        """Virtual slow network, disconnect, reordered receipts and replayed completion."""
        sealed = tuple(self._seal(index) for index in range(3))
        self._commit(*sealed)
        clock = _Clock()

        class FaultyService(_IngestionService):
            lose_put_response = True
            replay_completion = None
            receipt_orders = []

            def _fail_if_requested(self, operation):
                clock.value += 2_000_000_000  # elapsed response time, without wall-clock sleeps
                super()._fail_if_requested(operation)

            def put_segment(self, *args):
                response = super().put_segment(*args)
                if response.index == 1 and self.lose_put_response:
                    self.lose_put_response = False
                    raise UploadRetryable("slow response lost after server persisted segment")
                return response

            def list_segments(self, *args):
                response = super().list_segments(*args)
                received = tuple(reversed(response.received))
                self.receipt_orders.append(tuple(item.index for item in received))
                return response.model_copy(update={"received": received})

            def complete_session(self, *args):
                if self.replay_completion is not None:
                    self.complete_keys.append(args[-1])
                    self.status = SessionStatusResponse(
                        session_id=args[1], validity_status=ValidityStatus.VALID,
                        ingest_status=IngestStatus.INGESTED,
                    )
                    return self.replay_completion
                self.replay_completion = super().complete_session(*args)
                # The completion receipt is accepted, but the status read is stale.
                self.status = SessionStatusResponse(
                    session_id=args[1], validity_status=ValidityStatus.UNKNOWN,
                    ingest_status=IngestStatus.RECEIVING, retry_after_seconds=1,
                )
                return self.replay_completion

        remote = FaultyService()
        remote.failures["status"] = [UploadRetryable("disconnected")]
        for attempt, delay in enumerate((5, 10, 1), start=1):
            self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.DEFERRED)
            self.assertEqual(
                self.store.sync_handoff_retry_state(str(self.session_id)),
                (attempt, clock.value + delay * 1_000_000_000, "E-SYN-001"),
            )
            due_ns = clock.value + delay * 1_000_000_000
            self.store.close()
            self.store = StateStore(self.root / "state.sqlite3", SensitiveBlobCodec(self.keys))
            self.store.recover_interrupted_state(recovered_at_ns=clock.value)
            calls_before = list(remote.calls)
            clock.value = due_ns - 1
            self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.IDLE)
            self.assertEqual(remote.calls, calls_before)
            clock.value = due_ns

        self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.CONFIRMED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CLOUD_CONFIRMED")
        self.assertEqual(remote.put_calls, [0, 1, 2])
        self.assertIn((1, 0), remote.receipt_orders)
        self.assertIn((2, 1, 0), remote.receipt_orders)
        self.assertEqual(len(remote.manifests), 1)
        self.assertEqual(len(remote.complete_keys), 2)
        self.assertEqual(len(set(remote.complete_keys)), 1)
        for keys in (remote.subject_keys, remote.consent_keys, remote.session_keys):
            self.assertEqual(len(set(keys)), 1)
        self.assertEqual(tuple(item.index for item in remote.manifests[0].segments), (0, 1, 2))
        for index, segment in enumerate(sealed):
            payload = segment.path.read_bytes()
            self.assertEqual(remote.received[index][1], payload)
            self.assertEqual(remote.received[index][0].sha256, hashlib.sha256(payload).hexdigest())
        calls_before = list(remote.calls)
        self.assertIs(self._queue(remote, clock=clock).upload_next(_Tokens()), UploadCycleOutcome.IDLE)
        self.assertEqual(remote.calls, calls_before)

    def test_authentication_refreshes_once_and_restarts_with_the_new_token(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        remote = _IngestionService()
        remote.failures["status"] = [UploadAuthenticationRequired("expired")]
        tokens = _Tokens()

        outcome = self._queue(remote).upload_next(tokens)

        self.assertIs(outcome, UploadCycleOutcome.CONFIRMED)
        self.assertEqual(tokens.refresh_calls, 1)
        self.assertGreaterEqual(tokens.current_calls, 2)
        self.assertEqual(
            remote.calls[:3],
            ["status:first-access-token", "status:refreshed-access-token", "subject"],
        )

    def test_temporarily_unavailable_envelope_key_defers_instead_of_conflicting(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        original = self.keys.get_key
        self.keys.get_key = lambda: (_ for _ in ()).throw(  # type: ignore[method-assign]
            OSError("keychain is temporarily unavailable")
        )
        try:
            outcome = self._queue(_IngestionService()).upload_next(_Tokens())
        finally:
            self.keys.get_key = original  # type: ignore[method-assign]

        self.assertIs(outcome, UploadCycleOutcome.DEFERRED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")

    def test_temporarily_unavailable_segment_key_defers_instead_of_conflicting(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        original = self.keys.get_key
        calls = 0

        def unavailable_on_segment_decrypt() -> bytes:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("keychain is temporarily unavailable")
            return original()

        self.keys.get_key = unavailable_on_segment_decrypt  # type: ignore[method-assign]
        try:
            outcome = self._queue(_IngestionService()).upload_next(_Tokens())
        finally:
            self.keys.get_key = original  # type: ignore[method-assign]

        self.assertIs(outcome, UploadCycleOutcome.DEFERRED)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "RETRY_WAIT")

    def test_corrupt_encrypted_envelope_remains_a_conflict(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE sync_handoffs SET upload_envelope=? WHERE session_id=?",
                (b"not-an-encrypted-envelope", str(self.session_id)),
            )

        outcome = self._queue(_IngestionService()).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")

    def test_local_length_failure_conflicts_without_deleting_data(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        sealed.path.write_bytes(sealed.path.read_bytes() + b"x")

        outcome = self._queue(_IngestionService()).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")
        self.assertTrue(sealed.path.exists())

    def test_local_digest_failure_conflicts_without_deleting_data(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        payload = bytearray(sealed.path.read_bytes())
        payload[-9] ^= 1
        sealed.path.write_bytes(payload)

        outcome = self._queue(_IngestionService()).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")
        self.assertTrue(sealed.path.exists())

    def test_local_path_failure_conflicts_without_reading_outside_repository(self) -> None:
        sealed = self._seal(0)
        self._commit(sealed)
        with self.store._connection:
            self.store._connection.execute(
                "UPDATE segments SET relative_path='../outside.ffps' WHERE session_id=?",
                (str(self.session_id),),
            )

        outcome = self._queue(_IngestionService()).upload_next(_Tokens())

        self.assertIs(outcome, UploadCycleOutcome.CONFLICT)
        self.assertEqual(self.store.sync_handoff_state(str(self.session_id)), "CONFLICT")
        self.assertTrue(sealed.path.exists())


class HttpIngestionClientTests(unittest.TestCase):
    def test_subject_resolution_uses_read_only_lookup_without_idempotency_key(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(404, json={"error": {"code": "E-SUB-404"}})

        client = HttpIngestionClient(
            "https://cloud.test", terminal_id=uuid4(),
            transport=httpx.MockTransport(handler),
        )
        try:
            result = client.resolve_subject(
                "access-token",
                SubjectResolveRequest(issuer="INSTITUTION", id_type="MEDICAL_RECORD_NUMBER", external_id="test-123"),
            )
        finally:
            client.close()

        self.assertIsNone(result)
        self.assertEqual(seen[0].url.path, "/v1/subjects/resolve")
        self.assertNotIn("idempotency-key", seen[0].headers)

    def test_http_client_ignores_environment_proxy_and_certificate_overrides(self) -> None:
        terminal_id = uuid4()
        with patch("client.sync.persistent_upload.httpx.Client") as constructor:
            HttpIngestionClient("https://cloud.test", terminal_id=terminal_id)

        self.assertIs(constructor.call_args.kwargs["trust_env"], False)

    def test_request_carries_the_bound_terminal_identity(self) -> None:
        terminal_id = uuid4()
        session_id = uuid4()
        observed_headers: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed_headers.update(request.headers)
            return httpx.Response(
                201,
                json={
                    "data": {
                        "session_id": str(session_id),
                        "ingest_status": "RECEIVING",
                        "idempotent_replay": False,
                    }
                },
            )

        client = HttpIngestionClient(
            "https://cloud.test",
            terminal_id=terminal_id,
            transport=httpx.MockTransport(handler),
        )
        try:
            response = client.create_session(
                "access-token",
                SessionCreateRequest(
                    session_id=session_id,
                    subject_uuid=uuid4(),
                    consent_record_id=uuid4(),
                    site_id=None,
                    terminal_id=terminal_id,
                    client_installation_id=terminal_id,
                    device_id=uuid4(),
                    test_protocol=CloudTestProtocol(
                        id="standard-screening", version="1.0"
                    ),
                    versions={
                        "app": "0.1.0",
                        "protocol_profile": "do-p4864/1",
                        "payload_schema": "raw-segment/1",
                        "calibration": "calibration/1",
                    },
                    started_at=datetime.now(UTC),
                ),
                "session:stable",
            )
        finally:
            client.close()

        self.assertEqual(response.session_id, session_id)
        self.assertEqual(observed_headers["x-terminal-id"], str(terminal_id))
        self.assertEqual(observed_headers["authorization"], "Bearer access-token")

    def test_session_create_retries_once_with_legacy_wire_shape_after_generic_422(self) -> None:
        terminal_id = uuid4()
        session_id = uuid4()
        payloads: list[dict[str, object]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                return httpx.Response(
                    422,
                    json={
                        "error": {
                            "code": "E-API-422",
                            "message": "contract mismatch",
                            "retryable": False,
                            "action": "FIX_REQUEST",
                            "details": {},
                        }
                    },
                )
            return httpx.Response(
                201,
                json={
                    "data": {
                        "session_id": str(session_id),
                        "ingest_status": "RECEIVING",
                        "idempotent_replay": False,
                    }
                },
            )

        client = HttpIngestionClient(
            "https://cloud.test",
            terminal_id=terminal_id,
            transport=httpx.MockTransport(handler),
        )
        request = SessionCreateRequest(
            session_id=session_id,
            subject_uuid=uuid4(),
            consent_record_id=uuid4(),
            site_id=None,
            terminal_id=terminal_id,
            client_installation_id=terminal_id,
            device_id=uuid4(),
            test_protocol=CloudTestProtocol(id="standard-screening", version="1.0"),
            versions={
                "app": "0.1.0",
                "protocol_profile": "do-p4864/1",
                "payload_schema": "raw-segment/1",
                "calibration": "calibration/1",
            },
            started_at=datetime.now(UTC),
        )
        try:
            response = client.create_session("access-token", request, "session:stable")
        finally:
            client.close()

        self.assertEqual(response.session_id, session_id)
        self.assertEqual(len(payloads), 2)
        self.assertIn("client_installation_id", payloads[0])
        self.assertNotIn("client_installation_id", payloads[1])

    def test_session_create_does_not_downgrade_non_schema_422(self) -> None:
        terminal_id = uuid4()
        calls = 0

        def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                422,
                json={
                    "error": {
                        "code": "E-CLD-422",
                        "message": "segment validation failure",
                        "retryable": False,
                        "action": "RESEAL_SEGMENT",
                        "details": {},
                    }
                },
            )

        client = HttpIngestionClient(
            "https://cloud.test",
            terminal_id=terminal_id,
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(UploadBlocked):
                client.create_session(
                    "access-token",
                    SessionCreateRequest(
                        session_id=uuid4(), subject_uuid=uuid4(), consent_record_id=uuid4(),
                        site_id=None, terminal_id=terminal_id,
                        client_installation_id=terminal_id, device_id=uuid4(),
                        test_protocol=CloudTestProtocol(id="standard-screening", version="1.0"),
                        versions={"app": "0.1.0", "protocol_profile": "do-p4864/1", "payload_schema": "raw-segment/1", "calibration": "calibration/1"},
                        started_at=datetime.now(UTC),
                    ),
                    "session:stable",
                )
        finally:
            client.close()

        self.assertEqual(calls, 1)

    def test_status_404_maps_to_none(self) -> None:
        client = HttpIngestionClient(
            "https://cloud.test",
            terminal_id=uuid4(),
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    404,
                    json={
                        "error": {
                            "code": "E-API-404",
                            "message": "not found",
                            "retryable": False,
                            "action": "NONE",
                            "details": {},
                        }
                    },
                )
            ),
        )
        try:
            self.assertIsNone(client.get_status("access-token", uuid4()))
        finally:
            client.close()

    def test_http_errors_are_typed_and_preserve_safe_cloud_codes(self) -> None:
        cases = (
            (401, UploadAuthenticationRequired, "E-AUT-401"),
            (409, UploadConflict, "E-SYN-409"),
            (422, UploadBlocked, "E-CLD-422"),
            (503, UploadRetryable, "E-SYN-503"),
        )
        for status_code, expected_type, error_code in cases:
            with self.subTest(status_code=status_code):
                client = HttpIngestionClient(
                    "https://cloud.test",
                    terminal_id=uuid4(),
                    transport=httpx.MockTransport(
                        lambda _request,
                        status_code=status_code,
                        error_code=error_code: httpx.Response(
                            status_code,
                            json={
                                "error": {
                                    "code": error_code,
                                    "message": "safe error",
                                    "retryable": status_code >= 500,
                                    "action": "RETRY" if status_code >= 500 else "SUPPORT",
                                    "details": {},
                                },
                                "meta": {"request_id": str(uuid4())},
                            },
                        )
                    ),
                )
                try:
                    with self.assertRaises(expected_type) as raised:
                        client.get_status("secret-token-not-for-errors", uuid4())
                finally:
                    client.close()
                self.assertEqual(raised.exception.error_code, error_code)
                self.assertNotIn("secret-token-not-for-errors", str(raised.exception))

    def test_retry_after_is_parsed_for_rate_limit(self) -> None:
        client = HttpIngestionClient(
            "https://cloud.test",
            terminal_id=uuid4(),
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    429,
                    headers={"Retry-After": "1200"},
                    json={
                        "error": {
                            "code": "E-SYN-429",
                            "message": "rate limited",
                            "retryable": True,
                            "action": "RETRY",
                            "details": {},
                        }
                    },
                )
            ),
        )
        try:
            with self.assertRaises(UploadRetryable) as raised:
                client.get_status("access-token", uuid4())
        finally:
            client.close()

        self.assertEqual(raised.exception.retry_after_seconds, 1_200.0)


if __name__ == "__main__":
    unittest.main()
