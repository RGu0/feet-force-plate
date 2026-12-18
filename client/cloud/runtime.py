"""Desktop institution access orchestration and environment configuration."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import base64
import binascii
import os
from pathlib import Path
import time
import threading
from typing import Callable, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4

from platformdirs import user_data_path

from techflex_cloud_foundation.contracts.access_control import (
    AccessSession,
    ActivateAccountRequest,
    HardwareLeaseRequest,
    HardwareLeaseResponse,
    InventoryActivationRequest,
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
)

from .access_client import AccessAuthenticationFailed, CloudAccessClient
from .access_store import ClientAccessStore, CredentialVaultStore
from .hardware_identity import (
    ActivationHardwareIdentityProvider,
    ActivationHardwareStatus,
)
from .packaged_defaults import load_packaged_cloud_defaults
from .policy import AccountHardwareLicenseVerifier
from client.support import (
    SafeClientCounters,
    SafeClientEventName,
    SafeClientEventOutcome,
)
from techflex_cloud_foundation.contracts.validation_telemetry import ErrorCode


class AccessClientPort(Protocol):
    last_server_time: datetime | None

    def activate(self, request: ActivateAccountRequest): ...

    def activate_inventory(self, request: InventoryActivationRequest): ...

    def login(self, request: LoginRequest): ...

    def refresh(self, request: RefreshRequest): ...

    def logout(self, request: LogoutRequest) -> None: ...

    def issue_capture_grants(self, access_token: str, count: int): ...

    def acquire_hardware_lease(
        self, access_token: str, request: HardwareLeaseRequest
    ) -> HardwareLeaseResponse: ...

    def renew_hardware_lease(
        self, access_token: str, lease_id: UUID
    ) -> HardwareLeaseResponse: ...

    def release_hardware_lease(self, access_token: str, lease_id: UUID) -> None: ...


class HardwareIdentityPort(Protocol):
    def discover(self): ...


class SafeClientEventRecorderPort(Protocol):
    def record(
        self,
        name: SafeClientEventName,
        outcome: SafeClientEventOutcome,
        *,
        error_code: ErrorCode | None = None,
        counters: SafeClientCounters | None = None,
    ) -> bool: ...


class ClientAccessRuntimeError(RuntimeError):
    pass


class StableHardwareRequired(ClientAccessRuntimeError):
    pass


class LicenseHardwareMismatch(ClientAccessRuntimeError):
    pass


class StoredCredentialUnavailable(ClientAccessRuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class AuthenticatedInstitutionSession:
    tenant_id: str
    account_id: str
    license_id: str
    hardware_asset_id: str
    hardware_id: str
    client_installation_id: str
    access_token: str
    signed_license: str


@dataclass(frozen=True, slots=True)
class AccessRuntimeSettings:
    base_url: str
    verify: bool | str
    integration_mode: bool
    license_key_id: str
    license_public_key_file: Path

    @property
    def environment_label(self) -> str | None:
        return "联调环境" if self.integration_mode else None

    @classmethod
    def from_environment(
        cls,
        environment: dict[str, str] | None = None,
        *,
        packaged_resource_root: Path | None = None,
    ):
        env = os.environ if environment is None else environment
        raw_url = env.get("FEETFORCEPLATE_API_BASE_URL", "").strip()
        if not raw_url:
            resources = packaged_resource_root or (
                Path(__file__).resolve().parents[1] / "app" / "resources"
            )
            defaults = load_packaged_cloud_defaults(resources)
            if defaults is None:
                return None
            return cls._from_values(
                raw_url=defaults.base_url,
                integration_mode=defaults.integration_mode,
                ca_bundle=str(defaults.ca_bundle),
                license_key_id=defaults.license_key_id,
                public_key_file=defaults.license_public_key,
            )
        return cls._from_values(
            raw_url=raw_url,
            integration_mode=env.get("FEETFORCEPLATE_INTEGRATION_MODE", "") == "1",
            ca_bundle=env.get("FEETFORCEPLATE_CA_BUNDLE", "").strip(),
            license_key_id=env.get(
                "FEETFORCEPLATE_LICENSE_KEY_ID", "license/1"
            ).strip(),
            public_key_file=Path(
                env.get("FEETFORCEPLATE_LICENSE_PUBLIC_KEY_FILE", "").strip()
            ),
        )

    @classmethod
    def _from_values(
        cls,
        *,
        raw_url: str,
        integration_mode: bool,
        ca_bundle: str,
        license_key_id: str,
        public_key_file: Path,
    ):
        parsed = urlparse(raw_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc:
            raise ValueError("FEETFORCEPLATE_API_BASE_URL must use HTTPS")
        if parsed.port == 7443 and not integration_mode:
            raise ValueError("port 7443 requires explicit integration mode")
        verify: bool | str = ca_bundle or True
        if integration_mode and parsed.port == 7443 and not ca_bundle:
            raise ValueError("integration endpoint requires an explicit CA bundle")
        if ca_bundle and not Path(ca_bundle).is_file():
            raise ValueError("configured CA bundle does not exist")
        if not license_key_id or not public_key_file.is_file():
            raise ValueError("a pinned License public key file is required")
        return cls(
            raw_url.rstrip("/"),
            verify,
            integration_mode,
            license_key_id,
            public_key_file,
        )


class ClientAccessRuntime:
    """Coordinates cloud access, local metadata, keyring, and hardware identity."""

    _REFRESH_EARLY = timedelta(minutes=1)

    def __init__(
        self,
        client: AccessClientPort,
        store: ClientAccessStore,
        hardware: HardwareIdentityPort,
        *,
        license_verifier: AccountHardwareLicenseVerifier,
        client_installation_id: UUID | None = None,
        now=None,
        monotonic_ns=None,
        events: SafeClientEventRecorderPort | None = None,
    ) -> None:
        self._client = client
        self._store = store
        self._hardware = hardware
        self._license_verifier = license_verifier
        stored = store.load()
        self.client_installation_id = (
            client_installation_id
            or (stored.client_installation_id if stored is not None else uuid4())
        )
        self._now = now or (lambda: datetime.now(UTC))
        self._monotonic_ns = monotonic_ns or time.monotonic_ns
        self._events = events
        self._session: AuthenticatedInstitutionSession | None = None
        self._access_expires_at: datetime | None = None
        self._account_name: str | None = None
        self._token_lock = threading.RLock()
        self._hardware_lease = None
        self._closed = False

    def hardware_connection_ready(self) -> bool:
        """A physical board must be present, but it is not its License identity."""

        return self._hardware.discover().status is ActivationHardwareStatus.READY

    def activate(
        self,
        account_name: str,
        activation_code: str,
        password: str,
        password_confirmation: str,
        hardware_id: str,
    ) -> AuthenticatedInstitutionSession:
        try:
            self._require_hardware_connection()
            response = self._client.activate(
                ActivateAccountRequest(
                    account_name=account_name,
                    activation_code=activation_code,
                    password=password,
                    password_confirmation=password_confirmation,
                    hardware_id=hardware_id,
                    client_installation_id=self.client_installation_id,
                )
            )
            session = self._accept_session(response, expected_hardware_id=hardware_id)
        except (AccessAuthenticationFailed, ClientAccessRuntimeError):
            self._record_event(
                SafeClientEventName.AUTH_ACTIVATION_REJECTED,
                SafeClientEventOutcome.REJECTED,
                error_code="E-AUT-001",
            )
            raise
        self._account_name = account_name
        self._record_event(
            SafeClientEventName.AUTH_ACTIVATION_ACCEPTED,
            SafeClientEventOutcome.OK,
        )
        return session

    def activate_inventory(
        self,
        tenant_name: str,
        account_name: str,
        asset_serial: str,
        activation_code: str,
        password: str,
        password_confirmation: str,
    ) -> AuthenticatedInstitutionSession:
        try:
            self._require_hardware_connection()
            response = self._client.activate_inventory(
                InventoryActivationRequest(
                    tenant_name=tenant_name,
                    account_name=account_name,
                    asset_serial=asset_serial,
                    activation_code=activation_code,
                    password=password,
                    password_confirmation=password_confirmation,
                    client_installation_id=self.client_installation_id,
                )
            )
            session = self._accept_session(
                response, expected_hardware_id=asset_serial
            )
        except (AccessAuthenticationFailed, ClientAccessRuntimeError):
            self._record_event(
                SafeClientEventName.AUTH_ACTIVATION_REJECTED,
                SafeClientEventOutcome.REJECTED,
                error_code="E-AUT-001",
            )
            raise
        self._account_name = account_name
        self._record_event(
            SafeClientEventName.AUTH_ACTIVATION_ACCEPTED,
            SafeClientEventOutcome.OK,
        )
        return session

    def login(
        self,
        account_name: str,
        password: str,
    ) -> AuthenticatedInstitutionSession:
        try:
            self._require_hardware_connection()
            response = self._client.login(
                LoginRequest(
                    account_name=account_name,
                    password=password,
                    client_installation_id=self.client_installation_id,
                )
            )
            session = self._accept_session(response)
        except (AccessAuthenticationFailed, ClientAccessRuntimeError):
            self._record_event(
                SafeClientEventName.AUTH_LOGIN_REJECTED,
                SafeClientEventOutcome.REJECTED,
                error_code="E-AUT-001",
            )
            raise
        self._account_name = account_name
        self._record_event(
            SafeClientEventName.AUTH_LOGIN_ACCEPTED,
            SafeClientEventOutcome.OK,
        )
        return session

    def verify_password(self, password: str) -> bool:
        if self._account_name is None:
            return False
        try:
            self.login(self._account_name, password)
        except Exception:
            return False
        return True

    def lock_timeout_minutes(self) -> int | None:
        state = self._store.load()
        return 30 if state is None else state.lock_timeout_minutes

    def peek_upload_session(self) -> AuthenticatedInstitutionSession | None:
        """Read the current principal without refreshing, logging in or writing."""
        with self._token_lock:
            if (self._closed or self._access_expires_at is None
                    or self._access_expires_at <= self._now() + self._REFRESH_EARLY):
                return None
            return self._session

    def current_access_token(self) -> str:
        with self._token_lock:
            if self._session is None or self._access_expires_at is None:
                raise StoredCredentialUnavailable("当前没有已登录机构会话")
            if self._access_expires_at <= self._now() + self._REFRESH_EARLY:
                self.refresh()
            assert self._session is not None
            return self._session.access_token

    def hardware_lease_lifecycle(
        self, session: AuthenticatedInstitutionSession
    ):
        """Build the client-owned lease boundary for this authenticated binding."""

        from .lease_runtime import HardwareLeaseLifecycle

        self._release_hardware_lease()
        baseline = self._store.load()
        if (baseline is None or baseline.last_trusted_server_utc is None
                or baseline.trusted_monotonic_ns is None):
            raise ClientAccessRuntimeError("设备使用授权需要可信服务端时间")
        server_utc = baseline.last_trusted_server_utc
        monotonic_ns = baseline.trusted_monotonic_ns

        def lease_now() -> datetime:
            elapsed = self._monotonic_ns() - monotonic_ns
            if elapsed < 0:
                raise ClientAccessRuntimeError("设备使用授权时间基准已失效")
            return server_utc + timedelta(microseconds=elapsed // 1000)

        self._hardware_lease = HardwareLeaseLifecycle(
            self._client,
            session,
            self.current_access_token,
            now=lease_now,
        )
        return self._hardware_lease

    def _release_hardware_lease(self) -> None:
        if self._hardware_lease is not None:
            self._hardware_lease.release("AUTHENTICATED_RUNTIME_CLOSED")
            self._hardware_lease = None

    def replenish_capture_grants(self, institution, session: AuthenticatedInstitutionSession) -> None:
        """New-test-only best effort; server verifies current License before issuance."""
        count = 50 - institution.available_capture_grants(
            session.tenant_id, session.client_installation_id
        )
        if count <= 0:
            return
        from .access_client import CloudAccessError

        try:
            with self._token_lock:
                token = self.current_access_token()
                current = self._session
                if current is None or (
                    current.tenant_id, current.account_id, current.client_installation_id
                ) != (session.tenant_id, session.account_id, session.client_installation_id):
                    raise ValueError("capture grant session binding changed")
                response = self._client.issue_capture_grants(token, count)
        except (CloudAccessError, ClientAccessRuntimeError):
            # Offline/denied replenishment must not invalidate previously issued grants.
            return
        institution.add_capture_grants(
            session.tenant_id, session.client_installation_id, response.grants
        )

    def refresh(self) -> AuthenticatedInstitutionSession:
        with self._token_lock:
            try:
                refresh_token = self._store.refresh_token()
                if refresh_token is None:
                    raise StoredCredentialUnavailable("登录凭据已失效，请重新登录")
                response = self._client.refresh(
                    RefreshRequest(
                        refresh_token=refresh_token,
                        client_installation_id=self.client_installation_id,
                    )
                )
                session = self._accept_session(response)
            except AccessAuthenticationFailed:
                self._store.clear_credentials()
                self._session = None
                self._access_expires_at = None
                self._record_event(
                    SafeClientEventName.AUTH_REFRESH_REJECTED,
                    SafeClientEventOutcome.REJECTED,
                    error_code="E-AUT-001",
                )
                raise
            except ClientAccessRuntimeError:
                self._record_event(
                    SafeClientEventName.AUTH_REFRESH_REJECTED,
                    SafeClientEventOutcome.REJECTED,
                    error_code="E-AUT-001",
                )
                raise
            self._record_event(
                SafeClientEventName.AUTH_REFRESH_ACCEPTED,
                SafeClientEventOutcome.OK,
            )
            return session

    def logout(self) -> None:
        self._release_hardware_lease()
        refresh_token = self._store.refresh_token()
        if refresh_token is not None:
            try:
                self._client.logout(LogoutRequest(refresh_token=refresh_token))
            finally:
                self._store.clear_credentials()
        self._session = None
        self._access_expires_at = None
        self._account_name = None

    def close(self) -> None:
        """Release the packaged access database owned by this runtime."""
        # A heartbeat may need the token lock to finish its last request.
        self._release_hardware_lease()
        with self._token_lock:
            if self._closed:
                return
            self._closed = True
            close = getattr(self._client, "close", None)
            try:
                if close is not None:
                    close()
            finally:
                self._store.close()

    def _require_hardware_connection(self) -> None:
        result = self._hardware.discover()
        if result.status is not ActivationHardwareStatus.READY:
            raise StableHardwareRequired("未发现可用的压力设备")

    def _record_event(
        self,
        name: SafeClientEventName,
        outcome: SafeClientEventOutcome,
        *,
        error_code: ErrorCode | None = None,
    ) -> None:
        if self._events is None:
            return
        try:
            self._events.record(
                name,
                outcome,
                error_code=error_code,
                counters=SafeClientCounters(attempt_count=1),
            )
        except Exception:
            pass

    def _accept_session(
        self,
        response: AccessSession,
        *,
        expected_hardware_id: str | None = None,
    ) -> AuthenticatedInstitutionSession:
        if (
            expected_hardware_id is not None
            and response.hardware_id != expected_hardware_id
        ):
            raise LicenseHardwareMismatch("当前硬件与机构 License 不匹配")
        stored = self._store.load()
        minimum_version = (
            stored.license_version
            if stored is not None and stored.license_id == response.license_id
            else 0
        )
        self._license_verifier.verify(
            response.signed_license,
            expected_tenant_id=response.tenant_id,
            expected_account_id=response.account_id,
            expected_license_id=response.license_id,
            expected_hardware_id=response.hardware_id,
            minimum_version=minimum_version,
        )
        server_time = self._client.last_server_time
        if server_time is None:
            raise ClientAccessRuntimeError("机构服务未返回可信时间")
        wall = self._now()
        self._store.save_session(
            response,
            trusted_server_utc=server_time,
            observed_wall_utc=wall,
            observed_monotonic_ns=self._monotonic_ns(),
        )
        session = AuthenticatedInstitutionSession(
            tenant_id=str(response.tenant_id),
            account_id=str(response.account_id),
            license_id=str(response.license_id),
            hardware_asset_id=str(response.hardware_asset_id),
            hardware_id=response.hardware_id,
            client_installation_id=str(response.client_installation_id),
            access_token=response.access_token,
            signed_license=response.signed_license.model_dump_json(),
        )
        self._session = session
        self._access_expires_at = response.access_token_expires_at
        return session


def build_client_access_runtime(
    settings: AccessRuntimeSettings,
    *,
    data_root: Path | None = None,
    event_recorder_factory: Callable[[UUID], SafeClientEventRecorderPort] | None = None,
) -> ClientAccessRuntime:
    root = data_root or Path(
        user_data_path("FeetForcePlate", "TechFlex", ensure_exists=True)
    )
    store = ClientAccessStore(
        root / "database" / "access.sqlite3",
        CredentialVaultStore(),
    )
    client = CloudAccessClient(settings.base_url, verify=settings.verify)
    raw_public_key = settings.license_public_key_file.read_bytes().strip()
    if len(raw_public_key) != 32:
        try:
            raw_public_key = base64.b64decode(raw_public_key, validate=True)
        except binascii.Error as exc:
            raise ValueError("License public key file is invalid") from exc
    if len(raw_public_key) != 32:
        raise ValueError("License public key must contain 32 raw bytes")
    stored = store.load()
    client_installation_id = (
        stored.client_installation_id if stored is not None else uuid4()
    )
    events = (
        None
        if event_recorder_factory is None
        else event_recorder_factory(client_installation_id)
    )
    return ClientAccessRuntime(
        client,
        store,
        ActivationHardwareIdentityProvider(),
        license_verifier=AccountHardwareLicenseVerifier(
            {settings.license_key_id: raw_public_key}
        ),
        client_installation_id=client_installation_id,
        events=events,
    )


__all__ = [
    "AccessRuntimeSettings",
    "AuthenticatedInstitutionSession",
    "ClientAccessRuntime",
    "ClientAccessRuntimeError",
    "LicenseHardwareMismatch",
    "StableHardwareRequired",
    "StoredCredentialUnavailable",
    "build_client_access_runtime",
]
