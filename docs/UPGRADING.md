# Upgrading restore-engine

## 0.6.x to 0.7.0

0.7.0 adds the change contract: the API surface a change gateway or pipeline uses to start restores on behalf of an approved change. See [CHANGE_CONTRACT.md](CHANGE_CONTRACT.md). Nothing changes for callers that don't use it, and there is no new required setting. Replace the files and the image, and set `RESTORE_ENGINE_IMAGE_TAG` to `0.7.0` (or remove it) if you pinned it in `.env`.

- **Two database migrations run at the first start:** `0004` adds the `idempotency_keys` table, `0005` the `callbacks` table. Both are new tables, so nothing existing is rewritten. As before, the API and the worker apply migrations themselves; `python -m app.db status` shows revision `0005` afterwards.
- **Change reference.** The restore and plan-run starts accept `change_ref` (or the `X-Change-Ref` header). Jobs, plan runs, reports, the audit log and the UI show it, and `GET /api/jobs` and `GET /api/plan-runs` filter on it.
- **Idempotency key.** The same starts accept `Idempotency-Key` (or `request_id`); a retry returns the first result instead of restoring again. Keys are kept 30 days (`change_contract.idempotency_retain_days`).
- **Dry run.** `?dry_run=true` runs every check and the VMID and node assignment, and returns what a start would do without starting it.
- **Completion callbacks** are off until you set `change_contract.callbacks.allowed_hosts` and a secret of 32+ characters (see `config.docker.example.yaml`). The worker then sends a signed POST when a job or plan run that asked for one ends.
- `GET /version` reports `change_contract` with the features this install offers.
- `POST /api/jobs/restore-tag-group` now writes a `restore.enqueue` audit entry, as `restore-selected` already did.

## 0.6.0 to 0.6.1

0.6.1 fixes what a lab smoke test of 0.6.0 found. There is no database migration and no new required setting: replace the files and the image, and set `RESTORE_ENGINE_IMAGE_TAG` to `0.6.1` (or remove it) if you pinned it in `.env`.

- **PBS API tokens work.** 0.6.0 sent the token header in a form PBS rejects (HTTP 401), so only user and password sign-in worked. If you switched to a password for that reason, you can go back to a token.
- **A job never runs twice.** When a worker's claim on a job lapsed while it still ran the job (the host slept or its clock jumped), restart recovery started the job a second time. The worker now only renews such claims.
- **The restore limit holds after a worker restart.** A crashed worker's job keeps its slot until restart recovery handles it, so `worker.max_concurrent_restores` is not exceeded while its Proxmox task still runs.
- **A finished job keeps its outcome.** A late update can no longer change COMPLETED, FAILED or CANCELLED to another state.
- **A lost connection to Proxmox no longer fails a running restore.** The worker keeps following the Proxmox task for up to 5 minutes of connection errors.
- **The 0.4.x import runs once per install.** Pointing the engine at a new, empty database (for example a move from SQLite to Postgres) no longer imports the old 0.4.x records from Redis again, which also re-ran jobs that were waiting at the upgrade. See the troubleshooting entry below; `python -m app.db import-redis --force` copies them anyway. Redis gets a new hash, `restore:redis-import`, at the first start.
- A restore that fails on USB passthrough now explains that Proxmox needs root (or mapped devices), as it already did for PCI passthrough.

## 0.5.x to 0.6.0

0.6.0 adds per-route permissions and an extension seam for add-ons. There is no database migration and no new required setting: replace the files and the image as for any release, and set `RESTORE_ENGINE_IMAGE_TAG` to `0.6.0` (or remove it) if you pinned it in `.env`. Signed-in UI sessions stay signed in.

### Per-route permissions

Each API route now requires a permission, and API tokens get it from their role:

- **`operator` tokens can no longer change Settings** (`PUT /api/ui/credentials`, `POST /api/ui/test/*`). If a script uses an operator token for that, give its token `role: admin`. Everything else operators did still works, including worker tuning (`PATCH /api/ui/worker`).
- **`viewer` tokens can now use read-only POST calls** (plan members preview, cleanup preview, backup tag and size lookups) and are refused everything else with 403, as before.
- The UI session is unchanged: it can do everything.

See the role table in the [README](../README.md#api-tokens).

### Extensions

Add-ons can now replace sign-in, add permissions, pages and menu items, and forward audit entries. See [EXTENSIONS.md](EXTENSIONS.md). Without an add-on installed nothing changes. Two additions you may notice:

- `GET /version` and `GET /api/auth/status` report `edition` (`community` unless an add-on sets it).
- `RESTORE_ENGINE_EXTENSIONS` (`all`, `none` or a list of add-on names) chooses which installed add-ons load. Unset means all; with none installed it has no effect.

## 0.4.x to 0.5.0

0.5.0 moves records out of Redis into a SQL database: restore jobs and their logs, the audit log, reports, plans, groups, locations, plan runs and cleanup progress. SQLite is the default and needs no setup. Postgres is optional. Redis now holds only the job queue and coordination: the pause flag, the worker heartbeat, short-lived locks and the tag cache.

What else changes:

- **Restart recovery.** In 0.4.x, restarting the worker left running jobs stuck in RESTORING and holding a restore slot. Now a worker picks those jobs up again, as set by `worker.on_restart`. See [Worker restarts](../DOCKER.md#redis-durability-and-workers).
- **Shared slots.** A restore slot is now a claim on a job in the database, shared by every worker. Nothing to reconcile.
- **Retention.** A finished job is kept for `worker.job_ttl_sec` from the time it finished (default 14 days).

The upgrade is one-way in practice: see [Going back to 0.4.x](#going-back-to-04x).

### Before you start

1. **Back up Redis and your config.** Until 0.5.0 has run once, Redis is the only copy of your records.

   ```bash
   docker compose exec redis redis-cli SAVE
   docker run --rm -v "$(basename "$PWD")_redis-data:/data" -v "$PWD:/backup" alpine \
     tar czf /backup/redis-data-before-0.5.tgz -C /data .
   cp config.docker.yaml config.docker.yaml.before-0.5
   ```

   The volume name is `<project>_redis-data`; `docker volume ls` shows it if you use a different project name.

2. **Choose the database.**
   - **SQLite (default).** Nothing to set. The api and worker share `/app/data/restore-engine.db` in the new **`restore-data`** volume. Both must run on the same host.
   - **Postgres.** Bundled (Compose profile `postgres`) or one you already run. See [Record store](../DOCKER.md#record-store-sqlite-or-postgres) for the `.env` variables.

3. **Use the 0.5.0 Compose file, not only the 0.5.0 image.** The new `docker-compose.yml` adds the `restore-data` volume. If you run the 0.5.0 image with a 0.4.x Compose file, the SQLite database sits inside the container and is lost when the container is recreated. 0.5.0 warns about this at start: `the SQLite database is not on a volume`.

4. **Optional: let running restores finish.** On the **Restores** page, click **Pause** and wait until no job is RESTORING. You don't have to: jobs still running when 0.4.x stops are handled at the first start of 0.5.0 (see [Jobs running during the upgrade](#jobs-running-during-the-upgrade)).

### Upgrade

1. Get the 0.5.0 files: `git fetch --tags && git checkout v0.5.0` in your checkout, or unpack the 0.5.0 release archive or offline bundle. Keep your `config.docker.yaml` and `.env`.
2. If you use Postgres, set its variables in `.env` now.
3. Pull the image and start:

   ```bash
   docker compose pull
   docker compose up -d                       # SQLite
   docker compose --profile postgres up -d    # bundled Postgres
   ```

   If you pinned `RESTORE_ENGINE_IMAGE_TAG` in `.env`, change it to `0.5.0` or remove it.

4. Check the startup lines:

   ```bash
   docker compose logs api worker | grep "restore-engine:"
   ```

   Expect `restore-engine: database …`, the schema migrations, and one `imported N <kind> record(s) from Redis` line per kind. The api or the worker imports, whichever starts first; the other finds nothing left to do. No `warning:` line should appear.

5. Confirm:

   ```bash
   docker compose exec api python -m app.db status
   ```

   This shows the database (password hidden), schema revision `0003`, and each kind imported with its count and time.

6. Open the UI and check that your plans, plan runs, jobs and audit log are there. If you paused the queue, click **Resume**.

### Jobs running during the upgrade

Unfinished jobs are imported with a claim that has already lapsed. Within about 30 seconds of the worker starting, restart recovery handles them as set by `worker.on_restart`:

| Job when 0.4.x stopped | `resume` (default) | `fail` |
| --- | --- | --- |
| PENDING (not started) | back on the queue (never queued twice) | marked FAILED |
| RESTORING, Proxmox restore task running | followed to the end, then post-restore steps run | marked FAILED |
| RESTORING, before the task was submitted, or during power-on, guest agent, HTTP check or HA steps | marked FAILED | marked FAILED |

A failed job's error names the VMID and node to check in Proxmox before you run it again. The worker log shows a summary: `Restart recovery: N requeued, N resumed, N failed`.

### New settings

All optional; the defaults match 0.4.x behaviour where one existed.

| Setting | Default | Meaning |
| --- | --- | --- |
| `RESTORE_ENGINE_DATABASE_URL` (env) or `database.url` | empty: SQLite | `postgresql://user:password@host:port/db`. The environment wins over the config file. |
| `RESTORE_ENGINE_DATA_DIR` (env) or `database.data_dir` | `/app/data` in the image | Folder of the SQLite file. |
| `worker.on_restart` | `resume` | `resume` or `fail`, for jobs interrupted by a worker restart. |
| `worker.claim_lease_sec` | `90` | Seconds after a worker stops before its jobs count as interrupted. |
| `redis.import_marker_key` | `restore:redis-import` | Redis hash that records which kinds were imported, into which database, and when (0.6.1+). |

`redis.concurrency_slots_key` is no longer used.

### Troubleshooting

- **The api or worker keeps restarting and logs a database error.** It could not reach or migrate the database. Check `RESTORE_ENGINE_DATABASE_URL`, and for bundled Postgres that you started with `--profile postgres`.
- **`warning: import from Redis failed`.** Redis was unreachable at that start. Startup goes on; the import is retried at the next start, or run it now: `docker compose exec api python -m app.db import-redis`. Each kind is imported once, in one transaction, so a retry never duplicates records.
- **The old Redis keys are still there.** That's expected: the import leaves them in place and 0.5.0 no longer reads them. Keep them, with your backup, until you're sure you won't go back to 0.4.x.
- **`not importing … from Redis again: already imported into …`** (0.6.1+). You pointed the engine at a new, empty database, for example when moving from SQLite to Postgres. The 0.4.x records were already copied into the database named in the message, so they are not copied again: that would duplicate plans and audit entries and run jobs that were waiting at the upgrade. Move your records with a database copy instead. To copy the 0.4.x records into this database anyway: `docker compose exec api python -m app.db import-redis --force`.

### Going back to 0.4.x

0.4.x reads only Redis. Its records there are as they were at the upgrade, so everything done in 0.5.0 (new jobs, plan runs, edits, audit entries) is missing in 0.4.x.

To go back, stop the stack, restore your Redis backup and config, and start the 0.4.0 files and image (`RESTORE_ENGINE_IMAGE_TAG=0.4.0`). To upgrade again later, start from an empty database: each kind is imported only once, so records made in 0.4.x after going back would otherwise not be copied. With SQLite, remove the `restore-data` volume (after backing it up) before upgrading again. If Redis still has the import marker (`restore:redis-import`, written by 0.6.1 and later; a Redis backup from before the first upgrade has none), the start logs `not importing … again`: then run `docker compose exec api python -m app.db import-redis --force`.
