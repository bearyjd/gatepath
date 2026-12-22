#!/usr/bin/env bash
#
# prove-sysext-smoke-fails.sh — negative control for smoke-sysext.sh. Feeds it
# deliberately broken images and requires each run to fail at the expected
# stage, so a smoke test that has stopped checking anything turns CI red.
#
# Same warning as smoke-sysext.sh: throwaway CI runner only.
#
# Usage (as root): prove-sysext-smoke-fails.sh <good-image.raw>
set -euo pipefail

IMAGE="$(realpath "${1:?usage: prove-sysext-smoke-fails.sh <good-image.raw>}")"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# repack <name>: squash $work/<name> the way build-sysext.sh does.
repack() { mksquashfs "$work/$1" "$work/$1.raw" -all-root -noappend -no-xattrs -quiet; }
unpack() { unsquashfs -q -n -d "$work/$1" "$IMAGE" >/dev/null; }

# expect_failure <image> <stage-regex> <description>
expect_failure() {
  echo "=== negative control: $3"
  if "$SCRIPT_DIR/smoke-sysext.sh" "$1" >"$work/log" 2>&1; then
    cat "$work/log"
    echo "::error::smoke test PASSED on a broken image: $3" >&2
    exit 1
  fi
  cat "$work/log"
  grep -qE "^SMOKE FAILED at stage: ($2) " "$work/log" || {
    echo "::error::smoke test failed, but not at stage '$2': $3" >&2
    exit 1
  }
  echo "=== OK, failed as required: $3"
}

head -c 65536 /dev/urandom > "$work/corrupt.raw"
expect_failure "$work/corrupt.raw" "merge" "image is not a filesystem"

unpack wrong-arch
sed -i 's/^ARCHITECTURE=.*/ARCHITECTURE=arm64/' \
  "$work/wrong-arch/usr/lib/extension-release.d/extension-release.gatepath-netns-helper"
repack wrong-arch
expect_failure "$work/wrong-arch.raw" "merge|verify-merged" "image is for another architecture"

unpack dead-helper
printf '#!/bin/sh\necho "deliberately broken helper" >&2\nexit 1\n' \
  > "$work/dead-helper/usr/libexec/gatepath-netns-helper"
repack dead-helper
expect_failure "$work/dead-helper.raw" "activate" "helper exits instead of starting"
grep -q "deliberately broken helper" "$work/log" || {
  echo "::error::the failure output did not include the helper's journal" >&2
  exit 1
}

echo "sysext smoke test fails when it should"
