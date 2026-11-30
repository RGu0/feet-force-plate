"""Authenticated raw frame transport for integration's pending-review sessions."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from client.device.protocol import RawFrame
from client.device.stage_windows import CapturedStageWindow
from client.hardware_standardization.models import BaselineReference
from client.security.key_envelope import DualEnvelopeBlobCodec, TerminalKeyHandle

_SHAPE = (48, 64)
_FRAME_BYTES = _SHAPE[0] * _SHAPE[1]
_MAX_FRAMES = 4096
_MAX_HEADER = 512 * 1024
_MAX_ENVELOPE = 2 * (_MAX_HEADER + _MAX_FRAMES * _FRAME_BYTES)
_COUNT = Annotated[int, Field(strict=True, ge=0)]


class _FrameMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host_monotonic_ns: _COUNT
    host_wall_time_ns: _COUNT
    source_index: _COUNT
    device_frame_seq: _COUNT | None
    device_timestamp_ns: _COUNT | None
    quality_flags: list[str]


class _CaptureHeader(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    frames: Annotated[list[_FrameMetadata], Field(min_length=1, max_length=_MAX_FRAMES)]
    baseline: BaselineReference | None
    stage_windows: tuple[CapturedStageWindow, ...] = ()


@dataclass(frozen=True, slots=True)
class OpenedCaptureSegment:
    frames: tuple[RawFrame, ...]
    baseline: BaselineReference | None
    stage_windows: tuple[CapturedStageWindow, ...]


def _context(tenant_id: UUID, session_id: UUID, index: int) -> str:
    if index < 0:
        raise ValueError("segment index must be non-negative")
    return f"ffp-integration-raw/1:{tenant_id}:{session_id}:{index}"


def seal_capture_segment(
    tenant_id: UUID,
    session_id: UUID,
    index: int,
    frames: tuple[RawFrame, ...],
    *,
    codec: DualEnvelopeBlobCodec,
    baseline: BaselineReference | None = None,
    stage_windows: tuple[CapturedStageWindow, ...] = (),
) -> bytes:
    """Seal original counts and time metadata without modifying the local spool."""
    if index != 0 and (baseline is not None or stage_windows):
        raise ValueError("only segment zero carries capture context")
    if index == 0 and baseline is None:
        raise ValueError("the first segment needs the unloaded baseline")
    if any(frame.values.shape != _SHAPE or frame.values.dtype != np.uint8 for frame in frames):
        raise ValueError("pending capture requires original 48×64 uint8 frames")
    header = _CaptureHeader(
        frames=[
            _FrameMetadata(
                host_monotonic_ns=frame.host_monotonic_ns,
                host_wall_time_ns=frame.host_wall_time_ns,
                source_index=frame.source_index,
                device_frame_seq=frame.device_frame_seq,
                device_timestamp_ns=frame.device_timestamp_ns,
                quality_flags=sorted(frame.quality_flags),
            )
            for frame in frames
        ],
        baseline=baseline,
        stage_windows=stage_windows,
    )
    metadata = header.model_dump_json().encode("utf-8")
    if len(metadata) > _MAX_HEADER:
        raise ValueError("pending capture metadata exceeds the segment limit")
    payload = struct.pack(">I", len(metadata)) + metadata + b"".join(
        frame.values.tobytes(order="C") for frame in frames
    )
    return codec.encrypt(payload, context=_context(tenant_id, session_id, index))


def open_capture_segment(
    tenant_id: UUID,
    session_id: UUID,
    index: int,
    envelope: bytes,
    *,
    server_key: TerminalKeyHandle,
) -> OpenedCaptureSegment:
    """Open only the authenticated recipient and tenant/session/index binding."""
    if len(envelope) > _MAX_ENVELOPE:
        raise ValueError("pending capture envelope exceeds the segment limit")
    payload = DualEnvelopeBlobCodec.decrypt_as_server(
        envelope, context=_context(tenant_id, session_id, index), server_key=server_key,
    )
    if len(payload) < 4:
        raise ValueError("pending capture segment header is truncated")
    length = struct.unpack_from(">I", payload)[0]
    if length > _MAX_HEADER or 4 + length > len(payload):
        raise ValueError("invalid pending capture header size")
    header = _CaptureHeader.model_validate_json(payload[4 : 4 + length])
    if (index == 0) != (header.baseline is not None) or (index != 0 and header.stage_windows):
        raise ValueError("invalid placement of pending capture context")
    counts = memoryview(payload)[4 + length :]
    if len(counts) != len(header.frames) * _FRAME_BYTES:
        raise ValueError("pending capture frame count does not match payload")
    frames = []
    for offset, metadata in enumerate(header.frames):
        values = np.frombuffer(
            counts, dtype=np.uint8, count=_FRAME_BYTES, offset=offset * _FRAME_BYTES,
        ).reshape(_SHAPE)
        frames.append(RawFrame(
            values=values,
            host_monotonic_ns=metadata.host_monotonic_ns,
            host_wall_time_ns=metadata.host_wall_time_ns,
            source_index=metadata.source_index,
            device_frame_seq=metadata.device_frame_seq,
            device_timestamp_ns=metadata.device_timestamp_ns,
            quality_flags=frozenset(metadata.quality_flags),
        ))
    return OpenedCaptureSegment(tuple(frames), header.baseline, header.stage_windows)
