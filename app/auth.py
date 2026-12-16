"""Permissions for the API: what each route needs and who may do it.

Every protected route declares one permission with ``requires``::

    @api.post("/plans", dependencies=[Depends(requires(PLANS_EDIT))])

``requires`` signs the caller in (UI session or API token, see
``app.ui.require_ui_session``), then asks the authorizer whether that caller
has the permission. Community uses ``role_authorizer``: roles map to fixed
permission sets. An add-on can replace the authorizer with ``set_authorizer``
without touching the routes. Checks fail closed: an authorizer that raises
denies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import HTTPException, Request

log = logging.getLogger("restore-auth")

VIEW = "view"  # read backups, jobs, plans, runs, reports, dashboards; read-only previews
AUDIT_VIEW = "audit.view"
RESTORE_RUN = "restore.run"  # start and stop restores, pause and resume the queue
JOBS_MANAGE = "jobs.manage"  # stop the queue (cancel pending), purge history, tune the worker
PLANS_EDIT = "plans.edit"  # groups, locations, plans, readiness checks
PLANS_RUN = "plans.run"  # run, assure and cancel plan runs
CLEANUP_RUN = "cleanup.run"  # destroy restored guests (cleanup, plan-run teardown)
SETTINGS_VIEW = "settings.view"  # masked credentials and connection status
SETTINGS_EDIT = "settings.edit"  # credentials, API tokens, connection tests

PERMISSIONS: tuple[str, ...] = (
    VIEW,
    AUDIT_VIEW,
    RESTORE_RUN,
    JOBS_MANAGE,
    PLANS_EDIT,
    PLANS_RUN,
    CLEANUP_RUN,
    SETTINGS_VIEW,
    SETTINGS_EDIT,
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "admin": frozenset(PERMISSIONS),
    "operator": frozenset(p for p in PERMISSIONS if p != SETTINGS_EDIT),
    "viewer": frozenset({VIEW, AUDIT_VIEW, SETTINGS_VIEW}),
}
TOKEN_ROLES = tuple(ROLE_PERMISSIONS)


@dataclass(frozen=True)
class Principal:
    """Who is calling: the UI session or an API token (by name, never its value)."""

    actor: str  # "ui-session" or "token:<name>"
    role: str
    kind: str  # "session" or "token"


Authorizer = Callable[[Principal, str], bool]


def role_authorizer(principal: Principal, permission: str) -> bool:
    return permission in ROLE_PERMISSIONS.get(principal.role, frozenset())


_authorizer: Authorizer = role_authorizer


def set_authorizer(authorizer: Authorizer | None) -> None:
    """Replace the authorizer (``None`` restores the role-based default)."""
    global _authorizer
    _authorizer = authorizer or role_authorizer


def get_authorizer() -> Authorizer:
    return _authorizer


def principal_from(request: Request) -> Principal:
    actor = str(getattr(request.state, "auth_actor", "") or "")
    role = str(getattr(request.state, "auth_role", "") or "")
    return Principal(actor=actor, role=role, kind="token" if actor.startswith("token:") else "session")


def allowed(principal: Principal, permission: str) -> bool:
    try:
        return bool(_authorizer(principal, permission))
    except Exception:
        log.exception("Authorizer failed for %s on %s; denied", principal.actor, permission)
        return False


def requires(permission: str) -> Callable[[Request], None]:
    """FastAPI dependency: sign the caller in, then require ``permission``."""
    if permission not in PERMISSIONS:
        raise ValueError(f"Unknown permission: {permission}")

    def dependency(request: Request) -> None:
        from app.ui import require_ui_session

        if not getattr(request.state, "auth_role", None):
            require_ui_session(request)
        principal = principal_from(request)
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
