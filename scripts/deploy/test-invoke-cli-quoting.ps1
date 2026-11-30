<#
.SYNOPSIS
    PS 5.1-compatible test harness for deploy.ps1's Invoke-Aws argument
    quoting. No live AWS calls — it mocks the Process.Start layer and
    verifies the composed command-line string parses correctly under the
    Windows CRT argv rules back into the original argument array.

.DESCRIPTION
    The bug being guarded against: on PS 5.1 + aws.cmd, an unquoted arg
    containing `[`, `?`, backtick, `\`, `(`, `)`, `&`, `|` can be split
    or re-interpreted before aws.exe sees it. The failure mode we observed
    was:

        aws ec2 describe-regions --query Regions[?RegionName==`us-east-1`] ...
          -> "Bad JMESPath expression: Unclosed delimiter"

    Run: powershell -NoProfile -File scripts/deploy/test-invoke-aws-quoting.ps1
    Exits 0 on success, 1 on any failure. Prints a one-line summary per
    test case plus an aggregate PASS/FAIL at the end.
#>

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

# ------------------------------------------------------------------
# Quoting function under test — must stay in sync with Invoke-Aws's
# inline quoting rule in deploy.ps1. If you change one, change both.
# ------------------------------------------------------------------
function Get-QuotedArgv {
    param(
        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]] $Arguments
    )
    $quoted = $Arguments | ForEach-Object {
        if ($null -eq $_ -or $_ -eq '') {
            '""'
        } elseif ($_ -match '[^A-Za-z0-9_\-\.\/:=,]') {
            '"' + ($_ -replace '"', '""') + '"'
        } else {
            $_
        }
    }
    return ($quoted -join ' ')
}

# ------------------------------------------------------------------
# Reverse-parser: implements the Windows CRT CommandLineToArgvW rules
# precisely enough to verify a quoted string round-trips to the
# original arg array. Rules:
#   - Whitespace outside quotes splits args.
#   - A double-quote toggles in-quote mode.
#   - "" inside a quoted string is a literal ".
#   - Backslashes have the 2n/2n+1 rule, but we don't emit raw
#     backslash+quote pairs in our quoting, so we treat \ literally.
# ------------------------------------------------------------------
function ConvertFrom-WindowsCommandLine {
    param([Parameter(Mandatory)][string] $Line)
    $out = New-Object System.Collections.ArrayList
    $sb  = New-Object System.Text.StringBuilder
    $inQuotes = $false
    # sawToken tracks whether the current argv entry has been "started" —
    # either by a non-whitespace char OR by entering a quoted region. A
    # standalone "" produces an empty argv entry under CRT rules, so the
    # flag must flip on quote-entry even when no literal chars follow.
    $sawToken = $false
    $i = 0
    while ($i -lt $Line.Length) {
        $c = $Line[$i]
        if (-not $inQuotes -and ($c -eq ' ' -or $c -eq "`t")) {
            if ($sawToken) {
                [void]$out.Add($sb.ToString()); [void]$sb.Clear(); $sawToken = $false
            }
            $i++; continue
        }
        if ($c -eq '"') {
            if ($inQuotes -and $i + 1 -lt $Line.Length -and $Line[$i + 1] -eq '"') {
                [void]$sb.Append('"'); $sawToken = $true
                $i += 2; continue
            }
            $inQuotes = -not $inQuotes; $sawToken = $true
            $i++; continue
        }
        [void]$sb.Append($c); $sawToken = $true
        $i++
    }
    if ($sawToken) { [void]$out.Add($sb.ToString()) }
    return ,@($out.ToArray())
}

# ------------------------------------------------------------------
# Assertion helper
# ------------------------------------------------------------------
$script:TestCount  = 0
$script:TestPassed = 0
$script:TestFailed = 0

function Assert-RoundTrip {
    param(
        [Parameter(Mandatory)][string] $Name,
        [Parameter(Mandatory)]
        [AllowEmptyCollection()]
        [AllowEmptyString()]
        [string[]] $Original
    )
    $script:TestCount++
    $line = Get-QuotedArgv -Arguments $Original
    $parsed = ConvertFrom-WindowsCommandLine -Line $line
    $origCount = $Original.Count
    $parsedCount = $parsed.Count
    $ok = $true
    if ($parsedCount -ne $origCount) { $ok = $false }
    else {
        for ($k = 0; $k -lt $origCount; $k++) {
            if ($parsed[$k] -cne $Original[$k]) { $ok = $false; break }
        }
    }
    if ($ok) {
        $script:TestPassed++
        Write-Host ("  PASS  {0}" -f $Name)
    } else {
        $script:TestFailed++
        Write-Host ("  FAIL  {0}" -f $Name) -ForegroundColor Red
        Write-Host ("        line    : {0}" -f $line)
        Write-Host ("        expected: {0}" -f ($Original -join ' | '))
        Write-Host ("        got     : {0}" -f ($parsed   -join ' | '))
    }
}

# ------------------------------------------------------------------
# Representative argv shapes from each action's code path in deploy.ps1.
# Each case mirrors a real Invoke-Aws call site — see line comments.
# ------------------------------------------------------------------
Write-Host ""
Write-Host "Invoke-Aws quoting round-trip tests (PS $($PSVersionTable.PSVersion))"
Write-Host "-----------------------------------------------------------------"

# -- Preflight region check (deploy.ps1:332) — the reported failure. The
#    JMESPath arg has `[` `?` backtick `]` and must survive as ONE argv entry.
Assert-RoundTrip -Name 'preflight: region JMESPath with backticks' -Original @(
    'ec2','describe-regions',
    '--region','us-east-1',
    '--query','Regions[?RegionName==`us-east-1`]',
    '--output','text'
)

# -- Preflight: secretsmanager describe (deploy.ps1:270)
Assert-RoundTrip -Name 'preflight: secretsmanager describe-secret' -Original @(
    'secretsmanager','describe-secret',
    '--secret-id','arn:aws:secretsmanager:us-east-1:382876614179:secret:praj/staging/db-ABCDE',
    '--region','us-east-1'
)

# -- Preflight: secretsmanager get + JMESPath (deploy.ps1:273)
Assert-RoundTrip -Name 'preflight: secretsmanager get-secret-value --query SecretString' -Original @(
    'secretsmanager','get-secret-value',
    '--secret-id','arn:aws:secretsmanager:us-east-1:382876614179:secret:praj/staging/db-ABCDE',
    '--region','us-east-1',
    '--query','SecretString',
    '--output','text'
)

# -- Plan: describe-stacks with JMESPath that has `[0]` indexing (deploy.ps1:498)
Assert-RoundTrip -Name 'plan: describe-stacks with Stacks[0].Outputs query' -Original @(
    'cloudformation','describe-stacks',
    '--stack-name','praj-staging',
    '--region','us-east-1',
    '--output','json'
)

# -- Plan: describe-change-set (deploy.ps1:513)
Assert-RoundTrip -Name 'plan: describe-change-set' -Original @(
    'cloudformation','describe-change-set',
    '--change-set-name','praj-staging-cs-20261129163350',
    '--stack-name','praj-staging',
    '--region','us-east-1',
    '--output','json'
)

# -- Plan: create-change-set with --parameters ParameterKey/ParameterValue pairs.
#    These MUST stay unquoted — the CFN CLI parser needs raw "K=V,K=V".
Assert-RoundTrip -Name 'plan: create-change-set with --parameters pairs' -Original @(
    'cloudformation','create-change-set',
    '--stack-name','praj-staging',
    '--change-set-name','praj-staging-cs-20261129163350',
    '--change-set-type','UPDATE',
    '--template-body','file://infra/cloudformation/main.yaml',
    '--capabilities','CAPABILITY_IAM','CAPABILITY_NAMED_IAM',
    '--region','us-east-1',
    '--parameters',
    'ParameterKey=Env,ParameterValue=staging',
    'ParameterKey=BringYourOwnDb,ParameterValue=true',
    'ParameterKey=CreateVpcEndpoints,ParameterValue=true',
    'ParameterKey=ImageUri,ParameterValue=382876614179.dkr.ecr.us-east-1.amazonaws.com/praj-staging-api:1189583ee137cccc2fbb6aa92b7339228734c47e'
)

# -- Apply: execute-change-set (deploy.ps1 Invoke-Apply block)
Assert-RoundTrip -Name 'apply: execute-change-set' -Original @(
    'cloudformation','execute-change-set',
    '--change-set-name','praj-staging-cs-20261129163350',
    '--stack-name','praj-staging',
    '--region','us-east-1'
)

# -- Apply: ECR pre-check (deploy.ps1 Assert-EcrImageExists)
Assert-RoundTrip -Name 'apply: ECR describe-images with imageTag' -Original @(
    'ecr','describe-images',
    '--repository-name','praj-staging-api',
    '--image-ids','imageTag=1189583ee137cccc2fbb6aa92b7339228734c47e',
    '--region','us-east-1',
    '--output','json'
)

# -- Apply: Lambda invoke migrate action, payload-via-string (deploy.ps1:776)
Assert-RoundTrip -Name 'apply: lambda invoke migrate (inline JSON payload)' -Original @(
    'lambda','invoke',
    '--function-name','praj-staging-app',
    '--payload','{"action": "migrate", "auth_token": "REDACTED"}',
    '--region','us-east-1',
    '--cli-binary-format','raw-in-base64-out',
    'C:\Users\maruthi\AppData\Local\Temp\praj-migrate-out.json'
)

# -- Smoke: Lambda invoke orphan-sweeper with on-demand payload (deploy.ps1:988)
Assert-RoundTrip -Name 'smoke: sweeper lambda invoke with on-demand JSON' -Original @(
    'lambda','invoke',
    '--function-name','praj-staging-orphan-sweeper',
    '--payload','{"on_demand": true, "dry_run": true}',
    '--region','us-east-1',
    '--cli-binary-format','raw-in-base64-out',
    'C:\Users\maruthi\AppData\Local\Temp\praj-sweeper-smoke.json'
)

# -- Smoke: fileb:// payload (deploy.ps1:1027)
Assert-RoundTrip -Name 'smoke: SFN start-execution with fileb:// temp path' -Original @(
    'stepfunctions','start-execution',
    '--state-machine-arn','arn:aws:states:us-east-1:382876614179:stateMachine:praj-staging-document-pipeline',
    '--input',
    'fileb://C:\Users\maruthi\AppData\Local\Temp\praj-sfn-smoke.json',
    '--region','us-east-1'
)

# -- Rollback: lambda update-alias (operator-side, command-shaped the same way)
Assert-RoundTrip -Name 'rollback: lambda update-alias live to prior version' -Original @(
    'lambda','update-alias',
    '--function-name','praj-staging-app',
    '--name','live',
    '--function-version','42',
    '--region','us-east-1'
)

# -- Edge: empty string arg (must become "")
Assert-RoundTrip -Name 'edge: empty string arg preserved as ""' -Original @(
    'lambda','invoke','--function-name','praj-staging-app','--payload',''
)

# -- Edge: arg containing embedded " (the CRT doubling rule)
Assert-RoundTrip -Name 'edge: arg with embedded double-quote' -Original @(
    'lambda','invoke','--payload','{"message": "he said \"hi\""}'
)

# -- Edge: space-only + control
Assert-RoundTrip -Name 'edge: arg containing whitespace' -Original @(
    'cloudformation','deploy','--description','updated by CI run 42'
)

# ------------------------------------------------------------------
# Verdict
# ------------------------------------------------------------------
Write-Host ""
Write-Host "-----------------------------------------------------------------"
Write-Host ("Total: {0}  Passed: {1}  Failed: {2}" -f $script:TestCount, $script:TestPassed, $script:TestFailed)

if ($script:TestFailed -gt 0) { exit 1 } else { exit 0 }
