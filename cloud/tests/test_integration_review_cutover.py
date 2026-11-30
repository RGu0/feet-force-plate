from __future__ import annotations

import pytest


_SEED_SITE = """server {
    listen 7443 ssl;
    listen [::]:7443 ssl;
    location = /v1/access/login {
        proxy_pass http://127.0.0.1:8743;
    }
    location = /v1/access/activate {
        proxy_pass http://127.0.0.1:8743;
    }
    location = /v1/access/terminal-activate {
        proxy_pass http://127.0.0.1:8743;
    }
    location = /v1/platform/login {
        proxy_pass http://127.0.0.1:8743;
    }
    location / {
        proxy_pass http://127.0.0.1:8743;
    }
}
"""


def test_cutover_changes_only_five_loopback_targets() -> None:
    from cloud.api.integration_review_cutover import integration_proxy_candidate

    candidate = integration_proxy_candidate(_SEED_SITE)
    assert candidate.count("proxy_pass http://127.0.0.1:8744;") == 5
    assert candidate.replace(":8744;", ":8743;") == _SEED_SITE


@pytest.mark.parametrize("site", [
    _SEED_SITE.replace("listen 7443", "listen 443"),
    _SEED_SITE + "server { listen 443 ssl; }",
    _SEED_SITE.replace("127.0.0.1:8743", "127.0.0.1:8744", 1),
    _SEED_SITE.replace("proxy_pass http://127.0.0.1:8743;", "proxy_pass http://other;", 1),
    _SEED_SITE.replace("listen [::]:7443 ssl;", ""),
])
def test_cutover_rejects_mixed_or_unrecognized_configs(site: str) -> None:
    from cloud.api.integration_review_cutover import integration_proxy_candidate

    with pytest.raises(ValueError):
        integration_proxy_candidate(site)


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (None, [b"new", "check", "reload", "probe"]),
        ("check", [b"new", "check", b"original"]),
        ("probe", [b"new", "check", "reload", "probe", b"original", "check", "reload"]),
    ],
)
def test_cutover_restores_only_the_original_7443_configuration(failure, expected) -> None:
    from cloud.api.integration_review_cutover import apply_proxy_cutover

    effects = []

    def step(name):
        effects.append(name)
        if name == failure:
            raise RuntimeError(name)

    def run():
        apply_proxy_cutover(
            b"original", b"new", replace=effects.append, check_config=lambda: step("check"),
            reload_proxy=lambda: step("reload"), verify=lambda: step("probe"),
        )

    if failure is None:
        run()
    else:
        with pytest.raises(RuntimeError, match=failure):
            run()
    assert effects == expected
