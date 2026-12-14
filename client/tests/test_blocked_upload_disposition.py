from dataclasses import replace
from uuid import uuid4

import pytest
from techflex_cloud_foundation import OperationState
from techflex_cloud_foundation.contracts.cloud import ValidityStatus

from client.spool.operation_queue import QUEUE_KIND
from client.sync.blocked_upload_disposition import (
    BlockedUploadRecord,
    ContractCompatibility,
    RollbackClassification,
    RollbackIncident,
    VerifiedRollbackBlock,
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
    assert classify_blocked_upload(
        replace(record, **changes), incident=incident, evidence=verified_block,
    ) is RollbackClassification.UNRELATED
