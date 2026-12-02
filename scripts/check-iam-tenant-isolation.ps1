<#
.SYNOPSIS
    Read-only IAM tenant-isolation simulator for the Praj DeployH-28 model.

.DESCRIPTION
    Exercises IAM via `aws iam simulate-principal-policy` against the
    deployed roles. Positive cases MUST allow; negative (cross-tenant)
    cases MUST deny. The script itself is strictly read-only -- no IAM
    mutation, no resource writes.

    What it checks (AppStageExecutionRole + LambdaExecutionRole):

      POS-1  s3:PutObject with correct tenant tag + session tag       -> allowed
      POS-2  s3:GetObject on correctly-tagged object                  -> allowed
      POS-5  LambdaExecutionRole sts:AssumeRole with tenant tag       -> allowed
      POS-6  LambdaExecutionRole iam:PassRole on TextractPublishRole  -> allowed
      POS-7  LambdaExecutionRole states:SendTaskSuccess on "*"        -> allowed
      NEG-1  s3:PutObject with WRONG tenant tag on request            -> denied
      NEG-2  s3:GetObject on object tagged for a DIFFERENT tenant     -> denied
      NEG-4  LambdaExecutionRole sts:AssumeRole WITHOUT tenant tag    -> denied
      NEG-5  LambdaExecutionRole iam:PassRole on arbitrary role       -> denied

.PARAMETER AwsProfile
    AWS CLI profile. Default: praj.

.PARAMETER ExpectedAccount
    Account the stack lives in. Default: 382876614179.

.PARAMETER Region
    AWS region. Default: us-east-1.

.PARAMETER Env
    Stack env tag. Default: staging.

.PARAMETER Tenant
    Tenant identity used for positive cases. Default: t-alpha.

.PARAMETER OtherTenant
    Second tenant identity used for cross-tenant negative cases. Default: t-beta.

.NOTES
    Strictly read-only. Uses only iam:Simulate* APIs. No resource creation,
    no policy editing, no principal mutation. Safe to run against prod.
#>
[CmdletBinding()]
param(
    [string] $AwsProfile      = 'praj',
    [string] $ExpectedAccount = '382876614179',
    [string] $Region          = 'us-east-1',
    [string] $Env             = 'staging',
    [string] $Tenant          = 't-alpha',
    [string] $OtherTenant     = 't-beta'
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$env:AWS_PROFILE = $AwsProfile

Write-Host "[anchor] AWS_PROFILE      = $AwsProfile"
Write-Host "[anchor] expected account = $ExpectedAccount"
Write-Host "[anchor] env              = $Env"
Write-Host "[anchor] positive tenant  = $Tenant"
Write-Host "[anchor] negative tenant  = $OtherTenant"
Write-Host ""

$script:AwsErrors = New-Object System.Collections.ArrayList

function Script:Invoke-AwsJson {
    param([string]$Label, [string[]]$Arguments)
    $stdoutFile = [System.IO.Path]::GetTempFileName()
    $stderrFile = [System.IO.Path]::GetTempFileName()
    $ec = -1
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
        $msg = ($stderr -replace '\s+', ' ').Trim()
        if ($msg.Length -gt 300) { $msg = $msg.Substring(0, 300) + '...' }
        [void]$script:AwsErrors.Add("[$Label] exit=$ec :: $msg")
        return $null
    }
    try { return $stdout | ConvertFrom-Json } catch {
        [void]$script:AwsErrors.Add("[$Label] non-JSON stdout")
        return $null
    }
}

# ---------------------------------------------------------------- identity
Write-Host "==[0] sts:GetCallerIdentity==" -ForegroundColor Cyan
$id = Script:Invoke-AwsJson -Label '0-identity' `
    -Arguments @('--no-cli-pager','sts','get-caller-identity','--region',$Region,'--output','json')
if (-not $id) { throw "cannot resolve identity" }
if ($id.Account -ne $ExpectedAccount) {
    throw "wrong account: $($id.Account) != $ExpectedAccount"
}
Write-Host "  OK: $($id.Arn)" -ForegroundColor Green

$StageRoleArn       = "arn:aws:iam::${ExpectedAccount}:role/praj-${Env}-app-stage-execution"
$TextractPublishArn = "arn:aws:iam::${ExpectedAccount}:role/praj-${Env}-textract-publish"
$IngestBucketArn    = "arn:aws:s3:::praj-${Env}-${ExpectedAccount}-ingest"

# Resolve the auto-named LambdaExecutionRole ARN via list-roles filter.
$LambdaRoleActual = $null
$allRoles = Script:Invoke-AwsJson -Label '0-list-roles' `
    -Arguments @('--no-cli-pager','iam','list-roles','--output','json')
if ($allRoles) {
    $match = $allRoles.Roles | Where-Object { $_.RoleName -like "praj-${Env}-LambdaExecutionRole-*" } | Select-Object -First 1
    if ($match) { $LambdaRoleActual = $match.Arn }
}
if (-not $LambdaRoleActual) {
    Write-Host "  cannot resolve LambdaExecutionRole ARN (list-roles)" -ForegroundColor Yellow
    throw "LambdaExecutionRole ARN not found"
}
Write-Host "  resolved LambdaExecutionRole: $LambdaRoleActual"
Write-Host ""

# ---------------------------------------------------------------- simulate helper
function Script:Simulate-Principal {
    param(
        [string]$Label,
        [string]$PrincipalArn,
        [string[]]$ActionNames,
        [string]$ResourceArn,
        [string]$Expected,  # 'allowed' | 'denied'
        [hashtable]$Context = @{}
    )
    $simArgs = @(
        '--no-cli-pager','iam','simulate-principal-policy',
        '--policy-source-arn', $PrincipalArn,
        '--action-names'
    ) + $ActionNames + @(
        '--resource-arns', $ResourceArn,
        '--output','json'
    )
    foreach ($k in $Context.Keys) {
        $simArgs += @('--context-entries', "ContextKeyName=$k,ContextKeyValues=$($Context[$k]),ContextKeyType=string")
    }
    $resp = Script:Invoke-AwsJson -Label $Label -Arguments $simArgs
    if (-not $resp) { return @{ Label = $Label; Expected = $Expected; Actual = 'error'; Pass = $false } }
    $decision = $resp.EvaluationResults[0].EvalDecision
    $pass = if ($Expected -eq 'allowed') {
        $decision -in @('allowed')
    } else {
        $decision -in @('explicitDeny','implicitDeny')
    }
    return @{ Label = $Label; Expected = $Expected; Actual = $decision; Pass = $pass }
}

$results = @()

# POS-1: s3:PutObject with correct tenant tag + session tag on stage role
$results += Script:Simulate-Principal `
    -Label 'POS-1-s3PutObject-tagged' `
    -PrincipalArn $StageRoleArn `
    -ActionNames @('s3:PutObject','s3:PutObjectTagging') `
    -ResourceArn "$IngestBucketArn/checkpoints/$Tenant/doc-1/arrival.json" `
    -Expected 'allowed' `
    -Context @{
        'aws:PrincipalTag/tenant_id' = $Tenant
        's3:RequestObjectTag/prajai:tenant' = $Tenant
    }

# POS-2: s3:GetObject on correctly-tagged object
$results += Script:Simulate-Principal `
    -Label 'POS-2-s3GetObject-tagged' `
    -PrincipalArn $StageRoleArn `
    -ActionNames @('s3:GetObject') `
    -ResourceArn "$IngestBucketArn/checkpoints/$Tenant/doc-1/parse.json" `
    -Expected 'allowed' `
    -Context @{
        'aws:PrincipalTag/tenant_id' = $Tenant
        's3:ExistingObjectTag/prajai:tenant' = $Tenant
    }

# POS-5: Lambda role sts:AssumeRole on stage role with tenant tag
$results += Script:Simulate-Principal `
    -Label 'POS-5-stsAssumeRole-with-tag' `
    -PrincipalArn $LambdaRoleActual `
    -ActionNames @('sts:AssumeRole','sts:TagSession') `
    -ResourceArn $StageRoleArn `
    -Expected 'allowed' `
    -Context @{
        'aws:RequestTag/tenant_id' = $Tenant
        'sts:TagKeys' = 'tenant_id'
    }

# POS-6: Lambda role iam:PassRole on TextractPublishRole with textract service
$results += Script:Simulate-Principal `
    -Label 'POS-6-iamPassRole-textract' `
    -PrincipalArn $LambdaRoleActual `
    -ActionNames @('iam:PassRole') `
    -ResourceArn $TextractPublishArn `
    -Expected 'allowed' `
    -Context @{
        'iam:PassedToService' = 'textract.amazonaws.com'
    }

# POS-7: Lambda role states:SendTaskSuccess on "*"
$results += Script:Simulate-Principal `
    -Label 'POS-7-sfnCallback' `
    -PrincipalArn $LambdaRoleActual `
    -ActionNames @('states:SendTaskSuccess','states:SendTaskFailure') `
    -ResourceArn '*' `
    -Expected 'allowed'

# NEG-1: s3:PutObject with WRONG tenant tag on request
$results += Script:Simulate-Principal `
    -Label 'NEG-1-s3PutObject-wrongtag' `
    -PrincipalArn $StageRoleArn `
    -ActionNames @('s3:PutObject') `
    -ResourceArn "$IngestBucketArn/checkpoints/$Tenant/doc-1/arrival.json" `
    -Expected 'denied' `
    -Context @{
        'aws:PrincipalTag/tenant_id' = $Tenant
        's3:RequestObjectTag/prajai:tenant' = $OtherTenant
    }

# NEG-2: s3:GetObject on object tagged for a DIFFERENT tenant
$results += Script:Simulate-Principal `
    -Label 'NEG-2-s3GetObject-cross-tenant' `
    -PrincipalArn $StageRoleArn `
    -ActionNames @('s3:GetObject') `
    -ResourceArn "$IngestBucketArn/checkpoints/$OtherTenant/doc-1/parse.json" `
    -Expected 'denied' `
    -Context @{
        'aws:PrincipalTag/tenant_id' = $Tenant
        's3:ExistingObjectTag/prajai:tenant' = $OtherTenant
    }

# NEG-4: Lambda role sts:AssumeRole WITHOUT tenant tag
$results += Script:Simulate-Principal `
    -Label 'NEG-4-stsAssumeRole-no-tag' `
    -PrincipalArn $LambdaRoleActual `
    -ActionNames @('sts:AssumeRole') `
    -ResourceArn $StageRoleArn `
    -Expected 'denied'

# NEG-5: Lambda role iam:PassRole on arbitrary role
$results += Script:Simulate-Principal `
    -Label 'NEG-5-iamPassRole-arbitrary' `
    -PrincipalArn $LambdaRoleActual `
    -ActionNames @('iam:PassRole') `
    -ResourceArn "arn:aws:iam::${ExpectedAccount}:role/some-other-role" `
    -Expected 'denied'

# ---------------------------------------------------------------- report
Write-Host ""
Write-Host "==[results]==" -ForegroundColor Cyan
foreach ($r in $results) {
    $icon = if ($r.Pass) { 'PASS' } else { 'FAIL' }
    $color = if ($r.Pass) { 'Green' } else { 'Red' }
    $line = "  [{0}] {1} expected={2} actual={3}" -f $icon, $r.Label.PadRight(32), $r.Expected.PadRight(8), $r.Actual
    Write-Host $line -ForegroundColor $color
}

$failCount = ($results | Where-Object { -not $_.Pass }).Count
$totalCount = $results.Count
Write-Host ""
$summary = "==[summary]== pass={0} fail={1} total={2}" -f ($totalCount - $failCount), $failCount, $totalCount
Write-Host $summary -ForegroundColor $(if ($failCount -eq 0) { 'Green' } else { 'Red' })

if (@($script:AwsErrors).Count -gt 0) {
    Write-Host ""
    Write-Host "==[aws-cli-errors]==" -ForegroundColor Yellow
    $script:AwsErrors | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
}
if ($failCount -gt 0) { exit 2 }
