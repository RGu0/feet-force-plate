from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from dataclasses import replace
import sqlite3
from uuid import UUID, uuid4

import numpy as np
import httpx
import pytest
from techflex_cloud_foundation import OperationState
from techflex_cloud_foundation.contracts.cloud import ValidityStatus

from client.device.protocol import RawFrame
from client.sync import runtime
from client.spool.operation_queue import QUEUE_KIND
from client.spool.segments import ImmutableSegmentWriter
from client.spool.state_store import SensitiveBlobCodec, StateStore, ValidSegmentRecord
from client.sync.blocked_upload_disposition import (
    BlockedUploadDisposition,
    BlockedUploadRecord,
    ContractCompatibility,
    DispositionHint,
    DispositionRole,
    ExistingUploadChecks,
    RollbackClassification,
    RollbackIncident,
    VerifiedRollbackBlock,
    assess_blocked_upload,
    classify_blocked_upload,
)


@pytest.fixture(params=[ValidityStatus.INVALID, ValidityStatus.INCOMPLETE])
def record(request):
    return BlockedUploadRecord(
        operation_id=uuid4(),
        kind=QUEUE_KIND,
        session_id=str(uuid4()),
        state=OperationState.BLOCKED,
        attempt_count=1,
        validity=request.param,
    )


@pytest.fixture
def incident():
    return RollbackIncident(uuid4(), ContractCompatibility.RESTORED)


@pytest.fixture
def verified_block(record, incident):
    return VerifiedRollbackBlock(
        incident.incident_id, record.operation_id, record.session_id, record.attempt_count
    )


@pytest.mark.parametrize(
    ("compatibility", "expected"),
    [
        (ContractCompatibility.INCOMPATIBLE, RollbackClassification.STILL_INCOMPATIBLE),
        (ContractCompatibility.RESTORED, RollbackClassification.RESTORED_VERIFIED),
        (ContractCompatibility.UNKNOWN, RollbackClassification.CAUSE_UNKNOWN),
    ],
)
def test_distinguishes_compatibility_with_verified_cause(
    record, incident, verified_block, compatibility, expected,
):
    assessed = replace(incident, compatibility=compatibility)
    assert classify_blocked_upload(record, incident=assessed, evidence=verified_block) is expected


def test_blocked_state_alone_is_not_rollback_evidence(record, incident):
    assert classify_blocked_upload(record, incident=incident) is RollbackClassification.CAUSE_UNKNOWN


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("incident_id", uuid4()),
        ("operation_id", uuid4()),
        ("session_id", str(uuid4())),
        ("attempt_count", 2),
    ],
)
def test_evidence_must_match_incident_and_exact_queue_attempt(
    record, incident, verified_block, field, value,
):
    mismatched = replace(verified_block, **{field: value})
    assert classify_blocked_upload(
        record, incident=incident, evidence=mismatched,
    ) is RollbackClassification.CAUSE_UNKNOWN


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "another-operation"},
        {"state": OperationState.RETRY_WAIT},
        {"state": OperationState.CONFLICT},
        {"validity": ValidityStatus.VALID},
    ],
)
def test_unrelated_records_stay_out_of_scope(record, incident, verified_block, changes):
    unrelated = replace(record, **changes)
    assert assess_blocked_upload(
        unrelated, incident=incident, evidence=verified_block,
        checks=ExistingUploadChecks(unrelated, identity_matches=True, authorized=True),
    ) == BlockedUploadDisposition(RollbackClassification.UNRELATED)


@pytest.mark.parametrize(
    ("compatibility", "verified", "expected"),
    [
        (ContractCompatibility.INCOMPATIBLE, True, RollbackClassification.STILL_INCOMPATIBLE),
        (ContractCompatibility.UNKNOWN, True, RollbackClassification.CAUSE_UNKNOWN),
        (ContractCompatibility.RESTORED, False, RollbackClassification.CAUSE_UNKNOWN),
    ],
)
def test_positive_checks_cannot_override_missing_recovery_or_cause(
    record, incident, verified_block, compatibility, verified, expected,
):
    assert assess_blocked_upload(
        record, incident=replace(incident, compatibility=compatibility),
        evidence=verified_block if verified else None,
        checks=ExistingUploadChecks(record, identity_matches=True, authorized=True),
    ) == BlockedUploadDisposition(expected)


@pytest.mark.parametrize("denial", ["missing", "identity", "authorization", "other_record"])
def test_recovered_and_verified_still_requires_existing_checks(record, incident, verified_block, denial):
    checks = {
        "missing": None,
        "identity": ExistingUploadChecks(record, identity_matches=False, authorized=True),
        "authorization": ExistingUploadChecks(record, identity_matches=True, authorized=False),
        "other_record": ExistingUploadChecks(
            replace(record, session_id=str(uuid4())), identity_matches=True, authorized=True,
        ),
    }[denial]
    assert assess_blocked_upload(
        record, incident=incident, evidence=verified_block, checks=checks,
    ) == BlockedUploadDisposition(RollbackClassification.RESTORED_VERIFIED)


class _SyntheticKeys:
    def get_key(self) -> bytes:
        return b"s" * 32


@pytest.fixture(params=[ValidityStatus.INVALID, ValidityStatus.INCOMPLETE])
def blocked_capture(tmp_path, request):
    session_id, subject_id = str(uuid4()), str(uuid4())
    keys = _SyntheticKeys()
    writer = ImmutableSegmentWriter(
        tmp_path / "sessions", session_id=session_id, key_provider=keys,
        versions={"payload_schema": "raw-segment/1"}, segment_duration_seconds=5.0,
    )
    writer.append(RawFrame(
        values=np.full((48, 64), 17, dtype=np.uint8),
        host_monotonic_ns=0, host_wall_time_ns=1,
        source_index=0, device_frame_seq=None, device_timestamp_ns=None,
        quality_flags=frozenset(),
    ))
    sealed = writer.close()
    database = tmp_path / "state.sqlite3"
    with closing(StateStore(database, SensitiveBlobCodec(keys))) as store:
        store.put_subject_ref(subject_id, b"synthetic")
        store.commit_valid_session(
            session_id, subject_uuid=subject_id, consent_id=None, versions_json=b"{}",
            started_at_ns=0, ended_at_ns=10_000, manifest_sha256="a" * 64,
            local_quality_outcome=request.param,
            segments=(ValidSegmentRecord(
                segment_id=sealed.segment_id, relative_path=str(sealed.path.relative_to(tmp_path)),
                byte_count=sealed.byte_count, sealed_at_ns=10_000,
            ),),
        )
        leased = store.lease_sync_handoff(now_ns=20_000)
        assert leased is not None and leased.session_id == session_id
        store.mark_sync_handoff_blocked(session_id, error_code="E-SYN-400")
    return database, sealed.path, session_id, request.param


def _queue_snapshot(database):
    # Test-only read: observe persisted queue facts without leasing a record again.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(
            """SELECT h.session_id, s.validity_status, o.operation_id, o.kind,
                      o.state, o.attempt_count, o.error_code, o.next_attempt_at,
                      o.payload_ref, o.payload_digest
               FROM sync_handoffs AS h JOIN sessions AS s USING (session_id)
               JOIN foundation_operations AS o USING (operation_id)"""
        ).fetchall()


def test_disposition_preserves_synthetic_queue_and_original_frames(blocked_capture, incident):
    database, segment, expected_session_id, expected_validity = blocked_capture
    before = _queue_snapshot(database)
    [(session_id, validity, operation_id, kind, state, attempt_count, error, *_)] = before
    assert (session_id, validity, state, error) == (
        expected_session_id, expected_validity.value, OperationState.BLOCKED.value, "E-SYN-400",
    )
    original_ciphertext = segment.read_bytes()
    record = BlockedUploadRecord(
        UUID(operation_id), kind, session_id, OperationState(state),
        attempt_count, ValidityStatus(validity),
    )
    verified = VerifiedRollbackBlock(incident.incident_id, record.operation_id, session_id, attempt_count)
    checks = ExistingUploadChecks(record, identity_matches=True, authorized=True)
    for _ in range(2):
        # Even with compatibility restored, this persisted generic error is no proof.
        assert assess_blocked_upload(record, incident=incident, checks=checks) == (
            BlockedUploadDisposition(RollbackClassification.CAUSE_UNKNOWN)
        )
        assert assess_blocked_upload(
            record, incident=incident, evidence=verified, checks=checks,
        ) == BlockedUploadDisposition(
            RollbackClassification.RESTORED_VERIFIED,
            DispositionRole.ON_SITE_OPERATOR,
            DispositionHint.CONFIRM_REUPLOAD,
        )
    assert _queue_snapshot(database) == before
    assert segment.read_bytes() == original_ciphertext


def test_packaged_evidence_reads_are_bound_and_side_effect_free(
    monkeypatch, blocked_capture, tmp_path,
):
    database, segment, session_id, _ = blocked_capture
    keys = _SyntheticKeys()
    settings = SimpleNamespace(base_url="https://integration.test:7443",
                               verify=True, integration_mode=True)
    owner = SimpleNamespace(tenant_id=str(uuid4()), account_id=str(uuid4()),
                            client_installation_id=str(uuid4()), access_token="synthetic")
    access = SimpleNamespace(peek_upload_session=lambda: owner)
    before = _queue_snapshot(database)
    ciphertext = segment.read_bytes()
    digest = "b" * 64
    now = datetime.now(UTC)
    data = dict(target=settings.base_url, incident_id=str(uuid4()), session_id=session_id,
                operation_id=before[0][2], attempt_count=before[0][5], manifest_sha256=digest,
                compatibility="restored", cause_verified=True, identity_matches=True,
                authorized=True, expires_at=(now + timedelta(seconds=45)).isoformat())
    payload = {"data": data, "meta": {"server_time": now.isoformat()}}
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == f"/v1/sessions/{session_id}/rollback-evidence"
        assert dict(request.url.params) == {
            "operation_id": before[0][2], "attempt_count": str(before[0][5]),
            "manifest_sha256": digest,
        }
        assert request.headers["Authorization"] == "Bearer synthetic"
        assert request.headers["X-Terminal-ID"] == owner.client_installation_id
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(runtime, "HttpIngestionClient", partial(
        runtime.HttpIngestionClient, transport=httpx.MockTransport(handle),
    ))
    unknown = BlockedUploadDisposition(RollbackClassification.CAUSE_UNKNOWN)
    with closing(StateStore(database, SensitiveBlobCodec(keys))) as store, closing(
        runtime.build_packaged_upload_runtime(tmp_path, settings, owner, access, keys, None, store)
    ) as packaged:
        read = partial(packaged.blocked_upload_disposition, session_id)
        assert read() == unknown and not requests
        store.record_expected_cloud_manifest_sha256(session_id, digest)
        writes = store._connection.total_changes
        for _ in range(2):
            assert read() == BlockedUploadDisposition(
                RollbackClassification.RESTORED_VERIFIED, DispositionRole.ON_SITE_OPERATOR,
                DispositionHint.CONFIRM_REUPLOAD,
            )
        assert len(requests) == 2
        payload["data"] = dict(data, compatibility="incompatible")
        assert read() == BlockedUploadDisposition(RollbackClassification.STILL_INCOMPATIBLE)
        for field, value in [
            ("target", "https://another.test:7443"), ("operation_id", str(uuid4())),
            ("session_id", str(uuid4())), ("attempt_count", True), ("attempt_count", 2),
            ("manifest_sha256", "c" * 64), ("cause_verified", False),
            ("identity_matches", False), ("authorized", 1), ("authorized", False),
            ("incident_id", ""), ("compatibility", "unknown"),
            ("expires_at", now.isoformat()), ("expires_at", (now + timedelta(days=1)).isoformat()),
        ]:
            payload["data"] = dict(data, **{field: value})
            assert read() == unknown
        payload["data"] = None
        assert read() == unknown
        payload["data"] = data
        sequence = iter((owner, None))
        access.peek_upload_session = lambda: next(sequence)
        assert read() == unknown
        count = len(requests)
        access.peek_upload_session = lambda: SimpleNamespace(
            **{**vars(owner), "account_id": str(uuid4())},
        )
        assert read() == unknown and len(requests) == count
        assert store._connection.total_changes == writes
    assert _queue_snapshot(database) == before
    assert segment.read_bytes() == ciphertext
