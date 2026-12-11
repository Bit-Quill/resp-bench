"""Unit tests for the release dispatcher, with AWS calls stubbed by botocore Stubber."""

import io
import json
import sys
from pathlib import Path

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler  # noqa: E402

BUCKET = "results-bucket"
ROLE_ARN = "arn:aws:iam::123456789012:role/benchmark-stack-role"
COMMIT_SHA = "a" * 40
REQUEST_ID = "0123456789abcdef0123456789abcdef"
SMOKE_EVENT = {
    "operation": "dispatch",
    "rc_tag": "v1.2.0-rc1",
    "commit_sha": COMMIT_SHA,
    "gem_version": "1.2.0.pre.rc1",
    "mode": "performance-smoke",
}
JOB_ID = "ruby-1-2-0-rc1-performance-smoke-a1"
STACK_NAME = f"resp-bench-{JOB_ID}"
RESULTS_PREFIX = f"runs/ruby/1.2.0/rc/1.2.0-rc1/{JOB_ID}"


@pytest.fixture
def clients():
    cloudformation = boto3.client("cloudformation", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
    s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="test", aws_secret_access_key="test")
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
    return handler.Dispatcher(config, cloudformation, s3)


def json_body(document):
    payload = json.dumps(document).encode("utf-8")
    return {"Body": StreamingBody(io.BytesIO(payload), len(payload))}


def record_document(**overrides):
    document = {
        "request_id": REQUEST_ID,
        "rc_tag": "v1.2.0-rc1",
        "commit_sha": COMMIT_SHA,
        "gem_version": "1.2.0.pre.rc1",
        "mode": "performance-smoke",
        "attempt": 1,
        "job_id": JOB_ID,
        "stack_name": STACK_NAME,
        "results_prefix": RESULTS_PREFIX,
        "resp_bench_ref": "main",
        "dispatch_state": "DISPATCHED",
    }
    return {**document, **overrides}


def stack_missing(cloudformation_stub, stack_name=STACK_NAME):
    cloudformation_stub.add_client_error(
        "describe_stacks", service_error_code="ValidationError", expected_params={"StackName": stack_name}
    )


def stack_exists(cloudformation_stub, status, request_id=REQUEST_ID):
    cloudformation_stub.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": STACK_NAME,
                    "StackStatus": status,
                    "CreationTime": "2026-12-10T00:00:00Z",
                    "Tags": [{"Key": "RequestId", "Value": request_id}],
                }
            ]
        },
        {"StackName": STACK_NAME},
    )


def record_read(s3_stub, document):
    s3_stub.add_response(
        "get_object", json_body(document), {"Bucket": BUCKET, "Key": f"dispatcher/requests/{REQUEST_ID}.json"}
    )


def metadata_read(s3_stub, document=None):
    expected = {"Bucket": BUCKET, "Key": f"{RESULTS_PREFIX}/run-metadata.json"}
    if document is None:
        s3_stub.add_client_error("get_object", service_error_code="NoSuchKey", expected_params=expected)
        return
    s3_stub.add_response("get_object", json_body(document), expected)


def record_written(s3_stub):
    s3_stub.add_response("put_object", {}, {"Bucket": BUCKET, "Key": ANY, "Body": ANY, "ContentType": "application/json"})


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"rc_tag": "1.2.0-rc1"}, "rc_tag"),
        ({"gem_version": "1.2.0-rc1"}, "gem_version must"),
        ({"gem_version": "1.2.0.pre.rc2"}, "does not match"),
        ({"commit_sha": "abc"}, "commit_sha"),
        ({"mode": "stability"}, "mode"),
        ({"attempt": 0}, "attempt"),
        ({"attempt": True}, "attempt"),
    ],
)
def test_dispatch_rejects_invalid_input(dispatcher, overrides, message):
    result = handler.handle(dispatcher, {**SMOKE_EVENT, **overrides})
    assert message in result["error"]


def test_unknown_operation_is_rejected(dispatcher):
    assert "operation" in handler.handle(dispatcher, {"operation": "delete"})["error"]


def test_dispatch_creates_stack_with_bench_aws_parameters(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    stack_missing(cloudformation_stub)
    record_written(s3_stub)
    expected_parameters = {
        "JobId": JOB_ID,
        "MatrixName": "ruby-glide-version-smoke",
        "InstanceType": "m5.large",
        "RepoTag": "main",
        "RepoUrl": "https://github.com/Bit-Quill/resp-bench.git",
        "RuntimeCapMinutes": "60",
        "S3Bucket": BUCKET,
        "RubyClientVersion": "1.2.0.pre.rc1",
        "ResultsPrefix": RESULTS_PREFIX,
    }
    cloudformation_stub.add_response(
        "create_stack",
        {"StackId": "stack-id"},
        {
            "StackName": STACK_NAME,
            "TemplateBody": "{}",
            "Parameters": [{"ParameterKey": key, "ParameterValue": value} for key, value in expected_parameters.items()],
            "Capabilities": ["CAPABILITY_IAM"],
            "RoleARN": ROLE_ARN,
            "Tags": ANY,
        },
    )

    result = handler.handle(dispatcher, SMOKE_EVENT)

    assert result["state"] == "DISPATCHED"
    assert set(result) == {"request_id", "state"}


def test_retry_attempt_uses_new_stack_name(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    retry_stack = "resp-bench-ruby-1-2-0-rc1-performance-smoke-a2"
    stack_missing(cloudformation_stub, retry_stack)
    record_written(s3_stub)
    cloudformation_stub.add_response("create_stack", {"StackId": "stack-id"}, {**dict.fromkeys(
        ["TemplateBody", "Parameters", "Capabilities", "RoleARN", "Tags"], ANY), "StackName": retry_stack})

    assert handler.handle(dispatcher, {**SMOKE_EVENT, "attempt": 2})["state"] == "DISPATCHED"


def test_repeated_dispatch_returns_existing_request(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    stack_exists(cloudformation_stub, "CREATE_IN_PROGRESS")
    record_read(s3_stub, record_document())
    metadata_read(s3_stub)

    result = handler.handle(dispatcher, SMOKE_EVENT)

    assert result == {"request_id": REQUEST_ID, "state": "PROVISIONING", "existing": True}


def test_concurrent_dispatch_attaches_to_winning_stack(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    stack_missing(cloudformation_stub)
    record_written(s3_stub)
    cloudformation_stub.add_client_error("create_stack", service_error_code="AlreadyExistsException")
    stack_exists(cloudformation_stub, "CREATE_IN_PROGRESS")
    record_read(s3_stub, record_document())
    metadata_read(s3_stub)

    result = handler.handle(dispatcher, SMOKE_EVENT)

    assert result == {"request_id": REQUEST_ID, "state": "PROVISIONING", "existing": True}


def test_repeated_dispatch_with_other_commit_is_rejected(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    stack_exists(cloudformation_stub, "CREATE_COMPLETE")
    record_read(s3_stub, record_document(commit_sha="b" * 40))

    assert "conflicts" in handler.handle(dispatcher, SMOKE_EVENT)["error"]


def test_create_stack_failure_reports_dispatch_failed(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    stack_missing(cloudformation_stub)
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


def test_status_after_stack_cleanup_reads_metadata(dispatcher, clients):
    _, _, cloudformation_stub, s3_stub = clients
    record_read(s3_stub, record_document())
    stack_missing(cloudformation_stub)
    metadata_read(s3_stub, {"status": "succeeded"})

    result = handler.handle(dispatcher, {"operation": "status", "request_id": REQUEST_ID})

    assert result == {"request_id": REQUEST_ID, "state": "COMPLETED"}


def test_status_of_failed_dispatch(dispatcher, clients):
    _, _, _, s3_stub = clients
    record_read(s3_stub, record_document(dispatch_state="DISPATCH_FAILED"))

    result = handler.handle(dispatcher, {"operation": "status", "request_id": REQUEST_ID})

    assert result == {"request_id": REQUEST_ID, "state": "DISPATCH_FAILED"}


def test_status_rejects_unknown_request(dispatcher, clients):
    _, _, _, s3_stub = clients
    s3_stub.add_client_error("get_object", service_error_code="NoSuchKey")

    assert "unknown" in handler.handle(dispatcher, {"operation": "status", "request_id": REQUEST_ID})["error"]


def test_status_rejects_malformed_request_id(dispatcher):
    assert "malformed" in handler.handle(dispatcher, {"operation": "status", "request_id": "../x"})["error"]
