# Release dispatcher

A private Lambda that launches a resp-bench run for a published `valkey-glide-rb` version. Every dispatch creates a new stack from [`benchmark.yaml`](../benchmark.yaml) with the same parameters `bench-aws.sh deploy` passes, and returns without waiting. The instance clones `RespBenchRef`, provisions, signals readiness, runs the matrix, uploads results and terminates itself, exactly as in a manual run.

Invocation is IAM-authenticated through the `live` alias. There is no function URL.

## Run modes

| Mode | Matrix | Instance | Runtime cap |
| --- | --- | --- | --- |
| `smoke` | `ruby-glide-version-smoke` | `m5.large` | 60 min |
| `performance` | `perf-ruby` | `c5.metal` | 180 min |
| `stability` | `soak-ruby` (12-hour memory soak) | `m5.2xlarge` | 780 min |

## Operations

```bash
aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"operation": "dispatch", "gem_version": "1.2.0.pre.rc1", "mode": "smoke"}' out.json

aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"operation": "status", "run_id": "<run_id>"}' out.json
```

`dispatch` takes these fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `gem_version` | yes | Exact published RubyGems version, `X.Y.Z` or `X.Y.Z.pre.rcN` |
| `mode` | yes | A run mode from the table above |
| `prefix` | no | Up to 20 lowercase letters, digits or hyphens, added to the run ID |

Each dispatch starts a new run with the ID `ruby-[prefix-]<mode>-YYYYMMDD-HHMMSS-<6 random>`, and returns `{run_id, state, results_prefix}`. The stack is `resp-bench-<run_id>`, and results land under `results_prefix` in the bucket, using the same version layout as `bench-aws.sh`.

`status` returns the same fields with one of these states:

| State | Meaning |
| --- | --- |
| `DISPATCHED` | Stack creation accepted |
| `PROVISIONING` | Stack is creating; instance is provisioning |
| `STARTED` | Readiness gate passed (`CREATE_COMPLETE`); the matrix is running |
| `COMPLETED` | `run-metadata.json` reports `succeeded` |
| `FAILED` | `failure_stage` is `provisioning` (rollback), `benchmark` (`failed`/`aborted`), or `stack_missing` |
| `DISPATCH_FAILED` | `CreateStack` was rejected |

Validation errors return `{"error": "..."}`.

## Run record

`s3://<bucket>/dispatcher/runs/<run_id>.json` records each run's gem version, mode, stack name, results prefix, resp-bench ref and dispatch time. `status` uses it to find results after the stack shell is deleted.

## Deploy

```bash
infra/aws/release-dispatcher/deploy.sh --ref <sha>      # pinned revision
infra/aws/release-dispatcher/deploy.sh                  # origin/main
```

The script deploys from a temporary worktree of the given revision with the caller's AWS session. The Lambda bundles `benchmark.yaml` from that same revision.

## GitHub Actions role

[`github-role.yaml`](github-role.yaml) creates an OIDC role (default name `ValkeyGlideRespBench`) whose only permission is `lambda:InvokeFunction` on the `live` alias. By default, `GitHubSubjects` lets workflows in `valkey-io/valkey-glide-ruby` assume the role from `main`, `release-*` branches, and `v*` tags.

```bash
aws cloudformation deploy --region us-east-1 --stack-name resp-bench-dispatcher-github-role \
  --template-file infra/aws/release-dispatcher/github-role.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides DispatcherAliasArn=<alias-arn> \
    "GitHubSubjects=repo:valkey-io/valkey-glide-ruby:ref:refs/tags/v*,repo:valkey-io/valkey-glide-ruby:ref:refs/heads/release-*,repo:valkey-io/valkey-glide-ruby:ref:refs/heads/main"
```

## Cleanup

Each instance terminates itself. Delete each stack shell afterwards with the [stack cleanup procedure](../../README.md). Stacks created by the dispatcher use its CloudFormation service role, so deletion works with any principal allowed to delete the stack.

## Tests

```bash
pip install -r infra/aws/release-dispatcher/requirements-dev.txt
pytest infra/aws/release-dispatcher/tests
cfn-lint infra/aws/release-dispatcher/template.yaml   # W3002 is expected: the template is packaged
```
