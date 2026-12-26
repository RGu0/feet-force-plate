"""Encrypted temporary storage for one discardable operator-started stage."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import uuid

from client.device.protocol import RawFrame

from techflex_cloud_foundation.durability import atomic_write, fsync_directory

from .segments import ImmutableSegmentWriter, SealedSegment, read_segment
from .state_store import KeyProvider, SensitiveBlobCodec


INTERRUPTED_ATTEMPT_RECORD = "interrupted.json"


def interrupted_attempt_archive(root: str | Path) -> Path:
    """Local-only home for frames of stage attempts that had to be redone."""

    spool = Path(root)
    return spool.with_name(f"{spool.name}-interrupted")


def park_interrupted_directory(
    root: str | Path,
    directory: Path,
    *,
    record: dict[str, object],
    key_provider: KeyProvider,
) -> Path:
    """Record why captured frames were set aside, then move them out of the spool.

    An existing record is kept: it was written closer to the failure.  If the
    record cannot be written the directory stays where it is.
    """

    if not (directory / INTERRUPTED_ATTEMPT_RECORD).is_file():
        atomic_write(
            directory / INTERRUPTED_ATTEMPT_RECORD,
            SensitiveBlobCodec(key_provider).encrypt(
                json.dumps(record).encode("utf-8"),
                context=f"interrupted-attempt:{directory.name}",
            ),
        )
    archive = interrupted_attempt_archive(root)
    archive.mkdir(exist_ok=True)
    target = archive / directory.name
    os.rename(directory, target)
    fsync_directory(directory.parent)
    fsync_directory(archive)
    fsync_directory(archive.parent)
    return target


_SEALED_ATTEMPT_PROVENANCE = object()
_SEALED_ATTEMPT_FACTORY_CAPABILITY = object()


@dataclass(frozen=True, slots=True, init=False)
class SealedStageAttempt:
    """Authenticated frames whose provenance is bound to one stage attempt."""

    session_id: str
    stage_id: str
    attempt_id: str
    frames: tuple[RawFrame, ...]
    segment_ids: tuple[str, ...]
    ciphertext_sha256: tuple[str, ...]
    _provenance: object = field(repr=False, compare=False)

    def __init__(
        self,
        *,
        session_id: str,
        stage_id: str,
        attempt_id: str,
        frames: tuple[RawFrame, ...],
    ) -> None:
        _ = session_id, stage_id, attempt_id, frames
        raise TypeError("SealedStageAttempt instances are created only StageAttemptSpool.seal")

    @classmethod
    def _from_verified_attempt(
        cls,
        *,
        session_id: str,
        stage_id: str,
        attempt_id: str,
        frames: tuple[RawFrame, ...],
        sealed_segments: tuple[SealedSegment, ...],
        _factory_capability: object,
    ) -> SealedStageAttempt:
        if _factory_capability is not _SEALED_ATTEMPT_FACTORY_CAPABILITY:
            raise TypeError("sealed stage attempts require StageAttemptSpool.seal")
        instance = object.__new__(cls)
        object.__setattr__(instance, "session_id", session_id)
        object.__setattr__(instance, "stage_id", stage_id)
        object.__setattr__(instance, "attempt_id", attempt_id)
        object.__setattr__(instance, "frames", frames)
        object.__setattr__(
            instance,
            "segment_ids",
            tuple(segment.segment_id for segment in sealed_segments),
        )
        object.__setattr__(
            instance,
            "ciphertext_sha256",
            tuple(segment.ciphertext_sha256 for segment in sealed_segments),
        )
        object.__setattr__(instance, "_provenance", _SEALED_ATTEMPT_PROVENANCE)
        return instance

    def _has_verified_provenance(self) -> bool:
        return self._provenance is _SEALED_ATTEMPT_PROVENANCE


class StageAttemptSpool:
    """Keep one stage attempt independently discardable until it is merged."""

    def __init__(
        self,
        root: str | Path,
        *,
        session_id: str,
        stage_id: str,
        key_provider: KeyProvider,
        versions: dict[str, str],
        segment_duration_seconds: float = 5.0,
    ) -> None:
        if not session_id or not stage_id or not versions:
            raise ValueError("stage-attempt identity and versions are required")
        if not 5.0 <= segment_duration_seconds <= 10.0:
            raise ValueError("segment duration must be between 5 and 10 seconds")
        self._session_id = session_id
        self._stage_id = stage_id
        self._key_provider = key_provider
        self._root = Path(root)
        # Stage spools are disposable, globally unique by their random attempt
        # identifier, and must remain below the Windows legacy path limit even
        # when the installation directory is deeply nested.  Keep no session or
        # stage identity in this private filesystem path; both remain bound in
        # the sealed segment and attempt metadata.
        self._attempt_id, self._staging_directory = self._reserve_staging_directory(
            Path(root) / ".sa"
        )
        self._writer = ImmutableSegmentWriter(
            self._staging_directory.parent,
            session_id=session_id,
            key_provider=key_provider,
            versions=versions,
            segment_duration_seconds=segment_duration_seconds,
            storage_directory_name=self._staging_directory.name,
        )
        self._sealed_segments: list[SealedSegment] = []
        self._has_open_frames = False
        self._sealed_attempt: SealedStageAttempt | None = None
        self._discarded = False

    @staticmethod
    def _reserve_staging_directory(root: Path) -> tuple[str, Path]:
        root.mkdir(parents=True, exist_ok=True)
        for _ in range(16):
            attempt_id = uuid.uuid4().hex
            directory = root / attempt_id[:16]
            try:
                directory.mkdir()
            except FileExistsError:
                continue
            return attempt_id, directory
        raise RuntimeError("could not reserve a unique stage attempt directory")

    @property
    def staging_directory(self) -> Path:
        return self._staging_directory

    def append(self, frame: RawFrame) -> None:
        if self._discarded:
            raise RuntimeError("stage attempt has been discarded")
        if self._sealed_attempt is not None:
            raise RuntimeError("stage attempt has already been sealed")
        sealed = self._writer.append(frame)
        self._has_open_frames = sealed is None
        if sealed is not None:
            self._sealed_segments.append(sealed)

    @property
    def has_frames(self) -> bool:
        return self._has_open_frames or bool(self._sealed_segments)

    def seal(self) -> SealedStageAttempt:
        """Close and return the authenticated provenance-bound stage result."""

        if self._discarded:
            raise RuntimeError("stage attempt has been discarded")
        if self._sealed_attempt is not None:
            return self._sealed_attempt
        if self._has_open_frames:
            self._sealed_segments.append(self._writer.close())
            self._has_open_frames = False
        if not self._sealed_segments:
            raise ValueError("cannot seal a stage attempt without frames")
        frames: list[RawFrame] = []
        for sealed in sorted(self._sealed_segments, key=lambda item: item.segment_index):
            restored = read_segment(sealed.path, self._key_provider)
            if restored.session_id != self._session_id:
                raise ValueError("stage attempt segment session identity mismatch")
            frames.extend(restored.frames)
        self._sealed_attempt = SealedStageAttempt._from_verified_attempt(
            session_id=self._session_id,
            stage_id=self._stage_id,
            attempt_id=self._attempt_id,
            frames=tuple(frames),
            sealed_segments=tuple(self._sealed_segments),
            _factory_capability=_SEALED_ATTEMPT_FACTORY_CAPABILITY,
        )
        return self._sealed_attempt

    def discard(self, *, reason: str) -> None:
        if self._discarded:
            raise RuntimeError("stage attempt has been discarded")
        if not reason:
            raise ValueError("discard reason is required")
        self._discarded = True
        if self._staging_directory.exists():
            shutil.rmtree(self._staging_directory)
            fsync_directory(self._staging_directory.parent)

    def retain_interrupted(self, *, reason: str) -> None:
        """Keep the captured frames of an attempt that will not be merged."""

        if self._discarded:
            raise RuntimeError("stage attempt has been discarded")
        if not reason:
            raise ValueError("retention reason is required")
        if not self.has_frames:
            self.discard(reason=reason)
            return
        if self._has_open_frames:
            self._sealed_segments.append(self._writer.close())
            self._has_open_frames = False
        record = {
            "schema_version": "interrupted-attempt/1",
            "session_id": self._session_id,
            "stage_id": self._stage_id,
            "attempt_id": self._attempt_id,
            "reason": reason,
            "segment_names": [segment.path.name for segment in self._sealed_segments],
        }
        self._staging_directory = park_interrupted_directory(
            self._root,
            self._staging_directory,
            record=record,
            key_provider=self._key_provider,
        )
        self._discarded = True
