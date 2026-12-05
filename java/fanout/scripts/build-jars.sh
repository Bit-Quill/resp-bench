#!/usr/bin/env bash
# Build one fan-out harness jar per client and version (only that client on the classpath).
#   JARS="client:version:name ..."  (default: the versions below)   OUT=<dir> (default: jars)
# Example: JARS="glide:2.6.0:glide-2.6.0 lettuce:7.9.0.RELEASE:lettuce-7.9.0" scripts/build-jars.sh
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${OUT:-jars}
mkdir -p "$OUT"
JARS=${JARS:-"glide:v2.7.0-rc1:glide-2.7.0-rc1 glide:2.6.0:glide-2.6.0 glide:2.5.3:glide-2.5.3 lettuce:7.9.0.RELEASE:lettuce-7.9.0 jedis:8.1.0:jedis-8.1.0 redisson:4.8.0:redisson-4.8.0"}
for spec in $JARS; do
  IFS=: read -r client version name <<< "$spec"
  echo "== $name ($client $version)"
  mvn -q -B -Dclient="$client" -Dclient.version="$version" clean package
  cp target/fanout.jar "$OUT/$name.jar"
done
sha1sum "$OUT"/*.jar
