from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from client.hardware_integration.live_hardware_acquisition import QtLiveHardwareAcquisition
from client.device.protocol import RawFrame


def _frame_at(seconds: float, source_index: int) -> RawFrame:
    values = np.ones((48, 64), dtype=np.uint8)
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


def _stage(stage_id: str):
    return SimpleNamespace(stage_id=stage_id, duration_seconds=20)


def test_bridge_prepares_session_on_caller_thread_before_starting_worker(qtbot) -> None:
    caller_thread = threading.get_ident()
    prepared_threads: list[int] = []
    capture_threads: list[int] = []
    failed: list[str] = []

    def _prepare(_session_id: str) -> None:
        prepared_threads.append(threading.get_ident())

    def _capture(_session_id: str, _gate):
        capture_threads.append(threading.get_ident())
        raise RuntimeError("expected test stop")

    acquisition = QtLiveHardwareAcquisition(
        _capture,
        prepare_session=_prepare,
        expected_stage_ids=("one",),
    )
    acquisition.set_callbacks(
        on_progress=lambda _elapsed: None,
        on_complete=lambda _result: None,
        on_failure=failed.append,
    )

    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(lambda: bool(failed))

    assert prepared_threads == [caller_thread]
    assert len(capture_threads) == 1
    assert capture_threads[0] != caller_thread


def test_bridge_opens_each_stage_manually_without_restarting_capture(qtbot) -> None:
    completed: list[object] = []
    failed: list[str] = []
    progress: list[int] = []
    capture_calls: list[str] = []

    def _capture(session_id: str, gate):
        capture_calls.append(session_id)
        source_index = 0
        stage_times = {"one": (10.0, 30.0), "two": (60.0, 80.0)}
        while not gate.snapshot().session_complete:
            snapshot = gate.snapshot()
            if snapshot.stage_id in stage_times and not snapshot.stage_complete:
                start, end = stage_times[snapshot.stage_id]
                gate.observe(_frame_at(start, source_index))
                source_index += 1
                decision = gate.observe(_frame_at(end, source_index))
                source_index += 1
                assert gate.begin_stage_commit(decision.window)
                gate.complete_stage_commit(decision.window)
            else:
                time.sleep(0.001)
        return SimpleNamespace(committed=True, stage_windows=gate.snapshot().completed_windows)

    acquisition = QtLiveHardwareAcquisition(
        _capture, expected_stage_ids=("one", "two")
    )
    acquisition.set_callbacks(
        on_progress=progress.append,
        on_complete=completed.append,
        on_failure=failed.append,
    )

    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(lambda: progress.count(20) == 1)

    assert capture_calls == ["session-1"]
    assert completed == []
    qtbot.wait(150)
    assert progress.count(20) == 1

    acquisition.start_stage("session-1", _stage("two"))
    qtbot.waitUntil(lambda: bool(completed))

    assert capture_calls == ["session-1"]
    assert progress.count(20) == 2
    assert completed[0].committed
    assert [window.stage_id for window in completed[0].stage_windows] == ["one", "two"]
    assert failed == []


def test_bridge_reports_failure_and_can_retry_same_stage_with_new_worker(qtbot) -> None:
    completed: list[object] = []
    failed: list[str] = []
    capture_calls = 0

    def _capture(_session_id: str, gate):
        nonlocal capture_calls
        capture_calls += 1
        if capture_calls == 1:
            gate.cancel_current_stage()
            raise RuntimeError("serial disconnected")
        gate.observe(_frame_at(10, 0))
        decision = gate.observe(_frame_at(30, 1))
        assert gate.begin_stage_commit(decision.window)
        gate.complete_stage_commit(decision.window)
        return SimpleNamespace(committed=True, stage_windows=gate.snapshot().completed_windows)

    acquisition = QtLiveHardwareAcquisition(_capture, expected_stage_ids=("one",))
    acquisition.set_callbacks(
        on_progress=lambda _elapsed: None,
        on_complete=completed.append,
        on_failure=failed.append,
    )

    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(lambda: bool(failed))
    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(lambda: bool(completed))

    assert failed == ["RuntimeError: serial disconnected"]
    assert capture_calls == 2
    assert completed[0].committed


@pytest.mark.parametrize("first_committed", [False, True])
def test_bridge_accepts_new_session_after_final_outcome(qtbot, first_committed) -> None:
    completed: list[object] = []
    progress: list[int] = []
    prepared: list[str] = []
    captures: list[str] = []

    def _capture(session_id: str, gate):
        captures.append(session_id)
        gate.observe(_frame_at(10, 0))
        decision = gate.observe(_frame_at(30, 1))
        assert gate.begin_stage_commit(decision.window)
        gate.complete_stage_commit(decision.window)
        return SimpleNamespace(
            session_id=session_id,
            committed=first_committed if session_id == "session-1" else True,
            stage_windows=gate.snapshot().completed_windows,
        )

    acquisition = QtLiveHardwareAcquisition(
        _capture, prepare_session=prepared.append, expected_stage_ids=("one",)
    )
    acquisition.set_callbacks(
        on_progress=progress.append,
        on_complete=completed.append,
        on_failure=pytest.fail,
    )

    for index, session_id in enumerate(("session-1", "session-2"), start=1):
        acquisition.start_stage(session_id, _stage("one"))
        qtbot.waitUntil(lambda: len(completed) == index)

    assert prepared == captures == ["session-1", "session-2"]
    assert [result.session_id for result in completed] == captures
    assert [result.committed for result in completed] == [first_committed, True]
    assert [len(result.stage_windows) for result in completed] == [1, 1]
    assert progress.count(20) == 2


def test_bridge_waits_for_durable_merge_before_terminal_progress_and_count(qtbot) -> None:
    boundary_reached = threading.Event()
    release_failure = threading.Event()
    completed: list[object] = []
    failed: list[str] = []
    progress: list[int] = []
    capture_calls = 0

    def _capture(_session_id: str, gate):
        nonlocal capture_calls
        capture_calls += 1
        gate.observe(_frame_at(10, 0))
        decision = gate.observe(_frame_at(30, 1))
        assert decision.window is not None
        if capture_calls == 1:
            boundary_reached.set()
            assert release_failure.wait(timeout=2)
            gate.cancel_current_stage()
            raise RuntimeError("durable merge failed")
        assert gate.begin_stage_commit(decision.window)
        gate.complete_stage_commit(decision.window)
        return SimpleNamespace(
            committed=True,
            stage_windows=gate.snapshot().completed_windows,
        )

    acquisition = QtLiveHardwareAcquisition(_capture, expected_stage_ids=("one",))
    acquisition.set_callbacks(
        on_progress=progress.append,
        on_complete=completed.append,
        on_failure=failed.append,
    )

    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(boundary_reached.is_set)
    qtbot.wait(150)

    assert progress.count(20) == 0
    assert completed == []

    release_failure.set()
    qtbot.waitUntil(lambda: bool(failed))
    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(lambda: bool(completed))

    assert failed == ["RuntimeError: durable merge failed"]
    assert progress.count(20) == 1
    assert capture_calls == 2
    assert [window.stage_id for window in completed[0].stage_windows] == ["one"]


def test_stop_during_worker_commit_keeps_durable_completion_consistent(qtbot) -> None:
    commit_started = threading.Event()
    release_commit = threading.Event()
    completed: list[object] = []
    failed: list[str] = []
    progress: list[int] = []

    def _capture(_session_id: str, gate):
        gate.observe(_frame_at(10, 0))
        decision = gate.observe(_frame_at(30, 1))
        assert decision.window is not None
        assert gate.begin_stage_commit(decision.window)
        commit_started.set()
        assert release_commit.wait(timeout=2)
        gate.complete_stage_commit(decision.window)
        return SimpleNamespace(
            committed=True,
            stage_windows=gate.snapshot().completed_windows,
        )

    acquisition = QtLiveHardwareAcquisition(_capture, expected_stage_ids=("one",))
    acquisition.set_callbacks(
        on_progress=progress.append,
        on_complete=completed.append,
        on_failure=failed.append,
    )
    acquisition.start_stage("session-1", _stage("one"))
    qtbot.waitUntil(commit_started.is_set)

    acquisition.stop("session-1")
    release_commit.set()
    qtbot.waitUntil(lambda: bool(completed) or bool(failed))

    assert failed == []
    assert progress.count(20) == 1
    assert completed[0].committed
    assert [window.stage_id for window in completed[0].stage_windows] == ["one"]


def test_bridge_rejects_session_change_without_opening_another_window(qtbot) -> None:
    worker_exited = threading.Event()
    failed: list[str] = []

    def _capture(_session_id: str, gate):
        try:
            while not gate.snapshot().cancelled:
                time.sleep(0.001)
            raise RuntimeError("cancelled")
        finally:
            worker_exited.set()

    acquisition = QtLiveHardwareAcquisition(
        _capture, expected_stage_ids=("one", "two")
    )
    acquisition.set_callbacks(
        on_progress=lambda _elapsed: None,
        on_complete=lambda _result: None,
        on_failure=failed.append,
    )
    acquisition.start_stage("session-1", _stage("one"))

    with pytest.raises(RuntimeError, match="cannot span sessions"):
        acquisition.start_stage("session-2", _stage("two"))

    acquisition.stop("session-1")

    assert acquisition.wait_for_worker(timeout_seconds=1.0)
    assert worker_exited.is_set()
    qtbot.wait(20)
    assert failed == []
