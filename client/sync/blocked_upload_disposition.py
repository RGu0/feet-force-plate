"""Read-only classification of queued captures affected by the 7443 rollback."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from techflex_cloud_foundation import OperationState
from techflex_cloud_foundation.contracts.cloud import ValidityStatus

from client.spool.operation_queue import QUEUE_KIND


class ContractCompatibility(StrEnum):
    UNKNOWN = "unknown"
    INCOMPATIBLE = "incompatible"
    RESTORED = "restored"


class RollbackClassification(StrEnum):
    UNRELATED = "unrelated"
    STILL_INCOMPATIBLE = "still_incompatible"
    CAUSE_UNKNOWN = "cause_unknown"
    RESTORED_VERIFIED = "restored_verified"


class DispositionRole(StrEnum):
    ON_SITE_OPERATOR = "on_site_operator"


class DispositionHint(StrEnum):
    CONFIRM_REUPLOAD = "confirm_reupload"


@dataclass(frozen=True, slots=True)
class BlockedUploadRecord:
    """Queue metadata only; no credential, frame data, or mutable store handle."""

    operation_id: UUID
    kind: str
    session_id: str
    state: OperationState
    attempt_count: int
    validity: ValidityStatus


@dataclass(frozen=True, slots=True)
class RollbackIncident:
    """The assessed 7443 rollback and compatibility for its upload target."""

    incident_id: UUID
    compatibility: ContractCompatibility


@dataclass(frozen=True, slots=True)
class VerifiedRollbackBlock:
    """Caller-attested causal evidence for one attempt in the specified incident.

    Only supply this after independently verifying that the old contract on the
    incident's target caused the block. A diagnostic code or coincident timing
    does not establish this. There is no evidence collection in this module.
    """

    incident_id: UUID
    operation_id: UUID
    session_id: str
    attempt_count: int


@dataclass(frozen=True, slots=True)
class ExistingUploadChecks:
    """Current identity and authorization results for the same queue snapshot.

    Only pass positive results from existing checks for this record and actor.
    This module does not perform those checks or consume credentials.
    """

    record: BlockedUploadRecord
    identity_matches: bool
    authorized: bool


@dataclass(frozen=True, slots=True)
class BlockedUploadDisposition:
    classification: RollbackClassification
    responsible_role: DispositionRole | None = None
    hint: DispositionHint | None = None


def classify_blocked_upload(
    record: BlockedUploadRecord,
    *,
    incident: RollbackIncident,
    evidence: VerifiedRollbackBlock | None = None,
) -> RollbackClassification:
    """Classify a snapshot without reading, leasing, or changing the queue."""

    if (
        record.kind != QUEUE_KIND
        or record.state is not OperationState.BLOCKED
        or record.validity not in (ValidityStatus.INVALID, ValidityStatus.INCOMPLETE)
    ):
        return RollbackClassification.UNRELATED
    if incident.compatibility is ContractCompatibility.INCOMPATIBLE:
        return RollbackClassification.STILL_INCOMPATIBLE
    if (
        incident.compatibility is ContractCompatibility.RESTORED
        and evidence is not None
        and evidence.incident_id == incident.incident_id
        and evidence.operation_id == record.operation_id
        and evidence.session_id == record.session_id
        and evidence.attempt_count == record.attempt_count
    ):
        return RollbackClassification.RESTORED_VERIFIED
    return RollbackClassification.CAUSE_UNKNOWN


def assess_blocked_upload(
    record: BlockedUploadRecord,
    *,
    incident: RollbackIncident,
    evidence: VerifiedRollbackBlock | None = None,
    checks: ExistingUploadChecks | None = None,
) -> BlockedUploadDisposition:
    """Return display guidance only, never permission to retry or upload."""

    classification = classify_blocked_upload(record, incident=incident, evidence=evidence)
    if (
        classification is RollbackClassification.RESTORED_VERIFIED
        and checks is not None
        and checks.record == record
        and checks.identity_matches is True
        and checks.authorized is True
    ):
        return BlockedUploadDisposition(
            classification, DispositionRole.ON_SITE_OPERATOR, DispositionHint.CONFIRM_REUPLOAD,
        )
    return BlockedUploadDisposition(classification)
