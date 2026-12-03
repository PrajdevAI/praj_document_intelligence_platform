"""Local reproducer for DeployH-32 Textract ParamValidationError.

Replicates the exact params praj/workflow/stages/parse.py sends to
textract.start_document_analysis, using a boto3 client in UNSIGNED
mode so botocore still does client-side validation but the HTTP call
never leaves the machine. If botocore raises ParamValidationError we
get the full message locally, no deploy needed.
"""
from __future__ import annotations

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ParamValidationError

client = boto3.client(
    "textract",
    region_name="us-east-1",
    config=Config(signature_version=UNSIGNED, retries={"max_attempts": 0}),
)

tenant_id = "t-alpha"
document_id = "cd1f9c0ca82641fbb8e5c6552a8b0a6e"
job_tag = f"{tenant_id}:{document_id}"
output_prefix = f"checkpoints/{tenant_id}/{document_id}/textract_raw/"
kwargs = {
    "DocumentLocation": {
        "S3Object": {
            "Bucket": "praj-staging-382876614179-ingest",
            "Name": f"uploads/{tenant_id}/e2e-b9d9ce12565e-e2e_invoice_a.pdf",
        },
    },
    "FeatureTypes": ["TABLES", "FORMS"],
    "NotificationChannel": {
        # DeployH-35 (2026-12-02): topic name must begin with
        # ``AmazonTextract`` or Textract silently drops publish.
        "SNSTopicArn": "arn:aws:sns:us-east-1:382876614179:AmazonTextract-praj-staging-completion",
        "RoleArn": "arn:aws:iam::382876614179:role/praj-staging-textract-publish",
    },
    "JobTag": job_tag,
    # DeployH-34: OutputConfig intentionally omitted -- parse.py no longer
    # sends it. The probe at probe_textract_outputconfig.ps1 confirmed
    # OutputConfig causes InvalidS3ObjectException on the CMK-encrypted
    # ingest bucket. output_prefix is retained above only so the diff
    # is clear; the call uses no OutputConfig.
    "ClientRequestToken": document_id,
}

try:
    client.start_document_analysis(**kwargs)
    print("REPRO: no ParamValidationError triggered client-side with these params")
except ParamValidationError as e:
    print("REPRO: HIT ParamValidationError:")
    print(str(e))
except Exception as e:  # noqa: BLE001 - diagnostic reproducer
    print(
        f"REPRO: param validation PASSED. Next-stage error: "
        f"{type(e).__name__}: {str(e)[:200]}"
    )
