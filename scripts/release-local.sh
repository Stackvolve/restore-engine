#!/usr/bin/env bash
# Prepare and publish a release from this machine.
#
#   scripts/release-local.sh                dry run: checks, source archive, SHA256SUMS, SBOM, amd64 image build (no push)
#   scripts/release-local.sh --no-image     dry run without the (slow on arm64) image build
#   scripts/release-local.sh --publish      also tag, push the tag and create the GitHub release
#   scripts/release-local.sh --skip-checks  don't run scripts/ci-local.sh first
#
# The version comes from the VERSION file; the tag is v<VERSION>.
# The image is not pushed from here: publishing the GitHub release starts
# .github/workflows/publish-ghcr.yml, which builds and pushes
# ghcr.io/stackvolve/restore-engine:<version> and :latest.
# Before --publish:  gh auth login
set -euo pipefail

PUBLISH=0
BUILD_IMAGE=1
CHECKS=1
for arg in "$@"; do
  case "$arg" in
    --publish)     PUBLISH=1 ;;
    --no-image)    BUILD_IMAGE=0 ;;
    --skip-checks) CHECKS=0 ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
die() { echo "error: $*" >&2; exit 1; }
say() { echo; echo "==> $*"; }

VERSION="$(tr -d '[:space:]' < VERSION)"
[ -n "$VERSION" ] || die "VERSION file is empty"
TAG="v$VERSION"

REPO_FULL="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null || true)"
[ -n "$REPO_FULL" ] || die "can't read the GitHub repo; run 'gh auth login' first"
REPO_NAME="${REPO_FULL#*/}"
OUT="$ROOT/dist/release/$TAG"

# The Compose file must default to the image this release publishes.
grep -q "RESTORE_ENGINE_IMAGE_TAG:-$VERSION}" docker-compose.yml \
  || die "docker-compose.yml does not default RESTORE_ENGINE_IMAGE_TAG to $VERSION"

# --- preflight ----------------------------------------------------------------
if [ "$PUBLISH" = 1 ]; then
  [ -z "$(git status --porcelain --untracked-files=no)" ] || die "tracked files have uncommitted changes"
  git fetch -q origin --tags
  if git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
    [ "$(git rev-parse "$TAG^{commit}")" = "$(git rev-parse HEAD)" ] || die "tag $TAG already exists on another commit"
  fi
  if gh release view "$TAG" >/dev/null 2>&1; then
    die "GitHub release $TAG already exists"
  fi
  if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main 2>/dev/null)" ]; then
    echo "warning: HEAD is not origin/main"
    read -r -p "Release $TAG from $(git rev-parse --short HEAD) anyway? [y/N] " ans
    [ "$ans" = y ] || [ "$ans" = Y ] || exit 1
  fi
fi

echo "Release $TAG of $REPO_FULL"
echo "  output: ${OUT#"$ROOT"/}"
echo "  mode:   $([ "$PUBLISH" = 1 ] && echo PUBLISH || echo dry run)"

if [ "$CHECKS" = 1 ]; then
  say "Running local CI checks"
  scripts/ci-local.sh
fi
export PATH="$ROOT/.venv-ci/bin:$PATH"

# --- archive, checksums, SBOM -------------------------------------------------
rm -rf "$OUT"; mkdir -p "$OUT"
REF=HEAD
if [ "$PUBLISH" = 1 ]; then
  git rev-parse -q --verify "refs/tags/$TAG" >/dev/null || git tag -a "$TAG" -m "Release $TAG"
  REF="$TAG"
fi
ARCHIVE="$REPO_NAME-$TAG.tar.gz"
say "Source archive $ARCHIVE (from $REF)"
git archive --format=tar.gz --prefix="$REPO_NAME-$TAG/" -o "$OUT/$ARCHIVE" "$REF"
(cd "$OUT" && shasum -a 256 "$ARCHIVE" | tee SHA256SUMS)

say "CycloneDX SBOM"
python -c 'import cyclonedx_py' 2>/dev/null || pip install -q 'cyclonedx-bom==5.1.1'
cyclonedx-py requirements requirements.txt -o "$OUT/sbom.cdx.json" --of JSON

# --- image (local build only; CI publishes) -----------------------------------
if [ "$BUILD_IMAGE" = 1 ]; then
  say "Building linux/amd64 image (not pushed)"
  docker buildx build --platform linux/amd64 --load \
    --build-arg "RESTORE_ENGINE_VERSION=$VERSION" \
    --build-arg "RESTORE_ENGINE_GIT_REVISION=$(git rev-parse --short "$REF^{commit}")" \
    -t "restore-engine-release:$VERSION" .
fi

if [ "$PUBLISH" = 0 ]; then
  say "Dry run done. Artifacts are in ${OUT#"$ROOT"/}. Nothing was tagged or pushed."
  exit 0
fi

# --- tag + GitHub release -------------------------------------------------------
say "Pushing tag $TAG"
git push origin "refs/tags/$TAG"

say "Creating GitHub release $TAG"
gh release create "$TAG" --verify-tag --generate-notes \
  "$OUT/$ARCHIVE" "$OUT/SHA256SUMS" "$OUT/sbom.cdx.json"
say "Released $TAG. publish-ghcr.yml now builds and pushes the image: gh run list --workflow publish-ghcr.yml"
