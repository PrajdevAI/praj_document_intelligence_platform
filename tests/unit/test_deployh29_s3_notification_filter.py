"""DeployH-29 regression guard (2026-12-02) -- S3->SQS feedback-loop fix.

In staging on 2026-12-02 the IngestQueue depth grew to 51,498 messages
because the S3 notification was not prefix-filtered. Every checkpoint
write by the pipeline (arrival.json, parse.json, ledger.json, ...) at
checkpoints/<tenant>/<doc>/* fired a new s3:ObjectCreated event, which
triggered IngestLambda, which started a new SFN execution, which wrote
more checkpoints, exponentially. The feedback loop ran for hours.

Two invariants close the loop and are guarded here:

1. CFN ``IngestBucket.NotificationConfiguration.QueueConfigurations[0]``
   has a ``Filter.S3Key.Rules`` entry with ``Name=prefix, Value=uploads/``.
   This is the primary fix -- S3 only publishes events for objects
   under uploads/*.

2. The inline ``IngestLambda`` Python handler has the defence-in-depth
   guard ``if not key.startswith("uploads/"): continue`` so a future
   CFN drift or manual notification edit cannot re-open the loop.
"""
from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
CFN_PATH = REPO_ROOT / "infra" / "cloudformation" / "main.yaml"


class _CfnLoader(yaml.SafeLoader):
    pass


def _tag_ctor(loader, tag_suffix, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


_CfnLoader.add_multi_constructor("!", _tag_ctor)


def _cfn():
    return yaml.load(CFN_PATH.read_text(encoding="utf-8"), Loader=_CfnLoader)


def test_ingest_bucket_notification_is_prefix_filtered_to_uploads():
    """DeployH-29 invariant 1: S3 notification Filter scopes events to
    the uploads/ prefix only. Prevents feedback-loop from pipeline's
    own checkpoint/evidence writes."""
    tree = _cfn()
    bucket = tree["Resources"]["IngestBucket"]["Properties"]
    queue_cfgs = bucket["NotificationConfiguration"]["QueueConfigurations"]
    assert len(queue_cfgs) >= 1, "IngestBucket must have at least one QueueConfiguration"

    cfg = queue_cfgs[0]
    assert "Filter" in cfg, (
        "DeployH-29: IngestBucket QueueConfiguration must carry a Filter "
        "block to scope the trigger to uploads/*. Pre-fix this was missing "
        "and caused a 51K-message feedback loop in staging."
    )
    rules = cfg["Filter"]["S3Key"]["Rules"]
    assert len(rules) >= 1
    prefix_rule = next((r for r in rules if r.get("Name") == "prefix"), None)
    assert prefix_rule is not None, (
        "DeployH-29: Filter.S3Key.Rules must include a {Name: prefix} rule"
    )
    assert prefix_rule["Value"] == "uploads/", (
        f"DeployH-29: Filter prefix Value must be 'uploads/'; got "
        f"{prefix_rule['Value']!r}. Anything broader re-opens the "
        f"feedback loop against checkpoint / evidence writes."
    )


def test_ingest_lambda_inline_code_has_uploads_prefix_guard():
    """DeployH-29 invariant 2: defense-in-depth guard inside the inline
    IngestLambda handler. Even if the CFN Filter drifts or an operator
    manually removes it, the handler refuses non-uploads keys."""
    tree = _cfn()
    ingest_props = tree["Resources"]["IngestLambda"]["Properties"]
    code_zip = ingest_props["Code"]["ZipFile"]
    assert isinstance(code_zip, str)

    assert 'if not key.startswith("uploads/")' in code_zip, (
        "DeployH-29: IngestLambda inline handler missing the uploads/ "
        "prefix guard"
    )
    assert "ingest: skipping non-uploads key" in code_zip, (
        "DeployH-29: guard must log the skipped key for observability"
    )


def test_evidence_bucket_does_not_notify_ingest_queue():
    """Sanity: EvidenceBucket must not have a NotificationConfiguration
    pointing at the ingest queue. If it did, the pipeline's evidence
    writes would re-enter ingest via a different path."""
    tree = _cfn()
    evidence = tree["Resources"]["EvidenceBucket"]["Properties"]
    notif = evidence.get("NotificationConfiguration")
    if notif is None:
        return
    queue_cfgs = notif.get("QueueConfigurations") or []
    for cfg in queue_cfgs:
        queue = cfg.get("Queue", "")
        assert "IngestQueue" not in str(queue), (
            "EvidenceBucket must NOT notify the IngestQueue; evidence "
            "writes would re-enter ingest and recreate the feedback loop"
        )
