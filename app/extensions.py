"""Extension registry: lets optional add-on packages plug into restore-engine.

An add-on is a normal Python package that declares an entry point in the
``restore_engine.extensions`` group. The entry point names a
``register(registry, app)`` function, called once at startup in the API
(``app`` is the FastAPI app) and in each worker (``app`` is None)::

    # pyproject.toml of an add-on
    [project.entry-points."restore_engine.extensions"]
    acme = "acme_restore:register"

    # acme_restore/__init__.py
    RESTORE_ENGINE_EXTENSION_API = 1        # or a set of versions, e.g. {1, 2}

    def register(registry, app):
        registry.set_edition("enterprise")
        registry.set_authorizer(my_rbac)

The module that defines ``register`` must declare
``RESTORE_ENGINE_EXTENSION_API``, the version(s) of this hook API it was built
for. An add-on that does not support ``EXTENSION_API`` is refused at startup.

``RESTORE_ENGINE_EXTENSIONS`` controls loading: unset or ``all`` loads every
installed add-on, ``none`` loads none, a comma-separated list loads only those.

An add-on that fails to load is logged and skipped, and anything it changed
before failing is undone. restore-engine keeps running as the Community edition.
The hook names follow GuestOS's ``app/extensions.py``.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

ENTRY_POINT_GROUP = "restore_engine.extensions"
ENV_SELECT = "RESTORE_ENGINE_EXTENSIONS"

# Version of the hook API below. Bump it only for changes that break existing
# add-ons (a hook removed or its signature changed); adding hooks does not.
#   1: edition, auth backend, authorizer and permissions, routers, static
#      files, sidebar links, audit sinks
EXTENSION_API = 1

COMMUNITY = "community"
ENTERPRISE = "enterprise"
EDITIONS = (COMMUNITY, ENTERPRISE)

_PERMISSION_NAME = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

log = logging.getLogger("restore-extensions")


class IncompatibleExtension(RuntimeError):
    """The add-on was built for a different ``EXTENSION_API``."""


# --- hook interfaces -------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """The caller of a request, as seen by the authorizer.

    ``kind`` is ``session`` (signed in to the UI) or ``token`` (an API token).
    ``actor`` names the caller in the audit log (``ui-session``,
    ``token:<name>``, or what an auth backend chooses, e.g. ``user:alice``);
    a token's value is never part of it. ``role`` is what the Community
    authorizer reads. ``claims`` carries anything else an auth backend wants
    its authorizer to see (groups, tenant ...); keep it JSON-serializable,
    because a session stores it.
    """

    actor: str
    role: str
    kind: str
    claims: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)

    def to_session(self) -> dict[str, Any]:
        return {"actor": self.actor, "role": self.role, "kind": self.kind, "claims": dict(self.claims)}

    @classmethod
    def from_session(cls, data: Any) -> Optional["Principal"]:
        if not isinstance(data, dict) or not data.get("actor"):
            return None
        claims = data.get("claims") if isinstance(data.get("claims"), dict) else {}
        return cls(
            actor=str(data["actor"]),
            role=str(data.get("role") or ""),
            kind=str(data.get("kind") or "session"),
            claims=claims,
        )


Authorizer = Callable[[Principal, str], bool]


class AuthBackend(Protocol):
    """Who can sign in, and how.

    ``login_form`` tells the sign-in page what to show:
    ``{"fields": ["password"], "hint": "...", "sso_url": None}``. ``fields`` may
    be ``["username", "password"]``; ``sso_url`` adds a "Sign in with SSO"
    link to the add-on's own sign-in route (which stores a principal with
    ``app.auth.sign_in``).
    """

    name: str
    login_form: Mapping[str, Any]

    def authenticate(self, cfg: dict[str, Any], credentials: dict[str, Any]) -> Optional[Principal]:
        """Principal for the submitted sign-in form, or None when it fails.

        Raise ``app.auth.SignInUnavailable`` when sign-in is not configured.
        """

    def token_principal(self, cfg: dict[str, Any], token: str) -> Optional[Principal]:
        """Principal for an ``Authorization: Bearer`` token, or None."""


AuditSink = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class NavItem:
    """A sidebar link for signed-in callers holding ``permission``."""

    label: str
    url: str
    permission: Optional[str] = None
    order: int = 100


@dataclass(frozen=True)
class StaticDir:
    url_path: str
    directory: str


@dataclass(frozen=True)
class LoadedExtension:
    name: str
    version: Optional[str]


@dataclass(frozen=True)
class FailedExtension:
    name: str
    error: str


# --- registry --------------------------------------------------------------------


class Registry:
    """What the core asks of installed add-ons. One instance: ``registry``."""

    # Fields an add-on can change; restored if its register() fails.
    _HOOK_FIELDS = (
        "_edition",
        "_auth_backend",
        "_authorizer",
        "permissions",
        "routers",
        "static_dirs",
        "nav_items",
        "audit_sinks",
    )

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.loaded: list[LoadedExtension] = []
        self.failed: list[FailedExtension] = []
        self._edition = COMMUNITY
        # None means the Community built-in (resolved lazily, see app.auth).
        self._auth_backend: Optional[AuthBackend] = None
        self._authorizer: Optional[Authorizer] = None
        self.permissions: dict[str, str] = {}
        self.routers: list[Any] = []
        self.static_dirs: list[StaticDir] = []
        self.nav_items: list[NavItem] = []
        self.audit_sinks: list[AuditSink] = []

    def _snapshot(self) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        for name in self._HOOK_FIELDS:
            value = getattr(self, name)
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            snap[name] = value
        return snap

    def _restore(self, snapshot: dict[str, Any]) -> None:
        for name, value in snapshot.items():
            setattr(self, name, value)

    # --- edition ---------------------------------------------------------------
    @property
    def edition(self) -> str:
        return self._edition

    def set_edition(self, edition: str) -> None:
        if edition not in EDITIONS:
            raise ValueError(f"unknown edition {edition!r}; expected one of {EDITIONS}")
        self._edition = edition

    # --- sign-in -----------------------------------------------------------------
    @property
    def auth_backend(self) -> AuthBackend:
        if self._auth_backend is not None:
            return self._auth_backend
        from app.auth import SinglePasswordBackend

        return SinglePasswordBackend()

    def set_auth_backend(self, backend: AuthBackend) -> None:
        """Replace sign-in (UI form and API tokens). The last call wins."""
        if backend is None:
            raise ValueError("an auth backend is required")
        for method in ("authenticate", "token_principal"):
            if not callable(getattr(backend, method, None)):
                raise ValueError(f"auth backend needs a {method}() method")
        self._auth_backend = backend

    # --- permissions ---------------------------------------------------------------
    @property
    def authorizer(self) -> Authorizer:
        if self._authorizer is not None:
            return self._authorizer
        from app.auth import role_authorizer

        return role_authorizer

    def set_authorizer(self, authorizer: Optional[Authorizer]) -> None:
        """Replace the permission check: ``authorizer(principal, permission) -> bool``.

        ``None`` restores the Community role-based authorizer.
        """
        if authorizer is not None and not callable(authorizer):
            raise ValueError("authorizer must be callable")
        self._authorizer = authorizer

    def add_permission(self, name: str, description: str) -> None:
        """Add a permission for the add-on's own routes, e.g. ``users.manage``.

        The authorizer decides who holds it. Call it before importing modules
        that use the name in ``app.auth.requires``. Core permissions cannot be
        redefined.
        """
        from app.auth import PERMISSIONS

        if not isinstance(name, str) or not _PERMISSION_NAME.match(name):
            raise ValueError(f"invalid permission name {name!r}; use dotted lowercase, e.g. users.manage")
        if name in PERMISSIONS:
            raise ValueError(f"{name!r} is a core permission")
        if not str(description or "").strip():
            raise ValueError(f"permission {name!r} needs a description")
        self.permissions[name] = str(description).strip()

    def is_permission(self, name: str) -> bool:
        from app.auth import PERMISSIONS

        return name in PERMISSIONS or name in self.permissions

    def all_permissions(self) -> dict[str, str]:
        from app.auth import PERMISSION_DESCRIPTIONS

        return {**PERMISSION_DESCRIPTIONS, **self.permissions}

    def authorize(self, principal: Optional[Principal], permission: str) -> bool:
        """True when ``principal`` holds ``permission``. Fails closed: no caller,
        an unknown permission, an authorizer error, or any answer but True deny."""
        if principal is None or not self.is_permission(permission):
            return False
        try:
            return self.authorizer(principal, permission) is True
        except Exception:
            log.exception("authorizer failed for %s on %s; denied", principal.actor, permission)
            return False

    # --- pages ---------------------------------------------------------------------
    def add_router(self, router: Any) -> None:
        """Include a FastAPI ``APIRouter`` (the add-on's API routes and pages).

        It is included only once the add-on's ``register`` has returned without
        error. Protect every route with ``Depends(app.auth.requires(...))``.
        """
        self.routers.append(router)

    def add_static(self, url_path: str, directory: str) -> None:
        """Serve files in ``directory`` at ``url_path`` (e.g. ``/ext/acme``), unauthenticated.

        For the add-on's page assets; put data behind routes with ``requires``.
        """
        url_path = "/" + str(url_path or "").strip("/")
        if url_path == "/" or url_path in {"/api", "/static"} or url_path.startswith(("/api/", "/static/")):
            raise ValueError(f"static path {url_path!r} would hide core routes; use e.g. /ext/<name>")
        directory = os.path.abspath(str(directory))
        if not os.path.isdir(directory):
            raise ValueError(f"static folder {directory!r} does not exist")
        self.static_dirs.append(StaticDir(url_path, directory))

    def add_nav_item(self, label: str, url: str, permission: Optional[str] = None, order: int = 100) -> None:
        """Add a sidebar link for signed-in callers.

        ``permission`` (core or added with ``add_permission``) hides it from
        callers without it. Lower ``order`` comes first.
        """
        if not str(label or "").strip():
            raise ValueError("a menu item needs a label")
        if not str(url or "").startswith("/"):
            raise ValueError(f"menu item {label!r}: url must be a path on this server, e.g. /ext/acme/")
        if permission is not None and not self.is_permission(permission):
            raise ValueError(f"unknown permission {permission!r}")
        self.nav_items.append(NavItem(str(label).strip(), str(url), permission, int(order)))

    def nav_for(self, principal: Optional[Principal]) -> list[dict[str, Any]]:
        """Menu items ``principal`` may see, in order."""
        items = sorted(self.nav_items, key=lambda i: (i.order, i.label))
        return [
            {"label": i.label, "url": i.url}
            for i in items
            if i.permission is None or self.authorize(principal, i.permission)
        ]

    # --- audit ---------------------------------------------------------------------
    def add_audit_sink(self, sink: AuditSink) -> None:
        """Call ``sink(entry)`` after each audit entry is stored (e.g. to forward it
        to a SIEM). A sink that raises is logged; it never fails the request."""
        if not callable(sink):
            raise ValueError("audit sink must be callable")
        self.audit_sinks.append(sink)

    def emit_audit(self, entry: dict[str, Any]) -> None:
        for sink in list(self.audit_sinks):
            try:
                sink(dict(entry))
            except Exception:
                log.exception("audit sink %r failed", getattr(sink, "__name__", sink))


registry = Registry()


# --- loading ---------------------------------------------------------------------------


def _selected(name: str, setting: str) -> bool:
    setting = (setting or "").strip().lower()
    if setting in ("", "all"):
        return True
    if setting == "none":
        return False
    return name.lower() in {s.strip() for s in setting.split(",") if s.strip()}


def _dist_version(ep: Any) -> Optional[str]:
    dist = getattr(ep, "dist", None)
    return getattr(dist, "version", None) if dist is not None else None


def _declared_api(register: Any) -> set[int]:
    """The ``RESTORE_ENGINE_EXTENSION_API`` versions declared by ``register``'s module."""
    module = sys.modules.get(getattr(register, "__module__", "") or "")
    declared = getattr(module, "RESTORE_ENGINE_EXTENSION_API", None)
    if declared is None:
        return set()
    if isinstance(declared, int):
        return {declared}
    try:
        return {int(v) for v in declared}
    except (TypeError, ValueError):
        return set()


def check_api(register: Any) -> None:
    """Raise IncompatibleExtension unless ``register``'s module supports ``EXTENSION_API``."""
    declared = _declared_api(register)
    if not declared:
        raise IncompatibleExtension(
            f"declares no RESTORE_ENGINE_EXTENSION_API; this restore-engine needs {EXTENSION_API}"
        )
    if EXTENSION_API not in declared:
        raise IncompatibleExtension(
            f"built for extension API {sorted(declared)}, but this restore-engine provides "
            f"{EXTENSION_API}; install a matching version of the add-on"
        )


def load_extensions(
    app: Any = None,
    reg: Registry = registry,
    entry_points: Optional[Iterable[Any]] = None,
) -> Registry:
    """Reset ``reg``, then run each selected add-on's ``register(reg, app)``.

    ``app`` is the FastAPI app in the API process and None in a worker.
    ``entry_points`` is for tests; by default the installed entry points are used.
    """
    reg.reset()
    setting = os.environ.get(ENV_SELECT, "")
    if entry_points is None:
        entry_points = metadata.entry_points(group=ENTRY_POINT_GROUP)

    for ep in sorted(entry_points, key=lambda e: e.name):
        if not _selected(ep.name, setting):
            log.info("extension %s: installed but not enabled (%s)", ep.name, ENV_SELECT)
            continue
        before = reg._snapshot()
        try:
            register: Callable[[Registry, Any], None] = ep.load()
            check_api(register)
            register(reg, app)
        except Exception as exc:
            reg._restore(before)
            if isinstance(exc, IncompatibleExtension):
                log.error("extension %s: not loaded: %s", ep.name, exc)
            else:
                log.exception("extension %s: failed to load; continuing without it", ep.name)
            reg.failed.append(FailedExtension(ep.name, f"{type(exc).__name__}: {exc}"))
            continue
        version = _dist_version(ep)
        reg.loaded.append(LoadedExtension(ep.name, version))
        log.info("extension %s %s: loaded", ep.name, version or "")

    if app is not None:
        _apply_web(app, reg)
    for item in reg.loaded:
        print(f"restore-engine: extension {item.name} {item.version or ''} loaded".rstrip(), file=sys.stderr, flush=True)
    for item in reg.failed:
        print(f"restore-engine: warning: extension {item.name} not loaded: {item.error}", file=sys.stderr, flush=True)
    if reg.loaded:
        print(f"restore-engine: edition {reg.edition}", file=sys.stderr, flush=True)
    return reg


def _apply_web(app: Any, reg: Registry) -> None:
    """Include add-on routers and static folders in the FastAPI app (once each)."""
    from fastapi.staticfiles import StaticFiles

    done = getattr(app.state, "extension_web", None)
    if done is None:
        done = set()
        app.state.extension_web = done
    for router in reg.routers:
        if id(router) in done:
            continue
        try:
            app.include_router(router)
            done.add(id(router))
        except Exception:
            log.exception("extension router %r: could not be included", router)
    for static in reg.static_dirs:
        if static.url_path in done:
            continue
        try:
            app.mount(static.url_path, StaticFiles(directory=static.directory), name=f"ext{static.url_path}")
            done.add(static.url_path)
        except Exception:
            log.exception("extension static %s: could not be mounted", static.url_path)
