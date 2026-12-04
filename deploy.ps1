<#
.SYNOPSIS
    Praj Document Intelligence -- operator-driven AWS deployment orchestrator
    (Lambda container + API Gateway HTTP API, BYO private RDS).

.DESCRIPTION
    Repeatable, idempotent deployment driver for the Praj Document
    Intelligence stack. AWS Lambda running the FastAPI app as a container
    image, fronted by an API Gateway HTTP API, VPC-attached for private
    RDS. ONE file, five actions: plan | apply | smoke | rollback |
    destroy-logical-db. The script EXECUTES AWS calls locally on the
    operator laptop; it is NEVER called from a Claude session (the project
    deny-list blocks aws/docker). All secrets are pulled from AWS Secrets
    Manager -- the script never accepts a plaintext password.

    Compatibility: Windows PowerShell 5.1 and PowerShell 7+. No PS7-only
    constructs are used (no `&&`, no `??`, no `?.`, no ternary `?:`).

    Typical operator workflow:
        pwsh ./deploy.ps1 -Action plan   -ParamsPath scripts/deploy/params.staging.json
        pwsh ./deploy.ps1 -Action apply  -ParamsPath scripts/deploy/params.staging.json -ConfirmApply
        pwsh ./deploy.ps1 -Action smoke  -ParamsPath scripts/deploy/params.staging.json

.NOTES
    ESTIMATED MONTHLY COSTS (Lambda container + API GW HTTP API, us-east-1, 10k docs/mo)
    ------------------------------------------------------------------------------------
    Lambda (arm64, 1024 MB, 10k docs x 15s avg) .......... $2 -- $4
    Lambda (API GW requests, 10k/mo warm, 2k cold) ....... $1 -- $3
    API Gateway HTTP API (10k reqs) ...................... $0.10 -- $1
    ECR storage (single image, ~500 MB) .................. $0.05
    VPC Interface Endpoints (4 endpoints, 1 AZ) .......... $29 -- $33   **biggest fixed cost**
    KMS CMKs (2 symmetric + 1 RSA sign) .................. $3 -- $4
    Secrets Manager (3 secrets) .......................... $1 -- $2
    S3 (ingest + evidence, versioned, Object Lock) ....... $5 -- $20
    CloudWatch (logs + metrics, 30-day retention) ........ $4 -- $10
    Step Functions (10k executions) ...................... $3 -- $5
    SQS + Lambda ingest trigger .......................... $1 -- $2
    RDS (REUSED -- no incremental cost) ................... $0
    Bedrock Claude-Haiku, 10k docs x 4k in + 1k out tok .. $20 -- $200  **variable**
    ------------------------------------------------------------------------------------
    TOTAL staging ........................................ $70 -- $285 / mo
    ------------------------------------------------------------------------------------
    Savings vs single-EC2 ................................ $45 -- $50 / mo
    (Lambda cold-start adds ~800ms-2s to first request after idle;
    for a SaaS API with steady traffic this is acceptable. If cold starts
    hurt your UX, add provisioned concurrency = 1 for ~$12/mo per fn.)

    RDS is shared with prod: the staging logical DB adds no fixed cost;
    operator pays only for incremental IO/storage. Blast radius is
    shared-cluster CPU/IO contention -- see RUNBOOK.md for mitigations.

.PARAMETER Env
    Environment name: dev | staging | prod.

.PARAMETER Action
    plan   -- validates inputs, lints template, creates no-execute change
             set, prints resource-change list. Safe. No cost.
    apply  -- builds + pushes the Lambda container image, executes the
             change set from the last `plan` (must be < 24h old),
             update-function-code to the new image, publish-version, and
             rolls BOTH aliases forward: `:live` (API Gateway-facing) and
             `:stage` (SFN stage-dispatcher target, H4 stage-first cutover
             order — SFN flips to the new version first, then API Gateway
             follows via the `:live` flip in the same apply). An operator
             can split the two by setting StageAliasName in params JSON.
             Requires -ConfirmApply.
    smoke  -- fetches ApiEndpoint from the stack outputs, hits
             /health and /openapi.json via HTTPS; optionally runs
             integration tests locally.
    rollback -- inspects stack events and prints operator guidance
             (lambda alias rollback template + list-versions helper).
    destroy-logical-db -- prints the non-prod SQL teardown; refuses to run.

.PARAMETER ConfirmApply
    Required for -Action apply. Belt-and-suspenders against accidental
    execute-change-set.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateSet('dev','staging','prod')]
    [string] $Env = 'staging',

    [ValidateNotNullOrEmpty()]
    [string] $StackName = "praj-$Env",

    [ValidateNotNullOrEmpty()]
    [string] $Region = 'us-east-1',

    [ValidatePattern('^[0-9]{12}$')]
    [string] $AccountId,

    [string] $ImageTag,

    [string] $TemplatePath = 'infra/cloudformation/main.yaml',

    [string] $ParamsPath,

    # DeployH-6 (2026-11-30): CFN template declares VpcId (Type
    # AWS::EC2::VPC::Id, no default) and DbSecretArn (Type String, no
    # default). Both must be supplied in the create-change-set call,
    # even in BYO-RDS mode where DbSecretArn is only referenced inside
    # !If [CreateDbCluster, ...] branches. VpcId is populated from the
    # params file; DbSecretArn is emitted empty by Get-ParameterOverrides
    # and never used at runtime.
    [string] $VpcId,

    [switch] $BringYourOwnDb,

    [string] $ExistingDbSecretArn,
    # M-2 (2026-11-30): separate ARN for praj_migrator credentials used
    # by Alembic migrations ONLY. Fetched by THIS SCRIPT (never by the
    # Lambda role) and passed inline to the migrate invoke event. Must
    # be distinct from ExistingDbSecretArn.
    [string] $MigrateDbSecretArn,
    [string] $ExistingDbClusterEndpoint,
    [string] $ExistingDbSecurityGroupId,
    [string] $ExistingDbName = 'praj_staging',

    # Lambda passthrough overrides. Defaults match the CFN template.
    [ValidateSet('true','false')]
    [string] $CreateVpcEndpoints = 'true',

    [string] $PrivateSubnetIds,

    [ValidateSet('plan','apply','smoke','rollback','destroy-logical-db')]
    [string] $Action = 'plan',

    [ValidateSet('lambda','local')]
    [string] $MigrateVia = 'lambda',

    [switch] $SkipTests,
    [switch] $ConfirmApply,
    [switch] $Force,
    # H — when set on -Action smoke, additionally start a real SFN
    # execution from scripts/deploy/smoke-fixture.json and poll for
    # SUCCEEDED with a 10-minute deadline. Off by default because it
    # exercises the whole pipeline (incl. Bedrock) and takes minutes.
    [switch] $RunSfnSmoke,
    # Phase 9 -- operator-triggered DB migration. deploy.ps1 never runs
    # psql; this flag invokes the app Lambda's `migrate` action. The
    # auth_token is fetched from the MigrateTokenSecret at invoke time;
    # this script never writes it to disk.
    #
    # DeployH-1 (2026-11-29): this flag is honoured only during
    # -Action apply (via Invoke-Migrations). The smoke action is
    # read-only -- passing -RunPostgresMigration to it is a no-op by
    # design.
    [switch] $RunPostgresMigration,
    # Opt-in: invoke the orphan sweeper once as part of -Action smoke
    # (when -RunSfnSmoke is also set). Default off so SFN smoke stays
    # a pure read-only probe.
    [switch] $RunSweeperSmoke,
    # DeployH-2 (2026-11-29) — skip the local docker build + ECR push
    # inside Invoke-Package. Use when CI already published the image to
    # ECR (GitHub Actions' docker-build job on main). Combined with
    # -ImageTag <commit-sha>, deploy.ps1 only verifies the image exists
    # in ECR and then proceeds to CFN. No Docker daemon required.
    [switch] $SkipPackage,
    # DeployH-12 (2026-11-30) — skip execute-change-set + wait + the
    # change-set-must-be-AVAILABLE check inside Invoke-Apply, re-use
    # the current stack's outputs, and run the remaining post-CFN
    # steps (alias flip + DbIngressAttach + S3EndpointAttach +
    # Invoke-Migrations). Use ONLY when the stack is already
    # CREATE_COMPLETE / UPDATE_COMPLETE and a prior apply crashed
    # between CFN success and the post-CFN steps -- for example on
    # the pre-existing $outs undefined-variable bug (DeployH-12).
    # -ConfirmApply is still required so the operator cannot resume
    # by accident.
    [switch] $Resume,
    # DeployH-3 (2026-11-29) — pre-existing S3 bucket for staging large
    # CloudFormation templates. Required when infra/cloudformation/main.yaml
    # exceeds the 51,200-byte inline limit (CFN hard cap for
    # --template-body file://). deploy.ps1 does NOT create this bucket —
    # it uploads to a bucket the operator has already provisioned. See
    # RUNBOOK Stage 1.1 for the one-time bootstrap commands.
    [string] $ArtifactBucket,
    # Belt-and-suspenders for destroy-logical-db against a mis-pointed
    # cluster endpoint. Required IN ADDITION to the regex check below.
    [switch] $IAmSureThisIsNotProd
)

# -------------------------------------------------------------------
# NEVER accept a plaintext password here. If the operator supplies one
# as a positional/invalid arg it will fall through to $args and we fail.
# -------------------------------------------------------------------
if ($args.Count -gt 0) {
    Write-Error "Unrecognised arguments: $args. Plaintext credentials are not accepted -- use AWS Secrets Manager."
    exit 1
}

# BringYourOwnDb defaults to $true (reuse existing) when not passed.
if (-not $PSBoundParameters.ContainsKey('BringYourOwnDb')) {
    $BringYourOwnDb = $true
}

$ErrorActionPreference = 'Stop'
$script:LogPath = $null
# JSON record of the last change set: { changeSetName, changeSetType,
# stackStatus, createdAt }. Replaces the plain-text ARN file so the apply
# phase knows whether to wait for stack-create-complete vs stack-update-complete.
$script:ChangeSetFile = Join-Path (Get-Location) '.deploy/last-changeset.json'
$script:OutputsFile   = Join-Path (Get-Location) '.deploy/outputs.json'

# -------------------------------------------------------------------
# Logging + helpers
# -------------------------------------------------------------------
function Initialize-Log {
    $deployDir = Join-Path (Get-Location) '.deploy'
    if (-not (Test-Path $deployDir)) {
        New-Item -ItemType Directory -Path $deployDir -Force | Out-Null
    }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $script:LogPath = Join-Path $deployDir "log-$stamp.txt"
    "=== deploy.ps1 run started $stamp (action=$Action env=$Env) ===" | Out-File -FilePath $script:LogPath -Encoding UTF8
}

function Write-Log {
    param([string] $Message, [string] $Level = 'INFO')
    $line = "[{0}] {1} {2}" -f (Get-Date -Format 'HH:mm:ss'), $Level, $Message
    Add-Content -Path $script:LogPath -Value $line
    if ($Level -eq 'ERROR') {
        Write-Host $line -ForegroundColor Red
    } elseif ($Level -eq 'WARN') {
        Write-Host $line -ForegroundColor Yellow
    } else {
        Write-Host $line
    }
}

function Redact-ArnForLog {
    param([string] $Text)
    if ([string]::IsNullOrEmpty($Text)) { return $Text }
    # Redact anything after secret: in Secrets Manager ARNs, anything that
    # looks like a password=xxx key=value pair, and sensitive JSON field
    # values (the migrate payload carries db_credentials.password +
    # auth_token; Secrets Manager get-secret-value output can contain
    # aws_secret_access_key etc.).
    $redacted = [regex]::Replace($Text, '(secret:[^\s:]+-)([A-Za-z0-9]+)', '$1REDACTED')
    $redacted = [regex]::Replace($redacted, '(password|PGPASSWORD|token|auth_token)=\S+', '$1=REDACTED')
    # DeployH-13 (2026-11-30): expand JSON-key redaction. Earlier only
    # "auth_token":"..." was covered; "password":"..." inside the
    # migrate payload's db_credentials was LEAKING plaintext into
    # .deploy/log-*.txt via Invoke-Aws cmdLine logging. Adds case-
    # insensitive match on every sensitive key that could land in a
    # logged cmdLine or stderr: password, PGPASSWORD, auth_token,
    # migrate_token, secret_access_key, aws_secret_access_key,
    # api_key, token.
    $redacted = [regex]::Replace(
        $redacted,
        '"(auth_token|password|PGPASSWORD|migrate_token|secret_access_key|aws_secret_access_key|api_key|token)"\s*:\s*"[^"]*"',
        '"$1":"REDACTED"',
        [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
    )
    return $redacted
}

# -------------------------------------------------------------------
# Invoke-Aws: ONE wrapper for every AWS CLI call. Captures stdout,
# stderr, exit code; logs the redacted command; enforces a 120s timeout.
#
# PS 5.1 contract: ProcessStartInfo.ArgumentList is .NET-Core-only and is
# NOT present on the .NET-Framework 4.x runtime shipped with Windows
# PowerShell 5.1. We assemble a single Arguments string with per-token
# quoting: tokens containing whitespace or a double quote are wrapped in
# double quotes and any embedded " doubled per the Win32 CommandLineToArgvW
# rule. This yields the same semantics as ArgumentList without the
# runtime dependency.
# -------------------------------------------------------------------
function Invoke-Aws {
    param(
        [Parameter(Mandatory)] [string[]] $Arguments,
        [int] $TimeoutSec = 120,
        [switch] $AllowNonZero
    )
    $cmdLine = "aws " + ($Arguments -join ' ')
    Write-Log (Redact-ArnForLog $cmdLine) 'CMD'

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'aws'
    # Quoting rule — Windows CRT CommandLineToArgvW escape, full rules.
    # Previous attempts only quoted whitespace/"; that let JMESPath
    # expressions slip through (observed: "Bad JMESPath expression:
    # Unclosed delimiter" on `--query Regions[?RegionName==\`us-east-1\`]`).
    # The architectural fix for the JMESPath failure was to stop using
    # --query for complex expressions (see Preflight region check + Apply
    # outputs — both now use --output json + PS-side extraction). This
    # quoting routine is the belt-and-suspenders for everything else.
    # Escape rules per Microsoft "Parsing C++ command-line arguments":
    #   * 2n backslashes + "       → 2n backslashes + "   (close quote)
    #   * 2n+1 backslashes + "     → 2n backslashes + \"  (literal ")
    #   * Backslashes not before " → literal
    # Safe set [A-Za-z0-9_\-\.\/:=,] stays unquoted so CFN
    # ParameterKey=K,ParameterValue=V pairs round-trip without mangling.
    $quoted = $Arguments | ForEach-Object {
        if ($null -eq $_ -or $_ -eq '') {
            '""'
        } elseif ($_ -match '[^A-Za-z0-9_\-\.\/:=,]') {
            $sb = New-Object System.Text.StringBuilder
            [void]$sb.Append('"')
            $i = 0
            $n = $_.Length
            while ($i -lt $n) {
                $slashes = 0
                while ($i -lt $n -and $_[$i] -eq '\') { $slashes++; $i++ }
                if ($i -eq $n) {
                    [void]$sb.Append([string]'\' * ($slashes * 2))
                } elseif ($_[$i] -eq '"') {
                    [void]$sb.Append([string]'\' * ($slashes * 2 + 1))
                    [void]$sb.Append('"')
                    $i++
                } else {
                    [void]$sb.Append([string]'\' * $slashes)
                    [void]$sb.Append($_[$i])
                    $i++
                }
            }
            [void]$sb.Append('"')
            $sb.ToString()
        } else {
            $_
        }
    }
    $psi.Arguments = ($quoted -join ' ')
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError  = $true
    # DeployH-4 (2026-11-29): force UTF-8 on both pipes. AWS CLI emits
    # UTF-8 JSON; PS 5.1's default pipe decoder is the OEM codepage
    # (e.g. CP437 on en-US) which mangles multibyte sequences and
    # breaks downstream ConvertFrom-Json on any payload with non-ASCII.
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding  = [System.Text.Encoding]::UTF8
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow  = $true
    # DeployH-4: disable the AWS CLI v2 pager unconditionally. Some
    # versions still invoke more.com even on redirected stdout when
    # the parent env has a PAGER value; that blocks waiting for input
    # and causes the 120s timeout. Also pin retry mode so adaptive
    # back-off doesn't silently extend plan/apply runs.
    $psi.EnvironmentVariables['AWS_PAGER'] = ''
    if (-not $psi.EnvironmentVariables.ContainsKey('AWS_MAX_ATTEMPTS')) {
        $psi.EnvironmentVariables['AWS_MAX_ATTEMPTS'] = '3'
    }
    if (-not $psi.EnvironmentVariables.ContainsKey('AWS_RETRY_MODE')) {
        $psi.EnvironmentVariables['AWS_RETRY_MODE'] = 'standard'
    }

    # DeployH-4 root cause of the 120s timeout on validate-template with
    # an S3 template URL: this routine previously called WaitForExit()
    # BEFORE ReadToEnd(). When the child writes enough to fill either
    # pipe buffer (~4 KB on Windows) and we haven't started reading,
    # the child blocks on WriteFile and we deadlock until the timeout
    # kills it. validate-template's JSON response for a 72 KB template
    # easily exceeds the buffer. Fix: start async readers FIRST so the
    # pipes drain in parallel while WaitForExit blocks.
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
    $stderrTask = $proc.StandardError.ReadToEndAsync()
    $completed = $proc.WaitForExit($TimeoutSec * 1000)
    if (-not $completed) {
        try { $proc.Kill() } catch {}
        # Try to capture whatever the CLI managed to emit before SIGKILL.
        [void]$stdoutTask.Wait(1000)
        [void]$stderrTask.Wait(1000)
        Write-Log "aws call timed out after $TimeoutSec s" 'ERROR'
        throw "aws call timed out: $(Redact-ArnForLog $cmdLine)"
    }
    # Process exited cleanly; the pipes are closed, so the reader
    # tasks complete immediately.
    $stdoutTask.Wait()
    $stderrTask.Wait()
    $stdout = $stdoutTask.Result
    $stderr = $stderrTask.Result
    $exit   = $proc.ExitCode

    if ($exit -ne 0 -and -not $AllowNonZero) {
        Write-Log "aws exit=$exit stderr=$(Redact-ArnForLog $stderr)" 'ERROR'
        throw "aws call failed: $(Redact-ArnForLog $cmdLine)`n$(Redact-ArnForLog $stderr)"
    }

    return [pscustomobject]@{
        ExitCode = $exit
        Stdout   = $stdout
        Stderr   = $stderr
    }
}

# -------------------------------------------------------------------
# Secret-shape describe: never prints the password; only the key shape.
# -------------------------------------------------------------------
function Assert-SecretShape {
    param([string] $SecretArn)
    $r = Invoke-Aws -Arguments @('secretsmanager','describe-secret','--secret-id',$SecretArn,'--region',$Region)
    if (-not $r.Stdout) { throw "describe-secret returned empty payload for $SecretArn" }
    # Now fetch the value, parse the shape ONLY -- never print the password.
    $v = Invoke-Aws -Arguments @('secretsmanager','get-secret-value','--secret-id',$SecretArn,'--region',$Region,'--query','SecretString','--output','text')
    $secret = $v.Stdout | ConvertFrom-Json
    $required = @('username','host','port','dbname')
    foreach ($k in $required) {
        if (-not ($secret.PSObject.Properties.Name -contains $k)) {
            throw "Secret $(Redact-ArnForLog $SecretArn) is missing required key '$k' (shape check)."
        }
    }
    $keys = ($secret.PSObject.Properties.Name) -join ', '
    Write-Log "Secret OK. Has keys: $keys" 'INFO'
    return $secret
}

# -------------------------------------------------------------------
# Phase 1 -- Preflight
# -------------------------------------------------------------------
function Invoke-Preflight {
    Write-Log "Preflight: PowerShell $($PSVersionTable.PSVersion) on $($PSVersionTable.Platform)" 'INFO'

    $tools = @{
        aws        = 'aws'
        python     = './.venv/Scripts/python.exe'
        alembic    = './.venv/Scripts/alembic.exe'
        pytest     = './.venv/Scripts/pytest.exe'
        cfnlint    = './.venv/Scripts/cfn-lint.exe'
    }
    # docker is required only when Invoke-Package runs locally. With
    # -SkipPackage the image is pulled from ECR by CFN at deploy time;
    # the operator laptop never needs a Docker daemon.
    if (-not $SkipPackage) {
        $tools['docker'] = 'docker'
    }
    foreach ($name in $tools.Keys) {
        $path = $tools[$name]
        if ($path.StartsWith('./')) {
            if (-not (Test-Path $path)) {
                throw "Preflight: missing tool $name at $path"
            }
        } else {
            $cmd = Get-Command $path -ErrorAction SilentlyContinue
            if (-not $cmd) {
                throw "Preflight: tool $name not on PATH"
            }
        }
    }
    Write-Log "Preflight: all tools present" 'INFO'

    # AccountId check
    if (-not $AccountId) {
        throw "Preflight: -AccountId is required (or set via -ParamsPath)."
    }
    $caller = Invoke-Aws -Arguments @('sts','get-caller-identity','--region',$Region)
    $ident = $caller.Stdout | ConvertFrom-Json
    if ($ident.Account -ne $AccountId) {
        throw "Preflight: current AWS creds account = $($ident.Account), expected = $AccountId. Refusing to proceed."
    }
    Write-Log "Preflight: STS caller account matches ($AccountId)" 'INFO'

    # Region reachability — using --region-names so the response is
    # scoped to exactly our target region. We then validate the JSON in
    # PowerShell, avoiding any `--query` JMESPath string (which under
    # Windows PowerShell 5.1 + aws.cmd can be mangled by cmd.exe's
    # argument parser; see 2026-11-29 Project Book Ch.8 entry).
    $drRes = Invoke-Aws -Arguments @('ec2','describe-regions','--region',$Region,'--region-names',$Region,'--output','json')
    try {
        $drObj = $drRes.Stdout | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "Preflight: region $Region describe-regions returned non-JSON payload"
    }
    if (-not $drObj.Regions -or @($drObj.Regions).Count -eq 0 -or $drObj.Regions[0].RegionName -ne $Region) {
        throw "Preflight: region $Region not reachable or not resolvable for this account"
    }
    Write-Log "Preflight: region $Region responsive" 'INFO'

    # Template exists + validate-template + cfn-lint. DeployH-3: for
    # templates over the 51,200-byte CFN inline cap, the body must be
    # uploaded to S3 and referenced via --template-url. We compute size
    # once here and decide the URL vs inline strategy, caching the URL
    # into $script:TemplateUrl for Invoke-Plan to reuse.
    if (-not (Test-Path $TemplatePath)) {
        throw "Preflight: template not found at $TemplatePath"
    }
    $tmplBytes = (Get-Item $TemplatePath).Length
    $script:TemplateUrl = $null
    $CfnInlineLimit = 51200
    if ($tmplBytes -gt $CfnInlineLimit) {
        if ([string]::IsNullOrEmpty($ArtifactBucket)) {
            Write-Host ""
            Write-Host "Template is $tmplBytes bytes, over the $CfnInlineLimit-byte CFN inline limit."
            Write-Host "Pass -ArtifactBucket <bucket-name> and ensure the bucket exists."
            Write-Host "One-time bootstrap (operator-run, see RUNBOOK Stage 1.1):"
            Write-Host "  aws s3api create-bucket --bucket praj-$Env-artifacts-$AccountId --region $Region $(if ($Region -ne 'us-east-1') { "--create-bucket-configuration LocationConstraint=$Region" })"
            Write-Host "  aws s3api put-public-access-block --bucket praj-$Env-artifacts-$AccountId --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
            Write-Host "  aws s3api put-bucket-encryption --bucket praj-$Env-artifacts-$AccountId --server-side-encryption-configuration '{\`"Rules\`":[{\`"ApplyServerSideEncryptionByDefault\`":{\`"SSEAlgorithm\`":\`"AES256\`"}}]}'"
            Write-Host "  aws s3api put-bucket-versioning --bucket praj-$Env-artifacts-$AccountId --versioning-configuration Status=Enabled"
            Write-Host "  aws s3api put-bucket-lifecycle-configuration --bucket praj-$Env-artifacts-$AccountId --lifecycle-configuration file://scripts/deploy/artifact-bucket-lifecycle.json"
            Write-Host ""
            throw "Preflight: template exceeds inline limit; -ArtifactBucket required."
        }
        # Verify the bucket exists AND is in the correct region (CFN
        # requires the template URL's bucket to be in the stack's region).
        $hb = Invoke-Aws -Arguments @('s3api','get-bucket-location','--bucket',$ArtifactBucket,'--output','json') -AllowNonZero
        if ($hb.ExitCode -ne 0) {
            throw "Preflight: artifact bucket '$ArtifactBucket' not reachable ($($hb.Stderr.Trim()))"
        }
        $loc = ($hb.Stdout | ConvertFrom-Json).LocationConstraint
        # us-east-1 reports as null/empty; normalise.
        if ([string]::IsNullOrEmpty($loc)) { $loc = 'us-east-1' }
        if ($loc -ne $Region) {
            throw "Preflight: artifact bucket '$ArtifactBucket' is in region '$loc', stack region is '$Region'. CFN template-url must be same-region."
        }
        Write-Log "Preflight: artifact bucket '$ArtifactBucket' OK (region=$loc, template=$tmplBytes bytes)" 'INFO'
        $script:TemplateUrl = Publish-TemplateToS3 -Bucket $ArtifactBucket -Path $TemplatePath
    } else {
        Write-Log "Preflight: template fits inline (${tmplBytes}B <= ${CfnInlineLimit}B)" 'INFO'
    }

    # validate-template — URL form if uploaded, else inline.
    if ($script:TemplateUrl) {
        [void](Invoke-Aws -Arguments @('cloudformation','validate-template','--template-url',$script:TemplateUrl,'--region',$Region))
    } else {
        [void](Invoke-Aws -Arguments @('cloudformation','validate-template','--template-body',"file://$TemplatePath",'--region',$Region))
    }
    Write-Log "Preflight: validate-template OK" 'INFO'

    $lintCmd = './.venv/Scripts/cfn-lint.exe'
    $lintResult = & $lintCmd $TemplatePath 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Log "cfn-lint failed: $lintResult" 'ERROR'
        throw "Preflight: cfn-lint non-zero on $TemplatePath"
    }
    Write-Log "Preflight: cfn-lint clean" 'INFO'

    # BYO-RDS required inputs
    if ($BringYourOwnDb) {
        foreach ($p in @('ExistingDbSecretArn','ExistingDbClusterEndpoint','ExistingDbSecurityGroupId','ExistingDbName')) {
            $v = (Get-Variable -Name $p -Scope Script -ErrorAction SilentlyContinue).Value
            if ([string]::IsNullOrEmpty($v)) {
                $v = (Get-Variable -Name $p -ErrorAction SilentlyContinue).Value
            }
            if ([string]::IsNullOrEmpty($v)) {
                throw "Preflight: -BringYourOwnDb is set; $p must be non-empty."
            }
        }
        Write-Log "Preflight: BYO-RDS inputs present" 'INFO'
        [void](Assert-SecretShape -SecretArn $ExistingDbSecretArn)
    }
}

# -------------------------------------------------------------------
# Phase 2 -- Parameter validation + ImageTag resolution
# -------------------------------------------------------------------
function Resolve-Parameters {
    if ($ParamsPath) {
        if (-not (Test-Path $ParamsPath)) {
            throw "Params file not found: $ParamsPath"
        }
        $pj = Get-Content $ParamsPath -Raw | ConvertFrom-Json
        # Only set script-level vars that are not already explicitly set.
        foreach ($prop in $pj.PSObject.Properties) {
            $name = $prop.Name
            if (-not $PSBoundParameters.ContainsKey($name)) {
                try {
                    Set-Variable -Name $name -Value $prop.Value -Scope 1
                } catch {
                    Write-Log "Params file key '$name' not a known parameter -- ignoring" 'WARN'
                }
            }
        }

        # DeployH-5 (2026-11-29) — refuse to proceed if any required
        # placeholder is still unfilled OR fails its shape check. The
        # audit runs OFFLINE (no AWS calls) so misconfiguration is caught
        # before any API request is made. See Project Book Ch.8 for the
        # console-navigation doc that lists where to find each value.
        $failures = @()
        $placeholderPattern = '(?i)^\s*(<\s*fill[\s_-]*in\s*>|<\s*replace[\s_-]*me\s*>|<\s*todo\s*>|<\s*changeme\s*>|xxx+|__\s*fill\s*__|\$\{fill-in\})\s*$'

        # Resolve the effective value for a param (CLI override > params
        # file > nothing). We read the JSON directly for params-file
        # values rather than relying on Set-Variable above, because
        # CLI-typed params with [ValidatePattern]/[ValidateSet] silently
        # throw on placeholder strings and the loop would swallow the
        # value — the gate then reads empty instead of "<fill-in>".
        function Get-ParamValue { param([string]$Name)
            if ($PSBoundParameters.ContainsKey($Name)) { return $PSBoundParameters[$Name] }
            $p = $pj.PSObject.Properties | Where-Object { $_.Name -eq $Name } | Select-Object -First 1
            if ($p) { return $p.Value }
            try { return (Get-Variable -Name $Name -Scope 1 -ErrorAction Stop).Value } catch { return $null }
        }

        $requiredAlways = @(
            @{ Name='AccountId';         Pattern='^[0-9]{12}$';
               Hint='12-digit AWS account ID. Console: top-right account menu -> Account -> AccountID. CLI: aws sts get-caller-identity --query Account --output text' }
            @{ Name='VpcId';             Pattern='^vpc-[0-9a-f]{8,}$';
               Hint='VPC id hosting the RDS cluster + Lambda ENIs. Console: VPC -> Your VPCs. CLI: pull from the RDS instance -- aws rds describe-db-instances --query "DBInstances[?Endpoint.Address==''<endpoint>''].DBSubnetGroup.VpcId" --output text. Required because the CFN template declares VpcId with no default (DeployH-6).' }
            @{ Name='PrivateSubnetIds';  Pattern='^subnet-[0-9a-f]{8,}(,subnet-[0-9a-f]{8,})+$';
               Hint='Comma-separated list of >= 2 private subnet IDs in different AZs. Console: VPC -> Subnets -> filter by your VPC + "private" tag -> copy Subnet ID column. Lambda VPC attachment needs multi-AZ for ENI resilience.' }
        )
        $requiredBYO = @(
            @{ Name='ExistingDbClusterEndpoint'; Pattern='^[A-Za-z0-9.\-]+\.rds\.amazonaws\.com$';
               Hint='Private RDS writer endpoint hostname (NOT the reader). Console: RDS -> Databases -> <cluster> -> Connectivity & security -> Endpoint column, Type=Writer. Format: <cluster-id>.cluster-<rand>.<region>.rds.amazonaws.com' }
            @{ Name='ExistingDbSecretArn'; Pattern='^arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+$';
               Hint='Secrets Manager ARN for the praj_app RUNTIME secret (NOT master, NOT migrator). Console: Secrets Manager -> praj/staging/praj-app -> Secret ARN.' }
            @{ Name='MigrateDbSecretArn'; Pattern='^arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/_+=.@-]+$';
               Hint='M-2 (2026-11-30): Secrets Manager ARN for the praj_migrator role used by Alembic migrations. Console: Secrets Manager -> praj/staging/db-migrator -> Secret ARN. MUST be distinct from ExistingDbSecretArn.' }
            @{ Name='ExistingDbSecurityGroupId'; Pattern='^sg-[0-9a-f]{8,}$';
               Hint='Security group attached to the RDS cluster. Console: RDS -> Databases -> <cluster> -> Connectivity & security -> VPC security groups -> click the sg-xxx. The stack will add an ingress rule from the Lambda SG to this SG for port 5432 (printed as the DbIngressFromLambdaSg output).' }
            @{ Name='ExistingDbName'; Pattern='^[A-Za-z_][A-Za-z0-9_]{0,62}$';
               Hint='Postgres database name (NOT the cluster identifier). Console: RDS -> Databases -> <cluster> -> Configuration -> Database name. Default from this template: praj_staging. If absent, run scripts/db/bootstrap-staging.sql once against the cluster.' }
            @{ Name='ExistingDbPort'; Pattern='^[0-9]{2,5}$';
               Hint='Postgres listener port. Console: RDS -> Databases -> <cluster> -> Connectivity & security -> Port. Default 5432. Numeric only.' }
        )
        $optionalChecks = @(
            @{ Name='BedrockRegion'; Pattern='^[a-z]{2}-[a-z]+-[0-9]$';
               Hint='Region where Bedrock models are available. Console: Bedrock -> Model access -> top-right region switcher. Must match one of the Bedrock-enabled regions (us-east-1, us-west-2, etc.).' }
            @{ Name='BedrockModelId'; Pattern='^[A-Za-z0-9.\-]+:[0-9]+$|^[A-Za-z0-9.\-]+$|^arn:aws:bedrock:';
               Hint='Bedrock model identifier. Console: Bedrock -> Model catalog -> click the model -> API request example shows the model id. Current default: us.anthropic.claude-haiku-4-5-20251001-v1:0 (cross-region inference profile). Access must be approved under Bedrock -> Model access. Deprecated versions return ResourceNotFoundException "end of its life" -- see DeployH-38.' }
            @{ Name='Region'; Pattern='^[a-z]{2}-[a-z]+-[0-9]$';
               Hint='AWS region where the stack will be deployed. us-east-1 default. Must match the region where the artifact bucket, ECR repo, and RDS cluster live.' }
            @{ Name='CreateVpcEndpoints'; Pattern='^(true|false)$';
               Hint='Whether to create the 4 Interface VPC Endpoints + S3 Gateway Endpoint in the stack. true keeps Lambda->AWS traffic inside the VPC (no NAT GW egress cost); set false only if you already have equivalent endpoints shared with the VPC.' }
        )

        $required = $requiredAlways
        $byo = Get-ParamValue -Name 'BringYourOwnDb'
        if ($byo -eq $true -or $byo -eq 'true') {
            $required = $required + $requiredBYO
        }
        $all = $required + $optionalChecks

        foreach ($entry in $all) {
            $val = Get-ParamValue -Name $entry.Name
            if ($null -eq $val -or $val -eq '') {
                $failures += "  - $($entry.Name): empty. $($entry.Hint)"
                continue
            }
            $sval = [string]$val
            if ($sval -match $placeholderPattern) {
                $failures += "  - $($entry.Name) = $sval : unresolved placeholder. $($entry.Hint)"
                continue
            }
            if ($entry.Pattern -and -not ($sval -match $entry.Pattern)) {
                $failures += "  - $($entry.Name) = $sval : format mismatch (expected /$($entry.Pattern)/). $($entry.Hint)"
                continue
            }
        }

        if ($failures.Count -gt 0) {
            Write-Host ""
            Write-Host "Preflight (offline): one or more parameters still need to be filled." -ForegroundColor Red
            foreach ($f in $failures) { Write-Host $f -ForegroundColor Red }
            Write-Host ""
            Write-Host "Edit $ParamsPath and re-run. No AWS calls were made." -ForegroundColor Red
            throw "Params file has $($failures.Count) unresolved placeholder(s) or format mismatch(es)."
        }
        Write-Log "Params: validated $($all.Count) key(s), no placeholders or format mismatches" 'INFO'
    }

    if (-not $script:ImageTag -and -not $ImageTag) {
        $gitSha = (git rev-parse --short HEAD 2>$null)
        if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($gitSha)) {
            $gitSha = 'dev-' + (Get-Date -Format 'yyyyMMddHHmm')
        }
        $script:ImageTag = $gitSha.Trim()
    } elseif (-not $script:ImageTag) {
        $script:ImageTag = $ImageTag
    }
    $script:EcrRepo = "$AccountId.dkr.ecr.$Region.amazonaws.com/praj-$Env-api"
    Write-Log "Resolved ImageTag=$($script:ImageTag) EcrRepo=$($script:EcrRepo)" 'INFO'
}

# -------------------------------------------------------------------
# Phase 3 pre-check -- verify a CI-pushed image exists in ECR. Used when
# -SkipPackage is set. Fails fast if the operator's -ImageTag was not
# actually published by the GitHub Actions docker-build job (wrong SHA,
# push failure, repo rename).
# -------------------------------------------------------------------
function Assert-EcrImageExists {
    param(
        [Parameter(Mandatory)][string] $Repo,  # <acct>.dkr.ecr.<region>.amazonaws.com/<name>
        [Parameter(Mandatory)][string] $Tag
    )
    $repoName = ($Repo -split '/')[-1]
    Write-Log "ECR pre-check: describe-images ${repoName}:$Tag" 'INFO'
    $probe = Invoke-Aws -Arguments @(
        'ecr','describe-images',
        '--repository-name', $repoName,
        '--image-ids', "imageTag=$Tag",
        '--region', $Region,
        '--output', 'json'
    )
    if ($probe.ExitCode -ne 0) {
        throw "ECR pre-check: image ${repoName}:${Tag} not found in region $Region (ExitCode=$($probe.ExitCode)). Confirm the GitHub Actions docker-build job published this SHA before re-running."
    }
    Write-Log "ECR pre-check: ok (${repoName}:${Tag} present)" 'INFO'
}

# -------------------------------------------------------------------
# DeployH-3 (2026-11-29) — upload the CFN template to an operator-owned
# S3 artifact bucket and return the regional https:// URL for
# --template-url. CFN rejects templates >51,200 bytes via
# --template-body; --template-url supports up to 1 MiB. The S3 key
# includes the content SHA256 so re-runs on the same template reuse the
# same object, and a plan/apply pair in the same session always sees the
# same bytes. The operator's deploy role must have
# s3:PutObject/s3:GetObject on this bucket; CFN needs s3:GetObject too
# (template-url fetch is done by the CFN service-linked role, which
# resolves bucket policy — see RUNBOOK Stage 1.1 for the policy snippet).
# -------------------------------------------------------------------
function Publish-TemplateToS3 {
    param(
        [Parameter(Mandatory)][string] $Bucket,
        [Parameter(Mandatory)][string] $Path
    )
    $sha = (Get-FileHash -Path $Path -Algorithm SHA256).Hash.ToLower()
    $key = "templates/main-${sha}.yaml"
    Write-Log "Template upload: s3://${Bucket}/${key}" 'INFO'
    # Upload via `aws s3api put-object` so the response is machine-parseable.
    # SSE-S3 is enforced here even if the bucket default policy misses it.
    $put = Invoke-Aws -Arguments @(
        's3api','put-object',
        '--bucket', $Bucket,
        '--key', $key,
        '--body', $Path,
        '--content-type', 'application/x-yaml',
        '--server-side-encryption', 'AES256',
        '--region', $Region,
        '--output', 'json'
    )
    if ($put.ExitCode -ne 0) {
        throw "Template upload failed: $($put.Stderr.Trim())"
    }
    $url = "https://${Bucket}.s3.${Region}.amazonaws.com/${key}"
    Write-Log "Template upload: OK ($url)" 'INFO'
    return $url
}

# -------------------------------------------------------------------
# Phase 3 pre-check -- verify a CI-pushed image exists in ECR. Used when
# -SkipPackage is set. Fails fast if the operator's -ImageTag was not
# actually published by the GitHub Actions docker-build job (wrong SHA,
# push failure, repo rename).
# -------------------------------------------------------------------
# Note: this function lives above Invoke-Package; Assert-EcrImageExists
# is defined further below. Keep both in the Phase-3 block for grouping.

# -------------------------------------------------------------------
# Phase 3 -- Package app (docker build + push). Plan: print only. Apply: run.
# -------------------------------------------------------------------
function Invoke-Package {
    param([string] $Mode)  # 'plan' or 'apply'

    # Lambda target of the multi-stage Dockerfile. arm64 is the CFN pin;
    # build on an arm64 host OR pass --platform linux/arm64 explicitly.
    $buildCmd = "docker build --platform linux/arm64 --target lambda -f docker/Dockerfile -t praj-api-lambda:$($script:ImageTag) ."
    $loginCmd = "aws ecr get-login-password --region $Region | docker login --username AWS --password-stdin $($script:EcrRepo)"
    $tagCmd   = "docker tag praj-api-lambda:$($script:ImageTag) $($script:EcrRepo):$($script:ImageTag)"
    $pushCmd  = "docker push $($script:EcrRepo):$($script:ImageTag)"

    if ($Mode -eq 'plan') {
        Write-Host ""
        Write-Host "---- Lambda image build/push plan (would run on apply) ----"
        Write-Host $buildCmd
        Write-Host $loginCmd
        Write-Host $tagCmd
        Write-Host $pushCmd
        Write-Host "-----------------------------------------------------------"
        Write-Log "Package: printed plan only" 'INFO'
        return
    }

    # Apply path -- execute. Operator must have Docker daemon running.
    Write-Log "Package: docker build (lambda target, arm64)" 'INFO'
    & docker build --platform linux/arm64 --target lambda -f docker/Dockerfile -t "praj-api-lambda:$($script:ImageTag)" .
    if ($LASTEXITCODE -ne 0) { throw "docker build failed" }

    Write-Log "Package: ECR login" 'INFO'
    $pw = (Invoke-Aws -Arguments @('ecr','get-login-password','--region',$Region)).Stdout.Trim()
    $pw | & docker login --username AWS --password-stdin $script:EcrRepo
    if ($LASTEXITCODE -ne 0) { throw "ECR login failed" }
    Remove-Variable pw

    & docker tag "praj-api-lambda:$($script:ImageTag)" "$($script:EcrRepo):$($script:ImageTag)"
    if ($LASTEXITCODE -ne 0) { throw "docker tag failed" }

    & docker push "$($script:EcrRepo):$($script:ImageTag)"
    if ($LASTEXITCODE -ne 0) { throw "docker push failed" }
    Write-Log "Package: image $($script:EcrRepo):$($script:ImageTag) pushed" 'INFO'
}

# -------------------------------------------------------------------
# Phase 4 -- CFN change-set preview (plan)
# -------------------------------------------------------------------
function Get-ParameterOverrides {
    # Build "Key=Value" pairs the CLI accepts. (Serialised to JSON by
    # Invoke-Plan via DeployH-5; see .deploy/last-cfn-params.json.)
    $imageUri = "$($script:EcrRepo):$($script:ImageTag)"
    $kv = @(
        "Env=$Env",
        "BringYourOwnDb=$(if ($BringYourOwnDb) { 'true' } else { 'false' })",
        "CreateVpcEndpoints=$CreateVpcEndpoints",
        "ImageUri=$imageUri"
    )
    # DeployH-6 (2026-11-30): VpcId + DbSecretArn are template parameters
    # with no default, so CFN rejects create-change-set with
    # "Parameters: [VpcId, DbSecretArn] must have values" unless we
    # emit them. DbSecretArn is only referenced inside !If
    # [CreateDbCluster, ...] branches -- emit empty in BYO-RDS mode.
    if (-not [string]::IsNullOrEmpty($VpcId)) {
        $kv += "VpcId=$VpcId"
    }
    $kv += "DbSecretArn="
    if (-not [string]::IsNullOrEmpty($PrivateSubnetIds)) {
        $kv += "PrivateSubnetIds=$PrivateSubnetIds"
    }
    if ($BringYourOwnDb) {
        $kv += "ExistingDbClusterEndpoint=$ExistingDbClusterEndpoint"
        $kv += "ExistingDbSecretArn=$ExistingDbSecretArn"
        # M-2 (2026-11-30): forward the migrate-credential ARN to CFN so
        # the Rules block can assert it is non-empty and distinct from
        # ExistingDbSecretArn. The AppFunction role does NOT grant
        # GetSecretValue on this ARN -- see the inline comment in
        # infra/cloudformation/main.yaml at AppFunction role.
        $kv += "MigrateDbSecretArn=$MigrateDbSecretArn"
        $kv += "ExistingDbSecurityGroupId=$ExistingDbSecurityGroupId"
        $kv += "ExistingDbName=$ExistingDbName"
    }

    # DeployH-42 (2026-12-03): forward every operator-supplied CFN
    # parameter from the params file that is not already emitted above
    # and is not a deploy.ps1-only scaffolding key.
    #
    # DeployH-43 (2026-12-03): ADDITIONALLY filter against the CFN
    # template's declared Parameters. Pre-DeployH-43 the forwarding
    # loop sent every non-scaffolding key -- including local-only
    # preflight inputs (BedrockRegion) that the template does not
    # declare -- and CFN rejected the change set with
    # "Parameters: [BedrockRegion] do not exist in the template".
    # Dropping BedrockRegion from the params file was not an option:
    # the preflight validator at $optionalChecks requires it.
    # Fix: parse the CFN template's Parameters: block via regex at
    # deploy time, and forward params-file keys only when the name
    # matches a declared parameter. Keys that are present in the
    # params file but not declared in the template stay available
    # for preflight validation without polluting the change set.
    #
    # Production evidence (pre-DeployH-42): AppFunction env
    # PRAJ_TENANT_INFERENCE_PROFILES="{}" despite the local params
    # file setting it to the real tenant map. BedrockModelId
    # (DeployH-38) hit the same drift. DeployH-42 closed the
    # hardcoded-list drift class; DeployH-43 closes the inverse
    # symptom (over-forwarding local-only preflight keys).
    #
    # JSON values are stringified verbatim so embedded JSON
    # (TenantInferenceProfiles is a JSON string on the CFN parameter)
    # survives unaltered.
    if ($ParamsPath -and (Test-Path $ParamsPath)) {
        $pj = Get-Content $ParamsPath -Raw | ConvertFrom-Json
        $emittedKeys = @($kv | ForEach-Object { ($_ -split '=', 2)[0] })
        # deploy.ps1-only orchestration keys (not CFN parameters).
        $scaffoldingKeys = @(
            'AccountId', 'StackName', 'Region',
            'ArtifactBucket', 'ImageTag'
        )
        # DeployH-43: load declared CFN parameter names from the
        # template file. Parse the YAML's Parameters: block via
        # regex -- param names are lines indented exactly two spaces
        # with the name:<EOL> shape (no inline value). Narrow to the
        # Parameters section so unrelated top-level sections
        # (Resources, Outputs) don't leak pseudo-names.
        $declaredCfnParams = @()
        if (Test-Path $TemplatePath) {
            $tmplContent = Get-Content $TemplatePath -Raw
            $paramsBlockMatch = [regex]::Match(
                $tmplContent,
                "(?ms)^Parameters:\s*\r?\n(.+?)(?=^[A-Za-z])"
            )
            if ($paramsBlockMatch.Success) {
                $paramsBlock = $paramsBlockMatch.Groups[1].Value
                $nameMatches = [regex]::Matches(
                    $paramsBlock,
                    "(?m)^  ([A-Za-z][A-Za-z0-9]*)\s*:\s*$"
                )
                foreach ($nm in $nameMatches) {
                    $declaredCfnParams += $nm.Groups[1].Value
                }
            }
        }

        foreach ($prop in $pj.PSObject.Properties) {
            $name = $prop.Name
            if ($emittedKeys -contains $name) { continue }
            if ($scaffoldingKeys -contains $name) { continue }
            # DeployH-43: refuse to forward a key the CFN template
            # does not declare. Local-only preflight inputs
            # (BedrockRegion) stay in the params file for the
            # validator but never reach CFN.
            if ($declaredCfnParams.Count -gt 0 -and -not ($declaredCfnParams -contains $name)) {
                Write-Log ("Params file key '{0}' not declared in CFN template -- not forwarded" -f $name) 'INFO'
                continue
            }
            $val = [string]$prop.Value
            $kv += "$name=$val"
        }
    }

    return $kv
}

function Get-StackState {
    # Returns @{ Exists=$true/$false; Status='...' } without throwing on
    # ValidationError "Stack with id ... does not exist".
    $d = Invoke-Aws -Arguments @('cloudformation','describe-stacks','--stack-name',$StackName,'--region',$Region,'--output','json') -AllowNonZero
    if ($d.ExitCode -ne 0) {
        if ($d.Stderr -match 'does not exist') {
            return @{ Exists = $false; Status = $null }
        }
        throw "describe-stacks failed: $($d.Stderr)"
    }
    $status = (($d.Stdout | ConvertFrom-Json).Stacks[0]).StackStatus
    return @{ Exists = $true; Status = $status }
}

function Wait-ChangeSet {
    param([string] $ChangeSetName, [int] $TimeoutSec = 180)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $r = Invoke-Aws -Arguments @('cloudformation','describe-change-set','--change-set-name',$ChangeSetName,'--stack-name',$StackName,'--region',$Region,'--output','json') -AllowNonZero
        if ($r.ExitCode -ne 0) { throw "describe-change-set failed: $($r.Stderr)" }
        $obj = $r.Stdout | ConvertFrom-Json
        if ($obj.Status -eq 'CREATE_COMPLETE') { return $obj }
        if ($obj.Status -eq 'FAILED') {
            # FAILED with reason "didn't contain changes" is a benign no-op.
            return $obj
        }
        Start-Sleep -Seconds 3
    }
    throw "change set $ChangeSetName did not finalise within ${TimeoutSec}s"
}

function Invoke-Plan {
    $state = Get-StackState
    $changeSetType = if ($state.Exists) { 'UPDATE' } else { 'CREATE' }
    $changeSetName = "praj-$Env-cs-" + (Get-Date -Format 'yyyyMMddHHmmss')
    $overrides = Get-ParameterOverrides

    # DeployH-5 (2026-11-30): AWS CLI shorthand "ParameterKey=K,ParameterValue=V"
    # treats a comma inside V as a struct separator -- so PrivateSubnetIds=
    # subnet-a,subnet-b parses as {ParameterKey=PrivateSubnetIds,
    # ParameterValue=subnet-a, "subnet-b"} and raises "Invalid type for
    # Parameters[n].ParameterValue". Fix: serialise parameters as a JSON
    # array (file://<path>) instead of shorthand pairs. CloudFormation
    # CommaDelimitedList parameters accept a plain comma-separated string
    # inside the JSON value field -- the splitting is done server-side.
    $paramObjects = foreach ($kv in $overrides) {
        $eq = $kv.IndexOf('=')
        [pscustomobject]@{
            ParameterKey   = $kv.Substring(0, $eq)
            ParameterValue = $kv.Substring($eq + 1)
        }
    }
    # $overrides always has >=4 entries on this path (Env, BringYourOwnDb,
    # CreateVpcEndpoints, ImageUri are unconditional), so PS 5.1's single-
    # element array unwrap for ConvertTo-Json cannot fire here.
    $paramsFile = Join-Path (Split-Path -Parent $script:ChangeSetFile) 'last-cfn-params.json'
    $utf8NoBom  = New-Object System.Text.UTF8Encoding $false
    # BOM must not be present: AWS CLI's shorthand parser calls json.load,
    # which rejects UTF-8 BOM.
    [System.IO.File]::WriteAllText(
        $paramsFile,
        (ConvertTo-Json -InputObject $paramObjects -Depth 5),
        $utf8NoBom
    )

    Write-Log "Plan: creating ${changeSetType} change set $changeSetName (stack exists=$($state.Exists))" 'INFO'
    Write-Log "Plan: $($paramObjects.Count) parameter(s) written to $paramsFile" 'INFO'
    # DeployH-3: use the S3-uploaded URL if the preflight decided the
    # template was over the inline limit; fall back to inline otherwise.
    if ($script:TemplateUrl) {
        $tmplArgs = @('--template-url', $script:TemplateUrl)
    } else {
        $tmplArgs = @('--template-body', "file://$TemplatePath")
    }
    $args = @('cloudformation','create-change-set',
              '--stack-name', $StackName,
              '--change-set-name', $changeSetName,
              '--change-set-type', $changeSetType) + $tmplArgs + @(
              '--capabilities','CAPABILITY_IAM','CAPABILITY_NAMED_IAM',
              '--region', $Region,
              '--parameters', "file://$paramsFile")

    $r = Invoke-Aws -Arguments $args
    if (-not $r.Stdout) { throw "Plan: create-change-set returned no stdout" }

    $cs = Wait-ChangeSet -ChangeSetName $changeSetName
    if ($cs.Status -eq 'FAILED') {
        if ($cs.StatusReason -match "didn't contain changes|No updates are to be performed") {
            Write-Log "Plan: no changes to deploy (benign)" 'INFO'
        } else {
            throw "Plan: change set FAILED: $($cs.StatusReason)"
        }
    }

    # Persist as JSON so apply knows the type.
    $record = @{
        changeSetName = $changeSetName
        changeSetArn  = $cs.ChangeSetId
        changeSetType = $changeSetType
        stackStatus   = $state.Status
        createdAt     = (Get-Date).ToString('o')
    }
    ($record | ConvertTo-Json -Compress) | Out-File -FilePath $script:ChangeSetFile -Encoding UTF8
    Write-Log "Plan: change set $changeSetName (type=$changeSetType) saved to $($script:ChangeSetFile)" 'INFO'

    $changes = $cs.Changes
    Write-Host ""
    Write-Host "---- Resource changes ($($changes.Count)) ----"
    foreach ($c in $changes) {
        $rc = $c.ResourceChange
        Write-Host (" {0,-8} {1,-40} {2}" -f $rc.Action, $rc.LogicalResourceId, $rc.Replacement)
    }
    Write-Host "----------------------------------------"
}

# -------------------------------------------------------------------
# Phase 5 -- Infra deploy (apply)
# -------------------------------------------------------------------
function Wait-LambdaUpdateComplete {
    param([string] $FunctionName, [int] $TimeoutSec = 120)
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $r = Invoke-Aws -Arguments @('lambda','get-function','--function-name',$FunctionName,'--region',$Region,'--output','json')
        $cfg = ($r.Stdout | ConvertFrom-Json).Configuration
        if ($cfg.LastUpdateStatus -eq 'Successful') { return $cfg }
        if ($cfg.LastUpdateStatus -eq 'Failed') {
            throw "lambda update failed: $($cfg.LastUpdateStatusReason)"
        }
        Start-Sleep -Seconds 3
    }
    throw "lambda update did not complete within ${TimeoutSec}s"
}

function Invoke-Apply {
    if (-not $ConfirmApply) {
        throw "Apply: -ConfirmApply is required to execute the change set."
    }
    # DeployH-12 (2026-11-30): -Resume path. The stack is already in a
    # terminal CREATE_COMPLETE / UPDATE_COMPLETE state; skip the change
    # set execution + wait + AVAILABLE check and jump directly to the
    # post-CFN steps (outputs capture + alias flip). The caller then
    # continues through Invoke-DbIngressAttach + Invoke-S3EndpointAttach
    # + Invoke-Migrations.
    if (-not $Resume) {
        if (-not (Test-Path $script:ChangeSetFile)) {
            throw "Apply: $($script:ChangeSetFile) not found -- run -Action plan first."
        }
        $fi = Get-Item $script:ChangeSetFile
        $ageHours = ((Get-Date) - $fi.LastWriteTime).TotalHours
        if ($ageHours -gt 24) {
            throw "Apply: $($script:ChangeSetFile) is $([math]::Round($ageHours,1))h old -- refusing. Re-run -Action plan."
        }
        $csRec = Get-Content $script:ChangeSetFile -Raw | ConvertFrom-Json
        $csName = $csRec.changeSetName
        $csType = $csRec.changeSetType
    }

    # B3: re-validate the change set is still executable. A stale or already-
    # consumed change set should be refused, and an empty change set is a
    # clean exit 0. Skipped entirely on -Resume (DeployH-12).
    if ($Resume) {
        Write-Log "Apply: -Resume -- skipping change set execute + wait, jumping to outputs capture + alias flip" 'INFO'
    } else {
    $d = Invoke-Aws -Arguments @('cloudformation','describe-change-set','--change-set-name',$csName,'--stack-name',$StackName,'--region',$Region,'--output','json')
    $obj = $d.Stdout | ConvertFrom-Json
    # Trust the ARN recorded at plan time, not just the local file mtime.
    if ($csRec.changeSetArn -and $obj.ChangeSetId -and $obj.ChangeSetId -ne $csRec.changeSetArn) {
        throw "Apply: change set ARN drift. plan=$($csRec.changeSetArn) live=$($obj.ChangeSetId). Re-run plan."
    }
    if ($obj.Status -eq 'FAILED' -and $obj.StatusReason -match "didn't contain changes|No updates are to be performed") {
        Write-Log "Apply: no changes, nothing to apply" 'INFO'
        return
    }
    if ($obj.ExecutionStatus -ne 'AVAILABLE') {
        throw "Apply: change set execution status = $($obj.ExecutionStatus), expected AVAILABLE. Re-run plan."
    }
    if ($obj.Status -notin @('CREATE_COMPLETE','UPDATE_COMPLETE_CLEANUP_IN_PROGRESS')) {
        throw "Apply: change set status = $($obj.Status), not executable."
    }

    # Also assert the stack's own status is terminal before we try to
    # execute. REVIEW_IN_PROGRESS is the first-time CREATE pre-execute
    # state, so it is allowed; anything else *_IN_PROGRESS or *_FAILED
    # means a concurrent change is running or the stack is wedged.
    $okStatuses = @('CREATE_COMPLETE','UPDATE_COMPLETE','UPDATE_ROLLBACK_COMPLETE','REVIEW_IN_PROGRESS')
    $ds = Invoke-Aws -Arguments @('cloudformation','describe-stacks','--stack-name',$StackName,'--region',$Region,'--output','json') -AllowNonZero
    if ($ds.ExitCode -eq 0) {
        $liveStatus = (($ds.Stdout | ConvertFrom-Json).Stacks[0]).StackStatus
        if ($liveStatus -notin $okStatuses) {
            throw "Apply: stack status = $liveStatus, not in allow list $($okStatuses -join ','). Refusing."
        }
    }

    Write-Log "Apply: executing ${csType} change set $csName" 'INFO'
    [void](Invoke-Aws -Arguments @('cloudformation','execute-change-set','--change-set-name',$csName,'--stack-name',$StackName,'--region',$Region))

    $waitCmd = if ($csType -eq 'CREATE') { 'stack-create-complete' } else { 'stack-update-complete' }
    Write-Log "Apply: waiting for $waitCmd (long-running)" 'INFO'
    $waitResult = Invoke-Aws -Arguments @('cloudformation','wait',$waitCmd,'--stack-name',$StackName,'--region',$Region) -TimeoutSec 1800 -AllowNonZero
    if ($waitResult.ExitCode -ne 0) {
        # Dump the last 10 failed events to help the operator diagnose.
        $ev = Invoke-Aws -Arguments @('cloudformation','describe-stack-events','--stack-name',$StackName,'--max-items','20','--region',$Region,'--output','json') -AllowNonZero
        if ($ev.ExitCode -eq 0) {
            $failed = (($ev.Stdout | ConvertFrom-Json).StackEvents | Where-Object { $_.ResourceStatus -match 'FAIL' } | Select-Object -First 10)
            foreach ($e in $failed) {
                Write-Log ("stack-event {0,-30} {1,-25} {2}" -f $e.LogicalResourceId, $e.ResourceStatus, $e.ResourceStatusReason) 'ERROR'
            }
        }
        throw "Apply: $waitCmd failed"
    }
    }  # end of: if (-not $Resume) { ... } else { ... <normal apply body> }

    # Capture stack outputs — avoid JMESPath (see Preflight note) and
    # extract Stacks[0].Outputs in PowerShell. Downstream code reads
    # $script:OutputsFile as a JSON array of Output objects.
    $dsRes = Invoke-Aws -Arguments @('cloudformation','describe-stacks','--stack-name',$StackName,'--region',$Region,'--output','json')
    try {
        $dsObj = $dsRes.Stdout | ConvertFrom-Json -ErrorAction Stop
    } catch {
        throw "Apply: describe-stacks returned non-JSON payload"
    }
    if (-not $dsObj.Stacks -or @($dsObj.Stacks).Count -eq 0) {
        throw "Apply: describe-stacks returned no stacks for $StackName"
    }
    $outputsArr = @($dsObj.Stacks[0].Outputs)
    ($outputsArr | ConvertTo-Json -Depth 20) | Out-File -FilePath $script:OutputsFile -Encoding UTF8
    Write-Log "Apply: outputs written to $($script:OutputsFile)" 'INFO'

    # B1: Lambda + alias safety.
    # 1) Capture the current CodeSha256 BEFORE update-function-code.
    # 2) update-function-code WITHOUT --publish (we publish explicitly only
    #    if the image sha actually changed).
    # 3) Poll get-function until LastUpdateStatus=Successful.
    # 4) Compare new vs old sha; if unchanged, keep the alias where it is.
    # 5) If changed, publish-version with a dated description and flip
    #    alias live to the new version.
    # The API Gateway integration references the alias ARN by name
    # (IntegrationUri: !Ref AppFunctionAlias → ...:function:<fn>:live), so
    # flipping the alias is sufficient; the integration URI itself does not
    # need re-POSTing.
    # DeployH-12 (2026-11-30): previous line read "$outs.Stdout" -- $outs
    # was never defined in this function (the describe-stacks response is
    # $dsRes/$dsObj above); $null.Stdout silently returned $null, then
    # $null | ConvertFrom-Json returned $null, then $null | Where-Object
    # threw "Cannot bind argument to parameter 'InputObject' because it
    # is null." This bug was shielded by every prior apply failing at
    # CFN before this line; it surfaced the first time CREATE_COMPLETE
    # was reached. Reuse the already-computed $outputsArr from the
    # describe-stacks round-trip above -- no extra I/O, no race.
    $outputs = $outputsArr
    if (-not $outputs -or @($outputs).Count -eq 0) {
        throw "Apply: stack outputs are empty (describe-stacks returned no Outputs for $StackName)"
    }
    $fnName = ($outputs | Where-Object { $_.OutputKey -eq 'FunctionName' }).OutputValue
    if ([string]::IsNullOrEmpty($fnName)) { throw "Apply: FunctionName missing from outputs" }
    $imageUri = "$($script:EcrRepo):$($script:ImageTag)"

    $before = Invoke-Aws -Arguments @('lambda','get-function-configuration','--function-name',$fnName,'--region',$Region,'--output','json')
    $oldSha = ($before.Stdout | ConvertFrom-Json).CodeSha256
    $oldArn = ($before.Stdout | ConvertFrom-Json).FunctionArn
    Write-Log "Apply: function $fnName current sha $($oldSha.Substring(0,12))... arn ends $($oldArn.Substring($oldArn.Length - 8))" 'INFO'

    # Capture the NEW sha from update-function-code's own response -- this
    # is authoritative and avoids the stale-read race where a poll sees the
    # PRIOR update's Successful status. The AWS waiter below is the
    # purpose-built sync for "last update is done".
    Write-Log "Apply: update-function-code -> $imageUri" 'INFO'
    $upd = Invoke-Aws -Arguments @('lambda','update-function-code','--function-name',$fnName,'--image-uri',$imageUri,'--region',$Region,'--output','json')
    $newSha = ($upd.Stdout | ConvertFrom-Json).CodeSha256

    [void](Invoke-Aws -Arguments @('lambda','wait','function-updated','--function-name',$fnName,'--region',$Region) -TimeoutSec 600)
    Write-Log "Apply: function-updated waiter returned, new sha $($newSha.Substring(0,12))..." 'INFO'

    # DeployH-17 (2026-11-30): the previous early return
    #   if ($newSha -eq $oldSha) { return }
    # produced a stale-alias bug: CFN's execute-change-set during a
    # prior apply already updates AppFunction's code (CFN calls
    # update-function-code internally when AppFunction.Code.ImageUri
    # changes). By the time this block runs, $LATEST already reflects
    # the new image, so $oldSha == $newSha and the alias flip was
    # skipped -- leaving :live + :stage pinned to an OLDER numbered
    # version from a prior deploy.ps1 publish. API Gateway served
    # the old code, operator had to manually `update-alias
    # --function-version <new>`. Fix: always publish-version + flip
    # both aliases on apply. Lambda allows many versions; the
    # version description carries the deploy timestamp + sha so an
    # audit trail persists in the console.
    $shortSha = $newSha.Substring(0, 12)
    $desc = "deploy " + (Get-Date -Format 'yyyyMMdd-HHmmss') + " sha=$shortSha"
    $verResult = Invoke-Aws -Arguments @('lambda','publish-version','--function-name',$fnName,'--description',$desc,'--region',$Region,'--output','json')
    $newVersion = ($verResult.Stdout | ConvertFrom-Json).Version
    Write-Log "Apply: publish-version -> $newVersion" 'INFO'

    # H — flip :stage FIRST, then :live. Two reasons:
    # (1) SFN Deny on :live means SFN only ever hits :stage, so :stage must
    #     point at the new version before any in-flight SFN execution picks up;
    # (2) if :stage flip fails, we never advance :live and API Gateway keeps
    #     serving the known-good version. Flipping :live first would leave a
    #     window where API Gateway serves new code while SFN still invokes old.
    $stageAliasName = 'stage'
    if ($ParamsPath -and (Test-Path $ParamsPath)) {
        try {
            $params = Get-Content $ParamsPath -Raw | ConvertFrom-Json
            if ($params.StageAliasName) { $stageAliasName = [string]$params.StageAliasName }
        } catch { }
    }
    [void](Invoke-Aws -Arguments @('lambda','update-alias','--function-name',$fnName,'--name',$stageAliasName,'--function-version',$newVersion,'--region',$Region))
    Write-Log "Apply: alias $stageAliasName -> version $newVersion (SFN stage target, flipped first)" 'INFO'

    [void](Invoke-Aws -Arguments @('lambda','update-alias','--function-name',$fnName,'--name','live','--function-version',$newVersion,'--region',$Region))
    Write-Log "Apply: alias live -> version $newVersion" 'INFO'
}

# -------------------------------------------------------------------
# Phase 5.5 -- Network configuration (DeployH-10, 2026-11-30)
#
# CloudFormation completes with LambdaSecurityGroup in place but the
# pre-existing RDS cluster (BYO-RDS) is in a separate SG the stack
# does NOT manage. Likewise the S3 gateway endpoint is created with
# RouteTableIds=[] (DeployH-9) because CFN cannot infer the private-
# subnet route tables from PrivateSubnetIds alone. Both were previously
# post-apply operator steps -- which is WRONG because Invoke-Migrations
# runs immediately after Invoke-Apply and needs the RDS ingress to
# reach the DB from the Lambda. The correct order is:
#
#   Invoke-Apply (CFN)
#     -> Invoke-DbIngressAttach    (RDS SG ingress from LambdaSG)
#     -> Invoke-S3EndpointAttach   (S3 gateway to route tables)
#     -> Invoke-Migrations         (alembic upgrade head)
#     -> Invoke-Smoke (separate -Action smoke by operator)
#
# Both steps are idempotent -- the duplicate-rule and already-
# associated error codes are caught and treated as success.
# -------------------------------------------------------------------

function Invoke-DbIngressAttach {
    if (-not $BringYourOwnDb) {
        Write-Log "DbIngressAttach: skipped (BringYourOwnDb=false; stack manages Aurora SG)" 'INFO'
        return
    }
    if (-not (Test-Path $script:OutputsFile)) {
        throw "DbIngressAttach: $($script:OutputsFile) not found -- Invoke-Apply must run first."
    }
    $outputs = Get-Content $script:OutputsFile -Raw | ConvertFrom-Json
    $lambdaSg = ($outputs | Where-Object { $_.OutputKey -eq 'LambdaSecurityGroupId' }).OutputValue
    if ([string]::IsNullOrEmpty($lambdaSg)) {
        throw "DbIngressAttach: LambdaSecurityGroupId missing from stack outputs"
    }
    if ([string]::IsNullOrEmpty($ExistingDbSecurityGroupId)) {
        throw "DbIngressAttach: ExistingDbSecurityGroupId is empty (BYO-RDS requires it)"
    }
    $dbPort = if ([string]::IsNullOrEmpty($ExistingDbPort)) { "5432" } else { $ExistingDbPort }
    Write-Log "DbIngressAttach: authorizing $lambdaSg -> $ExistingDbSecurityGroupId tcp/$dbPort" 'INFO'
    $r = Invoke-Aws -Arguments @(
        'ec2','authorize-security-group-ingress',
        '--group-id', $ExistingDbSecurityGroupId,
        '--protocol', 'tcp',
        '--port', $dbPort,
        '--source-group', $lambdaSg,
        '--region', $Region
    ) -AllowNonZero
    if ($r.ExitCode -eq 0) {
        Write-Log "DbIngressAttach: ingress added" 'INFO'
    } elseif ($r.Stderr -match 'InvalidPermission\.Duplicate') {
        Write-Log "DbIngressAttach: rule already exists -- idempotent no-op" 'INFO'
    } else {
        throw "DbIngressAttach: authorize-security-group-ingress failed: $(Redact-ArnForLog $r.Stderr)"
    }
}

function Invoke-S3EndpointAttach {
    if ($CreateVpcEndpoints -ne 'true') {
        Write-Log "S3EndpointAttach: skipped (CreateVpcEndpoints=$CreateVpcEndpoints)" 'INFO'
        return
    }
    if ([string]::IsNullOrEmpty($PrivateSubnetIds)) {
        throw "S3EndpointAttach: PrivateSubnetIds is empty"
    }
    # Resolve VpcEndpointS3 physical id from the stack (not the outputs
    # file -- it is not exported by the template).
    $r1 = Invoke-Aws -Arguments @(
        'cloudformation','describe-stack-resources',
        '--stack-name', $StackName, '--region', $Region,
        '--query', "StackResources[?LogicalResourceId=='VpcEndpointS3'].PhysicalResourceId",
        '--output', 'text'
    )
    $vpceId = $r1.Stdout.Trim()
    if ([string]::IsNullOrEmpty($vpceId)) {
        throw "S3EndpointAttach: VpcEndpointS3 not found in stack resources"
    }
    # Look up the route tables associated with the operator-supplied
    # PrivateSubnetIds. CFN cannot do this lookup without a custom
    # resource; this is the inline equivalent of the
    # S3EndpointRouteTableAttachCommand stack output (DeployH-9).
    $r2 = Invoke-Aws -Arguments @(
        'ec2','describe-route-tables',
        '--filters', "Name=association.subnet-id,Values=$PrivateSubnetIds",
        '--query', 'RouteTables[].RouteTableId',
        '--output', 'text',
        '--region', $Region
    )
    $rtbIds = @(($r2.Stdout -split '\s+') |
                Where-Object { $_ -match '^rtb-' } |
                Select-Object -Unique)
    if ($rtbIds.Count -eq 0) {
        throw "S3EndpointAttach: no route tables found for subnets [$PrivateSubnetIds]"
    }
    Write-Log "S3EndpointAttach: attaching $vpceId to [$($rtbIds -join ',')]" 'INFO'
    $args = @(
        'ec2','modify-vpc-endpoint',
        '--vpc-endpoint-id', $vpceId,
        '--add-route-table-ids'
    ) + $rtbIds + @('--region', $Region)
    $r3 = Invoke-Aws -Arguments $args -AllowNonZero
    if ($r3.ExitCode -eq 0) {
        Write-Log "S3EndpointAttach: attached" 'INFO'
    } elseif ($r3.Stderr -match 'already associated|RouteAlreadyExists|DuplicateRouteTableAssociation') {
        Write-Log "S3EndpointAttach: route table(s) already associated -- idempotent no-op" 'INFO'
    } else {
        throw "S3EndpointAttach: modify-vpc-endpoint failed: $(Redact-ArnForLog $r3.Stderr)"
    }
}

# -------------------------------------------------------------------
# Phase 6 -- DB migrations
# -------------------------------------------------------------------
function Invoke-Migrations {
    # Default path: invoke the deployed Lambda with {"action":"migrate"}.
    # The function runs alembic.command.upgrade(cfg, "head") against the same
    # DB URL the FastAPI app resolves. This is the only path that works
    # without a VPN -- the RDS lives in a private subnet, so the operator
    # laptop cannot reach it directly.
    if ($MigrateVia -eq 'lambda') {
        if (-not (Test-Path $script:OutputsFile)) {
            throw "Migrations: $($script:OutputsFile) not found -- run -Action apply first."
        }
        $outputs = Get-Content $script:OutputsFile -Raw | ConvertFrom-Json
        $fnName = ($outputs | Where-Object { $_.OutputKey -eq 'FunctionName' }).OutputValue
        if ([string]::IsNullOrEmpty($fnName)) { throw "Migrations: FunctionName missing from outputs" }
        $migArn = ($outputs | Where-Object { $_.OutputKey -eq 'MigrateTokenSecretArn' }).OutputValue
        if ([string]::IsNullOrEmpty($migArn)) { throw "Migrations: MigrateTokenSecretArn missing from outputs (stack out of date?)" }

        # M-2 (2026-11-30): fetch BOTH secrets under the operator's AWS
        # identity -- (1) the HMAC migrate token (auth gate for the
        # action) and (2) the praj_migrator DB credentials (passed
        # inline as event.db_credentials). The AppFunction Lambda role
        # has NO GetSecretValue grant on MigrateDbSecretArn; migration
        # credentials reach the Lambda only through this payload.
        if ([string]::IsNullOrEmpty($MigrateDbSecretArn)) {
            throw "Migrations: -MigrateDbSecretArn must be set (M-2 runtime/migrate separation)."
        }
        $respFile = Join-Path (Get-Location) '.deploy/migrate-response.json'
        $inv = $null
        $tokRes = Invoke-Aws -Arguments @('secretsmanager','get-secret-value','--secret-id',$migArn,'--region',$Region,'--query','SecretString','--output','text')
        $dbRes  = Invoke-Aws -Arguments @('secretsmanager','get-secret-value','--secret-id',$MigrateDbSecretArn,'--region',$Region,'--query','SecretString','--output','text')
        try {
            $tokJson = $tokRes.Stdout | ConvertFrom-Json
            $migToken = $tokJson.migrate_token
            if ([string]::IsNullOrEmpty($migToken)) { throw "Migrations: migrate_token key missing from secret" }

            $dbJson = $dbRes.Stdout | ConvertFrom-Json
            foreach ($k in 'username','password','host','port','dbname') {
                if ([string]::IsNullOrEmpty([string]$dbJson.$k)) {
                    throw "Migrations: migrate secret missing required key '$k'"
                }
            }
            # Refuse if the migrate secret's username accidentally
            # matches the master convention -- defence-in-depth against
            # an operator wiring MigrateDbSecretArn at the master secret.
            if ($dbJson.username -match '(?i)(^master$|^postgres$|^admin$|_master$)') {
                throw "Migrations: migrate secret username '$($dbJson.username)' looks like master. Point MigrateDbSecretArn at the praj_migrator secret, not master."
            }

            Write-Log "Migrations: invoking $fnName (action=migrate, unqualified; db_credentials inline from MigrateDbSecretArn)" 'INFO'
            $dbCreds = @{
                username = $dbJson.username
                password = $dbJson.password
                host     = $dbJson.host
                port     = [int]$dbJson.port
                dbname   = $dbJson.dbname
            }
            $payloadObj = @{ action = 'migrate'; auth_token = $migToken; db_credentials = $dbCreds }
            $payload = ($payloadObj | ConvertTo-Json -Compress)
            # DeployH-13 (2026-11-30): pin the AWS CLI's own read timeout
            # to match our outer TimeoutSec, AND disable client-side
            # retries for this single call. The default --cli-read-timeout
            # is 60s; a cold Lambda doing a VPC-endpoint-fronted
            # Secrets Manager + KMS fetch + Alembic upgrade can easily
            # exceed that. When the CLI socket times out it fires a new
            # Invoke under the Invoke-Aws default AWS_MAX_ATTEMPTS=3,
            # starting a SECOND concurrent Lambda invocation that races
            # the first on CREATE TABLE alembic_version. Two scoped
            # overrides via the process-level env fix both:
            #   AWS_MAX_ATTEMPTS=1  disables retry for this one call
            #   --cli-read-timeout 900 matches our outer timeout
            #   --cli-connect-timeout 10 keeps the connect gate short
            $oldMax = [Environment]::GetEnvironmentVariable('AWS_MAX_ATTEMPTS', 'Process')
            [Environment]::SetEnvironmentVariable('AWS_MAX_ATTEMPTS', '1', 'Process')
            try {
                $inv = Invoke-Aws -Arguments @('lambda','invoke',
                    '--function-name', $fnName,
                    '--payload', $payload,
                    '--cli-binary-format', 'raw-in-base64-out',
                    '--cli-read-timeout', '900',
                    '--cli-connect-timeout', '10',
                    '--region', $Region,
                    '--output', 'json',
                    $respFile) -TimeoutSec 900 -AllowNonZero
            } finally {
                [Environment]::SetEnvironmentVariable('AWS_MAX_ATTEMPTS', $oldMax, 'Process')
            }
        } finally {
            # Scrub plaintext from process memory promptly.
            $migToken = $null; $tokJson = $null; $tokRes = $null
            $dbJson = $null;   $dbRes  = $null;  $dbCreds = $null
            $payload = $null;  $payloadObj = $null
        }

        if ($inv.ExitCode -ne 0) {
            throw "Migrations: lambda invoke exited $($inv.ExitCode): $($inv.Stderr)"
        }
        $meta = $inv.Stdout | ConvertFrom-Json
        if ($meta.FunctionError) {
            $body = if (Test-Path $respFile) { Get-Content $respFile -Raw } else { '<no response file>' }
            Write-Log "Migrations: FunctionError=$($meta.FunctionError) body=$body" 'ERROR'
            throw "Migrations: lambda returned FunctionError"
        }
        if (-not (Test-Path $respFile)) { throw "Migrations: response file $respFile missing" }
        $resp = Get-Content $respFile -Raw | ConvertFrom-Json
        if ($resp.status -ne 'ok') {
            throw "Migrations: lambda response status=$($resp.status) body=$(Get-Content $respFile -Raw)"
        }
        Write-Log "Migrations: lambda upgrade head OK (head=$($resp.ran))" 'INFO'
        return
    }

    # Fallback: local alembic. Requires VPN / bastion / port-forward to the
    # RDS SG. Keep this for operators who have a direct route.
    if ([string]::IsNullOrEmpty($ExistingDbSecretArn)) {
        Write-Log "Migrations: no ExistingDbSecretArn; skipping local migrate" 'WARN'
        return
    }
    Write-Log "Migrations: -MigrateVia local requires VPN / port-forward to the RDS SG" 'WARN'
    $raw = (Invoke-Aws -Arguments @('secretsmanager','get-secret-value','--secret-id',$ExistingDbSecretArn,'--region',$Region,'--output','text','--query','SecretString')).Stdout
    $s = $raw | ConvertFrom-Json

    $encodedPw = [uri]::EscapeDataString($s.password)
    $dbUrl = "postgresql+psycopg://$($s.username):$encodedPw@$($s.host):$($s.port)/$($s.dbname)"
    Write-Log "Migrations: connecting to $($s.host):$($s.port)/$($s.dbname) as $($s.username)" 'INFO'

    try {
        $env:PRAJ_DB_URL = $dbUrl
        & ./.venv/Scripts/python.exe -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw "alembic upgrade head failed" }
        Write-Log "Migrations: alembic upgrade head OK" 'INFO'
    } finally {
        if (Test-Path Env:PRAJ_DB_URL) { Remove-Item Env:PRAJ_DB_URL }
        # Scrub local copies.
        $dbUrl = $null
        $encodedPw = $null
        $raw = $null
        $s = $null
    }
}

# -------------------------------------------------------------------
# Phase 7 -- Smoke test
# -------------------------------------------------------------------
# SMOKE READ-ONLY INVARIANT.
#   The smoke phase is explicitly read-only: it exists to prove
#   (a) API Gateway responds, (b) Lambda cold-start succeeds, and
#   (c) the health probe body shape matches the contract. It is NOT a
#   functional test. Any verb other than GET and any path outside the
#   two below is REJECTED by Invoke-SmokeGet. The allowlist prevents a
#   future contributor from accidentally POST /documents or DELETE
#   /review/... from the smoke path.
#
#   Allowed:  GET /health, GET /openapi.json.
#   Denied:   any /admin/*, POST /documents, any /review/*, any non-GET.
#
# /health is a public route; every other route requires the Cognito JWT
# authorizer. Operator can override by passing -SkipTests to skip the
# optional integration suite.

$script:SmokeAllowlist = @(
    @{ Method = 'GET'; Path = '/health' },
    @{ Method = 'GET'; Path = '/openapi.json' }
)

function Invoke-SmokeGet {
    # invariant: allowlist is authoritative. Anything not on $script:SmokeAllowlist
    # is rejected -- downstream regex second-guessing is unnecessary.
    param(
        [Parameter(Mandatory)] [string] $BaseUrl,
        [Parameter(Mandatory)] [string] $Path
    )
    $allowed = $false
    foreach ($entry in $script:SmokeAllowlist) {
        if ($entry.Method -eq 'GET' -and $entry.Path -eq $Path) { $allowed = $true; break }
    }
    if (-not $allowed) {
        throw "Smoke allowlist violation: GET $Path is not permitted"
    }
    $url = "$BaseUrl$Path"
    Write-Log "Smoke: GET $url" 'INFO'
    $start = Get-Date
    try {
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 30
    } catch {
        # Re-raise with the response status when available so caller can decide
        # whether a 401 is acceptable for this path.
        $resp = $_.Exception.Response
        if ($resp) {
            $code = $resp.StatusCode.Value__
            $latency = [int]((Get-Date) - $start).TotalMilliseconds
            return [pscustomobject]@{ StatusCode = $code; Content = ''; LatencyMs = $latency; IsError = $true }
        }
        throw
    }
    $latency = [int]((Get-Date) - $start).TotalMilliseconds
    return [pscustomobject]@{ StatusCode = $r.StatusCode; Content = $r.Content; LatencyMs = $latency; IsError = $false }
}

function Invoke-Smoke {
    if (-not (Test-Path $script:OutputsFile)) {
        throw "Smoke: $($script:OutputsFile) not found -- run -Action apply first."
    }
    $outputs = Get-Content $script:OutputsFile -Raw | ConvertFrom-Json
    $apiEndpoint = ($outputs | Where-Object { $_.OutputKey -eq 'ApiEndpoint' }).OutputValue
    if ([string]::IsNullOrEmpty($apiEndpoint)) { throw "Smoke: ApiEndpoint missing from outputs" }
    Write-Log "Smoke: ApiEndpoint = $apiEndpoint" 'INFO'

    # Step 1: /health must return 200 + {"status":"ok"} (public route).
    $h = Invoke-SmokeGet -BaseUrl $apiEndpoint -Path '/health'
    if ($h.IsError -or $h.StatusCode -ne 200) {
        throw "Smoke: /health returned $($h.StatusCode), expected 200"
    }
    if ($h.Content -notmatch '"status"\s*:\s*"ok"') {
        throw ("Smoke: /health body did not contain status:ok -- got: " + $h.Content)
    }
    Write-Log "Smoke: /health 200 + status:ok ($($h.LatencyMs)ms)" 'INFO'

    # Step 2: /openapi.json served by FastAPI. In prod this route is
    # disabled at the app layer (create_app() passes openapi_url=None when
    # settings.is_prod), so the probe is skipped there. Dev + staging
    # still hit it: 401 is the correct signal that the JWT authorizer is
    # wired; 200 means authorizer-not-enforcing (warn).
    if ($Env -eq 'prod') {
        Write-Log "Smoke: /openapi.json probe skipped in prod (openapi disabled at app layer)" 'INFO'
        Write-Host ""
        Write-Host ("Smoke summary: /health={0} ({1}ms)  /openapi.json=skipped(prod)" -f $h.StatusCode, $h.LatencyMs)
    } else {
        $o = Invoke-SmokeGet -BaseUrl $apiEndpoint -Path '/openapi.json'
        if ($o.IsError) {
            if ($o.StatusCode -eq 401) {
                Write-Log "Smoke: /openapi.json 401 as expected -- JWT authorizer is wired ($($o.LatencyMs)ms)" 'INFO'
            } else {
                throw "Smoke: /openapi.json unexpected status: $($o.StatusCode)"
            }
        } elseif ($o.StatusCode -eq 200) {
            Write-Log "Smoke: /openapi.json 200 (public -- JWT not enforced) ($($o.LatencyMs)ms)" 'WARN'
        } else {
            throw "Smoke: /openapi.json returned $($o.StatusCode), expected 200 or 401"
        }
        Write-Host ""
        Write-Host ("Smoke summary: /health={0} ({1}ms)  /openapi.json={2} ({3}ms)" -f $h.StatusCode, $h.LatencyMs, $o.StatusCode, $o.LatencyMs)
    }

    if (($Env -ne 'prod') -and (-not $SkipTests)) {
        $testsPath = 'tests/integration/test_api.py'
        if (Test-Path $testsPath) {
            Write-Log "Smoke: running integration tests" 'INFO'
            & ./.venv/Scripts/pytest.exe $testsPath -v
            if ($LASTEXITCODE -ne 0) { throw "Smoke: pytest integration failures" }
        }
    }

    # H — optional end-to-end SFN smoke. Off by default; opt in with -RunSfnSmoke.
    # Starts a real execution from scripts/deploy/smoke-fixture.json and polls
    # for SUCCEEDED with a 10-minute deadline. Only non-prod.
    if ($RunSfnSmoke -and $Env -ne 'prod') {
        $smArn = ($outputs | Where-Object { $_.OutputKey -eq 'DocumentPipelineArn' }).OutputValue
        if ([string]::IsNullOrEmpty($smArn)) { throw "Smoke(SFN): DocumentPipelineArn missing from outputs" }
        $fixture = 'scripts/deploy/smoke-fixture.json'
        if (-not (Test-Path $fixture)) { throw "Smoke(SFN): $fixture not found" }
        Write-Log "Smoke(SFN): starting execution on $smArn" 'INFO'
        $start = Invoke-Aws -Arguments @('stepfunctions','start-execution','--state-machine-arn',$smArn,'--input',"file://$fixture",'--region',$Region,'--output','json')
        $startJson = $start.Stdout | ConvertFrom-Json
        $execArn = $startJson.executionArn
        Write-Log "Smoke(SFN): executionArn = $execArn" 'INFO'
        $deadline = (Get-Date).AddMinutes(10)
        $status = 'RUNNING'
        while ((Get-Date) -lt $deadline -and $status -eq 'RUNNING') {
            Start-Sleep -Seconds 15
            $d = Invoke-Aws -Arguments @('stepfunctions','describe-execution','--execution-arn',$execArn,'--region',$Region,'--output','json')
            $status = ($d.Stdout | ConvertFrom-Json).status
            Write-Log "Smoke(SFN): status=$status" 'INFO'
        }
        if ($status -ne 'SUCCEEDED') { throw "Smoke(SFN): execution ended with status=$status (not SUCCEEDED)" }
        Write-Log "Smoke(SFN): SUCCEEDED" 'INFO'
    }

    # DeployH-3 -- sweeper smoke is a separate opt-in. Gated so the
    # SFN smoke stays read-only by default; operator must pass
    # -RunSweeperSmoke explicitly to exercise it.
    if ($RunSweeperSmoke -and $Env -ne 'prod') {
        $sweeperFn = "praj-$Env-orphan-sweeper"
        $sweeperOut = Join-Path $env:TEMP "praj-sweeper-smoke.json"
        Write-Log "Smoke(Sweeper): invoking $sweeperFn with dry_run" 'INFO'
        # Dry-run payload: the sweeper handler accepts {"on_demand": true}
        # to run off-schedule; dry_run tells the operator this is a probe
        # not a real orphan replay. Sweep is still bounded by the sweeper's
        # own batch limit; no live SFN send_task_success is suppressed.
        $sw = Invoke-Aws -Arguments @(
            'lambda','invoke',
            '--function-name',$sweeperFn,
            '--payload','{"on_demand": true, "dry_run": true}',
            '--cli-binary-format','raw-in-base64-out',
            '--region',$Region,
            $sweeperOut
        ) -AllowNonZero
        if ($sw.ExitCode -ne 0) {
            Write-Log "Smoke(Sweeper): invoke failed (non-fatal for SFN smoke)" 'WARN'
        } else {
            $body = Get-Content $sweeperOut -Raw
            Write-Log "Smoke(Sweeper): response = $body" 'INFO'
            Remove-Item $sweeperOut -ErrorAction SilentlyContinue
        }
    }

    # DeployH-1 -- -RunPostgresMigration is only honoured during
    # -Action apply (via Invoke-Migrations). Smoke is read-only; silently
    # skipping here instead of removing the flag entirely keeps the help
    # text + param block consistent with the apply path.
    if ($false -and $RunPostgresMigration -and $Env -ne 'prod') {
        $fnName = ($outputs | Where-Object { $_.OutputKey -eq 'FunctionName' }).OutputValue
        $migrateSecret = ($outputs | Where-Object { $_.OutputKey -eq 'MigrateTokenSecretArn' }).OutputValue
        if ([string]::IsNullOrEmpty($fnName)) { throw "Migrate: FunctionName output missing" }
        if ([string]::IsNullOrEmpty($migrateSecret)) { throw "Migrate: MigrateTokenSecretArn output missing" }

        $sec = Invoke-Aws -Arguments @('secretsmanager','get-secret-value','--secret-id',$migrateSecret,'--region',$Region,'--output','json')
        $token = ((($sec.Stdout | ConvertFrom-Json).SecretString) | ConvertFrom-Json).migrate_token
        if ([string]::IsNullOrEmpty($token)) { throw "Migrate: token not found in secret" }

        # Build the payload file so the token never shows up in process
        # argv or in the log line. Cleaned up in the finally.
        $tmp = New-TemporaryFile
        $out = New-TemporaryFile
        try {
            $payloadJson = @{ action = 'migrate'; auth_token = $token } | ConvertTo-Json -Compress
            Set-Content -Path $tmp.FullName -Value $payloadJson -NoNewline -Encoding utf8
            Write-Log "Migrate: invoking $fnName (alembic upgrade head)" 'INFO'
            $r = Invoke-Aws -Arguments @(
                'lambda','invoke',
                '--function-name',$fnName,
                '--payload',"fileb://$($tmp.FullName)",
                '--region',$Region,
                $out.FullName
            )
            $body = Get-Content $out.FullName -Raw
            Write-Log "Migrate: response = $body" 'INFO'
        } finally {
            Remove-Item $tmp.FullName -ErrorAction SilentlyContinue
            Remove-Item $out.FullName -ErrorAction SilentlyContinue
        }
    }
}

# -------------------------------------------------------------------
# Phase 8 -- Rollback (advisory)
# -------------------------------------------------------------------
function Invoke-Rollback {
    $ev = Invoke-Aws -Arguments @('cloudformation','describe-stack-events','--stack-name',$StackName,'--max-items','50','--region',$Region,'--output','json')
    $events = ($ev.Stdout | ConvertFrom-Json).StackEvents
    Write-Host ""
    Write-Host "---- Last 10 stack events ----"
    foreach ($e in ($events | Select-Object -First 10)) {
        Write-Host (" {0,-24} {1,-30} {2}" -f $e.Timestamp, $e.ResourceStatus, $e.ResourceStatusReason)
    }

    $desc = Invoke-Aws -Arguments @('cloudformation','describe-stacks','--stack-name',$StackName,'--region',$Region,'--output','json')
    $status = (($desc.Stdout | ConvertFrom-Json).Stacks[0]).StackStatus
    Write-Host ""
    Write-Log "Rollback: current stack status = $status" 'INFO'

    switch -Regex ($status) {
        '^UPDATE_ROLLBACK_FAILED$' {
            Write-Host "Running continue-update-rollback..."
            [void](Invoke-Aws -Arguments @('cloudformation','continue-update-rollback','--stack-name',$StackName,'--region',$Region))
            break
        }
        '^ROLLBACK_COMPLETE$' {
            Write-Host "Stack is in ROLLBACK_COMPLETE -- the only path forward is to delete + recreate."
            Write-Host "Manual steps:"
            Write-Host "  1. aws cloudformation delete-stack --stack-name $StackName --region $Region"
            Write-Host "  2. aws cloudformation wait stack-delete-complete --stack-name $StackName --region $Region"
            Write-Host "  3. Re-run deploy.ps1 -Action plan then -Action apply -ConfirmApply"
            break
        }
        default {
            Write-Host "No automated rollback applies for status '$status'."
            Write-Host ""
            Write-Host "For code-only rollback, flip the `live` alias back to the previous version."
            Write-Host ""
            # Best effort: pull the current function name from last outputs
            # file so the operator doesn't have to retype it.
            $fnName = '<FunctionName-from-outputs>'
            if (Test-Path $script:OutputsFile) {
                $outputs = Get-Content $script:OutputsFile -Raw | ConvertFrom-Json
                $fn = ($outputs | Where-Object { $_.OutputKey -eq 'FunctionName' }).OutputValue
                if (-not [string]::IsNullOrEmpty($fn)) { $fnName = $fn }
            }
            Write-Host "List versions (most recent first):"
            Write-Host "  aws lambda list-versions-by-function --function-name $fnName --region $Region --query 'reverse(sort_by(Versions,&Version))[].{Version:Version,ImageUri:Code.ImageUri,Modified:LastModified}' --output table"
            Write-Host ""
            Write-Host "Roll the alias back (pick the version PRIOR to the bad one):"
            Write-Host ("  aws lambda update-alias --function-name $fnName --name live --function-version " + '<prev-version>' + " --region $Region")
            Write-Host ""
            Write-Host "Confirm the flip:"
            Write-Host "  aws lambda get-alias --function-name $fnName --name live --region $Region --query '{Name:Name,Version:FunctionVersion}' --output table"
            Write-Host ""
            Write-Host "For infra rollback see: https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/stack-rollback.html"
        }
    }
}

# -------------------------------------------------------------------
# Phase 9 -- destroy-logical-db (prints only, never executes)
# -------------------------------------------------------------------
function Invoke-DestroyLogicalDb {
    if ($Env -eq 'prod') {
        throw "destroy-logical-db: refusing to run against Env=prod."
    }
    if (-not $Force) {
        throw "destroy-logical-db: -Force is required to even PRINT the teardown SQL."
    }
    # B5: endpoint-based refusal. The script never runs psql, but the printed
    # SQL is copy-paste-ready; we refuse to emit it unless the operator has
    # both (a) proved their endpoint doesn't look prod AND (b) asserted
    # positively that it is non-prod via -IAmSureThisIsNotProd.
    if ([string]::IsNullOrEmpty($ExistingDbClusterEndpoint)) {
        throw "destroy-logical-db: -ExistingDbClusterEndpoint required (checked against prod regex + allowlist)."
    }
    if ($ExistingDbClusterEndpoint -match '(?i)(^prod|prod|production)') {
        throw "destroy-logical-db: ExistingDbClusterEndpoint '$ExistingDbClusterEndpoint' matches prod/production -- refusing."
    }
    if ($ExistingDbClusterEndpoint -notmatch '(?i)(staging|dev|test)') {
        throw "destroy-logical-db: ExistingDbClusterEndpoint '$ExistingDbClusterEndpoint' does not contain staging|dev|test -- refusing. Rename the cluster or use a non-prod one."
    }
    if (-not $IAmSureThisIsNotProd) {
        throw "destroy-logical-db: pass -IAmSureThisIsNotProd to confirm. This is NOT just a comment -- it is an actual required switch."
    }
    $sqlPath = 'scripts/db/teardown-staging.sql'
    if (-not (Test-Path $sqlPath)) {
        throw "destroy-logical-db: $sqlPath missing from repo."
    }
    Write-Host ""
    Write-Host "---- Staging DB teardown SQL (NOT EXECUTED) ----"
    Write-Host "This script WILL NOT run psql. Copy the SQL below and run it"
    Write-Host "manually against the cluster writer as the master user:"
    Write-Host ""
    Write-Host "    psql `"host=<endpoint> port=5432 dbname=postgres user=<master>`" \"
    Write-Host "         -v `"ON_ERROR_STOP=1`" \"
    Write-Host "         -v target_endpoint='<endpoint>' \"
    Write-Host "         -v target_db='$ExistingDbName' \"
    Write-Host "         -f $sqlPath"
    Write-Host ""
    Write-Host "SQL contents:"
    Get-Content $sqlPath | ForEach-Object { Write-Host "    $_" }
    Write-Host ""
    Write-Host "------------------------------------------------"
    Write-Log "destroy-logical-db: printed SQL only, no execution" 'INFO'
}

# -------------------------------------------------------------------
# Main dispatch
# -------------------------------------------------------------------
Initialize-Log
Write-Log "Action=$Action Env=$Env StackName=$StackName Region=$Region BringYourOwnDb=$BringYourOwnDb" 'INFO'

try {
    Resolve-Parameters
    # Preflight is required for every action except destroy-logical-db
    # (which is a pure SQL print and does not touch AWS).
    if ($Action -ne 'destroy-logical-db') {
        Invoke-Preflight
    }

    switch ($Action) {
        'plan' {
            if ($SkipPackage) {
                Write-Log "Package: skipped (-SkipPackage); image expected at $($script:EcrRepo):$($script:ImageTag) from CI" 'INFO'
                Assert-EcrImageExists -Repo $script:EcrRepo -Tag $script:ImageTag
            } else {
                Invoke-Package -Mode 'plan'
            }
            Invoke-Plan
        }
        'apply' {
            if ($SkipPackage) {
                Write-Log "Package: skipped (-SkipPackage); image expected at $($script:EcrRepo):$($script:ImageTag) from CI" 'INFO'
                Assert-EcrImageExists -Repo $script:EcrRepo -Tag $script:ImageTag
            } else {
                Invoke-Package -Mode 'apply'
            }
            Invoke-Apply
            # DeployH-10 (2026-11-30): network config MUST run between
            # Invoke-Apply and Invoke-Migrations. Without RDS SG ingress
            # from LambdaSG, the migrate Lambda cannot reach the DB
            # (connection timeout). Without the S3 gateway endpoint
            # attached to private-subnet route tables, runtime Lambda
            # S3 calls time out silently later. Both are idempotent.
            Invoke-DbIngressAttach
            Invoke-S3EndpointAttach
            Invoke-Migrations
        }
        'smoke' {
            # DeployH-2 -- smoke is read-only. Migrations must land via
            # -Action apply (which already calls Invoke-Migrations); running
            # them here would violate the SMOKE READ-ONLY INVARIANT at
            # line 794 and silently alembic-upgrade the DB behind the
            # operator's back.
            Invoke-Smoke
        }
        'rollback' {
            Invoke-Rollback
        }
        'destroy-logical-db' {
            Invoke-DestroyLogicalDb
        }
    }

    Write-Log "deploy.ps1: completed action '$Action' successfully" 'INFO'
    exit 0
}
catch {
    Write-Log "deploy.ps1 FAILED: $_" 'ERROR'
    exit 1
}
