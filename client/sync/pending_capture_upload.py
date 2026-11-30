"""Upload a sealed integration capture and verify its pending-quality receipt."""

from __future__ import annotations

import hashlib
import base64
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from techflex_cloud_foundation.contracts.capture_grants import CaptureCredential, SessionAuthorization
from techflex_cloud_foundation.contracts.client_sync import FormalUploadEnvelope, canonical_sha256
from techflex_cloud_foundation.contracts.cloud import (
    IngestStatus,
    ManifestCompletionResponse,
    ManifestSegment,
    SegmentMetadata,
    SessionManifest,
)
from techflex_cloud_foundation.durability import atomic_write

from client.device.protocol import RawFrame
from client.device.stage_windows import CapturedStageWindow
from client.hardware_standardization.models import BaselineReference
from client.security.key_envelope import DualEnvelopeBlobCodec, ServerKeyset, TerminalKeyHandle
from client.spool.state_store import KeyProvider, SensitiveBlobCodec
from client.sync.pending_capture_artifact import seal_capture_segment
from client.sync.persistent_upload import (
    IngestionClient,
    HttpIngestionClient,
    PersistentUploadQueue,
    UploadConflict,
    UploadError,
    subject_key,
)

PAYLOAD_SCHEMA = "ffp-pending-raw-segment/1"
MANIFEST_SCHEMA = "ffp-pending-session-manifest/1"
RECEIPT_POLICY = "ffp-pending-completion-eligibility/1"


@dataclass(frozen=True, slots=True)
class PendingUploadSegment:
    metadata: SegmentMetadata
    payload: bytes


@dataclass(frozen=True, slots=True)
class PendingCaptureUpload:
    envelope: FormalUploadEnvelope
    credential: CaptureCredential
    manifest: SessionManifest
    segments: tuple[PendingUploadSegment, ...]

    @classmethod
    def seal(
        cls, envelope: FormalUploadEnvelope, credential: CaptureCredential,
        tenant_id: UUID, segments: tuple[tuple[RawFrame, ...], ...],
        *, ended_at: datetime, codec: DualEnvelopeBlobCodec, baseline: BaselineReference,
        stage_windows: tuple[CapturedStageWindow, ...],
    ) -> PendingCaptureUpload:
        if credential.session_id != envelope.session_id:
            raise ValueError("capture grant is for another session")
        sealed = []
        for index, frames in enumerate(segments):
            packet = seal_capture_segment(
                tenant_id, envelope.session_id, index, frames, codec=codec,
                baseline=baseline if index == 0 else None,
                stage_windows=stage_windows if index == 0 else (),
            )
            metadata = SegmentMetadata(
                segment_index=index, frame_count=len(frames),
                start_frame_index=frames[0].source_index,
                start_monotonic_ns=frames[0].host_monotonic_ns,
                end_monotonic_ns=max(frames[0].host_monotonic_ns + 1, frames[-1].host_monotonic_ns),
                compression="none", cipher="aes-256-gcm",
                sha256=hashlib.sha256(packet).hexdigest(), size_bytes=len(packet),
                payload_schema_version=PAYLOAD_SCHEMA,
            )
            sealed.append(PendingUploadSegment(metadata, packet))
        manifest = SessionManifest(
            schema_version=MANIFEST_SCHEMA, local_quality_outcome="UNKNOWN", ended_at=ended_at,
            segment_count=len(sealed),
            total_frames=sum(part.metadata.frame_count for part in sealed),
            total_bytes=sum(part.metadata.size_bytes for part in sealed),
            segments=tuple(ManifestSegment(
                index=part.metadata.segment_index, frame_count=part.metadata.frame_count,
                sha256=part.metadata.sha256, size_bytes=part.metadata.size_bytes,
            ) for part in sealed),
        )
        return cls(envelope, credential, manifest, tuple(sealed))

    def upload(self, client: IngestionClient, token: str) -> ManifestCompletionResponse:
        session_id = self.envelope.session_id
        digest = canonical_sha256(self.manifest)
        request = self.envelope.session_request()
        request = request.model_copy(update={
            "versions": request.versions.model_copy(update={"payload_schema": PAYLOAD_SCHEMA})
        })
        status = client.get_status(token, session_id)
        if status is not None and status.session_id != session_id:
            raise UploadConflict("pending status applies to another session")
        if status is None:
            subject = client.create_subject(token, self.envelope.subject, subject_key(self.envelope))
            consent = self.envelope.consent
            if subject.subject_uuid != consent.subject_uuid:
                raise UploadConflict("pending consent subject differs from the cloud subject")
            authorized = client.create_consent(token, consent, f"consent:{canonical_sha256(consent)}")
            if (
                authorized.consent_record_id != consent.consent_record_id
                or authorized.subject_uuid != consent.subject_uuid
                or authorized.policy_version != consent.policy_version
                or authorized.revoked_at is not None
            ):
                raise UploadConflict("pending consent binding differs from the cloud consent")
            created = client.create_session(
                token, request, f"session:{canonical_sha256(request)}",
                authorization=SessionAuthorization(
                    **self.credential.model_dump(), manifest_sha256=digest,
                ),
            )
            if created.session_id != session_id:
                raise UploadConflict("pending registration belongs to another session")
        elif status.ingest_status not in (IngestStatus.RECEIVING, IngestStatus.INGESTED):
            raise UploadConflict("pending cloud session cannot receive data")
        if status is None or status.ingest_status is not IngestStatus.INGESTED:
            for part in self.segments:
                acknowledgement = client.put_segment(token, session_id, part.metadata, part.payload)
                PersistentUploadQueue._require_acknowledgement(
                    acknowledgement, session_id=session_id, segment=part.metadata,
                )
        receipt = client.complete_session(token, session_id, self.manifest, f"pending:{digest}")
        PersistentUploadQueue._require_completion(
            receipt, session_id=session_id, manifest_sha256=digest,
        )
        if receipt.eligibility_policy_version != RECEIPT_POLICY:
            raise UploadConflict("server did not confirm pending-quality intake")
        return receipt


class PendingCaptureOutbox:
    """Keep encrypted upload bytes and a cloud receipt stable across retries."""

    def __init__(
        self, root: Path, *, storage_key: KeyProvider, client: HttpIngestionClient,
        terminal_key: TerminalKeyHandle, tenant_id: UUID,
    ) -> None:
        self._root = root
        self._cipher = SensitiveBlobCodec(storage_key)
        self._client = client
        self._terminal_key = terminal_key
        self._tenant_id = tenant_id
        self._lock = threading.RLock()
        self._next_retry = 0.0

    def submit(
        self, token: str, envelope: FormalUploadEnvelope, credential: CaptureCredential,
        segments: tuple[tuple[RawFrame, ...], ...], *, ended_at: datetime,
        baseline: BaselineReference, stage_windows: tuple[CapturedStageWindow, ...],
    ) -> ManifestCompletionResponse:
        session_id = envelope.session_id
        with self._lock:
            saved = self.receipt(session_id)
            if saved is not None:
                return saved
            pending = self._path(session_id, "upload")
            if not pending.exists():
                receiver = self._client.pending_review_receiver(token)
                package = PendingCaptureUpload.seal(
                    envelope, credential, self._tenant_id, segments,
                    ended_at=ended_at, baseline=baseline, stage_windows=stage_windows,
                    codec=DualEnvelopeBlobCodec(
                        server_keyset=ServerKeyset(
                            receiver.key_id, receiver.public_key_pem.encode("ascii"),
                        ),
                        terminal_key=self._terminal_key,
                    ),
                )
                self._write(package)
            return self._send(token, session_id)

    def receipt(self, session_id: UUID) -> ManifestCompletionResponse | None:
        path = self._path(session_id, "receipt")
        if not path.is_file():
            return None
        return ManifestCompletionResponse.model_validate_json(
            self._cipher.decrypt(path.read_bytes(), context=f"pending-receipt:{session_id}")
        )

    def queued(self, session_id: UUID) -> bool:
        return self._path(session_id, "upload").is_file()

    def retry_one(self, access_token: Callable[[], str]) -> None:
        with self._lock:
            if time.monotonic() < self._next_retry:
                return
            self._next_retry = time.monotonic() + 15
            for path in sorted(self._root.glob("*.upload")):
                session_id = UUID(path.stem)
                if self.receipt(session_id) is None:
                    try:
                        self._send(access_token(), session_id)
                    except UploadError:
                        continue
                    return

    def _path(self, session_id: UUID, kind: str) -> Path:
        return self._root / f"{session_id}.{kind}"

    def _write(self, package: PendingCaptureUpload) -> None:
        session_id = package.envelope.session_id
        record = {
            "envelope": package.envelope.model_dump(mode="json"),
            "credential": {
                **package.credential.model_dump(mode="json"),
                "token": package.credential.token.get_secret_value(),
            },
            "manifest": package.manifest.model_dump(mode="json"),
            "segments": [
                {
                    "metadata": part.metadata.model_dump(mode="json"),
                    "payload": base64.b64encode(part.payload).decode("ascii"),
                }
                for part in package.segments
            ],
        }
        self._root.mkdir(parents=True, exist_ok=True)
        atomic_write(self._path(session_id, "upload"), self._cipher.encrypt(
            json.dumps(record, allow_nan=False).encode(), context=f"pending-upload:{session_id}",
        ))

    def _send(self, token: str, session_id: UUID) -> ManifestCompletionResponse:
        path = self._path(session_id, "upload")
        record = json.loads(self._cipher.decrypt(
            path.read_bytes(), context=f"pending-upload:{session_id}",
        ))
        package = PendingCaptureUpload(
            FormalUploadEnvelope.model_validate(record["envelope"]),
            CaptureCredential.model_validate(record["credential"]),
            SessionManifest.model_validate(record["manifest"]),
            tuple(PendingUploadSegment(
                SegmentMetadata.model_validate(part["metadata"]),
                base64.b64decode(part["payload"], validate=True),
            ) for part in record["segments"]),
        )
        receipt = package.upload(self._client, token)
        atomic_write(self._path(session_id, "receipt"), self._cipher.encrypt(
            receipt.model_dump_json().encode(), context=f"pending-receipt:{session_id}",
        ))
        return receipt
