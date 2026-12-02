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

$StageRoleName      = "praj-${Env}-app-stage-execution"
$StageRoleArn       = "arn:aws:iam::${ExpectedAccount}:role/$StageRoleName"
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
Write-Host "  resolved LambdaExecutionRole:   $LambdaRoleActual"

# Pre-flight on AppStageExecutionRole. Must exist AND carry the DeployH-28
# inline policy (eight tenant-conditional Sids). This catches the failure
# mode where the role exists but the inline policy was not attached by CFN
# -- which manifests as POS-1/POS-2 implicitDeny and misleads the reviewer
# into thinking the wrong role is being tested.
$stageRoleGet = Script:Invoke-AwsJson -Label '0-get-stage-role' `
    -Arguments @('--no-cli-pager','iam','get-role','--role-name',$StageRoleName,'--output','json')
if (-not $stageRoleGet) {
    Write-Host "  AppStageExecutionRole: NOT FOUND ($StageRoleName)" -ForegroundColor Red
    Write-Host "  -> The stack has not applied DeployH-28 yet. Re-deploy with the" -ForegroundColor Yellow
    Write-Host "     latest commit and verify role existence via 'iam get-role --role-name $StageRoleName'" -ForegroundColor Yellow
    throw "AppStageExecutionRole missing"
}
Write-Host "  resolved AppStageExecutionRole: $($stageRoleGet.Role.Arn)"

$stageInlineList = Script:Invoke-AwsJson -Label '0-list-stage-role-policies' `
    -Arguments @('--no-cli-pager','iam','list-role-policies','--role-name',$StageRoleName,'--output','json')
$inlineNames = @()
if ($stageInlineList) { $inlineNames = @($stageInlineList.PolicyNames) }
if ($inlineNames.Count -eq 0) {
    Write-Host "  AppStageExecutionRole inline policies: <NONE>" -ForegroundColor Red
    Write-Host "  -> CFN may have created the role but failed to attach its" -ForegroundColor Yellow
    Write-Host "     inline policy; without the policy, simulate-principal-policy" -ForegroundColor Yellow
    Write-Host "     returns implicitDeny on every positive S3 case. Check the" -ForegroundColor Yellow
    Write-Host "     last CFN change-set for AppStageExecutionRole.Policies." -ForegroundColor Yellow
    throw "AppStageExecutionRole has no inline policy"
}
Write-Host "  AppStageExecutionRole inline policies: $($inlineNames -join ', ')"

# Confirm the policy has the DeployH-28 Sid set.
$inlineDoc = Script:Invoke-AwsJson -Label '0-get-stage-role-policy' `
    -Arguments @('--no-cli-pager','iam','get-role-policy',
                 '--role-name',$StageRoleName,
                 '--policy-name',$inlineNames[0],
                 '--output','json')
$expectedSids = @('S3ListBucketPrefixScoped','S3ReadTenantTagged',
                  'S3WriteRequireTenantTag','BedrockInvokeTenantScoped',
                  'KmsSignEvidencePack','KmsDataKey',
                  'TextractAsyncParse','ComprehendDetectPii')
$actualSids = @()
if ($inlineDoc) {
    foreach ($s in $inlineDoc.PolicyDocument.Statement) {
        if ($s.Sid) { $actualSids += $s.Sid }
    }
}
$missingSids = $expectedSids | Where-Object { $actualSids -notcontains $_ }
if (@($missingSids).Count -gt 0) {
    Write-Host "  AppStageExecutionRole inline policy missing Sids:" -ForegroundColor Red
    Write-Host "    expected: $($expectedSids -join ', ')" -ForegroundColor Red
    Write-Host "    actual:   $($actualSids -join ', ')" -ForegroundColor Red
    Write-Host "    missing:  $($missingSids -join ', ')" -ForegroundColor Red
    throw "AppStageExecutionRole inline policy incomplete"
}
Write-Host "  AppStageExecutionRole Sid set: 8/8 expected Sids present" -ForegroundColor Green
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
    # Shorthand context-entries format is fragile with context keys that
    # contain slashes and colons (e.g. "s3:RequestObjectTag/prajai:tenant").
    # Using one --context-entries flag per key with the shorthand form
    # keyed on explicit ContextKeyName / ContextKeyValues / ContextKeyType
    # tokens works reliably across CLI versions.
    foreach ($k in $Context.Keys) {
        $simArgs += @(
            '--context-entries',
            "ContextKeyName=$k,ContextKeyValues=$($Context[$k]),ContextKeyType=string"
        )
    }
    $resp = Script:Invoke-AwsJson -Label $Label -Arguments $simArgs
    # Short-name derived from the role ARN tail; shown in the result row
    # so the operator can confirm which role each case actually tested.
    $principalShort = ($PrincipalArn -split '/')[-1]
    if (-not $resp) {
        return @{
            Label      = $Label
            Expected   = $Expected
            Actual     = 'error'
            Pass       = $false
            Principal  = $principalShort
            Matched    = @()
        }
    }
    $eval = $resp.EvaluationResults[0]
    $decision = $eval.EvalDecision
    $pass = if ($Expected -eq 'allowed') {
        $decision -in @('allowed')
    } else {
        $decision -in @('explicitDeny','implicitDeny')
    }
    $matchedSids = @()
    if ($eval.MatchedStatements) {
        foreach ($m in $eval.MatchedStatements) {
            # MatchedStatements items have SourcePolicyId + SourcePolicyType.
            # When decision=implicitDeny the list is empty -- no statement
            # matched the action/resource combo.
            if ($m.SourcePolicyId) { $matchedSids += $m.SourcePolicyId }
        }
    }
    return @{
        Label      = $Label
        Expected   = $Expected
        Actual     = $decision
        Pass       = $pass
        Principal  = $principalShort
        Matched    = $matchedSids
    }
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
    # Row carries the principal short-name so the operator can visually
    # confirm each case tested the intended role (DeployH-28 post-review
    # feedback: the earlier output had no visible role selection and the
    # reviewer inferred the wrong role from implicitDeny outcomes).
    $line = "  [{0}] {1} principal={2} expected={3} actual={4}" -f `
        $icon, `
        $r.Label.PadRight(32), `
        $r.Principal.PadRight(36), `
        $r.Expected.PadRight(8), `
        $r.Actual
    Write-Host $line -ForegroundColor $color
    # Diagnostic depth: for a failed positive case, surface the matched
    # statement Sid set (empty => implicitDeny => no statement matched;
    # typically means the inline policy was not attached or the context
    # keys were not evaluated as expected).
    if (-not $r.Pass -and $r.Expected -eq 'allowed') {
        if (@($r.Matched).Count -eq 0) {
            $matchedText = '(no MatchedStatements -- implicitDeny; check inline policy attachment and context keys)'
        } else {
            $matchedText = $r.Matched -join ', '
        }
        Write-Host "         matched: $matchedText" -ForegroundColor Yellow
    }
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
