#!/usr/bin/env bash
# Deploy the resp-bench release dispatcher from a git revision.
#
# Usage:
#   infra/aws/release-dispatcher/deploy.sh [--ref <git-ref>] [--resp-bench-ref <branch|tag>]
#       [--bucket <name>] [--stack-name <name>] [--invoker-principal <role-arn>] [--dry-run]
#
#   --ref                dispatcher revision to deploy (default: origin/main)
#   --resp-bench-ref     branch or tag benchmark instances clone (default: main)
#   --bucket             existing private results bucket (default: valkey-glide-resp-bench)
#   --stack-name         dispatcher stack (default: resp-bench-release-dispatcher)
#   --invoker-principal  optional role ARN granted invoke on the `live` alias
#   --dry-run            make no AWS calls; print the resolved revision and commands
#
# Uses the AWS credentials of the caller's current session. It never reads or
# writes credentials.
set -euo pipefail

readonly REGION="us-east-1"
REPO_ROOT="$(git -C "$(dirname "${BASH_SOURCE[0]}")" rev-parse --show-toplevel)"
readonly REPO_ROOT

REF="origin/main"
RESP_BENCH_REF="main"
BUCKET="valkey-glide-resp-bench"
STACK_NAME="resp-bench-release-dispatcher"
INVOKER_PRINCIPAL=""
DRY_RUN=0
WORKTREE_DIR=""
PACKAGE_CMD=()
DEPLOY_CMD=()

die() { printf 'deploy: %s\n' "$*" >&2; exit 1; }
usage() { awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "${BASH_SOURCE[0]}"; }
require_value() { [ "$2" -ge 2 ] || die "$1 requires a value"; }

cleanup() {
  [ -n "${WORKTREE_DIR}" ] || return 0
  git -C "${REPO_ROOT}" worktree remove --force "${WORKTREE_DIR}" >/dev/null 2>&1 || true
  rmdir "$(dirname "${WORKTREE_DIR}")" 2>/dev/null || true
}
trap cleanup EXIT

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --ref)               require_value "$1" "$#"; REF="$2"; shift 2 ;;
      --resp-bench-ref)    require_value "$1" "$#"; RESP_BENCH_REF="$2"; shift 2 ;;
      --bucket)            require_value "$1" "$#"; BUCKET="$2"; shift 2 ;;
      --stack-name)        require_value "$1" "$#"; STACK_NAME="$2"; shift 2 ;;
      --invoker-principal) require_value "$1" "$#"; INVOKER_PRINCIPAL="$2"; shift 2 ;;
      --dry-run)           DRY_RUN=1; shift ;;
      -h|--help)           usage; exit 0 ;;
      *) die "unknown flag: $1" ;;
    esac
  done
}

# Check out the revision in a throwaway worktree and assemble the Lambda code
# (handler + the benchmark template it launches) from that same revision.
prepare_build() {
  local revision="$1"
  WORKTREE_DIR="$(mktemp -d)/dispatcher"
  git -C "${REPO_ROOT}" worktree add --detach "${WORKTREE_DIR}" "${revision}" >/dev/null
  local dispatcher_dir="${WORKTREE_DIR}/infra/aws/release-dispatcher"
  mkdir -p "${dispatcher_dir}/build"
  cp "${dispatcher_dir}/handler.py" "${WORKTREE_DIR}/infra/aws/benchmark.yaml" "${dispatcher_dir}/build/"
}

# build_commands <dispatcher-dir> <revision> — sets PACKAGE_CMD and DEPLOY_CMD.
build_commands() {
  local dispatcher_dir="$1" revision="$2"
  PACKAGE_CMD=(
    aws cloudformation package --region "${REGION}"
    --template-file "${dispatcher_dir}/template.yaml"
    --s3-bucket "${BUCKET}" --s3-prefix dispatcher/artifacts
    --output-template-file "${dispatcher_dir}/packaged.yaml"
  )
  DEPLOY_CMD=(
    aws cloudformation deploy --region "${REGION}"
    --stack-name "${STACK_NAME}"
    --template-file "${dispatcher_dir}/packaged.yaml"
    --capabilities CAPABILITY_IAM
    --no-fail-on-empty-changeset
    --tags Project=resp-bench
    --parameter-overrides
      "ResultsBucket=${BUCKET}"
      "RespBenchRef=${RESP_BENCH_REF}"
      "ImplementationRevision=${revision}"
      "InvokerPrincipalArn=${INVOKER_PRINCIPAL}"
  )
}

main() {
  parse_args "$@"
  git -C "${REPO_ROOT}" fetch --quiet origin
  local revision
  revision="$(git -C "${REPO_ROOT}" rev-parse --verify --quiet "${REF}^{commit}")" || die "unknown ref: ${REF}"
  echo "Dispatcher revision: ${revision} (${REF})"
  echo "Benchmark ref:       ${RESP_BENCH_REF}"

  if [ "${DRY_RUN}" -eq 1 ]; then
    build_commands "<worktree>/infra/aws/release-dispatcher" "${revision}"
    printf '  %q' "${PACKAGE_CMD[@]}"; echo
    printf '  %q' "${DEPLOY_CMD[@]}"; echo
    return 0
  fi

  prepare_build "${revision}"
  build_commands "${WORKTREE_DIR}/infra/aws/release-dispatcher" "${revision}"
  "${PACKAGE_CMD[@]}"
  "${DEPLOY_CMD[@]}"
  aws cloudformation describe-stacks --region "${REGION}" --stack-name "${STACK_NAME}" \
    --query "Stacks[0].Outputs" --output table
}

main "$@"
