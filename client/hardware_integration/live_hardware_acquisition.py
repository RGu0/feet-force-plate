"""Qt bridge for operator-started stages on one supervised capture worker."""

from __future__ import annotations

from collections.abc import Callable
import threading

from PySide6.QtCore import QObject, QTimer, Signal

from client.device.stage_windows import StageGateSnapshot, StageRecordingGate
from client.workflow.protocol import default_standard_protocol


class QtLiveHardwareAcquisition(QObject):
    """Open manual recording windows and marshal worker events to the Qt thread."""

    capture_finished = Signal(object, object)
    capture_failed = Signal(object, str)
    capture_abandoned = Signal(str)

    def __init__(
        self,
        capture_session: Callable[[str, StageRecordingGate], object],
        *,
        prepare_session: Callable[[str], object | None] | None = None,
        expected_stage_ids: tuple[str, ...] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._capture_session = capture_session
        self._prepare_session = prepare_session or (lambda _session_id: None)
        self._expected_stage_ids = (
            tuple(stage.stage_id for stage in default_standard_protocol().stages)
            if expected_stage_ids is None
            else expected_stage_ids
        )
        self._gate = StageRecordingGate(
            expected_stage_ids=self._expected_stage_ids
        )
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._session_id: str | None = None
        self._stage_id: str | None = None
        self._stage_duration_seconds = 0
        self._completed_stages = 0
        self._stage_completion_delivered = False
        self._last_elapsed = -1
        self._ui_stages_completed = False
        self._capture_result: object | None = None
        self._on_progress: Callable[[int], None] = lambda _elapsed: None
        self._on_complete: Callable[[object], None] = lambda _result: None
        self._on_failure: Callable[[str], None] = lambda _message: None
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self.capture_finished.connect(self._deliver_complete)
        self.capture_failed.connect(self._deliver_failure)
        self.capture_abandoned.connect(self._reset_session)

    def set_callbacks(
        self,
        *,
        on_progress: Callable[[int], None],
        on_complete: Callable[[object], None],
        on_failure: Callable[[str], None],
    ) -> None:
        self._on_progress = on_progress
        self._on_complete = on_complete
        self._on_failure = on_failure

    def start_stage(self, session_id: str, stage) -> None:
        if self._session_id is None:
            preflight_result = self._prepare_session(session_id)
            if preflight_result is not None:
                self._on_complete(preflight_result)
                return
            self._session_id = session_id
            self._gate.bind_session(session_id)
        elif self._session_id != session_id:
            raise RuntimeError("one live acquisition bridge cannot span sessions")

        stage_id_value = getattr(stage.stage_id, "value", stage.stage_id)
        stage_id = str(stage_id_value)
        duration_seconds = int(stage.duration_seconds)
        if duration_seconds <= 0:
            raise ValueError("stage duration must be positive")
        self._gate.open_stage(stage_id, duration_seconds)
        self._stage_id = stage_id
        self._stage_duration_seconds = duration_seconds
        self._stage_completion_delivered = False
        self._last_elapsed = -1

        with self._thread_lock:
            if self._thread is None:
                self._stop_requested.clear()
                self._thread = threading.Thread(
                    target=self._capture,
                    args=(session_id,),
                    name=f"live-hardware-capture-{session_id}",
                    daemon=True,
                )
                self._thread.start()
        self._timer.start()

    def start(self, _session_id: str) -> None:
        raise RuntimeError("live hardware acquisition requires a staged protocol")

    def finish(self, session_id: str) -> None:
        if session_id == self._session_id:
            self._maybe_deliver_complete()

    def stop(self, session_id: str) -> None:
        """Cancel only the active attempt; the worker closes its owned transport."""

        if session_id == self._session_id:
            with self._thread_lock:
                if self._gate.request_cancellation():
                    self._stop_requested.set()
                    self._timer.stop()

    def abandon(self, session_id: str) -> None:
        if session_id != self._session_id:
            return
        with self._thread_lock:
            self._gate.request_abandonment()
            self._stop_requested.set()
            self._timer.stop()
            worker_running = self._thread is not None
        if not worker_running:
            self._reset_session(session_id)

    def _reset_session(self, session_id: str) -> None:
        if self._session_id != session_id:
            return
        self._gate = StageRecordingGate(expected_stage_ids=self._expected_stage_ids)
        self._session_id = None
        self._stage_id = None
        self._stage_duration_seconds = 0
        self._completed_stages = 0
        self._stage_completion_delivered = False
        self._last_elapsed = -1
        self._ui_stages_completed = False
        self._capture_result = None

    def wait_for_worker(self, *, timeout_seconds: float) -> bool:
        """Wait a bounded time for the current capture worker to exit."""

        if timeout_seconds < 0:
            raise ValueError("timeout_seconds cannot be negative")
        with self._thread_lock:
            worker = self._thread
        if worker is None:
            return True
        if worker is threading.current_thread():
            return False
        worker.join(timeout_seconds)
        return not worker.is_alive()

    def _capture(self, session_id: str) -> None:
        # A reset replaces the gate, which identifies the session this worker serves.
        gate = self._gate
        try:
            result = self._capture_session(session_id, gate)
        except Exception as exc:
            with self._thread_lock:
                self._thread = None
                stop_requested = self._stop_requested.is_set()
                abandoned = self._gate.snapshot().abandoned
            if abandoned:
                self.capture_abandoned.emit(session_id)
                return
            if stop_requested:
                return
            self.capture_failed.emit(gate, f"{type(exc).__name__}: {exc}")
            return
        with self._thread_lock:
            self._thread = None
            stop_requested = self._stop_requested.is_set()
            abandoned = self._gate.snapshot().abandoned
        if abandoned:
            self.capture_abandoned.emit(session_id)
            return
        if stop_requested:
            return
        self.capture_finished.emit(gate, result)

    def _tick(self) -> None:
        snapshot = self._gate.snapshot()
        if self._stage_id is None or snapshot.stage_id != self._stage_id:
            return
        if snapshot.cancelled:
            self._timer.stop()
            return
        elapsed = min(
            self._stage_duration_seconds, int(snapshot.elapsed_seconds)
        )
        if not snapshot.stage_complete:
            elapsed = min(elapsed, max(0, self._stage_duration_seconds - 1))
            if elapsed != self._last_elapsed:
                self._last_elapsed = elapsed
                self._on_progress(elapsed)
            return
        self._deliver_durable_stage_completion(snapshot)

    def _deliver_complete(self, gate: object, result: object) -> None:
        if gate is not self._gate:
            return
        self._capture_result = result
        self._maybe_deliver_complete()

    def _deliver_failure(self, gate: object, message: str) -> None:
        if gate is not self._gate:
            return
        self._timer.stop()
        self._capture_result = None
        snapshot = self._gate.snapshot()
        durable_stage_completed = self._deliver_durable_stage_completion(snapshot)
        if durable_stage_completed and not snapshot.session_complete:
            return
        self._on_failure(message)

    def _deliver_durable_stage_completion(self, snapshot: StageGateSnapshot) -> bool:
        if snapshot.stage_id != self._stage_id or not snapshot.stage_complete:
            return False
        if self._stage_completion_delivered:
            return True

        self._stage_completion_delivered = True
        self._completed_stages = len(snapshot.completed_windows)
        self._ui_stages_completed = snapshot.session_complete
        self._last_elapsed = self._stage_duration_seconds
        self._timer.stop()
        self._on_progress(self._stage_duration_seconds)
        self._maybe_deliver_complete()
        return True

    def _maybe_deliver_complete(self) -> None:
        result = self._capture_result
        if result is None or not self._ui_stages_completed:
            return
        self._timer.stop()
        # Both the worker and the durable stage callbacks have completed.
        if self._session_id is not None:
            self._reset_session(self._session_id)
        self._on_complete(result)
