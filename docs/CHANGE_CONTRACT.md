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

