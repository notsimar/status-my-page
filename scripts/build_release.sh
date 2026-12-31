#!/usr/bin/env bash
# build_release.sh — Build a clean, deployable tar.gz of status-my-page.
#
# Produces: dist/status-my-page-<version>.tar.gz
#   containing only git-tracked files (no venv, logs, env files, QA output),
#   extracted into status-my-page/ so `tar -xzf ... && cd status-my-page &&
#   ./install.sh` just works.
#
# The version is taken from a tag that points exactly at HEAD; an untagged
# HEAD is refused rather than mislabelled with an older tag.
set -euo pipefail

cd "$(dirname "$0")/.."

# The version must come from a tag that points AT HEAD. Falling back to an
# older tag mislabels the build (tags stopped at v1.1.0 while 34 commits
# landed on main), so refuse an untagged HEAD instead (D8).
if ! git describe --tags --exact-match HEAD >/dev/null 2>&1; then
    echo "Error: HEAD is not tagged — refusing to build a mislabelled release." >&2
    echo "  Tag the commit first:  git tag -a vX.Y.Z -m 'Release X.Y.Z'" >&2
    exit 1
fi
VERSION=$(git describe --tags --exact-match HEAD)
NAME="status-my-page-${VERSION}"

OUT_DIR="dist"
TARBALL="$OUT_DIR/${NAME}.tar.gz"

echo "=== Building release: $NAME ==="

rm -rf "$OUT_DIR/$NAME"
mkdir -p "$OUT_DIR/$NAME"

# Copy exactly what git tracks — nothing untracked leaks in.
git archive --format=tar HEAD | tar -x -C "$OUT_DIR/$NAME"

mkdir -p "$OUT_DIR"
tar -czf "$TARBALL" -C "$OUT_DIR" "$NAME"
rm -rf "$OUT_DIR/$NAME"

SIZE=$(du -h "$TARBALL" | cut -f1)
FILES=$(tar -tzf "$TARBALL" | grep -vc '/$')

echo ""
echo "=== Release built ==="
echo "  $TARBALL ($SIZE, $FILES files)"
echo ""
echo "Deploy:"
echo "  scp $TARBALL user@host:"
echo "  ssh user@host 'tar xzf ${NAME}.tar.gz && cd $NAME && ./install.sh'"
