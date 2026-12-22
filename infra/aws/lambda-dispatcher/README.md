# Release dispatcher

A private Lambda that launches a resp-bench run for an exact published GLIDE client version. Every dispatch creates a new stack from [`benchmark.yaml`](../benchmark.yaml) and returns without waiting. The instance clones `RespBenchRef`, provisions, signals readiness, runs the matrix, uploads results and terminates itself, exactly as in a manual run.

Invocation is IAM-authenticated through the `live` alias. There is no function URL.

## Run modes

| Mode | Workload | Instance | Runtime cap |
| --- | --- | --- | --- |
| `smoke` | 10 seconds each at 1 and 4 connections | `m5.large` | 60 min |
| `performance` | Three 1-million-request runs each at 1, 4, 8, and 16 connections | `c5.metal` | 180 min |
| `stability` | 12 hours at 8 connections with RSS sampled every 5 seconds | `m5.2xlarge` | 780 min |

Ruby performance runs also benchmark `redis-rb` as a baseline.

## Operations

```bash
aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"operation": "dispatch", "client": "python", "client_version": "2.7.0rc2", "mode": "smoke"}' out.json

aws lambda invoke --region us-east-1 --function-name <alias-arn> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"operation": "status", "run_id": "<run_id>"}' out.json
```

Use these fields for `dispatch`.

| Field | Required | Meaning |
| --- | --- | --- |
| `client` | yes | `ruby`, `go`, `java`, `node`, `python` (async), `csharp`, or `php` |
| `client_version` | yes | Exact published package version, including the registry's RC spelling |
| `mode` | yes | A run mode from the table above |
| `prefix` | no | Up to 20 lowercase letters, digits or hyphens, added to the run ID |

| Client | Release example | RC example |
| --- | --- | --- |
| Ruby | `1.2.0` | `1.2.0.pre.rc1` |
| Go | `v2.7.0` | `v2.7.0-rc2` |
| Java, Node.js | `2.7.0` | `2.7.0-rc2` |
| Python | `2.7.0` | `2.7.0rc2` |
| C#, PHP | `1.3.0` | `1.3.0-rc2` |

Existing Ruby callers can continue sending `gem_version` by itself in place of `client` and `client_version`. New Ruby callers can send `"client": "ruby", "client_version": "1.2.0.pre.rc1"`.

Each dispatch starts a new run with the ID `<client>-[prefix-]<mode>-YYYYMMDD-HHMMSS-<6 random>` and returns `{run_id, state, results_prefix}`. The stack is `resp-bench-<run_id>`. Results go under `runs/<client>/<X.Y.Z>/release/<run_id>/` or `runs/<client>/<X.Y.Z>/rc/<X.Y.Z>-rcN/<run_id>/`.

The `status` response uses the same fields.

| State | Meaning |
| --- | --- |
| `DISPATCHED` | Stack creation accepted |
| `PROVISIONING` | CloudFormation is provisioning the instance. |
| `STARTED` | Readiness gate passed (`CREATE_COMPLETE`); the matrix is running |
| `COMPLETED` | `run-metadata.json` reports success and the installed version matches the requested version. |
| `FAILED` | `failure_stage` is `provisioning` (rollback), `benchmark` (`failed`/`aborted`), `version` (missing or mismatched version metadata), or `stack_missing` |
| `DISPATCH_FAILED` | `CreateStack` was rejected |

Validation errors return `{"error": "..."}`.

## Run record

`s3://<bucket>/dispatcher/runs/<run_id>.json` records each run's client and package version, mode, stack name, results prefix, resp-bench ref and dispatch time. `status` uses it to find results after the stack shell is deleted.

## Deploy

```bash
infra/aws/lambda-dispatcher/deploy.sh --ref <sha>      # pinned revision
infra/aws/lambda-dispatcher/deploy.sh                  # origin/main
```

The script deploys the dispatcher and `benchmark.yaml` from the same revision using the caller's AWS session. Use `--resp-bench-ref <branch-or-tag>` if instances should clone a ref other than `main`. Use `--stack-name <name>` for a separate test stack.

## GitHub Actions role

[`github-role.yaml`](github-role.yaml) creates an OIDC role (default name `ValkeyGlideRespBench`) whose only permission is `lambda:InvokeFunction` on the `live` alias. By default, `GitHubSubjects` lets workflows in `valkey-io/valkey-glide-ruby` assume the role from `main`, `release-*` branches, and `v*` tags.

```bash
aws cloudformation deploy --region us-east-1 --stack-name resp-bench-dispatcher-github-role \
  --template-file infra/aws/lambda-dispatcher/github-role.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides DispatcherAliasArn=<alias-arn> \
    "GitHubSubjects=repo:valkey-io/valkey-glide-ruby:ref:refs/tags/v*,repo:valkey-io/valkey-glide-ruby:ref:refs/heads/release-*,repo:valkey-io/valkey-glide-ruby:ref:refs/heads/main"
```

## Cleanup

Each instance terminates itself. Delete each stack shell afterwards with the [stack cleanup procedure](../../README.md). Stacks created by the dispatcher use its CloudFormation service role, so deletion works with any principal allowed to delete the stack.

## Tests

```bash
pip install -r infra/aws/lambda-dispatcher/requirements-dev.txt
pytest infra/aws/lambda-dispatcher/tests
cfn-lint infra/aws/lambda-dispatcher/template.yaml   # W3002 is expected: the template is packaged
```
