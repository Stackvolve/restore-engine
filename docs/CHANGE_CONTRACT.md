# Change contract

The change contract lets a change-management system drive restore-engine
and connect each restore to an approved change. It follows the same
contract as Stackvolve GuestOS, so one gateway can drive both.

`GET /version` tells a client which version and features this install
supports:

```json
{
  "version": "0.7.0",
  "change_contract": {"version": 1, "features": ["change_ref", "idempotency_key", "dry_run"]}
}
```

A client should check `change_contract.features` before it relies on a
feature. Later releases add features to the list; they do not change the
meaning of an existing one.

## Change reference (`change_ref`)

A change reference is the ID of the approved change, for example a
ServiceNow change number or a Jira key.

**Format:** 1 to 128 characters. The first is a letter or a digit; the
rest are letters, digits or `. _ : / # -`. Spaces at either end are
removed. An empty value means no reference.

**Where it is accepted:**

| Request | How |
| --- | --- |
| `POST /api/jobs/restore-selected` | `change_ref` in the body, or the `X-Change-Ref` header |
| `POST /api/jobs/restore-tag-group` | `change_ref` in the body, or the `X-Change-Ref` header |
| `POST /api/plans/{id}/run` | `change_ref` in the body, or the `X-Change-Ref` header |

When both are sent, the header wins. A value in the wrong format is
refused with **400** before anything is queued:

```json
{"detail": {"errors": {"change_ref": "…"}}}
```

**Where it is kept and shown:**

- Each job stores it (`change_ref` on `GET /api/jobs/{id}` and in the job
  details in the UI). Every job of a plan run gets the run's reference,
  including the groups queued later.
- A plan run stores it (`change_ref` on `GET /api/plan-runs/{id}`, and in
  the run list and run details in the UI).
- The plan-run report shows it as **Change**, so a drill report is
  evidence for that change.
- The audit entry of the request (`restore.enqueue`, `plan.run`) has it in
  its detail.

**Finding work by change:**

```
GET /api/jobs?change_ref=CHG0012345
GET /api/plan-runs?change_ref=CHG0012345
```

Both filters match the whole reference exactly.

## Idempotency key (`idempotency_key`)

A caller that retries after a timeout must not restore the same VMs twice.
Send a key with the start; a retry with the same key returns the first
result instead of starting again.

**Where it is accepted:** the same three requests as `change_ref`, as the
`Idempotency-Key` header or `request_id` in the body. The header wins.

**Format:** 1 to 64 visible ASCII characters, no spaces. A UUID works well.
A bad key is refused with **400** and `errors.request_id`.

**What a retry gets:**

- The first start's response, with `"idempotent_replay": true` and the
  `request_id`. For `restore-selected` and `restore-tag-group` that is the
  stored response (the same `job_ids`). For a plan run it is the run as it is
  now, so a retry also works as a status check.
- **409** with `errors.request_id` when the key was used for a different
  request (another endpoint or another plan), or when the first start is
  still running.
- **409** with `errors.change_ref` when the retry names a different
  `change_ref`. A retry may repeat the first reference or leave it out.

**What uses up a key:** only a start that succeeded. A start that is refused
(a failed check, Proxmox refusing the VMIDs) frees the key, so the caller can
fix the request and retry with it. A tag-group start that matches no VMs
starts nothing and does not use the key.

**How long keys are kept:** 30 days after the start, or
`change_contract.idempotency_retain_days` in `config.yaml`. A start that
never finished (the process stopped mid-start) frees its key after
15 minutes.

Keys are stored in the database (`idempotency_keys` table, migration 0004).

## Dry run (`dry_run`)

Add `?dry_run=true` to the URL, or `"dry_run": true` to the body, on any of
the three starts. restore-engine then runs every check a real start runs and
stops before changing anything.

- **Checks that run:** the request checks (backups, storage per node,
  overwrite and power-on rules, plan state, location, a run already active),
  and the VMID and node assignment. These ask Proxmox which VMIDs are in use,
  exactly as a real start does.
- **Nothing is changed:** no job, no plan run, nothing queued, and no VM is
  destroyed, even for a DR overwrite. The idempotency key is not used up.
- **A failing check** returns the same error a real start would.
- **A passing check** returns **200** with `"dry_run": true`,
  `"would_start": true` and what a start would do:
  - restores: `would_enqueue` and `targets`, one entry per backup with
    `proxmox_vmid`, `proxmox_node` and `proxmox_storage`, plus
    `would_replace_vmids` for a DR overwrite;
  - plan runs: the run settings, every group with its `member_count` and
    `source_vmids`, and `first_group` with the targets of the first group.
    Later groups get their VMIDs when they start.
- A tag-group dry run that matches no VMs returns `"would_start": false`.
- If the key already started something, the dry run returns
  `"would_start": false` and `"idempotent_replay": true` with the first
  result, because that is what a real start would do.
- The VMIDs are the ones free now. Something else may take them before the
  real start, which then picks others.
- A dry run needs the same permission as the start, and is not written to
  the audit log.

## Power state of a plan run

A location's `power_on` and `qga_wait_sec` are defaults for recovery runs.
A caller that needs a definite answer says so in the plan-run body:

- `"powered_off": true` leaves every restored VM off, whatever the
  location's defaults. Live restore is off too, and the power-on isolation
  check does not apply, because nothing boots.
- `"power_on": true` boots them (with the location's network isolation
  rules, or `allow_non_isolated`).
- Asking for both, or for `powered_off` with `qga_wait_sec` above 0, is
  refused with **400**.
- Without either, a recovery follows the location's defaults, and a drill
  stays off unless it asks to boot.

The run and its dry run report the result as `power_on` and `powered_off`.
Before 0.7.1, the location's `power_on` default won over `"powered_off": true`.

## Completion callback (`completion_callback`)

A start can name a `callback_url`. When the work ends, restore-engine sends
one signed `POST` to that URL, so the caller does not have to poll:

| Start | Event | When |
| --- | --- | --- |
| `restore-selected`, `restore-tag-group` | `job.finished`, one per job | the job is `COMPLETED`, `FAILED` or `CANCELLED` |
| `plans/{id}/run` | `plan_run.finished`, once for the run | the run is `COMPLETED`, `FAILED` or `CANCELLED` and its report is written |

Jobs of a plan run do not call back one by one; the run's callback carries
all of them.

`completion_callback` appears in `GET /version` only when callbacks are
turned on.

### Turning it on (operator)

In `config.yaml`:

```yaml
change_contract:
  callbacks:
    allowed_hosts: ["gw.example.com"]
    secret: "<32+ characters>"
    allow_http: false
    verify_ssl: true
```

| Setting | Meaning |
| --- | --- |
| `allowed_hosts` | Hosts restore-engine may call, as a list or a comma-separated string. `gw.example.com` allows port 443 only; `gw.example.com:8443` allows that port; `*.example.com` allows any subdomain, but not `example.com` itself. |
| `secret` | HMAC key, at least 32 characters. Share it with the receiver. `RESTORE_ENGINE_CALLBACK_SECRET` in the environment takes its place. Generate one with `python3 -c 'import secrets; print(secrets.token_hex(32))'`. |
| `allow_http` | `false` by default. Set `true` only in a lab to allow `http://` URLs. |
| `verify_ssl` | `true` by default. Checks the receiver's TLS certificate. |

The allowlist stops a caller from using restore-engine to reach internal
addresses. Name only the hosts that should receive callbacks. If the hosts
are set but the secret is missing or short, callbacks stay off and the
worker logs a warning.

This is separate from `notifications.webhook`, which tells the operator
about events; a completion callback answers the caller that started the
work.

### Asking for one (caller)

- Send `callback_url` in the JSON body of a start.
- The URL must use https, must not contain credentials or a fragment, and
  its host must be on the allowlist. Otherwise the start returns **400**
  with `errors.callback_url`, and nothing starts. The same 400 comes back
  when callbacks are off.
- A dry run checks the URL too, and returns `callback_host`.
- The API never returns the URL itself, because it may carry a token. The
  start response, `GET /api/jobs/{id}` and the plan run show
  `callback: {"host": ..., "status": ...}`, where status is `waiting`,
  `pending`, `delivered` or `failed`. The UI shows the same, the job log
  records each attempt, and the audit entry records the host.
- An idempotent retry does not change the callback of the first start.

### The message

```http
POST /hooks/restore HTTP/1.1
Content-Type: application/json
User-Agent: Stackvolve-RestoreEngine/0.7.0
X-RestoreEngine-Event: job.finished
X-RestoreEngine-Delivery: 0b7f5c1e-6a0e-4c1d-9b0a-3f4b8f1f2a10
X-RestoreEngine-Signature: t=1765540000,v1=5f2b...e91c

{"attempt":1,"delivery_id":"0b7f5c1e-...","event":"job.finished","job":{"job_id":"...","state":"COMPLETED","change_ref":"CHG0012345","proxmox_vmid":3500,...},"sent_at":"2026-12-19T13:06:40Z"}
```

- `job.finished` carries `job`, the same object `GET /api/jobs/{id}`
  returns.
- `plan_run.finished` carries `plan_run`, the same object
  `GET /api/plan-runs/{id}` returns (with every job's summary), and
  `report_id`. Fetch the report with `GET /api/reports/{report_id}`; for a
  drill it is the evidence for the change. If the report could not be
  written, the callback goes out after a minute with an empty `report_id`.

### Checking the signature (receiver)

The signature is HMAC-SHA256, keyed with the secret, over the timestamp, a
dot, and the raw body bytes. It is the same scheme GuestOS uses, under the
`X-RestoreEngine-Signature` header:

```python
import hashlib, hmac, time

def verify(headers, body: bytes, secret: str, tolerance=300) -> bool:
    parts = dict(p.split('=', 1) for p in headers['X-RestoreEngine-Signature'].split(','))
    if abs(time.time() - int(parts['t'])) > tolerance:
        return False  # too old: possibly replayed
    expected = hmac.new(secret.encode(), parts['t'].encode() + b'.' + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts['v1'], expected)
```

Check the signature before you parse the body, and reject old timestamps.

### Delivery

- The worker delivers callbacks, in a thread of its own, every few seconds;
  it keeps doing so while the queue is paused.
- Any 2xx answer counts as delivered.
- Network errors, 5xx, 408 and 429 are retried: up to 7 attempts in all,
  after waits of 30 s, 1, 2, 4, 8 and 16 minutes.
  `X-RestoreEngine-Delivery` stays the same across retries, so the receiver
  can drop duplicates. `attempt` counts up.
- Other answers, including redirects (3xx), are not retried.
  restore-engine never follows a redirect.
- The URL is checked against the allowlist again at send time, so removing
  a host stops callbacks to it.
- A job or run whose record is gone (purged) is marked `failed`.
- Delivered and failed callbacks are kept for 30 days.

Callbacks are a convenience, not a guarantee. A caller that must not miss a
result should still poll `GET /api/jobs?change_ref=...` or
`GET /api/plan-runs?change_ref=...` now and then.

