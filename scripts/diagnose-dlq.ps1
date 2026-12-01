<#
.SYNOPSIS
    Read-only DLQ + IngestLambda log correlator for Praj staging.

.DESCRIPTION
    Peeks DLQ messages with visibility-timeout=0 (immediately re-visible,
    never consumed) and pulls IngestLambda CloudWatch logs scoped to each
    message's SentTimestamp window so the operator can correlate every
    failed S3 notification to its handler traceback.

    Strictly read-only except for the sqs:ReceiveMessage call, which is
    non-consuming at visibility-timeout=0. Does NOT delete, purge, or
    redrive messages. Does NOT mutate IAM, Lambda, or Step Functions.

.PARAMETER AwsProfile
    AWS CLI profile. Default: praj.

.PARAMETER ExpectedAccount
    Account the staging stack lives in. Default: 382876614179.
    The script aborts if sts:GetCallerIdentity returns a different account.

.PARAMETER Region
    AWS region. Default: us-east-1.

.PARAMETER WindowMinutes
    Minutes +/- around each message's SentTimestamp to pull Lambda logs.
    Default: 2.
#>
[CmdletBinding()]
param(
    [string] $AwsProfile      = 'praj',
    [string] $ExpectedAccount = '382876614179',
    [string] $Region          = 'us-east-1',
    [int]    $WindowMinutes   = 2
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$env:AWS_PROFILE = $AwsProfile
Write-Host "[anchor] AWS_PROFILE      = $AwsProfile"
Write-Host "[anchor] expected account = $ExpectedAccount"
Write-Host "[anchor] region           = $Region"
Write-Host "[anchor] log window       = +/- $WindowMinutes min per DLQ message"
Write-Host ""

$script:AwsErrors = New-Object System.Collections.ArrayList

function Script:Invoke-AwsRaw {
    param(
        [Parameter(Mandatory)] [string]   $Label,
        [Parameter(Mandatory)] [string[]] $Arguments
    )
    # Start-Process with explicit stdout/stderr files bypasses PS 5.1's
    # NativeCommandError auto-wrap: aws stderr goes to its own file, never
    # into PS's error stream.
    $stdoutFile = [System.IO.Path]::GetTempFileName()
    $stderrFile = [System.IO.Path]::GetTempFileName()
    $ec     = -1
    $stdout = ''
    $stderr = ''
    try {
        $p = Start-Process -FilePath aws -ArgumentList $Arguments `
            -NoNewWindow -Wait -PassThru `
            -RedirectStandardOutput $stdoutFile `
            -RedirectStandardError  $stderrFile
        $ec = $p.ExitCode
        if (Test-Path $stdoutFile) { $stdout = Get-Content $stdoutFile -Raw -ErrorAction SilentlyContinue }
        if (Test-Path $stderrFile) { $stderr = Get-Content $stderrFile -Raw -ErrorAction SilentlyContinue }
    } finally {
        Remove-Item $stdoutFile -Force -ErrorAction SilentlyContinue
        Remove-Item $stderrFile -Force -ErrorAction SilentlyContinue
    }
    if ($ec -ne 0) {
        $blob = if ($stderr) { $stderr } else { $stdout }
        $flat = ($blob -replace '\s+', ' ').Trim()
        if ($flat.Length -gt 600) { $flat = $flat.Substring(0, 600) + '...' }
        [void]$script:AwsErrors.Add("[$Label] aws exit=$ec :: $flat")
        return $null
    }
    return $stdout
}

function Script:Invoke-AwsJson {
    param([string]$Label, [string[]]$Arguments)
    $raw = Script:Invoke-AwsRaw -Label $Label -Arguments $Arguments
    if (-not $raw) { return $null }
    try { return $raw | ConvertFrom-Json } catch {
        $flat = ($raw -replace '\s+', ' ').Trim()
        if ($flat.Length -gt 200) { $flat = $flat.Substring(0, 200) + '...' }
        [void]$script:AwsErrors.Add("[$Label] non-JSON stdout: $flat")
        return $null
    }
}

# =================================================================
# [0] Verify identity + account
# =================================================================
Write-Host "==[0] sts:GetCallerIdentity (profile=$AwsProfile)==" -ForegroundColor Cyan
$id = Script:Invoke-AwsJson -Label '0-identity' `
    -Arguments @('--no-cli-pager','sts','get-caller-identity','--region',$Region,'--output','json')
if (-not $id) {
    Write-Host "  <<< cannot resolve identity via profile '$AwsProfile' >>>" -ForegroundColor Red
    $script:AwsErrors | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    throw "identity check failed; is profile '$AwsProfile' configured?"
}
"  Account : $($id.Account)"
"  Arn     : $($id.Arn)"
"  UserId  : $($id.UserId)"
if ($id.Account -ne $ExpectedAccount) {
    Write-Host ""
    Write-Host "  <<< WRONG ACCOUNT: $($id.Account) != expected $ExpectedAccount >>>" -ForegroundColor Red
    throw "profile '$AwsProfile' resolved to account $($id.Account); expected $ExpectedAccount"
}
Write-Host "  OK account matches." -ForegroundColor Green
Write-Host ""

# Per CFN template (infra/cloudformation/main.yaml) with Env=staging.
$dlqName  = 'praj-staging-ingest-dlq'
$logGroup = '/aws/lambda/praj-staging-ingest'

# =================================================================
# [1] DLQ url + attributes
# =================================================================
Write-Host "==[1] DLQ URL + depth==" -ForegroundColor Cyan
$dlqUrlRaw = Script:Invoke-AwsRaw -Label '1-dlq-url' `
    -Arguments @('--no-cli-pager','sqs','get-queue-url','--queue-name',$dlqName,
                 '--region',$Region,'--query','QueueUrl','--output','text')
if (-not $dlqUrlRaw) { throw "cannot resolve DLQ url for '$dlqName'" }
$dlqUrl = ($dlqUrlRaw -replace '\s+', '').Trim()
"  dlq url = $dlqUrl"

$attrs = Script:Invoke-AwsJson -Label '1-dlq-attrs' `
    -Arguments @('--no-cli-pager','sqs','get-queue-attributes',
                 '--queue-url',$dlqUrl,
                 '--attribute-names','ApproximateNumberOfMessages',
                                     'ApproximateNumberOfMessagesNotVisible',
                                     'ApproximateNumberOfMessagesDelayed',
                 '--region',$Region,'--output','json')
if ($attrs) { $attrs.Attributes | Format-List }
Write-Host ""

# =================================================================
# [2] Peek DLQ messages (visibility-timeout=0; non-consuming)
# =================================================================
Write-Host "==[2] DLQ message peek (visibility-timeout=0, 3 polls)==" -ForegroundColor Cyan
Write-Host "       messages are NOT deleted; they remain in the queue."

$peeked = [ordered]@{}
for ($i = 0; $i -lt 3; $i++) {
    $rcv = Script:Invoke-AwsJson -Label "2-receive-poll$i" `
        -Arguments @('--no-cli-pager','sqs','receive-message',
                     '--queue-url',$dlqUrl,
                     '--visibility-timeout','0',
                     '--max-number-of-messages','10',
                     '--wait-time-seconds','3',
                     '--attribute-names','All',
                     '--message-attribute-names','All',
                     '--region',$Region,'--output','json')
    if ($rcv -and $rcv.Messages) {
        foreach ($m in $rcv.Messages) {
            if (-not $peeked.Contains($m.MessageId)) {
                $peeked[$m.MessageId] = $m
            }
        }
    }
}
"  unique messages captured: $($peeked.Count)"
Write-Host ""

if ($peeked.Count -eq 0) {
    Write-Host "  <<< NO MESSAGES RECEIVED -- DLQ may be empty, or in-flight peek hiding them >>>" -ForegroundColor Yellow
}

$summaryRows = @()
$windows     = @()
$ix = 0
foreach ($mid in $peeked.Keys) {
    $ix++
    $m = $peeked[$mid]

    $sentMs   = 0
    $rcvCount = '?'
    if ($m.Attributes) {
        if ($m.Attributes.SentTimestamp)           { $sentMs   = [int64]$m.Attributes.SentTimestamp }
        if ($m.Attributes.ApproximateReceiveCount) { $rcvCount = $m.Attributes.ApproximateReceiveCount }
    }
    $sentUtc = ([DateTime]'1970-01-01Z').AddMilliseconds($sentMs)

    # Parse body as an S3 event notification.
    $bodyJson  = $null
    try { $bodyJson = $m.Body | ConvertFrom-Json } catch { }
    $s3Key     = '<unparseable>'
    $s3Bucket  = '<unparseable>'
    $eventName = ''
    $eventTime = ''
    if ($bodyJson -and $bodyJson.Records -and @($bodyJson.Records).Count -gt 0) {
        $r0        = $bodyJson.Records[0]
        $s3Bucket  = $r0.s3.bucket.name
        $s3Key     = [System.Uri]::UnescapeDataString([string]$r0.s3.object.key)
        $eventName = $r0.eventName
        $eventTime = $r0.eventTime
    }

    $summaryRows += [pscustomobject]@{
        '#'       = $ix
        MsgId     = if ($mid.Length -ge 8) { $mid.Substring(0, 8) + '...' } else { $mid }
        RcvCount  = $rcvCount
        SentUtc   = $sentUtc.ToString('yyyy-MM-ddTHH:mm:ssZ')
        EventName = $eventName
        S3Key     = $s3Key
    }

    $windows += [pscustomobject]@{
        Index    = $ix
        MsgId    = $mid
        S3Bucket = $s3Bucket
        S3Key    = $s3Key
        SentUtc  = $sentUtc
        StartMs  = [int64](($sentUtc.AddMinutes(-$WindowMinutes) - (Get-Date '1970-01-01Z')).TotalMilliseconds)
        EndMs    = [int64](($sentUtc.AddMinutes( $WindowMinutes) - (Get-Date '1970-01-01Z')).TotalMilliseconds)
    }

    Write-Host "--- message [$ix] id=$mid ---"
    $m | ConvertTo-Json -Depth 8 | Write-Host
    Write-Host ""
}

if ($summaryRows.Count -gt 0) {
    Write-Host "==[2.summary] DLQ message summary=="
    $summaryRows | Format-Table -AutoSize -Wrap
    Write-Host ""
}

# =================================================================
# [3] IngestLambda logs per message window (complete, unfiltered)
# =================================================================
Write-Host "==[3] IngestLambda logs per message window (+/- $WindowMinutes min, UNFILTERED)==" -ForegroundColor Cyan
if ($windows.Count -eq 0) {
    Write-Host "  (no windows to correlate)" -ForegroundColor Yellow
} else {
    foreach ($w in $windows) {
        Write-Host ""
        Write-Host "--- window [$($w.Index)] key=$($w.S3Key) sent=$($w.SentUtc.ToString('o')) ---" -ForegroundColor Cyan
        $logs = Script:Invoke-AwsJson -Label "3-logs-w$($w.Index)" `
            -Arguments @('--no-cli-pager','logs','filter-log-events',
                         '--log-group-name',$logGroup,
                         '--start-time',"$($w.StartMs)",
                         '--end-time',  "$($w.EndMs)",
                         '--region',$Region,'--output','json')
        if ($null -eq $logs) {
            Write-Host "  (log fetch failed; see errors at end)" -ForegroundColor Yellow
            continue
        }
        if (-not $logs.events -or @($logs.events).Count -eq 0) {
            Write-Host "  <<< NO LOG EVENTS in this window >>>" -ForegroundColor Red
            continue
        }
        "  total events in window: $(@($logs.events).Count)"
        # Complete, unfiltered dump -- operator asked for complete error logs.
        foreach ($e in $logs.events) {
            $ts  = ([DateTime]'1970-01-01Z').AddMilliseconds($e.timestamp).ToString('HH:mm:ss.fff')
            $msg = ($e.message -replace "`r`n", "`n").TrimEnd()
            "  [$ts] $msg"
        }
    }
}
Write-Host ""

# =================================================================
# [errors]
# =================================================================
Write-Host "==[errors] AWS CLI failures during this run==" -ForegroundColor Cyan
if (@($script:AwsErrors).Count -eq 0) {
    Write-Host "  (none)" -ForegroundColor Green
} else {
    $script:AwsErrors | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
}

Write-Host ""
Write-Host "Reminder: DLQ messages were NOT deleted. No fix has been applied." -ForegroundColor Green
