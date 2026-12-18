# Change contract

The change contract lets a change-management system drive restore-engine
and connect each restore to an approved change. It follows the same
contract as Stackvolve GuestOS, so one gateway can drive both.

`GET /version` tells a client which version and features this install
supports:

```json
{
  "version": "0.7.0",
  "change_contract": {"version": 1, "features": ["change_ref"]}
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
