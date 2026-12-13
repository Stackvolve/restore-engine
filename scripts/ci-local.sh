#!/usr/bin/env bash
# Run the same checks as .github/workflows/ci.yml on this machine.
#
#   scripts/ci-local.sh           pytest + pip-audit (advisory, as in CI)
#   scripts/ci-local.sh --image   also build the image
#   scripts/ci-local.sh --image --amd64   build the image for linux/amd64 like the release (slow on arm64)
#
# Checks run in .venv-ci with Python 3.12 (same as CI). Override with CI_PYTHON=/path/to/python.
set -uo pipefail

IMAGE=0
PLATFORM=""
for arg in "$@"; do
  case "$arg" in
    --image) IMAGE=1 ;;
    --amd64) PLATFORM="linux/amd64" ;;
    -h|--help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

ROOT="$(git rev-parse --show-toplevel)" || exit 2
cd "$ROOT" || exit 2

if [ -t 1 ]; then B=$'\033[1m'; R=$'\033[31m'; G=$'\033[32m'; Y=$'\033[33m'; N=$'\033[0m'; else B= R= G= Y= N=; fi

# Tool pin: keep in step with .github/workflows/ci.yml
PIP_AUDIT_PIN='pip-audit==2.9.0'

# --- Python 3.12 venv -------------------------------------------------------
PY="${CI_PYTHON:-python3.12}"
VENV="$ROOT/.venv-ci"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "${R}Python 3.12 not found ($PY). Install it or set CI_PYTHON.${N}" >&2
  exit 2
fi
STAMP="$(cat requirements.txt requirements-dev.txt; echo "$PIP_AUDIT_PIN"; "$PY" -V)"
STAMP="$(printf '%s' "$STAMP" | shasum -a 256 | cut -d' ' -f1)"
if [ ! -x "$VENV/bin/python" ] || [ "$(cat "$VENV/.stamp" 2>/dev/null)" != "$STAMP" ]; then
  echo "${B}==> Preparing $VENV ($("$PY" -V))${N}"
  rm -rf "$VENV"
  "$PY" -m venv "$VENV" || exit 2
  "$VENV/bin/pip" install -q --upgrade pip || exit 2
  "$VENV/bin/pip" install -q -r requirements-dev.txt "$PIP_AUDIT_PIN" || exit 2
  echo "$STAMP" > "$VENV/.stamp"
fi
export PATH="$VENV/bin:$PATH"

# --- step runner ------------------------------------------------------------
FAILED=()
PASSED=()
WARNED=()
step() {
  local name="$1"; shift
  echo
  echo "${B}==> $name${N}"
  if "$@"; then
    PASSED+=("$name")
  else
    echo "${R}FAILED: $name${N}"
    FAILED+=("$name")
  fi
}
# Like CI's continue-on-error: reported, never fails the run.
advisory() {
  local name="$1"; shift
  echo
  echo "${B}==> $name (advisory)${N}"
  if "$@"; then
    PASSED+=("$name")
  else
    echo "${Y}WARNING: $name reported problems${N}"
    WARNED+=("$name")
  fi
}

# --- checks (same commands as the workflow) ---------------------------------
step "pytest" pytest --tb=short -q
advisory "pip-audit (dependency CVEs)" pip-audit -r requirements.txt --progress-spinner off

if [ "$IMAGE" = 1 ]; then
  build_args=(build -t restore-engine-ci:local .)
  [ -n "$PLATFORM" ] && build_args=(buildx build --platform "$PLATFORM" --load -t restore-engine-ci:local .)
  step "docker build ${PLATFORM:-native}" docker "${build_args[@]}"
  # The example config is refused on purpose (placeholder secrets), so use the test fixture.
  step "image entrypoints (main:app answers /version, worker imports)" \
    docker run --rm --entrypoint python \
      -v "$ROOT/tests/fixtures/minimal_config.yaml:/fixture.yaml:ro" -e RESTORE_ENGINE_CONFIG=/fixture.yaml \
      restore-engine-ci:local -c 'from fastapi.testclient import TestClient; import main, worker; r = TestClient(main.app).get("/version"); print(r.status_code, r.json()); assert r.status_code == 200'
fi

# --- summary ----------------------------------------------------------------
echo
echo "${B}==> Summary${N}"
for s in "${PASSED[@]+"${PASSED[@]}"}"; do echo "  ${G}ok${N}    $s"; done
for s in "${WARNED[@]+"${WARNED[@]}"}"; do echo "  ${Y}warn${N}  $s"; done
for s in "${FAILED[@]+"${FAILED[@]}"}"; do echo "  ${R}FAIL${N}  $s"; done
if [ "${#FAILED[@]}" -gt 0 ]; then
  echo "${R}${#FAILED[@]} check(s) failed.${N}"
  exit 1
fi
echo "${G}All checks passed.${N}"
exit 0
