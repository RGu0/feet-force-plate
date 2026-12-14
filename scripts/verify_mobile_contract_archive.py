"""Prepare the mobile contract upload files without masking content drift."""

import hashlib
import subprocess
import sys
from pathlib import Path

CONTRACT_DIR = Path("cloud/contracts/mobile")
CONTRACT_NAMES = ("openapi.json", "vectors.json")


def git_output(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=root)


def verify_archive_bytes(root: Path) -> None:
    commit = git_output(root, "rev-parse", "HEAD").decode("ascii").strip()
    verified = []
    for name in CONTRACT_NAMES:
        relative = CONTRACT_DIR / name
        path = root / relative
        expected = git_output(root, "cat-file", "blob", f"{commit}:{relative.as_posix()}")
        actual = path.read_bytes()
        if actual != expected and actual.replace(b"\r\n", b"\n") != expected:
            raise ValueError(f"{relative.as_posix()} differs from {commit} beyond CRLF line endings")
        verified.append((path, expected, actual != expected))

    # Validate both files before rewriting either one.
    for path, expected, needs_normalization in verified:
        if needs_normalization:
            path.write_bytes(expected)
        print(f"{commit} {path.relative_to(root).as_posix()} SHA-256 {hashlib.sha256(expected).hexdigest()}")


def main() -> int:
    try:
        verify_archive_bytes(Path(__file__).resolve().parents[1])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Mobile contract archive verification failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
