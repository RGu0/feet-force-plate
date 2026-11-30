"""Prepare and apply a compare-and-swap cutover of the 7443 Nginx site."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

INTEGRATION_SITE = Path("/etc/nginx/conf.d/feetforceplate-seed.conf")
PRODUCTION_SITE = Path("/etc/nginx/conf.d/feetforceplate-production.conf")
STATE_DIRECTORY = Path("/var/backups/feetforceplate-integration-review")
REVIEW_BACKEND = "http://127.0.0.1:8744"
RECEIVER_PATH = "/v1/pending-review/receiver"
_ACTIVE_PROXY = re.compile(r"(?m)^[ \t]*(proxy_pass[ \t]+)([^;\s]+)([ \t]*;)")
_LEGACY_BACKEND = "http://127.0.0.1:8743"


def integration_proxy_candidate(source: str) -> str:
    """Change all five upstreams of the standalone integration vhost."""
    active = re.sub(r"(?m)[ \t]*#.*$", "", source)
    listens = re.findall(r"\blisten\s+([^;]+);", active)
    if (
        sorted(" ".join(listener.split()) for listener in listens)
        != ["7443 ssl", "[::]:7443 ssl"]
        or len(re.findall(r"\bserver\s*\{", active)) != 1
        or re.search(r"\binclude\s", active)
    ):
        raise ValueError("expected a single standalone IPv4/IPv6 7443 site")
    targets = _ACTIVE_PROXY.findall(active)
    if (
        len(targets) != 5
        or len(re.findall(r"\bproxy_pass\s", active)) != 5
        or any(target != _LEGACY_BACKEND for _, target, _ in targets)
    ):
        raise ValueError("expected the five legacy integration upstreams")
    upstream = re.compile(r"(?m)^([ \t]*proxy_pass[ \t]+)" + re.escape(_LEGACY_BACKEND) + r"(?=[ \t]*;)")
    return upstream.sub(lambda match: match[1] + REVIEW_BACKEND, source)


def _read_regular(path: Path) -> bytes:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"expected regular file: {path}")
    return path.read_bytes()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _replace_config(path: Path, data: bytes) -> None:
    previous = path.stat()
    descriptor, temporary = tempfile.mkstemp(prefix=".ffp-review-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), stat.S_IMODE(previous.st_mode))
            os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def apply_proxy_cutover(
    original: bytes, candidate: bytes, *,
    replace: Callable[[bytes], None], check_config: Callable[[], None],
    reload_proxy: Callable[[], None], verify: Callable[[], None],
) -> None:
    """Restore the original configuration if validation, reload or smoke fails."""
    reload_attempted = False
    replace(candidate)
    try:
        check_config()
        reload_attempted = True
        reload_proxy()
        verify()
    except (Exception, KeyboardInterrupt):
        replace(original)
        if reload_attempted:
            try:
                check_config()
                reload_proxy()
            except (Exception, KeyboardInterrupt) as rollback_error:
                raise RuntimeError("7443 rollback on disk succeeded, Nginx reload failed") from rollback_error
        raise


def _base_url(value: str, port: int) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
        or parsed.password is not None or parsed.query or parsed.fragment
        or parsed.path not in ("", "/") or (parsed.port or 443) != port
    ):
        raise ValueError(f"expected a bare HTTPS origin on port {port}")
    return value.rstrip("/")


def _probe(origin: str, *, ca: Path | None = None, review: bool = False) -> None:
    opener = build_opener(ProxyHandler({}), HTTPSHandler(
        context=ssl.create_default_context(cafile=str(ca) if ca else None),
    ))
    with opener.open(f"{origin}/health/ready", timeout=8) as response:
        result = json.load(response)
        if response.status != 200 or result.get("status") != "ready":
            raise RuntimeError("service is not ready")
    if review:
        try:
            with opener.open(origin + RECEIVER_PATH, timeout=8):
                pass
        except HTTPError as error:
            if error.code in (401, 422):
                return
            raise
        raise RuntimeError("review receiver unexpectedly answered without authentication")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--apply", action="store_true")
    actions.add_argument("--rollback", metavar="ORIGINAL_SHA256")
    parser.add_argument("--expected-sha256")
    parser.add_argument("--integration-origin")
    parser.add_argument("--integration-ca", type=Path)
    parser.add_argument("--production-origin")
    args = parser.parse_args()
    current = _read_regular(INTEGRATION_SITE)
    before = _sha256(current)
    production = _sha256(_read_regular(PRODUCTION_SITE))
    if not args.apply and not args.rollback:
        candidate = integration_proxy_candidate(current.decode()).encode()
        print(json.dumps({
            "integration_current_sha256": before, "integration_candidate_sha256": _sha256(candidate),
            "production_sha256": production, "new_backend": REVIEW_BACKEND,
        }))
        return
    if (
        args.expected_sha256 != before or not args.integration_origin or not args.integration_ca
        or not args.production_origin or not hasattr(os, "geteuid") or os.geteuid() != 0
    ):
        parser.error("apply requires root, the dry-run digest, both origins and the integration CA")
    integration = _base_url(args.integration_origin, 7443)
    production_origin = _base_url(args.production_origin, 443)
    if args.rollback and not re.fullmatch(r"[a-f0-9]{64}", args.rollback):
        parser.error("rollback requires the original SHA-256")

    import fcntl

    STATE_DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    directory = STATE_DIRECTORY.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or directory.st_mode & 0o077:
        raise RuntimeError("cutover backup directory must be private and root-owned")
    with (STATE_DIRECTORY / "cutover.lock").open("ab") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _read_regular(INTEGRATION_SITE) != current:
            raise RuntimeError("integration site changed since preflight")
        backup = STATE_DIRECTORY / f"nginx-before-{args.rollback or before}.conf"
        if args.rollback:
            target = _read_regular(backup)
            if _sha256(target) != args.rollback or integration_proxy_candidate(target.decode()).encode() != current:
                raise RuntimeError("rollback does not match the active integration site")
        else:
            target = integration_proxy_candidate(current.decode()).encode()
            _probe(REVIEW_BACKEND, review=True)
        _probe(production_origin)
        if _sha256(_read_regular(PRODUCTION_SITE)) != production:
            raise RuntimeError("production site changed since preflight")
        if not args.rollback:
            if backup.exists():
                if _read_regular(backup) != current:
                    raise RuntimeError("existing cutover backup does not match")
            else:
                descriptor = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(current)
                    stream.flush()
                    os.fsync(stream.fileno())

        def verify() -> None:
            _probe(integration, ca=args.integration_ca, review=not args.rollback)
            _probe(production_origin)
            if _sha256(_read_regular(PRODUCTION_SITE)) != production:
                raise RuntimeError("production site digest changed during cutover")

        apply_proxy_cutover(
            current, target, replace=lambda data: _replace_config(INTEGRATION_SITE, data),
            check_config=lambda: subprocess.run(["/usr/sbin/nginx", "-t"], check=True),
            reload_proxy=lambda: subprocess.run(["/usr/bin/systemctl", "reload", "nginx"], check=True),
            verify=verify,
        )
    print(json.dumps({
        "backend": _LEGACY_BACKEND if args.rollback else REVIEW_BACKEND,
        "backup": str(backup), "production_sha256": production,
        "integration_sha256": _sha256(target),
    }))


if __name__ == "__main__":
    main()
