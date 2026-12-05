#!/usr/bin/env bash
# Run a matrix file, one java process per line, pinned to a CPU set (an emulated pod).
# Line format: label|jar name (in $JARS_DIR, no .jar)|env assignments|harness args
# Env: HOSTS (seed host:port list, required), CPUS (default 0-7), XMX (default 12g), JARS_DIR (default jars),
#      RESULTS (default results), EXTRA (args appended to every line, e.g. "--tls --standalone"),
#      POST (optional command run after each line with the log path as its last argument).
# A line whose log already holds a RESULT line is skipped, so an interrupted matrix can be resumed.
set -u
: "${HOSTS:?set HOSTS=host:port[,host:port...]}"
CPUS=${CPUS:-0-7}
XMX=${XMX:-12g}
JARS_DIR=${JARS_DIR:-jars}
RESULTS=${RESULTS:-results}
EXTRA=${EXTRA:-}
n=$(echo "$CPUS" | awk -F- '{print $2-$1+1}')
mkdir -p "$RESULTS"
while IFS='|' read -r label jar envs args; do
  [[ -z "$label" || "$label" == \#* ]] && continue
  log="$RESULTS/$label.log"
  if [ -f "$log" ] && grep -q '^RESULT' "$log"; then echo "=== $label done, skip"; continue; fi
  echo "=== $label $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  # shellcheck disable=SC2086
  env $envs taskset -c "$CPUS" java -XX:ActiveProcessorCount="$n" -Xmx"$XMX" -Xms2g -jar "$JARS_DIR/$jar.jar" \
    --label="$label" --hosts="$HOSTS" $args $EXTRA > "$log" 2>&1 < /dev/null
  echo "EXIT=$?" >> "$log"
  grep -E '^(RESULT|ERRORS|probe)' "$log" | cut -c1-300
  if [ -n "${POST:-}" ]; then $POST "$log" || echo "POST_FAIL $label"; fi
done < "$1"
echo EXIT=0
