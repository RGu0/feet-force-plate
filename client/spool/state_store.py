"""SQLite state boundary for local sessions, quotas, recovery, and cleanup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Protocol
from uuid import UUID

from client.spool.operation_queue import (
    LEGACY_STATE_NAMES,
    datetime_from_ns,
    import_legacy_operation,
    new_operation,
    ns_from_datetime,
    purge_operation,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from techflex_cloud_foundation.contracts.capture_grants import CaptureCredential, LegacyMigrationBinding
from techflex_cloud_foundation.contracts.client_sync import (
    FormalUploadEnvelope,
    SubjectRecoveryAuthorization,
    canonical_sha256,
)
from techflex_cloud_foundation.contracts.cloud import ValidityStatus
from techflex_cloud_foundation import OperationState, ReliableOperation, SqliteOperationStore


SCHEMA_VERSION = 14
OFFLINE_LIMIT_NS = 24 * 60 * 60 * 1_000_000_000
PENDING_SESSION_LIMIT = 50
PENDING_BYTE_LIMIT = 2 * 1024 * 1024 * 1024


class KeyProvider(Protocol):
    """Key handle boundary implemented by an OS secure-storage adapter."""

    def get_key(self) -> bytes: ...


class KeyProviderUnavailable(RuntimeError):
    """The secure key handle exists but cannot be reached at this moment."""


class SensitiveBlobCodec:
    """AES-256-GCM envelope whose key is fetched, never persisted in SQLite."""

    def __init__(self, key_provider: KeyProvider) -> None:
        self._key_provider = key_provider

    def encrypt(self, plaintext: bytes, *, context: str) -> bytes:
        current = getattr(self._key_provider, "get_current_key", None)
        if current is None:
            key = self._load_key()
            prefix = b"\x01"
        else:
            version, key = current()
            if version < 1 or version > 2**32 - 1:
                raise ValueError("OS key version is invalid")
            prefix = b"\x02" + version.to_bytes(4, "big")
        if len(key) != 32:
            raise ValueError("OS key provider must return a 32-byte AES-256 key")
        nonce = os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, context.encode("utf-8"))
        return prefix + nonce + ciphertext

    def decrypt(self, envelope: bytes, *, context: str) -> bytes:
        if len(envelope) < 30:
            raise ValueError("unsupported or truncated sensitive blob envelope")
        if envelope[0] == 1:
            version_reader = getattr(self._key_provider, "get_key_for_version", None)
            key = self._load_key() if version_reader is None else version_reader(1)
            nonce_offset = 1
        elif envelope[0] == 2 and len(envelope) >= 34:
            version_reader = getattr(self._key_provider, "get_key_for_version", None)
            if version_reader is None:
                raise ValueError("versioned sensitive blob requires a versioned key provider")
            version = int.from_bytes(envelope[1:5], "big")
            if version < 1:
                raise ValueError("sensitive blob key version is invalid")
            key = version_reader(version)
            nonce_offset = 5
        else:
            raise ValueError("unsupported or truncated sensitive blob envelope")
        if len(key) != 32:
            raise ValueError("OS key provider must return a 32-byte AES-256 key")
        return AESGCM(key).decrypt(
            envelope[nonce_offset:nonce_offset + 12],
            envelope[nonce_offset + 12:],
            context.encode("utf-8"),
        )

    def _load_key(self) -> bytes:
        try:
            return self._key_provider.get_key()
        except KeyProviderUnavailable:
            raise
        except OSError as exc:
            raise KeyProviderUnavailable(
                "OS credential storage is temporarily unavailable"
            ) from exc


class GateReason(StrEnum):
    OFFLINE_TOO_LONG = "OFFLINE_TOO_LONG"
    PENDING_SESSION_LIMIT = "PENDING_SESSION_LIMIT"
    PENDING_BYTE_LIMIT = "PENDING_BYTE_LIMIT"
    INSUFFICIENT_DISK = "INSUFFICIENT_DISK"


@dataclass(frozen=True, slots=True)
class OfflineSnapshot:
    last_successful_online_ns: int | None
    pending_session_count: int
    pending_bytes: int


@dataclass(frozen=True, slots=True)
class NewTestDecision:
    allow_new_test: bool
    reasons: tuple[GateReason, ...]
    allow_current_test_finalize: bool = True
    allow_existing_report_view: bool = True
    allow_upload: bool = True


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    sessions_marked_incomplete: int
    uploads_requeued: int
    telemetry_requeued: int = 0
    sync_handoffs_requeued: int = 0


@dataclass(frozen=True, slots=True)
class CleanupCandidate:
    segment_id: str
    relative_path: str
    byte_count: int


@dataclass(frozen=True, slots=True)
class TelemetryEvent:
    event_id: str
    event_type: str
    schema_version: str
    payload_json: bytes
    state: str
    attempt_count: int
    created_at_ns: int


@dataclass(frozen=True, slots=True)
class StoredValidationResult:
    validation_run_id: str
    outcome: str
    reason: str | None


@dataclass(frozen=True, slots=True)
class ValidSegmentRecord:
    segment_id: str
    relative_path: str
    byte_count: int
    sealed_at_ns: int


@dataclass(frozen=True, slots=True)
class ValidArtifactRecord:
    artifact_id: str
    kind: str
    schema_version: str
    relative_path: str
    ciphertext_sha256: str
    byte_count: int


@dataclass(frozen=True, slots=True)
class ValidLocalStorageSnapshot:
    valid_session_count: int
    stored_bytes: int
    pending_handoff_count: int
    last_cloud_confirmed_at_ns: int | None


@dataclass(frozen=True, slots=True)
class SyncHandoff:
    """One durably leased capture upload handoff."""

    session_id: str
    subject_uuid: str
    consent_id: str | None
    started_at_ns: int
    ended_at_ns: int
    manifest_sha256: str
    attempt_count: int
    local_quality_outcome: ValidityStatus = ValidityStatus.VALID
    operation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class SyncHandoffSegment:
    segment_id: str
    relative_path: str
    byte_count: int


_MIGRATION_1 = """
CREATE TABLE IF NOT EXISTS subject_refs (
    subject_uuid TEXT PRIMARY KEY,
    encrypted_ref BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS consent_records (
    consent_id TEXT PRIMARY KEY,
    subject_uuid TEXT NOT NULL REFERENCES subject_refs(subject_uuid),
    encrypted_payload BLOB NOT NULL,
    recorded_at_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    subject_uuid TEXT NOT NULL REFERENCES subject_refs(subject_uuid),
    consent_id TEXT REFERENCES consent_records(consent_id),
    lifecycle_status TEXT NOT NULL,
    validity_status TEXT NOT NULL DEFAULT 'UNKNOWN',
    started_at_ns INTEGER NOT NULL,
    ended_at_ns INTEGER,
    versions_json BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS segments (
    segment_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    relative_path TEXT NOT NULL UNIQUE,
    byte_count INTEGER NOT NULL CHECK (byte_count >= 0),
    state TEXT NOT NULL,
    sealed_at_ns INTEGER NOT NULL,
    acknowledged_at_ns INTEGER,
    retain_until_ns INTEGER
);
CREATE TABLE IF NOT EXISTS upload_tasks (
    upload_task_id TEXT PRIMARY KEY,
    segment_id TEXT NOT NULL REFERENCES segments(segment_id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS report_versions (
    report_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    state TEXT NOT NULL,
    relative_path TEXT,
    PRIMARY KEY (report_id, version)
);
CREATE TABLE IF NOT EXISTS terminal_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    last_successful_online_ns INTEGER
);
INSERT OR IGNORE INTO terminal_state(singleton, last_successful_online_ns)
VALUES (1, NULL);
CREATE INDEX IF NOT EXISTS idx_segments_pending ON segments(state, session_id);
CREATE INDEX IF NOT EXISTS idx_segments_cleanup ON segments(state, retain_until_ns);
"""


_MIGRATION_2 = """
CREATE TABLE IF NOT EXISTS device_validation_runs (
    validation_run_id TEXT PRIMARY KEY,
    previous_validation_run_id TEXT,
    terminal_id TEXT NOT NULL,
    device_ref TEXT NOT NULL,
    attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
    outcome TEXT NOT NULL,
    reason TEXT,
    error_code TEXT,
    diagnostic_id TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    payload_json BLOB NOT NULL,
    started_at_ns INTEGER NOT NULL,
    completed_at_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telemetry_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    payload_json BLOB NOT NULL,
    state TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    created_at_ns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_validation_device_history
ON device_validation_runs(device_ref, completed_at_ns DESC, attempt_number DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_pending
ON telemetry_events(state, created_at_ns, event_id);
"""


_MIGRATION_3 = """
CREATE TABLE IF NOT EXISTS sync_handoffs (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    manifest_sha256 TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at_ns INTEGER NOT NULL,
    cloud_confirmed_at_ns INTEGER
);
CREATE INDEX IF NOT EXISTS idx_sync_handoffs_state
ON sync_handoffs(state, created_at_ns, session_id);
"""


_MIGRATION_4 = """
CREATE TABLE IF NOT EXISTS session_artifacts (
    artifact_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    relative_path TEXT NOT NULL UNIQUE,
    ciphertext_sha256 TEXT NOT NULL,
    byte_count INTEGER NOT NULL CHECK (byte_count >= 0)
);
CREATE INDEX IF NOT EXISTS idx_session_artifacts_session
ON session_artifacts(session_id, kind);
"""


_MIGRATION_6 = """
ALTER TABLE sync_handoffs ADD COLUMN supporting_local_analysis BLOB;
"""


class StateStore:
    """Thread-safe SQLite repository with explicit transaction boundaries."""

    def __init__(self, path: str | Path, codec: SensitiveBlobCodec) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._codec = codec
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._migrate()
        # Upload queue state lives in foundation's operation store on this very
        # connection, so a queue change commits or rolls back with the rest.
        self._queue = SqliteOperationStore.attach(self._connection)
        self._heal_queue()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    @property
    def journal_mode(self) -> str:
        with self._lock:
            row = self._connection.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower()

    @property
    def synchronous_level(self) -> int:
        """SQLite durability level; FULL is required for sealed-segment state."""

        with self._lock:
            row = self._connection.execute("PRAGMA synchronous").fetchone()
            return int(row[0])

    @property
    def busy_timeout_ms(self) -> int:
        """Bounded writer contention timeout used by the local state boundary."""

        with self._lock:
            row = self._connection.execute("PRAGMA busy_timeout").fetchone()
            return int(row[0])

    @property
    def schema_version(self) -> int:
        with self._lock:
            row = self._connection.execute("PRAGMA user_version").fetchone()
            return int(row[0])

    def table_names(self) -> set[str]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            return {str(row[0]) for row in rows}

    def _migrate(self) -> None:
        with self._lock, self._connection:
            version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema {version} is newer than supported {SCHEMA_VERSION}"
                )
            if version < 1:
                self._connection.executescript(_MIGRATION_1)
                self._connection.execute("PRAGMA user_version=1")
            if version < 2:
                self._connection.executescript(_MIGRATION_2)
                self._connection.execute("PRAGMA user_version=2")
            if version < 3:
                self._connection.executescript(_MIGRATION_3)
                self._connection.execute("PRAGMA user_version=3")
            if version < 4:
                self._connection.executescript(_MIGRATION_4)
                self._connection.execute("PRAGMA user_version=4")
            if version < 5:
                self._connection.execute("PRAGMA user_version=5")
            if version < 6:
                self._connection.executescript(_MIGRATION_6)
                self._connection.execute("PRAGMA user_version=6")
            if version < 7:
                columns = {
                    str(row[1])
                    for row in self._connection.execute(
                        "PRAGMA table_info(sync_handoffs)"
                    ).fetchall()
                }
                if "attempt_count" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs "
                        "ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
                    )
                if "next_attempt_at_ns" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs "
                        "ADD COLUMN next_attempt_at_ns INTEGER"
                    )
                self._connection.execute("PRAGMA user_version=7")
            if version < 8:
                columns = {
                    str(row[1])
                    for row in self._connection.execute(
                        "PRAGMA table_info(sync_handoffs)"
                    ).fetchall()
                }
                if "upload_envelope" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN upload_envelope BLOB"
                    )
                self._connection.execute("PRAGMA user_version=8")
            if version < 9:
                columns = {
                    str(row[1])
                    for row in self._connection.execute(
                        "PRAGMA table_info(sync_handoffs)"
                    ).fetchall()
                }
                if "last_error_code" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN last_error_code TEXT"
                    )
                self._connection.execute("PRAGMA user_version=9")
            if version < 10:
                columns = {
                    str(row[1]) for row in self._connection.execute(
                        "PRAGMA table_info(sync_handoffs)"
                    )
                }
                if "upload_credential" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN upload_credential BLOB"
                    )
                if "expected_cloud_manifest_sha256" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN expected_cloud_manifest_sha256 TEXT"
                    )
                self._connection.execute(
                    """CREATE TABLE IF NOT EXISTS subject_recovery_authorizations (
                        session_id TEXT PRIMARY KEY REFERENCES sync_handoffs(session_id),
                        encrypted_payload BLOB NOT NULL,
                        recorded_at_ns INTEGER NOT NULL
                    )"""
                )
                self._connection.execute("PRAGMA user_version=10")
            if version < 11:
                columns = {
                    str(row[1]) for row in self._connection.execute(
                        "PRAGMA table_info(sync_handoffs)"
                    )
                }
                if "upload_credential" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN upload_credential BLOB"
                    )
                if "expected_cloud_manifest_sha256" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN expected_cloud_manifest_sha256 TEXT"
                    )
                self._connection.execute(
                    """CREATE TABLE IF NOT EXISTS subject_recovery_authorizations (
                        session_id TEXT PRIMARY KEY REFERENCES sync_handoffs(session_id),
                        encrypted_payload BLOB NOT NULL,
                        recorded_at_ns INTEGER NOT NULL
                    )"""
                )
                self._connection.execute(
                    """CREATE TABLE IF NOT EXISTS subject_recovery_authorization_history (
                        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL REFERENCES sync_handoffs(session_id),
                        encrypted_payload BLOB NOT NULL,
                        recorded_at_ns INTEGER NOT NULL,
                        replaced_at_ns INTEGER NOT NULL
                    )"""
                )
                self._connection.execute("PRAGMA user_version=11")
            if version < 12:
                self._connection.execute(
                    """CREATE TABLE IF NOT EXISTS legacy_migration_bindings (
                        session_id TEXT PRIMARY KEY REFERENCES sync_handoffs(session_id),
                        encrypted_payload BLOB NOT NULL,
                        recorded_at_ns INTEGER NOT NULL
                    )"""
                )
                self._connection.executescript(
                    """CREATE TRIGGER IF NOT EXISTS immutable_legacy_migration_binding_update
                       BEFORE UPDATE ON legacy_migration_bindings BEGIN
                         SELECT RAISE(ABORT, 'legacy migration binding is append-only');
                       END;
                       CREATE TRIGGER IF NOT EXISTS immutable_legacy_migration_binding_delete
                       BEFORE DELETE ON legacy_migration_bindings BEGIN
                         SELECT RAISE(ABORT, 'legacy migration binding is append-only');
                       END;"""
                )
                self._connection.execute("PRAGMA user_version=12")
            if version < 13:
                self._migrate_upload_queue_to_operations()
                self._connection.execute("PRAGMA user_version=13")
            if version < 14:
                # Some deployed databases carried v13 without both capture-handoff
                # columns. Repair the actual schema instead of rerunning queue import.
                if not self._connection.in_transaction:
                    self._connection.execute("BEGIN IMMEDIATE")
                columns = {
                    row[1] for row in self._connection.execute("PRAGMA table_info(sync_handoffs)")
                }
                if "upload_credential" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN upload_credential BLOB"
                    )
                if "expected_cloud_manifest_sha256" not in columns:
                    self._connection.execute(
                        "ALTER TABLE sync_handoffs ADD COLUMN expected_cloud_manifest_sha256 TEXT"
                    )
                self._connection.execute("PRAGMA user_version=14")

    def _migrate_upload_queue_to_operations(self) -> None:
        """v12 to v13: move each handoff's queue state into the operation store.

        In place and without clearing the queue (clearing would break the
        capacity gate's pending counts).  Row data is imported in one
        transaction (it starts at the first insert); the DDL before it
        (creating ``foundation_operations``, adding ``operation_id``) commits on
        its own in Python's sqlite3.  A failure therefore never leaves data
        half-migrated: the database stays at v12 with its legacy columns, plus
        at most an empty ``foundation_operations`` table and an unused
        ``operation_id`` column, and the next open completes the migration.
        """

        SqliteOperationStore.attach(self._connection)  # creates foundation_operations
        columns = {
            str(row[1]) for row in self._connection.execute("PRAGMA table_info(sync_handoffs)")
        }
        if "operation_id" not in columns:
            self._connection.execute("ALTER TABLE sync_handoffs ADD COLUMN operation_id TEXT")
        # A database that already lost the legacy columns has nothing to import;
        # any handoff still without an operation is queued by `_heal_queue`.
        rows = [] if "state" not in columns else self._connection.execute(
            """SELECT session_id, manifest_sha256, state, created_at_ns, attempt_count,
                next_attempt_at_ns, last_error_code
            FROM sync_handoffs WHERE operation_id IS NULL ORDER BY created_at_ns, session_id"""
        ).fetchall()
        for row in rows:
            operation = new_operation(str(row[0]), str(row[1]), int(row[3]))
            next_attempt_at_ns = None if row[5] is None else int(row[5])
            if str(row[2]) == "RETRY_WAIT" and next_attempt_at_ns is None:
                # v12 leased a RETRY_WAIT row with no deadline at once (rows written
                # before schema v7 have none); the operation store would never
                # lease it, so give it a deadline in the past (the epoch: always due).
                next_attempt_at_ns = 0
            import_legacy_operation(
                self._connection,
                operation,
                legacy_state=str(row[2]),
                attempt_count=int(row[4]),
                next_attempt_at_ns=next_attempt_at_ns,
                error_code=None if row[6] is None else str(row[6]),
            )
            self._connection.execute(
                "UPDATE sync_handoffs SET operation_id=? WHERE session_id=?",
                (str(operation.operation_id), row[0]),
            )
        self._connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_handoffs_operation "
            "ON sync_handoffs(operation_id)"
        )
        self._connection.execute("DROP INDEX IF EXISTS idx_sync_handoffs_state")
        for column in ("state", "attempt_count", "next_attempt_at_ns", "last_error_code"):
            if column in columns:
                self._connection.execute(f"ALTER TABLE sync_handoffs DROP COLUMN {column}")

    def _heal_queue(self) -> None:
        """Give any handoff without a queue entry one, so no upload is ever forgotten.

        A handoff row without an operation, or whose operation row is missing,
        is re-queued as ready (the server treats a repeated upload of the same
        manifest as idempotent), unless it carries a cloud receipt time, in
        which case it stays confirmed.  A parked (blocked or conflict) state
        cannot be recovered and returns to ready.
        """

        with self._lock, self._connection:
            rows = self._connection.execute(
                """SELECT session_id, manifest_sha256, created_at_ns, operation_id,
                    cloud_confirmed_at_ns FROM sync_handoffs"""
            ).fetchall()
            awaiting_decisions: set[str] = set()
            if any(row[3] is None for row in rows) and "sessions" in self.table_names():
                awaiting_decisions = {
                    str(row[0]) for row in self._connection.execute(
                        """SELECT session_id FROM sync_handoffs JOIN sessions USING(session_id)
                        WHERE operation_id IS NULL AND lifecycle_status='CLOSED'
                            AND validity_status='UNKNOWN'"""
                    )
                }
            for row in rows:
                if str(row[0]) in awaiting_decisions:
                    continue
                if row[3] is not None:
                    try:
                        self._queue.get(UUID(str(row[3])))
                        continue
                    except KeyError:
                        pass
                operation = new_operation(
                    str(row[0]), str(row[1]), int(row[2]),
                    operation_id=None if row[3] is None else UUID(str(row[3])),
                )
                if row[4] is not None:
                    # The cloud receipt time proves it was confirmed: keep it so.
                    import_legacy_operation(
                        self._connection, operation, legacy_state="CLOUD_CONFIRMED",
                        attempt_count=0, next_attempt_at_ns=None, error_code=None,
                    )
                else:
                    self._queue.enqueue(operation)
                self._connection.execute(
                    "UPDATE sync_handoffs SET operation_id=? WHERE session_id=?",
                    (str(operation.operation_id), row[0]),
                )

    def record_validation_audit(
        self,
        *,
        validation_run_id: str,
        previous_validation_run_id: str | None,
        terminal_id: str,
        device_ref: str,
        attempt_number: int,
        outcome: str,
        reason: str | None,
        error_code: str | None,
        diagnostic_id: str,
        schema_version: str,
        payload_json: bytes,
        started_at_ns: int,
        completed_at_ns: int,
        telemetry_event_id: str,
        telemetry_schema_version: str,
        created_at_ns: int,
    ) -> None:
        """Atomically persist a safe run summary and queue its telemetry event."""

        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO device_validation_runs(
                    validation_run_id, previous_validation_run_id, terminal_id,
                    device_ref, attempt_number, outcome, reason, error_code,
                    diagnostic_id, schema_version, payload_json, started_at_ns,
                    completed_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    validation_run_id,
                    previous_validation_run_id,
                    terminal_id,
                    device_ref,
                    attempt_number,
                    outcome,
                    reason,
                    error_code,
                    diagnostic_id,
                    schema_version,
                    payload_json,
                    started_at_ns,
                    completed_at_ns,
                ),
            )
            self._connection.execute(
                """INSERT INTO telemetry_events(
                    event_id, event_type, schema_version, payload_json, state,
                    attempt_count, created_at_ns
                ) VALUES (?, 'DEVICE_VALIDATION_RUN', ?, ?, 'PENDING', 0, ?)""",
                (
                    telemetry_event_id,
                    telemetry_schema_version,
                    payload_json,
                    created_at_ns,
                ),
            )

    def validation_run_payload(self, validation_run_id: str) -> bytes:
        with self._lock:
            row = self._connection.execute(
                """SELECT payload_json FROM device_validation_runs
                WHERE validation_run_id=?""",
                (validation_run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(validation_run_id)
        return bytes(row[0])

    def recent_validation_results(
        self,
        device_ref: str,
        *,
        limit: int,
    ) -> list[StoredValidationResult]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self._lock:
            rows = self._connection.execute(
                """SELECT validation_run_id, outcome, reason
                FROM device_validation_runs WHERE device_ref=?
                ORDER BY completed_at_ns DESC, attempt_number DESC
                LIMIT ?""",
                (device_ref, limit),
            ).fetchall()
        return [
            StoredValidationResult(str(row[0]), str(row[1]), row[2])
            for row in rows
        ]

    def pending_telemetry_events(self, *, limit: int) -> list[TelemetryEvent]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        with self._lock:
            rows = self._connection.execute(
                """SELECT event_id, event_type, schema_version, payload_json,
                    state, attempt_count, created_at_ns
                FROM telemetry_events WHERE state='PENDING'
                ORDER BY created_at_ns, event_id LIMIT ?""",
                (limit,),
            ).fetchall()
        return [
            TelemetryEvent(
                event_id=str(row[0]),
                event_type=str(row[1]),
                schema_version=str(row[2]),
                payload_json=bytes(row[3]),
                state=str(row[4]),
                attempt_count=int(row[5]),
                created_at_ns=int(row[6]),
            )
            for row in rows
        ]

    def set_telemetry_event_state(
        self,
        event_id: str,
        *,
        state: str,
        increment_attempt: bool = False,
    ) -> None:
        allowed_states = {"PENDING", "UPLOADING", "ACKNOWLEDGED", "QUARANTINED"}
        if state not in allowed_states:
            raise ValueError("unsupported telemetry state")
        increment = 1 if increment_attempt else 0
        with self._lock, self._connection:
            updated = self._connection.execute(
                """UPDATE telemetry_events SET state=?, attempt_count=attempt_count+?
                WHERE event_id=?""",
                (state, increment, event_id),
            ).rowcount
        if not updated:
            raise KeyError(event_id)

    def telemetry_event_state(self, event_id: str) -> tuple[str, int]:
        with self._lock:
            row = self._connection.execute(
                "SELECT state, attempt_count FROM telemetry_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
        if row is None:
            raise KeyError(event_id)
        return str(row[0]), int(row[1])

    def put_subject_ref(self, subject_uuid: str, plaintext: bytes) -> None:
        encrypted = self._codec.encrypt(
            plaintext, context=f"subject_ref:{subject_uuid}"
        )
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO subject_refs(subject_uuid, encrypted_ref) VALUES (?, ?)
                ON CONFLICT(subject_uuid) DO UPDATE
                SET encrypted_ref=excluded.encrypted_ref""",
                (subject_uuid, encrypted),
            )

    def get_subject_ref(self, subject_uuid: str) -> bytes:
        with self._lock:
            row = self._connection.execute(
                "SELECT encrypted_ref FROM subject_refs WHERE subject_uuid=?",
                (subject_uuid,),
            ).fetchone()
        if row is None:
            raise KeyError(subject_uuid)
        return self._codec.decrypt(
            bytes(row[0]), context=f"subject_ref:{subject_uuid}"
        )

    def put_consent_record(
        self,
        consent_id: str,
        subject_uuid: str,
        plaintext: bytes,
        *,
        recorded_at_ns: int,
    ) -> None:
        encrypted = self._codec.encrypt(
            plaintext, context=f"consent_record:{consent_id}"
        )
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO consent_records(
                    consent_id, subject_uuid, encrypted_payload, recorded_at_ns
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(consent_id) DO UPDATE SET
                    subject_uuid=excluded.subject_uuid,
                    encrypted_payload=excluded.encrypted_payload,
                    recorded_at_ns=excluded.recorded_at_ns""",
                (consent_id, subject_uuid, encrypted, recorded_at_ns),
            )

    def get_consent_record(self, consent_id: str) -> bytes:
        with self._lock:
            row = self._connection.execute(
                "SELECT encrypted_payload FROM consent_records WHERE consent_id=?",
                (consent_id,),
            ).fetchone()
        if row is None:
            raise KeyError(consent_id)
        return self._codec.decrypt(
            bytes(row[0]), context=f"consent_record:{consent_id}"
        )

    def create_session(
        self,
        session_id: str,
        *,
        subject_uuid: str,
        consent_id: str | None,
        lifecycle_status: str,
        versions_json: bytes,
        started_at_ns: int,
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO sessions(
                    session_id, subject_uuid, consent_id, lifecycle_status,
                    started_at_ns, versions_json
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    subject_uuid,
                    consent_id,
                    lifecycle_status,
                    started_at_ns,
                    versions_json,
                ),
            )

    def commit_valid_session(
        self,
        session_id: str,
        *,
        subject_uuid: str,
        consent_id: str | None,
        versions_json: bytes,
        started_at_ns: int,
        ended_at_ns: int,
        manifest_sha256: str,
        segments: tuple[ValidSegmentRecord, ...],
        artifacts: tuple[ValidArtifactRecord, ...] = (),
        upload_envelope: FormalUploadEnvelope | None = None,
        upload_credential: CaptureCredential | None = None,
        local_quality_outcome: ValidityStatus = ValidityStatus.VALID,
    ) -> None:
        """Atomically register an already-promoted capture and its upload handoff."""

        if local_quality_outcome not in {
            ValidityStatus.VALID, ValidityStatus.INVALID, ValidityStatus.INCOMPLETE,
            ValidityStatus.UNKNOWN,
        }:
            raise ValueError("unsupported local quality outcome")
        if local_quality_outcome in {ValidityStatus.INVALID, ValidityStatus.INCOMPLETE} and artifacts:
            raise ValueError("non-valid captures can only register original segments")

        if not session_id or not subject_uuid or not versions_json:
            raise ValueError("session identity and versions are required")
        if ended_at_ns < started_at_ns:
            raise ValueError("ended_at_ns must not precede started_at_ns")
        if len(manifest_sha256) != 64 or not segments:
            raise ValueError("a manifest digest and at least one segment are required")
        if len({segment.segment_id for segment in segments}) != len(segments):
            raise ValueError("segment ids must be unique")
        if len({artifact.artifact_id for artifact in artifacts}) != len(artifacts):
            raise ValueError("artifact ids must be unique")
        encrypted_upload_envelope: bytes | None = None
        encrypted_credential = None
        if upload_credential is not None:
            if upload_credential.session_id != UUID(session_id):
                raise ValueError("capture authorization session mismatch")
            if upload_envelope is None:
                raise ValueError("capture authorization requires a formal upload envelope")
            encrypted_credential = self._codec.encrypt(
                json.dumps({
                    **upload_credential.model_dump(mode="json"),
                    "token": upload_credential.token.get_secret_value(),
                }).encode(),
                context=f"capture_authorization:{session_id}",
            )
        if upload_envelope is not None:
            try:
                matches_session = UUID(session_id) == upload_envelope.session_id
            except ValueError:
                matches_session = False
            try:
                matches_subject = UUID(subject_uuid) == upload_envelope.subject.subject_uuid
            except ValueError:
                matches_subject = False
            try:
                matches_consent = (
                    consent_id is not None
                    and UUID(consent_id) == upload_envelope.consent.consent_record_id
                )
            except ValueError:
                matches_consent = False
            if not matches_session:
                raise ValueError("upload envelope session mismatch")
            if not matches_subject:
                raise ValueError("upload envelope subject mismatch")
            if not matches_consent:
                raise ValueError("upload envelope consent mismatch")
            encrypted_upload_envelope = self._codec.encrypt(
                upload_envelope.model_dump_json().encode("utf-8"),
                context=f"formal_upload_envelope:{session_id}",
            )
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO sessions(
                    session_id, subject_uuid, consent_id, lifecycle_status,
                    validity_status, started_at_ns, ended_at_ns, versions_json
                ) VALUES (?, ?, ?, 'CLOSED', ?, ?, ?, ?)""",
                (
                    session_id,
                    subject_uuid,
                    consent_id,
                    local_quality_outcome.value,
                    started_at_ns,
                    ended_at_ns,
                    versions_json,
                ),
            )
            self._connection.executemany(
                """INSERT INTO segments(
                    segment_id, session_id, relative_path, byte_count, state, sealed_at_ns
                ) VALUES (?, ?, ?, ?, 'READY_FOR_NETWORK', ?)""",
                [
                    (
                        segment.segment_id,
                        session_id,
                        segment.relative_path,
                        segment.byte_count,
                        segment.sealed_at_ns,
                    )
                    for segment in segments
                ],
            )
            self._connection.executemany(
                """INSERT INTO session_artifacts(
                    artifact_id, session_id, kind, schema_version, relative_path,
                    ciphertext_sha256, byte_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        artifact.artifact_id,
                        session_id,
                        artifact.kind,
                        artifact.schema_version,
                        artifact.relative_path,
                        artifact.ciphertext_sha256,
                        artifact.byte_count,
                    )
                    for artifact in artifacts
                ],
            )
            operation = (
                None if local_quality_outcome is ValidityStatus.UNKNOWN
                else new_operation(session_id, manifest_sha256, ended_at_ns)
            )
            self._connection.execute(
                """INSERT INTO sync_handoffs(
                    session_id, manifest_sha256, created_at_ns, upload_envelope,
                    upload_credential, operation_id
                ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    manifest_sha256,
                    ended_at_ns,
                    encrypted_upload_envelope,
                    encrypted_credential,
                    str(operation.operation_id) if operation is not None else None,
                ),
            )
            if operation is not None:
                self._enqueue_capture_operation(operation)

    def _enqueue_capture_operation(self, operation: ReliableOperation) -> None:
        self._queue.enqueue(operation)
        try:
            self._queue.get(operation.operation_id)
        except KeyError:
            raise RuntimeError(
                "an upload queue entry already exists for this session; "
                "the commit was rolled back"
            ) from None

    def finalize_capture_decision(self, session_id: str, outcome: ValidityStatus) -> None:
        """Record the local verdict and release the immutable upload in one transaction."""
        if outcome not in {ValidityStatus.VALID, ValidityStatus.INVALID, ValidityStatus.INCOMPLETE}:
            raise ValueError("a final local quality outcome is required")
        with self._lock, self._connection:
            if not self._finalize_capture_decision(session_id, outcome):
                raise ValueError("capture is not awaiting a local judgment")

    def _finalize_capture_decision(self, session_id: str, outcome: ValidityStatus) -> bool:
        changed = self._connection.execute(
            """UPDATE sessions SET validity_status=?
            WHERE session_id=? AND lifecycle_status='CLOSED' AND validity_status='UNKNOWN'
                AND EXISTS (SELECT 1 FROM sync_handoffs
                            WHERE session_id=? AND operation_id IS NULL)""",
            (outcome.value, session_id, session_id),
        ).rowcount
        if not changed:
            return False
        digest, created_at_ns = self._connection.execute(
            "SELECT manifest_sha256, created_at_ns FROM sync_handoffs WHERE session_id=?",
            (session_id,),
        ).fetchone()
        operation = new_operation(session_id, str(digest), int(created_at_ns))
        self._enqueue_capture_operation(operation)
        self._connection.execute(
            "UPDATE sync_handoffs SET operation_id=? WHERE session_id=?",
            (str(operation.operation_id), session_id),
        )
        return True

    def sync_handoff_credential(self, session_id: str) -> CaptureCredential | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT upload_credential FROM sync_handoffs WHERE session_id=?", (session_id,)
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        if row[0] is None:
            return None
        plaintext = self._codec.decrypt(
            bytes(row[0]), context=f"capture_authorization:{session_id}"
        )
        try:
            credential = CaptureCredential.model_validate_json(plaintext)
        except ValueError:
            # Validation errors may include the rejected input credential.
            raise ValueError("invalid encrypted capture authorization") from None
        if credential.session_id != UUID(session_id):
            raise ValueError("capture authorization session mismatch")
        return credential

    def record_expected_cloud_manifest_sha256(self, session_id: str, digest: str) -> None:
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("invalid cloud manifest digest")
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "UPDATE sync_handoffs SET expected_cloud_manifest_sha256=? WHERE session_id=? "
                "AND (expected_cloud_manifest_sha256 IS NULL OR expected_cloud_manifest_sha256=?)",
                (digest, session_id, digest),
            )
            if cursor.rowcount != 1:
                raise ValueError("immutable cloud manifest digest mismatch")

    def sync_handoff_state(self, session_id: str) -> str:
        stored_session_id = self._stored_sync_handoff_id(session_id)
        with self._lock:
            try:
                operation_id = self._operation_id(stored_session_id)
            except KeyError:
                raise KeyError(session_id) from None
            return LEGACY_STATE_NAMES[self._queue.get(operation_id).state]

    def blocked_upload_snapshot(self, session_id: str):
        """Read the same persisted handoff and operation without taking a lease."""
        from client.sync.blocked_upload_disposition import BlockedUploadRecord

        with self._lock:
            stored_id = self._stored_sync_handoff_id(session_id)
            row = self._connection.execute(
                """SELECT h.operation_id, h.expected_cloud_manifest_sha256,
                          s.validity_status, h.manifest_sha256
                   FROM sync_handoffs h JOIN sessions s USING(session_id)
                   WHERE h.session_id=?""", (stored_id,),
            ).fetchone()
            if row is None or row[0] is None:
                return None
            stored = self._queue.get(UUID(row[0]))
            operation = stored.operation
            if operation.payload_ref != stored_id or operation.payload_digest != row[3]:
                return None
            return BlockedUploadRecord(
                operation.operation_id, operation.kind, stored_id, stored.state,
                stored.attempt_count, ValidityStatus(row[2]),
            ), row[1]

    def _operation_id(self, session_id: str) -> UUID:
        """The queue entry of a handoff; KeyError when the handoff does not exist."""

        row = self._connection.execute(
            "SELECT operation_id FROM sync_handoffs WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is None or row[0] is None:
            raise KeyError(session_id)
        return UUID(str(row[0]))

    def _pending_session_ids(self) -> list[str]:
        """Handoffs whose upload the cloud has not confirmed yet."""

        rows = self._connection.execute(
            "SELECT session_id, operation_id FROM sync_handoffs"
        ).fetchall()
        return [
            str(row[0])
            for row in rows
            if row[1] is None
            or self._queue.get(UUID(str(row[1]))).state is not OperationState.CONFIRMED
        ]

    def sync_handoff_envelope(self, session_id: str) -> FormalUploadEnvelope:
        stored_session_id = self._stored_sync_handoff_id(session_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT upload_envelope FROM sync_handoffs WHERE session_id=?",
                (stored_session_id,),
            ).fetchone()
        if row is None or row[0] is None:
            raise KeyError(session_id)
        plaintext = self._codec.decrypt(
            bytes(row[0]),
            context=f"formal_upload_envelope:{stored_session_id}",
        )
        return FormalUploadEnvelope.model_validate_json(plaintext)

    def report_copy_consent_id(self, session_id: str) -> str | None:
        """Return the cloud-bound consent only after a valid raw-session receipt."""

        try:
            if self.sync_handoff_state(session_id) != "CLOUD_CONFIRMED":
                return None
            recovery = self.subject_recovery_authorization(session_id)
            if recovery is not None:
                return str(recovery.replacement_consent.consent_record_id)
            return str(self.sync_handoff_envelope(session_id).consent.consent_record_id)
        except (KeyError, ValueError):
            return None

    def _stored_sync_handoff_id(self, session_id: str) -> str:
        """Resolve legacy hex and canonical UUID spellings without rewriting evidence."""

        aliases = {session_id}
        try:
            parsed = UUID(session_id)
        except ValueError:
            pass
        else:
            aliases.update((str(parsed), parsed.hex))
        with self._lock:
            rows = self._connection.execute(
                f"SELECT session_id FROM sync_handoffs WHERE session_id IN ({','.join('?' for _ in aliases)})",
                tuple(aliases),
            ).fetchall()
        if len(rows) > 1:
            raise ValueError("multiple handoffs use the same session UUID")
        return str(rows[0][0]) if rows else session_id

    def subject_recovery_authorization(
        self, session_id: str
    ) -> SubjectRecoveryAuthorization | None:
        stored_session_id = self._stored_sync_handoff_id(session_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT encrypted_payload FROM subject_recovery_authorizations WHERE session_id=?",
                (stored_session_id,),
            ).fetchone()
        if row is None:
            return None
        plaintext = self._codec.decrypt(
            bytes(row[0]), context=f"subject_recovery:{stored_session_id}"
        )
        return SubjectRecoveryAuthorization.model_validate_json(plaintext)

    def legacy_migration_binding(self, session_id: str) -> LegacyMigrationBinding | None:
        stored_session_id = self._stored_sync_handoff_id(session_id)
        with self._lock:
            row = self._connection.execute(
                "SELECT encrypted_payload FROM legacy_migration_bindings WHERE session_id=?",
                (stored_session_id,),
            ).fetchone()
        if row is None:
            return None
        plaintext = self._codec.decrypt(
            bytes(row[0]), context=f"legacy_migration_binding:{stored_session_id}"
        )
        binding = LegacyMigrationBinding.model_validate_json(plaintext)
        if str(binding.session_id) != str(UUID(stored_session_id)):
            raise ValueError("legacy migration binding session mismatch")
        return binding

    def record_legacy_migration_binding(self, binding: LegacyMigrationBinding) -> None:
        """Persist a reviewed permit and its immutable final-identity bindings."""

        session_id = self._stored_sync_handoff_id(str(binding.session_id))
        envelope = self.sync_handoff_envelope(session_id)
        recovery = self.subject_recovery_authorization(session_id)
        if (
            binding.original_envelope_sha256 != canonical_sha256(envelope)
            or binding.original_subject_uuid != envelope.subject.subject_uuid
        ):
            raise ValueError("migration binding does not match immutable envelope")
        if recovery is not None:
            if (
                binding.reconciliation_case_id != recovery.case_id
                or binding.final_subject_uuid != recovery.cloud_subject_uuid
                or binding.final_consent_id != recovery.replacement_consent.consent_record_id
                or binding.final_consent_sha256 != canonical_sha256(recovery.replacement_consent)
            ):
                raise ValueError("migration binding does not match identity reconciliation")
            final_request = envelope.session_request().model_copy(update={
                "subject_uuid": recovery.cloud_subject_uuid,
                "consent_record_id": recovery.replacement_consent.consent_record_id,
            })
        else:
            if (
                binding.reconciliation_case_id is not None
                or binding.final_subject_uuid != envelope.subject.subject_uuid
                or binding.final_consent_id != envelope.consent.consent_record_id
                or binding.final_consent_sha256 != canonical_sha256(envelope.consent)
            ):
                raise ValueError("migration binding does not match original identity and consent")
            final_request = envelope.session_request()
        if (
            binding.request_sha256 != canonical_sha256(final_request)
            or binding.permit.session_id != binding.session_id
        ):
            raise ValueError("migration binding request or permit mismatch")
        encrypted = self._codec.encrypt(
            binding.model_dump_json().encode("utf-8"),
            context=f"legacy_migration_binding:{session_id}",
        )
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT encrypted_payload FROM legacy_migration_bindings WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if row is not None:
                prior = LegacyMigrationBinding.model_validate_json(self._codec.decrypt(
                    bytes(row[0]), context=f"legacy_migration_binding:{session_id}"
                ))
                if prior != binding:
                    raise ValueError("legacy migration binding is immutable")
                return
            cursor = self._connection.execute(
                "UPDATE sync_handoffs SET expected_cloud_manifest_sha256=? "
                "WHERE session_id=? AND (expected_cloud_manifest_sha256 IS NULL "
                "OR expected_cloud_manifest_sha256=?)",
                (binding.manifest_sha256, session_id, binding.manifest_sha256),
            )
            if cursor.rowcount != 1:
                raise ValueError("immutable cloud manifest digest mismatch")
            self._connection.execute(
                "INSERT INTO legacy_migration_bindings(session_id, encrypted_payload, recorded_at_ns) "
                "VALUES(?,?,?)",
                (session_id, encrypted, int(datetime.now(UTC).timestamp() * 1_000_000_000)),
            )

    def subject_recovery_candidates(self) -> tuple[str, ...]:
        """Identity-blocked sessions that an operator may inspect for recovery."""

        with self._lock:
            rows = self._connection.execute(
                """SELECT session_id, operation_id FROM sync_handoffs
                WHERE upload_envelope IS NOT NULL AND operation_id IS NOT NULL
                ORDER BY created_at_ns, session_id"""
            ).fetchall()
            candidates: list[str] = []
            for session_id, operation_id in rows:
                stored = self._queue.get(UUID(str(operation_id)))
                if (
                    stored.state is OperationState.CONFLICT
                    and stored.error_code == "E-SUB-409"
                ) or (
                    stored.state is OperationState.BLOCKED
                    and stored.error_code == "E-AUT-403"
                ):
                    candidates.append(str(session_id))
        return tuple(candidates)

    def authorize_subject_recovery(
        self, authorization: SubjectRecoveryAuthorization
    ) -> None:
        """Atomically record server-bound consent and release a blocked handoff."""

        if (
            authorization.schema_version != "subject-recovery/2"
            or authorization.case_id is None
            or authorization.receipt_id is None
            or authorization.receipt_expires_at is None
            or authorization.platform_ticket_sha256 is None
            or authorization.receipt_expires_at <= authorization.confirmed_at
        ):
            raise ValueError("current server match receipt is required")

        session_id = self._stored_sync_handoff_id(str(authorization.session_id))
        envelope = self.sync_handoff_envelope(session_id)
        if (
            authorization.original_envelope_sha256 != canonical_sha256(envelope)
            or authorization.original_subject_uuid != envelope.subject.subject_uuid
            or authorization.replacement_consent.consent_record_id
            == envelope.consent.consent_record_id
            or authorization.replacement_consent.policy_version
            != envelope.consent.policy_version
            or authorization.replacement_consent.data_categories
            != envelope.consent.data_categories
        ):
            raise ValueError("recovery authorization does not match immutable handoff")
        encrypted = self._codec.encrypt(
            authorization.model_dump_json().encode("utf-8"),
            context=f"subject_recovery:{session_id}",
        )
        with self._lock, self._connection:
            operation_id = self._operation_id(session_id)
            parked = self._queue.get(operation_id)
            row = (LEGACY_STATE_NAMES[parked.state], parked.error_code)
            if row[0] not in {"CONFLICT", "BLOCKED"}:
                raise ValueError("recovery requires a blocked handoff")
            if row[0] == "CONFLICT" and row[1] != "E-SUB-409":
                raise ValueError("conflict has another cause")
            if row[0] == "BLOCKED" and row[1] != "E-AUT-403":
                raise ValueError("blocked handoff has another cause")
            previous = self._connection.execute(
                """SELECT encrypted_payload, recorded_at_ns
                FROM subject_recovery_authorizations WHERE session_id=?""",
                (session_id,),
            ).fetchone()
            recorded_at_ns = int(authorization.confirmed_at.timestamp() * 1e9)
            if previous is not None:
                if row[0] != "BLOCKED" or row[1] != "E-AUT-403":
                    raise ValueError("recovery authorization is already recorded")
                self._connection.execute(
                    """INSERT INTO subject_recovery_authorization_history
                    (session_id, encrypted_payload, recorded_at_ns, replaced_at_ns)
                    VALUES (?,?,?,?)""",
                    (session_id, previous[0], previous[1], recorded_at_ns),
                )
                self._connection.execute(
                    """UPDATE subject_recovery_authorizations
                    SET encrypted_payload=?, recorded_at_ns=? WHERE session_id=?""",
                    (encrypted, recorded_at_ns, session_id),
                )
            else:
                self._connection.execute(
                    """INSERT INTO subject_recovery_authorizations
                    (session_id, encrypted_payload, recorded_at_ns) VALUES (?,?,?)""",
                    (session_id, encrypted, recorded_at_ns),
                )
            # Same transaction as the consent record above: both commit or neither does.
            if not self._queue.requeue(operation_id, expected_error_code=str(row[1])):
                raise ValueError("recovery requires a blocked handoff")

    def attach_supporting_local_analysis(
        self,
        session_id: str,
        plaintext: bytes,
    ) -> None:
        """Attach a local result without coupling it to the upload state."""

        encrypted = self._codec.encrypt(
            plaintext,
            context=f"supporting_local_analysis:{session_id}",
        )
        with self._lock, self._connection:
            changed = self._connection.execute(
                """UPDATE sync_handoffs SET supporting_local_analysis=?
                WHERE session_id=?""",
                (encrypted, session_id),
            ).rowcount
        if not changed:
            raise KeyError(session_id)

    def supporting_local_analysis(self, session_id: str) -> bytes:
        with self._lock:
            row = self._connection.execute(
                """SELECT supporting_local_analysis FROM sync_handoffs
                WHERE session_id=?""",
                (session_id,),
            ).fetchone()
        if row is None or row[0] is None:
            raise KeyError(session_id)
        return self._codec.decrypt(
            bytes(row[0]),
            context=f"supporting_local_analysis:{session_id}",
        )

    def session_artifacts(self, session_id: str) -> list[ValidArtifactRecord]:
        with self._lock:
            rows = self._connection.execute(
                """SELECT artifact_id, kind, schema_version, relative_path,
                    ciphertext_sha256, byte_count
                FROM session_artifacts WHERE session_id=? ORDER BY artifact_id""",
                (session_id,),
            ).fetchall()
        return [
            ValidArtifactRecord(
                artifact_id=str(row[0]),
                kind=str(row[1]),
                schema_version=str(row[2]),
                relative_path=str(row[3]),
                ciphertext_sha256=str(row[4]),
                byte_count=int(row[5]),
            )
            for row in rows
        ]

    def mark_cloud_confirmed(self, session_id: str, *, confirmed_at_ns: int) -> None:
        """Record cloud receipt without granting local deletion eligibility."""

        with self._lock, self._connection:
            if not self._queue.confirm(self._operation_id(session_id)):
                raise KeyError(session_id)
            self._connection.execute(
                "UPDATE sync_handoffs SET cloud_confirmed_at_ns=? WHERE session_id=?",
                (confirmed_at_ns, session_id),
            )

    def lease_sync_handoff(self, *, now_ns: int) -> SyncHandoff | None:
        """Lease the earliest retryable handoff without depending on process memory."""

        with self._lock, self._connection:
            while True:
                operation = self._queue.lease_due(now=datetime_from_ns(now_ns))
                if operation is None:
                    return None
                row = self._connection.execute(
                    """SELECT handoff.session_id, session.subject_uuid, session.consent_id,
                        session.started_at_ns, session.ended_at_ns, handoff.manifest_sha256,
                        session.validity_status
                    FROM sync_handoffs AS handoff
                    JOIN sessions AS session USING(session_id)
                    WHERE handoff.operation_id=?""",
                    (str(operation.operation_id),),
                ).fetchone()
                if row is None:
                    # A queue entry with no session behind it can never be uploaded.
                    self._queue.block(operation.operation_id, error_code="E-SYN-500")
                    continue
                return SyncHandoff(
                    session_id=str(row[0]),
                    subject_uuid=str(row[1]),
                    consent_id=str(row[2]) if row[2] is not None else None,
                    started_at_ns=int(row[3]),
                    ended_at_ns=int(row[4]),
                    manifest_sha256=str(row[5]),
                    attempt_count=self._queue.get(operation.operation_id).attempt_count,
                    operation_id=operation.operation_id,
                    local_quality_outcome=ValidityStatus(str(row[6])),
                )

    def sync_handoff_segments(self, session_id: str) -> tuple[SyncHandoffSegment, ...]:
        with self._lock:
            rows = self._connection.execute(
                """SELECT segment_id, relative_path, byte_count FROM segments
                WHERE session_id=? AND state IN ('READY_FOR_NETWORK', 'SEALED', 'PENDING_UPLOAD')
                ORDER BY relative_path, segment_id""",
                (session_id,),
            ).fetchall()
        if not rows:
            raise KeyError(session_id)
        return tuple(
            SyncHandoffSegment(str(row[0]), str(row[1]), int(row[2]))
            for row in rows
        )

    def defer_sync_handoff(
        self,
        session_id: str,
        *,
        error_code: str,
        next_attempt_at_ns: int,
    ) -> None:
        if next_attempt_at_ns < 0:
            raise ValueError("next_attempt_at_ns must be non-negative")
        if re.fullmatch(r"E-[A-Z]{3}-[0-9]{3}", error_code) is None:
            raise ValueError("error_code must be a safe diagnostic code")
        with self._lock, self._connection:
            deferred = self._queue.defer(
                self._operation_id(session_id),
                next_attempt_at=datetime_from_ns(next_attempt_at_ns),
                error_code=error_code,
            )
        if not deferred:
            raise KeyError(session_id)

    def sync_handoff_retry_state(
        self, session_id: str
    ) -> tuple[int, int | None, str | None]:
        """Expose durable scheduling facts without decrypting upload identity."""

        with self._lock:
            stored = self._queue.get(self._operation_id(session_id))
        # The operation store keeps the last deadline after a lease or a block;
        # the deadline is only meaningful while the entry waits to retry.
        due = (
            ns_from_datetime(stored.next_attempt_at)
            if stored.state is OperationState.RETRY_WAIT and stored.next_attempt_at is not None
            else None
        )
        return (stored.attempt_count, due, stored.error_code)

    def mark_sync_handoff_conflict(
        self, session_id: str, *, error_code: str = "E-SYN-409"
    ) -> None:
        """Stop automatic retries when a remote immutable digest conflicts."""

        if re.fullmatch(r"E-[A-Z]{3}-[0-9]{3}", error_code) is None:
            raise ValueError("error_code must be a safe diagnostic code")
        with self._lock, self._connection:
            if not self._queue.mark_conflict(
                self._operation_id(session_id), error_code=error_code
            ):
                raise KeyError(session_id)

    def mark_sync_handoff_blocked(self, session_id: str, *, error_code: str) -> None:
        """Stop automatic retries after a non-retryable cloud contract rejection."""

        if re.fullmatch(r"E-[A-Z]{3}-[0-9]{3}", error_code) is None:
            raise ValueError("error_code must be a safe diagnostic code")
        with self._lock, self._connection:
            operation_id = self._operation_id(session_id)
            if self._queue.get(operation_id).state is not OperationState.LEASED:
                raise KeyError(session_id)
            if not self._queue.block(operation_id, error_code=error_code):
                raise KeyError(session_id)

    def valid_local_storage_snapshot(self) -> ValidLocalStorageSnapshot:
        """Describe retained valid data without treating cloud receipt as deletion."""

        with self._lock:
            session_count = self._connection.execute(
                "SELECT COUNT(*) FROM sessions WHERE validity_status='VALID'"
            ).fetchone()[0]
            raw_bytes = self._connection.execute(
                """SELECT COALESCE(SUM(segments.byte_count), 0)
                FROM segments JOIN sessions USING(session_id)
                WHERE sessions.validity_status='VALID'"""
            ).fetchone()[0]
            artifact_bytes = self._connection.execute(
                """SELECT COALESCE(SUM(session_artifacts.byte_count), 0)
                FROM session_artifacts JOIN sessions USING(session_id)
                WHERE sessions.validity_status='VALID'"""
            ).fetchone()[0]
            pending_handoff_count = len(self._pending_session_ids())
            last_confirmed = self._connection.execute(
                "SELECT MAX(cloud_confirmed_at_ns) FROM sync_handoffs"
            ).fetchone()[0]
        return ValidLocalStorageSnapshot(
            valid_session_count=int(session_count),
            stored_bytes=int(raw_bytes) + int(artifact_bytes),
            pending_handoff_count=int(pending_handoff_count),
            last_cloud_confirmed_at_ns=last_confirmed,
        )

    def delete_completed_valid_session(self, session_id: str) -> None:
        """Delete one operator-selected formal session index; never bulk/ACK cleanup."""

        with self._lock, self._connection:
            row = self._connection.execute(
                """SELECT lifecycle_status, validity_status FROM sessions
                WHERE session_id=?""",
                (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            if tuple(row) != ("CLOSED", "VALID"):
                raise ValueError("only completed valid sessions may be manually deleted")
            report_count = self._connection.execute(
                "SELECT COUNT(*) FROM report_versions WHERE session_id=?", (session_id,)
            ).fetchone()[0]
            if report_count:
                raise ValueError("session with retained reports cannot be manually deleted")
            operation = self._connection.execute(
                "SELECT operation_id FROM sync_handoffs WHERE session_id=?", (session_id,)
            ).fetchone()
            self._connection.execute("DELETE FROM segments WHERE session_id=?", (session_id,))
            self._connection.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
            if operation is not None and operation[0] is not None:
                purge_operation(self._connection, str(operation[0]))

    def completed_valid_session_ids(self) -> tuple[str, ...]:
        """Return only operator-deletable sessions; never an ACK cleanup list."""

        with self._lock:
            rows = self._connection.execute(
                """SELECT sessions.session_id FROM sessions
                WHERE lifecycle_status='CLOSED' AND validity_status='VALID'
                AND NOT EXISTS (
                    SELECT 1 FROM report_versions
                    WHERE report_versions.session_id=sessions.session_id
                )
                ORDER BY sessions.session_id"""
            ).fetchall()
        return tuple(str(row[0]) for row in rows)

    def add_segment(
        self,
        segment_id: str,
        *,
        session_id: str,
        relative_path: str,
        byte_count: int,
        state: str,
        sealed_at_ns: int,
        acknowledged_at_ns: int | None = None,
        retain_until_ns: int | None = None,
    ) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                """INSERT INTO segments VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    segment_id,
                    session_id,
                    relative_path,
                    byte_count,
                    state,
                    sealed_at_ns,
                    acknowledged_at_ns,
                    retain_until_ns,
                ),
            )

    def add_upload_task(self, task_id: str, segment_id: str, *, state: str) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO upload_tasks(upload_task_id, segment_id, state) VALUES (?, ?, ?)",
                (task_id, segment_id, state),
            )

    def register_sealed_segment(
        self,
        segment_id: str,
        *,
        session_id: str,
        relative_path: str,
        byte_count: int,
        sealed_at_ns: int,
    ) -> None:
        """Atomically register a verified sealed file and its pending upload."""

        with self._lock, self._connection:
            self._connection.execute(
                """INSERT OR IGNORE INTO segments
                (segment_id, session_id, relative_path, byte_count, state, sealed_at_ns)
                VALUES (?, ?, ?, ?, 'SEALED', ?)""",
                (segment_id, session_id, relative_path, byte_count, sealed_at_ns),
            )
            state = self._connection.execute(
                "SELECT state FROM segments WHERE segment_id=?", (segment_id,)
            ).fetchone()[0]
            if state != "SEALED":
                raise ValueError("only SEALED segments may enter the upload queue")
            self._connection.execute(
                """INSERT OR IGNORE INTO upload_tasks(upload_task_id, segment_id, state)
                VALUES (?, ?, 'PENDING')""",
                (f"upload:{segment_id}", segment_id),
            )

    def segment_state(self, segment_id: str) -> str:
        with self._lock:
            row = self._connection.execute(
                "SELECT state FROM segments WHERE segment_id=?", (segment_id,)
            ).fetchone()
        if row is None:
            raise KeyError(segment_id)
        return str(row[0])

    def upload_tasks_for_segment(self, segment_id: str) -> list[str]:
        with self._lock:
            rows = self._connection.execute(
                """SELECT state FROM upload_tasks WHERE segment_id=?
                ORDER BY upload_task_id""",
                (segment_id,),
            ).fetchall()
        return [str(row[0]) for row in rows]

    def recover_interrupted_state(self, *, recovered_at_ns: int) -> RecoveryResult:
        with self._lock, self._connection:
            sessions = self._connection.execute(
                """UPDATE sessions
                SET lifecycle_status='CLOSED', validity_status='INCOMPLETE', ended_at_ns=?
                WHERE lifecycle_status='ACQUIRING'""",
                (recovered_at_ns,),
            ).rowcount
            uploads = self._connection.execute(
                "UPDATE upload_tasks SET state='PENDING' WHERE state='UPLOADING'"
            ).rowcount
            telemetry = self._connection.execute(
                """UPDATE telemetry_events
                SET state='PENDING', attempt_count=attempt_count+1
                WHERE state='UPLOADING'"""
            ).rowcount
            waiting_for_decision = self._connection.execute(
                """SELECT session_id FROM sync_handoffs JOIN sessions USING(session_id)
                WHERE operation_id IS NULL AND lifecycle_status='CLOSED'
                    AND validity_status='UNKNOWN'"""
            ).fetchall()
            for (session_id,) in waiting_for_decision:
                self._finalize_capture_decision(str(session_id), ValidityStatus.INCOMPLETE)
            sessions += len(waiting_for_decision)
            handoffs = sum(
                1
                for row in self._connection.execute(
                    "SELECT operation_id FROM sync_handoffs WHERE operation_id IS NOT NULL"
                ).fetchall()
                if self._queue.get(UUID(str(row[0]))).state is OperationState.LEASED
            )
            self._queue.recover_interrupted_leases(now=datetime.now(UTC))
        return RecoveryResult(sessions, uploads, telemetry, handoffs)

    def quarantine_segment_path(self, relative_path: str) -> int:
        """Make a verified-bad on-disk segment permanently ineligible for upload."""

        with self._lock, self._connection:
            rows = self._connection.execute(
                "SELECT segment_id FROM segments WHERE relative_path=?",
                (relative_path,),
            ).fetchall()
            if not rows:
                return 0
            segment_ids = [str(row[0]) for row in rows]
            placeholders = ", ".join("?" for _ in segment_ids)
            self._connection.execute(
                f"UPDATE segments SET state='CORRUPT' WHERE segment_id IN ({placeholders})",
                segment_ids,
            )
            self._connection.execute(
                f"UPDATE upload_tasks SET state='QUARANTINED' "
                f"WHERE segment_id IN ({placeholders})",
                segment_ids,
            )
            return len(segment_ids)

    def session_status(self, session_id: str) -> tuple[str, str, int | None]:
        with self._lock:
            row = self._connection.execute(
                """SELECT lifecycle_status, validity_status, ended_at_ns
                FROM sessions WHERE session_id=?""",
                (session_id,),
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return str(row[0]), str(row[1]), row[2]

    def completed_valid_session_identity(self, session_id: str) -> tuple[str, int]:
        """Return the minimal identity needed to restore a missing local record."""

        with self._lock:
            row = self._connection.execute(
                """SELECT subject_uuid, started_at_ns
                FROM sessions
                WHERE session_id=? AND lifecycle_status='CLOSED'
                    AND validity_status='VALID'""",
                (session_id,),
            ).fetchone()
        if row is None:
            raise KeyError(session_id)
        return str(row[0]), int(row[1])

    def upload_state(self, task_id: str) -> str:
        with self._lock:
            row = self._connection.execute(
                "SELECT state FROM upload_tasks WHERE upload_task_id=?", (task_id,)
            ).fetchone()
        if row is None:
            raise KeyError(task_id)
        return str(row[0])

    def record_successful_online(self, observed_at_ns: int) -> None:
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE terminal_state SET last_successful_online_ns=? WHERE singleton=1",
                (observed_at_ns,),
            )

    def offline_snapshot(self) -> OfflineSnapshot:
        with self._lock:
            row = self._connection.execute(
                "SELECT last_successful_online_ns FROM terminal_state WHERE singleton=1"
            ).fetchone()
            pending = self._pending_session_ids()
            pending_bytes = 0
            for start in range(0, len(pending), 500):
                chunk = pending[start:start + 500]
                pending_bytes += int(self._connection.execute(
                    f"SELECT COALESCE(SUM(byte_count), 0) FROM segments "
                    f"WHERE session_id IN ({','.join('?' for _ in chunk)})",
                    chunk,
                ).fetchone()[0])
        return OfflineSnapshot(row[0], len(pending), pending_bytes)

    def evaluate_new_test(
        self,
        *,
        now_ns: int,
        free_disk_bytes: int,
        estimated_test_bytes: int,
        reserve_bytes: int = 0,
    ) -> NewTestDecision:
        snapshot = self.offline_snapshot()
        reasons: list[GateReason] = []
        if (
            snapshot.last_successful_online_ns is None
            or now_ns - snapshot.last_successful_online_ns > OFFLINE_LIMIT_NS
        ):
            reasons.append(GateReason.OFFLINE_TOO_LONG)
        if snapshot.pending_session_count >= PENDING_SESSION_LIMIT:
            reasons.append(GateReason.PENDING_SESSION_LIMIT)
        if snapshot.pending_bytes >= PENDING_BYTE_LIMIT:
            reasons.append(GateReason.PENDING_BYTE_LIMIT)
        if free_disk_bytes < estimated_test_bytes + reserve_bytes:
            reasons.append(GateReason.INSUFFICIENT_DISK)
        return NewTestDecision(not reasons, tuple(reasons))

    def cleanup_candidates(self, *, now_ns: int) -> list[CleanupCandidate]:
        """Automatic ACK/retention cleanup is intentionally disabled for the MVP."""

        del now_ns
        return []

    def finalize_segment_cleanup(self, segment_id: str, *, now_ns: int) -> None:
        del segment_id, now_ns
        raise RuntimeError("automatic segment cleanup is disabled; use manual session deletion")

    def segment_exists(self, segment_id: str) -> bool:
        with self._lock:
            return (
                self._connection.execute(
                    "SELECT 1 FROM segments WHERE segment_id=?", (segment_id,)
                ).fetchone()
                is not None
            )
