"""Release dispatcher Lambda: launches resp-bench for a published valkey-glide-rb RC.

Operations (the Lambda event's ``operation`` field):

``dispatch``
    Input: ``rc_tag`` (``vX.Y.Z-rcN``), ``commit_sha`` (40 hex), ``gem_version``
    (``X.Y.Z.pre.rcN``, matching the tag), ``mode`` (a key of ``RUN_MODES``),
    optional ``attempt`` (default 1). Creates the benchmark CloudFormation stack
    from the bundled ``benchmark.yaml`` and returns without waiting. The stack
    name is derived from RC, mode and attempt, so a repeated dispatch returns the
    existing request; a higher ``attempt`` is an explicit retry.

``status``
    Input: ``request_id``. Returns the normalized state.

Responses carry only ``request_id``, ``state`` and optional ``failure_stage`` /
``error`` fields. Internal identifiers stay in the private activity record at
``s3://<bucket>/dispatcher/requests/<request_id>.json``.
"""

import json
import logging
import os
import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)

RUN_MODES = {
    "performance-smoke": {
        "matrix": "ruby-glide-version-smoke",
        "instance_type": "m5.large",
        "runtime_cap_minutes": 60,
    },
    "performance": {
        "matrix": "perf-ruby",
        "instance_type": "c5.metal",
        "runtime_cap_minutes": 180,
    },
}

RC_TAG_PATTERN = re.compile(r"^v(\d+\.\d+\.\d+)-rc(\d+)$")
GEM_VERSION_PATTERN = re.compile(r"^(\d+\.\d+\.\d+)\.pre\.rc(\d+)$")
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
REQUEST_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
MAX_ATTEMPT = 99

RECORD_PREFIX = "dispatcher/requests"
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
    """Raised when a request is malformed or conflicts with an existing attempt."""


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
class ActivityRecord:
    """Private record linking an opaque request ID to its benchmark stack."""

    request_id: str
    rc_tag: str
    commit_sha: str
    gem_version: str
    mode: str
    attempt: int
    job_id: str
    stack_name: str
    results_prefix: str
    resp_bench_ref: str
    dispatch_state: str = DISPATCHED


def validate_dispatch(event):
    """Validate a dispatch event and return ``(rc_tag, commit_sha, gem_version, mode, attempt)``."""
    rc_tag = str(event.get("rc_tag", ""))
    commit_sha = str(event.get("commit_sha", ""))
    gem_version = str(event.get("gem_version", ""))
    mode = str(event.get("mode", ""))
    attempt = event.get("attempt", 1)

    rc_match = RC_TAG_PATTERN.match(rc_tag)
    gem_match = GEM_VERSION_PATTERN.match(gem_version)
    if not rc_match:
        raise ValidationError("rc_tag must look like vX.Y.Z-rcN")
    if not gem_match:
        raise ValidationError("gem_version must look like X.Y.Z.pre.rcN")
    if rc_match.groups() != gem_match.groups():
        raise ValidationError("gem_version does not match rc_tag")
    if not COMMIT_SHA_PATTERN.match(commit_sha):
        raise ValidationError("commit_sha must be 40 lowercase hex characters")
    if mode not in RUN_MODES:
        raise ValidationError(f"mode must be one of {sorted(RUN_MODES)}")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or not 1 <= attempt <= MAX_ATTEMPT:
        raise ValidationError(f"attempt must be an integer from 1 to {MAX_ATTEMPT}")
    return rc_tag, commit_sha, gem_version, mode, attempt


def benchmark_job_id(gem_version, mode, attempt):
    """Return the stable job ID for one RC, mode and attempt."""
    base_version, rc_number = GEM_VERSION_PATTERN.match(gem_version).groups()
    return f"ruby-{base_version.replace('.', '-')}-rc{rc_number}-{mode}-a{attempt}"


def results_prefix(gem_version, job_id):
    """Return the S3 results prefix, matching bench-aws.sh's prerelease layout."""
    base_version, rc_number = GEM_VERSION_PATTERN.match(gem_version).groups()
    return f"runs/ruby/{base_version}/rc/{base_version}-rc{rc_number}/{job_id}"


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

    def __init__(self, config, cloudformation, s3):
        self.config = config
        self.cloudformation = cloudformation
        self.s3 = s3

    def dispatch(self, event):
        """Create the benchmark stack for a validated request, or return the existing one."""
        rc_tag, commit_sha, gem_version, mode, attempt = validate_dispatch(event)
        job_id = benchmark_job_id(gem_version, mode, attempt)
        stack_name = f"{STACK_NAME_PREFIX}{job_id}"

        existing = self._existing_request(stack_name, commit_sha)
        if existing:
            return existing

        record = ActivityRecord(
            request_id=uuid.uuid4().hex,
            rc_tag=rc_tag,
            commit_sha=commit_sha,
            gem_version=gem_version,
            mode=mode,
            attempt=attempt,
            job_id=job_id,
            stack_name=stack_name,
            results_prefix=results_prefix(gem_version, job_id),
            resp_bench_ref=self.config.resp_bench_ref,
        )
        self._write_record(record)
        return self._create_stack(record)

    def status(self, event):
        """Return the normalized state for a request ID."""
        request_id = str(event.get("request_id", ""))
        if not REQUEST_ID_PATTERN.match(request_id):
            raise ValidationError("request_id is malformed")
        record = self._read_record(request_id)
        if record is None:
            raise ValidationError("unknown request_id")
        if record.dispatch_state == DISPATCH_FAILED:
            return response(request_id, DISPATCH_FAILED)
        return self._current_state(record, self._describe_stack(record.stack_name))

    def _current_state(self, record, stack):
        stack_status = stack["StackStatus"] if stack else None
        run_metadata = self._read_json(f"{record.results_prefix}/run-metadata.json")
        state, failure_stage = normalize_state(stack_status, run_metadata)
        return response(record.request_id, state, failure_stage)

    def _existing_request(self, stack_name, commit_sha):
        stack = self._describe_stack(stack_name)
        if stack is None:
            return None
        return self._attach_to_stack(stack, commit_sha)

    def _attach_to_stack(self, stack, commit_sha):
        tags = {tag["Key"]: tag["Value"] for tag in stack.get("Tags", [])}
        request_id = tags.get("RequestId", "")
        record = self._read_record(request_id) if REQUEST_ID_PATTERN.match(request_id) else None
        if record is None:
            raise ValidationError("an untracked stack already exists for this RC and mode")
        if record.commit_sha != commit_sha:
            raise ValidationError("commit_sha conflicts with the existing attempt; pass a new attempt")
        return {**self._current_state(record, stack), "existing": True}

    def _create_stack(self, record):
        mode_settings = RUN_MODES[record.mode]
        parameters = {
            "JobId": record.job_id,
            "MatrixName": mode_settings["matrix"],
            "InstanceType": mode_settings["instance_type"],
            "RepoTag": record.resp_bench_ref,
            "RepoUrl": self.config.resp_bench_repo_url,
            "RuntimeCapMinutes": str(mode_settings["runtime_cap_minutes"]),
            "S3Bucket": self.config.results_bucket,
            "RubyClientVersion": record.gem_version,
            "ResultsPrefix": record.results_prefix,
        }
        try:
            self.cloudformation.create_stack(
                StackName=record.stack_name,
                TemplateBody=self.config.template_body,
                Parameters=[{"ParameterKey": key, "ParameterValue": value} for key, value in parameters.items()],
                Capabilities=["CAPABILITY_IAM"],
                RoleARN=self.config.cloudformation_role_arn,
                Tags=[
                    {"Key": "Project", "Value": "resp-bench"},
                    {"Key": "RunId", "Value": record.job_id},
                    {"Key": "RequestId", "Value": record.request_id},
                ],
            )
        except self.cloudformation.exceptions.AlreadyExistsException:
            return self._existing_request(record.stack_name, record.commit_sha)
        except ClientError as error:
            LOGGER.warning("create_stack failed for request %s: %s", record.request_id, error.response["Error"]["Code"])
            self._write_record(ActivityRecord(**{**asdict(record), "dispatch_state": DISPATCH_FAILED}))
            return response(record.request_id, DISPATCH_FAILED)
        return response(record.request_id, DISPATCHED)

    def _describe_stack(self, stack_name):
        try:
            return self.cloudformation.describe_stacks(StackName=stack_name)["Stacks"][0]
        except ClientError as error:
            if error.response["Error"]["Code"] == "ValidationError":
                return None
            raise

    def _record_key(self, request_id):
        return f"{RECORD_PREFIX}/{request_id}.json"

    def _write_record(self, record):
        self.s3.put_object(
            Bucket=self.config.results_bucket,
            Key=self._record_key(record.request_id),
            Body=json.dumps(asdict(record), indent=2).encode("utf-8"),
            ContentType="application/json",
        )

    def _read_record(self, request_id):
        document = self._read_json(self._record_key(request_id))
        return ActivityRecord(**document) if document else None

    def _read_json(self, key):
        try:
            body = self.s3.get_object(Bucket=self.config.results_bucket, Key=key)["Body"].read()
        except ClientError as error:
            if error.response["Error"]["Code"] == "NoSuchKey":
                return None
            raise
        return json.loads(body)


def response(request_id, state, failure_stage=None):
    """Build a sanitized response."""
    body = {"request_id": request_id, "state": state}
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
    operation = operations.get(event.get("operation"))
    if operation is None:
        return {"error": "operation must be dispatch or status"}
    try:
        result = operation(event)
    except ValidationError as error:
        return {"error": str(error)}
    LOGGER.info("operation=%s request_id=%s state=%s", event["operation"], result["request_id"], result["state"])
    return result
