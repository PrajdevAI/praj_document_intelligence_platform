<#
.SYNOPSIS
    Read-only diagnostic for the E2E "SFN never started within 2 min" failure.

.DESCRIPTION
    Walks the S3 -> SQS -> IngestLambda -> SfnExecutionRole -> DocumentPipeline
    chain and reports the first broken link. Every AWS call is a GET / List /
    Describe verb; nothing is written, deleted, re-uploaded, or re-invoked.
    AWS CLI exit codes are captured per call and surfaced in the summary.

    PS 5.1 compatible. --no-cli-pager on every aws call.

.PARAMETER LookbackMinutes
    Minutes of recent activity to inspect. Default: 60.

.PARAMETER Region
    AWS region. Default: us-east-1.

.PARAMETER Tenant
    Tenant id used to scope the "recent uploads" listing. Default: t-alpha.

.NOTES
    Strictly read-only. Follow-ups that would mutate state (restoring DLQ
    messages, re-enabling event source mappings, re-applying the bucket
    notification config) are intentionally NOT in this script.
#>
[CmdletBinding()]
param(
    [int]    $LookbackMinutes = 60,
    [string] $Region          = "us-east-1",
    [string] $Tenant          = "t-alpha"
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

if (-not (Test-Path .deploy/outputs.json)) {
    throw "run from repo root; .deploy/outputs.json must exist"
}

$script:Outputs = Get-Content .deploy/outputs.json -Raw | ConvertFrom-Json

function Script:Get-OutputValue([string]$Key) {
    $v = ($script:Outputs | Where-Object { $_.OutputKey -eq $Key }).OutputValue
    if ([string]::IsNullOrEmpty($v)) { throw "stack output '$Key' missing from .deploy/outputs.json" }
    return $v
}

$script:AwsErrors = New-Object System.Collections.ArrayList

function Script:Invoke-AwsRaw {
    param(
        [Parameter(Mandatory)] [string]   $Label,
        [Parameter(Mandatory)] [string[]] $Arguments
    )
    # Scope ErrorActionPreference=Continue around the native call: aws.exe
    # routinely writes informational text to stderr, and with Stop in effect
    # PowerShell wraps the pipeline as a NativeCommandError even on exit=0.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $errFile = [System.IO.Path]::GetTempFileName()
    try {
        $out = & aws @Arguments 2>$errFile | Out-String
        $ec  = $LASTEXITCODE
        $err = ''
        if (Test-Path $errFile) { $err = Get-Content $errFile -Raw -ErrorAction SilentlyContinue }
    } finally {
        $ErrorActionPreference = $prev
        if (Test-Path $errFile) { Remove-Item $errFile -Force -ErrorAction SilentlyContinue }
    }
    if ($ec -ne 0) {
        $blob = if ($err) { $err } else { $out }
        $flat = ($blob -replace '\s+', ' ').Trim()
        if ($flat.Length -gt 400) { $flat = $flat.Substring(0, 400) + '...' }
        [void]$script:AwsErrors.Add("[$Label] aws exit=$ec :: $flat")
        return $null
    }
    return $out
}

function Script:Invoke-AwsJson {
    param(
        [Parameter(Mandatory)] [string]   $Label,
        [Parameter(Mandatory)] [string[]] $Arguments
    )
    $raw = Script:Invoke-AwsRaw -Label $Label -Arguments $Arguments
    if (-not $raw) { return $null }
    try { return $raw | ConvertFrom-Json } catch {
        $flat = ($raw -replace '\s+', ' ').Trim()
        if ($flat.Length -gt 200) { $flat = $flat.Substring(0, 200) + '...' }
        [void]$script:AwsErrors.Add("[$Label] non-JSON stdout: $flat")
        return $null
    }
}

$ingestBucket   = Script:Get-OutputValue 'IngestBucketName'
$ingestQueueUrl = Script:Get-OutputValue 'IngestQueueUrl'
$smArn          = Script:Get-OutputValue 'DocumentPipelineArn'

# Per CFN template (infra/cloudformation/main.yaml) with Env=staging.
$ingestFn       = "praj-staging-ingest"
$ingestRoleName = "praj-staging-ingest-lambda"
$sfnRoleName    = "praj-staging-sfn-execution"
$dlqName        = "praj-staging-ingest-dlq"

$startUtc = ([DateTime]::UtcNow).AddMinutes(-$LookbackMinutes)
$startMs  = [int64](($startUtc - (Get-Date '1970-01-01Z')).TotalMilliseconds)
$startIso = $startUtc.ToString("o")

Write-Host "[diag-anchor] lookback      = $LookbackMinutes min (from $startIso)"
Write-Host "[diag-anchor] ingest-bucket = $ingestBucket"
Write-Host "[diag-anchor] ingest-queue  = $ingestQueueUrl"
Write-Host "[diag-anchor] state-machine = $smArn"
Write-Host ""

# [1] S3 bucket notification
Write-Host "==[1] S3 bucket notification configuration==" -ForegroundColor Cyan
$notif = Script:Invoke-AwsJson -Label '1-bucket-notif' `
    -Arguments @('--no-cli-pager','s3api','get-bucket-notification-configuration',
                 '--bucket',$ingestBucket,'--region',$Region,'--output','json')
if ($null -ne $notif) {
    if ($notif.QueueConfigurations) {
        $notif.QueueConfigurations | Format-List
    } elseif ($notif.PSObject.Properties.Name.Count -eq 0) {
        Write-Host "  <<< EMPTY NotificationConfiguration -- S3 WILL NOT FIRE SQS >>>" -ForegroundColor Red
    } else {
        Write-Host "  no QueueConfigurations. Payload:" -ForegroundColor Yellow
        $notif | ConvertTo-Json -Depth 5 -Compress
    }
}

# [2] IngestQueue depth
Write-Host "`n==[2] IngestQueue depth==" -ForegroundColor Cyan
$q = Script:Invoke-AwsJson -Label '2-ingest-queue' `
    -Arguments @('--no-cli-pager','sqs','get-queue-attributes',
                 '--queue-url',$ingestQueueUrl,
                 '--attribute-names','ApproximateNumberOfMessages',
                                     'ApproximateNumberOfMessagesNotVisible',
                                     'ApproximateNumberOfMessagesDelayed',
                 '--region',$Region,'--output','json')
if ($q) { $q.Attributes | Format-List }

# [3] IngestDLQ depth
Write-Host "`n==[3] IngestDLQ depth==" -ForegroundColor Cyan
$dlqRaw = Script:Invoke-AwsRaw -Label '3-dlq-url' `
    -Arguments @('--no-cli-pager','sqs','get-queue-url','--queue-name',$dlqName,
                 '--region',$Region,'--query','QueueUrl','--output','text')
if ($dlqRaw) {
    $dlqUrl = ($dlqRaw -replace '\s+', '').Trim()
    "  dlq url = $dlqUrl"
    $dlq = Script:Invoke-AwsJson -Label '3-dlq-attrs' `
        -Arguments @('--no-cli-pager','sqs','get-queue-attributes',
                     '--queue-url',$dlqUrl,
                     '--attribute-names','ApproximateNumberOfMessages',
                                         'ApproximateNumberOfMessagesNotVisible',
                     '--region',$Region,'--output','json')
    if ($dlq) { $dlq.Attributes | Format-List }
}

# [4] IngestLambda event source mapping
Write-Host "`n==[4] IngestLambda event-source mapping==" -ForegroundColor Cyan
$esm = Script:Invoke-AwsJson -Label '4-esm' `
    -Arguments @('--no-cli-pager','lambda','list-event-source-mappings',
                 '--function-name',$ingestFn,'--region',$Region,'--output','json')
if ($esm -and $esm.EventSourceMappings) {
    $esm.EventSourceMappings | ForEach-Object {
        [pscustomobject]@{
            UUID                 = $_.UUID.Substring(0, 8) + '...'
            State                = $_.State
            EventSourceArn       = $_.EventSourceArn
            LastProcessingResult = $_.LastProcessingResult
            BatchSize            = $_.BatchSize
            LastModified         = $_.LastModified
        }
    } | Format-Table -AutoSize -Wrap
} elseif ($esm) {
    Write-Host "  <<< NO EVENT SOURCE MAPPINGS on $ingestFn >>>" -ForegroundColor Red
}

# [5] IngestLambda IAM role + inline policies
Write-Host "`n==[5] IngestLambda IAM role + inline policies==" -ForegroundColor Cyan
$role = Script:Invoke-AwsJson -Label '5-role' `
    -Arguments @('--no-cli-pager','iam','get-role','--role-name',$ingestRoleName,'--output','json')
if ($role) {
    "  role arn: $($role.Role.Arn)"
    if ($role.Role.AssumeRolePolicyDocument.Statement) {
        "  trust:    $(($role.Role.AssumeRolePolicyDocument.Statement[0].Principal | ConvertTo-Json -Compress))"
    }
}
$policies = Script:Invoke-AwsJson -Label '5-policies' `
    -Arguments @('--no-cli-pager','iam','list-role-policies','--role-name',$ingestRoleName,'--output','json')
if ($policies) {
    "  inline policies: $(($policies.PolicyNames -join ', '))"
    if (@($policies.PolicyNames).Count -eq 0) {
        Write-Host "  <<< NO INLINE POLICIES -- IngestLambda cannot call sqs/sts/states/s3 >>>" -ForegroundColor Red
    }
}

# [6] IngestLambda recent CloudWatch log events (client-side filter for robustness)
Write-Host "`n==[6] IngestLambda recent logs (last $LookbackMinutes min)==" -ForegroundColor Cyan
$logs = Script:Invoke-AwsJson -Label '6-logs' `
    -Arguments @('--no-cli-pager','logs','filter-log-events',
                 '--log-group-name',"/aws/lambda/$ingestFn",
                 '--start-time',"$startMs",
                 '--region',$Region,'--output','json')
if ($null -ne $logs) {
    if ($logs.events -and @($logs.events).Count -gt 0) {
        $interesting = @($logs.events | Where-Object {
            $_.message -match 'ERROR|Exception|Traceback|AccessDenied|Task timed out|ValueError|START|REPORT|assume_role|StartExecution|invalid tenant'
        })
        "  total events in window: $(@($logs.events).Count)   interesting: $(@($interesting).Count)"
        $interesting | Select-Object -Last 40 | ForEach-Object {
            $ts  = ([DateTime]'1970-01-01Z').AddMilliseconds($_.timestamp).ToString('HH:mm:ss')
            $msg = ($_.message -replace '\s+', ' ').Trim()
            if ($msg.Length -gt 220) { $msg = $msg.Substring(0, 220) + '...' }
            "  [$ts] $msg"
        }
    } else {
        Write-Host "  <<< NO LOG EVENTS in last $LookbackMinutes min -- IngestLambda NEVER FIRED >>>" -ForegroundColor Red
        Write-Host "  Likely: bucket notification missing ([1]), ESM disabled ([4])," -ForegroundColor Yellow
        Write-Host "          or log group not created yet (deploy incomplete)." -ForegroundColor Yellow
    }
}

# [7] SfnExecutionRole existence + trust
Write-Host "`n==[7] SfnExecutionRole trust policy==" -ForegroundColor Cyan
$sfnRole = Script:Invoke-AwsJson -Label '7-sfn-role' `
    -Arguments @('--no-cli-pager','iam','get-role','--role-name',$sfnRoleName,'--output','json')
if ($sfnRole) {
    "  role arn: $($sfnRole.Role.Arn)"
    "  trust statements:"
    $sfnRole.Role.AssumeRolePolicyDocument.Statement | ForEach-Object {
        $p = if ($_.Principal.AWS)         { "AWS=$($_.Principal.AWS -join ',')" }
             elseif ($_.Principal.Service) { "Service=$($_.Principal.Service -join ',')" }
             else                          { ($_.Principal | ConvertTo-Json -Compress) }
        "    - Sid=$($_.Sid) Effect=$($_.Effect) Principal=$p Action=$($_.Action -join ',')"
    }
}

# [8] Recent SFN executions (bypass the test script's source_uri filter)
Write-Host "`n==[8] Recent SFN executions (any)==" -ForegroundColor Cyan
$execs = Script:Invoke-AwsJson -Label '8-executions' `
    -Arguments @('--no-cli-pager','stepfunctions','list-executions',
                 '--state-machine-arn',$smArn,'--max-items','10',
                 '--region',$Region,'--output','json')
if ($null -ne $execs) {
    if ($execs.executions -and @($execs.executions).Count -gt 0) {
        $rows = @()
        foreach ($e in $execs.executions) {
            $nameSuffix = if ($e.name.Length -ge 8) { $e.name.Substring(0, 8) } else { $e.name }
            $d = Script:Invoke-AwsJson -Label "8-describe-$nameSuffix" `
                -Arguments @('--no-cli-pager','stepfunctions','describe-execution',
                             '--execution-arn',$e.executionArn,'--region',$Region,'--output','json')
            $inp = $null
            if ($d -and $d.input) {
                try { $inp = $d.input | ConvertFrom-Json } catch { }
            }
            $rows += [pscustomobject]@{
                Status    = if ($d)   { $d.status }    else { '?' }
                Started   = if ($d)   { $d.startDate } else { '?' }
                SourceUri = if ($inp) { $inp.source_uri } else { '<unparseable>' }
                DocId     = if ($inp -and $inp.document_id) { $inp.document_id.Substring(0, 8) + '...' } else { '' }
            }
        }
        $rows | Format-Table -AutoSize -Wrap
    } else {
        Write-Host "  <<< NO SFN EXECUTIONS in recent history >>>" -ForegroundColor Red
        Write-Host "  Pipeline never got past the IngestLambda step." -ForegroundColor Yellow
    }
}

# [9] Recent uploads + tag check
Write-Host "`n==[9] Recent uploads under uploads/$Tenant/ + tag check==" -ForegroundColor Cyan
$listing = Script:Invoke-AwsJson -Label '9-uploads' `
    -Arguments @('--no-cli-pager','s3api','list-objects-v2',
                 '--bucket',$ingestBucket,'--prefix',"uploads/$Tenant/",
                 '--region',$Region,'--output','json')
if ($listing -and $listing.Contents) {
    $recent = @($listing.Contents | Where-Object {
        try { [DateTime]::Parse($_.LastModified).ToUniversalTime() -gt $startUtc } catch { $false }
    })
    "  recent objects in window: $(@($recent).Count)"
    if (@($recent).Count -gt 0) {
        $recent | Select-Object Key, Size, LastModified | Format-Table -AutoSize
        $sampleKey = $recent[0].Key
        "  sampling tag for: $sampleKey"
        $tag = Script:Invoke-AwsJson -Label '9-tag' `
            -Arguments @('--no-cli-pager','s3api','get-object-tagging',
                         '--bucket',$ingestBucket,'--key',$sampleKey,
                         '--region',$Region,'--output','json')
        if ($tag) { $tag.TagSet | Format-Table -AutoSize }
    } else {
        Write-Host "  <<< NO RECENT UPLOADS in last $LookbackMinutes min >>>" -ForegroundColor Yellow
    }
} elseif ($null -ne $listing) {
    Write-Host "  (no objects under uploads/$Tenant/)" -ForegroundColor Yellow
}

# AWS CLI error summary
Write-Host "`n==[errors] AWS CLI call failures during this run==" -ForegroundColor Cyan
if (@($script:AwsErrors).Count -eq 0) {
    Write-Host "  (none)" -ForegroundColor Green
} else {
    $script:AwsErrors | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
}

# Diagnostic key
Write-Host "`n==[key] mapping red flags to root causes==" -ForegroundColor Cyan
@"
  [1] EMPTY NotificationConfiguration -> S3 never fires SQS. CFN drift or retained-bucket surgery. STOP; do not re-upload.
  [2] Msgs>0 AND NotVisible==0        -> ESM not pulling (see [4]).
  [2] Msgs==0 AND [6] has START       -> IngestLambda fired; SFN start failed (see [6] for AccessDenied).
  [3] DLQ depth > 0                   -> handler exhausted maxReceiveCount=5. Peek with sqs receive-message --visibility-timeout 0.
  [4] State=Disabled                  -> operator or service disabled it; re-enable only after root cause.
  [4] LastProcessingResult='PROBLEM:*' -> permissions/handler gap; check [5] + [6].
  [5] No 'ingest-lambda-inline' in list-role-policies -> IAM drift; CFN apply did not carry the policy.
  [6] No events at all                 -> Lambda never invoked; walk back through [4] [2] [1].
  [6] AccessDeniedException on sts:AssumeRole -> IngestLambdaRole missing grant OR SfnExecutionRole trust missing IngestLambda ARN ([7]).
  [6] AccessDeniedException on states:StartExecution -> SfnExecutionRole inline policy missing the grant.
  [6] ValueError 'missing prajai:tenant tag' -> upload stripped the tag; see [9].
  [7] No TrustIngestLambdaWithTenantTag Sid OR wrong IngestLambda ARN -> DeployH-11 territory.
  [8] No executions                   -> confirms [6]; pipeline never started.
  [8] source_uri format != s3://<bucket>/<key> -> script's execution-discovery filter bug, not a pipeline bug.
  [9] No recent uploads               -> upload step itself failed; check -InputPath + permissions.
  [9] TagSet missing prajai:tenant    -> script's Invoke-S3Upload step stripped the tag.
"@
