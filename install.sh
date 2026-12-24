#!/usr/bin/env bash
# OmniKeep for Muse v0.1 — Auditable, SHA-256 Pinned Installer (Zero Daemon, Zero Docker)
set -euo pipefail

VERSION="0.1.0"
REPO="b40609/omnikeep-muse"
# Replace with exact GitHub Release asset SHA-256 on tag v0.1.0
EXPECTED_SHA256="${OMNIKEEP_SHA256:-3d08ca4c46099c64acc10115d80b194a9c7c0da24dbb7c1d80a156aac6faf4e4}"
INSTALL_ROOT="${OMNIKEEP_HOME:-$HOME/.omnikeep}"
BIN_DIR="$INSTALL_ROOT/bin"
LOCAL_BIN_DIR="$HOME/.local/bin"
SRC_DIR="$INSTALL_ROOT/app"
SKILL_DIR="${MUSE_SKILLS_DIR:-$HOME/workspace/custom-skills}/omnikeep"

echo "==> Installing OmniKeep for Muse v${VERSION} into ${INSTALL_ROOT}"
command -v python3 >/dev/null 2>&1 || { echo "Error: python3 (>=3.11) is required."; exit 1; }

python3 - <<'PY'
import sys, sqlite3
assert sys.version_info >= (3, 11), f"Python 3.11+ required, found {sys.version}"
print(f"    Python {sys.version.split()[0]} | SQLite {sqlite3.sqlite_version} OK")
PY

mkdir -p "$BIN_DIR" "$LOCAL_BIN_DIR" "$INSTALL_ROOT/data" "$INSTALL_ROOT/exports"

ASSET_NAME="omnikeep-muse-${VERSION}.tar.gz"
TARBALL_URL="https://github.com/${REPO}/releases/download/v${VERSION}/${ASSET_NAME}"
TMP_TAR="$(mktemp)"
trap 'rm -f "$TMP_TAR"' EXIT

echo "==> Downloading release asset ${TARBALL_URL}"
curl -fsSL "$TARBALL_URL" -o "$TMP_TAR"

ACTUAL_SHA256="$(python3 - "$TMP_TAR" <<'PY'
import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as f:
    for chunk in iter(lambda: f.read(65536), b""):
        h.update(chunk)
print(h.hexdigest())
PY
)"

if [[ "$EXPECTED_SHA256" == "3d08ca4c46099c64acc10115d80b194a9c7c0da24dbb7c1d80a156aac6faf4e4" ]]; then
  echo "ERROR: EXPECTED_SHA256 is still the placeholder; refusing to install unverified code."
  echo "  Downloaded release asset (${ASSET_NAME}) SHA-256: $ACTUAL_SHA256"
  echo "  Re-run with OMNIKEEP_SHA256=<expected> after verifying it out-of-band."
  exit 1
fi
if [[ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]]; then
  echo "ERROR: SHA-256 mismatch!"
  echo "  Expected: $EXPECTED_SHA256"
  echo "  Actual:   $ACTUAL_SHA256"
  exit 1
fi
echo "    SHA-256 verified: ${ACTUAL_SHA256}"

rm -rf "$SRC_DIR"
mkdir -p "$SRC_DIR"
tar -xzf "$TMP_TAR" -C "$SRC_DIR" --strip-components=1

# Create zero-dependency wrapper binary `~/.omnikeep/bin/ok` and symlink `~/.local/bin/ok`
cat > "$BIN_DIR/ok" <<EOF
#!/usr/bin/env bash
exec env PYTHONPATH="${SRC_DIR}/src" python3 -m omnikeep.cli "\$@"
EOF
chmod +x "$BIN_DIR/ok"
ln -sf "$BIN_DIR/ok" "$LOCAL_BIN_DIR/ok"

# Install Muse SKILL.md without touching AGENTS.md
mkdir -p "$SKILL_DIR"
cp "$SRC_DIR/skills/omnikeep/SKILL.md" "$SKILL_DIR/SKILL.md"

# Initialize DB & verify
"$BIN_DIR/ok" stats --json >/dev/null
echo "==> Done! CLI: ${BIN_DIR}/ok (linked to ${LOCAL_BIN_DIR}/ok) | Skill: ${SKILL_DIR}/SKILL.md"
echo "    Audit outbound traffic anytime: ${BIN_DIR}/ok audit-net"
