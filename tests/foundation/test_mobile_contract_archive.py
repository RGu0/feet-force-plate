"""The archive gate only accepts checkout line-ending differences from HEAD."""

import hashlib
import subprocess
from pathlib import Path

import pytest

from scripts.verify_mobile_contract_archive import verify_archive_bytes

CONTRACT_DIR = Path("cloud/contracts/mobile")
OPENAPI = '{\n  "title": "契约"\n}\n'.encode("utf-8")
VECTORS = b'{\n  "vectors": []\n}\n'


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "config", "core.autocrlf", "false")
    contracts = tmp_path / CONTRACT_DIR
    contracts.mkdir(parents=True)
    (contracts / "openapi.json").write_bytes(OPENAPI)
    (contracts / "vectors.json").write_bytes(VECTORS)
    git(tmp_path, "add", "--", CONTRACT_DIR.as_posix())
    git(
        tmp_path,
        "-c", "user.name=Archive Test",
        "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "--quiet", "-m", "Store contract blobs",
    )
    return tmp_path


@pytest.mark.parametrize("convert_to_crlf", [False, True])
def test_archive_preparation_matches_blob_bytes_and_hashes(repo, capsys, convert_to_crlf):
    names = ("openapi.json", "vectors.json")
    if convert_to_crlf:
        git(repo, "config", "core.autocrlf", "true")
        for name, content in zip(names, (OPENAPI, VECTORS), strict=True):
            (repo / CONTRACT_DIR / name).write_bytes(content.replace(b"\n", b"\r\n"))

    verify_archive_bytes(repo)

    commit = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
    log = capsys.readouterr().out.splitlines()
    for name in names:
        relative = CONTRACT_DIR / name
        blob = git(repo, "cat-file", "blob", f"{commit}:{relative.as_posix()}")
        assert (repo / relative).read_bytes() == blob
        assert f"{commit} {relative.as_posix()} SHA-256 {hashlib.sha256(blob).hexdigest()}" in log


@pytest.mark.parametrize(
    "drift",
    [b'{\r\n  "vectors": [1]\r\n}\r\n', VECTORS[:-1], VECTORS.replace(b"\n", b"\r"), b"\xef\xbb\xbf" + VECTORS],
    ids=["changed-json", "missing-final-lf", "bare-cr", "utf8-bom"],
)
def test_archive_preparation_rejects_drift_without_rewriting_either_file(repo, drift):
    openapi = repo / CONTRACT_DIR / "openapi.json"
    vectors = repo / CONTRACT_DIR / "vectors.json"
    crlf = OPENAPI.replace(b"\n", b"\r\n")
    openapi.write_bytes(crlf)
    vectors.write_bytes(drift)
    # A matching index entry is not sufficient: the upload is named for the commit.
    git(repo, "add", "--", (CONTRACT_DIR / "vectors.json").as_posix())

    with pytest.raises(ValueError, match=r"cloud/contracts/mobile/vectors\.json differs"):
        verify_archive_bytes(repo)

    assert openapi.read_bytes() == crlf
    assert vectors.read_bytes() == drift


def test_archive_preparation_rejects_missing_file(repo):
    (repo / CONTRACT_DIR / "openapi.json").unlink()

    with pytest.raises(FileNotFoundError, match=r"openapi\.json"):
        verify_archive_bytes(repo)
