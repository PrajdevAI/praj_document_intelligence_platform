"""H2 — Textract async parse branch.

Asserts the parse stage calls ``start_document_analysis`` with the right
tenant+doc-scoped arguments and writes the ``parse_pending`` checkpoint
carrying the SFN task token. Completion handler is tested via a stubbed
Textract + SFN client pair to prove the SNS envelope -> parse.json ->
send_task_success loop works.
"""
from __future__ import annotations

import json

import pytest

from praj.workflow import stages  # noqa: F401 — registers handlers
from praj.workflow import textract_completion_handler as tch
from praj.workflow.stage_dispatcher import dispatch, register_stage
from praj.workflow.stages import parse as parse_stage
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri


class _StubTextract:
    def __init__(self, job_id: str = "tx-123") -> None:
        self.job_id = job_id
        self.calls: list[dict] = []
        self.pages: list[dict] = []

    def start_document_analysis(self, **kwargs):
        self.calls.append(kwargs)
        return {"JobId": self.job_id}

    def get_document_analysis(self, **kwargs):
        # Single-page response by default; callers can override by pushing
        # dicts into self.pages.
        if self.pages:
            return self.pages.pop(0)
        return {
            "Blocks": [
                {
                    "Id": "b1", "BlockType": "LINE", "Text": "hello",
                    "Page": 1,
                    "Geometry": {"BoundingBox": {"Left": 0.1, "Top": 0.2,
                                                   "Width": 0.3, "Height": 0.04}},
                }
            ]
        }


class _StubSfn:
    def __init__(self) -> None:
        self.success: list[dict] = []
        self.failure: list[dict] = []

    def send_task_success(self, **kw):
        self.success.append(kw)

    def send_task_failure(self, **kw):
        self.failure.append(kw)


@pytest.fixture(autouse=True)
def _reregister_parse():
    register_stage("parse", parse_stage._handler)
    yield


def _payload(**over):
    p = {
        "document_id": "d-1",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
        "async_parse": True,
        "task_token": "sfn-task-token-opaque-value",
        "source_uri": "s3://praj-ingest-dev/t1/d-1/raw.pdf",
    }
    p.update(over)
    return p


def test_parse_async_calls_textract_and_writes_pending_checkpoint():
    store = InMemoryCheckpointStore()
    textract = _StubTextract("tx-abc")
    out = dispatch(
        "parse",
        _payload(),
        deps={
            "checkpoint_store": store,
            "ingest_bucket": "praj-ingest-dev",
            "textract_client": textract,
            "textract_sns_topic_arn": "arn:aws:sns:us-east-1:111:praj-textract",
            "textract_role_arn": "arn:aws:iam::111:role/praj-textract",
        },
    )
    assert out["stage_result"]["status"] == "pending"
    assert out["textract_job_id"] == "tx-abc"

    # Textract call carries tenant+doc isolation.
    assert len(textract.calls) == 1
    kw = textract.calls[0]
    assert kw["DocumentLocation"]["S3Object"] == {
        "Bucket": "praj-ingest-dev", "Name": "t1/d-1/raw.pdf"
    }
    assert kw["JobTag"] == "t1:d-1"
    assert kw["NotificationChannel"]["SNSTopicArn"].startswith("arn:aws:sns:")
    assert kw["NotificationChannel"]["RoleArn"].startswith("arn:aws:iam:")
    # DeployH-34 (2026-12-02): OutputConfig MUST be absent. Textract
    # writes the OutputConfig result under its own service identity,
    # which requires a kms:Encrypt grant on the destination bucket's
    # CMK. We never consume that S3 write -- textract_completion_handler
    # paginates get_document_analysis(JobId=...) via the API. Removing
    # OutputConfig narrows the CMK blast radius (no Textract-service
    # grant needed on TenantKmsKey) and fixes staging's
    # InvalidS3ObjectException (confirmed via
    # scripts/probe_textract_outputconfig.ps1).
    assert "OutputConfig" not in kw, (
        "DeployH-34: Textract call must not include OutputConfig; "
        "results are fetched via get_document_analysis in the completion "
        "handler. If this starts failing, someone has reintroduced the "
        "OutputConfig path -- see Ch.8 DeployH-33/34 narrative."
    )
    assert kw["ClientRequestToken"]  # idempotency key present

    # parse_pending checkpoint carries the task token for the completion handler.
    uri = checkpoint_uri("praj-ingest-dev", "t1", "d-1", "parse_pending")
    assert uri in store._data
    pending = store._data[uri]
    assert pending["task_token"] == "sfn-task-token-opaque-value"
    assert pending["textract_job_id"] == "tx-abc"
    assert pending["tenant_id"] == "t1"
    assert pending["document_id"] == "d-1"
    assert store.tags[uri]["prajai:tenant"] == "t1"


def test_parse_async_missing_task_token_raises():
    # DeployH-20 (2026-12-01): the dispatcher no longer trips this case --
    # it moved the "required when async_parse=True" check out of
    # validate_payload because IngestLambda sets async_parse=True on the
    # initial payload, and every state before ParseAsync would have been
    # rejected at the dispatcher boundary. The parse stage handler
    # (parse.py:109-110) is now the single enforcement point and raises
    # ValueError("async parse requires payload['task_token'] from SFN").
    from praj.workflow.stage_dispatcher import StagePayloadError
    with pytest.raises((ValueError, StagePayloadError), match="task_token"):
        dispatch(
            "parse",
            _payload(task_token=None),
            deps={
                "checkpoint_store": InMemoryCheckpointStore(),
                "textract_client": _StubTextract(),
                "textract_sns_topic_arn": "arn:aws:sns:us-east-1:111:x",
                "textract_role_arn": "arn:aws:iam::111:role/x",
            },
        )


def test_parse_async_requires_s3_source_uri():
    with pytest.raises(ValueError, match="s3://"):
        dispatch(
            "parse",
            _payload(source_uri="upload://local.pdf"),
            deps={
                "checkpoint_store": InMemoryCheckpointStore(),
                "textract_client": _StubTextract(),
                "textract_sns_topic_arn": "arn:aws:sns:us-east-1:111:x",
                "textract_role_arn": "arn:aws:iam::111:role/x",
            },
        )


def test_completion_handler_loads_pending_and_sends_task_success():
    store = InMemoryCheckpointStore()
    # Seed parse_pending as if parse stage wrote it (handler sets its own
    # tenant ContextVar inside _process_one; seeding needs it too).
    from praj.data.tenancy import set_current_tenant
    from praj.workflow.stages import _checkpoint
    set_current_tenant("t1")
    _checkpoint.write(
        store, "praj-ingest-dev",
        tenant_id="t1", document_id="d-1", stage="parse_pending",
        obj={"task_token": "task-xyz", "textract_job_id": "tx-1",
             "tenant_id": "t1", "document_id": "d-1", "started_at": "now"},
    )
    set_current_tenant(None)
    textract = _StubTextract("tx-1")
    sfn = _StubSfn()
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "tx-1", "Status": "SUCCEEDED", "JobTag": "t1:d-1",
    })}}]}

    import os
    os.environ["PRAJ_INGEST_BUCKET"] = "praj-ingest-dev"
    result = tch.handler(event, None, clients=(textract, sfn, store))

    assert result == {"ok": True, "block_count": 1}
    assert len(sfn.success) == 1
    sent = sfn.success[0]
    assert sent["taskToken"] == "task-xyz"
    out = json.loads(sent["output"])
    assert out["tenant_id"] == "t1"
    assert out["document_id"] == "d-1"
    assert out["stage_result"]["status"] == "ok"
    # parse.json written in the sync-branch shape.
    parse_uri = checkpoint_uri("praj-ingest-dev", "t1", "d-1", "parse")
    assert parse_uri in store._data
    assert store._data[parse_uri]["parser"] == "textract"
    assert store._data[parse_uri]["block_count"] == 1


def test_completion_handler_sends_task_failure_on_textract_failure():
    store = InMemoryCheckpointStore()
    from praj.data.tenancy import set_current_tenant
    from praj.workflow.stages import _checkpoint
    set_current_tenant("t1")
    _checkpoint.write(
        store, "praj-ingest-dev",
        tenant_id="t1", document_id="d-1", stage="parse_pending",
        obj={"task_token": "task-xyz", "textract_job_id": "tx-1",
             "tenant_id": "t1", "document_id": "d-1", "started_at": "now"},
    )
    set_current_tenant(None)
    sfn = _StubSfn()
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "tx-1", "Status": "FAILED", "JobTag": "t1:d-1",
    })}}]}
    import os
    os.environ["PRAJ_INGEST_BUCKET"] = "praj-ingest-dev"
    result = tch.handler(event, None, clients=(_StubTextract(), sfn, store))
    assert result == {"ok": False, "status": "FAILED"}
    assert len(sfn.failure) == 1 and sfn.failure[0]["taskToken"] == "task-xyz"


def test_completion_handler_rejects_missing_jobtag():
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "tx-1", "Status": "SUCCEEDED", "JobTag": "badtag",
    })}}]}
    with pytest.raises(ValueError, match="JobTag"):
        tch.handler(event, None, clients=(_StubTextract(), _StubSfn(), InMemoryCheckpointStore()))
