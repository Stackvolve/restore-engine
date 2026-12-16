"""Per-route permissions: every route declares one, and roles get the right sets."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

from app import auth
from tests.test_api_token import _patch_token_config
from tests.test_plans import FakeRedis

# Routes anyone may call, or that only need a signed-in caller.
PUBLIC = {
    ("GET", "/"),
    ("GET", "/health"),  # detail only for signed-in callers, checked inside
    ("GET", "/version"),
    ("GET", "/api/auth/status"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
}

TOKENS = [
    {"name": "boss", "token": "test-admin-token", "role": "admin"},
    {"name": "ops", "token": "test-operator-token", "role": "operator"},
    {"name": "ro", "token": "test-viewer-token", "role": "viewer"},
]


def _routes(main_module: Any, ui_module: Any) -> list[tuple[str, str, APIRoute]]:
    out = []
    routes = [*main_module.api.routes, *ui_module.router.routes, *main_module.app.routes]
    for route in routes:
        if isinstance(route, APIRoute):
            for method in route.methods:
                out.append((method, route.path, route))
    return out


def test_every_route_declares_a_permission(main_module: Any, ui_module: Any) -> None:
    seen = _routes(main_module, ui_module)
    assert len(seen) > 60
    missing = []
    for method, path, route in seen:
        if (method, path) in PUBLIC:
            continue
        perm = auth.route_permission(route.dependencies)
        if perm not in auth.PERMISSIONS:
            missing.append(f"{method} {path}")
    assert missing == [], f"routes without @requires permission: {missing}"


def test_role_permissions() -> None:
    def can(role: str) -> set[str]:
        principal = auth.Principal(actor="token:x", role=role, kind="token")
        return {p for p in auth.PERMISSIONS if auth.allowed(principal, p)}

    assert can("admin") == set(auth.PERMISSIONS)
    assert can("operator") == set(auth.PERMISSIONS) - {auth.SETTINGS_EDIT}
    assert can("viewer") == {auth.VIEW, auth.AUDIT_VIEW, auth.SETTINGS_VIEW}
    assert can("") == set() and can("veiwer") == set()


def test_unknown_permission_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        auth.requires("plans.delete")


@pytest.fixture
def tokens(main_module: Any, ui_module: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    _patch_token_config(ui_module, tmp_path, monkeypatch, TOKENS)
    monkeypatch.setattr(main_module, "redis_client", lambda: FakeRedis())
    return TestClient(main_module.app)


def _as(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer test-{role}-token"}


def test_viewer_reads_and_previews_but_cannot_act(tokens: TestClient) -> None:
    assert tokens.get("/api/jobs", headers=_as("viewer")).status_code == 200
    assert tokens.get("/api/audit", headers=_as("viewer")).status_code == 200
    # A read-only POST (members preview) needs only view: past the check, the plan is missing.
    assert tokens.post("/api/plans/nope/members", json={}, headers=_as("viewer")).status_code == 404
    for path in ("/api/jobs/restore-selected", "/api/jobs/queue/pause", "/api/cleanup/execute", "/api/jobs/purge"):
        r = tokens.post(path, json={}, headers=_as("viewer"))
        assert r.status_code == 403, path
        assert "needs permission" in r.json()["detail"]


def test_operator_runs_restores_but_cannot_change_settings(tokens: TestClient) -> None:
    assert tokens.post("/api/jobs/queue/pause", headers=_as("operator")).status_code == 200
    assert tokens.patch("/api/ui/worker", json={"max_concurrent_restores": 3}, headers=_as("operator")).status_code == 200
    assert tokens.get("/api/ui/credentials", headers=_as("operator")).status_code == 200
    assert tokens.put("/api/ui/credentials", json={}, headers=_as("operator")).status_code == 403
    assert tokens.post("/api/ui/test/pbs", json={}, headers=_as("operator")).status_code == 403


def test_admin_token_may_change_settings(tokens: TestClient) -> None:
    r = tokens.put("/api/ui/credentials", json={}, headers=_as("admin"))
    assert r.status_code not in (401, 403), r.text


def test_signed_out_callers_get_401_not_403(tokens: TestClient) -> None:
    assert tokens.get("/api/jobs").status_code == 401
    assert tokens.get("/openapi.json").status_code == 401
    assert tokens.put("/api/ui/credentials", json={}).status_code == 401


def test_a_replaced_authorizer_decides_and_fails_closed(tokens: TestClient) -> None:
    calls: list[tuple[str, str]] = []

    def only_jobs(principal: auth.Principal, permission: str) -> bool:
        calls.append((principal.actor, permission))
        return permission == auth.VIEW

    auth.set_authorizer(only_jobs)
    try:
        assert tokens.get("/api/jobs", headers=_as("admin")).status_code == 200
        assert tokens.get("/api/audit", headers=_as("admin")).status_code == 403
        assert ("token:boss", auth.AUDIT_VIEW) in calls

        def broken(_principal: auth.Principal, _permission: str) -> bool:
            raise RuntimeError("directory down")

        auth.set_authorizer(broken)
        assert tokens.get("/api/jobs", headers=_as("admin")).status_code == 403
    finally:
        auth.set_authorizer(None)
    assert auth.get_authorizer() is auth.role_authorizer
