#!/usr/bin/env bash
# Build go/cmd/cluster-workloads against one published GLIDE Go release, with the
# valkey-go and go-redis versions pinned in go/go.mod. The checked-in go.mod is not
# changed: the build runs in a temporary copy of go/.
#
# Usage: go/scripts/build-cluster-workloads.sh [GLIDE_VERSION] [OUT]
#   GLIDE_VERSION  module version of github.com/valkey-io/valkey-glide/go/v2
#                  (default: the version in go/go.mod)
#   OUT            output binary (default: go/bin/cluster-workloads-<GLIDE_VERSION>)
#
# Notes
# - GLIDE Go before 2.6 has no WithInflightRequestsLimit; those builds use the
#   glide25 build tag, and -inflight is rejected at run time.
# - Some published GLIDE archives (for example v2.5.3) carry LLVM bitcode sections
#   (.llvmbc/.llvmcmd) that newer Go linkers refuse. When present, the build copies
#   the module, removes only those two sections with objcopy (machine code is
#   unchanged) and points a replace directive at the copy.
set -euo pipefail
HERE=$(cd "$(dirname "$0")/.." && pwd)
MOD=github.com/valkey-io/valkey-glide/go/v2
VER=${1:-$(cd "$HERE" && go list -m -f '{{.Version}}' $MOD)}
OUT=${2:-$HERE/bin/cluster-workloads-$VER}
case "$OUT" in /*) ;; *) OUT=$PWD/$OUT ;; esac
mkdir -p "$(dirname "$OUT")"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir "$TMP/src"
tar -C "$HERE" --exclude=./bin -cf - . | tar -C "$TMP/src" -xf -
cd "$TMP/src"

# go get would load the packages, which fails on an archive with bitcode sections, so
# pin with go mod edit and read the module directory and checksum from go mod download.
go mod edit -require="$MOD@$VER"
DJ=$(go mod download -json "$MOD@$VER")
DIR=$(echo "$DJ" | sed -n 's/^\t"Dir": "\(.*\)",$/\1/p')
SUMLINE="$MOD $VER $(echo "$DJ" | sed -n 's/^\t"Sum": "\(.*\)",$/\1/p')"
[ -d "$DIR" ] || { echo "module $MOD@$VER not found" >&2; exit 1; }
case "$(uname -m)" in
  x86_64) TRIPLE=x86_64-unknown-linux-gnu ;;
  aarch64 | arm64) TRIPLE=aarch64-unknown-linux-gnu ;;
  *) TRIPLE= ;;
esac
LIB=rustbin/$TRIPLE/libglide_ffi.a
NBC=0
if [ "$(uname -s)" = Linux ] && [ -n "$TRIPLE" ] && command -v readelf >/dev/null; then
  NBC=$(readelf -S "$DIR/$LIB" 2>/dev/null | grep -c '\.llvmbc' || true)
fi
if [ "$NBC" -gt 0 ]; then
  cp -r "$DIR" "$TMP/glide"
  chmod -R u+w "$TMP/glide"
  objcopy -R .llvmbc -R .llvmcmd "$TMP/glide/$LIB"
  go mod edit -replace="$MOD=$TMP/glide"
  echo "note: removed .llvmbc/.llvmcmd from $LIB of $MOD@$VER"
fi
go mod tidy

TAGS=
case "$VER" in v2.[0-5].*) TAGS=glide25 ;; esac
go vet -tags "$TAGS" ./cmd/cluster-workloads
go build -tags "$TAGS" -ldflags "-X main.glideVersion=$VER" -o "$OUT" ./cmd/cluster-workloads

# Record the exact module versions and checksums next to the binary.
{
  echo "glide_version $VER tags=${TAGS:-none} $(go version)"
  echo "$SUMLINE"
  grep -E "^(github.com/valkey-io/valkey-go|github.com/redis/go-redis/v9) " go.sum | grep -v '/go.mod '
} > "$OUT.versions"
cat "$OUT.versions"
