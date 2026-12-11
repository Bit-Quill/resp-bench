"""Unit tests for the release dispatcher, with AWS calls stubbed by botocore Stubber."""

import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler  # noqa: E402

BUCKET = "results-bucket"
ROLE_ARN = "arn:aws:iam::123456789012:role/benchmark-stack-role"
NOW = datetime(2026, 12, 11, 1, 2, 3, tzinfo=timezone.utc)
SMOKE_EVENT = {"operation": "dispatch", "gem_version": "1.2.0.pre.rc1", "mode": "performance-smoke"}
RUN_ID = "ruby-performance-smoke-20261211-010203-abc123"
STACK_NAME = f"resp-bench-{RUN_ID}"
RESULTS_PREFIX = f"runs/ruby/1.2.0/rc/1.2.0-rc1/{RUN_ID}"


@pytest.fixture
def clients():
    credentials = {"region_name": "us-east-1", "aws_access_key_id": "test", "aws_secret_access_key": "test"}
    cloudformation = boto3.client("cloudformation", **credentials)
    s3 = boto3.client("s3", **credentials)
    with Stubber(cloudformation) as cloudformation_stub, Stubber(s3) as s3_stub:
        yield cloudformation, s3, cloudformation_stub, s3_stub
        cloudformation_stub.assert_no_pending_responses()
        s3_stub.assert_no_pending_responses()


@pytest.fixture
def dispatcher(clients):
    cloudformation, s3, _, _ = clients
    config = handler.DispatcherConfig(
        results_bucket=BUCKET,
        resp_bench_ref="main",
        resp_bench_repo_url="https://github.com/Bit-Quill/resp-bench.git",
        cloudformation_role_arn=ROLE_ARN,
        template_body="{}",
    )
    return handler.Dispatcher(config, cloudformation, s3, clock=lambda: NOW)


def json_body(document):
    payload = json.dumps(document).encode("utf-8")
    return {"Body": StreamingBody(io.BytesIO(payload), len(payload))}


def record_document(**overrides):
    document = {
        "run_id": RUN_ID,
        "gem_version": "1.2.0.pre.rc1",
        "mode": "performance-smoke",
        "stack_name": STACK_NAME,
        "results_prefix": RESULTS_PREFIX,
        "resp_bench_ref": "main",
        "dispatched_at": "2026-12-11T01:02:03+00:00",
        "dispatch_state": "DISPATCHED",
    }
    return {**document, **overrides}


def record_read(s3_stub, document):
    expected = {"Bucket": BUCKET, "Key": f"dispatcher/runs/{RUN_ID}.json"}
    s3_stub.add_response("get_object", json_body(document), expected)


def record_written(s3_stub):
    s3_stub.add_response("put_object", {}, {"Bucket": BUCKET, "Key": ANY, "Body": ANY, "ContentType": "application/json"})


def stack_described(cloudformation_stub, status):
    if status is None:
        cloudformation_stub.add_client_error("describe_stacks", service_error_code="ValidationError")
        return
    stack = {"StackName": STACK_NAME, "StackStatus": status, "CreationTime": NOW}
    cloudformation_stub.add_response("describe_stacks", {"Stacks": [stack]}, {"StackName": STACK_NAME})


def metadata_read(s3_stub, document=None):
    expected = {"Bucket": BUCKET, "Key": f"{RESULTS_PREFIX}/run-metadata.json"}
    if document is None:
        s3_stub.add_client_error("get_object", service_error_code="NoSuchKey", expected_params=expected)
        return
    s3_stub.add_response("get_object", json_body(document), expected)


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"gem_version": "1.2.0-rc1"}, "gem_version"),
        ({"gem_version": ""}, "gem_version"),
        ({"mode": "soak"}, "mode"),
        ({"prefix": "Bad_Prefix"}, "prefix"),
        ({"prefix": "x" * 21}, "prefix"),
    ],
)
def test_dispatch_rejects_invalid_input(dispatcher, overrides, message):
    assert message in handler.handle(dispatcher, {**SMOKE_EVENT, **overrides})["error"]


def test_unknown_operation_is_rejected(dispatcher):
    assert "operation" in handler.handle(dispatcher, {"operation": "delete"})["error"]


def test_dispatch_creates_stack_with_bench_aws_parameters(dispatcher, clients, monkeypatch):
    _, _, cloudformation_stub, s3_stub = clients
    monkeypatch.setattr(handler.secrets, "choice", lambda alphabet: "a")
    run_id = "ruby-performance-smoke-20261211-010203-aaaaaa"
    results = f"runs/ruby/1.2.0/rc/1.2.0-rc1/{run_id}"
    record_written(s3_stub)
    expected_parameters = {
        "JobId": run_id,
        "MatrixName": "ruby-glide-version-smoke",
        "InstanceType": "m5.large",
        "RepoTag": "main",
        "RepoUrl": "https://github.com/Bit-Quill/resp-bench.git",
        "RuntimeCapMinutes": "60",
        "S3Bucket": BUCKET,
        "RubyClientVersion": "1.2.0.pre.rc1",
        "ResultsPrefix": results,
    }
    cloudformation_stub.add_response(
        "create_stack",
        {"StackId": "stack-id"},
        {
            "StackName": f"resp-bench-{run_id}",
            "TemplateBody": "{}",
            "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in expected_parameters.items()],
            "Capabilities": ["CAPABILITY_IAM"],
            "RoleARN": ROLE_ARN,
            "Tags": [{"Key": "Project", "Value": "resp-bench"}, {"Key": "RunId", "Value": run_id}],
        },
    )

    result = handler.handle(dispatcher, SMOKE_EVENT)

    assert result == {"run_id": run_id, "state": "DISPATCHED", "results_prefix": results}


def test_repeated_dispatches_create_distinct_runs(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    for _ in range(2):
        record_written(s3_stub)
        cloudformation_stub.add_response("create_stack", {"StackId": "stack-id"})

    first = handler.handle(dispatcher, SMOKE_EVENT)
    second = handler.handle(dispatcher, SMOKE_EVENT)

    assert first["run_id"] != second["run_id"]
    assert handler.RUN_ID_PATTERN.match(first["run_id"])


@pytest.mark.parametrize(
    "gem_version, expected",
    [
        ("1.2.0.pre.rc1", f"runs/ruby/1.2.0/rc/1.2.0-rc1/{RUN_ID}"),
        ("1.1.0", f"runs/ruby/1.1.0/release/{RUN_ID}"),
    ],
)
def test_results_prefix_matches_bench_aws_layout(gem_version, expected):
    assert handler.results_prefix(gem_version, RUN_ID) == expected


def test_prefix_is_part_of_run_id():
    run_id = handler.new_run_id("performance", "nightly", NOW)
    assert run_id.startswith("ruby-nightly-performance-20261211-010203-")
    assert handler.RUN_ID_PATTERN.match(run_id)


def test_create_stack_failure_reports_dispatch_failed(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    record_written(s3_stub)
    cloudformation_stub.add_client_error("create_stack", service_error_code="InsufficientCapabilitiesException")
    record_written(s3_stub)

    assert handler.handle(dispatcher, SMOKE_EVENT)["state"] == "DISPATCH_FAILED"


@pytest.mark.parametrize(
    "stack_status, run_metadata, expected",
    [
        ("CREATE_IN_PROGRESS", None, ("PROVISIONING", None)),
        ("CREATE_COMPLETE", None, ("STARTED", None)),
        ("CREATE_COMPLETE", {"status": "succeeded"}, ("COMPLETED", None)),
        ("CREATE_COMPLETE", {"status": "failed"}, ("FAILED", "benchmark")),
        ("CREATE_COMPLETE", {"status": "aborted"}, ("FAILED", "benchmark")),
        ("ROLLBACK_COMPLETE", {"status": "aborted"}, ("FAILED", "provisioning")),
        ("ROLLBACK_IN_PROGRESS", None, ("FAILED", "provisioning")),
        ("DELETE_IN_PROGRESS", {"status": "succeeded"}, ("COMPLETED", None)),
        (None, {"status": "succeeded"}, ("COMPLETED", None)),
        (None, None, ("FAILED", "stack_missing")),
    ],
)
def test_normalize_state(stack_status, run_metadata, expected):
    assert handler.normalize_state(stack_status, run_metadata) == expected


def test_status_reports_started_run(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    record_read(s3_stub, record_document())
    stack_described(cloudformation_stub, "CREATE_COMPLETE")
    metadata_read(s3_stub)

    result = handler.handle(dispatcher, {"operation": "status", "run_id": RUN_ID})

    assert result == {"run_id": RUN_ID, "state": "STARTED", "results_prefix": RESULTS_PREFIX}


def test_status_after_stack_cleanup_reads_metadata(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    record_read(s3_stub, record_document())
    stack_described(cloudformation_stub, None)
    metadata_read(s3_stub, {"status": "succeeded"})

    assert handler.handle(dispatcher, {"operation": "status", "run_id": RUN_ID})["state"] == "COMPLETED"


def test_status_of_failed_dispatch(dispatcher, clients):
    _, _, _, s3_stub = clients
    record_read(s3_stub, record_document(dispatch_state="DISPATCH_FAILED"))

    assert handler.handle(dispatcher, {"operation": "status", "run_id": RUN_ID})["state"] == "DISPATCH_FAILED"


def test_status_rejects_unknown_run(dispatcher, clients):
    _, _, _, s3_stub = clients
    s3_stub.add_client_error("get_object", service_error_code="NoSuchKey")

    assert "unknown" in handler.handle(dispatcher, {"operation": "status", "run_id": RUN_ID})["error"]


def test_status_rejects_malformed_run_id(dispatcher):
    assert "malformed" in handler.handle(dispatcher, {"operation": "status", "run_id": "../x"})["error"]


@pytest.mark.parametrize(
    "mode, matrix, instance_type, runtime_cap",
    [
        ("performance-smoke", "ruby-glide-version-smoke", "m5.large", "60"),
        ("performance", "perf-ruby", "c5.metal", "180"),
        ("stability", "soak-ruby", "m5.2xlarge", "780"),
    ],
)
def test_mode_selects_matrix_instance_and_cap(dispatcher, clients, monkeypatch, mode, matrix, instance_type, runtime_cap):
    _, _, cloudformation_stub, s3_stub = clients
    monkeypatch.setattr(handler.secrets, "choice", lambda alphabet: "a")
    run_id = f"ruby-{mode}-20261211-010203-aaaaaa"
    record_written(s3_stub)
    expected_parameters = {
        "JobId": run_id,
        "MatrixName": matrix,
        "InstanceType": instance_type,
        "RepoTag": "main",
        "RepoUrl": "https://github.com/Bit-Quill/resp-bench.git",
        "RuntimeCapMinutes": runtime_cap,
        "S3Bucket": BUCKET,
        "RubyClientVersion": "1.2.0.pre.rc1",
        "ResultsPrefix": f"runs/ruby/1.2.0/rc/1.2.0-rc1/{run_id}",
    }
    cloudformation_stub.add_response(
        "create_stack",
        {"StackId": "stack-id"},
        {
            "StackName": f"resp-bench-{run_id}",
            "TemplateBody": ANY,
            "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in expected_parameters.items()],
            "Capabilities": ANY,
            "RoleARN": ANY,
            "Tags": ANY,
        },
    )

    assert handler.handle(dispatcher, {**SMOKE_EVENT, "mode": mode})["state"] == "DISPATCHED"
