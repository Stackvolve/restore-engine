# Security Policy

## Supported versions

| Version | Supported |
|---------|-----------|
| `main` branch | yes |
| Older tags / forks | best effort |

## Reporting a vulnerability

Please **do not** open a public GitHub issue for security-sensitive reports.

Use **[GitHub private vulnerability reporting](https://github.com/Stackvolve/restore-engine/security/advisories/new)** (preferred) or contact the maintainer through GitHub with:

- Description and impact
- Steps to reproduce
- Affected version / commit

We will acknowledge receipt and aim to respond within a reasonable timeframe.

## Deployment model (read before exposing this app)

restore-engine is an **infrastructure admin tool** with a **trusted-operator** security model. It is designed for private management networks, not the public internet.

### Authentication

- Browser login uses a shared dashboard password and a signed session cookie (`ui.session_secret`).
- Store the password as **`ui.password_hash`** (scrypt; generate with `python scripts/hash-password.py`). A plain-text `ui.password` still works but logs a warning at startup; the hash wins when both are set.
- After **10 failed sign-ins within 5 minutes** from one client address, further attempts get **429** until the window passes (per API process).
- Set **`ui.secure_cookie: true`** when the UI is served over HTTPS (reverse proxy), so the session cookie is never sent over plain HTTP. The cookie is `SameSite=Lax`.
- **`/health`** returns only Redis reachability to anonymous callers. PBS/PVE checks and their details need a session or API token, and are cached for 15 seconds, so anonymous requests cannot make the engine log in to PBS or PVE.
- **`/docs`** and **`/openapi.json`** need a session or API token.
- Optional API tokens (`ui.api_tokens`) with admin, operator (everything but changing Settings) or viewer (read-only) roles. Every API route requires a named permission (`app/auth.py`); a test fails if a route lacks one.
- **`ui.session_secret` is always required** (cookie sessions stay enabled even for token-only deployments). **Startup fails** if it is missing, too short (<32), or a placeholder from an example config (the value shipped in `config.docker.example.yaml` is refused).
- **Startup fails** if `ui.password` is still a placeholder from the example config.
- An API token with an unknown `role` is refused, not treated as operator.
- A saved PBS, PVE or SMTP secret, or webhook secret, is only reused for the same host and port (or webhook URL). Changing the destination without entering the credentials again is refused, so a connection test or save cannot send a saved secret to another server.

### Network exposure

- Default Compose publishes the UI on host port **8001** (not PBS **8007** or PVE **8006**).
- Terminate **TLS** at a reverse proxy; do not expose plain HTTP on shared networks.
- **Do not publish Redis** to the host; Compose Redis has no password on the internal Docker network only.
- Observability profile: Prometheus is published on **127.0.0.1:9090** only, with its lifecycle (shutdown/reload) API off. Grafana refuses to start until `GRAFANA_ADMIN_PASSWORD` is set; it keeps anonymous **Viewer** access because the Infra tab embeds its dashboards. Note that Grafana only reads the admin password when its data volume is first created.

### Destructive capabilities

Authenticated operators can:

- Restore VMs from PBS to PVE (including **DR mode** with source VMIDs)
- Reclaim/overwrite restore-engine-managed VMIDs
- Run plan teardown / destroy restored guests
- Change PBS/PVE credentials via Settings (writes `config.yaml` / mounted config)

Use `worker.require_verified_to_run: true` in production so plan **Run** requires a successful **Check** unless `allow_unverified` is explicitly sent (drills).

### SSRF and outbound requests

- **HTTP check URLs** on restore jobs are fetched by the worker from user-supplied config (assurance/drill). Treat operators as trusted; do not expose the worker to untrusted job authors.
- **Webhooks** POST to configured URLs with optional shared secret header.

### Observability profile

Optional Grafana enables **anonymous Viewer** and iframe embed for the Infra tab. Keep Grafana on a management LAN; set `GRAFANA_ADMIN_PASSWORD`; do not expose anonymously to the internet.

### Debug bundle

The Settings **Collect & download** bundle masks secrets in the UI but may include hostnames, job metadata, and health details. Handle exports as sensitive.

### Secrets in git

Never commit `config.yaml`, `config.docker.yaml`, `.env`, or offline transfer bundles. Example configs use placeholders only (RFC5737 documentation addresses such as `203.0.113.x`).

**Offline bundles:** `restore-engine-offline*.tar` files are gitignored. If you ever built or copied a bundle that included a real `config.docker.yaml`, treat those PBS/PVE tokens and `ui.password` as exposed and **rotate them** before production use, even if the bundle was not committed to git.

## Dependency updates

GitHub Dependabot opens PRs for Python and Actions dependencies. CI runs `pytest` and optional `pip-audit` on pull requests.
