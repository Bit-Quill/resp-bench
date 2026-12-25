"""Launch and track resp-bench runs for exact published GLIDE versions.

Operations (the Lambda event's ``operation`` field):

``dispatch``
    Input: ``client``, ``client_version``, ``mode`` and optional ``prefix``.
    The original Ruby ``gem_version`` request is also supported.
    Creates a new benchmark CloudFormation stack from the bundled
    ``benchmark.yaml`` and returns without waiting. Every dispatch is a new,
    uniquely named run.

``status``
    Input: ``run_id``. Returns the normalized state.

Each run has a record at ``s3://<bucket>/dispatcher/runs/<run_id>.json`` with its
client version, mode, stack name and results prefix.
"""

import json
import logging
import os
import re
import secrets
import string
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

from release_config import DRIVERS, RUN_MODES, metadata_key, split_version

LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)

PREFIX_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")
RUN_ID_PATTERN = re.compile(rf"(?:{'|'.join(DRIVERS)})-[a-z0-9-]+-\d{{8}}-\d{{6}}-[a-z0-9]{{6}}", re.ASCII)
RANDOM_ALPHABET = string.ascii_lowercase + string.digits

RECORD_PREFIX = "dispatcher/runs"
STACK_NAME_PREFIX = "resp-bench-"

DISPATCHED = "DISPATCHED"
PROVISIONING = "PROVISIONING"
STARTED = "STARTED"
COMPLETED = "COMPLETED"
FAILED = "FAILED"
DISPATCH_FAILED = "DISPATCH_FAILED"

PROVISIONING_STACK_STATES = {"CREATE_IN_PROGRESS", "REVIEW_IN_PROGRESS"}
READY_STACK_STATES = {"CREATE_COMPLETE"}


class ValidationError(Exception):
    """Raised when a request is malformed."""


@dataclass(frozen=True)
class DispatcherConfig:
    """Deployment settings read from the Lambda environment."""

    results_bucket: str
    resp_bench_ref: str
    resp_bench_repo_url: str
    cloudformation_role_arn: str
    template_body: str

    @classmethod
    def from_environment(cls):
        """Build the config from environment variables and the bundled template."""
        template_path = Path(os.environ.get("BENCHMARK_TEMPLATE_PATH", Path(__file__).with_name("benchmark.yaml")))
        return cls(
            results_bucket=os.environ["RESULTS_BUCKET"],
            resp_bench_ref=os.environ["RESP_BENCH_REF"],
            resp_bench_repo_url=os.environ["RESP_BENCH_REPO_URL"],
            cloudformation_role_arn=os.environ["CLOUDFORMATION_ROLE_ARN"],
            template_body=template_path.read_text(encoding="utf-8"),
        )


@dataclass(frozen=True)
class RunRecord:
    """Record linking a run ID to its benchmark stack and results."""

    run_id: str
    mode: str
    stack_name: str
    results_prefix: str
    resp_bench_ref: str
    dispatched_at: str
    dispatch_state: str = DISPATCHED
    gem_version: str = ""
    client: str = ""
    client_version: str = ""


def validate_dispatch(event):
    """Normalize both dispatch forms to a client, version, mode and prefix."""
    if "gem_version" in event:
        if "client" in event or "client_version" in event:
            raise ValidationError("use gem_version or client and client_version")
        client, version = "ruby", event["gem_version"]
    else:
        client, version = event.get("client"), event.get("client_version")
    if not isinstance(client, str) or not isinstance(version, str):
        raise ValidationError("client and client_version must be strings")
    try:
        split_version(client, version)
    except ValueError as error:
        raise ValidationError(str(error)) from error

    mode, prefix = event.get("mode"), event.get("prefix", "")
    if not isinstance(mode, str) or mode not in RUN_MODES:
        raise ValidationError(f"mode must be one of {sorted(RUN_MODES)}")
    if not isinstance(prefix, str) or (prefix and not PREFIX_PATTERN.fullmatch(prefix)):
        raise ValidationError("prefix must be 1-20 lowercase letters, digits or hyphens")
    return client, version, mode, prefix


def new_run_id(client, mode, prefix, now):
    """Return a unique run ID with a client prefix."""
    label = f"{prefix}-{mode}" if prefix else mode
    suffix = "".join(secrets.choice(RANDOM_ALPHABET) for _ in range(6))
    return f"{client}-{label}-{now:%Y%m%d-%H%M%S}-{suffix}"


def results_prefix(client, version, run_id):
    """Return the same release/RC layout for each client."""
    base, rc = split_version(client, version)
    channel = f"rc/{base}-rc{rc}" if rc is not None else "release"
    return f"runs/{client}/{base}/{channel}/{run_id}"


def normalize_state(stack_status, run_metadata):
    """Map a stack status and optional run metadata to ``(state, failure_stage)``."""
    if stack_status and stack_status not in PROVISIONING_STACK_STATES | READY_STACK_STATES:
        if stack_status.startswith("DELETE") and run_metadata:
            return completion_state(run_metadata)
        return FAILED, "provisioning"
    if run_metadata:
        return completion_state(run_metadata)
    if stack_status in PROVISIONING_STACK_STATES:
        return PROVISIONING, None
    if stack_status in READY_STACK_STATES:
        return STARTED, None
    return FAILED, "stack_missing"


def completion_state(run_metadata):
    """Map ``run-metadata.json`` to ``(state, failure_stage)``."""
    if run_metadata.get("status") == "succeeded":
        return COMPLETED, None
    return FAILED, "benchmark"


class Dispatcher:
    """Starts benchmark stacks and reports their normalized state."""

    def __init__(self, config, cloudformation, s3, clock=lambda: datetime.now(timezone.utc)):
        self.config = config
        self.cloudformation = cloudformation
        self.s3 = s3
        self.clock = clock

    def dispatch(self, event):
        """Create a new benchmark stack for the requested release and mode."""
        client, version, mode, prefix = validate_dispatch(event)
        now = self.clock()
        run_id = new_run_id(client, mode, prefix, now)
        record = RunRecord(
            run_id=run_id,
            mode=mode,
            stack_name=f"{STACK_NAME_PREFIX}{run_id}",
            results_prefix=results_prefix(client, version, run_id),
            resp_bench_ref=self.config.resp_bench_ref,
            dispatched_at=now.isoformat(timespec="seconds"),
            gem_version=version if client == "ruby" else "",
            client=client,
            client_version=version,
        )
        self._write_record(record)
        return self._create_stack(record)

    def status(self, event):
        """Return the normalized state for a run ID."""
        run_id = str(event.get("run_id", ""))
        if not RUN_ID_PATTERN.fullmatch(run_id):
            raise ValidationError("run_id is malformed")
        record = self._read_record(run_id)
        if record is None:
            raise ValidationError("unknown run_id")
        if record.dispatch_state == DISPATCH_FAILED:
            return response(record, DISPATCH_FAILED)

        stack = self._describe_stack(record.stack_name)
        stack_status = stack["StackStatus"] if stack else None
        run_metadata = self._read_json(f"{record.results_prefix}/run-metadata.json")
        state, failure_stage = normalize_state(stack_status, run_metadata)
        if state == COMPLETED and record.client:
            installed = run_metadata.get("clients", {}).get(metadata_key(record.client), {})
            if installed.get("requested") != record.client_version or installed.get("resolved") != record.client_version:
                return response(record, FAILED, "version")
        return response(record, state, failure_stage)

    def _create_stack(self, record):
        ruby_matrix, instance_type, runtime_cap = RUN_MODES[record.mode]
        parameters = {
            "JobId": record.run_id,
            "MatrixName": ruby_matrix if record.client == "ruby" else f"release-{record.mode}",
            "InstanceType": instance_type,
            "PlacementMode": "required" if record.mode == "performance" else "auto",
            "RepoTag": record.resp_bench_ref,
            "RepoUrl": self.config.resp_bench_repo_url,
            "RuntimeCapMinutes": str(runtime_cap),
            "S3Bucket": self.config.results_bucket,
            "BenchmarkClient": record.client,
            "ClientVersion": record.client_version,
            "ResultsPrefix": record.results_prefix,
        }
        if record.gem_version:
            parameters["RubyClientVersion"] = record.gem_version
        try:
            self.cloudformation.create_stack(
                StackName=record.stack_name,
                TemplateBody=self.config.template_body,
                Parameters=[{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
                Capabilities=["CAPABILITY_IAM"],
                RoleARN=self.config.cloudformation_role_arn,
                Tags=[
                    {"Key": "Project", "Value": "resp-bench"},
                    {"Key": "RunId", "Value": record.run_id},
                ],
            )
        except ClientError as error:
            LOGGER.warning("create_stack failed for run %s: %s", record.run_id, error.response["Error"]["Code"])
            self._write_record(replace(record, dispatch_state=DISPATCH_FAILED))
            return response(record, DISPATCH_FAILED)
        return response(record, DISPATCHED)

    def _describe_stack(self, stack_name):
        try:
            return self.cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
        except ClientError as error:
            if error.response["Error"]["Code"] == "ValidationError":
                return None
            raise

    def _record_key(self, run_id):
        return f"{RECORD_PREFIX}/{run_id}.json"

    def _write_record(self, record):
        self.s3.put_object(
            Bucket=self.config.results_bucket,
            Key=self._record_key(record.run_id),
            Body=json.dumps(asdict(record), indent=2).encode("utf-8"),
            ContentType="application/json",
        )

    def _read_record(self, run_id):
        document = self._read_json(self._record_key(run_id))
        return RunRecord(**document) if document else None

    def _read_json(self, key):
        try:
            with self.s3.get_object(Bucket=self.config.results_bucket, Key=key)["Body"] as body:
                return json.load(body)
        except ClientError as error:
            if error.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise


def response(record, state, failure_stage=None):
    """Build the response for a run."""
    body = {"run_id": record.run_id, "state": state, "results_prefix": record.results_prefix}
    if failure_stage:
        body["failure_stage"] = failure_stage
    return body


def lambda_handler(event, context):
    """Lambda entry point; routes ``dispatch`` and ``status`` operations."""
    region = os.environ.get("AWS_REGION", "us-east-1")
    dispatcher = Dispatcher(
        DispatcherConfig.from_environment(),
        boto3.client("cloudformation", region_name=region),
        boto3.client("s3", region_name=region),
    )
    return handle(dispatcher, event)


def handle(dispatcher, event):
    """Run one operation and convert validation failures into an error response."""
    operations = {"dispatch": dispatcher.dispatch, "status": dispatcher.status}
    operation_name = event.get("operation") if isinstance(event, dict) else None
    operation = operations.get(operation_name) if isinstance(operation_name, str) else None
    if operation is None:
        return {"error": "operation must be dispatch or status"}
    try:
        result = operation(event)
    except ValidationError as error:
        return {"error": str(error)}
    LOGGER.info("operation=%s run_id=%s state=%s", event["operation"], result["run_id"], result["state"])
    return result
