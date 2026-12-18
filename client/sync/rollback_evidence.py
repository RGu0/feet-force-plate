"""Consume a current, authenticated rollback observation; never persist it."""

from datetime import UTC, datetime, timedelta
import json
import re
import sqlite3
from uuid import UUID

import httpx
from techflex_cloud_foundation import OperationState
from techflex_cloud_foundation.contracts.cloud import ValidityStatus

from client.spool.operation_queue import QUEUE_KIND
from .blocked_upload_disposition import (
    BlockedUploadDisposition, ContractCompatibility, ExistingUploadChecks,
    RollbackClassification, RollbackIncident, VerifiedRollbackBlock,
    assess_blocked_upload,
)


UNKNOWN = BlockedUploadDisposition(RollbackClassification.CAUSE_UNKNOWN)
UNRELATED = BlockedUploadDisposition(RollbackClassification.UNRELATED)


def _unambiguous(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate evidence field")
    return obj


def _utc(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("expected UTC")
    return stamp


def _verify(raw, target, record, digest):
    envelope = json.loads(raw, object_pairs_hook=_unambiguous)
    data = envelope["data"]
    binding = {
        "target": target, "operation_id": str(record.operation_id),
        "session_id": str(UUID(record.session_id)),
        "attempt_count": record.attempt_count, "manifest_sha256": digest,
    }
    if (not isinstance(data, dict)
            or data.keys() != binding.keys() | {
                "incident_id", "expires_at", "compatibility", "cause_verified",
                "identity_matches", "authorized",
            }
            or type(data["attempt_count"]) is not int
            or any(data[k] != v for k, v in binding.items())
            or data["cause_verified"] is not True
            or data["identity_matches"] is not True
            or data["authorized"] is not True):
        return UNKNOWN
    now = datetime.now(UTC)
    observed = _utc(envelope["meta"]["server_time"])
    expires = _utc(data["expires_at"])
    if (not timedelta(0) < expires - observed <= timedelta(minutes=1) or now >= expires
            or abs(now - observed) > timedelta(minutes=1)):
        return UNKNOWN
    incident_id = UUID(data["incident_id"])
    if not incident_id.int:
        return UNKNOWN
    return assess_blocked_upload(
        record,
        incident=RollbackIncident(incident_id, ContractCompatibility(data["compatibility"])),
        evidence=VerifiedRollbackBlock(
            incident_id, record.operation_id, record.session_id, record.attempt_count,
        ),
        checks=ExistingUploadChecks(record, identity_matches=True, authorized=True),
    )


def _binding(session):
    return (UUID(str(session.tenant_id)), UUID(str(session.account_id)),
            UUID(str(session.client_installation_id)))


class RollbackEvidenceReader:
    def __init__(self, store, client, access, session):
        self._store = store
        self._client = client
        self._access = access
        try:
            self._owner = _binding(session)
        except (AttributeError, TypeError, ValueError):
            self._owner = None

    def read(self, session_id: str) -> BlockedUploadDisposition:
        try:
            snapshot = self._store.blocked_upload_snapshot(session_id)
            if snapshot is None:
                return UNKNOWN
            record, digest = snapshot
            if (record.kind != QUEUE_KIND or record.state is not OperationState.BLOCKED
                    or record.validity not in (ValidityStatus.INVALID, ValidityStatus.INCOMPLETE)):
                return UNRELATED
            if (not digest or not re.fullmatch("[0-9a-f]{64}", digest)
                    or record.attempt_count < 1 or not self._client.rollback_target):
                return UNKNOWN
            current = self._access.peek_upload_session()
            if current is None or not current.access_token or _binding(current) != self._owner:
                return UNKNOWN
            raw = self._client.rollback_evidence(current.access_token, record, digest)
            if (not raw or self._store.blocked_upload_snapshot(session_id) != snapshot
                    or self._access.peek_upload_session() is not current):
                return UNKNOWN
            return _verify(raw, self._client.rollback_target, record, digest)
        except (httpx.HTTPError, sqlite3.Error, ValueError, KeyError, TypeError,
                AttributeError, OverflowError, RecursionError, RuntimeError):
            return UNKNOWN
