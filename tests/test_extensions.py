"""Extension registry: loading add-ons, rollback, and each hook."""

from __future__ import annotations

import sys
import types
from typing import Any, Callable

import pytest
from fastapi import APIRouter, Depends
from starlette.testclient import TestClient

from app import audit, auth, extensions
from app.extensions import Principal, registry
from tests.test_api_token import _patch_token_config


class FakeDist:
    def __init__(self, version: str) -> None:
        self.version = version


class FakeEntryPoint:
    def __init__(self, name: str, register: Callable[..., None], version: str = "1.0.0") -> None:
        self.name = name
        self._register = register
        self.dist = FakeDist(version)

    def load(self) -> Callable[..., None]:
        return self._register


def addon(name: str, body: Callable[[Any, Any], None], api: Any = extensions.EXTENSION_API) -> FakeEntryPoint:
    """An add-on module declaring ``api`` whose register() runs ``body``."""
    module = types.ModuleType(f"fake_addon_{name}")
    if api is not None:
        module.RESTORE_ENGINE_EXTENSION_API = api

    def register(reg: Any, app: Any) -> None:
        body(reg, app)

    register.__module__ = module.__name__
    module.register = register
    sys.modules[module.__name__] = module
    return FakeEntryPoint(name, register)


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(extensions.ENV_SELECT, raising=False)
    registry.reset()
    yield
    registry.reset()


def test_community_defaults() -> None:
    reg = extensions.load_extensions(None, entry_points=[])
    assert reg.edition == "community"
    assert reg.authorizer is auth.role_authorizer
    assert isinstance(reg.auth_backend, auth.SinglePasswordBackend)
    assert reg.loaded == [] and reg.failed == []


def test_addon_hooks_take_effect(tmp_path: Any) -> None:
    def body(reg: Any, app: Any) -> None:
        reg.set_edition("enterprise")
        reg.add_permission("acme.manage", "Manage Acme things")
        reg.set_authorizer(lambda p, perm: p.role == "boss")
        reg.add_nav_item("Acme", "/ext/acme/", permission="acme.manage", order=5)
        reg.add_nav_item("Docs", "/ext/acme/docs")
        (tmp_path / "index.html").write_text("acme page", encoding="utf-8")
        reg.add_static("/ext/acme", str(tmp_path))

    reg = extensions.load_extensions(None, entry_points=[addon("acme", body)])
    assert [e.name for e in reg.loaded] == ["acme"] and reg.loaded[0].version == "1.0.0"
    assert reg.edition == "enterprise"
    boss = Principal(actor="user:b", role="boss", kind="session")
    clerk = Principal(actor="user:c", role="clerk", kind="session")
    assert reg.authorize(boss, "acme.manage") and not reg.authorize(clerk, "acme.manage")
    assert reg.nav_for(boss) == [{"label": "Acme", "url": "/ext/acme/"}, {"label": "Docs", "url": "/ext/acme/docs"}]
    assert reg.nav_for(clerk) == [{"label": "Docs", "url": "/ext/acme/docs"}]
    assert "acme.manage" in auth.granted(boss)


def test_failed_addon_is_rolled_back() -> None:
    def body(reg: Any, app: Any) -> None:
        reg.set_edition("enterprise")
        reg.set_authorizer(lambda p, perm: True)
        reg.add_permission("acme.manage", "Manage")
        raise RuntimeError("licence file missing")

    reg = extensions.load_extensions(None, entry_points=[addon("acme", body)])
    assert reg.loaded == []
    assert reg.failed[0].name == "acme" and "licence file missing" in reg.failed[0].error
    assert reg.edition == "community" and reg.authorizer is auth.role_authorizer
    assert reg.permissions == {}


@pytest.mark.parametrize("api", [None, 99, {98, 99}])
def test_addon_for_another_api_is_refused(api: Any) -> None:
    called: list[bool] = []
    reg = extensions.load_extensions(None, entry_points=[addon("old", lambda r, a: called.append(True), api=api)])
    assert called == [] and reg.loaded == []
    assert "RESTORE_ENGINE_EXTENSION_API" in reg.failed[0].error or "extension API" in reg.failed[0].error


def test_selection_by_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    eps = [addon("one", lambda r, a: None), addon("two", lambda r, a: None)]
    monkeypatch.setenv(extensions.ENV_SELECT, "none")
    assert extensions.load_extensions(None, entry_points=eps).loaded == []
    monkeypatch.setenv(extensions.ENV_SELECT, "two")
    assert [e.name for e in extensions.load_extensions(None, entry_points=eps).loaded] == ["two"]


def test_hook_validation() -> None:
    with pytest.raises(ValueError):
        registry.add_permission("view", "core name")
    with pytest.raises(ValueError):
        registry.add_permission("Bad Name", "x")
    with pytest.raises(ValueError):
        registry.add_nav_item("Acme", "/x", permission="nope.unknown")
    with pytest.raises(ValueError):
        registry.add_nav_item("Off-site", "https://example.invalid/")
    with pytest.raises(ValueError):
        registry.add_static("/api/acme", ".")
    with pytest.raises(ValueError):
        registry.set_edition("platinum")
    with pytest.raises(ValueError):
        registry.set_auth_backend(object())  # type: ignore[arg-type]


def test_authorizer_fails_closed() -> None:
    p = Principal(actor="ui-session", role="admin", kind="session")
    registry.set_authorizer(lambda *_: "yes")  # not True
    assert not registry.authorize(p, auth.VIEW)

    def broken(*_: Any) -> bool:
        raise RuntimeError("directory down")

    registry.set_authorizer(broken)
    assert not registry.authorize(p, auth.VIEW)
    registry.set_authorizer(None)
    assert registry.authorize(p, auth.VIEW)
    assert not registry.authorize(None, auth.VIEW)
    assert not registry.authorize(p, "unknown.permission")


def test_audit_sinks_see_entries_and_cannot_break_them() -> None:
    seen: list[dict[str, Any]] = []
    registry.add_audit_sink(seen.append)
    registry.add_audit_sink(lambda e: (_ for _ in ()).throw(RuntimeError("SIEM down")))
    entry = audit.append_audit({}, action="plan.run", actor="token:ci", detail={"p": 1})
    assert seen == [entry]
    assert [e["action"] for e in audit.list_audit({})] == ["plan.run"]


# --- web: routers, static files, sign-in through an auth backend ---------------------


class DirectoryBackend:
    """An auth backend with usernames, as an SSO/LDAP add-on would provide."""

    name = "directory"
    login_form = {"fields": ["username", "password"], "hint": "Use your directory account.", "sso_url": "/ext/acme/sso"}

    def authenticate(self, cfg: dict, credentials: dict) -> Principal | None:
        if credentials.get("username") == "alice" and credentials.get("password") == "pw":
            return Principal(actor="user:alice", role="viewer", kind="session", claims={"groups": ["dr"]})
        return None

    def token_principal(self, cfg: dict, token: str) -> Principal | None:
        return Principal(actor="token:svc", role="operator", kind="token") if token == "svc-token" else None


def test_auth_backend_router_and_static(main_module: Any, ui_module: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_token_config(ui_module, tmp_path, monkeypatch, [])
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("acme page", encoding="utf-8")

    def body(reg: Any, app: Any) -> None:
        reg.add_permission("acme.read", "Read Acme")
        router = APIRouter(prefix="/api/ext/acme")

        @router.get("/hello", dependencies=[Depends(auth.requires("acme.read"))])
        def hello() -> dict[str, str]:
            return {"hello": "acme"}

        reg.add_router(router)
        reg.add_static("/ext/acme-test", str(static))
        reg.set_auth_backend(DirectoryBackend())
        reg.set_authorizer(lambda p, perm: perm in {"acme.read", auth.VIEW} and p.claims.get("groups") == ["dr"])
        reg.add_nav_item("Acme", "/ext/acme-test/", permission="acme.read")

    app = main_module.app
    saved_routes = list(app.router.routes)
    try:
        extensions.load_extensions(app, entry_points=[addon("acme", body)])
        _check_web(TestClient(app), main_module)
    finally:
        # Leave the shared app as the other tests expect it.
        app.router.routes[:] = saved_routes
        app.state.extension_web = set()


def _check_web(client: TestClient, main_module: Any) -> None:

    status = client.get("/api/auth/status").json()
    assert status["authenticated"] is False
    assert status["login"]["fields"] == ["username", "password"]
    assert status["login"]["sso_url"] == "/ext/acme/sso"
    assert client.get("/ext/acme-test/index.html").text == "acme page"
    assert client.get("/api/ext/acme/hello").status_code == 401

    assert client.post("/api/auth/login", json={"username": "alice", "password": "nope"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "alice", "password": "pw"}).status_code == 200
    status = client.get("/api/auth/status").json()
    assert status["actor"] == "user:alice"
    assert status["permissions"] == ["acme.read", "view"]
    assert status["nav"] == [{"label": "Acme", "url": "/ext/acme-test/"}]
    assert client.get("/api/ext/acme/hello").json() == {"hello": "acme"}
    assert client.get("/api/audit").status_code == 403

    # API tokens also come from the backend; this one lacks the groups claim.
    other = TestClient(main_module.app)
    assert other.get("/api/ext/acme/hello", headers={"Authorization": "Bearer svc-token"}).status_code == 403
    assert other.get("/api/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401

    assert main_module.version()["edition"] == "community"


def test_session_from_before_principals_is_the_ui_admin() -> None:
    request = types.SimpleNamespace(session={"ui_authenticated": True})
    assert auth.session_principal(request) == auth.UI_SESSION  # type: ignore[arg-type]
    request = types.SimpleNamespace(session={})
    assert auth.session_principal(request) is None  # type: ignore[arg-type]
