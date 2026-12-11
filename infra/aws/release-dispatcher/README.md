# Release dispatcher

A private Lambda that launches resp-bench for a published `valkey-glide-rb` RC. It creates one stack from [`benchmark.yaml`](../benchmark.yaml) per RC, run mode and attempt, with the same parameters `bench-aws.sh deploy` passes, and returns without waiting. The instance clones `RespBenchRef`, provisions, signals readiness, runs the matrix, uploads results and terminates itself, exactly as in a manual run.

Invocation is IAM-authenticated through the `live` alias. There is no function URL.

## Run modes

| Mode | Matrix | Instance | Runtime cap |
| --- | --- | --- | --- |
| `performance-smoke` | `ruby-glide-version-smoke` | `m5.large` | 60 min |
| `performance` | `perf-ruby` | `c5.metal` | 180 min |

## Operations

```bash
aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out --payload '{
    "operation": "dispatch",
    "rc_tag": "v1.2.0-rc1",
    "commit_sha": "<40-hex release commit>",
    "gem_version": "1.2.0.pre.rc1",
    "mode": "performance-smoke"
  }' out.json

aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"operation": "status", "request_id": "<request_id>"}' out.json
```

- `dispatch` returns `{request_id, state}`. A repeated dispatch for the same RC and mode returns the existing request with `"existing": true` and creates no stack. Pass `"attempt": 2` (and so on) to retry with a new stack.
- `status` returns one of:

| State | Meaning |
| --- | --- |
| `DISPATCHED` | Stack creation accepted |
| `PROVISIONING` | Stack is creating; instance is provisioning |
| `STARTED` | Readiness gate passed (`CREATE_COMPLETE`); the matrix is running |
| `COMPLETED` | `run-metadata.json` reports `succeeded` |
| `FAILED` | `failure_stage` is `provisioning` (rollback), `benchmark` (`failed`/`aborted`), or `stack_missing` |
| `DISPATCH_FAILED` | `CreateStack` was rejected |

Validation errors return `{"error": "..."}`.

## Private activity record

`s3://<bucket>/dispatcher/requests/<request_id>.json` maps the request to its RC, commit, gem, mode, attempt, job ID, stack name and results prefix. Use it to find the report (`<results_prefix>/report.html`) and the stack to clean up.

## Deploy

```bash
infra/aws/release-dispatcher/deploy.sh --ref <sha>      # pinned revision
infra/aws/release-dispatcher/deploy.sh                  # origin/main
```

The script deploys from a temporary worktree of the given revision with the caller's AWS session. The Lambda bundles `benchmark.yaml` from that same revision.

## Cleanup

Each instance terminates itself. Delete each stack shell afterwards with the [stack cleanup procedure](../../README.md). Stacks created by the dispatcher use its CloudFormation service role, so deletion works with any principal allowed to delete the stack.

## Tests

```bash
pip install -r infra/aws/release-dispatcher/requirements-dev.txt
pytest infra/aws/release-dispatcher/tests
cfn-lint infra/aws/release-dispatcher/template.yaml   # W3002 is expected: the template is packaged
```
