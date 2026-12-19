"""Change contract: the stable API surface automation uses to start work.

A caller (a pipeline, a script, a change gateway) can tie each restore to the
change that authorised it. This module holds the parts shared by the start
routes. See docs/CHANGE_CONTRACT.md.

Contract version 1 features, in the order they were added:

- ``change_ref``: the ticket or pull request that authorised a start, stored
  on every job and plan run it creates.
- ``idempotency_key``: a retried start with the same ``Idempotency-Key``
  returns the first result (app/idempotency.py).
- ``dry_run``: check a start and see what it would do, without starting.
- ``completion_callback``: a signed POST when a job or plan run ends
  (app/callbacks.py). Listed only when the operator has configured it.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import HTTPException, Request

CONTRACT_VERSION = 1

CHANGE_REF_HEADER = "X-Change-Ref"
CHANGE_REF_MAX = 128
_CHANGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}$")
CHANGE_REF_RULE = (
    "1-128 characters: a letter or digit first, then letters, digits and . _ : / # -"
)


def contract_info(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """What ``GET /version`` reports under ``change_contract``.

    ``features`` only grows within one contract version, so callers check for
    the feature they need rather than for a restore-engine version.
    """
    features = ["change_ref", "idempotency_key", "dry_run"]
    from app import callbacks

    if callbacks.enabled(cfg):
        features.append("completion_callback")
    return {"version": CONTRACT_VERSION, "features": features}


def _bad_change_ref(message: str) -> HTTPException:
    return HTTPException(status_code=400, detail={"errors": {"change_ref": message}})


def validate_change_ref(value: Any) -> str:
    """Return the reference, stripped; '' when absent. Raises 400 when malformed."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _bad_change_ref(f"must be a string ({CHANGE_REF_RULE})")
    ref = value.strip()
    if not ref:
        return ""
    if not _CHANGE_REF_RE.match(ref):
        raise _bad_change_ref(f"invalid change_ref ({CHANGE_REF_RULE})")
    return ref


def change_ref_from(request: Request | None, body_value: Any) -> str:
    """The change reference for a start: the ``X-Change-Ref`` header wins over
    ``change_ref`` in the body. Both are optional."""
    header = request.headers.get(CHANGE_REF_HEADER) if request is not None else None
    if header is not None and header.strip():
        return validate_change_ref(header)
    return validate_change_ref(body_value)
