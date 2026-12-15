# Contributing

Thanks for improving restore-engine.

## Setup

```bash
cd restore-engine
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

Tests use `tests/fixtures/minimal_config.yaml` via `RESTORE_ENGINE_CONFIG` — no live PBS, PVE, or Redis required.

`scripts/ci-local.sh` runs the same checks as CI in `.venv-ci` (Python 3.12); add `--image` to build the image too. `scripts/release-local.sh` prepares a release (dry run by default).

## Layout

- `app/`: the code. `app/main.py` is the API and UI, `app/worker.py` the worker; they import each other as `from app import jobs` or `from app.jobs import ...`.
- `main.py`, `worker.py` at the root: entrypoints only (`uvicorn main:app`, `python worker.py`).
- `app/tables.py` and `app/migrations/versions/`: the SQL schema. Change a table only with a new migration (`0002_…`, `0003_…`).
- `requirements.txt`: exact pins. To upgrade, change the pin, run `scripts/ci-local.sh`, and commit both.

## Pull requests

- Keep changes focused; match existing style in surrounding code.
- Run `scripts/ci-local.sh` (or at least `pytest`) before opening a PR.
- **Do not** commit secrets, real IPs, or production hostnames in configs or docs. Use RFC5737 examples (`203.0.113.x`) or placeholders (`10.0.0.x`, `CHANGE_ME`).
- `config.yaml` and `config.docker.yaml` are gitignored — only update `config.docker.example.yaml` for template changes.

## Security

See [SECURITY.md](SECURITY.md) for responsible disclosure.

## License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).
