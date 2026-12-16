"""Sign-in and permissions for the API.

Every protected route declares one permission with ``requires``::

    @api.post("/plans", dependencies=[Depends(requires(PLANS_EDIT))])

``requires`` signs the caller in (UI session or API token), then asks the
authorizer whether that caller holds the permission. Both pieces come from
the extension registry (``app.extensions``): Community uses
``SinglePasswordBackend`` (one UI password plus ``ui.api_tokens``) and
``role_authorizer`` (fixed permission sets per role). An add-on can replace
either without touching the routes. Checks fail closed.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any, Callable, Optional

from fastapi import HTTPException, Request

from app.extensions import Authorizer, Principal, registry

log = logging.getLogger("restore-auth")

VIEW = "view"
AUDIT_VIEW = "audit.view"
RESTORE_RUN = "restore.run"
JOBS_MANAGE = "jobs.manage"
PLANS_EDIT = "plans.edit"
PLANS_RUN = "plans.run"
CLEANUP_RUN = "cleanup.run"
SETTINGS_VIEW = "settings.view"
SETTINGS_EDIT = "settings.edit"

PERMISSION_DESCRIPTIONS: dict[str, str] = {
    VIEW: "Read backups, jobs and logs, plans, runs, reports and dashboards; read-only previews",
    AUDIT_VIEW: "Read the audit log",
    RESTORE_RUN: "Start and stop restores; pause and resume the queue",
    JOBS_MANAGE: "Stop the queue (cancel pending jobs), purge job history, tune the worker",
    PLANS_EDIT: "Create, change and delete groups, locations and plans; run readiness checks",
    PLANS_RUN: "Run, assure and cancel plan runs",
    CLEANUP_RUN: "Destroy restored guests (cleanup, plan-run teardown)",
    SETTINGS_VIEW: "See Settings with secrets masked",
    SETTINGS_EDIT: "Change credentials and API tokens; run connection tests",
}
PERMISSIONS: tuple[str, ...] = tuple(PERMISSION_DESCRIPTIONS)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset(PERMISSIONS),
    "operator": frozenset(p for p in PERMISSIONS if p != SETTINGS_EDIT),
    "viewer": frozenset({VIEW, AUDIT_VIEW, SETTINGS_VIEW}),
}
TOKEN_ROLES = tuple(ROLE_PERMISSIONS)

SESSION_PRINCIPAL = "principal"
# Sessions signed before principals were stored carry only this flag.
SESSION_LEGACY_FLAG = "ui_authenticated"

UI_SESSION = Principal(actor="ui-session", role="admin", kind="session")


class SignInUnavailable(RuntimeError):
    """Sign-in is not configured (the API answers 503)."""


def role_authorizer(principal: Principal, permission: str) -> bool:
    """Community authorizer: permissions by role (admin, operator, viewer)."""
    return permission in ROLE_PERMISSIONS.get(principal.role, frozenset())


class SinglePasswordBackend:
    """Community sign-in: the UI password (``ui.password_hash``) and ``ui.api_tokens``."""

    name = "single-password"
    login_form = {
        "fields": ["password"],
        "hint": "Use the password from ui.password_hash (or ui.password) in config.yaml.",
        "sso_url": None,
    }

    def authenticate(self, cfg: dict[str, Any], credentials: dict[str, Any]) -> Optional[Principal]:
        from app.login_security import check_dashboard_password

        ok = check_dashboard_password(str(credentials.get("password") or ""), cfg.get("ui") or {})
        if ok is None:
            raise SignInUnavailable("ui.password_hash (or ui.password) is not set in config.yaml")
        return UI_SESSION if ok else None

    def token_principal(self, cfg: dict[str, Any], token: str) -> Optional[Principal]:
        matched = match_api_token(cfg, token)
        if not matched:
            return None
        return Principal(actor=f"token:{matched['name']}", role=matched["role"], kind="token")


def match_api_token(cfg: dict[str, Any], raw_token: str) -> dict[str, str] | None:
    """The ``ui.api_tokens`` entry (name and role) whose token matches, or None."""
    token = (raw_token or "").strip()
    if not token:
        return None
    entries = (cfg.get("ui") or {}).get("api_tokens") or []
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        expected = str(entry.get("token") or "").strip()
        if not expected:
            continue
        if not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            continue
        role = str(entry.get("role") or "operator").strip().lower()
        name = str(entry.get("name") or "api").strip() or "api"
        if role not in TOKEN_ROLES:
            # A typo such as "veiwer" must not grant full operator access.
            log.warning(
                "api token %r has unknown role %r; token refused (use admin, operator or viewer)", name, role
            )
            return None
        return {"name": name, "role": role}
    return None


# --- sessions and requests -------------------------------------------------------


def sign_in(request: Request, principal: Principal) -> None:
    """Start a UI session for ``principal`` (also for an add-on's own sign-in route)."""
    request.session[SESSION_PRINCIPAL] = principal.to_session()
    request.session[SESSION_LEGACY_FLAG] = True


def session_principal(request: Request) -> Optional[Principal]:
    principal = Principal.from_session(request.session.get(SESSION_PRINCIPAL))
    if principal is not None:
        return principal
    if request.session.get(SESSION_LEGACY_FLAG):
        return UI_SESSION
    return None


def _set_state(request: Request, principal: Principal) -> None:
    request.state.auth_principal = principal
    request.state.auth_actor = principal.actor
    request.state.auth_role = principal.role


def authenticate_request(request: Request, cfg_loader: Callable[[], dict[str, Any]]) -> Principal:
    """The caller: the UI session, or the ``Authorization: Bearer`` token. 401 otherwise."""
    existing = getattr(request.state, "auth_principal", None)
    if isinstance(existing, Principal):
        return existing
    principal = session_principal(request)
    if principal is None:
        auth = (request.headers.get("authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            try:
                principal = registry.auth_backend.token_principal(cfg_loader(), auth[7:].strip())
            except Exception:
                log.exception("auth backend failed checking an API token; refused")
                principal = None
    if principal is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _set_state(request, principal)
    return principal


def principal_from(request: Request) -> Optional[Principal]:
    principal = getattr(request.state, "auth_principal", None)
    return principal if isinstance(principal, Principal) else None


# --- permissions ---------------------------------------------------------------------


def allowed(principal: Optional[Principal], permission: str) -> bool:
    return registry.authorize(principal, permission)


def set_authorizer(authorizer: Optional[Authorizer]) -> None:
    """Replace the authorizer (``None`` restores ``role_authorizer``). Same as the registry hook."""
    registry.set_authorizer(authorizer)


def get_authorizer() -> Authorizer:
    return registry.authorizer


def granted(principal: Optional[Principal]) -> list[str]:
    """Every permission ``principal`` holds (core and add-on), sorted."""
    return sorted(p for p in registry.all_permissions() if allowed(principal, p))


def requires(permission: str) -> Callable[[Request], None]:
    """FastAPI dependency: sign the caller in, then require ``permission``."""
    if not registry.is_permission(permission):
        raise ValueError(f"Unknown permission: {permission}")

    def dependency(request: Request) -> None:
        from app.ui import load_yaml

        principal = authenticate_request(request, load_yaml)
        if not allowed(principal, permission):
            raise HTTPException(status_code=403, detail=f"Forbidden: needs permission {permission}")

    dependency.permission = permission  # type: ignore[attr-defined]
    dependency.__name__ = f"requires_{permission.replace('.', '_')}"
    return dependency


def route_permission(dependencies: list[Any]) -> str | None:
    """The permission a route declares (for the coverage test and docs)."""
    for dep in dependencies:
        call = getattr(dep, "call", None) or getattr(dep, "dependency", None)
        perm = getattr(call, "permission", None)
        if perm:
            return str(perm)
    return None
