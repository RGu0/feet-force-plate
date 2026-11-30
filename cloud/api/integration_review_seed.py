"""Persistent integration entrypoint, with an operator-provisioned unwrap handle."""

from __future__ import annotations

import asyncio
import os
from importlib import import_module
from uuid import UUID

from cloud.analysis.pending_capture_review import IntegrationReviewProcessor


def main() -> None:
    from techflex_cloud_foundation.server.pending_force_plate_review import PendingReviewConfiguration
    from techflex_cloud_foundation.server.seed import serve_seed

    if os.environ.get("FFP_PENDING_REVIEW_ENVIRONMENT") != "integration":
        raise RuntimeError("pending review bootstrap is restricted to integration")
    provider, separator, factory = os.environ["FFP_PENDING_REVIEW_KEY_PROVIDER"].partition(":")
    if not separator or not provider or not factory.isidentifier():
        raise RuntimeError("expected a provisioned integration key-provider factory")
    server_key = getattr(import_module(provider), factory)()
    tenants = frozenset(
        UUID(value.strip()) for value in os.environ["FFP_PENDING_REVIEW_TENANTS"].split(",")
    )
    configured = PendingReviewConfiguration(
        tenants, IntegrationReviewProcessor(server_key),
        key_id=server_key.key_id, key_public_pem=server_key.public_key_pem.decode("ascii"),
    )
    asyncio.run(serve_seed(pending_review=configured))


if __name__ == "__main__":
    main()
