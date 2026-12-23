"""Frames already on disk survive a storage failure (RAY-1118)."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import time

import numpy as np
import pytest

from client.device.protocol import RawFrame
from client.device.stage_windows import CapturedStageWindow
from client.spool import session_commit, stage_attempt
from client.spool.segments import read_segment
from client.spool.session_commit import (
    FinalSessionStorageError,
    ValidSessionStager,
    park_unfinished_captures,
    read_failed_capture,
)
from client.spool.stage_attempt import StageAttemptSpool
from client.spool.state_store import SensitiveBlobCodec, StateStore
from client.sync.runtime import PackagedUploadRuntime

HOUR_NS = 60 * 60 * 1_000_000_000


class _Keys:
    def get_key(self) -> bytes:
        return b"a" * 32


def _frame(index: int, seconds: float) -> RawFrame:
    values = np.full((48, 64), index, dtype=np.uint8)
    values.setflags(write=False)
    return RawFrame(
        values=values,
        host_monotonic_ns=round(seconds * 1_000_000_000),
        host_wall_time_ns=1_000_000_000 + round(seconds * 1_000_000_000),
        source_index=index,
        device_frame_seq=None,
        device_timestamp_ns=None,
        quality_flags=frozenset(),
    )


def _attempt(spool: Path, stage_id: str, *frames: RawFrame) -> StageAttemptSpool:
    attempt = StageAttemptSpool(
        spool,
        session_id="session-1",
        stage_id=stage_id,
        key_provider=_Keys(),
        versions={"protocol": "test/1"},
    )
    for frame in frames:
        attempt.append(frame)
    return attempt


@pytest.fixture
def store(tmp_path):
    result = StateStore(
        tmp_path / "state.sqlite3", codec=SensitiveBlobCodec(_Keys())
    )
    yield result
    result.close()


@pytest.fixture
def stager(tmp_path, store):
    spool = tmp_path / "spool"
    result = ValidSessionStager(
        spool,
        session_id="session-1",
        key_provider=_Keys(),
        store=store,
        subject_uuid="subject",
        consent_id=None,
        versions={"protocol": "test/1"},
        started_at_ns=1,
        expected_stage_ids=("stage-1", "stage-2"),
    )
    attempt = _attempt(spool, "stage-1", _frame(0, 0), _frame(1, 6))
    result.append_verified_stage(
        attempt.seal(), CapturedStageWindow("stage-1", 0, 20, 2)
    )
    attempt.discard(reason="merged")
    return result


def _disk_error(code: int):
    def fail(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    return fail


def _poison(stager: ValidSessionStager, monkeypatch, code: int) -> None:
    attempt = _attempt(stager._root, "stage-2", _frame(2, 30), _frame(3, 36))
    sealed = attempt.seal()
    with monkeypatch.context() as patch:
        original = stager._writer.close

        def written_then_failed():
            original()
            raise OSError(code, os.strerror(code))

        patch.setattr(stager._writer, "close", written_then_failed)
        patch.setattr(stager, "_remove_transaction_paths", _disk_error(code))
        with pytest.raises(FinalSessionStorageError):
            stager.append_verified_stage(
                sealed, CapturedStageWindow("stage-2", 30, 50, 2)
            )
    attempt.discard(reason="only the final session matters here")


def _record(directory: Path) -> dict:
    return json.loads(
        SensitiveBlobCodec(_Keys()).decrypt(
            (directory / "interrupted.json").read_bytes(),
            context=f"interrupted-attempt:{directory.name}",
        )
    )


def _indexes(directory: Path, names) -> list[int]:
    return sorted(
        frame.source_index
        for name in names
        for frame in read_segment(directory / name, _Keys()).frames
    )


def _age(spool: Path, *, hours: int = 2) -> None:
    then = time.time_ns() - hours * HOUR_NS
    for path in (*spool.rglob("*"),):
        os.utime(path, ns=(then, then))


def _start_client(spool: Path, store: StateStore) -> None:
    class _Idle:
        def start(self) -> None: ...

        def stop(self) -> None: ...

        def close(self) -> None: ...

    runtime = PackagedUploadRuntime(
        spool_root=spool,
        key_provider=_Keys(),
        physical_store=store,
        upload_scheduler=_Idle(),
        http_client=_Idle(),
    )
    runtime.start()
    runtime.close()


@pytest.mark.parametrize("code", (errno.ENOSPC, errno.EIO))
def test_failed_storage_parks_completed_stages_for_manual_handling(
    tmp_path, stager, store, monkeypatch, code
) -> None:
    _poison(stager, monkeypatch, code)

    stager.retain_poisoned()

    parked = tmp_path / "spool-interrupted" / "session-1"
    record = _record(parked)
    assert record["disposition"] == "MANUAL_HANDLING_REQUIRED"
    assert record["session_id"] == "session-1"
    assert [window["stage_id"] for window in record["stage_windows"]] == ["stage-1"]
    assert _indexes(parked, record["segment_names"]) == [0, 1]
    assert _indexes(parked, record["unmerged_file_names"]) == [2, 3]
    assert not (tmp_path / "spool" / ".staging" / "session-1").exists()
    with pytest.raises(KeyError):
        store.session_status("session-1")


def test_disk_still_full_leaves_frames_until_a_later_start_records_them(
    tmp_path, stager, store, monkeypatch
) -> None:
    _poison(stager, monkeypatch, errno.ENOSPC)
    staging = tmp_path / "spool" / ".staging" / "session-1"
    _age(tmp_path / "spool")
    with monkeypatch.context() as patch:
        patch.setattr(stage_attempt, "atomic_write", _disk_error(errno.ENOSPC))
        with pytest.raises(OSError):
            stager.retain_poisoned()
        # Starting while the disk is still full must neither fail nor lose data.
        _start_client(tmp_path / "spool", store)
    assert _indexes(staging, [p.name for p in staging.glob("*.ffps")]) == [0, 1, 2, 3]

    _age(tmp_path / "spool")
    _start_client(tmp_path / "spool", store)

    parked = tmp_path / "spool-interrupted" / "session-1"
    record = _record(parked)
    assert record["disposition"] == "MANUAL_HANDLING_REQUIRED"
    assert _indexes(parked, record["file_names"]) == [0, 1, 2, 3]
    assert not staging.exists()


def test_failure_record_written_before_the_move_failed_is_archived_at_start(
    tmp_path, stager, store, monkeypatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(session_commit, "_promote_failed_capture", _disk_error(errno.EIO))
        with pytest.raises(OSError):
            stager.preserve_quality_failure(ended_at_ns=2, diagnostic={"a": 1})
    _age(tmp_path / "spool")

    _start_client(tmp_path / "spool", store)

    diagnostic, frames = read_failed_capture(
        tmp_path / "spool", session_id="session-1", key_provider=_Keys()
    )
    assert diagnostic["a"] == 1
    assert [frame.source_index for frame in frames] == [0, 1]


def test_interrupted_attempt_left_behind_is_parked_at_start(tmp_path, store) -> None:
    spool = tmp_path / "spool"
    attempt = _attempt(spool, "stage-1", _frame(0, 0), _frame(1, 6))
    name = attempt.staging_directory.name
    _age(spool)

    _start_client(spool, store)

    parked = tmp_path / "spool-interrupted" / name
    assert _record(parked)["source"] == ".sa"
    assert _indexes(parked, [p.name for p in parked.glob("*.ffps")]) == [0, 1]


def test_start_leaves_a_capture_that_may_still_be_running(
    tmp_path, stager, store
) -> None:
    _start_client(tmp_path / "spool", store)

    assert stager.staging_directory.is_dir()
    assert not (tmp_path / "spool-interrupted").exists()
    assert [frame.source_index for frame in stager.staged_frames()] == [0, 1]


def test_one_directory_that_cannot_move_does_not_stop_the_others(
    tmp_path, stager
) -> None:
    spool = tmp_path / "spool"
    other = spool / ".staging" / "session-2"
    other.mkdir()
    (other / "segment-000000-x.tmp").write_bytes(b"sealed")
    blocker = tmp_path / "spool-interrupted" / "session-1"
    blocker.mkdir(parents=True)
    (blocker / "existing").write_bytes(b"kept")
    _age(spool)

    assert park_unfinished_captures(spool, _Keys(), now_ns=time.time_ns()) == 1

    assert stager.staging_directory.is_dir()
    assert (blocker / "existing").read_bytes() == b"kept"
    assert (tmp_path / "spool-interrupted" / "session-2").is_dir()


def test_only_a_poisoned_session_can_be_set_aside(stager) -> None:
    with pytest.raises(RuntimeError, match="poisoned"):
        stager.retain_poisoned()
