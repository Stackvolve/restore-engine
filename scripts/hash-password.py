#!/usr/bin/env python3
"""Print an scrypt hash for ui.password_hash.

Usage, from the repo root (Python 3 standard library only) or in the API container::

    python scripts/hash-password.py
    docker compose exec api python scripts/hash-password.py

Then put the output in config.yaml as ``ui.password_hash`` and remove
``ui.password``. The password is read without echo and never printed.
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.login_security import hash_password  # noqa: E402


def main() -> int:
    first = getpass.getpass("New dashboard password: ")
    if len(first) < 12:
        print("Use at least 12 characters.", file=sys.stderr)
        return 1
    if getpass.getpass("Repeat password: ") != first:
        print("Passwords do not match.", file=sys.stderr)
        return 1
    print(hash_password(first))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
