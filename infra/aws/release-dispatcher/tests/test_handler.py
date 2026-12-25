"""Interface tests for the release dispatcher.

They pin what callers depend on: operations, request fields, response fields,
mode and state names, the run ID format and the results layout. AWS is replaced
by in-memory fakes, so internal changes do not break them.
"""

import io
import json
import re
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler  # noqa: E402

MODES = {"performance", "stability", "smoke"}
STATES = {"DISPATCHED", "PROVISIONING", "STARTED", "COMPLETED", "FAILED", "DISPATCH_FAILED"}
DISPATCH_RESPONSE_FIELDS = {"run_id", "state", "results_prefix"}
RUN_ID_FORMAT = re.compile(r"^ruby-(?:[a-z0-9-]+-)?(performance|stability|smoke)-\d{8}-\d{6}-[a-z0-9]{6}$")


def client_error(code):
    return ClientError({"Error": {"Code": code, "Message": code}}, "operation")


class FakeCloudFormation:
    """Stacks by name; ``fail_create`` makes CreateStack reject the request."""

    def __init__(self):
        self.stacks = {}
        self.parameters = {}
        self.fail_create = False

    def create_stack(self, StackName, **kwargs):
        if self.fail_create:
            raise client_error("InsufficientCapabilitiesException")
        self.stacks[StackName] = "CREATE_IN_PROGRESS"
        self.parameters[StackName] = {item["ParameterKey"]: item["ParameterValue"] for item in kwargs["Parameters"]}

    def describe_stacks(self, StackName):
        if StackName not in self.stacks:
            raise client_error("ValidationError")
        return {"Stacks": [{"StackName": StackName, "StackStatus": self.stacks[StackName]}]}


class FakeS3:
    """Objects by key in a single bucket."""

    def __init__(self):
        self.objects = {}

    def put_object(self, Key, Body, **kwargs):
        self.objects[Key] = Body

    def get_object(self, Key, **kwargs):
        if Key not in self.objects:
            raise client_error("NoSuchKey")
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture
def aws():
    return FakeCloudFormation(), FakeS3()


@pytest.fixture
def dispatcher(aws):
    cloudformation, s3 = aws
    config = handler.DispatcherConfig(
        results_bucket="results-bucket",
        resp_bench_ref="main",
        resp_bench_repo_url="https://github.com/Bit-Quill/resp-bench.git",
        cloudformation_role_arn="arn:aws:iam::123456789012:role/benchmark-stack-role",
        template_body="{}",
    )
    return handler.Dispatcher(config, cloudformation, s3)


def dispatch(dispatcher, **fields):
    return handler.handle(dispatcher, {"operation": "dispatch", "gem_version": "1.2.0.pre.rc1", "mode": "smoke", **fields})


def status(dispatcher, run_id):
    return handler.handle(dispatcher, {"operation": "status", "run_id": run_id})


def test_supported_modes():
    assert set(handler.RUN_MODES) == MODES


@pytest.mark.parametrize("mode", sorted(MODES))
def test_dispatch_response(dispatcher, mode):
    result = dispatch(dispatcher, mode=mode)

    assert set(result) == DISPATCH_RESPONSE_FIELDS
    assert result["state"] == "DISPATCHED"
    assert RUN_ID_FORMAT.match(result["run_id"])


@pytest.mark.parametrize("mode, placement", [("performance", "required"), ("smoke", "auto"), ("stability", "auto")])
def test_dispatcher_selects_placement_mode(dispatcher, aws, mode, placement):
    result = dispatch(dispatcher, mode=mode)

    assert aws[0].parameters[f"resp-bench-{result['run_id']}"]["PlacementMode"] == placement


def test_prefix_labels_the_run_id(dispatcher):
    assert dispatch(dispatcher, prefix="nightly")["run_id"].startswith("ruby-nightly-smoke-")


def test_every_dispatch_is_a_new_run(dispatcher):
    assert dispatch(dispatcher)["run_id"] != dispatch(dispatcher)["run_id"]


@pytest.mark.parametrize(
    "gem_version, folder",
    [
        ("1.2.0.pre.rc1", "runs/ruby/1.2.0/rc/1.2.0-rc1/"),
        ("1.2.0", "runs/ruby/1.2.0/release/"),
    ],
)
def test_results_layout(dispatcher, gem_version, folder):
    result = dispatch(dispatcher, gem_version=gem_version)

    assert result["results_prefix"] == folder + result["run_id"]


@pytest.mark.parametrize(
    "fields",
    [
        {"gem_version": "1.2.0-rc1"},
        {"gem_version": ""},
        {"mode": "soak"},
        {"prefix": "Bad_Prefix"},
        {"prefix": "x" * 21},
    ],
)
def test_invalid_dispatch_returns_only_an_error(dispatcher, fields):
    assert set(dispatch(dispatcher, **fields)) == {"error"}


def test_unknown_operation_returns_only_an_error(dispatcher):
    assert set(handler.handle(dispatcher, {"operation": "delete"})) == {"error"}


@pytest.mark.parametrize(
    "stack_status, run_metadata, expected",
    [
        ("CREATE_IN_PROGRESS", None, ("PROVISIONING", None)),
        ("CREATE_COMPLETE", None, ("STARTED", None)),
        ("CREATE_COMPLETE", {"status": "succeeded"}, ("COMPLETED", None)),
        ("CREATE_COMPLETE", {"status": "failed"}, ("FAILED", "benchmark")),
        ("ROLLBACK_COMPLETE", None, ("FAILED", "provisioning")),
        (None, {"status": "succeeded"}, ("COMPLETED", None)),
        (None, None, ("FAILED", "stack_missing")),
    ],
)
def test_status_response(dispatcher, aws, stack_status, run_metadata, expected):
    cloudformation, s3 = aws
    dispatched = dispatch(dispatcher)
    stack_name = f"resp-bench-{dispatched['run_id']}"
    cloudformation.stacks.pop(stack_name)
    if stack_status:
        cloudformation.stacks[stack_name] = stack_status
    if run_metadata:
        s3.objects[f"{dispatched['results_prefix']}/run-metadata.json"] = json.dumps(run_metadata).encode()

    result = status(dispatcher, dispatched["run_id"])

    state, failure_stage = expected
    assert result["state"] == state and state in STATES
    assert result.get("failure_stage") == failure_stage
    assert DISPATCH_RESPONSE_FIELDS <= set(result) <= DISPATCH_RESPONSE_FIELDS | {"failure_stage"}


def test_rejected_dispatch_reports_dispatch_failed(dispatcher, aws):
    cloudformation, _ = aws
    cloudformation.fail_create = True

    dispatched = dispatch(dispatcher)

    assert dispatched["state"] == "DISPATCH_FAILED"
    assert status(dispatcher, dispatched["run_id"])["state"] == "DISPATCH_FAILED"


@pytest.mark.parametrize("run_id", ["../x", "", "ruby-smoke-20261211-010203-abc123"])
def test_status_of_bad_or_unknown_run_returns_only_an_error(dispatcher, run_id):
    assert set(status(dispatcher, run_id)) == {"error"}
