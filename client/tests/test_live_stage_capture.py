from __future__ import annotations

import errno
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from client.hardware_integration.live_physical_workflow import (
    LivePhysicalCapture,
    LiveSessionMetadata,
    RetryableStageCaptureError,
)
from client.device.acquisition import LatestFrameMailbox
from client.device.protocol import ProtocolIntegrityEvent, RawFrame
from client.device.session_runtime import SessionValidity
from client.device.stage_windows import CapturedStageWindow, StageRecordingGate
from client.device.transport import TransportDisconnected
from client.hardware_standardization.do_p4864 import DoP4864StandardizationAdapter
from client.hardware_standardization.models import BaselineReference
from client.hardware_standardization.quality import DoP4864HardwareQualityGate
from client.spool.derived_artifact import read_derived_observation
from client.spool.segments import read_segment
from client.spool.stage_attempt import StageAttemptSpool
from client.spool.session_commit import FinalSessionStorageError, ValidSessionStager
from client.spool.state_store import SensitiveBlobCodec, StateStore


class _KeyProvider:
    def get_key(self) -> bytes:
        return b"g" * 32


@dataclass(frozen=True)
class _Packet:
    frames: tuple[RawFrame, ...]
    events: tuple[ProtocolIntegrityEvent, ...] = ()


class _Disconnect:
    pass


class _ControlledTransport:
    def __init__(self) -> None:
        self._packets: Queue[object] = Queue()
        self.closed = False

    def push(
        self,
        frame: RawFrame,
        *,
        events: tuple[ProtocolIntegrityEvent, ...] = (),
    ) -> None:
        self._packets.put(_Packet((frame,), events))

    def disconnect(self) -> None:
        self._packets.put(_Disconnect())

    def read(self, _max_bytes: int) -> object:
        packet = self._packets.get(timeout=2)
        if isinstance(packet, _Disconnect):
            raise TransportDisconnected("controlled disconnect")
        return packet

    def close(self) -> None:
        self.closed = True


class _ControlledParser:
    profile = SimpleNamespace(version="controlled-stage-stream/1")

    def __init__(self) -> None:
        self._events: tuple[ProtocolIntegrityEvent, ...] = ()

    def feed(self, packet: _Packet) -> tuple[RawFrame, ...]:
        self._events = packet.events
        return packet.frames

    def take_integrity_events(self) -> tuple[ProtocolIntegrityEvent, ...]:
        events, self._events = self._events, ()
        return events


class _ControlledHardware:
    def __init__(self) -> None:
        self.connections: list[_ControlledTransport] = []

    def connect_startup(self):
        transport = _ControlledTransport()
        self.connections.append(transport)
        return SimpleNamespace(transport=transport, parser=_ControlledParser())


class _FailFirstConnectHardware(_ControlledHardware):
    def __init__(self) -> None:
        super().__init__()
        self.connect_attempts = 0

    def connect_startup(self):
        self.connect_attempts += 1
        if self.connect_attempts == 1:
            raise OSError("controlled startup failure")
        return super().connect_startup()


class _CloseFailingTransport(_ControlledTransport):
    def close(self) -> None:
        super().close()
        raise OSError("controlled close failure")


class _FailFirstCloseHardware(_ControlledHardware):
    def connect_startup(self):
        transport = (
            _CloseFailingTransport()
            if not self.connections
            else _ControlledTransport()
        )
        self.connections.append(transport)
        return SimpleNamespace(transport=transport, parser=_ControlledParser())


class _Sessions:
    def metadata(self, session_id: str) -> LiveSessionMetadata:
        return LiveSessionMetadata(
            subject_uuid=f"subject-{session_id}",
            consent_record_id=f"consent-{session_id}",
            captured_at=datetime.now(UTC),
        )


class _StateInitializationFailureSessions(_Sessions):
    def metadata(self, _session_id: str) -> LiveSessionMetadata:
        raise RuntimeError("controlled state initialization failure")


class _Baseline:
    def __init__(self) -> None:
        adapter = DoP4864StandardizationAdapter.observed_compact_8bit()
        self.reference = BaselineReference(
            schema_version="baseline-reference/1",
            baseline_window_id="baseline-1",
            layout_digest=adapter.layout.digest,
            zero_offset_count=(0.0,) * (48 * 64),
            noise_mad_count=(0.0,) * (48 * 64),
            rules_version="baseline-rules/1",
            threshold_version="baseline-threshold/1",
            source_digest="0" * 64,
        )


def _frame_at(seconds: float, value: int, source_index: int) -> RawFrame:
    values = np.full((48, 64), value, dtype=np.uint8)
    values.setflags(write=False)
    timestamp_ns = round(seconds * 1_000_000_000)
    return RawFrame(
        values=values,
        host_monotonic_ns=timestamp_ns,
        host_wall_time_ns=timestamp_ns,
        source_index=source_index,
        device_frame_seq=None,
        device_timestamp_ns=None,
        quality_flags=frozenset(),
    )


def test_local_quality_repairs_saturation_only_in_derived_values() -> None:
    frame = _frame_at(1, 40, 0)
    frame.values.setflags(write=True)
    frame.values[40, 10] = 255
    frame.values.setflags(write=False)
    gate = DoP4864HardwareQualityGate(baseline_reference=_Baseline().reference)

    result = gate.evaluate(session_id="saturation-test", frames=(frame,))

    assert result.validity.value == "VALID"
    observation = result.physical_session.frames[0]
    cell_index = 40 + 48 * 10
    assert frame.values[40, 10] == observation.raw_count[cell_index] == 255
    assert observation.repaired_count[cell_index] == 40
    assert observation.estimated_force_n[cell_index] is not None


def _capture_fixture(tmp_path, *, hardware=None):
    hardware = hardware or _ControlledHardware()
    key_provider = _KeyProvider()
    physical_store = StateStore(
        tmp_path / "physical.sqlite3", SensitiveBlobCodec(key_provider)
    )
    mailbox = LatestFrameMailbox()
    capture = LivePhysicalCapture(
        hardware=hardware,
        sessions=_Sessions(),
        baseline=_Baseline(),
        physical_store=physical_store,
        key_provider=key_provider,
        spool_root=tmp_path / "spool",
        latest_frames=mailbox,
        formal_upload=None,
    )
    return capture, hardware, key_provider, mailbox


def _start_capture(capture: LivePhysicalCapture, gate: StageRecordingGate):
    results: Queue[object] = Queue()

    def _run() -> None:
        try:
            results.put(capture.capture("session-1", gate))
        except BaseException as exc:  # propagate the exact worker outcome to the test
            results.put(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return thread, results


def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("condition was not reached before timeout")
        time.sleep(0.005)


def _push_stage(
    transport: _ControlledTransport,
    *,
    start_s: int,
    first_value: int,
    first_source_index: int,
    integrity_event_offset: int | None = None,
) -> None:
    for offset, seconds_offset in enumerate((0, 3, 6, 9, 12, 15, 18, 20)):
        seconds = start_s + seconds_offset
        source_index = first_source_index + offset
        events = (
            (
                ProtocolIntegrityEvent(
                    8, source_index, "FUNCTION", 1, 3079
                ),
            )
            if offset == integrity_event_offset
            else ()
        )
        transport.push(
            _frame_at(seconds, first_value + offset, source_index), events=events
        )


def _read_committed_raw_values(tmp_path, key_provider: _KeyProvider) -> list[int]:
    frames = []
    for path in sorted(
        (tmp_path / "spool" / "sessions" / "session-1").glob("segment-*.ffps")
    ):
        frames.extend(read_segment(path, key_provider).frames)
    return [int(frame.values[0, 0]) for frame in frames]


def test_capture_reopens_between_stages_and_never_stages_preparation_frames(tmp_path) -> None:
    capture, hardware, key_provider, mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one", "two"))
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    transport = hardware.connections[0]

    transport.push(_frame_at(1, 1, 0))
    _wait_until(lambda: mailbox.publish_count == 1)
    gate.open_stage("one", duration_seconds=20)
    _push_stage(
        transport, start_s=10, first_value=10, first_source_index=1
    )
    _wait_until(lambda: gate.snapshot().stage_complete)
    _wait_until(lambda: transport.closed)
    gate.open_stage("two", duration_seconds=20)
    _wait_until(lambda: len(hardware.connections) == 2)
    second_transport = hardware.connections[1]
    _push_stage(
        second_transport,
        start_s=60,
        first_value=20,
        first_source_index=0,
    )

    result = results.get(timeout=3)
    thread.join(timeout=1)
    assert not isinstance(result, BaseException)
    assert result.committed
    assert result.stage_windows == (
        CapturedStageWindow("one", 0.0, 20.0, 8),
        CapturedStageWindow("two", 50.0, 70.0, 8),
    )
    assert result.acquisition.integrity_events == ()
    assert result.acquisition.reconstructed_frames == ()
    assert _read_committed_raw_values(tmp_path, key_provider) == [
        10, 11, 12, 13, 14, 15, 16, 17, 20, 21, 22, 23, 24, 25, 26, 27
    ]
    assert len(hardware.connections) == 2
    assert transport.closed
    assert second_transport.closed

    derived_path = next(
        (tmp_path / "spool" / "sessions" / "session-1").glob("derived-*.ffpd")
    )
    derived = read_derived_observation(derived_path, key_provider=key_provider)
    assert derived["hardware_processing"]["stage_windows"] == [
        {"stage_id": "one", "start_s": 0.0, "end_s": 20.0, "frame_count": 8},
        {"stage_id": "two", "start_s": 50.0, "end_s": 70.0, "frame_count": 8},
    ]
    assert derived["hardware_processing"]["communication_integrity"]["events"] == []


def test_capture_reopens_device_between_all_four_stages(tmp_path) -> None:
    capture, hardware, _key_provider, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one", "two", "three", "four"))
    thread, results = _start_capture(capture, gate)

    for stage_index, stage_id in enumerate(gate.expected_stage_ids):
        gate.open_stage(stage_id, duration_seconds=20)
        _wait_until(lambda: len(hardware.connections) == stage_index + 1)
        transport = hardware.connections[stage_index]
        _push_stage(
            transport,
            start_s=stage_index * 30,
            first_value=10 + stage_index * 10,
            first_source_index=0,
        )
        if stage_id != "four":
            _wait_until(lambda: gate.snapshot().stage_complete)
            _wait_until(lambda: transport.closed)

    result = results.get(timeout=3)
    thread.join(timeout=1)

    assert not isinstance(result, BaseException)
    assert result.committed
    assert [window.stage_id for window in result.stage_windows] == [
        "one",
        "two",
        "three",
        "four",
    ]
    assert result.stage_windows[-1].end_s - result.stage_windows[-1].start_s == 20
    assert len(hardware.connections) == 4
    assert all(transport.closed for transport in hardware.connections)


def test_cancel_before_first_stage_frame_stops_worker_and_allows_retry(tmp_path) -> None:
    capture, hardware, _key_provider, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    transport = hardware.connections[0]

    gate.open_stage("one", duration_seconds=20)
    gate.cancel_current_stage()
    transport.push(_frame_at(1, 1, 0))

    outcome = results.get(timeout=3)
    thread.join(timeout=1)
    assert isinstance(outcome, RetryableStageCaptureError)
    assert transport.closed
    gate.open_stage("one", duration_seconds=20)


def test_retry_discards_only_failed_stage_and_reuses_completed_stage(tmp_path) -> None:
    capture, hardware, key_provider, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one", "two"))
    first_thread, first_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    first_transport = hardware.connections[0]

    gate.open_stage("one", duration_seconds=20)
    _push_stage(
        first_transport, start_s=10, first_value=10, first_source_index=0
    )
    _wait_until(lambda: gate.snapshot().stage_complete)
    _wait_until(lambda: first_transport.closed)
    gate.open_stage("two", duration_seconds=20)
    _wait_until(lambda: len(hardware.connections) == 2)
    failed_transport = hardware.connections[1]
    failed_transport.push(_frame_at(60, 99, 8))
    failed_transport.disconnect()

    first_outcome = first_results.get(timeout=3)
    first_thread.join(timeout=1)
    assert isinstance(first_outcome, RetryableStageCaptureError)
    assert gate.snapshot().cancelled
    assert failed_transport.closed

    gate.open_stage("two", duration_seconds=20)
    second_thread, second_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 3)
    second_transport = hardware.connections[2]
    _push_stage(
        second_transport, start_s=70, first_value=20, first_source_index=0
    )

    result = second_results.get(timeout=3)
    second_thread.join(timeout=1)
    assert not isinstance(result, BaseException)
    assert result.committed
    assert result.stage_windows == (
        CapturedStageWindow("one", 0.0, 20.0, 8),
        CapturedStageWindow("two", 60.0, 80.0, 8),
    )
    assert _read_committed_raw_values(tmp_path, key_provider) == [
        10, 11, 12, 13, 14, 15, 16, 17, 20, 21, 22, 23, 24, 25, 26, 27
    ]
    assert 99 not in _read_committed_raw_values(tmp_path, key_provider)
    assert len(hardware.connections) == 3
    assert second_transport.closed


def test_connect_failure_cancels_open_stage_and_allows_same_stage_retry(tmp_path) -> None:
    hardware = _FailFirstConnectHardware()
    capture, _hardware, _keys, _mailbox = _capture_fixture(
        tmp_path, hardware=hardware
    )
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)

    first_thread, first_results = _start_capture(capture, gate)
    first_outcome = first_results.get(timeout=3)
    first_thread.join(timeout=1)

    assert isinstance(first_outcome, RetryableStageCaptureError)
    assert gate.snapshot().cancelled
    gate.open_stage("one", duration_seconds=20)

    second_thread, second_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(
        hardware.connections[0],
        start_s=10,
        first_value=10,
        first_source_index=0,
    )
    second_outcome = second_results.get(timeout=3)
    second_thread.join(timeout=1)

    assert not isinstance(second_outcome, BaseException)
    assert second_outcome.committed


def test_capture_identifies_state_initialization_failures_without_exposing_detail(
    tmp_path,
) -> None:
    capture, hardware, _keys, _mailbox = _capture_fixture(tmp_path)
    capture._sessions = _StateInitializationFailureSessions()
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)

    with pytest.raises(
        RetryableStageCaptureError,
        match="capture initialization failed: metadata$",
    ):
        capture.capture("session-1", gate)

    assert hardware.connections == []


def test_close_failure_cannot_override_stage_error_or_keep_worker_claimed(tmp_path) -> None:
    hardware = _FailFirstCloseHardware()
    capture, _hardware, _keys, _mailbox = _capture_fixture(
        tmp_path, hardware=hardware
    )
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)
    first_thread, first_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    hardware.connections[0].push(_frame_at(10, 10, 0))
    hardware.connections[0].disconnect()

    first_outcome = first_results.get(timeout=3)
    first_thread.join(timeout=1)

    assert isinstance(first_outcome, RetryableStageCaptureError)
    assert "transport disconnected" in str(first_outcome)
    assert hardware.connections[0].closed
    assert gate.snapshot().cancelled

    gate.open_stage("one", duration_seconds=20)
    second_thread, second_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 2)
    _push_stage(
        hardware.connections[1],
        start_s=40,
        first_value=20,
        first_source_index=0,
    )
    second_outcome = second_results.get(timeout=3)
    second_thread.join(timeout=1)

    assert not isinstance(second_outcome, BaseException)
    assert second_outcome.committed


def test_interrupted_stage_frames_are_retained_locally(tmp_path) -> None:
    from client.spool.segments import read_segment

    capture, hardware, keys, _ = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: bool(hardware.connections))
    hardware.connections[0].push(_frame_at(10, 255, 0))
    hardware.connections[0].disconnect()
    assert isinstance(results.get(timeout=3), RetryableStageCaptureError)
    thread.join(timeout=1)

    [attempt] = (tmp_path / "spool-interrupted").iterdir()
    assert (attempt / "interrupted.json").is_file()
    frames = [
        frame
        for segment in attempt.glob("*.ffps")
        for frame in read_segment(segment, keys).frames
    ]
    assert [int(frame.values[0, 0]) for frame in frames] == [255]
    assert not any((tmp_path / "spool" / ".sa").iterdir())


def test_merged_stage_survives_a_failed_attempt_cleanup(tmp_path, monkeypatch) -> None:
    from client.spool.stage_attempt import StageAttemptSpool

    capture, hardware, _keys, _ = _capture_fixture(tmp_path)

    def locked(self, *, reason: str) -> None:
        raise PermissionError("file in use")

    monkeypatch.setattr(StageAttemptSpool, "discard", locked)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(hardware.connections[0], start_s=10, first_value=20, first_source_index=0)
    outcome = results.get(timeout=3)
    thread.join(timeout=1)

    assert not isinstance(outcome, BaseException), outcome
    assert outcome.committed


def test_abandonment_preserves_original_frames_from_the_open_stage(tmp_path) -> None:
    from client.spool.session_commit import read_failed_capture

    capture, hardware, keys, _ = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("eyes-open", "eyes-closed"))
    gate.open_stage("eyes-open", 20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: bool(hardware.connections))
    transport = hardware.connections[0]
    transport.push(_frame_at(10, 255, 0))
    _wait_until(lambda: gate.snapshot().elapsed_seconds == 0 and (
        tmp_path / "spool" / ".sa"
    ).exists())

    gate.request_abandonment()
    transport.disconnect()
    thread.join(timeout=3)

    assert not thread.is_alive()
    result = results.get_nowait()
    assert not isinstance(result, BaseException), result
    assert result.original_frames_preserved, result.reason
    diagnostic, frames = read_failed_capture(tmp_path / "spool", session_id="session-1", key_provider=keys)
    assert diagnostic["partial_stage"]["stage_id"] == "eyes-open"
    assert len(frames) == 1
    assert int(frames[0].values[0, 0]) == 255


def test_cancel_before_merge_discards_pending_stage_and_allows_retry(
    tmp_path, monkeypatch
) -> None:
    capture, hardware, _keys, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    seal_blocked = threading.Event()
    release_seal = threading.Event()
    original_seal = StageAttemptSpool.seal
    blocked_once = False

    def _blocking_first_seal(attempt):
        nonlocal blocked_once
        sealed = original_seal(attempt)
        if not blocked_once:
            blocked_once = True
            seal_blocked.set()
            assert release_seal.wait(timeout=2)
        return sealed

    monkeypatch.setattr(StageAttemptSpool, "seal", _blocking_first_seal)
    gate.open_stage("one", duration_seconds=20)
    first_thread, first_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(
        hardware.connections[0],
        start_s=10,
        first_value=10,
        first_source_index=0,
    )
    _wait_until(seal_blocked.is_set)

    try:
        cancellation_accepted = gate.request_cancellation()
    finally:
        release_seal.set()
    assert cancellation_accepted

    first_outcome = first_results.get(timeout=3)
    first_thread.join(timeout=1)
    assert isinstance(first_outcome, RetryableStageCaptureError)
    assert capture._states["session-1"].stager.stage_windows == ()
    assert not tuple(
        (tmp_path / "spool" / ".staging" / "session-1").glob("segment-*.ffps")
    )

    gate.open_stage("one", duration_seconds=20)
    second_thread, second_results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 2)
    _push_stage(
        hardware.connections[1],
        start_s=40,
        first_value=20,
        first_source_index=0,
    )
    second_outcome = second_results.get(timeout=3)
    second_thread.join(timeout=1)

    assert not isinstance(second_outcome, BaseException)
    assert second_outcome.committed


def test_cancel_after_merge_cannot_split_final_stager_from_gate_acknowledgement(
    tmp_path, monkeypatch
) -> None:
    capture, hardware, _keys, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    merge_succeeded = threading.Event()
    release_merge = threading.Event()
    original_merge = ValidSessionStager.append_verified_stage

    def _merge_then_block(stager, attempt, window):
        original_merge(stager, attempt, window)
        merge_succeeded.set()
        assert release_merge.wait(timeout=2)

    monkeypatch.setattr(
        ValidSessionStager, "append_verified_stage", _merge_then_block
    )
    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(
        hardware.connections[0],
        start_s=10,
        first_value=10,
        first_source_index=0,
    )
    _wait_until(merge_succeeded.is_set)

    assert [
        window.stage_id
        for window in capture._states["session-1"].stager.stage_windows
    ] == ["one"]
    assert gate.snapshot().completed_windows == ()
    try:
        assert not gate.request_cancellation()
    finally:
        release_merge.set()

    outcome = results.get(timeout=3)
    thread.join(timeout=1)
    assert not isinstance(outcome, BaseException)
    assert outcome.committed
    assert gate.snapshot().session_complete
    assert [window.stage_id for window in gate.snapshot().completed_windows] == [
        "one"
    ]


def test_rollback_cleanup_failure_fails_closed_and_blocks_stage_retry(
    tmp_path, monkeypatch
) -> None:
    capture, hardware, _keys, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))
    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(
        lambda: len(hardware.connections) == 1 and "session-1" in capture._states
    )
    stager = capture._states["session-1"].stager
    original_close = stager._writer.close

    def _write_then_fail():
        original_close()
        raise OSError("controlled final-writer failure")

    monkeypatch.setattr(stager._writer, "close", _write_then_fail)
    monkeypatch.setattr(
        stager,
        "_remove_transaction_paths",
        lambda _existing: (_ for _ in ()).throw(
            OSError("controlled rollback cleanup failure")
        ),
    )
    _push_stage(
        hardware.connections[0],
        start_s=10,
        first_value=10,
        first_source_index=0,
    )

    outcome = results.get(timeout=3)
    thread.join(timeout=1)

    assert isinstance(outcome, FinalSessionStorageError)
    assert "session-1" not in capture._states
    assert gate.snapshot().cancelled
    with pytest.raises(RuntimeError, match="recording session has failed"):
        gate.open_stage("one", duration_seconds=20)
    assert not (tmp_path / "spool" / ".staging" / "session-1").exists()
    parked = tmp_path / "spool-interrupted" / "session-1"
    assert (parked / "interrupted.json").is_file()
    assert tuple(parked.glob("*.ffps"))


def test_full_disk_keeps_completed_stages_and_the_current_attempt(
    tmp_path, monkeypatch
) -> None:
    from client.spool import stage_attempt

    capture, hardware, keys, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one", "two"))
    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(hardware.connections[0], start_s=10, first_value=10, first_source_index=0)
    _wait_until(lambda: gate.snapshot().stage_complete)
    _wait_until(lambda: hardware.connections[0].closed)

    stager = capture._states["session-1"].stager
    completed = {path.name for path in stager.staging_directory.glob("*.ffps")}
    assert completed

    def disk_full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(stager._writer, "close", disk_full)
    monkeypatch.setattr(stager, "_remove_transaction_paths", disk_full)
    monkeypatch.setattr(stage_attempt, "atomic_write", disk_full)
    gate.open_stage("two", duration_seconds=20)
    _wait_until(lambda: len(hardware.connections) == 2)
    _push_stage(hardware.connections[1], start_s=40, first_value=30, first_source_index=0)
    outcome = results.get(timeout=3)
    thread.join(timeout=1)

    assert isinstance(outcome, FinalSessionStorageError)
    staging = tmp_path / "spool" / ".staging" / "session-1"
    assert completed <= {path.name for path in staging.glob("*.ffps")}
    kept = [
        int(frame.values[0, 0])
        for name in completed
        for frame in read_segment(staging / name, keys).frames
    ]
    assert sorted(kept) == list(range(10, 18))
    [attempt] = (tmp_path / "spool" / ".sa").iterdir()
    current = [
        int(frame.values[0, 0])
        for path in attempt.glob("*.ffps")
        for frame in read_segment(path, keys).frames
    ]
    assert sorted(current) == list(range(30, 38))


@pytest.mark.parametrize("failure_point", ("staged_frames", "quality", "commit"))
def test_finalization_failures_discard_whole_session_without_stage_retry(
    tmp_path, monkeypatch, failure_point: str
) -> None:
    capture, hardware, _keys, _mailbox = _capture_fixture(tmp_path)
    gate = StageRecordingGate(expected_stage_ids=("one",))

    if failure_point == "staged_frames":
        monkeypatch.setattr(
            ValidSessionStager,
            "staged_frames",
            lambda _self: (_ for _ in ()).throw(OSError("controlled staged read failure")),
        )
    elif failure_point == "quality":
        monkeypatch.setattr(
            DoP4864HardwareQualityGate,
            "evaluate",
            lambda _self, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("controlled quality failure")
            ),
        )
    else:
        monkeypatch.setattr(
            ValidSessionStager,
            "commit_valid",
            lambda _self, **_kwargs: (_ for _ in ()).throw(
                OSError("controlled commit failure")
            ),
        )

    gate.open_stage("one", duration_seconds=20)
    thread, results = _start_capture(capture, gate)
    _wait_until(lambda: len(hardware.connections) == 1)
    _push_stage(
        hardware.connections[0],
        start_s=10,
        first_value=10,
        first_source_index=0,
    )

    outcome = results.get(timeout=3)
    thread.join(timeout=1)

    assert not isinstance(outcome, BaseException)
    assert outcome.validity is SessionValidity.INVALID
    assert not outcome.committed
    assert gate.snapshot().session_complete
    assert not gate.snapshot().cancelled
    assert not (tmp_path / "spool" / ".staging" / "session-1").exists()
