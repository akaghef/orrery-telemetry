#!/usr/bin/env bash
# Build the real Herdr release plus the terminal contract used by ORRERY.
set -euo pipefail

if [[ $# != 1 || "$1" != /* || -e "$1" || -L "$1" ]]; then
  printf 'Usage: %s <absolute path for a new Herdr executable>\n' "$0" >&2
  exit 2
fi
destination="$1"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
patch="$root/vendor/herdr/orrery-terminal-contract.patch"
revision=2ecf19a92fc3a7fff75b6ce3655ef04f4625ec01
zig="${ZIG:-zig}"
if [[ "$("$zig" version)" != 0.16.0 ]]; then
  printf 'Building Herdr requires Zig 0.16.0. Set ZIG to its executable path.\n' >&2
  exit 2
fi
if [[ ! -r "$patch" ]]; then
  printf 'Missing the ORRERY terminal contract patch: %s\n' "$patch" >&2
  exit 2
fi

build="$(mktemp -d "${TMPDIR:-/tmp}/orrery-herdr-build.XXXXXX")"
trap 'rm -rf -- "$build"' EXIT
git clone --depth 1 --branch v0.9.5 https://github.com/herdrdev/herdr.git "$build/source"
if [[ "$(git -C "$build/source" rev-parse HEAD)" != "$revision" ]]; then
  printf 'Herdr release tag did not match the pinned source commit.\n' >&2
  exit 2
fi
git -C "$build/source" apply --check "$patch"
git -C "$build/source" apply "$patch"
(
  cd "$build/source"
  CARGO_TARGET_DIR="$build/target" ZIG="$zig" cargo build --release --locked --bin herdr
)
candidate="$build/target/release/herdr"
python3 "$root/scripts/lib/herdr_dependency.py" "$candidate"
python3 - "$candidate" "$destination" <<'PY'
from pathlib import Path
import os
import shutil
import sys
import tempfile

candidate, destination = map(Path, sys.argv[1:])
destination.parent.mkdir(parents=True, exist_ok=True)
with tempfile.NamedTemporaryFile(prefix=".herdr-", dir=destination.parent) as provisional:
    with candidate.open("rb") as source:
        shutil.copyfileobj(source, provisional)
    provisional.flush()
    os.fchmod(provisional.fileno(), 0o755)
    os.fsync(provisional.fileno())
    # Link the complete build without replacing an existing destination.
    os.link(provisional.name, destination)
PY
printf '%s\n' "$destination"
