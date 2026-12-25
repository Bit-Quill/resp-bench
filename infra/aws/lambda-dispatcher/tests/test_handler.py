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
from release_config import DRIVERS, release_matrix  # noqa: E402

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


def dispatch_version(dispatcher, client, version, mode="smoke"):
    return handler.handle(dispatcher, {"operation": "dispatch", "client": client, "client_version": version, "mode": mode})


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
        run_metadata = {
            **run_metadata,
            "clients": {"valkey_glide_ruby": {"requested": "1.2.0.pre.rc1", "resolved": "1.2.0.pre.rc1"}},
        }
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


RELEASES = [
    ("ruby", "1.2.0", "1.2.0.pre.rc1", "1.2.0", 1),
    ("go", "v2.7.0", "v2.7.0-rc2", "2.7.0", 2),
    ("java", "2.7.0", "2.7.0-rc2", "2.7.0", 2),
    ("node", "2.7.0", "2.7.0-rc2", "2.7.0", 2),
    ("python", "2.7.0", "2.7.0rc2", "2.7.0", 2),
    ("csharp", "1.3.0", "1.3.0-rc2", "1.3.0", 2),
    ("php", "1.3.0", "1.3.0-rc2", "1.3.0", 2),
]


@pytest.mark.parametrize("client, stable, candidate, base, rc", RELEASES)
@pytest.mark.parametrize("mode", sorted(MODES))
def test_versioned_dispatch(dispatcher, aws, client, stable, candidate, base, rc, mode):
    cloudformation, s3 = aws
    ruby_matrix, instance, cap = handler.RUN_MODES[mode]
    for version, channel in ((stable, "release"), (candidate, f"rc/{base}-rc{rc}")):
        result = dispatch_version(dispatcher, client, version, mode)
        assert set(result) == DISPATCH_RESPONSE_FIELDS
        assert result["state"] == "DISPATCHED"
        assert result["run_id"].startswith(f"{client}-{mode}-")
        assert result["results_prefix"] == f"runs/{client}/{base}/{channel}/{result['run_id']}"

        parameters = cloudformation.parameters[f"resp-bench-{result['run_id']}"]
        assert parameters["BenchmarkClient"] == client
        assert parameters["ClientVersion"] == version
        assert parameters["MatrixName"] == (ruby_matrix if client == "ruby" else f"release-{mode}")
        assert parameters["InstanceType"] == instance
        assert parameters["RuntimeCapMinutes"] == str(cap)
        assert parameters.get("RubyClientVersion") == (version if client == "ruby" else None)

        metadata = {"status": "succeeded", "clients": {f"valkey_glide_{client}": {"requested": version, "resolved": version}}}
        s3.objects[f"{result['results_prefix']}/run-metadata.json"] = json.dumps(metadata).encode()
        assert status(dispatcher, result["run_id"])["state"] == "COMPLETED"


@pytest.mark.parametrize("fields", [{"client": "ruby"}, {"client_version": "1.2.0"}, {"client": "ruby", "client_version": "1.2.0"}])
def test_mixing_legacy_and_modern_ruby_fields_is_invalid(dispatcher, fields):
    assert set(dispatch(dispatcher, **fields)) == {"error"}


@pytest.mark.parametrize(
    "client, version",
    [
        ("rust", "2.7.0"),
        ("go", "2.7.0"),
        ("node", "latest"),
        ("python", "2.7.0-rc2"),
        ("java", "2.7.0rc2"),
        ("ruby", "1.2.0-rc1"),
        ("php", "1.3.0-rc2/"),
        ("csharp", None),
    ],
)
def test_invalid_client_or_version(dispatcher, client, version):
    assert set(dispatch_version(dispatcher, client, version)) == {"error"}


@pytest.mark.parametrize(
    "clients",
    [
        {},
        {"valkey_glide_python": {"requested": "2.7.0rc2", "resolved": "2.7.0rc1"}},
        {"valkey_glide_python": {"requested": "2.7.0rc1", "resolved": "2.7.0rc2"}},
        {"valkey_glide_ruby": {"requested": "2.7.0rc2", "resolved": "2.7.0rc2"}},
    ],
)
def test_success_requires_matching_version_for_the_requested_client(dispatcher, aws, clients):
    _, s3 = aws
    result = dispatch_version(dispatcher, "python", "2.7.0rc2")
    metadata = {"status": "succeeded", "clients": clients}
    s3.objects[f"{result['results_prefix']}/run-metadata.json"] = json.dumps(metadata).encode()

    assert status(dispatcher, result["run_id"]) == {**result, "state": "FAILED", "failure_stage": "version"}


def test_reads_ruby_records_written_before_the_interface_change(dispatcher, aws):
    cloudformation, s3 = aws
    result = dispatch(dispatcher)
    cloudformation.stacks.clear()
    record_key = f"dispatcher/runs/{result['run_id']}.json"
    record = json.loads(s3.objects[record_key])
    for key in ("client", "client_version"):
        del record[key]
    s3.objects[record_key] = json.dumps(record).encode()
    s3.objects[f"{result['results_prefix']}/run-metadata.json"] = b'{"status": "succeeded"}'

    assert status(dispatcher, result["run_id"]) == {**result, "state": "COMPLETED"}


@pytest.mark.parametrize("client", DRIVERS)
@pytest.mark.parametrize(
    "mode, connections, iterations, profile",
    [
        ("smoke", [1, 4], 1, "default"),
        ("performance", [1, 4, 8, 16], 3, "high-throughput"),
        ("stability", [8], 1, "high-throughput"),
    ],
)
def test_release_matrix(client, mode, connections, iterations, profile):
    repo = Path(__file__).resolve().parents[4]
    matrix = release_matrix(repo, client, mode)
    drivers = [f"configs/drivers/{profile}/{DRIVERS[client]}.json"]
    if client == "ruby" and mode == "performance":
        drivers.append(f"configs/drivers/{profile}/redis-rb.json")

    assert matrix["dimensions"] == {"connections": connections, "driver_config": drivers}
    assert matrix["iterations"] == iterations
    assert (repo / matrix["workload_template"]).is_file()
    assert all((repo / driver).is_file() for driver in drivers)
    if mode == "stability":
        assert matrix["cpu_interval"] == 5
