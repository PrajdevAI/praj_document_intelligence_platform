<#
.SYNOPSIS
  DeployH-33 cause-isolation probe. Calls Textract StartDocumentAnalysis
  with the same S3 PDF, SNS topic and PublishRole as parse.py, but lets
  the operator toggle OutputConfig on/off. A fresh ClientRequestToken
  (GUID) is generated every run to defeat Textract's 5-minute
  idempotency window.

.DESCRIPTION
  The probe runs under the operator's master profile (not
  AppStageExecutionRole, because the stage role's trust policy blocks
  any principal other than LambdaExecutionRole). That is fine for
  isolating the cause here: Textract's service-side CMK access is
  independent of the caller. If the probe fails under master, the issue
  cannot be AppStageExecutionRole-specific.

.USAGE
  # Run twice. First with OutputConfig off, then on.
  .\scripts\probe_textract_outputconfig.ps1 -IncludeOutputConfig:$false
  .\scripts\probe_textract_outputconfig.ps1 -IncludeOutputConfig:$true

.INTERPRETATION
  - A (no OutputConfig) succeeds AND B (with OutputConfig) fails
      -> OutputConfig is the cause. Tenant-safe fix: remove OutputConfig
         from parse.py entirely. We never read the Textract-written S3
         output (textract_completion_handler.py:105 uses the API via
         get_document_analysis). Revert DeployH-33 KMS grant.
  - Both A and B fail with InvalidS3ObjectException
      -> Textract service principal lacks kms:Decrypt on TenantKmsKey.
         DeployH-33 KMS grant is the correct fix; deploy it.
  - Both A and B succeed under master
      -> Issue is AppStageExecutionRole-specific. New hypothesis needed.

.PARAMETER IncludeOutputConfig
  If $true, include OutputConfig pointing at IngestBucket/checkpoints/.
  If $false, omit OutputConfig entirely (Textract will skip the S3 write).
#>
[CmdletBinding()]
param(
    [bool]$IncludeOutputConfig = $false,
    [string]$Profile = "praj",
    [string]$Region = "us-east-1",
    [string]$Account = "382876614179",
    [string]$Env = "staging",
    [string]$TenantId = "t-alpha",
    [string]$UploadKey = "uploads/t-alpha/e2e-b9d9ce12565e-e2e_invoice_a.pdf"
)

$ErrorActionPreference = "Stop"

$ingestBucket = "praj-$Env-$Account-ingest"
# DeployH-35 (2026-12-02): topic name begins with ``AmazonTextract``
# per the Textract async publish constraint.
$snsTopicArn = "arn:aws:sns:${Region}:${Account}:AmazonTextract-praj-${Env}-completion"
$publishRoleArn = "arn:aws:iam::${Account}:role/praj-${Env}-textract-publish"
$clientReqToken = ([guid]::NewGuid().ToString("N"))  # 32-char hex, matches regex
$jobTag = "${TenantId}:${clientReqToken}"

Write-Host "Probe config:"
Write-Host "  IncludeOutputConfig = $IncludeOutputConfig"
Write-Host "  ClientRequestToken  = $clientReqToken"
Write-Host "  DocumentLocation    = s3://$ingestBucket/$UploadKey"
Write-Host "  NotificationChannel = $snsTopicArn"
Write-Host "  PublishRoleArn      = $publishRoleArn"
Write-Host ""

$cliArgs = @(
    "textract", "start-document-analysis",
    "--document-location", "S3Object={Bucket=$ingestBucket,Name=$UploadKey}",
    "--feature-types", "TABLES", "FORMS",
    "--notification-channel", "SNSTopicArn=$snsTopicArn,RoleArn=$publishRoleArn",
    "--job-tag", $jobTag,
    "--client-request-token", $clientReqToken,
    "--region", $Region,
    "--profile", $Profile,
    "--no-cli-pager",
    "--output", "json"
)

if ($IncludeOutputConfig) {
    $outputPrefix = "checkpoints/$TenantId/$clientReqToken/textract_raw/"
    $cliArgs += @("--output-config", "S3Bucket=$ingestBucket,S3Prefix=$outputPrefix")
}

Write-Host "Invoking Textract..."
$response = & aws @cliArgs 2>&1
$exit = $LASTEXITCODE

Write-Host ""
Write-Host "Exit code: $exit"
Write-Host "Response:"
$response | ForEach-Object { Write-Host "  $_" }

if ($exit -eq 0) {
    Write-Host ""
    Write-Host "SUCCESS -- Textract accepted the call." -ForegroundColor Green
    Write-Host "A JobId was returned. Textract is now processing the PDF async."
    Write-Host "The SNS completion event will fire when it finishes."
} else {
    Write-Host ""
    Write-Host "FAILURE -- Textract rejected the call." -ForegroundColor Red
    Write-Host "See response above for the specific error class."
}
