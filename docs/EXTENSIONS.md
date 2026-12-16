# Extensions

An add-on is a separate Python package that adds to restore-engine or replaces
parts of it, without changing the core code. `app/extensions.py` defines what
an add-on can hook into. The hook names match the GuestOS seam, so one add-on
design (sign-in, permissions, audit forwarding) can serve both products.

## How an add-on is found

An add-on declares an entry point in the `restore_engine.extensions` group,
pointing to a `register(registry, app)` function:

```toml
# pyproject.toml of the add-on
[project.entry-points."restore_engine.extensions"]
acme = "acme_restore:register"
```

```python
# acme_restore/__init__.py
RESTORE_ENGINE_EXTENSION_API = 1    # or a set, e.g. {1, 2}

def register(registry, app):
    registry.set_edition("enterprise")
    registry.add_audit_sink(forward_to_siem)
```

Each process calls `register` once at startup:

- the API (`app.main`), after the core routes exist, with `app` set to the
  FastAPI application;
- the worker (`app.worker`), after the database is ready, with `app=None`.
  Only the non-web hooks matter there (edition, permissions, authorizer,
  audit sinks).

Install the package into the same environment or image as restore-engine.
Startup prints one line per add-on to stderr:
`restore-engine: extension acme loaded`, then `restore-engine: edition enterprise`.

If an add-on fails to load (an import error, an unsupported API version, or an
exception in `register`), restore-engine prints
`restore-engine: warning: extension acme not loaded: <reason>`, undoes every
hook change that add-on made, and keeps running without it.

## Extension API version

`app/extensions.py` sets `EXTENSION_API` (currently **1**). The module that
defines `register` must declare `RESTORE_ENGINE_EXTENSION_API`: the version or
set of versions it was built and tested for. If that doesn't include the
core's `EXTENSION_API`, or the add-on declares nothing, the add-on is refused
with a message that names both versions.

The core bumps `EXTENSION_API` only for breaking changes, meaning a hook was
removed or its signature changed. Adding a hook doesn't bump it.

| Version | Hooks |
|---|---|
| 1 | Edition, auth backend, authorizer, permissions, routers, static folders, menu items, audit sinks |

## Choosing which add-ons load

| `RESTORE_ENGINE_EXTENSIONS` | Effect |
|---|---|
| unset or `all` | Load every installed add-on |
| `none` | Load none. This runs the Community edition even if add-ons are installed. |
| `acme,other` | Load only the add-ons with these names |

Set the same value for the API and the worker.

## Hooks

| Hook | Default | What it controls |
|---|---|---|
| `set_edition("community" \| "enterprise")` | `community` | Returned by `GET /version` and `GET /api/auth/status` (`edition`) |
| `set_auth_backend(backend)` | `SinglePasswordBackend` (`app/auth.py`): the `ui.password_hash` sign-in and `ui.api_tokens` | Sign-in for the UI and for `Authorization: Bearer` tokens. See [Sign-in](#sign-in). |
| `set_authorizer(fn)` | `role_authorizer`: the `admin` / `operator` / `viewer` roles | `fn(principal, permission) -> bool` decides every permission check. `None` restores the default. |
| `add_permission(name, description)` | none | A permission for the add-on's own routes, for example `users.manage` (dotted lowercase; core names can't be redefined). Usable in `requires(...)` and `add_nav_item`; the authorizer decides who holds it. Call it before importing modules that use the name in `requires`. |
| `add_router(router)` | none | A FastAPI `APIRouter` with the add-on's routes. It's included only after `register` returns without error. |
| `add_static(url_path, directory)` | none | Serves the files in `directory` at `url_path`, for example `/ext/acme`. `/`, `/api…` and `/static…` are refused. **Unauthenticated**: see [Security notes](#security-notes). |
| `add_nav_item(label, url, permission=None, order=100)` | none | A link under **Extensions** in the sidebar for signed-in callers. With `permission`, it's shown only to callers who hold it. `url` must be a path on this server (starts with `/`). |
| `add_audit_sink(fn)` | none | `fn(entry)` is called with a copy of each audit entry after it's stored, for example to forward it to a SIEM. A sink that raises is logged and never fails the request. |

## Permissions

Every protected route declares the permission it needs with
`Depends(requires(...))` from `app/auth.py`. A test fails if a core route is
missing one. Before running the route, the core asks the authorizer
`fn(principal, permission)` with a `Principal`:

| Field | Meaning |
|---|---|
| `actor` | Who the audit log names: `ui-session`, `token:<name>`, or what an auth backend chooses, for example `user:alice`. Never a token value. |
| `role` | What the default authorizer reads (`admin`, `operator`, `viewer`) |
| `kind` | `session` (signed in to the UI) or `token` (an API token) |
| `claims` | Anything else the auth backend wants its authorizer to see (groups, tenant …). It's stored in the session, so keep it JSON-serializable and small. |

Core permissions:

| Permission | Allows |
|---|---|
| `view` | Read backups, jobs and logs, plans, runs, reports and dashboards; read-only previews |
| `audit.view` | Read the audit log |
| `restore.run` | Start and stop restores; pause and resume the queue |
| `jobs.manage` | Stop the queue (cancel pending jobs), purge job history, tune the worker |
| `plans.edit` | Create, change and delete groups, locations and plans; run readiness checks |
| `plans.run` | Run, assure and cancel plan runs |
| `cleanup.run` | Destroy restored guests (cleanup, plan-run teardown) |
| `settings.view` | See Settings with secrets masked |
| `settings.edit` | Change credentials and API tokens; run connection tests |

A caller without the permission gets HTTP 403 `Forbidden: needs permission <name>`;
a caller who isn't signed in gets 401. Checks fail closed: no caller, an
unknown permission, an authorizer error, or any return value other than `True`
all deny. Permissions an add-on adds are removed again if it fails to load.

Signing in, signing out, `GET /api/auth/status`, `/health` and `/version`
need no permission.

## Sign-in

An auth backend has:

```python
class DirectoryBackend:
    name = "directory"
    login_form = {
        "fields": ["username", "password"],   # or ["password"]
        "hint": "Sign in with your directory account.",
        "sso_url": "/ext/acme/sso/start",     # optional; adds a "Sign in with SSO" link
    }

    def authenticate(self, cfg, credentials):
        # credentials: the submitted form, e.g. {"username": ..., "password": ...}
        # Return a Principal, or None for a wrong sign-in (counted by the
        # sign-in throttle). Raise app.auth.SignInUnavailable when sign-in
        # isn't configured (503).
        ...

    def token_principal(self, cfg, token):
        # Principal for an Authorization: Bearer token, or None (401).
        ...
```

`cfg` is the loaded `config.yaml`. An exception in either method is treated as
a failed sign-in. The sign-in page reads `login_form` from
`GET /api/auth/status` and shows the username field, hint and SSO link to
match. `sso_url` and menu item URLs must be paths on this server; the page
ignores anything else.

For SSO, the add-on's own routes run the flow (redirect to the identity
provider, handle the callback) and then call
`app.auth.sign_in(request, principal)` to start the UI session.

Replacing the backend replaces token sign-in as well. To keep the
`ui.api_tokens` from `config.yaml`, delegate to
`app.auth.SinglePasswordBackend().token_principal(cfg, token)`.

## Routes and pages

An add-on's routes follow the same rules as the core routes:

```python
from fastapi import APIRouter, Depends
from app.auth import requires

def register(registry, app):
    registry.add_permission("acme.users", "Manage directory users")
    router = APIRouter(prefix="/ext/acme/api")

    @router.get("/users", dependencies=[Depends(requires("acme.users"))])
    def users():
        return {"users": []}

    registry.add_router(router)
    registry.add_static("/ext/acme", "/path/to/acme_restore/static")
    registry.add_nav_item("Users", "/ext/acme/index.html", permission="acme.users")
```

Put `requires(...)` on every add-on route. `app.auth.principal_from(request)`
returns the caller inside a route.

## Security notes

- **Static files are public.** `add_static` serves without a sign-in check, so
  it's only for page assets (HTML, JS, CSS). Put data behind routes protected
  with `requires(...)`.
- **Routes aren't protected by default.** A router route without
  `Depends(requires(...))` is open to anyone who can reach the API. The core
  coverage test checks only core routes.
- **An add-on runs with full rights.** It is Python code in the API and worker
  processes, with access to the config and its credentials. Install only
  add-ons you trust, and use `RESTORE_ENGINE_EXTENSIONS` to limit what loads.
- **The authorizer decides everything.** An authorizer that returns `True`
  for every check gives every signed-in caller admin rights.
- **Audit sinks see every entry.** Entries hold actors and targets, never
  secrets or token values; a sink should still send them only to a trusted
  destination.
